"""Seed -> Snapshot: what a world looks like right after seeding a case (no live deliveries yet).

Shared by the local world backend (dry run), the fixtures and the grader, so all three agree on
ids, addresses and times. Pure: no I/O, no clock.
"""

from __future__ import annotations

from datetime import datetime

from pa_evals.live.schema import Base, Event, LiveCase, Mail, SeedEmail, SeedEvent, Snapshot
from pa_evals.live.tokens import RunClock, fill, resolve_datetime


def _addr(x: str, clock: RunClock) -> str:
    return clock.bindings["PERSONA"] if x == "persona" else fill(x, clock)


def seed_mail(e: SeedEmail, clock: RunClock) -> Mail:
    return Mail(id=f"seed-{e.id}", folder=e.folder, **{"from": fill(e.from_.email, clock)},
                to=[_addr(t, clock) for t in e.to], cc=[_addr(t, clock) for t in e.cc],
                subject=fill(e.subject, clock), body=fill(e.body, clock),
                at=resolve_datetime(fill(e.at, clock), clock).isoformat(),
                attachments=[a.name for a in e.attachments], seed_id=e.id)


def seed_event(e: SeedEvent, clock: RunClock) -> Event:
    return Event(id=f"seed-{e.id}", title=fill(e.title, clock),
                 start=resolve_datetime(fill(e.start, clock), clock).isoformat(),
                 end=resolve_datetime(fill(e.end, clock), clock).isoformat(),
                 organizer=_addr(e.organizer, clock),
                 attendees=[{"email": _addr(a, clock), "response": "needsAction"} for a in e.attendees],
                 description=fill(e.description, clock), location=fill(e.location, clock), rrule=e.rrule,
                 self_response=e.response if e.organizer != "persona" else "accepted", seed_id=e.id)


def seed_snapshot(case: LiveCase, base: Base, clock: RunClock, world_id: str,
                  taken_at: datetime | None = None, include_live: bool = False) -> Snapshot:
    """The world after seeding: base + case mail and events. Live-delivery mails are left out
    unless include_live (the grader's 'what the agent could have seen by the end' view)."""
    emails = (base.emails if case.seed.base else []) + case.seed.emails
    events = (base.events if case.seed.base else []) + case.seed.events
    contacts = [c.model_copy(update={"email": fill(c.email, clock) if c.email else None,
                                     "phone": fill(c.phone, clock) if c.phone else None})
                for c in (base.contacts if case.seed.base else []) + case.seed.contacts]
    return Snapshot(world_id=world_id, taken_at=(taken_at or clock.send_time).isoformat(),
                    mail=[seed_mail(e, clock) for e in emails if include_live or e.deliver == "insert"],
                    events=[seed_event(e, clock) for e in events], contacts=contacts)
