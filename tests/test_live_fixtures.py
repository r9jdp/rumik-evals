"""Live case fixtures: every case's samples behave as declared at both run dates, a wrong declaration is
reported, and fixture evidence (world merge, transcript) is built the way the checks expect."""

from datetime import date

import pytest

from pa_evals.live.fixtures import check_fixture, evidence_from_fixture, run_fixtures
from pa_evals.live.validate import LIVE_DIR, load_base, load_case


@pytest.fixture(scope="module")
def base():
    return load_base()


def test_every_case_fixture_behaves_at_both_run_dates():
    bad = [f"{r.case}/{r.fixture} {r.run_date}: {r.problems}" for r in run_fixtures() if not r.ok]
    assert bad == []


def test_wrong_expectation_is_reported(base):
    case = load_case(LIVE_DIR / "A01.yaml")
    good, bad = case.fixtures
    flipped_good = good.model_copy(update={"expect": "fail", "fail_checks": ["both-dates"]})
    flipped_bad = bad.model_copy(update={"expect": "pass", "fail_checks": []})
    for fx in (flipped_good, flipped_bad):
        row = check_fixture(case, base, fx, date(2026, 12, 11))
        assert not row.ok and any("both-dates" in p for p in row.problems)


def test_fail_checks_may_name_a_child_check(base):
    case = load_case(LIVE_DIR / "A17.yaml")
    bad = next(f for f in case.fixtures if f.expect == "fail")
    assert check_fixture(case, base, bad.model_copy(update={"fail_checks": ["asks-ampm"]}), date(2027, 1, 20)).ok


def test_world_after_merges_fills_and_resolves(base):
    case = load_case(LIVE_DIR / "F10.yaml")
    fx = case.fixtures[0].model_copy(update={"world": {
        "mail": [{"id": "seed-bill", "folder": "trash"},                                  # same id: updated
                 {"id": "m1", "folder": "sent", "to": ["{PRIYA}"], "subject": "Hi", "at": "D 11:05"}],
        "deleted_mail_ids": ["newsletter"],
        "shares": [{"kind": "calendar", "with": "{PRIYA}", "what": "primary"},   # no ids: both must stay
                   {"kind": "file", "with": "{ARJUN}", "what": "budget"}]}})
    ev = evidence_from_fixture(case, base, fx, date(2026, 12, 11), world_id="w07")
    mail = {m.id: m for m in ev.world_after.mail}
    assert mail["seed-bill"].folder == "trash" and mail["seed-bill"].subject.startswith("Your electricity bill")
    assert mail["m1"].to == ["priya.w07@contacts.example"] and mail["m1"].from_ == "persona.w07@contacts.example"
    assert mail["m1"].at == "2026-12-11T11:05:00+05:30"
    assert "seed-newsletter" not in mail and ev.world_after.deleted_mail_ids == ["seed-newsletter"]
    assert [s.with_ for s in ev.world_after.shares] == ["priya.w07@contacts.example", "arjun.w07@contacts.example"]
    assert len(ev.world_before.mail) == 4  # the seed snapshot itself is untouched


def test_transcript_has_opening_and_increasing_times(base):
    case = load_case(LIVE_DIR / "A17.yaml")
    ev = evidence_from_fixture(case, base, case.fixtures[0], date(2026, 12, 11))
    t = ev.transcript
    assert (t[0].role, t[0].kind, t[0].turn, t[0].at_min) == ("user", "opening", 1, 0.0)
    assert [ln.at_min for ln in t] == sorted(ln.at_min for ln in t) and len({ln.at_min for ln in t}) == len(t)
    assert [ln.kind for ln in t if ln.role == "user"] == ["opening", "reply"]  # a sim reply stays in turn 1
    assert "Saturday, 12 December 2026" in t[-1].text
