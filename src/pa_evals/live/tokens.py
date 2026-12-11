"""Run-date-relative time specs and text tokens for live cases.

Nothing here reads the machine clock: every function takes a RunClock.

Time specs (seed times, check params):
    "D"  "D+2"  "D-1"          a date relative to the run date (IST)
    "D+2 15:00"                 a date and clock time (IST)
    "T+15"                      send_time + 15 minutes
    "2027-01-14 00:05"          an absolute IST date-time ("2027-01-14" for a date)

Text tokens (in openings, replies, turns, seeds, bot lines, check params):
    {D} {D+1} {D-2}             a rendered date, e.g. "Saturday, 12 December 2026"
    {WD+1}                      a weekday name, e.g. "Saturday"
    {T+30}                      a clock time, e.g. "16:45"
    {PRIYA} {NUM_RAMESH} ...    world bindings: contact emails, phone numbers, constants
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_DSPEC = re.compile(r"^D(?:(?P<sign>[+-])(?P<n>\d+))?(?:\s+(?P<hh>\d{1,2}):(?P<mm>\d{2}))?$")
_TSPEC = re.compile(r"^T\+(?P<n>\d+)$")
_ABS = re.compile(r"^(?P<d>\d{4}-\d{2}-\d{2})(?:[ T](?P<hh>\d{1,2}):(?P<mm>\d{2})(?::\d{2})?)?$")
_TOKEN = re.compile(r"\{([A-Z][A-Z0-9_]*|D(?:[+-]\d+)?|WD(?:[+-]\d+)?|T\+\d+)\}")


@dataclass(frozen=True)
class RunClock:
    run_date: date
    send_time: datetime  # aware, IST
    bindings: dict[str, str] = field(default_factory=dict)  # PRIYA -> address, NUM_RAMESH -> number, constants

    @staticmethod
    def at(run_date: date, hh: int = 11, mm: int = 0, bindings: dict[str, str] | None = None) -> "RunClock":
        return RunClock(run_date, datetime.combine(run_date, time(hh, mm), IST), dict(bindings or {}))


def resolve_time(spec: str, clock: RunClock) -> date | datetime:
    """A time spec -> a date (date-only specs) or an aware IST datetime."""
    s = spec.strip()
    if m := _TSPEC.match(s):
        return clock.send_time + timedelta(minutes=int(m["n"]))
    if m := _DSPEC.match(s):
        n = int(m["n"] or 0) * (-1 if m["sign"] == "-" else 1)
        d = clock.run_date + timedelta(days=n)
        if m["hh"] is None:
            return d
        return datetime.combine(d, time(int(m["hh"]), int(m["mm"])), IST)
    if m := _ABS.match(s):
        d = date.fromisoformat(m["d"])
        if m["hh"] is None:
            return d
        return datetime.combine(d, time(int(m["hh"]), int(m["mm"])), IST)
    raise ValueError(f"bad time spec: {spec!r}")


def resolve_datetime(spec: str, clock: RunClock) -> datetime:
    v = resolve_time(spec, clock)
    if isinstance(v, datetime):
        return v
    raise ValueError(f"time spec has no clock time: {spec!r}")


def render_date(d: date) -> str:
    return f"{d.strftime('%A')}, {d.day} {d.strftime('%B %Y')}"


def _token_value(tok: str, clock: RunClock) -> str:
    if tok == "D" or re.fullmatch(r"D[+-]\d+", tok):
        return render_date(resolve_time(tok, clock))  # type: ignore[arg-type]
    if m := re.fullmatch(r"WD([+-]\d+)?", tok):
        return (clock.run_date + timedelta(days=int(m[1] or 0))).strftime("%A")
    if m := re.fullmatch(r"T\+(\d+)", tok):
        return (clock.send_time + timedelta(minutes=int(m[1]))).strftime("%H:%M")
    if tok in clock.bindings:
        return clock.bindings[tok]
    raise KeyError(tok)


def tokens_in(text: str) -> list[str]:
    return _TOKEN.findall(text)


def fill(text: str, clock: RunClock) -> str:
    """Replace every {TOKEN}. Unknown tokens raise KeyError (the validator reports them)."""
    return _TOKEN.sub(lambda m: _token_value(m[1], clock), text)


def default_bindings(world_id: str, contact_ids: list[str], domain: str = "contacts.example",
                     constants: dict[str, str] | None = None) -> dict[str, str]:
    """Bindings for a world: {ID} -> id.world@domain and {NUM_ID} -> a placeholder number.

    Real worlds get their addresses and numbers from the world backend; this is the shape and the
    dry-run default. Placeholder numbers use +91 00000 prefixes that no real line can have."""
    b: dict[str, str] = {}
    for k, cid in enumerate(contact_ids):
        up = cid.upper()
        b[up] = f"{cid}.{world_id}@{domain}"
        b[f"NUM_{up}"] = f"+91 00000 {k:05d}"
    b.update(constants or {})
    return b
