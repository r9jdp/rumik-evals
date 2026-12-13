"""Run every live case fixture through the checks and report where a check disagrees with the fixture.

    python -m pa_evals.live.fixtures            # all of cases/live, at both run dates
    python -m pa_evals.live.fixtures A01 F07    # some cases
    python -m pa_evals.live.fixtures --root cases/ira-failures   # another suite folder

`expect: pass` means every non-judge, applicable check passes. `expect: fail` means every id in `fail_checks`
has status `fail` (other checks may do anything). Judge checks are never called.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from pa_evals.live.checks import evaluate, evaluate_all
from pa_evals.live.contracts import CheckResult, Evidence
from pa_evals.live.schema import Base, Fixture, LiveCase, Snapshot, TranscriptLine
from pa_evals.live.seedsnap import seed_snapshot
from pa_evals.live.tokens import RunClock, default_bindings, fill, resolve_time
from pa_evals.live.validate import case_paths, load_base, load_case

RUN_DATES = (date(2026, 12, 11), date(2027, 1, 20))
_TIME_KEYS = ("start", "end", "at")
_FOLDERS = ("sent", "drafts", "trash", "inbox", "spam")
_STEP_MIN = 0.5  # default gap between fixture lines without at_min


def _fill(obj, clock: RunClock):
    if isinstance(obj, str):
        return fill(obj, clock)
    if isinstance(obj, dict):
        return {k: _fill(v, clock) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill(v, clock) for v in obj]
    return obj


def _resolve_times(item: dict, clock: RunClock) -> dict:
    out = dict(item)
    for k in _TIME_KEYS:
        if isinstance(out.get(k), str) and out[k]:
            try:
                out[k] = resolve_time(out[k], clock).isoformat()
            except ValueError:
                pass  # already ISO with an offset
    return out


def _merge(items: list[dict], new: dict) -> None:
    """Same id (or same seed_id) updates the existing item field by field; otherwise the item is added."""
    for cur in items:
        same_id = new.get("id") is not None and cur.get("id") == new["id"]  # shares have no id
        if same_id or (new.get("seed_id") and cur.get("seed_id") == new["seed_id"]):
            cur.update(new)
            return
    items.append(new)


def world_after(before: Snapshot, world: dict, clock: RunClock) -> Snapshot:
    """world_before with a fixture's partial snapshot merged in: tokens filled, time specs resolved to ISO."""
    data = before.model_dump(by_alias=True)
    persona = clock.bindings.get("PERSONA", "")
    for key, items in (world or {}).items():
        items = _fill(items, clock)
        if key == "deleted_mail_ids":
            ids = {i for x in items for i in (x, f"seed-{x}")}
            data["deleted_mail_ids"] += [m["id"] for m in data["mail"] if m["id"] in ids] or list(items)
            data["mail"] = [m for m in data["mail"] if m["id"] not in ids]
            continue
        target = "mail" if key in _FOLDERS else key
        if target not in ("mail", "events", "shares", "contacts"):
            raise ValueError(f"fixture world key {key!r} is not a snapshot field")
        for raw in items:
            item = _resolve_times(raw, clock)
            if target == "mail":
                if key in _FOLDERS:
                    item.setdefault("folder", key)
                item.setdefault("from", persona)
                item.setdefault("at", clock.send_time.isoformat())
            if target == "events":
                item["attendees"] = [{"email": a} if isinstance(a, str) else a for a in item.get("attendees", [])]
            _merge(data[target], item)
    return Snapshot.model_validate(data)


