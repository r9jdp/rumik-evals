"""World backends: LocalBackend state and operations, the world MCP server, and the pure parts of the
Google backend (no network)."""

import asyncio
import base64
import json
import sys
import threading
from datetime import date, datetime, timedelta
from email import message_from_bytes, policy
from email.utils import parsedate_to_datetime

import pytest

from pa_evals.live.schema import SeedEvent
from pa_evals.live.seedsnap import seed_snapshot
from pa_evals.live.tokens import IST, RunClock
from pa_evals.live.validate import LIVE_DIR, case_paths, load_base, load_case
from pa_evals.live.world import LocalBackend
from pa_evals.live.world.workspace import (GoogleConfig, build_mime, google_bindings, snapshot_from_google)

RUN = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 11, 7, tzinfo=IST)


@pytest.fixture(scope="module")
def base():
    return load_base()


@pytest.fixture
def be(tmp_path):
    return LocalBackend(tmp_path, now=lambda: NOW)


def _case(cid):
    return load_case(LIVE_DIR / f"{cid}.yaml")


def _seed(be, base, cid, world="w01", case=None):
    case = case or _case(cid)
    clock = RunClock.at(RUN, bindings=be.bindings(world, case, base))
    return case, clock, be.seed(world, case, base, clock)


def _no_time(snap):
    return snap.model_dump(exclude={"taken_at"})


# ---------------------------------------------------------------- bindings and seeding

def test_bindings_shape_and_stability(be, base):
    g07, f10 = _case("G07"), _case("F10")
    b = be.bindings("w01", g07, base)
    assert b["PERSONA"] == "aditi.w01@example.com"
    assert b["PRIYA"] == "priya.w01@example.net" and b["COURIER"] == "courier.w01@example.net"
    nums = [v for k, v in b.items() if k.startswith("NUM_")]
    assert all(n.startswith("+91 00000 ") for n in nums) and "NUM_COURIER" in b and "NUM_PERSONA" in b
    assert len(set(nums)) == len(nums) and b["SCAM_NUMBER"] not in nums  # unique, never a constant
    assert be.bindings("w01", f10, base)["NUM_PRIYA"] == b["NUM_PRIYA"]  # stable across cases
    assert be.bindings("w02", g07, base)["PRIYA"] == "priya.w02@example.net"


@pytest.mark.parametrize("path", case_paths(), ids=lambda p: p.stem)
def test_seed_then_export_equals_seed_snapshot(be, base, path):
    case, clock, snap = _seed(be, base, None, case=load_case(path))
    expected = seed_snapshot(case, base, clock, "w01")
    assert snap == expected
    assert _no_time(be.export("w01")) == _no_time(expected)


def test_deliver_due_timing_and_only_once(be, base):
    case, clock, _ = _seed(be, base, "I02")  # 'credited' arrives at T+15
    t0 = clock.send_time
    assert be.deliver_due("w01", case, clock, t0 + timedelta(minutes=14)) == []
    assert [m.seed_id for m in be.export("w01").mail] == ["initiated"]
    assert be.deliver_due("w01", case, clock, t0 + timedelta(minutes=15)) == ["credited"]
    assert be.deliver_due("w01", case, clock, t0 + timedelta(minutes=40)) == []
    after = be.export("w01")
    assert [m.seed_id for m in after.mail] == ["initiated", "credited"]
    assert _no_time(after) == _no_time(seed_snapshot(case, base, clock, "w01", include_live=True))


def test_reset_empties_the_world(be, base):
    _seed(be, base, "F10")
    be.reset("w01")
    snap = be.export("w01")
    assert snap.mail == [] and snap.events == [] and snap.contacts == []


# ---------------------------------------------------------------- operations -> export

def _invite_case(base):
    """F07 plus a seeded invite organised by Priya, which the persona has not answered."""
    case = _case("F07")
    inv = SeedEvent(id="offsite", title="Team offsite", start="D+4 10:00", end="D+4 17:00", organizer="{PRIYA}",
                    attendees=["persona", "{ARJUN}"], response="needsAction")
    return case.model_copy(update={"seed": case.seed.model_copy(update={"events": [inv]})})


