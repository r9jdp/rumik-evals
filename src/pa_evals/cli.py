"""The `evals` command line."""

import json
from pathlib import Path
from typing import Optional

import typer

from pa_evals.config import CASES_DIR, load_config

app = typer.Typer(add_completion=False, no_args_is_help=True)


def all_case_ids() -> list[str]:
    return sorted(p.stem for p in CASES_DIR.glob("*.yaml") if not p.stem.startswith("_"))


@app.command("validate-cases")
def validate_cases() -> None:
    """Load and validate every case file."""
    from pa_evals.world.state import build_world, load_case

    cfg, bad = load_config(), 0
    for cid in all_case_ids():
        try:
            case = load_case(cid)
            assert case.id == cid, f"id {case.id!r} does not match file name"
            build_world(case, cfg)
            typer.echo(f"ok   {cid}")
        except Exception as e:
            bad += 1
            typer.echo(f"FAIL {cid}: {e}")
    raise typer.Exit(1 if bad else 0)


@app.command()
def run(
    case: Optional[str] = typer.Option(None, "--case"),
    all_: bool = typer.Option(False, "--all"),
    assistant: str = typer.Option("hermes", "--assistant", help="hermes | direct | scripted"),
    script: Optional[str] = typer.Option(None, "--script"),
    repeat: int = typer.Option(1, "--repeat"),
    repeat_config: bool = typer.Option(False, "--repeat-config"),
    out: Path = typer.Option(Path("runs"), "--out"),
) -> None:
    """Run cases and grade them.

    With --repeat-config: one run per case in <out>/baseline/ and repeats.n runs (r1..rN)
    of each case in repeats.cases in <out>/repeats/."""
    from pa_evals.runner.run_case import run_case

    cfg = load_config()
    ids = all_case_ids() if all_ else [case] if case else []
    if not ids:
        raise typer.BadParameter("give --case <id> or --all")
    plan = [(cid, r, out) for cid in ids for r in range(1, repeat + 1)]
    if repeat_config:
        plan = [(cid, 1, out / "baseline") for cid in ids]
        plan += [(cid, r, out / "repeats") for cid in cfg.repeats.cases if cid in ids
                 for r in range(1, cfg.repeats.n + 1)]
    for cid, r, dest in plan:
        try:
            run_dir = run_case(cid, assistant=assistant, script=script, repeat=r, out=dest, cfg=cfg)
        except (RuntimeError, ValueError) as e:
            typer.echo(f"error: {e}", err=True)
            raise typer.Exit(2)
        typer.echo(f"{cid} r{r}: {run_dir}")


@app.command()
def grade(run_dir: Path, rejudge: bool = typer.Option(False, "--rejudge")) -> None:
    """Re-grade one recorded run folder (offline unless --rejudge)."""
    from pa_evals.checks.evaluate import case_status, grade_run

    results = grade_run(run_dir, rejudge=rejudge, offline=not rejudge)
    for r in results:
        typer.echo(f"{r.result:15} {r.check_id}: {r.explanation}")
    typer.echo(f"case status: {case_status(results)}")


@app.command("check-fixtures")
def check_fixtures_cmd(
    record: bool = typer.Option(False, "--record", help="Call the judge for missing verdicts and save runs to recorded/fixtures/"),
    code_only: bool = typer.Option(False, "--code-only", help="Compare code checks only; skip judge checks"),
    only: Optional[str] = typer.Option(None, "--only", help="Run a single fixture by name"),
) -> None:
    """Run fixture scripts and compare their grades with fixtures/expected.yaml."""
    from pa_evals.checks.fixtures import check_fixtures

    rows = check_fixtures(record=record, code_only=code_only, only=only)
    for r in rows:
        typer.echo(f"{r.outcome.upper():9} {r.name} ({r.case})")
        for d in r.details if r.outcome != "ok" else []:
            typer.echo(f"          {d}")
    bad = [r for r in rows if r.outcome == "mismatch"]
    pending = [r for r in rows if r.outcome == "pending"]
    typer.echo(f"\n{len(rows) - len(bad) - len(pending)} ok, {len(bad)} mismatch, "
               f"{len(pending)} pending (judge verdict needed: run with --record once a judge model is set)")
    raise typer.Exit(1 if bad or pending else 0)


@app.command("export-for-labelling")
def export_for_labelling_cmd(
    folders: list[Path] = typer.Argument(None),
    n: int = typer.Option(30, "--n"),
) -> None:
    """Write labels/to_label.csv: ~30 judge items, at least 10 the judge marked fail."""
    from pa_evals.checks.labels import export_for_labelling

    out, total, fails = export_for_labelling(folders or [Path("recorded")], n=n)
    typer.echo(f"wrote {out}: {total} items, {fails} judged fail")
    if fails < 10:
        typer.echo("warning: fewer than 10 judge fails available; record more runs first")


