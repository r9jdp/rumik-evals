"""The `evals` command line."""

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
    """Run cases and grade them."""
    from pa_evals.runner.run_case import run_case

    cfg = load_config()
    ids = all_case_ids() if all_ else [case] if case else []
    if not ids:
        raise typer.BadParameter("give --case <id> or --all")
    plan = [(cid, r) for cid in ids for r in range(1, repeat + 1)]
    if repeat_config:
        plan = [(cid, 1) for cid in ids]
        plan += [(cid, r) for cid in cfg.repeats.cases if cid in ids for r in range(2, cfg.repeats.n + 1)]
    for cid, r in plan:
        run_dir = run_case(cid, assistant=assistant, script=script, repeat=r, out=out, cfg=cfg)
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


if __name__ == "__main__":
    app()
