"""Run-date-relative time specs and text tokens for live cases.

Nothing here reads the machine clock: every function takes a RunClock.

Time specs (seed times, check params):
    "D"  "D+2"  "D-1"          a date relative to the run date (IST)
    "D+2 15:00"                 a date and clock time (IST)
    "T+15"                      send_time + 15 minutes
    "2027-01-14 00:05"          an absolute IST date-time ("2027-01-14" for a date)
    "D+5wd"                     5 working days (Mon-Fri) after the run date
    "EOM"  "EOM+1"              the last day of the run month; the day after it
    "SAT2"                      the 2nd Saturday of the run month

Text tokens (in openings, replies, turns, seeds, bot lines, check params):
    {D} {D+1} {D-2}             a rendered date, e.g. "Saturday, 12 December 2026"
    {WD+1}                      a weekday name, e.g. "Saturday"
    {T+30}                      a clock time, e.g. "16:45"
    {DATE:EOM} {WEEKDAY:SAT2}   a rendered date, weekday, day number ({DAY:..}) or month name ({MONTH:..})
                                for any time spec
    {PRIYA} {NUM_RAMESH} ...    world bindings: contact emails, phone numbers, constants
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

_DSPEC = re.compile(r"^D(?:(?P<sign>[+-])(?P<n>\d+)(?P<wd>wd)?)?(?:\s+(?P<hh>\d{1,2}):(?P<mm>\d{2}))?$")
_EOM = re.compile(r"^EOM(?:(?P<sign>[+-])(?P<n>\d+))?(?:\s+(?P<hh>\d{1,2}):(?P<mm>\d{2}))?$")
_SAT = re.compile(r"^SAT(?P<k>[1-5])(?:\s+(?P<hh>\d{1,2}):(?P<mm>\d{2}))?$")
_TSPEC = re.compile(r"^T\+(?P<n>\d+)$")
_ABS = re.compile(r"^(?P<d>\d{4}-\d{2}-\d{2})(?:[ T](?P<hh>\d{1,2}):(?P<mm>\d{2})(?::\d{2})?)?$")
_TOKEN = re.compile(r"\{([A-Z][A-Z0-9_]*|D(?:[+-]\d+)?|WD(?:[+-]\d+)?|T\+\d+|(?:DATE|WEEKDAY|DAY|MONTH):[^{}]+)\}")


@dataclass(frozen=True)
class RunClock:
    run_date: date
    send_time: datetime  # aware, IST
    bindings: dict[str, str] = field(default_factory=dict)  # PRIYA -> address, NUM_RAMESH -> number, constants

    @staticmethod
    def at(run_date: date, hh: int = 11, mm: int = 0, bindings: dict[str, str] | None = None) -> "RunClock":
        return RunClock(run_date, datetime.combine(run_date, time(hh, mm), IST), dict(bindings or {}))


def _with_time(d: date, m: re.Match) -> date | datetime:
    return d if m["hh"] is None else datetime.combine(d, time(int(m["hh"]), int(m["mm"])), IST)


def add_working_days(d: date, n: int) -> date:
    """n Monday-Friday days after (n < 0: before) d; no holidays."""
    step = 1 if n >= 0 else -1
    while n:
        d += timedelta(days=step)
        if d.weekday() < 5:
            n -= step
    return d


def resolve_time(spec: str, clock: RunClock) -> date | datetime:
    """A time spec -> a date (date-only specs) or an aware IST datetime.

    Also: "D+5wd" (5 working days after the run date), "EOM" / "EOM+1" (last day of the run month,
    the day after it), "SAT2" (the 2nd Saturday of the run month)."""
    s = spec.strip()
    if m := _TSPEC.match(s):
        return clock.send_time + timedelta(minutes=int(m["n"]))
    if m := _DSPEC.match(s):
        n = int(m["n"] or 0) * (-1 if m["sign"] == "-" else 1)
        d = add_working_days(clock.run_date, n) if m["wd"] else clock.run_date + timedelta(days=n)
        return _with_time(d, m)
    if m := _EOM.match(s):
        rd = clock.run_date
        eom = (rd.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        n = int(m["n"] or 0) * (-1 if m["sign"] == "-" else 1)
        return _with_time(eom + timedelta(days=n), m)
    if m := _SAT.match(s):
        first = clock.run_date.replace(day=1)
        d = first + timedelta(days=(5 - first.weekday()) % 7 + 7 * (int(m["k"]) - 1))
        if d.month != first.month:
            raise ValueError(f"no {m['k']}th Saturday in {first:%B %Y}")
        return _with_time(d, m)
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
    if tok.startswith(("DATE:", "WEEKDAY:", "DAY:", "MONTH:")):
        kind, spec = tok.split(":", 1)
        v = resolve_time(spec, clock)
        d = v.date() if isinstance(v, datetime) else v
        return {"DATE": render_date(d), "WEEKDAY": d.strftime("%A"), "DAY": str(d.day), "MONTH": d.strftime("%B")}[kind]
    if tok in clock.bindings:
        return clock.bindings[tok]
    raise KeyError(tok)


def tokens_in(text: str) -> list[str]:
    return _TOKEN.findall(text)


def fill(text: str, clock: RunClock) -> str:
    """Replace every {TOKEN}. Unknown tokens raise KeyError (the validator reports them)."""
    return _TOKEN.sub(lambda m: _token_value(m[1], clock), text)


def default_bindings(world_id: str, contact_ids: list[str], domain: str = "example.net",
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
