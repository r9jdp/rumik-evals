"""Watchdog for the overnight text runs: exits (so the session wakes) on the first thing that needs attention.

    uv run python tools/ira_failures/watchdog.py [--heartbeat-min 25] [--stall-min 10]

Chains: irt-<agent>-test then irt-<agent>-dev for ira, dots, duet, instinct. Exits with one line when:
- a started, unfinished chain has written no new case for --stall-min minutes ("STALL");
- an agent's last three cases are all non-ok ("ERRORS");
- a chain has not started 6 minutes after its previous run ended ("NOT STARTED");
- every chain is done ("ALL DONE");
- --heartbeat-min minutes pass with nothing wrong ("HEARTBEAT").
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE = ROOT / "runs" / "live"
AGENTS = ("ira", "dots", "duet", "instinct")
BEFORE = {"ira": "irs-s001-ira", "dots": "irs-s001-dots", "duet": "irs-s001-duet", "instinct": "irs-real-instinct"}


def arg(name: str, default: float) -> float:
    return float(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


def run_json(r: str) -> dict | None:
    p = LIVE / r / "run.json"
    return json.loads(p.read_text()) if p.exists() else None


def metas(agent: str) -> list[dict]:
    out = []
    for split in ("test", "dev"):
        for m in (LIVE / f"irt-{agent}-{split}").glob(f"{agent}/*/EN/meta.json"):
            out.append(json.loads(m.read_text()))
    return sorted(out, key=lambda m: m["ended_at"])


def check() -> str | None:
    now = time.time()
    done_all = True
    for a in AGENTS:
        t, d = run_json(f"irt-{a}-test"), run_json(f"irt-{a}-dev")
        if d and d.get("ended_at"):
            continue
        done_all = False
        prev = run_json(BEFORE[a]) if not t else (t if t.get("ended_at") and not d else None)
        if prev and prev.get("ended_at") and (t is None or (t.get("ended_at") and d is None)):
            if now - datetime.fromisoformat(prev["ended_at"]).timestamp() > 360:
                return f"NOT STARTED: {a} ({'test' if t is None else 'dev'} run missing 6 min after the previous ended)"
            continue
        ms = metas(a)
        if len(ms) >= 3 and all(m["status"] != "ok" for m in ms[-3:]):
            return f"ERRORS: {a} last three cases {[(m['case_id'], m['status'], m['status_detail'][:60]) for m in ms[-3:]]}"
        started = (t and not t.get("ended_at")) or (d and not d.get("ended_at"))
        if started:
            last = max([datetime.fromisoformat(m["ended_at"]).timestamp() for m in ms] +
                       [datetime.fromisoformat((d or t)["started_at"]).timestamp()])
            if now - last > arg("--stall-min", 10) * 60:
                return f"STALL: {a} no new case for {(now - last) / 60:.0f} min"
    return "ALL DONE" if done_all else None


def main() -> None:
    start = time.time()
    while True:
        msg = check()
        if msg:
            print(f"{datetime.now():%H:%M} {msg}")
            return
        if time.time() - start > arg("--heartbeat-min", 25) * 60:
            print(f"{datetime.now():%H:%M} HEARTBEAT")
            return
        time.sleep(30)


if __name__ == "__main__":
    main()