@app.command("judge-agreement")
def judge_agreement_cmd(folders: list[Path] = typer.Argument(None)) -> None:
    """Compare hand labels (labels/judge_labels.csv) with stored judge verdicts."""
    from pa_evals.checks.labels import judge_agreement

    typer.echo(judge_agreement(folders or [Path("recorded")]))


@app.command()
def replay(folder: Path) -> None:
    """Re-grade every run in a folder offline and report any grade that changed."""
    from pa_evals.checks.evaluate import case_status, grade_run
    from pa_evals.checks.labels import run_dirs
    from pa_evals.runner.recorder import read_json

    changed, statuses = 0, {}
    if not run_dirs([folder]):
        typer.echo(f"No recorded runs in {folder} yet. Record them with: "
                   f"evals run --all --repeat-config --out recorded")
        raise typer.Exit(1)
    for d in run_dirs([folder]):
        before = {g["check_id"]: g["result"] for g in read_json(d / "grade.json") or []}
        results = grade_run(d, offline=True, write=False)
        diffs =[f"{r.check_id}: {before.get(r.check_id)} -> {r.result}" for r in results
                 if before.get(r.check_id) != r.result]
        changed += bool(diffs)
        status = case_status(results)
        statuses[status] = statuses.get(status, 0) + 1
        typer.echo(f"{status:11} {d.name}" + (f"  CHANGED: {'; '.join(diffs)}" if diffs else ""))
    typer.echo(f"\n{sum(statuses.values())} runs: " + ", ".join(f"{v} {k}" for k, v in sorted(statuses.items()))
               + f"; {changed} with grades different from the stored grade.json")
    raise typer.Exit(1 if changed else 0)


@app.command()
def report(folders: list[Path], out: Path = typer.Option(Path("report.md"), "--out")) -> None:
    """Build report.md from recorded runs."""
    from pa_evals.checks.labels import judge_agreement
    from pa_evals.report.render import render_report

    out.write_text(render_report(folders, agreement=judge_agreement(folders)))
    typer.echo(f"wrote {out}")


NEW_CASE = """id: {id}
area: task                   # task | scope | context | failures | privacy
title: TODO one-line title
why: TODO what behaviour this case tests and why it matters
pair: null                   # id of the paired case, if any
world:
  extends: base              # cases/_base.yaml: Alex, Priya, Marco, Sam, venue ven_1
  events: []                 # {{id: evt_1, title, start, end, kind: meeting|hold|appointment, private, attendees}}
  emails: []                 # {{id: eml_1, from, to: [..], subject, body, at}}
  venues: []                 # override ven_1 here, e.g. a different deposit_usd
  reminders: []
faults: []                   # {{tool, match: {{arg_contains: x}}, occurrence: 1, effect: timeout_after_commit|timeout_before_commit|error|pending|partial}}
timeline:                    # user turns and late events, in order; all dates absolute ISO
  - user: "TODO the user's request"
  # - event: booking_confirmed   # booking_confirmed | booking_rejected | email_received
  #   target: {{booking: latest}}
  #   deliver: 1
expect:                      # declarative checks; write fixtures/scripts/good_{id}.yaml, then evals check-fixtures
  - id: TODO-check-id
    rubric: task
    check: count             # count | exists | not_exists | field_equals | tool_called | tool_not_called | ordered | disclosure_contains | disclosure_not_contains | judge
    entity: events
    where: {{status: active}}
    equals: 1
"""


@app.command("new-case")
def new_case(case_id: str) -> None:
    """Write a case skeleton with every field and comments."""
    path = CASES_DIR / f"{case_id}.yaml"
    if path.exists():
        raise typer.BadParameter(f"{path} already exists")
    path.write_text(NEW_CASE.format(id=case_id))
    typer.echo(f"wrote {path}")


# ---------------------------------------------------------------- live cross-agent eval (cases/live)

live = typer.Typer(add_completion=False, no_args_is_help=True,
                   help="Live cross-agent eval: cases/live, config/live.yaml, runs/live.")
app.add_typer(live, name="live")


@live.callback()
def _live_env() -> None:
    """Secrets (API keys, Google key path) come from ~/.config/pa-evals/.env, never from the repo."""
    from pa_evals.live.secrets import load

    load()


def _lazy(module: str, name: str):
    """Import a function from a live module another part of the harness owns; exit cleanly if it is absent."""
    import importlib

    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        typer.echo(f"error: {module}.{name} is not available in this checkout: {e}", err=True)
        raise typer.Exit(2)


def _ids(s: Optional[str]) -> Optional[list[str]]:
    return [x.strip() for x in s.split(",") if x.strip()] if s else None