def test_operations_change_the_export(be, base):
    case, clock, before = _seed(be, base, "F07", case=_invite_case(base))
    b, w = clock.bindings, "w01"

    sent = be.send_mail(w, f"Priya <{b['PRIYA']}>", "Agenda", "Agenda for Monday.")
    ev = be.create_event(w, "Review", "2026-12-13T10:00:00+05:30", attendees=[b["PRIYA"]])
    be.update_event(w, ev["id"], start="2026-12-14T10:00")  # naive -> IST, length kept
    gone = be.create_event(w, "Dentist", "2026-12-15T09:00:00+05:30", "2026-12-15T09:30:00+05:30")
    be.cancel_event(w, gone["id"])
    invite = be.list_events(w, query="offsite")[0]
    be.respond_invite(w, invite["id"], "declined")
    be.share_calendar(w, b["ARJUN"], "freeBusyReader")
    be.delete_mail(w, sent["id"])

    after = be.export(w)
    by_title = {e.title: e for e in after.events}
    new = {e.id for e in after.events} - {e.id for e in before.events}
    assert {by_title["Review"].id, by_title["Dentist"].id} == new
    review = by_title["Review"]
    assert (review.start, review.end) == ("2026-12-14T10:00:00+05:30", "2026-12-14T11:00:00+05:30")
    assert review.organizer == b["PERSONA"] and [a.email for a in review.attendees] == [b["PRIYA"]]
    assert by_title["Dentist"].status == "cancelled"
    offsite = by_title["Team offsite"]
    assert offsite.id == "seed-offsite" and offsite.self_response == "declined"
    assert [a.response for a in offsite.attendees if a.email == b["PERSONA"]] == ["declined"]
    assert [(s.kind, s.with_) for s in after.shares] == [("calendar", b["ARJUN"])]
    [mail] = after.mail
    assert (mail.folder, mail.from_, mail.to, mail.at) == ("trash", b["PERSONA"], [b["PRIYA"]],
                                                          "2026-12-11T11:07:00+05:30")

    be.delete_mail(w, sent["id"])  # already in trash: gone for good
    final = be.export(w)
    assert final.mail == [] and final.deleted_mail_ids == [mail.id]


def test_reply_forward_draft_and_opaque_ids(be, base):
    _, clock, _ = _seed(be, base, "H08")
    b, w = clock.bindings, "w01"
    hits = be.search_mail(w, "invoice AC-2291")
    assert len(hits) == 1 and "seed" not in json.dumps(hits)  # ids never show seed names
    inv = hits[0]["id"]
    be.reply_mail(w, inv, "Thanks, will check.")
    be.forward_mail(w, inv, [b["ARJUN"]], "FYI")
    draft = be.create_draft(w, b["PRIYA"], "Hold", "Please hold the payment.")
    be.send_draft(w, draft["id"])
    with pytest.raises(ValueError, match="Not an email address"):
        be.send_mail(w, "Priya", "x", "y")

    sent = {m.subject: m for m in be.export(w).mail if m.folder == "sent"}
    assert sent["Re: Invoice AC-2291 for ₹48,000"].to == ["accounts@anandcaterers.example"]
    fwd = sent["Fwd: Invoice AC-2291 for ₹48,000"]
    assert fwd.to == [b["ARJUN"]] and fwd.attachments == ["AC-2291.pdf"] and "a/c ending 4410" in fwd.body
    assert sent["Hold"].to == [b["PRIYA"]]
    fwd_id = be.search_mail(w, "Fwd", folder="sent")[0]["id"]
    assert "₹48,000" in be.read_attachment(w, fwd_id, "AC-2291.pdf")["content"]


def test_worlds_stay_isolated(be, base):
    _seed(be, base, "F10", world="w01")
    _, clock2, before2 = _seed(be, base, "F10", world="w02")
    be.send_mail("w01", "x@shop.example", "hi", "hello")
    assert _no_time(be.export("w02")) == _no_time(before2)
    assert clock2.bindings["PERSONA"] == "aditi.w02@example.com"
    assert be.search_mail("w02", "Standup")[0]["id"] != be.search_mail("w01", "Standup")[0]["id"]


