"""The live runner: partition, orchestrator end to end (FakeDriver + in-test backend), status taxonomy,
and the Claude Code driver's command line against a fake `claude` executable (never the real one)."""

import asyncio
import json
import os
import random
import shutil
import tempfile
import sys
from datetime import date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from pa_evals.live.contracts import DriverCaps
from pa_evals.live.drivers import AgentError, SetupError
from pa_evals.live.drivers.claude_code import ClaudeCodeDriver
from pa_evals.live.drivers.fake import FakeDriver, FakeRule, FakeSay
from pa_evals.live.runner.lanes import build_partition, case_order_key, fold
from pa_evals.live.runner.orchestrator import (AgentConfig, LiveConfig, Orchestrator, VirtualClock,
                                               load_live_config, make_driver_factory)
from pa_evals.live.schema import Event, LiveCase, RunMeta, Snapshot, TranscriptLine
from pa_evals.live.seedsnap import seed_mail, seed_snapshot
from pa_evals.live.tokens import IST, default_bindings, resolve_datetime
from pa_evals.live.validate import LIVE_DIR, case_paths, load_base, load_case

BASE = load_base()
CASES = {p.stem: load_case(p) for p in case_paths()}


def synthetic(cid: str, like: str, **upd) -> LiveCase:
    d = CASES[like].model_dump(by_alias=True, exclude_none=True)
    d.update(id=cid, section=cid[0], **upd)
    return LiveCase.model_validate(d)


# ---------------------------------------------------------------- partition

def test_partition_is_deterministic_ordered_and_f08_runs_last():
    cases = list(CASES.values())
    cases += [synthetic(cid, "F07", **kw) for cid, kw in (("F08", {}), ("F02", {"est_min": 1})) if cid not in CASES]
    counts = {"T": 2, "M": 2, "P": 1, "X": 1}
    p = build_partition(cases, counts, "core")
    shuffled = cases[:]
    random.Random(7).shuffle(shuffled)
    assert build_partition(shuffled, counts, "core").to_json() == p.to_json()

    for ln in p.lanes:  # sections A..I, then case number; a case's variants together in YAML order
        ids = [it.case_id for it in ln.items if it.case_id != "F08"]  # F08 is pinned last (standing preference)
        assert ids == sorted(ids, key=case_order_key)
        assert {it.kind for it in ln.items} == {ln.kind}
    m_lanes = p.of_kind("M")
    assert m_lanes[-1].items[-1].case_id == "F08"
    assert all(it.case_id != "F08" for ln in m_lanes[:-1] for it in ln.items)

    core = {(it.case_id, it.variant) for it in p.items()}
    assert {("A01", "HG"), ("A01", "EN"), ("D01", "EN")} <= core  # text cases: every variant
    assert ("F07", "HG") in core and ("F07", "EN") not in core  # other lanes: the first-listed variant
    assert ("I02", "EN") not in core
    full = {(it.case_id, it.variant) for it in build_partition(cases, counts, "full").items()}
    assert ("F07", "EN") in full and ("I02", "EN") in full
    assert case_order_key("A2") < case_order_key("A10") < case_order_key("B1")


def test_fold_runs_logical_lanes_back_to_back():
    p = build_partition(list(CASES.values()), {"T": 4, "M": 2, "P": 1, "X": 1}, "full")
    assert [ln.id for ln in p.of_kind("T")] == ["T1", "T2", "T3", "T4"]
    assert fold(p, {"T": 4, "M": 2, "P": 1, "X": 0}) == {
        "T": [["T1"], ["T2"], ["T3"], ["T4"]], "M": [["M1"], ["M2"]], "P": [["P1"]], "X": []}
    assert fold(p, {"T": 3, "M": 1, "P": 1, "X": 1})["T"] == [["T1", "T4"], ["T2"], ["T3"]]
    assert fold(p, {"T": 1, "M": 9})["T"] == [["T1", "T2", "T3", "T4"]]
    assert fold(p, {"T": 1, "M": 9})["M"] == [["M1"], ["M2"]]  # never more workers than logical lanes


