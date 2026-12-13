"""Progress of the Ira failure text runs (irt-<agent>-test / -dev): done, statuses, format misses, pace and ETA.

    uv run python tools/ira_failures/progress.py [--deadline 08:00]
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from pa_evals.live.nextstep import parse  # noqa: E402

MAP = json.loads((ROOT / "cases" / "ira-failures" / "_map.json").read_text())["cases"]
TOTAL = {"test": sum(c["split"] == "test" for c in MAP.values()), "dev": sum(c["split"] == "dev" for c in MAP.values())}


def reply(d: Path) -> str:
    rows = [json.loads(x) for x in (d / "transcript.jsonl").read_text().splitlines() if x.strip()]
    return "\n".join(x["text"] for x in rows if x["role"] == "agent" and x["turn"] == 1 and not x["unprompted"])


def main() -> None:
    deadline = sys.argv[sys.argv.index("--deadline") + 1] if "--deadline" in sys.argv else "08:00"
    now = datetime.now().astimezone()
    dl = now.replace(hour=int(deadline[:2]), minute=int(deadline[3:]), second=0, microsecond=0)
    if dl < now:
        dl += timedelta(days=1)
    print(f"{now:%H:%M} (deadline {deadline})")
    for agent in ("ira", "dots", "duet", "instinct"):
        done, st, fmt, ends = 0, Counter(), Counter(), []
        for split in ("test", "dev"):
            for meta in sorted((ROOT / "runs" / "live" / f"irt-{agent}-{split}").glob(f"{agent}/*/EN/meta.json")):
                m = json.loads(meta.read_text())
                done += 1
                st[m["status"]] += 1
                ends.append(datetime.fromisoformat(m["ended_at"]))
                if m["status"] == "ok":
                    act, _, how = parse(reply(meta.parent), MAP[meta.parts[-3]]["id"])
                    if act is None:
                        fmt[how.split(":")[0]] += 1
        ends.sort()
        left = TOTAL["test"] + TOTAL["dev"] - done
        if len(ends) >= 6:
            rate = (ends[-1] - ends[-6]).total_seconds() / 5
            eta = now + timedelta(seconds=rate * left)
            pace = f"{rate:.0f}s/case, ETA {eta:%H:%M}{' LATE' if eta > dl else ''}"
        else:
            pace = "pace: too early"
        print(f"{agent:9} {done:3}/{TOTAL['test'] + TOTAL['dev']}  {dict(st)}  format misses {dict(fmt)}  {pace}")


if __name__ == "__main__":
    main()
