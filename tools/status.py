"""Live status of running eval runs: per agent, how many case variants are done and how they graded.

    uv run python tools/status.py runs/live/run1-web runs/live/run1-instinct [--grade] [--merge]

--merge counts each agent's case variant once: a later run on the command line replaces an earlier result for
the same case variant, unless the later one is a setup error (re-runs override the first pass).

--grade first grades every finished case variant (code checks + judges; stored verdicts are reused, so a
re-grade costs only the new cases). Prints a markdown table and writes it to runs/status.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / ".config" / "pa-evals" / "live.real.yaml"


def planned() -> int:
    """Core cut of run 1: text cases in every variant, mail cases in their first variant."""
    sys.path.insert(0, str(ROOT / "src"))
    from pa_evals.live.validate import case_paths, load_case

    cases = [load_case(p) for p in case_paths()]
    return sum(len(c.variants) for c in cases if c.lane == "T") + sum(1 for c in cases if c.lane == "M")


def grade(run: Path) -> None:
    subprocess.run(["uv", "run", "evals", "live", "grade", str(run), "--config", str(CONFIG)], cwd=ROOT,
                   capture_output=True, text=True)


def _row(agent: str, metas: list[Path]) -> tuple:
    run_st, grade_st, crit = Counter(), Counter(), 0
    for meta in metas:
        m = json.loads(meta.read_text())
        run_st[m["status"]] += 1
        g = meta.parent / "grade.json"
        if g.exists():
            gd = json.loads(g.read_text())
            grade_st[gd.get("status", "?")] += 1
            crit += len(gd.get("critical_failures", []))
    return (agent, sum(run_st.values()), grade_st["pass"], grade_st["fail"], grade_st["cannot_verify"],
            run_st["setup_error"], run_st["timeout"] + run_st["agent_error"], run_st["unsupported"], crit)


def merged(runs: list[Path]) -> dict[str, list[Path]]:
    """agent -> one meta.json per case variant; later runs win unless their result is a setup error."""
    pick: dict[tuple[str, str, str], Path] = {}
    for run in runs:
        for meta in run.glob("*/*/*/meta.json"):
            agent, case, variant = meta.parts[-4:-1]
            key = (agent, case, variant)
            if key in pick and json.loads(meta.read_text()).get("status") == "setup_error":
                continue
            pick[key] = meta
    out: dict[str, list[Path]] = {}
    for (agent, _, _), meta in sorted(pick.items()):
        out.setdefault(agent, []).append(meta)
    return out


def status(runs: list[Path], merge: bool = False) -> str:
    if merge:
        rows = [_row(a, m) for a, m in merged(runs).items()]
    else:
        rows = [_row(d.name, list(d.glob("*/*/meta.json")))
                for run in runs for d in sorted(p for p in run.iterdir() if p.is_dir())]
    now = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d %b %H:%M IST")
    total = planned()
    out = [f"Status at {now} (planned per agent: {total} case variants)", "",
           "| Agent | Done | Pass | Fail | Can't verify | Setup errors (rerun) | Timeouts / agent errors | Unsupported | Critical failures |",
           "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    out += [f"| {a} | {d} | {p} | {f} | {c} | {s} | {t} | {u} | {k} |" for a, d, p, f, c, s, t, u, k in rows]
    return "\n".join(out)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    runs = [Path(a) for a in args if Path(a).is_dir()]  # runs not started yet are skipped
    if "--grade" in sys.argv:
        for r in runs:
            grade(r)
    text = status(runs, merge="--merge" in sys.argv)
    (ROOT / "runs" / "status.md").write_text(text + "\n")
    print(text)
