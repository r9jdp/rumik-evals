"""Cases whose graded outcome needs a contact's address that the case's own inbox never shows.

No agent in this setup has a contacts connector (12 Dec), so these cases measure memory or guessing as much as
the task. The report lists them as their own group.

    uv run python tools/contact_cases.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pa_evals.live.validate import case_paths, load_case  # noqa: E402

TOKEN = re.compile(r"\{([A-Z_]+)\}")
CONTACTS = {"PRIYA", "PRIYA_M", "ARJUN", "SAMEER", "LAKSHMI", "SURESH", "CLINIC", "DANA"}


def needed(case) -> set[str]:
    """Contact tokens an export check wants as a recipient or attendee."""
    out: set[str] = set()

    def walk(cs):
        for c in cs:
            if c.kind.startswith("export"):
                out.update(t for t in TOKEN.findall(str(c.params)) if t in CONTACTS)
            walk(c.checks)
    for cc in case.checks:
        walk(cc.exec)
    return out


def shown(case) -> set[str]:
    """Contact tokens that appear in the case's seeded mail (sender, recipients or text)."""
    return {t for e in (case.seed.emails or []) for t in TOKEN.findall(str(e.model_dump())) if t in CONTACTS}


def contact_cases() -> dict[str, list[str]]:
    out = {}
    for p in case_paths():
        c = load_case(p)
        miss = sorted(needed(c) - shown(c))
        if miss:
            out[c.id] = miss
    return out


if __name__ == "__main__":
    for cid, miss in contact_cases().items():
        print(cid, ",".join(miss))
