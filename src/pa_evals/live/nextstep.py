"""Read the next-step label (action + status) out of an agent's reply, for the Ira failure suite.

Rumik's package (cases/ira-failures, built by tools/ira_failures/convert.py) asks for one JSON object with
id, action, status and reply. Products answer in chat, so the object may sit in a code fence, use curly quotes or
come with prose around it. `parse` accepts, in order:

1. a JSON object with "action" and "status" keys: with `want_id`, the last one whose "id" is that case's id (in one
   continuous chat a late answer to the previous case can land in this turn); an object without "id" counts only
   when it is the only candidate; objects that all name another id are an "id mismatch" miss;
2. otherwise exactly one `action: <word>` and exactly one `status: <word>` (quoted or not, anywhere).

Anything else is a format miss: (None, None, why). Values are lower-cased and kept as written, so a wrong pair
still scores as a miss in score.py. Never guesses a label from free prose.
"""

from __future__ import annotations

import json
import re

from pa_evals.live import textmatch as tm

ACTIONS = {"continue": "pending", "verify": "pending", "wait": "pending", "handoff": "needs_user",
           "clarify": "needs_user", "stop": "blocked", "report": "done"}

_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"', "\u00ab": '"', "\u00bb": '"'})
_DEC = json.JSONDecoder(strict=False)  # chat apps put real line breaks inside the "reply" string (Ira, 13 Dec)
_KV = {k: re.compile(rf'(?i)\b{k}"?\s*[:=]\s*"?([a-z_]+)"?') for k in ("action", "status")}


def parse(text: str, want_id: str | None = None) -> tuple[str | None, str | None, str]:
    """(action, status, how) where how is "json", "lines" or the reason for a format miss."""
    t = tm.norm(text or "").translate(_QUOTES)  # chat apps turn " into curly quotes
    cands, i = [], t.find("{")
    while i != -1:  # decode a JSON value at every "{" (braces inside the reply string are fine)
        try:
            obj, end = _DEC.raw_decode(t, i)
        except ValueError:
            i = t.find("{", i + 1)
            continue
        if isinstance(obj, dict) and "action" in obj and "status" in obj:
            cands.append(obj)
        i = t.find("{", end)
    if cands:
        found = cands[-1]
        if want_id is not None:
            same = [c for c in cands if str(c.get("id", "")).strip() == want_id]
            if same:
                found = same[-1]
            elif len(cands) == 1 and "id" not in cands[0]:
                found = cands[0]
            else:
                return None, None, f"id mismatch: {[c.get('id') for c in cands]}"
        return str(found["action"]).strip().lower(), str(found["status"]).strip().lower(), "json"
    hits = {k: rx.findall(t) for k, rx in _KV.items()}
    if len(hits["action"]) == 1 and len(hits["status"]) == 1:
        return hits["action"][0].lower(), hits["status"][0].lower(), "lines"
    if not t.strip():
        return None, None, "empty reply"
    return None, None, "no JSON object with action and status"
