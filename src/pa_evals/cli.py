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


if __name__ == "__main__":
    app()
