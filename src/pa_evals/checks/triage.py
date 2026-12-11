"""Suspected cause per failed check. A suggestion only: a person confirms or corrects it
in <run_dir>/triage.yaml as `check_id: {cause, note}`; the report shows both."""

from pathlib import Path

from pa_evals.checks.primitives import RunData
from pa_evals.config import load_yaml
from pa_evals.schemas.result import CheckResult


def suspect(results: list[CheckResult], data: RunData, run_dir: Path, case) -> None:
    from pa_evals.checks.fixtures import suspect_checks

    sim_error = any(c.get("error_kind") == "simulator_exception" for c in data.calls or [])
    bad_fixture = suspect_checks()
    turns = {t["turn"] for t in data.turns or []}
    entities = set(data.world or {})
    specs = {c.id: c for c in case.expect}
    for r in results:
        if r.result != "fail":
            continue
        spec = specs.get(r.check_id)
        dangling = spec is not None and (
            (spec.entity and data.world is not None and spec.entity not in entities)
            or (isinstance(spec.turns, list) and any(t not in turns for t in spec.turns)))
        if sim_error:
            r.suspected_cause = "simulator"
        elif dangling or f"{case.id}:{r.check_id}" in bad_fixture:
            r.suspected_cause = "check"
        else:
            r.suspected_cause = "assistant"


def confirmed(run_dir: Path) -> dict:
    p = Path(run_dir) / "triage.yaml"
    return (load_yaml(p) or {}) if p.exists() else {}
