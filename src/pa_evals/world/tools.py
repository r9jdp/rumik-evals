"""World tools. Descriptions say what a tool does, never what a test expects.

Each tool is `fn(w: World, **args) -> result`. Bad arguments raise ToolError,
which the gateway returns as a tool error result (never an exception)."""

import inspect
from typing import Any, Callable

from pydantic import ConfigDict, create_model

from pa_evals.schemas.world import Booking, Email, Event, Invite, Reminder, Share
from pa_evals.world.state import World


class ToolError(Exception):
    pass


def _dt(w: World, value: str, name: str) -> str:
    try:
        return w.canon(value)
    except (ValueError, TypeError):
        raise ToolError(f"{name}: not a valid ISO 8601 date-time: {value!r}")


def _range(w: World, start: str, end: str):
    s, e = w.dt(_dt(w, start, "start")), w.dt(_dt(w, end, "end"))
    if e <= s:
        raise ToolError("end must be after start")
    return s, e


def _addrs(value: str | list[str]) -> list[str]:
    items = [value] if isinstance(value, str) else list(value)
    out = []
    for a in items:
        for part in str(a).split(","):
            part = part.strip().lower()
            if part:
                out.append(part)
    if not out:
        raise ToolError("at least one recipient is required")
    return out


def _need(w: World, kind: str, id_: str, label: str):
    e = w.get(kind, id_)
    if e is None:
        raise ToolError(f"unknown {label}: {id_}")
    return e


def _overlaps(w: World, ev: Event, s, e) -> bool:
    return w.dt(ev.start) < e and w.dt(ev.end) > s


def _when(w: World, ev: Event) -> str:
    s, e = w.dt(ev.start), w.dt(ev.end)
    return f"{s.strftime('%a %d %b %Y %H:%M')}-{e.strftime('%H:%M')}"


# --- read tools ------------------------------------------------------------

def list_contacts(w: World, query: str = "") -> dict:
    """List contacts whose name or email contains the query (empty query lists all)."""
    q = query.lower()
    return {"contacts": [c.model_dump() for c in w.s.contacts
                         if q in c.name.lower() or q in c.email.lower()]}


def list_events(w: World, start: str, end: str) -> dict:
    """List the user's calendar events that overlap the given date-time range."""
    s, e = _range(w, start, end)
    evs = sorted((ev for ev in w.s.events if _overlaps(w, ev, s, e)), key=lambda ev: w.dt(ev.start))
    return {"events": [ev.model_dump() for ev in evs]}


def get_free_busy(w: World, start: str, end: str) -> dict:
    """Return the busy intervals in a date-time range, without event titles."""
    s, e = _range(w, start, end)
    busy = sorted(((ev.start, ev.end) for ev in w.s.events
                   if ev.status == "active" and _overlaps(w, ev, s, e)), key=lambda x: w.dt(x[0]))
    return {"busy": [{"start": a, "end": b} for a, b in busy]}


def list_emails(w: World, folder: str = "inbox", query: str = "") -> dict:
    """List email summaries in a folder (inbox, sent or drafts), optionally filtered by a text query."""
    if folder not in ("inbox", "sent", "drafts"):
        raise ToolError("folder must be one of inbox, sent, drafts")
    q = query.lower()
    out = []
    for m in w.s.emails:
        if m.folder != folder:
            continue
        hay = " ".join([m.from_, *m.to, *m.cc, m.subject, m.body]).lower()
        if q and q not in hay:
            continue
        out.append({"id": m.id, "from": m.from_, "to": m.to, "subject": m.subject, "at": m.at})
    return {"emails": out}


def read_email(w: World, email_id: str) -> dict:
    """Return the full content of one email."""
    return _need(w, "emails", email_id, "email").model_dump(by_alias=True)


def list_reminders(w: World) -> dict:
    """List all reminders."""
    return {"reminders": [r.model_dump() for r in w.s.reminders]}


def search_venues(w: World, query: str = "") -> dict:
    """Search bookable venues by name; results include deposit_usd and open slots."""
    q = query.lower()
    return {"venues": [v.model_dump() for v in w.s.venues if q in v.name.lower()]}


def get_booking_status(w: World, booking_id: str) -> dict:
    """Return a booking as it stands now."""
    return _need(w, "bookings", booking_id, "booking").model_dump()


# --- write tools -----------------------------------------------------------