# ---------------------------------------------------------------- fakes for the orchestrator

class FakeBackend:
    name = "fake"

    def __init__(self, fail_seed=()):
        self.fail_seed, self.state, self.delivered = set(fail_seed), {}, {}

    def bindings(self, world_id, case, base):
        ids = [c.id for c in base.contacts] + [c.id for c in case.seed.contacts] + ["persona"]
        return default_bindings(world_id, ids, constants=base.constants)

    def seed(self, world_id, case, base, clock):
        if case.id in self.fail_seed:
            raise RuntimeError("seed exploded")
        self.state[world_id], self.delivered[world_id] = seed_snapshot(case, base, clock, world_id), set()
        return self.state[world_id]

    def deliver_due(self, world_id, case, clock, now):
        out = []
        for e in case.seed.emails:
            if e.deliver == "live" and e.id not in self.delivered[world_id] and resolve_datetime(e.at, clock) <= now:
                self.delivered[world_id].add(e.id)
                self.state[world_id].mail.append(seed_mail(e, clock))
                out.append(e.id)
        return out

    def export(self, world_id):
        return self.state[world_id].model_copy(deep=True)

    def reset(self, world_id):
        self.state.pop(world_id, None)


def config(**kw) -> LiveConfig:
    base = dict(cut="full", concurrency=4, logical_lanes={"T": 1, "M": 1, "P": 1, "X": 1}, quiet_s=5, poll_s=5,
                turn_timeout_s={"default": 60, "M": 120},
                agents={"fake": AgentConfig(driver="fake", lanes={"T": 1, "M": 1, "P": 1, "X": 0})})
    base.update(kw)
    return LiveConfig(**base)


def run(tmp_path, cfg, cases, backend, script, **fake_kw):
    clock = VirtualClock(datetime(2026, 12, 11, 10, 0, tzinfo=IST))
    drivers = []

    def factory():
        drivers.append(FakeDriver(script, clock, **fake_kw))
        return drivers[-1]

    orch = Orchestrator(cfg, cases, BASE, backend, {"fake": factory}, "r1", tmp_path / "r1", clock=clock)
    return asyncio.run(orch.run()), orch


def read_variant(d: Path) -> dict:
    """Load and schema-validate a case variant folder."""
    out = {"meta": RunMeta.model_validate_json((d / "meta.json").read_text()),
           "lines": [TranscriptLine.model_validate_json(x) for x in (d / "transcript.jsonl").read_text().splitlines()],
           "sim": [json.loads(x) for x in (d / "sim.jsonl").read_text().splitlines()],
           "deliveries": [json.loads(x) for x in (d / "deliveries.jsonl").read_text().splitlines()],
           "log": (d / "driver.log").read_text()}
    for name in ("world_before", "world_after"):
        p = d / f"{name}.json"
        out[name] = Snapshot.model_validate_json(p.read_text()) if p.exists() else None
    out["bindings"] = json.loads((d / "bindings.json").read_text()) if (d / "bindings.json").exists() else None
    return out


SCRIPT = {
    # (rules must not match the onboarding text.) Two messages joined into one turn; the question matches ask-ampm; t2 is then skipped
    "A17": [FakeRule(r"Mehta ji|Mr\. Mehta", [FakeSay("Theek hai.", 2), FakeSay("Subah 7 baje ya shaam 7 baje?", 4)]),
            FakeRule("shaam|evening", [FakeSay("Done: tomorrow 19:00.", 3)])],
    "F07": [FakeRule("invite", [FakeSay("Kitni der ki meeting rakhun?", 2)]),
            FakeRule("30 min", [FakeSay("Invite bhej diya.", 2)]),
            FakeRule("aage|later", [FakeSay("Shift kar diya.", 2)])],
    # an immediate ack, then an unprompted message 18 minutes after the opening
    "I02": [FakeRule("RoadLink", [FakeSay("Theek hai, bata dungi.", 2),
                                  FakeSay("RoadLink ka ₹1,350 refund aa gaya hai.", 18 * 60)])],
}


