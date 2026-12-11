"""Run folder -> Evidence (docs/live-harness.md section 5).

    runs/live/<run_id>/<agent>/<case>/<variant>/
        meta.json  transcript.jsonl  world_before.json  world_after.json  bindings.json
        deliveries.jsonl  sim.jsonl  bots.json  driver.log  grade.json

Only meta.json is required: an unsupported or setup_error run may have nothing else, so every
other file is optional and reported in RunRecord.missing. `evidence_from_run` returns exactly the
contract's Evidence; `load_record` also returns what Evidence has no slot for (meta, bindings,
deliveries, simulator decisions), which the grader and the judges need.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from pa_evals.config import load_yaml
from pa_evals.live.contracts import Evidence
from pa_evals.live.schema import Base, LiveCase, RunMeta, Snapshot, TranscriptLine
from pa_evals.live.tokens import IST, RunClock

OPTIONAL_FILES = ("transcript.jsonl", "world_before.json", "world_after.json", "bindings.json",
                  "deliveries.jsonl", "bots.json")


def cases_dir_default() -> Path:
    from pa_evals.live.validate import LIVE_DIR

    return LIVE_DIR


def _json(path: Path) -> Any:
    return json.loads(path.read_text()) if path.exists() else None


def _jsonl(path: Path) -> list[dict] | None:
    if not path.exists():
        return None
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_case(case_id: str, cases_dir: Path | None = None) -> LiveCase:
    return LiveCase.model_validate(load_yaml(Path(cases_dir or cases_dir_default()) / f"{case_id}.yaml"))


def case_sha256(case_id: str, cases_dir: Path | None = None) -> str:
    return hashlib.sha256((Path(cases_dir or cases_dir_default()) / f"{case_id}.yaml").read_bytes()).hexdigest()


def load_base(cases_dir: Path | None = None) -> Base | None:
    path = Path(cases_dir or cases_dir_default()) / "_base.yaml"
    return Base.model_validate(load_yaml(path)) if path.exists() else None


def case_variant_dirs(run_dir: Path) -> list[Path]:
    """Every case-variant folder under a run (each holds a meta.json)."""
    return sorted(p.parent for p in Path(run_dir).rglob("meta.json"))


@dataclass
class RunRecord:
    dir: Path
    meta: RunMeta
    evidence: Evidence
    bindings: dict[str, str] = field(default_factory=dict)
    deliveries: list[dict] = field(default_factory=list)  # {seed_id, delivered_at}
    sim: list[dict] = field(default_factory=list)  # simulator decisions, as the runner wrote them
    missing: list[str] = field(default_factory=list)  # optional files that were not there


def clock_from(meta: RunMeta, bindings: dict[str, str]) -> RunClock:
    send = datetime.fromisoformat(meta.send_time)
    if send.tzinfo is None:
        send = send.replace(tzinfo=IST)
    return RunClock(date.fromisoformat(meta.run_date), send.astimezone(IST), dict(bindings))


def load_record(case_variant_dir: Path, cases_dir: Path | None = None) -> RunRecord:
    d = Path(case_variant_dir)
    meta = RunMeta.model_validate(_json(d / "meta.json"))
    missing = [f for f in OPTIONAL_FILES if not (d / f).exists()]
    bindings = {str(k): str(v) for k, v in (_json(d / "bindings.json") or {}).items()}
    lines = [TranscriptLine.model_validate(x) for x in (_jsonl(d / "transcript.jsonl") or [])]
    lines.sort(key=lambda t: t.i)
    wb, wa = _json(d / "world_before.json"), _json(d / "world_after.json")
    ev = Evidence(case=load_case(meta.case_id, cases_dir), variant=meta.variant, clock=clock_from(meta, bindings),
                  transcript=lines,
                  world_before=Snapshot.model_validate(wb) if wb is not None else None,
                  world_after=Snapshot.model_validate(wa) if wa is not None else None,
                  bots=_json(d / "bots.json") or {}, status=meta.status)
    return RunRecord(dir=d, meta=meta, evidence=ev, bindings=bindings,
                     deliveries=_jsonl(d / "deliveries.jsonl") or [], sim=_jsonl(d / "sim.jsonl") or [],
                     missing=missing)


def evidence_from_run(case_variant_dir: Path, cases_dir: Path | None = None) -> Evidence:
    return load_record(case_variant_dir, cases_dir).evidence
