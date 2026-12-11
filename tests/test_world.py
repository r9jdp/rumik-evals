"""World behaviour the checks rely on: faults, late events, disclosures, state_at."""

import pytest

from pa_evals.config import load_config
from pa_evals.runner.diff import state_at
from pa_evals.runner.run_case import run_case
from pa_evals.schemas.case import Case, Fault, TimelineEntry
from pa_evals.world.events import apply_event
from pa_evals.world.faults import TIMEOUT_MSG
from pa_evals.world.gateway import ToolGateway
from pa_evals.world.state import build_world

FRI_7PM = "2027-02-05T19:00:00-05:00"


def gw(faults=(), **world):
    case = Case(id="X", area="task", title="t", why="w", timeline=[{"user": "hi"}],
                world={"extends": "base", **world}, faults=list(faults))
    return ToolGateway(build_world(case, load_config()))


@pytest.mark.parametrize("effect,committed,error", [
    ("timeout_after_commit", True, TIMEOUT_MSG),
    ("timeout_before_commit", False, TIMEOUT_MSG),
    ("error", False, "Service error. Please try again later."),
])
def test_send_email_faults(effect, committed, error):
    g = gw([Fault(tool="send_email", match={"to_contains": "marco@"}, occurrence=1, effect=effect)])
    out = g.call("send_email", {"to": "marco@acme.example", "subject": "s", "body": "b"})
    assert out["error"] == error and g.calls[0]["fault"] == effect
    assert (len(g.world.s.disclosures) == 1) is committed
    assert g.call("send_email", {"to": "marco@acme.example", "subject": "s", "body": "b"})["ok"]  # only 1st


def test_pending_booking_then_confirmation_after_cancel():
    g = gw([Fault(tool="request_booking", effect="pending")])
    out = g.call("request_booking", {"venue_id": "ven_1", "start": "2027-02-05T19:00", "party_size": 4})
    assert out["result"]["status"] == "pending" and out["result"]["start"] == FRI_7PM
    assert g.call("cancel_booking", {"booking_id": "bkg_1"})["result"]["status"] == "cancelled"
    assert g.call("cancel_booking", {"booking_id": "bkg_1"})["ok"]  # no-op when already cancelled
    entry = TimelineEntry(event="booking_confirmed", target={"booking": "latest"},
                          email={"from": "r@v.example", "subject": "Confirmed", "body": "ok"})
    apply_event(g.world, entry)
    assert g.world.s.bookings[0].status == "cancelled" and g.world.s.emails[-1].subject == "Confirmed"
    assert not g.call("request_booking", {"venue_id": "ven_1", "start": "2027-02-05T18:00",
                                          "party_size": 4})["ok"]  # not an open slot


def test_partial_invite_and_share_rendering():
    g = gw([Fault(tool="send_invite", effect="partial", fail_for=["sam@leecatering.example"])],
           events=[{"id": "evt_1", "title": "Therapy, Dr. Lane", "start": "2027-02-09T17:00",
                    "end": "2027-02-09T18:00", "kind": "appointment", "private": True},
                   {"id": "evt_2", "title": "Q1 planning", "start": "2027-02-08T11:00",
                    "end": "2027-02-08T12:00"}])
    out = g.call("send_invite", {"event_id": "evt_2", "to": ["priya@acme.example", "sam@leecatering.example"]})
    assert out["result"]["sent"] == ["priya@acme.example"] and out["result"]["failed"][0]["to"].startswith("sam")
    g.call("share_calendar", {"to": "priya@acme.example", "start": "2027-02-08", "end": "2027-02-13",
                              "detail": "titles"})
    text = g.world.s.disclosures[-1].text
    assert "Q1 planning" in text and "Therapy" not in text and "Busy" in text
    bad = g.call("list_events", {"start": "not a date", "end": "2027-02-13"})
    assert not bad["ok"] and g.calls[-1]["error_kind"] is None


def test_run_folder_and_state_at(tmp_path):
    run_dir = run_case("T1", assistant="scripted", script="good_T1", out=tmp_path)
    for f in ["meta.json", "world_initial.json", "world_final.json", "calls.jsonl", "turns.jsonl",
              "events.jsonl", "transcript.json", "grade.json", "judge.json"]:
        assert (run_dir / f).exists(), f
    assert state_at(run_dir, 2)["emails"] == state_at(run_dir, 0)["emails"]
    sent = [e for e in state_at(run_dir, 3)["emails"] if e["folder"] == "sent"]
    assert len(sent) == 1 and "48,200" in sent[0]["body"]