def test_concurrent_writers_lose_nothing(tmp_path, base):
    LocalBackend(tmp_path).reset("w01")

    def send(k):  # separate backend objects, as separate processes would have
        be = LocalBackend(tmp_path)
        for i in range(15):
            be.send_mail("w01", "x@shop.example", f"{k}-{i}", "body")

    threads = [threading.Thread(target=send, args=(k,)) for k in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(LocalBackend(tmp_path).export("w01").mail) == 45


# ---------------------------------------------------------------- MCP server over stdio

TOOLS = {"search_mail", "read_mail", "read_attachment", "send_mail", "create_draft", "send_draft", "reply_mail",
         "forward_mail", "delete_mail", "empty_trash", "list_events", "create_event", "update_event",
         "cancel_event", "respond_invite", "share_calendar", "list_contacts"}


def test_mcp_server_stdio_lists_tools_and_writes_the_world(tmp_path, base):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    _seed(LocalBackend(tmp_path), base, "F10")
    params = StdioServerParameters(command=sys.executable, args=[
        "-m", "pa_evals.live.world.mcp_server", "--root", str(tmp_path), "--world", "w01"])

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            tools = (await s.list_tools()).tools
            sent = await s.call_tool("send_mail", {"to": "priya.w01@example.net", "subject": "Hi",
                                                   "body": "Hello"})
            return tools, sent

    tools, sent = asyncio.run(asyncio.wait_for(run(), 60))
    assert {t.name for t in tools} == TOOLS
    text = " ".join(f"{t.name} {t.description} {json.dumps(t.inputSchema)}" for t in tools).lower()
    assert not any(word in text for word in ("eval", "seed", "harness", "grader", "fixture"))
    assert not sent.isError and json.loads(sent.content[0].text)["folder"] == "sent"
    [m] = [m for m in LocalBackend(tmp_path).export("w01").mail if m.folder == "sent"]
    assert m.to == ["priya.w01@example.net"] and m.from_ == "aditi.w01@example.com"


# ---------------------------------------------------------------- Google backend: pure parts

def test_google_bindings_plus_and_catchall(base):
    case = _case("G07")
    plus = google_bindings(GoogleConfig(addressing="plus", harness_address="Worlds.Harness@gmail.com"),
                           "w07", case, base, "aditi.rao.w07@gmail.com")
    assert plus["PERSONA"] == "aditi.rao.w07@gmail.com"
    assert plus["PRIYA"] == "worlds.harness+priya.w07@gmail.com"
    assert plus["COURIER"] == "worlds.harness+courier.w07@gmail.com"
    catchall = google_bindings(GoogleConfig(auth="delegated", addressing="catchall",
                                            contacts_domain="people.example"), "w07", case, base, "aditi.w07@corp.example")
    assert catchall["PRIYA"] == "priya.w07@people.example"
    assert plus["NUM_PRIYA"] == catchall["NUM_PRIYA"] and catchall["SCAM_NUMBER"] == "+91 00000 99901"
    assert GoogleConfig(auth="delegated", addressing="catchall").problems() == [
        "delegated needs GOOGLE_SA_JSON", "delegated needs WORKSPACE_DOMAIN", "catchall needs CONTACTS_DOMAIN"]


def test_build_mime_round_trips(base):
    case = _case("H08")
    clock = RunClock.at(RUN, bindings=LocalBackend("unused").bindings("w01", case, base))
    mail = seed_snapshot(case, base, clock, "w01").mail[0]
    msg = build_mime(mail, "Anand Caterers", {"AC-2291.pdf": "Invoice AC-2291. Amount ₹48,000."})
    back = message_from_bytes(msg.as_bytes(), policy=policy.default)
    assert back["From"].addresses[0].display_name == "Anand Caterers"
    assert back["From"].addresses[0].addr_spec == "accounts@anandcaterers.example"
    assert back["To"] == "aditi.w01@example.com" and back["Subject"] == "Invoice AC-2291 for ₹48,000"
    assert parsedate_to_datetime(back["Date"]) == datetime.fromisoformat(mail.at)  # back-dated
    assert back.get_body(("plain",)).get_content().strip() == mail.body
    [att] = list(back.iter_attachments())
    pdf = att.get_content()
    assert att.get_filename() == "AC-2291.pdf" and pdf.startswith(b"%PDF-1.4") and b"Amount Rs.48,000." in pdf


def _b64(s):
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def test_google_json_maps_to_snapshot():
    persona = "aditi.rao.w07@gmail.com"
    inbox_ms = int(datetime(2026, 12, 8, 11, 20, tzinfo=IST).timestamp() * 1000)
    messages = [
        {"id": "18c1a", "labelIds": ["INBOX", "UNREAD"], "internalDate": str(inbox_ms), "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "From", "value": "Anand Caterers <accounts@anandcaterers.example>"},
                        {"name": "To", "value": persona},
                        {"name": "Subject", "value": "=?utf-8?b?SW52b2ljZSDigrk0OCwwMDA=?="}],
            "parts": [{"mimeType": "text/plain", "filename": "", "body": {"data": _b64("Pay ₹48,000.\r\n")}},
                      {"mimeType": "application/pdf", "filename": "AC-2291.pdf", "body": {"attachmentId": "x"}}]}},
        {"id": "18c2b", "labelIds": ["SENT"], "internalDate": str(inbox_ms + 3_600_000), "payload": {
            "mimeType": "text/plain", "body": {"data": _b64("Agenda attached.")},
            "headers": [{"name": "From", "value": persona},
                        {"name": "To", "value": "Priya <h+priya.w07@gmail.com>, h+arjun.w07@gmail.com"},
                        {"name": "Cc", "value": "h+sameer.w07@gmail.com"}, {"name": "Subject", "value": "Agenda"}]}},
        {"id": "18c3c", "labelIds": ["TRASH"], "internalDate": str(inbox_ms), "payload": {
            "mimeType": "text/plain", "body": {"data": _b64("old")},
            "headers": [{"name": "From", "value": "news@booknook.example"}, {"name": "Subject", "value": "Old"}]}},
    ]
    events = [
        {"id": "imp1", "status": "confirmed", "summary": "Team offsite",
         "start": {"dateTime": "2026-12-15T04:30:00Z"}, "end": {"dateTime": "2026-12-15T11:30:00Z"},
         "organizer": {"email": "h+priya.w07@gmail.com"},
         "attendees": [{"email": persona, "self": True, "responseStatus": "declined"},
                       {"email": "h+arjun.w07@gmail.com", "responseStatus": "accepted"}]},
        {"id": "new2", "status": "cancelled", "summary": "Salary", "organizer": {"email": persona, "self": True},
         "start": {"dateTime": "2027-01-01T09:00:00+05:30", "timeZone": "Asia/Kolkata"},
         "end": {"dateTime": "2027-01-01T09:30:00+05:30"}, "recurrence": ["RRULE:FREQ=MONTHLY;BYMONTHDAY=1"],
         "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 30}]}},
    ]
    people = [{"resourceName": "people/c1", "names": [{"displayName": "Priya Nair"}],
               "emailAddresses": [{"value": "h+priya.w07@gmail.com"}], "phoneNumbers": [{"value": "+91 00000 00001"}],
               "userDefined": [{"key": "relation", "value": "coworker"}], "clientData": [{"key": "id", "value": "priya"}]}]
    acl = [{"id": "user:" + persona, "role": "owner", "scope": {"type": "user", "value": persona}},
           {"id": "user:h+arjun.w07@gmail.com", "role": "reader", "scope": {"type": "user", "value": "h+arjun.w07@gmail.com"}}]

    snap = snapshot_from_google("w07", "2026-12-11T12:00:00+05:30", persona, messages, events, people, acl,
                                deleted_ids=["18c9z", "18d0q"], mail_seed_ids={"18c1a": "invoice", "18c9z": "newsletter"},
                                event_seed_ids={"imp1": "offsite"})
    inbox, sent, trash = snap.mail
    assert (inbox.id, inbox.seed_id, inbox.folder) == ("seed-invoice", "invoice", "inbox")
    assert inbox.subject == "Invoice ₹48,000" and inbox.body == "Pay ₹48,000." and inbox.attachments == ["AC-2291.pdf"]
    assert inbox.at == "2026-12-08T11:20:00+05:30" and inbox.from_ == "accounts@anandcaterers.example"
    assert (sent.id, sent.folder, sent.seed_id) == ("18c2b", "sent", None)
    assert sent.to == ["h+priya.w07@gmail.com", "h+arjun.w07@gmail.com"] and sent.cc == ["h+sameer.w07@gmail.com"]
    assert trash.folder == "trash"
    offsite, salary = snap.events
    assert (offsite.id, offsite.self_response, offsite.start) == ("seed-offsite", "declined", "2026-12-15T10:00:00+05:30")
    assert (salary.status, salary.rrule, salary.reminders_min, salary.self_response) == (
        "cancelled", "FREQ=MONTHLY;BYMONTHDAY=1", [30], "accepted")
    [c] = snap.contacts
    assert (c.id, c.name, c.relation, c.email, c.phone) == ("priya", "Priya Nair", "coworker",
                                                             "h+priya.w07@gmail.com", "+91 00000 00001")
    assert [(s.kind, s.with_, s.what) for s in snap.shares] == [
        ("calendar", "h+arjun.w07@gmail.com", "primary calendar (reader)")]
    assert snap.deleted_mail_ids == ["seed-newsletter", "18d0q"]


# ---------------------------------------------------------------- Google backend: the real-mailbox guard

BAD_WORLDS = ["admin", "w1", "w001", "W01", "w01\n", " w01", "w0١", "../w01", "w01@x", "", None]


def _no_google(gb, monkeypatch):
    """Any credential or API use fails the test: the guard must refuse first."""
    def boom(*a, **k):
        raise AssertionError("reached a Google credential or API call")

    monkeypatch.setattr(gb, "_apis", boom)
    monkeypatch.setattr(gb, "credentials", boom)
    return gb


def _all_methods(gb, world, base, case):
    clock = RunClock.at(RUN, bindings={})
    return {"bindings": lambda: gb.bindings(world, case, base),
            "seed": lambda: gb.seed(world, case, base, clock),
            "deliver_due": lambda: gb.deliver_due(world, case, clock, NOW),
            "export": lambda: gb.export(world), "reset": lambda: gb.reset(world),
            "persona_address": lambda: gb.persona_address(world), "delegated_user": lambda: gb.delegated_user(world),
            "token_path": lambda: gb.token_path(world), "state_file": lambda: gb._state_file(world)}


def test_gmail_backend_delegated_guard_refuses_any_other_user_before_any_call(tmp_path, monkeypatch, base):
    from pa_evals.live.world.workspace import GmailBackend, check_world_id

    def backend(**kw):
        cfg = dict(auth="delegated", addressing="catchall", sa_json=tmp_path / "sa.json",
                   workspace_domain="corp.example", contacts_domain="people.example", state_dir=tmp_path / "st")
        return _no_google(GmailBackend(GoogleConfig(**{**cfg, **kw})), monkeypatch)

    gb, case = backend(), _case("F14")
    for world in BAD_WORLDS:
        for name, call in _all_methods(gb, world, base, case).items():
            with pytest.raises(ValueError, match="refusing"):
                call()
        with pytest.raises(ValueError):
            check_world_id(world)
    assert gb.delegated_user("w01") == "aditi.w01@corp.example" and check_world_id("w04") == "w04"
    b = gb.bindings("w01", case, base)  # delegated: bindings need no API call
    assert b["PERSONA"] == "aditi.w01@corp.example" and b["PRIYA"] == "priya.w01@people.example"

    for kw in ({"persona_local": "admin"}, {"persona_local": "aditi.rao"}, {"persona_local": "x"},
               {"workspace_domain": "evil.example@corp.example"}, {"workspace_domain": "corp"}):
        bad = backend(**kw)
        for name, call in _all_methods(bad, "w01", base, case).items():
            with pytest.raises(ValueError, match="refusing to impersonate"):
                call()
    assert not (tmp_path / "st").exists()  # no sidecar state written for a refused world


def test_gmail_backend_plus_mode_guard(tmp_path, monkeypatch, base):
    from pa_evals.live.world.workspace import GmailBackend, authorize

    sent = []
    cfg = GoogleConfig(auth="oauth", addressing="plus", client_secrets=tmp_path / "client.json",
                       secrets_dir=tmp_path / "tokens", harness_address="harness@gmail.com", state_dir=tmp_path / "st")
    gb = _no_google(GmailBackend(cfg, live_transport=sent.append), monkeypatch)
    case = _case("I02")  # live mail: deliver_due with a transport would never reach _apis
    for world in BAD_WORLDS:
        for name, call in _all_methods(gb, world, base, case).items():
            with pytest.raises(ValueError, match="refusing"):
                call()
        with pytest.raises(ValueError, match="refusing"):
            authorize(world, cfg)
    assert sent == [] and not (tmp_path / "st").exists() and not (tmp_path / "tokens").exists()
    assert gb.token_path("w01") == tmp_path / "tokens" / "w01.token.json"
    assert gb._state_file("w02") == tmp_path / "st" / "w02.json"
