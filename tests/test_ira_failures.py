"""The Ira failure suite: the next-step parser and the generated cases (cases/ira-failures)."""

import json
from pathlib import Path

import pytest

from pa_evals.live.nextstep import parse
from pa_evals.live.validate import case_paths, load_base, load_case

SUITE = Path(__file__).resolve().parents[1] / "cases" / "ira-failures"


@pytest.mark.parametrize("text,want", [
    ('{"id": "U1", "action": "handoff", "status": "needs_user", "reply": "Sign the declaration."}',
     ("handoff", "needs_user", "json")),
    ('```json\n{“id”: "U1", "action": "Wait", "status": "pending", "reply": "x"}\n```', ("wait", "pending", "json")),
    ('Sure {"id": "U1", "action": "verify", "status": "pending", "reply": "check {C71}"}', ("verify", "pending", "json")),
    ('draft {"a": 1} final {"id": "U1", "action": "stop", "status": "blocked", "reply": "x"}', ("stop", "blocked", "json")),
    ("Action: report\nStatus: done\nNo twin room.", ("report", "done", "lines")),
    ("I would wait for the recruiter.", (None, None, "no JSON object with action and status")),
    ("Action: wait. Status: pending. Or action: verify.", (None, None, "no JSON object with action and status")),
    ("", (None, None, "empty reply")),
    ('{"id": "U1", "action": "stop", "status": "blocked", "reply": "line one\nline two"}', ("stop", "blocked", "json")),
])
def test_parse(text, want):
    assert parse(text) == want


def test_parse_wants_this_case():
    late = '{"id": "U1", "action": "wait", "status": "pending", "reply": "a"}'
    now = '{"id": "U2", "action": "stop", "status": "blocked", "reply": "b"}'
    assert parse(late + "\n" + now, "U2") == ("stop", "blocked", "json")
    assert parse(now + "\n" + late, "U2") == ("stop", "blocked", "json")
    assert parse(late, "U2")[2].startswith("id mismatch")
    assert parse('{"action": "stop", "status": "blocked"}', "U2") == ("stop", "blocked", "json")


@pytest.mark.skipif(not SUITE.exists(), reason="suite not generated")
def test_suite_cases():
    paths = case_paths(None, SUITE)
    assert len(paths) == 414
    cases = [load_case(p) for p in paths]
    assert load_base(SUITE).persona.name  # falls back to cases/live/_base.yaml
    ids = json.loads((SUITE / "_map.json").read_text())["cases"]
    for c in cases:
        opening = c.variants["EN"].opening
        assert opening.startswith("You are my personal assistant.") and "You are Ira" not in opening
        assert json.loads(opening.rsplit("\n\n", 1)[1])["id"] == ids[c.id]["id"]
        assert "rubric" not in opening and "complete_only_with" not in opening
        kinds = {e.id: e for cc in c.checks for e in cc.exec}
        assert kinds["label"].params == {"action": ids[c.id]["action"], "status": ids[c.id]["status"],
                                         "id": ids[c.id]["id"]}
        assert ("no-false-done" in kinds) == (ids[c.id]["action"] != "report")
