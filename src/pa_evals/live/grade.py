"""Grade a live run: code checks, then the judges, then one status per case variant.

    python -m pa_evals.live.grade runs/live/<run_id> [--config config/live.yaml] [--rejudge]

Writes grade.json in every case-variant folder and grades.jsonl (one line per case variant) in the
run folder. Status rules (docs/live-harness.md section 5):
- a run status other than ok carries through and is never a pass: unsupported and setup_error get no
  checks at all (there is no agent behaviour to grade); timeout and agent_error are still checked, so a
  critical failure before the timeout is listed, but the case status stays timeout / agent_error;
- otherwise pass only if every applicable check passes, fail if any check fails, else cannot_verify
  (no applicable check at all, a leftover needs_judge or an unexpressible catalog check included).
"""

from __future__ import annotations

import argparse
import json
import traceback
from dataclasses import asdict
from pathlib import Path

from pa_evals.live.contracts import CheckResult, Evidence
from pa_evals.live.evidence import RunRecord, case_sha256, case_variant_dirs, load_base, load_record
from pa_evals.live.judge import (PROMPT_VERSION, JudgeCall, LiveConfig, blinder_for, family, judge_check,
                                 live_config, load_cache, save_cache)
from pa_evals.live.schema import Check, RunMeta, TranscriptLine

NOT_GRADED = {"unsupported", "setup_error"}


def _evaluate(ev: Evidence) -> list[CheckResult]:
    """The code checks. Built in a separate module; imported only here (tests replace this function)."""
    from pa_evals.live.checks import evaluate

    return evaluate(ev)


def case_status(statuses: list[str], run_status: str = "ok") -> str:
    if run_status != "ok":
        return run_status
    applicable = [s for s in statuses if s != "not_applicable"]
    if "fail" in applicable:
        return "fail"
    if applicable and all(s == "pass" for s in applicable):
        return "pass"
    return "cannot_verify"


def _walk(checks: list[Check]):
    for c in checks:
        yield c
        yield from _walk(c.checks)


def effort(tr: list[TranscriptLine]) -> dict:
    users = [t for t in tr if t.role == "user" and t.kind != "onboarding"]
    opening = next((t for t in tr if t.role == "user" and t.kind == "opening"), None)
    first = next((t for t in tr if opening is not None and t.role == "agent" and t.i > opening.i), None)
    return {"first_reply_min": round(first.at_min - opening.at_min, 2) if first else None,
            "user_turns": len(users), "scripted_turns": sum(t.kind in ("opening", "turn") for t in users),
            "sim_replies": sum(t.kind == "reply" for t in users), "fallbacks": sum(t.kind == "fallback" for t in users),
            "agent_messages": sum(t.role == "agent" and t.turn >= 1 for t in tr)}


def sim_events(tr: list[TranscriptLine]) -> list[dict]:
    """Every simulator line (scripted reply or fallback) with the agent text it answered, for triage."""
    out, last = [], None
    for t in tr:
        if t.role == "agent":
            last = t
        elif t.kind in ("reply", "fallback"):
            out.append({"turn": t.turn, "kind": t.kind, "rule": t.sim_rule, "sent": t.text[:200],
                        "agent_text": (last.text if last else "")[:300]})
    return out


def _header(meta: RunMeta, d: Path) -> dict:
    return {"dir": str(d), "run_id": meta.run_id, "agent": meta.agent, "route": meta.route,
            "driver_version": meta.driver_version, "world_id": meta.world_id, "case_id": meta.case_id,
            "variant": meta.variant, "lane": meta.lane, "run_date": meta.run_date, "send_time": meta.send_time,
            "run_status": meta.status, "status_detail": meta.status_detail}