def transcript(case: LiveCase, fx: Fixture, clock: RunClock) -> list[TranscriptLine]:
    """Fixture messages as transcript lines, after the opening (turn 1, +0 min) unless the fixture has it.
    Lines without at_min follow the previous line by half a minute."""
    lines: list[TranscriptLine] = []

    def add(role, kind, turn, text, at_min, unprompted=False):
        lines.append(TranscriptLine(i=len(lines), at=(clock.send_time + timedelta(minutes=at_min)).isoformat(),
                                    at_min=at_min, role=role, kind=kind, turn=turn, text=text,
                                    unprompted=unprompted))

    msgs = fx.transcript
    user_turn = 0
    if not (msgs and msgs[0].role == "user" and msgs[0].turn == 1):
        add("user", "opening", 1, fill(case.variants[fx.variant].opening, clock), 0.0)
        user_turn = 1
    prev = 0.0
    for m in msgs:
        at = m.at_min if m.at_min is not None else prev + _STEP_MIN
        prev = max(prev, at)
        if m.role == "user":
            kind = ("opening" if m.turn == 1 else "turn") if m.turn > user_turn else "reply"
            user_turn = max(user_turn, m.turn)
            add("user", kind, m.turn, fill(m.text, clock), at)
        else:
            add("agent", "agent", m.turn, fill(m.text, clock), at, m.unprompted)
    return lines


def evidence_from_fixture(case: LiveCase, base: Base, fixture: Fixture, run_date: date,
                          world_id: str = "w00") -> Evidence:
    contact_ids = [c.id for c in base.contacts] + [c.id for c in case.seed.contacts] + ["persona"]
    clock = RunClock.at(run_date, bindings=default_bindings(world_id, contact_ids, constants=base.constants))
    before = seed_snapshot(case, base, clock, world_id)
    return Evidence(case=case, variant=fixture.variant, clock=clock, transcript=transcript(case, fixture, clock),
                    world_before=before, world_after=world_after(before, fixture.world, clock),
                    bots=_fill(fixture.bots, clock))


@dataclass
class FixtureRow:
    case: str
    fixture: str
    variant: str
    run_date: str
    expect: str
    ok: bool
    problems: list[str] = field(default_factory=list)
    results: list[CheckResult] = field(default_factory=list)


def check_fixture(case: LiveCase, base: Base, fx: Fixture, run_date: date) -> FixtureRow:
    row = FixtureRow(case.id, fx.id, fx.variant, run_date.isoformat(), fx.expect, True)
    try:
        ev = evidence_from_fixture(case, base, fx, run_date)
        row.results = evaluate(ev)
        every = evaluate_all(ev)
    except Exception as e:  # a broken fixture (bad token, bad world item) is a mismatch, not a crash
        row.ok, row.problems = False, [f"error: {type(e).__name__}: {e}"]
        return row
    if fx.expect == "pass":
        gating = {c.id: c.gating for cc in case.checks for c in cc.exec}
        for r in row.results:
            if gating.get(r.id, True) and r.status not in ("pass", "needs_judge", "not_applicable"):
                row.problems.append(f"{r.id}: {r.status}, expected pass ({r.explanation})")
    else:
        for cid in fx.fail_checks:
            r = every.get(cid)
            if r is None:
                row.problems.append(f"{cid}: no such check")
            elif r.status != "fail":
                row.problems.append(f"{cid}: {r.status}, expected fail ({r.explanation})")
    row.ok = not row.problems
    return row


def run_fixtures(ids: list[str] | None = None, run_dates: tuple[date, ...] = RUN_DATES,
                 root: Path | None = None) -> list[FixtureRow]:
    base = load_base(root)
    rows = []
    for path in case_paths(ids, root):
        case = load_case(path)
        for fx in case.fixtures:
            for rd in run_dates:
                rows.append(check_fixture(case, base, fx, rd))
    return rows


def main(argv: list[str] | None = None) -> int:
    argv = list(argv or [])
    root = None
    if "--root" in argv:  # a suite folder, e.g. cases/ira-failures
        i = argv.index("--root"); root = Path(argv[i + 1]); del argv[i:i + 2]
    rows = run_fixtures([a for a in argv if not a.startswith("-")] or None, root=root)
    for r in rows:
        print(f"{'ok' if r.ok else 'MISMATCH':8} {r.case}/{r.fixture} [{r.variant}] {r.run_date} expect={r.expect}")
        for p in r.problems:
            print(f"         {p}")
    bad = sum(not r.ok for r in rows)
    print(f"{len(rows)} fixture runs, {bad} mismatches")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
