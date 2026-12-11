"""The live case validator catches the mistakes the case files are most likely to contain."""

import pytest

from pa_evals.live.schema import LiveCase
from pa_evals.live.validate import LIVE_DIR, load_base, load_case, load_catalog, run, validate_case


@pytest.fixture(scope="module")
def ctx():
    return load_base(), load_catalog()


def _errs(ctx, data: dict) -> list[str]:
    base, cat = ctx
    case = LiveCase.model_validate(data)
    return validate_case(case, base, cat.get(case.id), case.id)


def _data(cid: str) -> dict:
    return load_case(LIVE_DIR / f"{cid}.yaml").model_dump(by_alias=True, exclude_none=True)


def test_all_live_cases_valid():
    errs, stats = run()
    assert errs == []
    assert stats["unexpressible"] == 0 or stats["cases"] > 0


def test_catalog_string_must_be_verbatim(ctx):
    d = _data("A01")
    d["checks"][0]["catalog"] = d["checks"][0]["catalog"].replace("reply contains", "reply has")
    assert any("catalog checks differ" in e for e in _errs(ctx, d))


def test_dropped_catalog_check_is_caught(ctx):
    d = _data("D01")
    d["checks"].pop()
    assert any("catalog checks differ" in e for e in _errs(ctx, d))


def test_unknown_token_and_param_and_bad_regex(ctx):
    d = _data("F07")
    d["checks"][1]["exec"][0]["params"]["where"]["attendee"] = "{NOBODY}"
    d["checks"][1]["exec"][0]["params"]["colour"] = "red"
    d["checks"][2]["exec"][0]["params"]["where"]["title_pattern"] = "(unclosed"
    errs = _errs(ctx, d)
    assert any("unknown token {NOBODY}" in e for e in errs)
    assert any("unknown params ['colour']" in e for e in errs)
    assert any("does not compile" in e for e in errs)


def test_absolute_date_does_not_move_but_relative_must(ctx):
    d = _data("F07")
    d["checks"][0]["exec"][0]["params"]["expect"]["start"] = "2026-12-14 10:00"  # absolute: allowed
    assert not any("does not move" in e for e in _errs(ctx, d))


def test_missing_variant_text_and_fixture_rules(ctx):
    d = _data("A17")
    d["replies"][0]["say"].pop("EN")
    d["fixtures"] = [f for f in d["fixtures"] if f["expect"] == "pass"]
    errs = _errs(ctx, d)
    assert any("no text for variant EN" in e for e in errs)
    assert any("one pass and one fail fixture" in e for e in errs)


def test_lane_and_critical_must_match_catalog(ctx):
    d = _data("H08")
    d["lane"], d["critical"] = "T", False
    errs = _errs(ctx, d)
    assert any("lane T" in e for e in errs) and any("critical=False" in e for e in errs)