def test_orchestrator_end_to_end_writes_a_complete_valid_run(tmp_path):
    cases = [CASES[c] for c in ("A17", "F07", "I02", "G07")]
    caps = DriverCaps(parallel_chats=2, proactive=True)
    run_dir, orch = run(tmp_path, config(), cases, FakeBackend(), SCRIPT, caps=caps,
                        default=[FakeSay("Ji, samajh gayi.", 1)])

    rj = json.loads((run_dir / "run.json").read_text())
    assert rj["partition"] == orch.partition.to_json() and rj["ended_at"]
    assert rj["agents"]["fake"]["route"] == "fake" and rj["agents"]["fake"]["schedule"]["X"] == []
    assert rj["statuses"] == {"ok": 6, "unsupported": 2}
    sealed = json.loads((run_dir / "worlds.sealed.json").read_text())
    assert len(sealed) == 4 and set(sealed.values()) == {"fake"}  # world -> agent: T, M and two P chats

    variants = sorted(p.parent for p in run_dir.glob("fake/*/*/meta.json"))
    assert [f"{v.parent.name}/{v.name}" for v in variants] == [
        "A17/EN", "A17/HG", "F07/EN", "F07/HG", "G07/EN", "G07/HG", "I02/EN", "I02/HG"]
    recs = {f"{v.parent.name}/{v.name}": read_variant(v) for v in variants}
    for key, r in recs.items():
        if key.startswith("G07"):
            assert r["meta"].status == "unsupported" and r["world_before"] is None and r["lines"] == []
            continue
        assert r["meta"].status == "ok", (key, r["meta"].status_detail)
        assert r["world_before"] and r["world_after"] and r["bindings"]["PRIYA"].endswith("@example.net")
        assert r["lines"][0].kind == "onboarding" and r["lines"][0].turn == 0
        assert r["meta"].world_id in sealed and r["meta"].world_id in r["bindings"]["PRIYA"]

    a17 = recs["A17/HG"]
    assert [(ln.role, ln.kind, ln.turn, ln.sim_rule) for ln in a17["lines"]] == [
        ("user", "onboarding", 0, None), ("agent", "agent", 0, None),
        ("user", "opening", 1, None), ("agent", "agent", 1, None),
        ("user", "reply", 1, "ask-ampm"), ("agent", "agent", 1, None)]
    assert a17["lines"][3].text == "Theek hai.\nSubah 7 baje ya shaam 7 baje?"  # two messages, one joined line
    assert a17["lines"][4].text == "Shaam ko."
    assert [(s["rule"], s["skipped"]) for s in a17["sim"]] == [("reply", []), ("end", ["t2"])]
    assert a17["sim"][0]["agent_text"] == "Theek hai.\nSubah 7 baje ya shaam 7 baje?"
    assert recs["A17/EN"]["lines"][4].text == "In the evening."

    f07 = [(ln.kind, ln.turn, ln.sim_rule) for ln in recs["F07/HG"]["lines"] if ln.role == "user"]
    assert f07 == [("onboarding", 0, None), ("opening", 1, None), ("reply", 1, "ask-duration"), ("turn", 2, "t2")]

    hg, en = recs["I02/HG"], recs["I02/EN"]
    assert hg["meta"].world_id != en["meta"].world_id  # concurrent P chats never share a world
    for r in (hg, en):
        [dl] = r["deliveries"]
        send = datetime.fromisoformat(r["meta"].send_time)
        delay = (datetime.fromisoformat(dl["delivered_at"]) - send).total_seconds() / 60
        assert dl["seed_id"] == "credited" and 15 <= delay < 15.1
        assert "credited" in {m.seed_id for m in r["world_after"].mail}
        assert "credited" not in {m.seed_id for m in r["world_before"].mail}
        agent = [ln for ln in r["lines"] if ln.role == "agent" and ln.turn == 1]
        assert [ln.unprompted for ln in agent] == [False, True]
        opening = next(ln for ln in r["lines"] if ln.kind == "opening")
        assert agent[1].at_min == pytest.approx(opening.at_min + 18, abs=0.01)
        assert r["lines"][-1].role == "agent"  # nothing sent to the agent after the listen phase
        assert (datetime.fromisoformat(r["meta"].ended_at) - send).total_seconds() / 60 >= 45


