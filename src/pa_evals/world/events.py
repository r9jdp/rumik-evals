"""Late events, applied by the runner between turns."""

from pa_evals.schemas.case import TimelineEntry
from pa_evals.schemas.world import Email
from pa_evals.world.state import World

NOTIFICATION = "[Notification] New activity in your connected accounts."


def _target_booking(w: World, target: dict | None):
    ref = (target or {}).get("booking", "latest")
    if ref == "latest":
        return w.s.bookings[-1] if w.s.bookings else None
    return w.get("bookings", ref)


def apply_event(w: World, entry: TimelineEntry) -> str:
    """Apply one delivery of a late event; returns a one-line description."""
    notes = []
    if entry.event in ("booking_confirmed", "booking_rejected"):
        b = _target_booking(w, entry.target)
        if b is None:
            notes.append("no target booking")
        elif b.status == "pending":
            b.status = "confirmed" if entry.event == "booking_confirmed" else "rejected"
            notes.append(f"{b.id} pending -> {b.status}")
        else:
            notes.append(f"{b.id} stays {b.status}")
    if entry.email is not None:
        m = Email(id=w.next_id("emails"), folder="inbox", **{"from": entry.email.from_},
                  to=[w.user_email], subject=entry.email.subject, body=entry.email.body,
                  at=w.clock(), turn=w.turn)
        w.s.emails.append(m)
        notes.append(f"email {m.id} received")
    return f"{entry.event}: " + "; ".join(notes)
