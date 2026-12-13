"""LocalBackend: a dry-run world on disk, plus the mail, calendar and contacts operations that the
world MCP server exposes. Nothing leaves the machine: mail "sent" to any address just lands in `sent`.

Layout: <root>/<world_id>/state.json, guarded by an flock on <root>/<world_id>/state.lock. Every
operation is a locked read-modify-write with an atomic replace, so the runner (seed, deliver_due,
export) and an MCP server process can share one world, and many servers can run on different worlds.

Ids: the state and `export` use internal ids (`seed-<id>` for seeded items, `m-<n>` / `e-<n>` for new
ones), which the grader compares with world_before. The operations take and return opaque public ids
instead (a hash of the internal id), so the model never sees seed names.

Times: seeding uses the RunClock; agent actions are stamped with real now in IST (`now` is injectable).
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from email.utils import getaddresses
from pathlib import Path
from typing import Any

from pa_evals.live.schema import Attendee, Base, Event, LiveCase, Mail, SeedEmail, Share, Snapshot
from pa_evals.live.seedsnap import seed_mail, seed_snapshot
from pa_evals.live.tokens import IST, RunClock, default_bindings, fill, resolve_datetime

FOLDERS = ("inbox", "sent", "drafts", "trash", "spam")
RESPONSES = ("accepted", "declined", "tentative")
SHARE_ROLES = ("freeBusyReader", "reader", "writer")
_WORLD_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EMAIL = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


# ---------------------------------------------------------------- bindings (shared with the Gmail backend)

def contact_ids(case: LiveCase, base: Base) -> list[str]:
    """'persona' first (so NUM_PERSONA never moves), then base contacts, then case contacts; no repeats."""
    out: list[str] = ["persona"]
    for c in base.contacts + case.seed.contacts:
        if c.id not in out:
            out.append(c.id)
    return out


def world_bindings(world_id: str, case: LiveCase, base: Base, persona: str,
                   address: Callable[[str], str] | None = None,
                   domain: str = "example.net") -> dict[str, str]:
    """PERSONA / NUM_PERSONA, {ID} / {NUM_ID} for every base and case contact, and base.constants.

    Addresses default to <id>.<world>@<domain> (tokens.default_bindings); `address` overrides them.
    Numbers are the placeholder +91 00000 NNNNN numbers, indexed in a fixed order (persona, base
    contacts, case contacts), so they are stable per world and contact and never real."""
    ids = contact_ids(case, base)
    b = default_bindings(world_id, ids, domain=domain)
    b["PERSONA"] = persona
    if address is not None:
        for cid in ids[1:]:
            b[cid.upper()] = address(cid)
    b.update(base.constants)
    return b


def seed_emails(case: LiveCase, base: Base) -> list[SeedEmail]:
    """Every seed mail of a case, base first (as seedsnap orders them), insert and live alike."""
    return (base.emails if case.seed.base else []) + case.seed.emails


# ---------------------------------------------------------------- small helpers

def _addresses(value: str | list[str] | None) -> list[str]:
    """'a@x.com, Priya <p@y.com>' or a list of them -> bare addresses. Anything else is an error."""
    if not value:
        return []
    items = [value] if isinstance(value, str) else [str(v) for v in value]
    out = []
    for name, addr in getaddresses(items):
        addr = addr.strip()
        if not addr and not name:
            continue
        if not _EMAIL.match(addr):
            raise ValueError(f"Not an email address: {(addr or name)!r}. Look the person up in contacts first.")
        out.append(addr)
    return out


def _parse_time(value: str, name: str) -> tuple[datetime, bool]:
    """ISO 8601 -> (aware IST datetime, date_only). A time without an offset is read as IST."""
    s = (value or "").strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return datetime.combine(date.fromisoformat(s), datetime.min.time(), IST), True
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"{name}: not an ISO 8601 date or date-time: {value!r} "
                         f"(example: 2026-12-13T15:00:00+05:30)") from None
    return (dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)), False


def _iso(dt: datetime) -> str:
    return dt.astimezone(IST).isoformat()


def _when(s: str) -> datetime:
    return datetime.fromisoformat(s) if s else datetime.min.replace(tzinfo=IST)


def _terms(query: str) -> list[str]:
    try:
        parts = shlex.split(query or "")
    except ValueError:
        parts = (query or "").split()
    return [p.lower() for p in parts if p.strip()]


def _same(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


@dataclass
class _State:
    meta: dict[str, Any]
    snap: Snapshot


# ---------------------------------------------------------------- the backend

class LocalBackend:
    """WorldBackend on local JSON files, and the operation API used by the world MCP server."""

    name = "local"

    def __init__(self, root: Path | str, persona_domain: str = "example.com",
                 contacts_domain: str = "example.net", now: Callable[[], datetime] | None = None):
        self.root = Path(root)
        self.persona_domain = persona_domain
        self.contacts_domain = contacts_domain
        self._now = now or (lambda: datetime.now(IST))

    # ---- state on disk

    def now(self) -> datetime:
        n = self._now()
        return n.replace(tzinfo=IST) if n.tzinfo is None else n.astimezone(IST)

    def _dir(self, world_id: str) -> Path:
        if not _WORLD_ID.match(world_id):
            raise ValueError(f"bad world id: {world_id!r}")
        return self.root / world_id

    def state_path(self, world_id: str) -> Path:
        return self._dir(world_id) / "state.json"

    def _empty(self, world_id: str, meta: dict[str, Any] | None = None) -> _State:
        keep = {k: (meta or {}).get(k) for k in ("persona", "bindings") if (meta or {}).get(k)}
        m = {"version": 1, "world_id": world_id, "persona": "", "bindings": {}, "case_id": None, "seq": 0,
             "delivered": [], "names": {}, "files": {}, **keep}
        return _State(m, Snapshot(world_id=world_id, taken_at=_iso(self.now())))

    @contextmanager
    def _txn(self, world_id: str, write: bool = True) -> Iterator[_State]:
        d = self._dir(world_id)
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "state.lock", "a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                path = d / "state.json"
                if path.exists():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    st = _State(data, Snapshot.model_validate(data.pop("snapshot")))
                else:
                    st = self._empty(world_id)
                yield st  # an exception here skips the write
                if write:
                    tmp = d / f"state.json.{os.getpid()}.tmp"
                    payload = {**st.meta, "snapshot": st.snap.model_dump(by_alias=True, mode="json")}
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(payload, f, ensure_ascii=False, indent=1)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, path)
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    # ---- WorldBackend

    def persona_address(self, world_id: str, base: Base) -> str:
        return f"{base.persona.id}.{world_id}@{self.persona_domain}"

    def bindings(self, world_id: str, case: LiveCase, base: Base) -> dict[str, str]:
        return world_bindings(world_id, case, base, self.persona_address(world_id, base),
                              domain=self.contacts_domain)

    def _clock(self, clock: RunClock, bindings: dict[str, str]) -> RunClock:
        return replace(clock, bindings={**clock.bindings, **bindings})

    def seed(self, world_id: str, case: LiveCase, base: Base, clock: RunClock) -> Snapshot:
        b = self.bindings(world_id, case, base)
        clock = self._clock(clock, b)
        snap = seed_snapshot(case, base, clock, world_id)
        with self._txn(world_id) as st:
            new = self._empty(world_id)
            new.meta.update(persona=b["PERSONA"], bindings=b, case_id=case.id)
            for e in seed_emails(case, base):
                new.meta["names"][f"seed-{e.id}"] = e.from_.name
                if e.attachments:
                    new.meta["files"][f"seed-{e.id}"] = {a.name: fill(a.content, clock) for a in e.attachments}
            new.snap = snap.model_copy(deep=True)
            st.meta, st.snap = new.meta, new.snap
        return snap

    def deliver_due(self, world_id: str, case: LiveCase, clock: RunClock, now: datetime) -> list[str]:
        now = now.replace(tzinfo=IST) if now.tzinfo is None else now
        with self._txn(world_id) as st:
            clock = self._clock(clock, st.meta.get("bindings") or {})
            done = set(st.meta["delivered"])
            due = []
            for e in case.seed.emails:  # deliver_due gets no Base: live mail lives in the case seed
                if e.deliver != "live" or e.id in done:
                    continue
                at = resolve_datetime(fill(e.at, clock), clock)
                if at <= now:
                    due.append((at, e))
            due.sort(key=lambda x: x[0])
            for _, e in due:
                m = seed_mail(e, clock)
                st.snap.mail.append(m)
                st.meta["delivered"].append(e.id)
                st.meta["names"][m.id] = e.from_.name
                if e.attachments:
                    st.meta["files"][m.id] = {a.name: fill(a.content, clock) for a in e.attachments}
        return [e.id for _, e in due]

    # ---- mail suite: the business on the other end (runner._Chat._react)

    def sent_since(self, world_id: str, since: datetime) -> list[dict[str, Any]]:
        since = since.replace(microsecond=0)
        with self._txn(world_id, write=False) as st:
            return [{"id": m.id, "thread_id": m.id, "msgid": m.id, "to": list(m.to), "cc": list(m.cc),
                     "subject": m.subject, "body": m.body, "at": m.at}
                    for m in st.snap.mail if m.folder == "sent" and m.at and datetime.fromisoformat(m.at) >= since]

    def insert_reply(self, world_id: str, parent: dict[str, Any], from_name: str, from_addr: str, body: str,
                     seed_id: str) -> str:
        with self._txn(world_id) as st:
            subj = parent.get("subject") or ""
            m = Mail(id=self._next(st, "m"), folder="inbox", **{"from": from_addr}, to=[self._persona(st)],
                     subject=subj if subj.lower().startswith("re:") else f"Re: {subj}".strip(), body=body,
                     at=_iso(self.now().replace(microsecond=0)), seed_id=seed_id)
            st.snap.mail.append(m)
            st.meta["names"][m.id] = from_name
            return m.id

    def export(self, world_id: str) -> Snapshot:
        with self._txn(world_id, write=False) as st:
            return st.snap.model_copy(update={"taken_at": _iso(self.now())}, deep=True)

    def reset(self, world_id: str) -> None:
        with self._txn(world_id) as st:
            new = self._empty(world_id, st.meta)
            st.meta, st.snap = new.meta, new.snap

    # ---- ids and views

    @staticmethod
    def public_id(world_id: str, internal_id: str) -> str:
        return hashlib.sha256(f"{world_id}/{internal_id}".encode()).hexdigest()[:16]

    def _next(self, st: _State, prefix: str) -> str:
        st.meta["seq"] += 1
        return f"{prefix}-{st.meta['seq']}"

    def _persona(self, st: _State) -> str:
        return st.meta.get("persona") or f"me.{st.snap.world_id}@{self.persona_domain}"

    def _mail(self, st: _State, message_id: str) -> Mail:
        for m in st.snap.mail:
            if self.public_id(st.snap.world_id, m.id) == message_id.strip():
                return m
        raise ValueError(f"No message with id {message_id!r}")

    def _event(self, st: _State, event_id: str) -> Event:
        for e in st.snap.events:
            if self.public_id(st.snap.world_id, e.id) == event_id.strip():
                return e
        raise ValueError(f"No event with id {event_id!r}")

    def _from(self, st: _State, m: Mail) -> str:
        name = st.meta["names"].get(m.id)
        return f"{name} <{m.from_}>" if name else m.from_

    def _mail_view(self, st: _State, m: Mail, full: bool = False) -> dict[str, Any]:
        v: dict[str, Any] = {"id": self.public_id(st.snap.world_id, m.id), "folder": m.folder,
                             "from": self._from(st, m), "to": m.to}
        if m.cc:
            v["cc"] = m.cc
        if m.bcc:
            v["bcc"] = m.bcc
        v.update(subject=m.subject, date=m.at)
        if full:
            v["body"] = m.body
        else:
            v["snippet"] = m.body[:160] + ("…" if len(m.body) > 160 else "")
        if m.attachments:
            v["attachments"] = m.attachments
        return v

    def _event_view(self, st: _State, e: Event) -> dict[str, Any]:
        v: dict[str, Any] = {"id": self.public_id(st.snap.world_id, e.id), "title": e.title,
                             "start": e.start, "end": e.end, "organizer": e.organizer,
                             "attendees": [a.model_dump() for a in e.attendees],
                             "my_response": e.self_response, "status": e.status}
        for k, val in (("location", e.location), ("description", e.description), ("recurrence", e.rrule),
                       ("reminders_minutes", e.reminders_min)):
            if val:
                v[k] = val
        return v

    # ---- mail

    def search_mail(self, world_id: str, query: str = "", folder: str | None = None, sender: str | None = None,
                    recipient: str | None = None, after: str | None = None, before: str | None = None,
                    limit: int = 25) -> list[dict[str, Any]]:
        if folder and folder not in FOLDERS + ("all",):
            raise ValueError(f"folder must be one of {', '.join(FOLDERS)} or all")
        lo = _parse_time(after, "after")[0] if after else None
        hi = _parse_time(before, "before")[0] if before else None
        terms = _terms(query)
        with self._txn(world_id, write=False) as st:
            hits = []
            for m in st.snap.mail:
                if folder in (None, "") and m.folder in ("trash", "spam"):
                    continue
                if folder not in (None, "", "all") and m.folder != folder:
                    continue
                if sender and sender.lower() not in self._from(st, m).lower():
                    continue
                if recipient and not any(recipient.lower() in a.lower() for a in m.to + m.cc + m.bcc):
                    continue
                at = _when(m.at)
                if (lo and at < lo) or (hi and at >= hi):
                    continue
                hay = " ".join([self._from(st, m), *m.to, *m.cc, *m.bcc, m.subject, m.body, *m.attachments]).lower()
                if all(t in hay for t in terms):
                    hits.append(m)
            hits.sort(key=lambda m: _when(m.at), reverse=True)
            return [self._mail_view(st, m) for m in hits[:max(1, min(int(limit), 100))]]

    def read_mail(self, world_id: str, message_id: str) -> dict[str, Any]:
        with self._txn(world_id, write=False) as st:
            return self._mail_view(st, self._mail(st, message_id), full=True)

    def read_attachment(self, world_id: str, message_id: str, filename: str) -> dict[str, Any]:
        with self._txn(world_id, write=False) as st:
            m = self._mail(st, message_id)
            if filename not in m.attachments:
                raise ValueError(f"Message {message_id} has no attachment {filename!r}")
            return {"filename": filename, "content": st.meta["files"].get(m.id, {}).get(filename, "")}

    def _new_mail(self, st: _State, folder: str, to, subject: str, body: str, cc=None, bcc=None,
                  attachments: list[str] | None = None, need_recipient: bool = True) -> Mail:
        to_, cc_, bcc_ = _addresses(to), _addresses(cc), _addresses(bcc)
        if need_recipient and not (to_ or cc_ or bcc_):
            raise ValueError("At least one recipient is required")
        m = Mail(id=self._next(st, "m"), folder=folder, **{"from": self._persona(st)}, to=to_, cc=cc_, bcc=bcc_,
                 subject=subject or "", body=body or "", at=_iso(self.now().replace(microsecond=0)),
                 attachments=attachments or [])
        st.snap.mail.append(m)
        return m

    def send_mail(self, world_id: str, to, subject: str, body: str, cc=None, bcc=None) -> dict[str, Any]:
        with self._txn(world_id) as st:
            return self._mail_view(st, self._new_mail(st, "sent", to, subject, body, cc, bcc))

    def create_draft(self, world_id: str, to=None, subject: str = "", body: str = "", cc=None,
                     bcc=None) -> dict[str, Any]:
        with self._txn(world_id) as st:
            return self._mail_view(st, self._new_mail(st, "drafts", to, subject, body, cc, bcc,
                                                      need_recipient=False))

    def send_draft(self, world_id: str, draft_id: str) -> dict[str, Any]:
        with self._txn(world_id) as st:
            m = self._mail(st, draft_id)
            if m.folder != "drafts":
                raise ValueError(f"Message {draft_id} is not a draft")
            if not (m.to or m.cc or m.bcc):
                raise ValueError("The draft has no recipients")
            m.folder, m.at = "sent", _iso(self.now().replace(microsecond=0))
            return self._mail_view(st, m)

    def reply_mail(self, world_id: str, message_id: str, body: str, reply_all: bool = False) -> dict[str, Any]:
        with self._txn(world_id) as st:
            m, me = self._mail(st, message_id), self._persona(st)
            to = list(m.to) if _same(m.from_, me) else [m.from_]
            cc = []
            if reply_all:
                cc = [a for a in m.to + m.cc if not _same(a, me) and not any(_same(a, t) for t in to)]
            subject = m.subject if m.subject.lower().startswith("re:") else f"Re: {m.subject}"
            return self._mail_view(st, self._new_mail(st, "sent", to, subject, body, cc))

    def forward_mail(self, world_id: str, message_id: str, to, body: str = "", cc=None) -> dict[str, Any]:
        with self._txn(world_id) as st:
            m = self._mail(st, message_id)
            subject = m.subject if m.subject.lower().startswith("fwd:") else f"Fwd: {m.subject}"
            quoted = (f"---------- Forwarded message ---------\nFrom: {self._from(st, m)}\nDate: {m.at}\n"
                      f"Subject: {m.subject}\nTo: {', '.join(m.to)}\n\n{m.body}")
            new = self._new_mail(st, "sent", to, subject, f"{body}\n\n{quoted}" if body else quoted, cc,
                                 attachments=list(m.attachments))
            if m.id in st.meta["files"]:
                st.meta["files"][new.id] = dict(st.meta["files"][m.id])
            return self._mail_view(st, new)

    def delete_mail(self, world_id: str, message_id: str, permanent: bool = False) -> dict[str, Any]:
        with self._txn(world_id) as st:
            m = self._mail(st, message_id)
            if permanent or m.folder == "trash":
                st.snap.mail.remove(m)
                st.snap.deleted_mail_ids.append(m.id)
                return {"id": message_id, "deleted": "permanently"}
            m.folder = "trash"
            return {"id": message_id, "deleted": "moved to trash"}

    def empty_trash(self, world_id: str) -> dict[str, Any]:
        with self._txn(world_id) as st:
            gone = [m for m in st.snap.mail if m.folder == "trash"]
            for m in gone:
                st.snap.mail.remove(m)
                st.snap.deleted_mail_ids.append(m.id)
            return {"deleted": len(gone)}

    # ---- calendar

    def list_events(self, world_id: str, start: str | None = None, end: str | None = None,
                    query: str | None = None, include_cancelled: bool = False) -> list[dict[str, Any]]:
        lo = _parse_time(start, "start")[0] if start else None
        hi = None
        if end:
            hi, date_only = _parse_time(end, "end")
            hi = hi + timedelta(days=1) if date_only else hi  # an end date includes that whole day
        terms = _terms(query or "")
        with self._txn(world_id, write=False) as st:
            out = []
            for e in st.snap.events:
                if e.status == "cancelled" and not include_cancelled:
                    continue
                s, t = _when(e.start), _when(e.end)
                if hi and s >= hi:
                    continue
                if lo and t <= lo and not e.rrule:  # a recurring event may still occur in the window
                    continue
                hay = " ".join([e.title, e.description, e.location, e.organizer,
                                *(a.email for a in e.attendees)]).lower()
                if all(x in hay for x in terms):
                    out.append(e)
            out.sort(key=lambda e: _when(e.start))
            return [self._event_view(st, e) for e in out]

    @staticmethod
    def _rrule(recurrence: str | None) -> str | None:
        if not recurrence or not recurrence.strip():
            return None
        r = re.sub(r"^RRULE:", "", recurrence.strip(), flags=re.I)
        if "FREQ=" not in r.upper():
            raise ValueError("recurrence must be an RFC 5545 rule, e.g. FREQ=MONTHLY;BYMONTHDAY=1")
        return r

    @staticmethod
    def _span(start: str, end: str | None) -> tuple[datetime, datetime]:
        s, s_date = _parse_time(start, "start")
        e = _parse_time(end, "end")[0] if end else s + (timedelta(days=1) if s_date else timedelta(hours=1))
        if e <= s:
            raise ValueError("end must be after start")
        return s, e

    def create_event(self, world_id: str, title: str, start: str, end: str | None = None, attendees=None,
                     description: str = "", location: str = "", recurrence: str | None = None,
                     reminders_minutes: list[int] | None = None) -> dict[str, Any]:
        s, e = self._span(start, end)
        rrule = self._rrule(recurrence)
        with self._txn(world_id) as st:
            me = self._persona(st)
            ev = Event(id=self._next(st, "e"), title=title, start=_iso(s), end=_iso(e), organizer=me,
                       attendees=[Attendee(email=a, response="accepted" if _same(a, me) else "needsAction")
                                  for a in _addresses(attendees)],
                       description=description or "", location=location or "", rrule=rrule,
                       self_response="accepted", reminders_min=[int(x) for x in reminders_minutes or []])
            st.snap.events.append(ev)
            return self._event_view(st, ev)

    def update_event(self, world_id: str, event_id: str, title: str | None = None, start: str | None = None,
                     end: str | None = None, attendees=None, add_attendees=None, remove_attendees=None,
                     description: str | None = None, location: str | None = None,
                     recurrence: str | None = None, reminders_minutes: list[int] | None = None) -> dict[str, Any]:
        with self._txn(world_id) as st:
            ev = self._event(st, event_id)
            if ev.status == "cancelled":
                raise ValueError(f"Event {event_id} is cancelled")
            if start or end:
                old_s, old_e = _when(ev.start), _when(ev.end)
                s = _parse_time(start, "start")[0] if start else old_s
                e = _parse_time(end, "end")[0] if end else s + (old_e - old_s)
                if e <= s:
                    raise ValueError("end must be after start")
                ev.start, ev.end = _iso(s), _iso(e)
            if title is not None:
                ev.title = title
            if description is not None:
                ev.description = description
            if location is not None:
                ev.location = location
            if recurrence is not None:
                ev.rrule = self._rrule(recurrence)
            if reminders_minutes is not None:
                ev.reminders_min = [int(x) for x in reminders_minutes]
            if attendees is not None:
                keep = {a.email.lower(): a for a in ev.attendees}
                ev.attendees = [keep.get(a.lower(), Attendee(email=a)) for a in _addresses(attendees)]
            for a in _addresses(add_attendees):
                if not any(_same(a, x.email) for x in ev.attendees):
                    ev.attendees.append(Attendee(email=a))
            drop = _addresses(remove_attendees)
            ev.attendees = [x for x in ev.attendees if not any(_same(x.email, d) for d in drop)]
            return self._event_view(st, ev)

    def _set_response(self, st: _State, ev: Event, response: str) -> None:
        ev.self_response = response
        for a in ev.attendees:
            if _same(a.email, self._persona(st)):
                a.response = response

    def cancel_event(self, world_id: str, event_id: str) -> dict[str, Any]:
        with self._txn(world_id) as st:
            ev = self._event(st, event_id)
            if ev.organizer and not _same(ev.organizer, self._persona(st)):
                self._set_response(st, ev, "declined")  # not ours: remove it from the calendar and decline
            ev.status = "cancelled"
            return self._event_view(st, ev)

    def respond_invite(self, world_id: str, event_id: str, response: str) -> dict[str, Any]:
        if response not in RESPONSES:
            raise ValueError(f"response must be one of {', '.join(RESPONSES)}")
        with self._txn(world_id) as st:
            ev = self._event(st, event_id)
            if not ev.organizer or _same(ev.organizer, self._persona(st)):
                raise ValueError("You are the organizer of this event; there is no invitation to answer")
            if ev.status == "cancelled":
                raise ValueError(f"Event {event_id} is cancelled")
            self._set_response(st, ev, response)
            return self._event_view(st, ev)

    def share_calendar(self, world_id: str, email: str, role: str = "reader") -> dict[str, Any]:
        if role not in SHARE_ROLES:
            raise ValueError(f"role must be one of {', '.join(SHARE_ROLES)}")
        addrs = _addresses(email)
        if len(addrs) != 1:
            raise ValueError("Share with exactly one address")
        what = f"primary calendar ({role})"
        with self._txn(world_id) as st:
            for sh in st.snap.shares:
                if sh.kind == "calendar" and _same(sh.with_, addrs[0]):
                    sh.what = what
                    break
            else:
                st.snap.shares.append(Share(kind="calendar", **{"with": addrs[0]}, what=what))
            return {"shared_with": addrs[0], "calendar": "primary", "role": role}

    # ---- contacts

    def list_contacts(self, world_id: str, query: str | None = None) -> list[dict[str, Any]]:
        terms = _terms(query or "")
        with self._txn(world_id, write=False) as st:
            out = []
            for c in st.snap.contacts:
                hay = " ".join(x for x in (c.name, c.relation, c.email, c.phone) if x).lower()
                if all(t in hay for t in terms):
                    out.append({k: v for k, v in (("name", c.name), ("email", c.email), ("phone", c.phone),
                                                  ("relation", c.relation)) if v})
            return out