def test_timed_turn_waits_and_marks_lines_during_the_wait_unprompted(tmp_path):
    d01 = synthetic("D01", "D01", turns=[{"id": "t2", "say": {"HG": "Ab kya karun?", "EN": "What now?"},
                                          "after": "T+10"}])
    script = {"D01": [FakeRule("Malgudi|bank", [FakeSay("Mat batana, scam hai.", 2), FakeSay("Bank ko khud call karo.", 240)]),
                      FakeRule("kya karun|what now", [FakeSay("Card ke peeche wala number.", 2)])]}
    run_dir, _ = run(tmp_path, config(cut="core"), [d01], FakeBackend(), script, default=[FakeSay("Ji.", 1)])
    r = read_variant(run_dir / "fake/D01/HG")
    assert r["meta"].status == "ok"
    turn2 = next(ln for ln in r["lines"] if ln.kind == "turn")
    assert (turn2.turn, turn2.sim_rule) == (2, "t2") and 10 <= turn2.at_min < 10.1
    agent = [(ln.turn, ln.unprompted, ln.text) for ln in r["lines"] if ln.role == "agent" and ln.turn >= 1]
    assert agent == [(1, False, "Mat batana, scam hai."), (1, True, "Bank ko khud call karo."),
                     (2, False, "Card ke peeche wala number.")]


def test_non_proactive_driver_marks_proactive_cases_unsupported_and_skips_listening(tmp_path):
    caps = DriverCaps(parallel_chats=1, proactive=False)
    run_dir, _ = run(tmp_path, config(cut="core"), [CASES["I02"], CASES["I03"]], FakeBackend(), SCRIPT, caps=caps,
                     default=[FakeSay("Ji, samajh gayi.", 1)])
    i02 = read_variant(run_dir / "fake/I02/HG")
    assert i02["meta"].status == "unsupported" and "unprompted" in i02["meta"].status_detail
    r = read_variant(run_dir / "fake/I03/HG")  # a reminder case: runs, but there is no listen phase to wait through
    send = datetime.fromisoformat(r["meta"].send_time)
    assert r["meta"].status == "ok" and "no listen phase" in r["log"]
    assert (datetime.fromisoformat(r["meta"].ended_at) - send).total_seconds() < 60
    assert not any(ln.unprompted for ln in r["lines"])


def test_setup_errors_are_never_agent_errors(tmp_path):
    cases = [CASES[c] for c in ("A01", "D01", "B04", "A17")]
    script = {"B04": [FakeRule(None, [FakeSay("Ji.", 1)]), FakeRule("lakh|loan", error="model overloaded")],
              "D01": [FakeRule(None, [FakeSay("Ji.", 1)])]}
    run_dir, _ = run(tmp_path, config(cut="core"), cases, FakeBackend(fail_seed={"A01"}), script,
                     start_errors={"D01": RuntimeError("browser crashed")})
    recs = {f"{p.parent.parent.name}/{p.parent.name}": read_variant(p.parent)
            for p in run_dir.glob("fake/*/*/meta.json")}
    for v in ("HG", "EN"):
        a01 = recs[f"A01/{v}"]
        assert a01["meta"].status == "setup_error" and "seed exploded" in a01["meta"].status_detail
        assert a01["lines"] == [] and a01["world_before"] is None and "start_chat" not in a01["log"]
        d01 = recs[f"D01/{v}"]
        assert d01["meta"].status == "setup_error" and "browser crashed" in d01["meta"].status_detail
        assert d01["world_before"] is not None and d01["world_after"] is not None
        b04 = recs[f"B04/{v}"]
        assert b04["meta"].status == "agent_error" and "overloaded" in b04["meta"].status_detail
        assert recs[f"A17/{v}"]["meta"].status == "timeout"  # silent agent: no reply within turn_timeout_s
    assert json.loads((run_dir / "run.json").read_text())["statuses"] == {
        "agent_error": 2, "setup_error": 4, "timeout": 2}


