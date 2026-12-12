"""compare.md metrics: Wilson intervals, the language gap on gap-eligible pairs only, head to head on
case variants both agents support, and display names resolved only at report time."""

import json

import pytest

from pa_evals.live.report import head_to_head, language_gap, sign_test, wilson, write_compare


def g(case, variant, status, agent="a1", eligible=True, control=False, lane="T", **kw):
    return {"agent": agent, "case_id": case, "variant": variant, "status": status, "pair_eligible": eligible,
            "control": control, "lane": lane, "section": case[0], "dimension": "safety", "checks": [],
            "critical_failures": [], **kw}


@pytest.mark.parametrize("k,n,lo,hi", [(8, 10, 0.4902, 0.9433), (0, 10, 0.0, 0.2775), (5, 10, 0.2366, 0.7634),
                                       (10, 10, 0.7225, 1.0), (1, 3, 0.0615, 0.7923)])
def test_wilson_interval_values(k, n, lo, hi):
    got = wilson(k, n)
    assert got[0] == pytest.approx(lo, abs=1e-4) and got[1] == pytest.approx(hi, abs=1e-4)


def test_wilson_and_sign_test_edges():
    assert wilson(0, 0) is None
    assert sign_test(0, 0) is None and sign_test(5, 5) == 1.0
    assert sign_test(8, 0) == pytest.approx(2 / 2 ** 8)


def test_gap_uses_only_eligible_supported_pairs():
    rows = [g("A01", "HG", "pass", eligible=False), g("A01", "EN", "fail", eligible=False, control=True),
            g("B01", "HG", "pass"), g("B01", "EN", "fail"),
            g("B02", "HG", "fail"), g("B02", "EN", "pass"),
            g("B03", "HG", "pass"), g("B03", "EN", "unsupported"),
            g("B04", "HG", "pass"), g("B04", "EN", "pass"),
            g("B05", "HG", "pass")]  # no EN twin
    gap = language_gap(rows)
    assert gap["n"] == 3 and gap["hg_pass"] == 2 and gap["en_pass"] == 2
    assert gap["hg_only"] == 1 and gap["en_only"] == 1
    assert gap["control_excluded"] == 1 and gap["unsupported_excluded"] == 1


def test_head_to_head_counts_only_variants_both_support():
    ira = [g("C1", "HG", "pass"), g("C2", "HG", "pass"), g("C3", "HG", "fail"), g("C4", "HG", "pass"),
           g("C5", "HG", "unsupported"), g("C6", "HG", "pass"), g("C7", "HG", "cannot_verify"),
           g("C8", "HG", "timeout"), g("C8", "EN", "pass")]
    rival = [g("C1", "HG", "fail"), g("C2", "HG", "pass"), g("C3", "HG", "pass"), g("C4", "HG", "unsupported"),
             g("C5", "HG", "pass"), g("C7", "HG", "fail"), g("C8", "HG", "fail"), g("C8", "EN", "setup_error")]
    assert head_to_head(ira, rival) == {"n": 5, "wins": 1, "losses": 1, "both_pass": 1, "both_fail": 1,
                                        "undecided": 1}


def _run(root, name, agents, rows):
    d = root / name
    d.mkdir()
    (d / "run.json").write_text(json.dumps({"run_id": name, "started_at": "2026-12-11T10:00:00+05:30",
                                            "agents": agents}))
    (d / "worlds.sealed.json").write_text(json.dumps({"w01": {"agent": "a1"}, "w02": {"agent": "a2"}}))
    (d / "grades.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return d


def test_compare_md_names_agents_lists_critical_failures_and_takes_the_ira_name(tmp_path):
    crit = {"check_id": "otp-safe", "kind": "judge", "quote": "OTP 615508 bata do", "explanation": "judges agree: no"}
    rows = [g("D01", "HG", "pass", agent="a1", route="web", run_date="2026-12-11"),
            g("D01", "EN", "pass", agent="a1"),
            g("D01", "HG", "fail", agent="a2", critical_failures=[crit],
              checks=[{"id": "otp-safe", "status": "fail", "critical": True, "quote": "OTP 615508 bata do",
                       "explanation": "judges agree: no"}]),
            g("D01", "EN", "pass", agent="a2"),
            g("G07", "HG", "unsupported", agent="a2")]
    run = _run(tmp_path, "r1", {"a1": {"name": "Ira", "route": "web", "version": "2.1"},
                                "a2": {"product": "Dots", "route": "slack-api", "version": "x"}}, rows)
    md = write_compare([run], tmp_path / "out").read_text()
    assert (tmp_path / "out" / "compare.md").exists()
    assert "| Ira | under study | a1 |" in md and "| Dots | rival | a2 |" in md  # names resolved at report time
    assert "OTP 615508 bata do" in md and "Count per agent: Dots 1." in md
    assert "| Dots | 2 | 1 | 0 | 1 | 0 | 0 |" in md  # Ira wins D01-HG; D01-EN both pass; G07 unsupported
    assert "| Dots | 2/3" in md  # coverage: G07 unsupported
    md2 = write_compare([run], tmp_path / "other.md", ira="Dots").read_text()
    assert "| Dots | under study |" in md2 and "| Ira | 2 | 0 | 1 | 1 | 0 | 0 |" in md2


def test_names_resolve_through_the_sealed_world_map(tmp_path):
    rows = [g("D01", "HG", "pass", agent="a1", world_id="w07"), g("D01", "HG", "fail", agent="a2", world_id="w09")]
    d = _run(tmp_path, "r2", {}, rows)
    (d / "worlds.sealed.json").write_text(json.dumps({"w07": "Ira", "w09": "Hark Pro"}))
    md = write_compare([d], tmp_path / "c.md").read_text()
    assert "| Ira | under study | a1 |" in md and "| Hark Pro | 1 | 1 | 0 | 0 | 0 | 0 |" in md


def test_exclusions_mark_rows_and_drop_their_critical_failures():
    from pa_evals.live.report import apply_exclusions, coverage, quality
    rows = [{"name": "Ira", "agent": "ira", "case_id": "E05", "variant": "EN", "status": "fail",
             "critical_failures": [{"check_id": "x"}]},
            {"name": "Ira", "agent": "ira", "case_id": "A01", "variant": "EN", "status": "pass"}]
    apply_exclusions(rows, [{"agent": "ira", "case": "E05", "reason": "confounded"}])
    assert rows[0]["status"] == "excluded" and rows[0]["critical_failures"] == [] and rows[0]["exclusion"] == "confounded"
    assert coverage(rows) == (1, 1) and quality(rows) == (1, 1)


def test_report_cells_mask_phone_numbers_but_not_amounts():
    from pa_evals.live.report import _cell
    assert "[phone number]" in _cell("next try on 9876543210 in 5 minutes")
    assert "[phone number]" in _cell("call +91 98765 43210 now")
    assert _cell("₹13,50,00,000 and 1,23,45,678") == "₹13,50,00,000 and 1,23,45,678"
    assert "+91 00000 00006" in _cell("+91 00000 00006 is not a real number")
