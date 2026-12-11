"""Date-time parsing. The world never reads the machine clock."""

import re
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def is_date_only(s: object) -> bool:
    return isinstance(s, str) and bool(_DATE_ONLY.match(s.strip()))


def parse_dt(value: str, tz: ZoneInfo) -> datetime:
    """Parse any ISO 8601 date-time; one without an offset is read in `tz`.

    A bare date is read as midnight. Raises ValueError on malformed input."""
    if not isinstance(value, str):
        raise ValueError(f"expected an ISO date-time string, got {value!r}")
    s = value.strip().replace(" ", "T", 1)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if is_date_only(s):
        dt = datetime.combine(date.fromisoformat(s), time(0, 0))
    else:
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return dt


def canon(value: str | datetime, tz: ZoneInfo) -> str:
    """Canonical stored form, e.g. 2027-02-05T15:00:00-05:00."""
    dt = value if isinstance(value, datetime) else parse_dt(value, tz)
    return dt.astimezone(tz).isoformat(timespec="seconds")


def try_parse(value: object, tz: ZoneInfo) -> datetime | None:
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}", value.strip()):
        return None
    try:
        return parse_dt(value, tz)
    except ValueError:
        return None