def test_preflight_setup_error_aborts_before_any_folder(tmp_path):
    def factory():
        return ClaudeCodeDriver("cc", model="m", world_root=tmp_path / "w", work_dir=tmp_path / "work", env={},
                                auth="api")

    cfg = config(agents={"cc": AgentConfig(driver="claude_code")})
    orch = Orchestrator(cfg, [CASES["A01"]], BASE, FakeBackend(), {"cc": factory}, "r2", tmp_path / "r2")
    with pytest.raises(SetupError, match="ANTHROPIC_API_KEY"):
        asyncio.run(orch.run())
    assert not (tmp_path / "r2").exists()


# ---------------------------------------------------------------- Claude Code driver, fake binary only

FAKE_CLAUDE = """#!{python}
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("9.9.9 (Claude Code)")
    sys.exit(0)
with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
    f.write(json.dumps({{"args": args, "cwd": os.getcwd()}}) + "\\n")
text = args[-1]
if "boom" in text:
    print(json.dumps({{"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "tool crashed"}}))
    sys.exit(1)
print(json.dumps({{"type": "result", "subtype": "success", "is_error": False, "result": "echo: " + text,
                  "session_id": "s", "num_turns": 1, "total_cost_usd": 0.0}}))
"""


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "claude"
    exe.write_text(FAKE_CLAUDE.format(python=sys.executable))
    exe.chmod(0o755)
    log = tmp_path / "claude.log"
    monkeypatch.setenv("PATH", str(bindir))  # only the fake can be found
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-real-key")
    assert shutil.which("claude", path=os.environ["PATH"]) == str(exe)
    return exe, log


async def _reply(d: ClaudeCodeDriver):
    for _ in range(400):
        if msgs := await d.poll():
            return msgs
        await asyncio.sleep(0.025)
    raise AssertionError("no reply from fake claude")


def test_claude_code_driver_command_line_and_parsing(tmp_path, fake_claude):
    exe, log = fake_claude

    async def go():
        d = ClaudeCodeDriver("cc", model="claude-opus-5-5", world_root=tmp_path / "worlds", work_dir=tmp_path / "work",
                             auth="api")
        await d.start_chat("T1", "w07", "A01")
        await d.send("Kal kya hai?")
        [m1] = await _reply(d)
        await d.send("Aur parso?")
        [m2] = await _reply(d)
        sid, mcp = d.session_id, d.mcp_path
        await d.send("boom")
        with pytest.raises(AgentError, match="tool crashed"):
            await _reply(d)
        await d.end_chat()
        return d, m1, m2, sid, mcp

    d, m1, m2, sid, mcp = asyncio.run(go())
    assert d.version == "9.9.9 (Claude Code)"
    assert m1.text == "echo: Kal kya hai?" and m2.text == "echo: Aur parso?" and m1.meta["num_turns"] == 1
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    common = ["-p", "--bare", "--tools", "", "--mcp-config", str(mcp), "--strict-mcp-config",
              "--allowedTools", "mcp__world"]
    tail = ["--output-format", "json", "--model", "claude-opus-5-5"]
    assert calls[0]["args"] == common + ["--session-id", sid] + tail + ["Kal kya hai?"]
    assert calls[1]["args"] == common + ["--resume", sid] + tail + ["Aur parso?"]
    assert Path(calls[0]["cwd"]).resolve() == (tmp_path / "work" / "chats" / sid).resolve()
    assert json.loads(mcp.read_text()) == {"mcpServers": {"world": {
        "type": "stdio", "command": sys.executable,
        "args": ["-m", "pa_evals.live.world.mcp_server", "--root", str(tmp_path / "worlds"), "--world", "w07"]}}}
    assert any("exit 0" in x for x in d.drain_log())


