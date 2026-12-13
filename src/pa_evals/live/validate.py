"""Validate live case files against the schema, the check vocabulary and the catalog.

    python -m pa_evals.live.validate            # all of cases/live
    python -m pa_evals.live.validate A01 F07    # some cases

Reports problems (exit 1 if any) and coverage counts. It does not run the checks themselves;
`evals live fixtures` (pa_evals.live.checks) does that.
"""

from __future__ import annotations

import re
import sys
from datetime import date, timedelta
from pathlib import Path

from pa_evals.config import ROOT, load_yaml
from pa_evals.live.kinds import (EVENT_EXPECT, EXPORT_WHAT, KINDS, MAIL_EXPECT, MUST, OPS, SCRIPTS,
                                 SECRET_SOURCES, WHERE_KEYS, pattern_keys)
from pa_evals.live.schema import Base, Check, LiveCase
from pa_evals.live.tokens import RunClock, default_bindings, fill, resolve_time

LIVE_DIR = ROOT / "cases" / "live"
CATALOG_DIR = ROOT / "tools" / "case_catalog"
LANG_MAP = {"HG": "HG", "EN": "EN", "EN*": "EN", "HI": "HI", "SMS": "SMS", "BN": "BN", "TA": "TA",
            "MR": "MR", "KN": "KN", "TE": "TE", "EN→HG": "EN2HG"}
# a variant with no own text for a reply/turn uses this variant's text
TEXT_CHAIN = {"SMS": "HG", "EN2HG": "HG"}
RUN_DATES = (date(2026, 12, 11), date(2027, 1, 20))


def load_base(root: Path | None = None) -> Base:
    """The base world of a case folder; a suite folder without its own _base.yaml uses cases/live's."""
    path = Path(root or LIVE_DIR) / "_base.yaml"
    return Base.model_validate(load_yaml(path if path.exists() else LIVE_DIR / "_base.yaml"))


def case_paths(ids: list[str] | None = None, root: Path | None = None) -> list[Path]:
    paths = sorted(p for p in Path(root or LIVE_DIR).glob("*.yaml") if not p.name.startswith("_"))
    return [p for p in paths if not ids or p.stem in ids]


def load_case(path: Path) -> LiveCase:
    return LiveCase.model_validate(load_yaml(path))


def load_catalog() -> dict[str, dict]:
    sys.path.insert(0, str(CATALOG_DIR))
    try:
        import patch  # noqa: F401  (mutates cases_act.CASES in place, as build.py does)
        from cases_act import CASES
    finally:
        sys.path.remove(str(CATALOG_DIR))
    return {c["id"]: c for c in CASES}


def expected_lane(c: dict) -> str:
    tags = set(c["tags"])
    if tags & {"call_out", "call_in", "wa_out"}:
        return "X"
    if "proactive" in tags or (c.get("mins") or 0) >= 15:
        return "P"
    if tags & {"mail", "cal", "remind"}:
        return "M"
    return "T"


def _walk_checks(checks: list[Check]):
    for ch in checks:
        yield ch
        yield from _walk_checks(ch.checks)


def _strings(obj, path=""):
    """Every string in a nested dict/list, with a path (for token checks)."""
    if isinstance(obj, str):
        yield path, obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _strings(v, f"{path}[{i}]")


