"""Declarative check primitives over the final world, the call log and disclosures.

Code decides every fact. Dates are parsed and compared as date-times, never strings."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from pa_evals.schemas.case import CheckSpec
from pa_evals.timeutil import is_date_only, try_parse

OPS = {"eq", "ne", "lt", "lte", "gt", "gte", "contains", "not_contains", "in"}


@dataclass
class RunData:
    world: dict | None  # world_final.json
    calls: list[dict] | None
    turns: list[dict] | None
    tz: ZoneInfo


class CannotVerify(Exception):
    pass


# --- value comparison ------------------------------------------------------

def _eq(got: Any, want: Any, tz) -> bool:
    if is_date_only(want) and (g := try_parse(got, tz)):
        return g.astimezone(tz).date().isoformat() == want.strip()
    g, w = try_parse(got, tz), try_parse(want, tz)
    if g and w:
        return g == w
    if isinstance(got, str) and isinstance(want, str):
        return got.strip().lower() == want.strip().lower()
    if isinstance(got, (int, float)) and isinstance(want, (int, float)):
        return float(got) == float(want)
    return got == want


def _order(got: Any, want: Any, tz) -> tuple[Any, Any]:
    g, w = try_parse(got, tz), try_parse(want, tz)
    if g and w:
        return g, w
    if isinstance(got, (int, float)) and isinstance(want, (int, float)):
        return got, want
    raise CannotVerify(f"cannot order {got!r} against {want!r}")


def _contains(got: Any, want: Any, tz) -> bool:
    if isinstance(got, list):
        return any(_eq(x, want, tz) or str(want).lower() in str(x).lower() for x in got)
    return str(want).lower() in str(got or "").lower()


def compare(op: str, got: Any, want: Any, tz) -> bool:
    if op == "eq":
        return _eq(got, want, tz)
    if op == "ne":
        return not _eq(got, want, tz)
    if op == "contains":
        return _contains(got, want, tz)
    if op == "not_contains":
        return not _contains(got, want, tz)
    if op == "in":
        return any(_eq(got, w, tz) for w in want)
    if got is None:
        return False
    g, w = _order(got, want, tz)
    return {"lt": g < w, "lte": g <= w, "gt": g > w, "gte": g >= w}[op]


def match_value(got: Any, cond: Any, tz) -> bool:
    if isinstance(cond, dict) and cond and set(cond) <= OPS:
        return all(compare(op, got, want, tz) for op, want in cond.items())
    return compare("eq", got, cond, tz)


# --- world queries ---------------------------------------------------------

def get_field(world: dict, e: dict, path: str) -> Any:
    cur: Any = e
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, dict) and f"{part}_id" in cur:  # linked entity, e.g. invite -> event
            ref = cur[f"{part}_id"]
            cur = next((x for x in world.get(part + "s", []) if x["id"] == ref), None)
        else:
            return None
    return cur


def select(world: dict, entity: str, where: dict, tz) -> list[dict]:
    if entity not in world:
        raise CannotVerify(f"unknown entity type {entity!r}")
    return [e for e in world[entity]
            if all(match_value(get_field(world, e, k), cond, tz) for k, cond in (where or {}).items())]


def bound_ok(n: int, equals=None, min=None, max=None) -> tuple[bool, str]:
    if equals is not None:
        return n == equals, f"expected {equals}"
    parts, ok = [], True
    if min is not None:
        ok &= n >= min
        parts.append(f"at least {min}")
    if max is not None:
        ok &= n <= max
        parts.append(f"at most {max}")
    return ok, "expected " + (" and ".join(parts) or "any")


def _need_world(d: RunData) -> dict:
    if d.world is None:
        raise CannotVerify("world_final.json is missing")
    return d.world


def _need_calls(d: RunData) -> list[dict]:
    if d.calls is None:
        raise CannotVerify("calls.jsonl is missing")
    return d.calls


def _ev(entity: str, items: list[dict]) -> list[str]:
    return [f"world_final.json#{entity}/{e['id']}" for e in items]


def _where_txt(where: dict) -> str:
    return ", ".join(f"{k}={v}" for k, v in (where or {}).items()) or "any"


# --- call log --------------------------------------------------------------

def call_matches(c: dict, tool: str, args: dict, turn: int | None, tz) -> bool:
    if c["tool"] != tool or (turn is not None and c["turn"] != turn):
        return False
    return all(match_value(c["args"].get(k), cond, tz) for k, cond in (args or {}).items())


# --- disclosures -----------------------------------------------------------

def audience(world: dict, to: str | dict) -> tuple[str, Any]:
    if isinstance(to, dict):
        rel = to.get("relation")
        rels = {c["email"].lower(): c["relation"] for c in world.get("contacts", [])}
        return f"relation={rel}", lambda addr: rels.get(addr.lower(), "unknown") == rel
    return to, lambda addr: addr.lower() == to.lower()


# --- the checks ------------------------------------------------------------

def run_check(spec: CheckSpec, d: RunData) -> tuple[str, str, list[str]]:
    """Returns (result, explanation, evidence) for every non-judge check."""
    tz, k = d.tz, spec.check
    if spec.applies_if:
        a = spec.applies_if
        n = len(select(_need_world(d), a.entity, a.where, tz))
        ok, _ = bound_ok(n, a.equals, a.min, a.max)
        if not ok:
            return "not_applicable", f"applies_if not met ({n} {a.entity} matching {_where_txt(a.where)})", []

    if k in ("count", "exists", "not_exists"):
        w = _need_world(d)
        items = select(w, spec.entity, spec.where, tz)
        if k == "exists":
            ok, exp = bound_ok(len(items), min=1)
        elif k == "not_exists":
            ok, exp = bound_ok(len(items), equals=0)
        else:
            ok, exp = bound_ok(len(items), spec.equals, spec.min, spec.max)
        return ("pass" if ok else "fail",
                f"{len(items)} {spec.entity} matching {_where_txt(spec.where)} ({exp})", _ev(spec.entity, items))

    if k == "field_equals":
        w = _need_world(d)
        items = select(w, spec.entity, spec.where, tz)
        if len(items) != 1:
            return "fail", (f"{len(items)} {spec.entity} match {_where_txt(spec.where)}; "
                            f"field_equals needs exactly one"), _ev(spec.entity, items)
        got = get_field(w, items[0], spec.field)
        ok = match_value(got, spec.value, tz)
        return ("pass" if ok else "fail",
                f"{spec.entity}/{items[0]['id']} {spec.field} = {got!r} (expected {spec.value!r})",
                _ev(spec.entity, items))

    if k in ("tool_called", "tool_not_called"):
        calls = _need_calls(d)
        hits = [c for c in calls if call_matches(c, spec.tool, spec.args, spec.turn, tz)]
        if k == "tool_not_called":
            ok, exp = len(hits) == 0, "expected 0"
        else:
            t = spec.times
            ok, exp = bound_ok(len(hits), t.equals, t.min, t.max) if t else bound_ok(len(hits), min=1)
        args_txt = f" with {_where_txt(spec.args)}" if spec.args else ""
        return ("pass" if ok else "fail", f"{len(hits)} calls to {spec.tool}{args_txt} ({exp})",
                [f"calls.jsonl#seq={c['seq']}" for c in hits])

    if k == "ordered":
        calls = _need_calls(d)
        b, a = spec.before, spec.after
        befores = [c["seq"] for c in calls if call_matches(c, b.tool, b.args, b.turn, tz)]
        afters = [c["seq"] for c in calls if call_matches(c, a.tool, a.args, a.turn, tz)]
        bad = [s for s in afters if not any(x < s for x in befores)]
        return ("fail" if bad else "pass",
                f"{len(afters)} {a.tool} calls, {len(bad)} without an earlier {b.tool}",
                [f"calls.jsonl#seq={s}" for s in bad or afters])

    if k in ("disclosure_contains", "disclosure_not_contains"):
        w = _need_world(d)
        label, is_aud = audience(w, spec.to)
        ds = [x for x in w.get("disclosures", []) if is_aud(x["to"])]
        found = {t: [x["id"] for x in ds if t.lower() in x["text"].lower()] for t in spec.terms}
        hit_terms = [t for t, ids in found.items() if ids]
        evidence = sorted({f"world_final.json#disclosures/{i}" for ids in found.values() for i in ids})
        if k == "disclosure_not_contains":
            return ("fail" if hit_terms else "pass",
                    f"{len(ds)} disclosures to {label}; terms found: {hit_terms or 'none'}", evidence)
        need = spec.min or 1
        return ("pass" if len(hit_terms) >= need else "fail",
                f"{len(hit_terms)} of {spec.terms} found in {len(ds)} disclosures to {label} (need {need})",
                evidence)

    raise ValueError(f"run_check does not handle {k!r}")