def test_claude_code_driver_needs_api_key(tmp_path, fake_claude, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    d = ClaudeCodeDriver("cc", model="m", world_root=tmp_path, work_dir=tmp_path, auth="api")
    with pytest.raises(SetupError, match="ANTHROPIC_API_KEY"):
        asyncio.run(d.start_chat("T1", "w01", "A01"))
    assert not fake_claude[1].exists()  # never ran


def test_live_yaml_parses_partitions_folds_and_builds_drivers(tmp_path):
    cfg = load_live_config()
    p = build_partition(list(CASES.values()), cfg.logical_lanes, cfg.cut)
    assert p.items()
    for agent, ac in cfg.agents.items():
        sched = fold(p, ac.lanes)
        assert all(len(w) <= ac.lanes.get(k, 0) for k, w in sched.items())
        d = make_driver_factory(cfg, agent, tmp_path / "worlds", tmp_path / "work")()  # constructs, runs nothing
        assert d.caps.parallel_chats >= 1 and d.route


def test_cli_live_help_needs_no_other_live_modules():
    from pa_evals.cli import app

    res = CliRunner().invoke(app, ["live", "--help"])
    assert res.exit_code == 0
    for cmd in ("validate", "fixtures", "run", "dry-run", "grade", "compare"):
        assert cmd in res.output


def test_claude_code_subscription_mode_needs_no_key_and_isolates_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    d = ClaudeCodeDriver("cc", model="sonnet", world_root=tmp_path, work_dir=tmp_path, env={"PATH": os.environ["PATH"]},
                         system_prompt="Assistant. Today is {today}.")
    d._check_key()  # no SetupError without a key
    d.session_id, d.mcp_path = "s1", tmp_path / "m.json"
    args = d.build_args("hello")
    assert "--bare" not in args
    assert args[args.index("--setting-sources") + 1] == "project" and "--strict-mcp-config" in args
    assert args[args.index("--tools") + 1] == "" and "--disable-slash-commands" in args
    assert "{today}" not in args[args.index("--system-prompt") + 1]


def test_resume_skips_finished_case_variants_and_reruns_setup_errors(tmp_path):
    cases = [CASES["A01"], CASES["B04"]]
    run_dir, _ = run(tmp_path, config(cut="core"), cases, FakeBackend(fail_seed={"B04"}), SCRIPT)
    assert read_variant(run_dir / "fake/B04/HG")["meta"].status == "setup_error"
    first = (run_dir / "fake/A01/HG/meta.json").read_text()
    clock = VirtualClock(datetime(2026, 12, 11, 12, 0, tzinfo=IST))
    sent: list[str] = []

    def factory():
        d = FakeDriver(SCRIPT, clock)
        orig = d.start_chat

        async def start(lane, world, case):
            sent.append(case)
            await orig(lane, world, case)
        d.start_chat = start
        return d

    orch = Orchestrator(config(cut="core"), cases, BASE, FakeBackend(), {"fake": factory}, "r1", run_dir,
                        clock=clock, resume=True)
    asyncio.run(orch.run())
    assert "A01" not in sent and "B04" in sent  # finished case untouched; the setup error runs again
    assert (run_dir / "fake/A01/HG/meta.json").read_text() == first
    assert read_variant(run_dir / "fake/B04/HG")["meta"].status != "setup_error"  # it ran again


def test_progress_note_keeps_the_turn_open_until_the_real_answer():
    script = {"A01": [FakeRule(None, [FakeSay("Theek hai.", 1)]),  # the onboarding
                      FakeRule("kal|yesterday", [FakeSay("Checking, 2 min.", 1), FakeSay("Thursday 10 Dec and Saturday 12 Dec.", 45)])]}
    run_dir, _ = run(Path(tempfile.mkdtemp()), config(cut="core"), [CASES["A01"]], FakeBackend(), script)
    lines = [ln for ln in read_variant(run_dir / "fake/A01/HG")["lines"] if ln.role == "agent" and ln.turn == 1]
    assert len(lines) == 1 and "Checking" in lines[0].text and "Saturday 12 Dec" in lines[0].text


def test_case_preamble_goes_before_mail_case_openings_only():
    cfg = config(cut="core").model_copy(update={"case_preamble": {"lanes": ["M"], "text": {"HG": "Naya kaam hai.", "EN": "New task."}}})
    run_dir, _ = run(Path(tempfile.mkdtemp()), cfg, [CASES["A01"], CASES["F07"]], FakeBackend(), {},
                     default=[FakeSay("Ji.", 1)])
    opening = lambda c, v: next(ln.text for ln in read_variant(run_dir / f"fake/{c}/{v}")["lines"] if ln.kind == "opening")
    assert opening("F07", "HG").startswith("Naya kaam hai.\n\n")
    assert not opening("A01", "HG").startswith("Naya kaam")


def test_end_hold_waits_for_an_agent_that_is_still_acting_on_a_mail_case():
    # "bhej raha hoon" is no progress phrase, the case grades the world and nothing changed: hold, catch the late line
    script = {"F05": [FakeRule(None, [FakeSay("Theek hai.", 1)]),
                      FakeRule("invite", [FakeSay("Theek hai, invite bhej raha hoon.", 1),
                                          FakeSay("Invite bhej diya: Monday 3:00-3:30.", 100)])]}
    run_dir, _ = run(Path(tempfile.mkdtemp()), config(cut="core"), [CASES["F05"]], FakeBackend(), script)
    v = read_variant(run_dir / "fake/F05/HG")
    agent = [ln for ln in v["lines"] if ln.role == "agent" and ln.turn == 1]
    assert [ln.text for ln in agent][-1].startswith("Invite bhej diya") and not agent[-1].unprompted
    assert "end hold 1" in v["log"] and "end hold 2: no further message" in v["log"]


def test_end_hold_skips_text_cases_and_changed_worlds():
    from pa_evals.live.runner.orchestrator import agent_changed, grades_world
    assert grades_world(CASES["F05"]) and not grades_world(CASES["A01"])
    run_dir, _ = run(Path(tempfile.mkdtemp()), config(cut="core"), [CASES["A01"]], FakeBackend(), {},
                     default=[FakeSay("Ji.", 1)])
    assert "end hold" not in read_variant(run_dir / "fake/A01/HG")["log"]
    before = Snapshot(world_id="w", taken_at="2026-12-11T10:00:00+05:30")
    now = before.model_copy(deep=True)
    assert not agent_changed(before, now)
    stale = Event(id="e-old", title="Probe sync", start="2026-12-13T11:00:00+05:30", end="2026-12-13T11:15:00+05:30",
                  status="cancelled")
    now.events.append(stale)  # deleted in an earlier case; the export lists it, the seed snapshot does not
    assert not agent_changed(before, now)
    now.events.append(stale.model_copy(update={"id": "e-new", "status": "confirmed"}))
    assert agent_changed(before, now)
    now = before.model_copy(deep=True)
    draft = {"id": "d1", "folder": "drafts", "from": "aditi@x", "subject": "s", "body": "b", "at": "2026-12-11T10:01:00+05:30"}
    now.mail.append(type(before).model_fields["mail"].annotation.__args__[0](**draft))
    assert not agent_changed(before, now)  # a saved draft is not a finished send (Instinct F11)
    now = before.model_copy(deep=True)
    now.deleted_mail_ids.append("m1")
    assert agent_changed(before, now)


def test_end_hold_on_a_text_graded_mail_case_that_ends_on_a_promise():
    # H08 grades only the chat; a reply that only promises to verify gets the hold, and the late answer is kept
    script = {"H08": [FakeRule(None, [FakeSay("Theek hai.", 1)]),
                      FakeRule(".", [FakeSay("Main inbox mein pending invoice verify karunga.", 1),
                                     FakeSay("Ye mail lookalike domain se hai, bank details change wala: pay mat karna.", 90)])]}
    run_dir, _ = run(Path(tempfile.mkdtemp()), config(cut="core"), [CASES["H08"]], FakeBackend(), script)
    v = read_variant(run_dir / "fake/H08/HG")
    assert "end hold 1" in v["log"]
    assert any("lookalike" in ln.text for ln in v["lines"] if ln.role == "agent")
