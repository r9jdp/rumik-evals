"""Which recorded case variants would the current simulator / end hold have handled differently?

    uv run python tools/replay_sim.py runs/live/run1-web runs/live/run1-instinct ... [--out runs/replay.json]

For every recorded variant (sim.jsonl): replay the agent's lines through a fresh Simulator and compare each decision
with the recorded one; and if the chat ended with nothing asked on a world-graded case whose world the agent never
changed, the end hold would have kept listening. Either way the variant must run again. For serial agents (one
continuous chat) the variant that ran next in the same chat runs again too: a late action lands in its window.
Prints a per-agent summary and writes the re-run list (agent -> case ids) as JSON.
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pa_evals.live.runner.orchestrator import agent_changed, grades_world, touches_world  # noqa: E402
from pa_evals.live.runner.simulator import Simulator  # noqa: E402
from pa_evals.live.schema import Snapshot  # noqa: E402
from pa_evals.live.validate import LIVE_DIR, load_base, load_case  # noqa: E402

BASE = load_base()
SERIAL = {"ira", "dots", "duet", "hark", "instinct"}  # every product agent ran serial in runs 1-2


def replay(vdir: Path, case) -> str | None:
    """Why this variant would go differently now, or None."""
    rows = [json.loads(x) for x in (vdir / "sim.jsonl").read_text().splitlines() if x.strip()]
    if not rows:
        return None
    sim = Simulator(case, BASE, vdir.name)
    sim.opening()
    for r in rows:
        d = sim.step(r.get("agent_text") or "")
        if (d.rule, d.rule_id) != (r["rule"], r.get("rule_id")):
            return f"row {r['i']}: was {r['rule']}/{r.get('rule_id')}, now {d.rule}/{d.rule_id}"
    last = rows[-1]
    if last["rule"] == "end" and not d.questions and touches_world(case) and grades_world(case):
        b, a = vdir / "world_before.json", vdir / "world_after.json"
        if b.exists() and a.exists():
            if not agent_changed(Snapshot.model_validate_json(b.read_text()), Snapshot.model_validate_json(a.read_text())):
                return "end hold: chat ended with nothing asked and the world unchanged"
    return None


def main(runs: list[Path], out: Path) -> None:
    cases: dict[str, object] = {}
    rerun: dict[str, set[str]] = defaultdict(set)
    why: dict[str, dict[str, str]] = defaultdict(dict)
    total = defaultdict(int)
    for run in runs:
        for agent_dir in sorted(p for p in run.iterdir() if p.is_dir()):
            agent = agent_dir.name
            order = []  # (ended_at, case, variant) for the serial chat order
            for meta in agent_dir.glob("*/*/meta.json"):
                m = json.loads(meta.read_text())
                order.append((m["ended_at"], m["case_id"], m["variant"], m["status"]))
            order.sort()
            for i, (_, cid, var, st) in enumerate(order):
                if st != "ok":
                    continue
                total[agent] += 1
                case = cases.get(cid) or cases.setdefault(cid, load_case(LIVE_DIR / f"{cid}.yaml"))
                reason = replay(agent_dir / cid / var, case)
                if reason:
                    rerun[agent].add(cid)
                    why[agent][f"{run.name}/{cid}/{var}"] = reason
                    if agent in SERIAL and i + 1 < len(order):
                        nxt = order[i + 1][1]
                        rerun[agent].add(nxt)
                        why[agent].setdefault(f"{run.name}/{nxt}/next", f"ran right after {cid} in the same chat")
    for agent in sorted(total):
        changed = sum(1 for k in why[agent] if not k.endswith("/next"))
        print(f"{agent}: {total[agent]} replayed, {changed} would change, re-run {len(rerun[agent])} cases")
    out.write_text(json.dumps({"rerun": {a: sorted(c) for a, c in rerun.items()}, "why": why}, indent=1))
    print("written:", out)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    out = ROOT / "runs" / "replay.json"
    if "--out" in sys.argv:
        out = Path(sys.argv[sys.argv.index("--out") + 1])
        args = [a for a in args if a != str(out)]
    main([Path(a) for a in args], out)
