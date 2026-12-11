"""Rebuild world state at any point from world_initial.json plus recorded changes."""

import copy
from pathlib import Path

from pa_evals.runner.recorder import read_json, read_jsonl


def _apply(state: dict, changes: list[dict]) -> None:
    for ch in changes:
        items = state.setdefault(ch["entity"], [])
        for i, e in enumerate(items):
            if e["id"] == ch["id"]:
                items[i] = copy.deepcopy(ch["after"])
                break
        else:
            items.append(copy.deepcopy(ch["after"]))


def state_at(run_dir: Path, seq: int) -> dict:
    """World state right after tool call `seq` (late events applied before it included)."""
    state = copy.deepcopy(read_json(run_dir / "world_initial.json"))
    steps = [(c["seq"], 1, c["changes"]) for c in read_jsonl(run_dir / "calls.jsonl") or []]
    steps += [(e["seq"], 0, e.get("changes", [])) for e in read_jsonl(run_dir / "events.jsonl") or []]
    # an event recorded with seq k happened after call k: order it between k and k+1
    for s, is_call, changes in sorted(steps, key=lambda x: (x[0] + (0 if x[1] else 0.5))):
        if (is_call and s <= seq) or (not is_call and s < seq):
            _apply(state, changes)
    return state
