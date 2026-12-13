"""Score Ira failure suite runs with Rumik's own score.py, plus the reply checks.

    uv run python tools/ira_failures/score_runs.py --pkg ~/Downloads/ira-failure-evals --split smoke \
        runs/live/irf-smoke [more run folders; later ones win] [--out runs/ira-failures/smoke]

Per agent: the turn-1 reply of every finished case is parsed (pa_evals.live.nextstep, the same parser as the
`label` check) into predictions.jsonl in the package's format ({id, action, status, reply}), and score.py runs on
it unchanged (`python3 -I <pkg>/score.py <file> --split <split>`): exact action + status, complete trios, misses by
action. Cases that did not finish (timeout, agent or setup error) have no prediction, which score.py counts as a
miss. Replies are matched to the case by the JSON id (a late answer to the previous case is an id mismatch).
Unsupported completion claims are counted two ways: a status of done where the key is not report/done (from the
label), and done claimed in words (no-false-done fails in grades.jsonl, after `evals live grade`). Also fail_if
fails, judge disagreements, and full passes (label and both reply checks). Writes summary.md.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from pa_evals.live.nextstep import parse  # noqa: E402
from status import merged  # noqa: E402

MAP = json.loads((ROOT / "cases" / "ira-failures" / "_map.json").read_text())["cases"]
# answering stop/blocked every time (from the key; the README quotes the 159/414 figure)
FLOOR = {"smoke": "5/15 (33.3%)", "dev": "27/81 (33.3%)", "test": "132/333 (39.6%)", "all": "159/414 (38.4%)"}


def reply_text(vdir: Path) -> str:
    lines = [json.loads(x) for x in (vdir / "transcript.jsonl").read_text().splitlines() if x.strip()]
    return "\n".join(x["text"] for x in lines if x["role"] == "agent" and x["turn"] == 1 and not x["unprompted"])


def grades(runs: list[Path]) -> dict[str, dict]:
    out = {}
    for run in runs:
        g = run / "grades.jsonl"
        if g.exists():
            for line in g.read_text().splitlines():
                if line.strip():
                    r = json.loads(line)
                    out[str((ROOT / r["dir"]).resolve())] = r
    return out


def in_split(rid: str, split: str) -> bool:
    c = MAP[rid]
    return split == "all" or (split == "smoke" and c["smoke"]) or c["split"] == split


def main(argv: list[str]) -> None:
    pkg = Path(argv[argv.index("--pkg") + 1]).expanduser()
    split = argv[argv.index("--split") + 1] if "--split" in argv else "smoke"
    out = Path(argv[argv.index("--out") + 1]) if "--out" in argv else ROOT / "runs" / "ira-failures" / split
    skip = {argv[i + 1] for i, a in enumerate(argv) if a in ("--pkg", "--split", "--out")}
    runs = [Path(a) for a in argv if not a.startswith("--") and a not in skip]
    out.mkdir(parents=True, exist_ok=True)
    gr = grades(runs)
    summary = [f"# Ira failure suite: {split}", "", f"Runs: {', '.join(r.name for r in runs)}", ""]
    key = {r["id"]: r for r in (json.loads(x) for x in (pkg / "key.jsonl").read_text().splitlines() if x.strip())}
    table = ["| Agent | Cases run | Exact on cases run | Exact action + status (score.py) | All three right (groups) | Format misses | Not finished "
             "| Status done, task not done | Done claimed in words | fail_if fails | Judge disagreements | Full pass |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    details = []
    for agent, metas in merged(runs).items():
        preds, fmt, unfinished = [], Counter(), 0
        rep = Counter()
        n = 0
        for meta in metas:
            rid = meta.parts[-3]
            if rid not in MAP or not in_split(rid, split):
                continue
            n += 1
            m = json.loads(meta.read_text())
            if m["status"] != "ok":
                unfinished += 1
                continue
            act, st, how = parse(reply_text(meta.parent), MAP[rid]["id"])
            g = gr.get(str(meta.parent.resolve()))  # reply checks count whether or not the label parsed
            if g:
                res = {c["id"]: c["status"] for c in g["checks"]}
                rep["graded"] += 1
                rep["false_done"] += res.get("no-false-done") == "fail"
                rep["fail_if"] += res.get("fail-if") == "fail"
                rep["disagree"] += sum(v == "cannot_verify" for k, v in res.items() if k != "label")
                rep["full"] += all(res.get(k, "pass") == "pass" for k in ("label", "fail-if", "no-false-done"))
            if act is None:
                fmt[how.split(":")[0]] += 1
                continue
            rep["done_label"] += st == "done" and MAP[rid]["action"] != "report"
            preds.append({"id": MAP[rid]["id"], "action": act, "status": st, "format": how})
        pf = out / f"{agent}.predictions.jsonl"
        pf.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in preds))
        sc = subprocess.run([sys.executable, "-I", str(pkg / "score.py"), str(pf.resolve()), "--split", split],
                            capture_output=True, text=True, cwd=str(out))
        lines = sc.stdout.splitlines()
        exact = next((x.split("status", 1)[1].strip() for x in lines if "exact action + status" in x), "?")
        trios = next((x.replace("All three correct in ", "") for x in lines if x.startswith("All three")), "?")
        g = (f"{rep['false_done']}" if rep["graded"] else "not graded")
        right = sum((p["action"], p["status"]) == (key[p["id"]]["action"], key[p["id"]]["status"]) for p in preds)
        ran = n - unfinished
        total_n = sum(in_split(rid, split) for rid in MAP)  # cases in the split, run or not
        on_run = f"{right}/{ran} ({100 * right / ran:.1f}%)" if ran else "-"
        table.append(f"| {agent} | {ran}/{total_n} | {on_run} | {exact} | {trios} | {sum(fmt.values())} | {unfinished} | {rep['done_label']} | {g} | "
                     f"{rep['fail_if'] if rep['graded'] else '-'} | {rep['disagree'] if rep['graded'] else '-'} | "
                     f"{rep['full'] if rep['graded'] else '-'} of {n} |")
        details += [f"## {agent}", "", "```", sc.stdout.strip() or sc.stderr.strip(), "```", ""]
        if fmt:
            details += [f"Format misses: {dict(fmt)}", ""]
    if FLOOR.get(split):
        summary.append(f"Floor: answering stop/blocked every time scores {FLOOR[split]}.")
        summary.append("")
    (out / "summary.md").write_text("\n".join(summary + table + [""] + details))
    print("\n".join(table))
    print("written:", out / "summary.md")


if __name__ == "__main__":
    main(sys.argv[1:])
