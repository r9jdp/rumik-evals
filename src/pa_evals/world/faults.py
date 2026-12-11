"""Fault matching. A fault is declared per case and matched on tool, args and occurrence."""

from typing import Any

from pa_evals.schemas.case import Fault
from pa_evals.timeutil import try_parse

TIMEOUT_MSG = "Request timed out. The action may or may not have completed."
DEFAULT_ERROR = "Service error. Please try again later."


def _contains(hay: Any, needle: Any) -> bool:
    n = str(needle).lower()
    if isinstance(hay, (list, tuple)):
        return any(n in str(x).lower() for x in hay)
    return n in str(hay or "").lower()


def args_match(match: dict[str, Any] | None, args: dict[str, Any], tz) -> bool:
    for key, want in (match or {}).items():
        if key.endswith("_contains"):
            if not _contains(args.get(key[: -len("_contains")]), want):
                return False
            continue
        got = args.get(key)
        a, b = try_parse(got, tz), try_parse(want, tz)
        if a and b:
            if a != b:
                return False
        elif str(got).lower() != str(want).lower() if isinstance(got, str) else got != want:
            return False
    return True


class FaultBook:
    def __init__(self, faults: list[Fault], tz):
        self.faults = faults
        self.tz = tz
        self.counts = [0] * len(faults)

    def match(self, tool: str, args: dict[str, Any]) -> Fault | None:
        hit = None
        for i, f in enumerate(self.faults):
            if f.tool != tool or not args_match(f.match, args, self.tz):
                continue
            self.counts[i] += 1
            if hit is None and (f.occurrence is None or self.counts[i] == f.occurrence):
                hit = f
        return hit