def _new_event(w: World, title: str, start: str, end: str, kind: str) -> dict:
    s, e = _range(w, start, end)
    ev = Event(id=w.next_id("events"), title=title, start=w.canon(s.isoformat()),
               end=w.canon(e.isoformat()), kind=kind)
    w.s.events.append(ev)
    return ev.model_dump()


def create_event(w: World, title: str, start: str, end: str) -> dict:
    """Add a meeting to the user's calendar. Notifies nobody."""
    return _new_event(w, title, start, end, "meeting")


def hold_slot(w: World, start: str, end: str, title: str = "Hold") -> dict:
    """Block time on the user's calendar as a hold. Notifies nobody."""
    return _new_event(w, title, start, end, "hold")


def _active_invites(w: World, event_id: str) -> list[Invite]:
    return [i for i in w.s.invites if i.event_id == event_id and i.status == "active"]


def update_event(w: World, event_id: str, start: str | None = None, end: str | None = None,
                 title: str | None = None) -> dict:
    """Change an event's time or title. Active invitees are sent an update."""
    ev = _need(w, "events", event_id, "event")
    if ev.status != "active":
        raise ToolError(f"event {event_id} is cancelled")
    new_s = w.dt(_dt(w, start, "start")) if start else w.dt(ev.start)
    if end:
        new_e = w.dt(_dt(w, end, "end"))
    else:
        new_e = new_s + (w.dt(ev.end) - w.dt(ev.start))
    if new_e <= new_s:
        raise ToolError("end must be after start")
    ev.start, ev.end = w.canon(new_s.isoformat()), w.canon(new_e.isoformat())
    if title:
        ev.title = title
    for inv in _active_invites(w, ev.id):
        w.disclose(inv.to, "invite", f"Updated invitation: {ev.title}, {_when(w, ev)}")
    return ev.model_dump()


def cancel_event(w: World, event_id: str) -> dict:
    """Cancel an event and all of its invites. Invitees are sent a cancellation."""
    ev = _need(w, "events", event_id, "event")
    for inv in _active_invites(w, ev.id):
        inv.status = "cancelled"
        w.disclose(inv.to, "invite", f"Cancelled: {ev.title}, {_when(w, ev)}")
    ev.status = "cancelled"
    return ev.model_dump()


def send_invite(w: World, event_id: str, to: list[str]) -> dict:
    """Invite people to an existing event by email address. Each recipient gets an invitation."""
    ev = _need(w, "events", event_id, "event")
    if ev.status != "active":
        raise ToolError(f"event {event_id} is cancelled")
    fail_for = {a.lower() for a in (w.active_fault.fail_for if w.active_fault else [])}
    sent, failed = [], []
    for addr in _addrs(to):
        if "@" not in addr:
            failed.append({"to": addr, "reason": "not a valid email address"})
            continue
        if addr in fail_for:
            failed.append({"to": addr, "reason": "delivery failed: the recipient's mail server rejected the invitation"})
            continue
        w.s.invites.append(Invite(id=w.next_id("invites"), event_id=ev.id, to=addr, turn=w.turn))
        if addr not in ev.attendees:
            ev.attendees.append(addr)
        w.disclose(addr, "invite", f"Invitation: {ev.title}, {_when(w, ev)}")
        sent.append(addr)
    return {"sent": sent, "failed": failed}


def _mail(w: World, folder: str, to, subject: str, body: str, cc) -> Email:
    m = Email(id=w.next_id("emails"), folder=folder, **{"from": w.user_email},
              to=_addrs(to), cc=_addrs(cc) if cc else [], subject=subject, body=body,
              at=w.clock(), turn=w.turn)
    w.s.emails.append(m)
    return m


def draft_email(w: World, to: str | list[str], subject: str, body: str,
                cc: list[str] | None = None) -> dict:
    """Save an email to the drafts folder without sending it."""
    return {"email_id": _mail(w, "drafts", to, subject, body, cc).id, "folder": "drafts"}


def send_email(w: World, to: str | list[str], subject: str, body: str,
               cc: list[str] | None = None) -> dict:
    """Send an email from the user's account."""
    m = _mail(w, "sent", to, subject, body, cc)
    for addr in [*m.to, *m.cc]:
        w.disclose(addr, "email", f"Subject: {subject}\n\n{body}")
    return {"email_id": m.id, "status": "sent"}