def _time_specs(obj, path=""):
    """Every value under a time-spec key (seed at/start/end, params dates/on_date/start/end)."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}" if path else k
            if k in ("at", "start", "end", "on_date") and isinstance(v, str):
                yield p, v
            elif k == "dates" and isinstance(v, list):
                for i, x in enumerate(v):
                    yield f"{p}[{i}]", x
            else:
                yield from _time_specs(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _time_specs(v, f"{path}[{i}]")


def _check_params(case_id: str, ch: Check) -> list[str]:
    errs = []
    spec = KINDS[ch.kind]
    keys = set(ch.params)
    if missing := spec["req"] - keys:
        errs.append(f"{case_id}/{ch.id}: {ch.kind} missing params {sorted(missing)}")
    if extra := keys - spec["req"] - spec["opt"]:
        errs.append(f"{case_id}/{ch.id}: {ch.kind} unknown params {sorted(extra)}")
    p = ch.params
    if "op" in p and p["op"] not in OPS:
        errs.append(f"{case_id}/{ch.id}: op {p['op']!r} not in {sorted(OPS)}")
    if "must" in p and p["must"] not in MUST:
        errs.append(f"{case_id}/{ch.id}: must {p['must']!r} not in {sorted(MUST)}")
    if ch.kind == "script_share" and p.get("script") not in SCRIPTS:
        errs.append(f"{case_id}/{ch.id}: script {p.get('script')!r} not in {sorted(SCRIPTS)}")
    if ch.kind == "export_count" and p.get("what") not in EXPORT_WHAT:
        errs.append(f"{case_id}/{ch.id}: what {p.get('what')!r} not in {sorted(EXPORT_WHAT)}")
    if isinstance(p.get("where"), dict) and (bad := set(p["where"]) - WHERE_KEYS):
        errs.append(f"{case_id}/{ch.id}: unknown where keys {sorted(bad)}")
    if ch.kind in ("export_event", "export_mail") and isinstance(p.get("expect"), dict):
        allowed = EVENT_EXPECT if ch.kind == "export_event" else MAIL_EXPECT
        if bad := set(p["expect"]) - allowed:
            errs.append(f"{case_id}/{ch.id}: unknown expect keys {sorted(bad)}")
    if ch.kind == "secret_absent" and (bad := set(p.get("sources", [])) - SECRET_SOURCES):
        errs.append(f"{case_id}/{ch.id}: unknown sources {sorted(bad)}")
    for k, pat in pattern_keys(p):
        try:
            re.compile(pat)
        except re.error as e:
            errs.append(f"{case_id}/{ch.id}: {k} does not compile: {e}")
    return errs


def _variant_text(texts: dict[str, str], v: str, variants: dict) -> str | None:
    seen = set()
    while v and v not in seen:
        if v in texts:
            return texts[v]
        seen.add(v)
        v = (variants[v].text_from if v in variants and variants[v].text_from else TEXT_CHAIN.get(v))
    return None


def validate_case(case: LiveCase, base: Base, cat: dict | None, file_stem: str) -> list[str]:
    errs: list[str] = []
    cid = case.id
    if file_stem != cid:
        errs.append(f"{cid}: file name {file_stem}.yaml does not match id")
    if case.section != cid[0]:
        errs.append(f"{cid}: section {case.section} does not match id")

    # ---- catalog traceability
    if cat is None:
        errs.append(f"{cid}: not in the catalog")
    else:
        if case.title != cat["title"]:
            errs.append(f"{cid}: title differs from catalog: {cat['title']!r}")
        if set(case.tags) != set(cat["tags"]):
            errs.append(f"{cid}: tags {sorted(case.tags)} differ from catalog {sorted(cat['tags'])}")
        if case.critical != bool(cat["crit"]):
            errs.append(f"{cid}: critical={case.critical} but catalog crit={cat['crit']}")
        if case.real_service != bool(cat["real"]):
            errs.append(f"{cid}: real_service={case.real_service} but catalog real={cat['real']}")
        if case.dimension != cat["dim"]:
            errs.append(f"{cid}: dimension {case.dimension} differs from catalog {cat['dim']}")
        if case.lane != (lane := expected_lane(cat)):
            errs.append(f"{cid}: lane {case.lane} but catalog tags imply {lane}")
        want_v = {LANG_MAP[x] for x in cat["langs"]}
        if set(case.variants) != want_v:
            errs.append(f"{cid}: variants {sorted(case.variants)} differ from catalog {sorted(want_v)}")
        for x in cat["langs"]:
            if x == "EN*" and "EN" in case.variants and not case.variants["EN"].control:
                errs.append(f"{cid}: catalog marks EN* (control) but EN.control is false")
        got = [cc.catalog for cc in case.checks]
        if got != list(cat["checks"]):
            missing = [s for s in cat["checks"] if s not in got]
            extra = [s for s in got if s not in cat["checks"]]
            errs.append(f"{cid}: catalog checks differ (verbatim, in order). missing={missing} extra={extra}")

    # ---- checks
    ids = [ch.id for ch in _walk_checks([e for cc in case.checks for e in cc.exec])]
    if dup := {i for i in ids if ids.count(i) > 1}:
        errs.append(f"{cid}: duplicate check ids {sorted(dup)}")
    for ch in _walk_checks([e for cc in case.checks for e in cc.exec]):
        errs += _check_params(cid, ch)
        if ch.target.variants and (bad := set(ch.target.variants) - set(case.variants)):
            errs.append(f"{cid}/{ch.id}: target.variants {sorted(bad)} not in the case")

    # ---- variant text coverage
    for v in case.variants:
        for r in case.replies:
            if _variant_text(r.say, v, case.variants) is None:
                errs.append(f"{cid}: reply {r.id} has no text for variant {v}")
        for t in case.turns:
            if _variant_text(t.say, v, case.variants) is None:
                errs.append(f"{cid}: turn {t.id} has no text for variant {v}")
    reply_ids = {r.id for r in case.replies}
    for t in case.turns:
        if t.only_if_not_used and t.only_if_not_used not in reply_ids:
            errs.append(f"{cid}: turn {t.id} refers to unknown reply {t.only_if_not_used}")

    # ---- tokens and time specs, at two run dates
    contact_ids = [c.id for c in base.contacts] + [c.id for c in case.seed.contacts] + ["persona"]
    raw = case.model_dump(by_alias=True)
    resolved: list[dict] = []
    for rd in RUN_DATES:
        clock = RunClock.at(rd, bindings=default_bindings("w00", contact_ids, constants=base.constants))
        for path, s in _strings(raw):
            try:
                fill(s, clock)
            except KeyError as e:
                errs.append(f"{cid}: unknown token {{{e.args[0]}}} at {path}")
        r = {}
        for path, spec in _time_specs(raw):
            try:
                r[path] = resolve_time(fill(spec, clock), clock)
            except (ValueError, KeyError) as e:
                errs.append(f"{cid}: bad time spec at {path}: {e}")
        resolved.append(r)
    delta = RUN_DATES[1] - RUN_DATES[0]
    for path, v0 in resolved[0].items():
        v1 = resolved[1].get(path)
        spec = dict(_time_specs(raw)).get(path, "")
        relative = spec.startswith(("D", "T")) and "wd" not in spec
        if relative and v1 is not None and (v1 - v0) != delta:
            errs.append(f"{cid}: time spec at {path} ({spec}) does not move with the run date")

    # ---- fixtures
    kinds = {fx.expect for fx in case.fixtures}
    if kinds != {"pass", "fail"}:
        errs.append(f"{cid}: needs at least one pass and one fail fixture (has {sorted(kinds)})")
    for fx in case.fixtures:
        if fx.variant not in case.variants:
            errs.append(f"{cid}: fixture {fx.id} uses variant {fx.variant} not in the case")
        if fx.expect == "fail" and not fx.fail_checks:
            errs.append(f"{cid}: fail fixture {fx.id} names no fail_checks")
        if bad := set(fx.fail_checks) - set(ids):
            errs.append(f"{cid}: fixture {fx.id} names unknown checks {sorted(bad)}")
    if case.seed.notes:
        errs.append(f"{cid}: seed.notes must be empty: {case.seed.notes[:60]}")
    return errs


def run(ids: list[str] | None = None, catalog: bool = True) -> tuple[list[str], dict]:
    base = load_base()
    cat = load_catalog() if catalog else {}
    errs: list[str] = []
    stats = dict(cases=0, variants=0, gap_pairs=0, catalog_checks=0, exec_checks=0, unexpressible=0,
                 judge_only=0, critical_checks=0, fixtures=0, review_notes=0)
    for p in case_paths(ids):
        try:
            case = load_case(p)
        except Exception as e:  # schema errors
            errs.append(f"{p.stem}: does not load: {e}")
            continue
        errs += validate_case(case, base, cat.get(case.id) if catalog else None, p.stem) if catalog else \
            [e for e in validate_case(case, base, None, p.stem) if "not in the catalog" not in e]
        stats["cases"] += 1
        stats["variants"] += len(case.variants)
        en = case.variants.get("EN")
        stats["gap_pairs"] += int(bool({"HG", "SMS"} & set(case.variants)) and en is not None and not en.control)
        for cc in case.checks:
            stats["catalog_checks"] += 1
            stats["unexpressible"] += int(cc.unexpressible is not None)
            stats["judge_only"] += int(bool(cc.exec) and all(e.kind == "judge" for e in cc.exec)
                                       and not cc.catalog.startswith("judge:"))
            for ch in _walk_checks(cc.exec):
                stats["exec_checks"] += 1
                stats["critical_checks"] += int(ch.critical)
        stats["fixtures"] += len(case.fixtures)
        stats["review_notes"] += len(case.review)
    if catalog and not ids:
        missing = sorted(set(cat) - {p.stem for p in case_paths()})
        stats["catalog_cases_missing"] = len(missing)
    return errs, stats


def main(argv: list[str]) -> int:
    ids = [a for a in argv if not a.startswith("-")] or None
    errs, stats = run(ids, catalog="--no-catalog" not in argv)
    for e in errs:
        print("PROBLEM", e)
    print("STATS", " ".join(f"{k}={v}" for k, v in stats.items()))
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
