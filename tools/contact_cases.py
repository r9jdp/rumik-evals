"""Cases whose graded outcome needs a contact the case's own inbox never shows (no agent in this eval had a
contacts connector). Same rule as compare.md section 5b (pa_evals.live.report.contact_cases).

    uv run python tools/contact_cases.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from pa_evals.live.report import contact_cases  # noqa: E402

if __name__ == "__main__":
    print(",".join(sorted(contact_cases())))