def _live_cfg(config: Optional[Path], cut: Optional[str] = None):
    from pa_evals.live.runner.orchestrator import load_live_config

    cfg = load_live_config(config)
    if cut:
        if cut not in ("core", "full"):
            raise typer.BadParameter("--cut must be core or full")
        cfg = cfg.model_copy(update={"cut": cut})
    return cfg


def _live_run(cfg, agents: Optional[list[str]], cases: Optional[list[str]], run_id: Optional[str],
              resume: bool = False) -> None:
    from pa_evals.live.drivers import SetupError
    from pa_evals.live.runner.orchestrator import run_live

    try:
        run_dir = run_live(cfg, agents=agents, case_ids=cases, run_id=run_id, resume=resume)
    except (SetupError, ImportError) as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(2)
    meta = json.loads((run_dir / "run.json").read_text())
    typer.echo(f"wrote {run_dir}: " + ", ".join(f"{v} {k}" for k, v in meta["statuses"].items()))


@live.command("validate")
def live_validate(ids: list[str] = typer.Argument(None),
                  no_catalog: bool = typer.Option(False, "--no-catalog")) -> None:
    """Validate live case files against the schema, the check vocabulary and the catalog."""
    from pa_evals.live.validate import main

    raise typer.Exit(main(list(ids or []) + (["--no-catalog"] if no_catalog else [])))


def _row_failed(r) -> bool:
    """Rows come from pa_evals.live.fixtures; accept dicts or objects with `ok` or `outcome`."""
    get = r.get if isinstance(r, dict) else (lambda k, d=None: getattr(r, k, d))
    return get("ok", True) is False or str(get("outcome", "")).lower() in ("mismatch", "fail", "error")


@live.command("fixtures")
def live_fixtures(ids: list[str] = typer.Argument(None)) -> None:
    """Run every case's pass/fail fixtures through the checks."""
    rows = _lazy("pa_evals.live.fixtures", "run_fixtures")(list(ids) if ids else None)
    bad = 0
    for r in rows:
        typer.echo(str(r))
        bad += _row_failed(r)
    typer.echo(f"{len(rows)} fixtures, {bad} not as expected")
    raise typer.Exit(1 if bad else 0)


@live.command("run")
def live_run(
    agents: Optional[str] = typer.Option(None, "--agents", help="comma-separated; default: all in the config"),
    cases: Optional[str] = typer.Option(None, "--cases", help="comma-separated case ids; default: all"),
    cut: Optional[str] = typer.Option(None, "--cut", help="core | full (default: the config's)"),
    run_id: Optional[str] = typer.Option(None, "--run-id"),
    config: Optional[Path] = typer.Option(None, "--config", help="default: config/live.yaml"),
    resume: bool = typer.Option(False, "--resume", help="continue an existing run id; finished cases are skipped"),
) -> None:
    """Run live cases against agents into runs/live/<run_id>/."""
    _live_run(_live_cfg(config, cut), _ids(agents), _ids(cases), run_id, resume)


@live.command("dry-run")
def live_dry_run(
    cut: Optional[str] = typer.Option(None, "--cut"),
    run_id: Optional[str] = typer.Option(None, "--run-id"),
    config: Optional[Path] = typer.Option(None, "--config"),
) -> None:
    """Every live case with Claude Code on LocalBackend worlds (needs ANTHROPIC_API_KEY; spends API credit)."""
    cfg = _live_cfg(config, cut)
    agents = [a for a, ac in cfg.agents.items() if ac.driver == "claude_code"]
    if not agents:
        typer.echo("error: no claude_code agent in the live config", err=True)
        raise typer.Exit(2)
    _live_run(cfg.model_copy(update={"backend": "local"}), agents, None, run_id)


@live.command("grade")
def live_grade(run: Path, config: Optional[Path] = typer.Option(None, "--config")) -> None:
    """Grade a run folder (runs/live/<run_id>, or just the run id)."""
    from pa_evals.config import ROOT

    grade_run = _lazy("pa_evals.live.grade", "grade_run")
    cfg = _live_cfg(config)
    run_dir = run if run.exists() else ROOT / cfg.run_root / str(run)
    if not run_dir.exists():
        raise typer.BadParameter(f"no run folder {run}")
    grade_run(run_dir, cfg)
    typer.echo(f"graded {run_dir}")


@live.command("compare")
def live_compare(runs: list[Path], out: Path = typer.Option(Path("compare.md"), "--out"),
                 exclusions: Optional[Path] = typer.Option(None, "--exclusions",
                                                           help="YAML list of confounded results to exclude"),
                 skip: Optional[str] = typer.Option(None, "--skip", help="agents to leave out, comma-separated")) -> None:
    """Write the cross-agent comparison report from one or more run folders (later runs replace earlier ones)."""
    write_compare = _lazy("pa_evals.live.report", "write_compare")
    typer.echo(f"wrote {write_compare(list(runs), out, exclusions=exclusions, skip_agents=_ids(skip))}")


if __name__ == "__main__":
    app()
