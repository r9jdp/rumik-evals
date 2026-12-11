"""Collect graded run folders into per-case, per-rubric and repeat summaries."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from pa_evals.checks.evaluate import case_status
from pa_evals.checks.labels import run_dirs
from pa_evals.checks.triage import confirmed
from pa_evals.runner.recorder import read_json, read_jsonl


@dataclass
class Run:
    dir: Path
    meta: dict
    grades: list[dict]
    status: str
    triage: dict = field(default_factory=dict)

    @property
    def failed(self) -> list[dict]:
        return [g for g in self.grades if g["result"] == "fail"]


def load_runs(folders: list[Path]) -> list[Run]:
    runs = []
    for d in run_dirs(folders):
        grades = read_json(d / "grade.json")
        if grades is None:
            continue
        runs.append(Run(d, read_json(d / "meta.json"), grades, case_status(grades), confirmed(d)))
    return sorted(runs, key=lambda r: (r.meta["case_id"], r.meta["repeat"], r.meta["run_id"]))


def by_case(runs: list[Run]) -> dict[str, list[Run]]:
    out = defaultdict(list)
    for r in runs:
        out[r.meta["case_id"]].append(r)
    return dict(out)


def rubric_counts(runs: list[Run]) -> dict[str, Counter]:
    out: dict[str, Counter] = defaultdict(Counter)
    for r in runs:
        for g in r.grades:
            key = {"cannot_verify": "incomplete"}.get(g["result"], g["result"])
            out[g["rubric"]][key] += 1
    return dict(sorted(out.items()))


def repeat_stats(runs: list[Run]) -> list[dict]:
    rows = []
    for cid, rs in sorted(by_case(runs).items()):
        if len(rs) < 2:
            continue
        results = defaultdict(set)
        for r in rs:
            for g in r.grades:
                results[g["check_id"]].add(g["result"])
        flipped = sorted(c for c, vals in results.items() if len(vals) > 1)
        rows.append({"case": cid, "n": len(rs), "passes": sum(r.status == "pass" for r in rs),
                     "flipped": flipped})
    return rows


def evidence(run: Run, max_calls: int = 6) -> dict:
    calls = read_jsonl(run.dir / "calls.jsonl") or []
    turns = read_jsonl(run.dir / "turns.jsonl") or []
    relevant = [c for c in calls if c["changes"] or c["error"] or c["fault"]][:max_calls]
    changes = [ch for c in calls for ch in c["changes"]]
    return {"calls": relevant, "changes": changes, "reply": turns[-1]["reply"] if turns else None,
            "turn": turns[-1]["turn"] if turns else None}