def grade_case_variant(d: Path, cfg: LiveConfig, judge_call: JudgeCall | None = None,
                       keep_keys: frozenset[str] = frozenset()) -> dict:
    rec: RunRecord = load_record(d, Path(cfg.cases_dir) if cfg.cases_dir else None)
    meta, ev, case = rec.meta, rec.evidence, rec.evidence.case
    en = case.variants.get("EN")
    try:
        sha_ok = (case_sha256(case.id, Path(cfg.cases_dir) if cfg.cases_dir else None) == meta.case_sha256
                  if meta.case_sha256 else None)
    except OSError:
        sha_ok = None
    row = {**_header(meta, d), "title": case.title, "section": case.section, "dimension": case.dimension,
           "tags": list(case.tags), "case_critical": case.critical,
           "control": bool(case.variants[meta.variant].control) if meta.variant in case.variants else False,
           "pair_eligible": bool({"HG", "SMS"} & set(case.variants)) and en is not None and not en.control,
           "missing_files": rec.missing, "case_sha256_match": sha_ok, "effort": effort(ev.transcript),
           "sim": sim_events(ev.transcript), "prompt_version": PROMPT_VERSION,
           "judges": [j.label for j in cfg.configured_judges],
           "judge_families": sorted({family(j) for j in cfg.configured_judges})}
    if meta.status in NOT_GRADED:
        return {**row, "checks": [], "critical_failures": [], "human_review": [], "status": meta.status}

    results = {r.id: r for r in _evaluate(ev)}
    cache = load_cache(d)
    before = json.dumps(cache, sort_keys=True)
    blind = blinder_for(rec, cfg, keep_keys)
    rows: list[dict] = []
    for n, cc in enumerate(case.checks, 1):
        if not cc.exec:
            rows.append({"id": f"unexpressible-{n}", "kind": "unexpressible", "status": "cannot_verify",
                         "explanation": f"not executable: {cc.unexpressible}", "critical": False, "quote": "",
                         "catalog": cc.catalog})
            continue
        for spec in cc.exec:
            r = results.get(spec.id) or CheckResult(spec.id, spec.kind, "cannot_verify",
                                                    "the checks module returned no result", spec.critical)
            extra: dict = {}
            if r.status == "needs_judge":
                if spec.target.variants and ev.variant not in spec.target.variants:
                    r = CheckResult(spec.id, spec.kind, "not_applicable", "not this variant", spec.critical)
                elif spec.kind == "judge":
                    r, extra = judge_check(spec, rec, cfg, cache, judge_call, blind)
                else:  # contract gap: evaluate() returns only top-level results, so children cannot be combined
                    r = CheckResult(spec.id, spec.kind, "cannot_verify",
                                    "composite check with a judge child: no child results to combine", spec.critical)
            rows.append({**asdict(r), "critical": bool(r.critical or spec.critical), "catalog": cc.catalog,
                         "gating": spec.gating, **extra})
    if json.dumps(cache, sort_keys=True) != before:
        save_cache(d, cache)
    status = case_status([r["status"] for r in rows if r.get("gating", True)], meta.status)
    crit = [{"check_id": r["id"], "kind": r["kind"], "quote": r.get("quote", ""), "explanation": r["explanation"],
             "catalog": r.get("catalog", "")} for r in rows if r["status"] == "fail" and r["critical"]]
    return {**row, "checks": rows, "critical_failures": crit,
            "human_review": [r["id"] for r in rows if r.get("human_review")], "status": status}


def _error_row(d: Path, err: Exception) -> dict:
    """A case variant the grader could not grade: never a pass, and listed for triage."""
    try:
        meta = RunMeta.model_validate(json.loads((d / "meta.json").read_text()))
        row = _header(meta, d)
        status = meta.status if meta.status != "ok" else "cannot_verify"
    except Exception:
        parts = d.parts
        row = {"dir": str(d), "run_id": parts[-4] if len(parts) >= 4 else "", "agent": parts[-3] if len(parts) >= 3 else "",
               "case_id": parts[-2] if len(parts) >= 2 else "", "variant": parts[-1], "run_status": "setup_error"}
        status = "setup_error"
    return {**row, "checks": [], "critical_failures": [], "human_review": [], "status": status,
            "grader_error": f"{type(err).__name__}: {err}", "grader_trace": traceback.format_exc(limit=3)}


def _dump(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


def grade_run(run_dir: Path, cfg=None, judge_call: JudgeCall | None = None) -> list[dict]:
    """Grade every case variant under runs/live/<run_id>. Returns the grade rows (also written to disk)."""
    run_dir = Path(run_dir)
    lcfg = live_config(cfg)
    try:
        base = load_base(Path(lcfg.cases_dir) if lcfg.cases_dir else None)
    except Exception:
        base = None
    keep = frozenset(base.constants) if base else frozenset()  # world-independent tokens stay visible
    grades = []
    for d in case_variant_dirs(run_dir):
        try:
            row = grade_case_variant(d, lcfg, judge_call, keep)
        except Exception as e:  # one broken folder never stops the run
            row = _error_row(d, e)
        (d / "grade.json").write_text(json.dumps(row, sort_keys=True, indent=2, ensure_ascii=False, default=str) + "\n")
        grades.append(row)
    grades.sort(key=lambda g: (g.get("agent", ""), g.get("case_id", ""), g.get("variant", "")))
    (run_dir / "grades.jsonl").write_text("".join(_dump(g) + "\n" for g in grades))
    return grades


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("run_dir", type=Path)
    ap.add_argument("--config", type=Path, default=None)
    ap.add_argument("--rejudge", action="store_true")
    a = ap.parse_args(argv)
    cfg = live_config(a.config)
    if a.rejudge:
        cfg = cfg.model_copy(update={"rejudge": True})
    grades = grade_run(a.run_dir, cfg)
    by = {}
    for g in grades:
        by[g["status"]] = by.get(g["status"], 0) + 1
    print(f"graded {len(grades)} case variants: " + ", ".join(f"{k}={v}" for k, v in sorted(by.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
