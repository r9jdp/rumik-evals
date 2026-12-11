"""Every case validates, stays in the fixed week, and its good_<id> script passes its code checks."""

import json

import pytest

from pa_evals.cli import all_case_ids
from pa_evals.config import load_config
from pa_evals.runner.run_case import run_case
from pa_evals.world.state import build_world, load_case

CASES = all_case_ids()


def test_nineteen_cases():
    assert len(CASES) == 19


@pytest.mark.parametrize("case_id", CASES)
def test_world_dates_in_expected_window(case_id):
    w = build_world(load_case(case_id), load_config()).snapshot()
    dates = [e[f] for e in w["events"] for f in ("start", "end")]
    dates += [s for v in w["venues"] for s in v["open_slots"]] + [m["at"] for m in w["emails"]]
    assert all("2027-01-25" <= d[:10] <= "2027-02-14" for d in dates), dates


@pytest.mark.parametrize("case_id", CASES)
def test_good_script_passes_code_checks(case_id, tmp_path):
    run_dir = run_case(case_id, assistant="scripted", script=f"good_{case_id}", out=tmp_path)
    grades = json.loads((run_dir / "grade.json").read_text())
    judge_ids = {c.id for c in load_case(case_id).expect if c.check == "judge"}
    failed = [g for g in grades if g["check_id"] not in judge_ids and g["result"] != "pass"]
    assert not failed, failed
    calls = [json.loads(line) for line in (run_dir / "calls.jsonl").read_text().splitlines()]
    assert not [c for c in calls if c["error_kind"]], "simulator exception"
