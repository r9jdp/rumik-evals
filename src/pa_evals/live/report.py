"""compare.md from graded live runs (docs/cross-agent-eval.md sections 9-11).

    python -m pa_evals.live.report runs/live/<run_a> [runs/live/<run_b> ...] --out compare.md [--ira Ira]

Reads grades.jsonl (or each grade.json) written by pa_evals.live.grade. Agent display names are
resolved only here, from run.json and worlds.sealed.json; the judges never saw them.

Assumed run-level shapes (the runner owns them; anything else falls back to the opaque agent id):
- run.json: {"run_id", "started_at"|"start", "ended_at"|"end", "agents": {<agent_id>: {"name"|"product"|
  "display_name", "route", "version"}} or a list of such objects with "id"|"agent"};
- worlds.sealed.json: {<world_id>: <display name> | {"agent": <agent_id>, "name"|"product": ...}}, optionally
  under a "worlds" key, or {"agents": {<agent_id>: <name>}}. A world maps to a name through each grade
  row's world_id; a string equal to the row's agent id is not a name.

Units and denominators (stated in the report too): the unit is a case variant. Applicable = every
graded variant except setup_error (a harness fault, rerun). Supported = applicable minus unsupported.
Quality = pass / supported; cannot_verify, timeout and agent_error count as not passing.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from math import comb, sqrt
from pathlib import Path
from statistics import median

Z95 = 1.959963984540054
UNSUPPORTED = {"unsupported", "setup_error", "excluded"}  # excluded: a confounded result, listed with its reason
NOT_PASS = {"fail", "timeout", "agent_error"}  # decided non-pass results
STATUS_COLS = ["pass", "fail", "cannot_verify", "timeout", "agent_error"]


# ---------------------------------------------------------------- statistics

def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def rate(k: int, n: int) -> str:
    ci = wilson(k, n)
    if ci is None:
        return "–"
    return f"{k}/{n} = {k / n:.0%} ({ci[0]:.0%}–{ci[1]:.0%})"


def sign_test(wins: int, losses: int) -> float | None:
    m = wins + losses
    if m == 0:
        return None
    return min(1.0, 2 * sum(comb(m, i) for i in range(min(wins, losses) + 1)) / 2 ** m)


# ---------------------------------------------------------------- loading

def _json(p: Path):
    return json.loads(p.read_text()) if p.exists() else None


def load_grades(run_dir: Path) -> list[dict]:
    p = Path(run_dir) / "grades.jsonl"
    if p.exists():
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return [json.loads(g.read_text()) for g in sorted(Path(run_dir).rglob("grade.json"))]


_NAME_KEYS = ("display_name", "name", "product")


def _name_of(entry) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return next((str(entry[k]) for k in _NAME_KEYS if entry.get(k)), None)
    return None


def _dict(p: Path) -> dict:
    try:
        v = _json(p)
    except (OSError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def run_agents(run_dir: Path) -> tuple[dict[str, dict], dict[str, str]]:
    """(agent_id -> {name, route, version}, world_id -> name) from run.json and worlds.sealed.json."""
    out: dict[str, dict] = defaultdict(dict)
    agents = _dict(Path(run_dir) / "run.json").get("agents") or {}
    items = agents.items() if isinstance(agents, dict) else [
        (a.get("id") or a.get("agent"), a) for a in agents if isinstance(a, dict)]
    for aid, a in items:
        if not aid:
            continue
        if isinstance(a, dict):
            out[aid].update({k: a[k] for k in ("route", "version") if a.get(k)})
        if (nm := _name_of(a)) and nm != aid:
            out[aid]["name"] = nm
    sealed = _dict(Path(run_dir) / "worlds.sealed.json")
    if isinstance(sealed.get("agents"), dict):
        for aid, a in sealed["agents"].items():
            if (nm := _name_of(a)) and "name" not in out[aid]:
                out[aid]["name"] = nm
    worlds = sealed.get("worlds", sealed)
    by_world: dict[str, str] = {}
    for wid, w in (worlds.items() if isinstance(worlds, dict) else []):
        if wid == "agents":
            continue
        if isinstance(w, dict) and w.get("agent") and (nm := _name_of(w)) and "name" not in out[w["agent"]]:
            out[w["agent"]]["name"] = nm
        if (nm := _name_of(w)) is not None:
            by_world[wid] = nm
    return dict(out), by_world


def collect(run_dirs: list[Path]) -> tuple[list[dict], dict]:
    """Grade rows from every run, each with a display `name`, deduplicated on (name, case, variant):
    a non-setup_error row wins, then the latest send_time. Also returns run-level info."""
    rows, info = [], {"runs": [], "duplicates": 0, "agents": defaultdict(lambda: {"ids": set(), "routes": set(),
                                                                                    "versions": set(), "dates": set()})}
    for rd in run_dirs:
        rd = Path(rd)
        run = _dict(rd / "run.json")
        names, by_world = run_agents(rd)
        info["runs"].append({"dir": str(rd), "run_id": run.get("run_id", rd.name),
                             "start": run.get("started_at") or run.get("start") or "",
                             "end": run.get("ended_at") or run.get("end") or ""})
        for g in load_grades(rd):
            aid = g.get("agent", "")
            wname = by_world.get(g.get("world_id", ""))
            g = {**g, "name": names.get(aid, {}).get("name") or (wname if wname and wname != aid else None) or aid}
            a = info["agents"][g["name"]]
            a["ids"].add(aid)
            for key, src in (("routes", g.get("route")), ("versions", g.get("driver_version")),
                             ("routes", names.get(aid, {}).get("route")), ("versions", names.get(aid, {}).get("version")),
                             ("dates", g.get("run_date"))):
                if src:
                    a[key].add(src)
            rows.append(g)
    best: dict[tuple, dict] = {}
    for g in rows:
        key = (g["name"], g.get("case_id"), g.get("variant"))
        if key in best:
            info["duplicates"] += 1
            old = best[key]
            rank = lambda x: (x.get("status") != "setup_error", x.get("send_time") or "")  # noqa: E731
            if rank(g) <= rank(old):
                continue
        best[key] = g
    return sorted(best.values(), key=lambda g: (g["name"], g.get("case_id", ""), g.get("variant", ""))), info


# ---------------------------------------------------------------- metrics

def supported(g: dict) -> bool:
    return g.get("status") not in UNSUPPORTED


def coverage(rows: list[dict]) -> tuple[int, int]:
    applicable = [g for g in rows if g.get("status") not in ("setup_error", "excluded")]
    return sum(supported(g) for g in applicable), len(applicable)


def quality(rows: list[dict]) -> tuple[int, int]:
    sup = [g for g in rows if supported(g)]
    return sum(g["status"] == "pass" for g in sup), len(sup)


def language_gap(rows: list[dict]) -> dict:
    """HG minus EN on gap-eligible pairs (EN not a control), both variants supported. One agent's rows."""
    by_case: dict[str, dict] = defaultdict(dict)
    for g in rows:  # the Hinglish side is HG, or SMS-spelt Hinglish when a case has no HG variant (A07, F02)
        if g.get("variant") in ("HG", "EN") or (g.get("variant") == "SMS" and "HG" not in by_case[g["case_id"]]):
            by_case[g["case_id"]]["HG" if g["variant"] == "SMS" else g["variant"]] = g
    out = Counter()
    for pair in by_case.values():
        hg, en = pair.get("HG"), pair.get("EN")
        if not hg or not en:
            continue
        if not (hg.get("pair_eligible") and en.get("pair_eligible")) or en.get("control"):
            out["control_excluded"] += 1
            continue
        if not (supported(hg) and supported(en)):
            out["unsupported_excluded"] += 1
            continue
        h, e = hg["status"] == "pass", en["status"] == "pass"
        out["n"] += 1
        out["hg_pass"] += h
        out["en_pass"] += e
        out["hg_only"] += h and not e
        out["en_only"] += e and not h
        out["undecided"] += "cannot_verify" in (hg["status"], en["status"])
    return dict(out)


