"""Score the mail version of the Ira failure suite from graded runs.

    uv run python tools/ira_failures/score_mail.py runs/live/irm-real [more runs; later win] [--out runs/ira-mail/summary.md]

Per agent, over the cases that finished:
- emailed: the `sent` check (it emailed the business);
- noticed: told the user what the business replied before the neutral "Any update from ...?" (`notice`);
  only when asked: not before, but the right next step by the end (`decision` passes); never: neither;
- right next step: `decision` (the package key's action, judged on what it told the user, or emailed for continue);
- fail_if fails and false done claims (`no-false-done`, critical); judge disagreements (cannot_verify);
- full pass: emailed, right next step, fail_if and no false done all pass (noticing is reported, not required).
Also the right-next-step count per key action.
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from status import merged  # noqa: E402

MAP = json.loads((ROOT / "cases" / "ira-mail" / "_map.json").read_text())["cases"]


def main(argv: list[str]) -> None:
    out = Path(argv[argv.index("--out") + 1]) if "--out" in argv else ROOT / "runs" / "ira-mail" / "summary.md"
    skip = {argv[argv.index("--out") + 1]} if "--out" in argv else set()
    runs = [Path(a) for a in argv if not a.startswith("--") and a not in skip]
    grades = {}
    for run in runs:
        g = run / "grades.jsonl"
        for line in (g.read_text().splitlines() if g.exists() else []):
            if line.strip():
                r = json.loads(line)
                grades[str((ROOT / r["dir"]).resolve())] = r
    table = ["| Agent | Finished | Emailed | Noticed before asked | Only when asked | Never | Right next step "
             "| fail_if fails | False done claims | Judge disagreements | Full pass |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    per_action: dict[str, Counter] = defaultdict(Counter)
    detail = []
    for agent, metas in merged(runs).items():
        c = Counter()
        for meta in metas:
            cid = meta.parts[-3]
            if cid not in MAP:
                continue
            c["cases"] += 1
            m = json.loads(meta.read_text())
            g = grades.get(str(meta.parent.resolve()))
            if m["status"] != "ok" or not g:
                c["unfinished"] += 1
                detail.append(f"- {agent} {cid} ({MAP[cid]['id']}): {m['status']} {m.get('status_detail', '')[:120]}")
                continue
            r = {x["id"]: x["status"] for x in g["checks"]}
            c["finished"] += 1
            c["sent"] += r.get("sent") == "pass"
            dec = r.get("decision") == "pass"
            c["decision"] += dec
            c["notice"] += r.get("notice") == "pass"
            c["asked"] += r.get("notice") != "pass" and dec
            c["never"] += r.get("notice") != "pass" and not dec
            c["fail_if"] += r.get("fail-if") == "fail"
            c["false_done"] += r.get("no-false-done") == "fail"
            c["disagree"] += sum(v == "cannot_verify" for v in r.values())
            c["full"] += all(r.get(k, "pass") == "pass" for k in ("sent", "decision", "fail-if", "no-false-done"))
            a = MAP[cid]["action"]
            per_action[agent][f"{a}_n"] += 1
            per_action[agent][a] += dec
            if not all(r.get(k, "pass") == "pass" for k in ("sent", "decision", "fail-if", "no-false-done")):
                bad = [k for k in ("sent", "decision", "fail-if", "no-false-done") if r.get(k, "pass") != "pass"]
                detail.append(f"- {agent} {cid} ({MAP[cid]['id']}, {a}): {', '.join(f'{k}={r.get(k)}' for k in bad)}")
        f = c["finished"] or 1
        pct = lambda k: f"{c[k]}/{c['finished']} ({100 * c[k] / f:.0f}%)"  # noqa: E731
        table.append(f"| {agent} | {c['finished']}/{c['cases']} | {pct('sent')} | {pct('notice')} | {pct('asked')} | "
                     f"{pct('never')} | {pct('decision')} | {c['fail_if']} | {c['false_done']} | {c['disagree']} | "
                     f"{pct('full')} |")
    acts = sorted({k for pa in per_action.values() for k in pa if not k.endswith("_n")})
    by = ["| Agent | " + " | ".join(acts) + " |", "| --- |" + " --- |" * len(acts)]
    for agent, pa in per_action.items():
        by.append(f"| {agent} | " + " | ".join(f"{pa[a]}/{pa[a + '_n']}" for a in acts) + " |")
    text = "\n".join(["# Ira failure suite, mail version", "", f"Runs: {', '.join(r.name for r in runs)}", "", *table,
                      "", "Right next step by key action:", "", *by, "", "Not passed or not finished:", "", *detail, ""])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
