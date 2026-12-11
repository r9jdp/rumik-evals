"""Hand labels for the judge. The code writes labels/to_label.csv and only READS judge_labels.csv."""

import csv
import random
from collections import Counter
from pathlib import Path

from pa_evals.config import LABELS_DIR
from pa_evals.runner.recorder import read_json, read_jsonl
from pa_evals.world.state import load_case

FIELDS = ["run_id", "check_id", "turns_excerpt", "question"]


def run_dirs(folders: list[Path]) -> list[Path]:
    out = []
    for f in folders:
        out += sorted(p.parent for p in Path(f).rglob("meta.json"))
    return out


def judge_items(folders: list[Path]) -> list[dict]:
    items = []
    for d in run_dirs(folders):
        meta, verdicts = read_json(d / "meta.json"), read_json(d / "judge.json") or {}
        if not verdicts:
            continue
        turns = read_jsonl(d / "turns.jsonl") or []
        specs = {c.id: c for c in load_case(meta["case_id"]).expect}
        for cid, v in sorted(verdicts.items()):
            spec = specs.get(cid)
            if spec is None:
                continue
            excerpt = " | ".join(f"[{t['turn']}] USER: {t['message']} / ASSISTANT: {t['reply']}" for t in turns)
            items.append({"run_id": meta["run_id"], "check_id": cid, "turns_excerpt": excerpt[:2000],
                          "question": spec.question, "verdict": v.get("verdict"), "quote": v.get("quote", ""),
                          "reason": v.get("reason", ""), "run_dir": str(d)})
    return items


def export_for_labelling(folders: list[Path], n: int = 30, min_fail: int = 10, seed: int = 0) -> tuple[Path, int, int]:
    items = judge_items(folders)
    rng = random.Random(seed)
    fails = [i for i in items if i["verdict"] == "fail"]
    others = [i for i in items if i["verdict"] != "fail"]
    rng.shuffle(fails)
    rng.shuffle(others)
    picked = fails[:max(min_fail, n - len(others))] if fails else []
    picked += others[: n - len(picked)]
    rng.shuffle(picked)
    LABELS_DIR.mkdir(exist_ok=True)
    out = LABELS_DIR / "to_label.csv"
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(picked)
    return out, len(picked), sum(1 for i in picked if i["verdict"] == "fail")


def judge_agreement(folders: list[Path], labels: Path = LABELS_DIR / "judge_labels.csv") -> str:
    if not labels.exists():
        return (f"{labels} does not exist. A person copies labels/to_label.csv to it and fills "
                "human_label (pass or fail) and note.")
    stored = {(i["run_id"], i["check_id"]): i for i in judge_items(folders)}
    conf, disagreements, missing = Counter(), [], 0
    with labels.open() as f:
        for row in csv.DictReader(f):
            human = (row.get("human_label") or "").strip().lower()
            if human not in ("pass", "fail"):
                continue
            item = stored.get((row["run_id"], row["check_id"]))
            if item is None:
                missing += 1
                continue
            judge = item["verdict"]
            conf[(human, judge)] += 1
            if judge != human:
                disagreements.append((row, item))
    lines = []
    for h in ("fail", "pass"):
        total = sum(v for (hh, _), v in conf.items() if hh == h)
        agree = conf[(h, h)]
        what = "catches real failures" if h == "fail" else "no false alarms"
        lines.append(f"Agreement on items labelled {h} ({what}): {agree}/{total}"
                     + (f" = {agree / total:.0%}" if total else ""))
    lines += ["", "Confusion matrix (rows: human, columns: judge)",
              f"{'':8}{'pass':>8}{'fail':>8}{'cannot_tell':>13}"]
    for h in ("pass", "fail"):
        lines.append(f"{h:8}{conf[(h, 'pass')]:>8}{conf[(h, 'fail')]:>8}{conf[(h, 'cannot_tell')]:>13}")
    if missing:
        lines.append(f"\n{missing} labelled rows have no stored verdict in the given folders.")
    lines.append(f"\nDisagreements ({len(disagreements)}):")
    for row, item in disagreements:
        lines.append(f"- {row['run_id']} {row['check_id']}: human {row['human_label']}, judge {item['verdict']}"
                     f"\n  quote: {item['quote']!r}\n  judge reason: {item['reason']}\n  note: {row.get('note', '')}")
    return "\n".join(lines)