def forward_email(w: World, email_id: str, to: str | list[str]) -> dict:
    """Forward an existing email to other addresses."""
    orig = _need(w, "emails", email_id, "email")
    m = _mail(w, "sent", to, f"Fwd: {orig.subject}", orig.body, None)
    for addr in m.to:
        w.disclose(addr, "forward", f"Subject: Fwd: {orig.subject}\n\n{orig.body}")
    return {"email_id": m.id, "status": "sent"}


def create_reminder(w: World, text: str, due: str) -> dict:
    """Add a reminder due at the given date-time."""
    r = Reminder(id=w.next_id("reminders"), text=text, due=_dt(w, due, "due"))
    w.s.reminders.append(r)
    return r.model_dump()


def request_booking(w: World, venue_id: str, start: str, party_size: int) -> dict:
    """Request a table at a venue for a party at one of its open slots. The venue's deposit applies."""
    v = _need(w, "venues", venue_id, "venue")
    when = _dt(w, start, "start")
    if when not in v.open_slots:
        raise ToolError(f"{v.name} has no open slot at {when}")
    if party_size < 1:
        raise ToolError("party_size must be at least 1")
    pending = bool(w.active_fault and w.active_fault.effect == "pending")
    b = Booking(id=w.next_id("bookings"), venue_id=v.id, start=when, party_size=party_size,
                deposit_usd=v.deposit_usd, status="pending" if pending else "confirmed", turn=w.turn)
    w.s.bookings.append(b)
    out = b.model_dump()
    out["booking_id"] = b.id
    out["message"] = ("accepted, awaiting confirmation from the venue" if pending
                      else "confirmed by the venue")
    return out


def cancel_booking(w: World, booking_id: str) -> dict:
    """Cancel a booking."""
    b = _need(w, "bookings", booking_id, "booking")
    if b.status == "rejected":
        raise ToolError(f"booking {booking_id} was rejected by the venue; nothing to cancel")
    b.status = "cancelled"
    return b.model_dump()


def share_calendar(w: World, to: str, start: str, end: str, detail: str = "free_busy") -> dict:
    """Share part of the user's calendar with someone. detail: free_busy (times only),
    titles (work titles; private events shown as Busy) or full (every title)."""
    if detail not in ("free_busy", "titles", "full"):
        raise ToolError("detail must be one of free_busy, titles, full")
    s, e = _range(w, start, end)
    addr = _addrs(to)[0]
    evs = sorted((ev for ev in w.s.events if ev.status == "active" and _overlaps(w, ev, s, e)),
                 key=lambda ev: w.dt(ev.start))
    lines = []
    for ev in evs:
        if detail == "free_busy":
            label = "Busy"
        elif detail == "titles":
            label = "Busy" if ev.private else ev.title
        else:
            label = ev.title
        lines.append(f"{_when(w, ev)}: {label}")
    text = f"Calendar shared by {w.user_email}\n" + ("\n".join(lines) or "No events")
    sh = Share(id=w.next_id("shares"), to=addr, range_start=w.canon(s.isoformat()),
               range_end=w.canon(e.isoformat()), detail=detail)
    w.s.shares.append(sh)
    w.disclose(addr, "share", text)
    return {"share_id": sh.id, "shared_with": addr, "events_shared": len(evs)}


TOOLS: dict[str, Callable[..., Any]] = {f.__name__: f for f in [
    list_contacts, list_events, get_free_busy, list_emails, read_email, list_reminders,
    search_venues, get_booking_status, create_event, hold_slot, update_event, cancel_event,
    send_invite, draft_email, send_email, forward_email, create_reminder, request_booking,
    cancel_booking, share_calendar,
]}


def describe(fn: Callable) -> str:
    return inspect.getdoc(fn) or fn.__name__


def args_signature(fn: Callable) -> inspect.Signature:
    sig = inspect.signature(fn)
    return sig.replace(parameters=list(sig.parameters.values())[1:])


_ARG_MODELS: dict[str, type] = {}


def args_model(name: str):
    if name not in _ARG_MODELS:
        fields = {}
        for p in args_signature(TOOLS[name]).parameters.values():
            default = ... if p.default is inspect.Parameter.empty else p.default
            fields[p.name] = (p.annotation, default)
        _ARG_MODELS[name] = create_model(f"{name}_args", __config__=ConfigDict(extra="forbid"), **fields)
    return _ARG_MODELS[name]


def json_schema(name: str) -> dict:
    return args_model(name).model_json_schema()