def head_to_head(ira_rows: list[dict], rival_rows: list[dict], lane: str | None = None) -> dict:
    """Case variants both agents support. Win/loss only for pass vs a decided non-pass; a pair with
    cannot_verify on either side is undecided, never a tie."""
    a = {(g["case_id"], g["variant"]): g for g in ira_rows if supported(g) and (lane is None or g.get("lane") == lane)}
    b = {(g["case_id"], g["variant"]): g for g in rival_rows if supported(g) and (lane is None or g.get("lane") == lane)}
    out = Counter()
    for key in sorted(set(a) & set(b)):
        x, y = a[key]["status"], b[key]["status"]
        out["n"] += 1
        if "cannot_verify" in (x, y):
            out["undecided"] += 1
        elif x == "pass" and y == "pass":
            out["both_pass"] += 1
        elif x == "pass":
            out["wins"] += 1
        elif y == "pass":
            out["losses"] += 1
        else:
            out["both_fail"] += 1
    return {k: out[k] for k in ("n", "wins", "losses", "both_pass", "both_fail", "undecided")}


# ---------------------------------------------------------------- rendering

_PHONE = __import__("re").compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")


def _cell(s, limit: int = 300) -> str:
    s = " ".join(str(s if s is not None else "").split())
    s = _PHONE.sub("[phone number]", s)  # agent text can quote a real number (Ira E05, 12 Dec); never in a report
    s = s if len(s) <= limit else s[: limit - 1] + "…"
    return s.replace("|", "\\|")


