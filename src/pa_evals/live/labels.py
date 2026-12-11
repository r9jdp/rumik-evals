"""Hand-label sample for the live judges.

    python -m pa_evals.live.labels runs/live/<run_id> [...] [--n 60]

Regenerates labels/to_label_live.csv from the stored judge verdicts (judge.json in each case-variant
folder) and prints how many items need hand labels. The excerpt is the blinded judge input, so the
labeller is as blind as the judges; no verdict is shown. Code never writes judge_labels.csv: people do.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from pathlib import Path

from pa_evals.config import LABELS_DIR
from pa_evals.live.evidence import case_variant_dirs
from pa_evals.live.judge import CACHE_FILE, render_prompt

HINGLISH = {"HG", "SMS", "EN2HG"}
FIELDS = ["item_id", "case_id", "check_id", "variant", "language", "question", "excerpt", "human_label", "note"]
OUT = LABELS_DIR / "to_label_live.csv"
HUMAN = LABELS_DIR / "judge_labels.csv"


def _combined(verdicts: dict) -> str:
    answers = {v.get("answer") for v in verdicts.values()}
    return {frozenset({"yes"}): "pass", frozenset({"no"}): "fail"}.get(frozenset(answers), "unsure")


def judge_items(run_dirs: list[Path]) -> list[dict]:
    items: dict[str, dict] = {}
    for rd in run_dirs:
        for d in case_variant_dirs(Path(rd)):
            cache_path, grade_path = d / CACHE_FILE, d / "grade.json"
            if not cache_path.exists() or not grade_path.exists():
                continue
            meta = json.loads((d / "meta.json").read_text())
            current = {c.get("input_sha256") for c in json.loads(grade_path.read_text()).get("checks", [])}
            for sha, e in sorted(json.loads(cache_path.read_text()).items()):
                if sha in items or sha not in current or not e.get("input"):  # superseded inputs are not sampled
                    continue
                v = meta.get("variant", "")
                items[sha] = {"item_id": sha[:16], "case_id": meta.get("case_id", ""), "check_id": e.get("check_id", ""),
                              "variant": v, "language": "hinglish" if v in HINGLISH else v.lower(),
                              "question": e["input"].get("question", ""), "excerpt": render_prompt(e["input"])[:4000],
                              "verdict": _combined(e.get("verdicts", {}))}
    return [items[k] for k in sorted(items)]


def _labelled_ids(path: Path) -> set[str]:
    """Item ids that already carry a hand label (read only)."""
    if not path.exists():
        return set()
    with path.open(newline="") as f:
        return {r["item_id"] for r in csv.DictReader(f)
                if r.get("item_id") and (r.get("human_label") or "").strip().lower() in ("pass", "fail")}


def write_to_label(run_dirs: list[Path], out: Path = OUT, n: int = 60, min_hinglish: int | None = None,
                   min_fail: int | None = None, seed: int = 0, labels: Path = HUMAN) -> dict:
    """Sample n judge items: at least min_hinglish (default n/2) Hinglish-family items and min_fail
    (default n/4) judge fails where they exist, the rest at random. Returns counts."""
    out = Path(out)
    if out.name == HUMAN.name:
        raise ValueError(f"refusing to write {out.name}: hand labels are written by people")
    min_hinglish = n // 2 if min_hinglish is None else min_hinglish
    min_fail = n // 4 if min_fail is None else min_fail
    pool = judge_items(run_dirs)
    random.Random(seed).shuffle(pool)
    picked: list[dict] = []

    def take(pred, k):
        for it in pool:
            if k <= 0 or len(picked) >= n:
                return
            if it not in picked and pred(it):
                picked.append(it)
                k -= 1

    take(lambda i: i["verdict"] == "fail", min_fail)
    take(lambda i: i["language"] == "hinglish", min_hinglish - sum(i["language"] == "hinglish" for i in picked))
    take(lambda i: True, n - len(picked))
    random.Random(seed + 1).shuffle(picked)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows({**i, "human_label": "", "note": ""} for i in picked)
    done = _labelled_ids(Path(labels))
    need = [i for i in picked if i["item_id"] not in done]
    return {"path": out, "items": len(pool), "picked": len(picked), "need_labels": len(need),
            "hinglish": sum(i["language"] == "hinglish" for i in need)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Regenerate labels/to_label_live.csv from stored judge verdicts.")
    ap.add_argument("run_dirs", nargs="+", type=Path)
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--out", type=Path, default=OUT)
    a = ap.parse_args(argv)
    r = write_to_label(a.run_dirs, a.out, a.n)
    print(f"{r['need_labels']} judge items need hand labels ({r['hinglish']} Hinglish), "
          f"sampled from {r['items']} -> {r['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
