"""check-fixtures: run every fixture script, grade it, compare with fixtures/expected.yaml."""

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pa_evals.checks.evaluate import case_status, grade_run
from pa_evals.config import FIXTURES_DIR, ROOT, Config, load_config, load_yaml
from pa_evals.runner.recorder import dumps, read_json
from pa_evals.runner.run_case import run_case
from pa_evals.world.state import load_case

RECORDED = ROOT / "recorded" / "fixtures"
SUMMARY = RECORDED / "summary.json"


@dataclass
class Row:
    name: str
    case: str
    outcome: str  # ok | mismatch | pending
    details: list[str] = field(default_factory=list)
    bad_checks: list[str] = field(default_factory=list)


def _compare(fx: dict, results: list[dict], judge_ids: set[str], code_only: bool) -> Row:
    row = Row(fx["name"], fx["case"], "ok")
    by_id = {r["check_id"]: r for r in results}
    pending, wrong = [], []
    if "status" in fx:
        considered = [r for r in results if not (code_only and r["check_id"] in judge_ids)]
        got = case_status(considered)
        if got != fx["status"]:
            for r in considered:
                if r["result"] in ("pass", "not_applicable"):
                    continue
                if r["check_id"] in judge_ids and r["result"] == "cannot_verify":
                    pending.append(r)
                else:
                    wrong.append(r)
            row.details.append(f"status {got} (expected {fx['status']})")
    for cid, want in (fx.get("checks") or {}).items():
        r = by_id.get(cid)
        if r is None:
            wrong.append({"check_id": cid, "result": "missing", "explanation": "no such check"})
            continue
        if code_only and cid in judge_ids:
            row.details.append(f"{cid}: skipped (judge, --code-only)")
            continue
        if r["result"] != want:
            (pending if cid in judge_ids and r["result"] == "cannot_verify" else wrong).append(r)
            row.details.append(f"{cid}: {r['result']} (expected {want})")
    for r in wrong + pending:
        row.details.append(f"  {r['check_id']}: {r['result']} - {r['explanation']}")
    row.bad_checks = [f"{fx['case']}:{r['check_id']}" for r in wrong]
    row.outcome = "mismatch" if wrong else "pending" if pending else "ok"
    return row


def check_fixtures(record: bool = False, code_only: bool = False, only: str | None = None,
                   cfg: Config | None = None) -> list[Row]:
    cfg = cfg or load_config()
    fixtures = load_yaml(FIXTURES_DIR / "expected.yaml")["fixtures"]
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        for fx in fixtures:
            if only and fx["name"] != only:
                continue
            run_dir = run_case(fx["case"], assistant="scripted", script=fx["name"], out=Path(tmp),
                               run_id=fx["name"], cfg=cfg, grade=False)
            stored = RECORDED / fx["name"] / "judge.json"
            if stored.exists():
                shutil.copy(stored, run_dir / "judge.json")
            results = [r.model_dump() for r in grade_run(run_dir, cfg=cfg, offline=not record)]
            judge_ids = {c.id for c in load_case(fx["case"]).expect if c.check == "judge"}
            rows.append(_compare(fx, results, judge_ids, code_only))
            if record:
                dest = RECORDED / fx["name"]
                shutil.rmtree(dest, ignore_errors=True)
                shutil.copytree(run_dir, dest)
    if record and not only:
        SUMMARY.write_text(dumps({r.name: {"outcome": r.outcome, "bad_checks": r.bad_checks}
                                  for r in rows}) + "\n")
    return rows


def suspect_checks() -> set[str]:
    """`case:check` ids whose fixture last failed (from recorded/fixtures/summary.json)."""
    summary = read_json(SUMMARY) or {}
    return {c for v in summary.values() for c in v.get("bad_checks", [])}
