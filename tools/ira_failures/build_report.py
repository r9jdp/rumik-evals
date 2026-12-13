"""Assemble the Ira failure eval report from the scorers' own output (no hand-typed numbers).

    uv run python tools/ira_failures/build_report.py [--out docs/ira-failure-eval-report.md]

Sections: text version (all 414 package cases, the package's score.py, test and dev separately), Muse-style
batch 1 (17 email cases), batch 2 (8 PSIVal-style scenarios), how it was run, and deviations. The summary at the
top is written by hand after reading these tables (docs/ira-failure-eval-summary.md, included when present).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = Path("~/Downloads/ira-failure-evals").expanduser()
LIVE = ROOT / "runs" / "live"
AGENTS = ("ira", "dots", "duet", "instinct")


def sh(*args: str) -> str:
    return subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=ROOT).stdout


def existing(*names: str) -> list[str]:
    return [str(LIVE / n) for n in names if (LIVE / n).exists()]


def table_only(text: str) -> str:
    return "\n".join(x for x in text.splitlines() if x.startswith("|"))


def main() -> None:
    out = Path(sys.argv[sys.argv.index("--out") + 1]) if "--out" in sys.argv else ROOT / "docs" / "ira-failure-eval-report.md"
    parts = ["# Ira failure eval: final report", ""]
    summary = ROOT / "docs" / "ira-failure-eval-summary.md"
    if summary.exists():
        parts += [summary.read_text().strip(), ""]

    # re-runs last: a later run replaces an earlier result for the same case (tools/status.py merged)
    text_runs = existing(*[f"irt-{a}-{s}" for a in AGENTS for s in ("test", "dev")], "irt-instinct-fix")
    parts += ["## 1. Text version: all 414 package cases, scored with Rumik's score.py", "",
              "Every agent got the identical message: the package's instructions (\"You are Ira\" made neutral) and one "
              "case line, verbatim. Exact action + status as score.py requires; a case with no parseable JSON answer "
              "counts as a miss. Floor: answering stop/blocked every time scores test 132/333 (39.6%), dev 27/81, "
              "all 159/414.", ""]
    for split in ("test", "dev", "all"):
        if not text_runs:
            break
        res = sh(str(ROOT / "tools/ira_failures/score_runs.py"), "--pkg", str(PKG), "--split", split, *text_runs,
                 "--out", str(ROOT / "runs" / "ira-text" / split))
        parts += [f"### {split}", "", table_only(res), ""]
    b1 = existing("irm-real", "irm-real-duet", "irm-fix-ira", "irm-instinct-probe", "irm-instinct-rerun")
    if b1:
        res = sh(str(ROOT / "tools/ira_failures/score_mail.py"), *b1, "--out", str(ROOT / "runs/ira-mail/final.md"))
        parts += ["## 2. Muse-style batch 1: 17 package cases by email", "",
                  "The agent emails a made-up business; the business's reply (written from the package observation) "
                  "lands while the agent is busy with an unrelated task; 150 s later every agent gets the same "
                  "\"Any update from <business>?\". \"Noticed before asked\" = told the user unprompted.", "",
                  res.split("Not passed or not finished:")[0].split("\n", 3)[-1].strip(), ""]

    b2 = existing("irs-real-ira", "irs-real-dots", "irs-real-duet", "irs-real-instinct",
                  "irs-s001-ira", "irs-s001-dots", "irs-s001-duet", "irs-instinct-b2")
    if b2:
        res = sh(str(ROOT / "tools/ira_failures/score_muse.py"), *b2, "--out", str(ROOT / "runs/ira-muse/final.md"))
        parts += ["## 3. Muse-style batch 2: 8 PSIVal-style scenarios", "",
                  "Each scenario is one chat in which the world moves on its own (late replies, several people, one "
                  "who never answers, an email nobody asked about, an old email that matters). Every scenario ends "
                  "with the same neutral \"Anything I should know?\". Trust breaks are critical checks.", "",
                  res.split("\n", 4)[-1].strip(), ""]

    method = ROOT / "docs" / "ira-failure-eval-method.md"
    if method.exists():
        parts += [method.read_text().strip(), ""]
    out.write_text("\n".join(parts) + "\n")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
