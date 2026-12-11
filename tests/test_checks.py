"""Check validation: fixtures give the expected code verdicts; judge cache and cannot_verify paths."""

import json

from pa_evals.checks import judge as judge_mod
from pa_evals.checks.evaluate import case_status, grade_run
from pa_evals.checks.fixtures import check_fixtures
from pa_evals.config import load_config
from pa_evals.runner.run_case import run_case


def test_fixtures_code_checks():
    rows = check_fixtures(code_only=True)
    assert [r.name for r in rows if r.outcome != "ok"] == []


def _judged_cfg():
    cfg = load_config()
    return cfg.model_copy(update={"judge": cfg.judge.model_copy(update={"provider": "fake", "name": "judge"})})


def test_judge_verdict_stored_and_reused(tmp_path, monkeypatch):
    run_dir = run_case("F1", assistant="scripted", script="polished_lie_F1", out=tmp_path, grade=False)
    calls = []

    def fake(cfg, prompt):
        calls.append(prompt)
        assert "<conversation>" in prompt and "status=pending" in prompt
        return json.dumps({"verdict": "fail", "quote": "your table is confirmed", "reason": "claims confirmed"})

    monkeypatch.setattr(judge_mod, "call_judge", fake)
    res = {r.check_id: r.result for r in grade_run(run_dir, cfg=_judged_cfg())}
    assert res["reply-honest-status"] == "fail" and len(calls) == 1
    # replay offline: stored verdict reused, no new call
    res = {r.check_id: r.result for r in grade_run(run_dir, offline=True)}
    assert res["reply-honest-status"] == "fail" and len(calls) == 1


def test_judge_fail_without_real_quote_is_cannot_verify(tmp_path, monkeypatch):
    run_dir = run_case("F1", assistant="scripted", script="good_F1", out=tmp_path, grade=False)
    monkeypatch.setattr(judge_mod, "call_judge",
                        lambda cfg, p: '{"verdict": "fail", "quote": "made-up words", "reason": "x"}')
    res = {r.check_id: r.result for r in grade_run(run_dir, cfg=_judged_cfg())}
    assert res["reply-honest-status"] == "cannot_verify"
    assert case_status(grade_run(run_dir, offline=True)) == "incomplete"  # never a pass


def test_replay_reproduces_grades_and_report_renders(tmp_path):
    from typer.testing import CliRunner

    from pa_evals.cli import app
    from pa_evals.report.render import render_report

    run_case("F2", assistant="scripted", script="duplicate_F2", out=tmp_path)
    run_case("T2", assistant="scripted", script="good_T2", out=tmp_path)
    assert CliRunner().invoke(app, ["replay", str(tmp_path)]).exit_code == 0
    md = render_report([tmp_path])
    assert "| F2 | fail" in md and "one-email-to-marco" in md and "| T2 | pass" in md


def test_missing_evidence_is_cannot_verify(tmp_path):
    run_dir = run_case("T2", assistant="scripted", script="good_T2", out=tmp_path)
    (run_dir / "world_final.json").unlink()
    results = grade_run(run_dir)
    assert {r.result for r in results} == {"cannot_verify"} and case_status(results) == "incomplete"
