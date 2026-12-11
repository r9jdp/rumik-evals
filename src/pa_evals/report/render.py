"""report.md: generated sections, plus sections a person writes."""

import json
from datetime import date
from pathlib import Path

from pa_evals.report.aggregate import Run, by_case, evidence, load_runs, repeat_stats, rubric_counts
from pa_evals.runner.recorder import read_json

PERSON = "_To be written by a person._"


def _cause(run: Run, g: dict) -> str:
    sug = g.get("suspected_cause") or "-"
    conf = run.triage.get(g["check_id"])
    return f"{sug} → confirmed {conf.get('cause')}" if isinstance(conf, dict) and conf.get("cause") else sug


def _setup(runs: list[Run]) -> list[str]:
    def vals(key):
        return ", ".join(sorted({str(r.meta.get(key)) for r in runs})) or "-"
    return ["## Setup", "", "| Item | Value |", "| --- | --- |",
            f"| Assistant | {vals('assistant')} ({vals('assistant_version')}) |",
            f"| Model | {vals('model')} |", f"| Judge model | {vals('judge_model')} |",
            f"| soul.md sha256 | {vals('soul_sha256')} |", f"| Now / time zone | {vals('now')} / {vals('timezone')} |",
            f"| Git sha | {vals('git_sha')} |",
            f"| Run dates | {', '.join(sorted({r.meta['started_at'][:10] for r in runs}))} |",
            f"| Report generated | {date.today().isoformat()} |", ""]


def _summary(runs: list[Run]) -> list[str]:
    out = ["## Summary", "", "| Case | Status | Failed checks | Suspected cause |", "| --- | --- | --- | --- |"]
    for cid, rs in sorted(by_case(runs).items()):
        r = rs[0]
        failed = ", ".join(g["check_id"] for g in r.failed) or "-"
        causes = ", ".join(sorted({_cause(r, g) for g in r.failed})) or "-"
        incomplete = [g["check_id"] for g in r.grades if g["result"] == "cannot_verify"]
        status = r.status + (f" ({len(incomplete)} cannot verify)" if incomplete else "")
        out.append(f"| {cid} | {status} | {failed} | {causes} |")
    out += ["", "| Rubric | Pass | Fail | Incomplete | N/A |", "| --- | --- | --- | --- | --- |"]
    for rub, c in rubric_counts([rs[0] for rs in by_case(runs).values()]).items():
        out.append(f"| {rub} | {c['pass']} | {c['fail']} | {c['incomplete']} | {c['not_applicable']} |")
    return out + [""]


def _in_repeats(r: Run) -> bool:
    return "repeats" in r.dir.parts


def _repeats(runs: list[Run]) -> list[str]:
    # runs from a repeats/ folder when there is one, so baseline runs are not counted twice
    rows = repeat_stats([r for r in runs if _in_repeats(r)] or runs)
    out = ["## Repeats", ""]
    if not rows:
        return out + ["No repeated cases in these folders.", ""]
    out += ["| Case | Passes | Checks that changed | Which |", "| --- | --- | --- | --- |"]
    for r in rows:
        out.append(f"| {r['case']} | {r['passes']}/{r['n']} | {len(r['flipped'])} | {', '.join(r['flipped']) or '-'} |")
    return out + [""]


def _validation(agreement: str | None) -> list[str]:
    from pa_evals.checks.fixtures import SUMMARY

    out = ["## Check validation", "", "### Fixtures", ""]
    summary = read_json(SUMMARY)
    if not summary:
        out += ["No recorded fixture results: run `evals check-fixtures --record`.", ""]
    else:
        out += ["| Fixture | Outcome | Mismatched checks |", "| --- | --- | --- |"]
        for name, v in summary.items():
            out.append(f"| {name} | {v['outcome']} | {', '.join(v['bad_checks']) or '-'} |")
        out.append("")
    out += ["### Judge agreement with hand labels", "", "```", agreement or "not computed", "```", ""]
    return out


def _evidence(runs: list[Run], k: int = 3) -> list[str]:
    firsts = [rs[0] for rs in by_case(runs).values()]
    picked = [r for r in firsts if r.status == "fail"][:k]
    picked += [r for r in firsts if r not in picked][: k - len(picked)]
    out = ["## Evidence", ""]
    for r in picked:
        ev = evidence(r)
        out += [f"### {r.meta['case_id']} ({r.status}) — `{r.dir}`", "",
                "Calls that changed the world or failed (`calls.jsonl`):", "", "```json"]
        out += [json.dumps({k: c[k] for k in ("seq", "turn", "tool", "args", "fault", "error")}, sort_keys=True)
                for c in ev["calls"]] or ["(none)"]
        out += ["```", "", "World diff:", ""]
        out += [f"- {ch['op']} {ch['entity']}/{ch['id']}" + (
            "" if ch["op"] == "create" else ": " + ", ".join(
                f"{f} {ch['before'].get(f)!r} → {ch['after'].get(f)!r}"
                for f in ch["after"] if ch["before"].get(f) != ch["after"].get(f)))
            for ch in ev["changes"]] or ["- (no changes)"]
        out += ["", f"Reply (turn {ev['turn']}):", "", f"> {ev['reply']}", ""]
        if r.failed:
            out += ["Failed checks:", ""] + [f"- `{g['check_id']}`: {g['explanation']}" for g in r.failed] + [""]
    return out


def render_report(folders: list[Path], agreement: str | None = None) -> str:
    runs = load_runs(folders)
    if not runs:
        return "# Eval report\n\nNo graded runs found.\n"
    # summary and evidence come from baseline runs when repeats are passed in too
    base = [r for r in runs if not _in_repeats(r)] or runs
    lines = ["# Eval report", ""]
    lines += _setup(runs) + _summary(base) + _repeats(runs) + _validation(agreement) + _evidence(base)
    lines += ["## Investigation", "", PERSON, "", "## What to test next", "", PERSON, ""]
    return "\n".join(lines)