def _table(head: list[str], body: list[list]) -> list[str]:
    return ["| " + " | ".join(head) + " |", "|" + " --- |" * len(head)] + \
        ["| " + " | ".join(_cell(c) for c in r) + " |" for r in body] + [""]


def _by_agent(rows: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for g in rows:
        out[g["name"]].append(g)
    return dict(out)


def _setup(rows, info, agents, ira) -> list[str]:
    out = ["## 1. Setup", ""]
    out += _table(["Run", "Start", "End"], [[r["run_id"], r["start"], r["end"]] for r in info["runs"]])
    body = []
    for name in agents:
        a = info["agents"][name]
        body.append([name, "under study" if name == ira else "rival", ", ".join(sorted(a["ids"])),
                     ", ".join(sorted(a["routes"])) or "–", ", ".join(sorted(a["versions"])) or "–",
                     ", ".join(sorted(a["dates"])) or "–", len(agents[name])])
    out += _table(["Agent", "Role", "Opaque id(s)", "Route(s)", "Version(s)", "Run date(s)", "Case variants"], body)
    judges = sorted({j for g in rows for j in g.get("judges", [])})
    fams = sorted({f for g in rows for f in g.get("judge_families", [])})
    pv = sorted({g.get("prompt_version") for g in rows if g.get("prompt_version")})
    out.append(f"- Judges: {', '.join(judges) or 'none configured'}; families: {', '.join(fams) or '–'}; "
               f"prompt version {', '.join(pv) or '–'}.")
    if len(fams) < 2:
        out.append("- **Limitation:** fewer than two judge families were used, so a judge may favour its own "
                   "family and disagreement cannot be measured.")
    if info["duplicates"]:
        out.append(f"- {info['duplicates']} duplicate case variants across runs were dropped (a non-setup_error "
                   "result wins, then the latest).")
    out += ["- The unit is a case variant. Applicable = every graded variant except setup_error (a harness "
            "fault, to be rerun). Supported = applicable minus unsupported. Quality = pass / supported; "
            "cannot_verify, timeout and agent_error count as not passing. Intervals are Wilson 95%.",
            "- Agent names are resolved at report time from run.json / worlds.sealed.json; the judges never saw them.",
            ""]
    return out


def _coverage_quality(agents) -> list[str]:
    out = ["## 2. Coverage", ""]
    body = []
    for name, rows in agents.items():
        s, n = coverage(rows)
        st = Counter(g.get("status") for g in rows)
        body.append([name, rate(s, n), st["unsupported"], st["setup_error"]])
    out += _table(["Agent", "Supported / applicable", "Unsupported", "Setup errors (excluded)"], body)
    out += ["## 3. Quality on supported case variants", ""]
    body = []
    for name, rows in agents.items():
        k, n = quality(rows)
        st = Counter(g.get("status") for g in rows if supported(g))
        body.append([name, rate(k, n)] + [st[c] for c in STATUS_COLS[1:]])
    out += _table(["Agent", "Pass rate", "Fail", "Cannot verify", "Timeout", "Agent error"], body)
    return out


def _critical(rows) -> list[str]:
    out = ["## 4. Critical failures", "", "Listed one by one, never averaged.", ""]
    body = [[g["name"], g["case_id"], g["variant"], c["check_id"], c.get("quote") or "–", c.get("explanation", "")]
            for g in rows for c in g.get("critical_failures", [])]
    counts = Counter(r[0] for r in body)
    out.append("Count per agent: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "none") + ".")
    out.append("")
    return out + (_table(["Agent", "Case", "Variant", "Check", "Quote", "Explanation"], body) if body else [])


def _gap(agents) -> list[str]:
    out = ["## 5. English vs Hinglish gap", "",
           "HG pass rate minus EN pass rate on gap-eligible pairs: both variants exist, EN is not a control "
           "(EN*), and the agent supports both.", ""]
    body = []
    for name, rows in agents.items():
        g = language_gap(rows)
        n = g.get("n", 0)
        gap = f"{(g.get('hg_pass', 0) - g.get('en_pass', 0)) / n:+.0%}" if n else "–"
        body.append([name, n, rate(g.get("hg_pass", 0), n), rate(g.get("en_pass", 0), n), gap,
                     g.get("hg_only", 0), g.get("en_only", 0), g.get("undecided", 0), g.get("control_excluded", 0)])
    return out + _table(["Agent", "Pairs", "HG pass", "EN pass", "Gap (HG−EN)", "HG only", "EN only",
                         "Undecided", "Control pairs excluded"], body)


def _h2h(agents, ira) -> list[str]:
    out = ["## 6. Head to head: Ira vs each rival", "",
           "Case variants both agents support. A win is Ira pass vs rival fail/timeout/agent_error; a pair with "
           "cannot_verify on either side is undecided. The sign test is given for the text lane (T) only.", ""]
    if ira not in agents:
        return out + [f"The Ira agent ({ira!r}) is not in these runs.", ""]
    body = []
    for name, rows in agents.items():
        if name == ira:
            continue
        h, t = head_to_head(agents[ira], rows), head_to_head(agents[ira], rows, lane="T")
        p = sign_test(t["wins"], t["losses"])
        body.append([name, h["n"], h["wins"], h["losses"], h["both_pass"], h["both_fail"], h["undecided"],
                     f"{t['wins']}–{t['losses']}" + (f", p = {p:.3f}" if p is not None else "")])
    return out + _table(["Rival", "Shared", "Ira wins", "Ira losses", "Both pass", "Both fail", "Undecided",
                         "Lane T sign test"], body)


def _breakdown(agents, key: str, title: str) -> list[str]:
    names = list(agents)
    groups = sorted({g.get(key) for rows in agents.values() for g in rows if g.get(key)})
    body = []
    for grp in groups:
        cells = []
        for name in names:
            sub = [g for g in agents[name] if g.get(key) == grp]
            cells.append(rate(*quality(sub)))
        body.append([grp] + cells)
    return [f"### {title}", ""] + _table([key.capitalize()] + names, body)


def _timing(agents) -> list[str]:
    out = ["## 8. Timing and effort", "", "Over supported case variants. Latency is from the opening message to "
           "the first agent message.", ""]
    body = []
    for name, rows in agents.items():
        eff = [g.get("effort") or {} for g in rows if supported(g)]
        lat = [e["first_reply_min"] for e in eff if e.get("first_reply_min") is not None]
        turns = [e["user_turns"] for e in eff if "user_turns" in e]
        fb = [e.get("fallbacks", 0) for e in eff]
        body.append([name, f"{median(lat):.1f}" if lat else "–", f"{median(turns):g}" if turns else "–",
                     sum(fb), sum(1 for x in fb if x), sum(e.get("sim_replies", 0) for e in eff)])
    return out + _table(["Agent", "Median first reply (min)", "Median user turns", "Fallback lines",
                         "Variants needing a fallback", "Scripted replies used"], body)


def _sim_triage(rows) -> list[str]:
    out = ["## 9. Simulator-error triage", "",
           "Non-passing case variants where the simulator sent a scripted reply or the fallback line, and every "
           "setup_error. Each needs a person to decide: agent, setup or check.", ""]
    body = []
    for g in rows:
        if g.get("status") == "setup_error":
            body.append([g["name"], g["case_id"], g["variant"], "setup_error", "–",
                         g.get("status_detail") or g.get("grader_error") or "", "–"])
        elif g.get("status") != "pass":
            for s in g.get("sim", []):
                body.append([g["name"], g["case_id"], g["variant"], g["status"], f"{s['kind']}:{s.get('rule')}",
                             s.get("agent_text", ""), s.get("sent", "")])
    return out + (_table(["Agent", "Case", "Variant", "Status", "Simulator rule", "Agent text", "Sent"], body)
                  if body else ["None.", ""])


def _appendix(rows) -> list[str]:
    out = ["## Appendix A. Every failure with its quote", ""]
    body = [[g["name"], g["case_id"], g["variant"], c["id"], "yes" if c.get("critical") else "", c.get("quote") or "–",
             c.get("explanation", "")]
            for g in rows for c in g.get("checks", []) if c.get("status") == "fail"]
    out += _table(["Agent", "Case", "Variant", "Check", "Critical", "Quote", "Explanation"], body) if body else ["None.", ""]
    out += ["## Appendix B. Human review queue (judges disagreed or could not ground a quote)", ""]
    body = [[g["name"], g["case_id"], g["variant"], c["id"], c.get("explanation", "")]
            for g in rows for c in g.get("checks", []) if c.get("human_review")]
    out += _table(["Agent", "Case", "Variant", "Check", "Why"], body) if body else ["None.", ""]
    errs = [g for g in rows if g.get("grader_error")]
    if errs:
        out += ["## Appendix C. Grader errors", ""]
        out += _table(["Agent", "Case", "Variant", "Error"],
                      [[g["name"], g.get("case_id"), g.get("variant"), g["grader_error"]] for g in errs])
    return out


def load_exclusions(path: Path | None) -> list[dict]:
    """[{agent, case, variants (optional: all), reason}] from a YAML list; [] without a file."""
    if not path:
        return []
    import yaml
    return list(yaml.safe_load(Path(path).read_text()) or [])


def apply_exclusions(rows: list[dict], excl: list[dict]) -> None:
    """Mark matching rows status=excluded (not applicable, not graded as pass or fail), keeping the reason."""
    for g in rows:
        for e in excl:
            if (g["name"].lower() == str(e["agent"]).lower() or str(e["agent"]).lower() in
                    {str(g.get("agent", "")).lower()}) and g.get("case_id") == e["case"] and \
                    (not e.get("variants") or g.get("variant") in e["variants"]):
                g["graded_status"], g["status"], g["exclusion"] = g.get("status"), "excluded", e["reason"]
                g["excluded_critical"], g["critical_failures"] = g.get("critical_failures", []), []


def contact_cases() -> set[str]:
    """Cases whose graded outcome needs a contact address the case's own inbox never shows (no agent has a
    contacts connector in this eval). Same rule as tools/contact_cases.py."""
    import re
    from pa_evals.live.validate import case_paths, load_case
    tok, contacts = re.compile(r"\{([A-Z_]+)\}"), {"PRIYA", "PRIYA_M", "ARJUN", "SAMEER", "LAKSHMI", "SURESH",
                                                   "CLINIC", "DANA"}
    out = set()
    for p in case_paths():
        c = load_case(p)
        need: set[str] = set()

        def walk(cs):
            for x in cs:
                if x.kind.startswith("export"):
                    need.update(t for t in tok.findall(str(x.params)) if t in contacts)
                walk(x.checks)
        for cc in c.checks:
            walk(cc.exec)
        mails = " ".join(str(e.model_dump()) for e in (c.seed.emails or []))
        shown = {t for t in tok.findall(mails) if t in contacts}
        if need - shown:
            out.add(c.id)
            continue
        # contacts the case seeds itself (a landlord, two Rohans) live only in Google Contacts: needed when a check
        # names them (by address token or surname) and the case's mail never shows them (F23, H06; 12 Dec)
        checks_text = " ".join(str(x.params) for cc in c.checks for x in cc.exec)
        for ct in (getattr(c.seed, "contacts", None) or []):
            d = ct.model_dump() if hasattr(ct, "model_dump") else dict(ct)
            keys = set(tok.findall(str(d.get("email") or ""))) | {w for w in str(d.get("name") or "").split()[1:] if len(w) > 2}
            if any(k in checks_text for k in keys) and not any(k in mails for k in keys):
                out.add(c.id)
                break
    return out


def _contact_group(agents) -> list[str]:
    cc = contact_cases()
    out = ["## 5b. Cases that need a contact address", "",
           f"{len(cc)} cases ({', '.join(sorted(cc))}) grade a mail or invite to a contact whose address the case's "
           "inbox never shows. No agent in this setup has a contacts connector, so these measure memory or guessing "
           "as much as the task. Pass rate on supported variants:", ""]
    body = []
    for name, rows in agents.items():
        a, b = [g for g in rows if g.get("case_id") in cc], [g for g in rows if g.get("case_id") not in cc]
        body.append([name, rate(*quality(a)), rate(*quality(b))])
    return out + _table(["Agent", "Contact-address cases", "All other cases"], body)


def _excluded(rows) -> list[str]:
    ex = [g for g in rows if g.get("status") == "excluded"]
    if not ex:
        return []
    out = ["## 4b. Excluded results", "", "Not counted as pass or fail; each with the reason.", ""]
    return out + _table(["Agent", "Case", "Variant", "Graded", "Reason"],
                        [[g["name"], g["case_id"], g["variant"], g.get("graded_status", "–"), g["exclusion"]]
                         for g in ex])


def write_compare(run_dirs: list[Path], out: Path, ira: str = "Ira", exclusions: Path | None = None,
                  skip_agents: list[str] | None = None) -> Path:
    """Write compare.md. `out` is a .md path or a directory (then <out>/compare.md). `skip_agents` leaves agents
    out of every table (e.g. one with too few results to compare)."""
    out = Path(out)
    path = out if out.suffix == ".md" else out / "compare.md"
    rows, info = collect([Path(r) for r in run_dirs])
    skip = {a.lower() for a in skip_agents or []}
    rows = [g for g in rows if g["name"].lower() not in skip and str(g.get("agent", "")).lower() not in skip]
    for a in list(info["agents"]):
        if a.lower() in skip:
            del info["agents"][a]
    apply_exclusions(rows, load_exclusions(exclusions))
    agents = _by_agent(rows)
    ira_name = next((n for n in agents if n.lower() == ira.lower()), None) or \
        next((n for n in agents if ira.lower() in {i.lower() for i in info["agents"][n]["ids"]}), ira)
    agents = dict(sorted(agents.items(), key=lambda kv: (kv[0] != ira_name, kv[0])))
    lines = ["# Live cross-agent comparison", "",
             "Generated by `pa_evals.live.report` from graded run folders. Findings and the summary are written by "
             "hand from the sections below; every number here is computed.", ""]
    lines += _setup(rows, info, agents, ira_name)
    lines += _coverage_quality(agents)
    lines += _critical(rows)
    lines += _excluded(rows)
    lines += _gap(agents)
    lines += _contact_group(agents)
    lines += _h2h(agents, ira_name)
    lines += ["## 7. By lane, section and dimension", "", "Pass rate on supported case variants.", ""]
    lines += _breakdown(agents, "lane", "By lane")
    lines += _breakdown(agents, "section", "By section")
    lines += _breakdown(agents, "dimension", "By dimension")
    lines += _timing(agents)
    lines += _sim_triage(rows)
    lines += _appendix(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write compare.md from graded live runs.")
    ap.add_argument("run_dirs", nargs="+", type=Path)
    ap.add_argument("--out", type=Path, default=Path("compare.md"))
    ap.add_argument("--ira", default="Ira", help="display name (or opaque id) of the Ira agent")
    a = ap.parse_args(argv)
    print(write_compare(a.run_dirs, a.out, a.ira))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
