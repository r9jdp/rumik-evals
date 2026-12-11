"""Apply a case's expect list to a run folder; writes grade.json and judge.json."""

from pathlib import Path
from zoneinfo import ZoneInfo

from pa_evals.checks.primitives import CannotVerify, RunData, run_check
from pa_evals.config import Config, load_config
from pa_evals.runner.recorder import RunDir, read_json, read_jsonl
from pa_evals.schemas.result import CheckResult
from pa_evals.world.state import load_case


def load_run(run_dir: Path) -> tuple[dict, RunData]:
    meta = read_json(run_dir / "meta.json")
    if meta is None:
        raise FileNotFoundError(f"{run_dir}/meta.json is missing")
    data = RunData(world=read_json(run_dir / "world_final.json"),
                   calls=read_jsonl(run_dir / "calls.jsonl"),
                   turns=read_jsonl(run_dir / "turns.jsonl"),
                   tz=ZoneInfo(meta["timezone"]))
    return meta, data


def grade_run(run_dir: Path, cfg: Config | None = None, rejudge: bool = False,
              offline: bool = False, write: bool = True) -> list[CheckResult]:
    """Grade a run folder. offline=True never calls the judge model (stored verdicts only);
    write=False leaves grade.json and judge.json untouched (replay)."""
    run_dir = Path(run_dir)
    cfg = cfg or load_config()
    if offline:
        cfg = cfg.model_copy(update={"judge": cfg.judge.model_copy(update={"provider": None, "name": None})})
    meta, data = load_run(run_dir)
    case = load_case(meta["case_id"])
    judge_cache = read_json(run_dir / "judge.json") or {}
    results: list[CheckResult] = []
    for spec in case.expect:
        try:
            if spec.check == "judge":
                from pa_evals.checks.judge import run_judge
                result, expl, ev = run_judge(spec, data, judge_cache, cfg, rejudge)
            else:
                result, expl, ev = run_check(spec, data)
        except CannotVerify as e:
            result, expl, ev = "cannot_verify", str(e), []
        except Exception as e:
            if spec.check != "judge":
                raise
            result, expl, ev = "cannot_verify", f"judge call failed: {type(e).__name__}: {e}", []
        results.append(CheckResult(check_id=spec.id, rubric=spec.rubric, result=result,
                                   explanation=expl, evidence=ev, check_version=spec.version))
    from pa_evals.checks.triage import suspect
    suspect(results, data, run_dir, case)
    if not write:
        return results
    rd = RunDir(run_dir, create=False)
    rd.write_json("grade.json", [r.model_dump() for r in results])
    rd.write_json("judge.json", judge_cache)
    return results


def case_status(results: list[CheckResult] | list[dict]) -> str:
    rs = [r if isinstance(r, dict) else r.model_dump() for r in results]
    applicable = [r for r in rs if r["result"] != "not_applicable"]
    if any(r["result"] == "fail" for r in applicable):
        return "fail"
    if any(r["result"] == "cannot_verify" for r in applicable):
        return "incomplete"
    return "pass"
