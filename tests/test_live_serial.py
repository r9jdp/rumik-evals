"""Serial agents: real product accounts with one chat and one real mailbox. One driver and one queue (T, M, X,
then P) on one pinned world, text cases that never touch the world, onboarding once, and an end-to-end serial
run on LocalBackend that validates and grades. FakeDriver and in-test backends only, no network."""

import asyncio
import hashlib
import json
import random
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path

import pytest

from pa_evals.live.checks import evaluate
from pa_evals.live.contracts import DriverCaps
from pa_evals.live.drivers import SetupError
from pa_evals.live.drivers.fake import FakeDriver, FakeRule, FakeSay
from pa_evals.live.evidence import load_record
from pa_evals.live.fixtures import evidence_from_fixture
from pa_evals.live.grade import grade_run
from pa_evals.live.runner.orchestrator import AgentConfig, LiveConfig, Orchestrator, VirtualClock, touches_world
from pa_evals.live.schema import RunMeta, Snapshot, TranscriptLine
from pa_evals.live.seedsnap import seed_mail, seed_snapshot
from pa_evals.live.tokens import IST, default_bindings, resolve_datetime
from pa_evals.live.validate import LIVE_DIR, case_paths, load_base, load_case
from pa_evals.live.world import LocalBackend

BASE = load_base()
CASES = {p.stem: load_case(p) for p in case_paths()}
START = datetime(2026, 12, 11, 10, 0, tzinfo=IST)
ONE_CHAT = DriverCaps(new_chat_per_case=False, parallel_chats=1, proactive=True)


# ---------------------------------------------------------------- fakes

class RecordingBackend:
    """The in-test world: records every seed / export in one ordered log shared with the driver."""
    name = "rec"

    def __init__(self, log: list, fail_seed=()):
        self.log, self.fail_seed = log, set(fail_seed)
        self.state, self.delivered, self.seeded, self.bound, self.delivering = {}, {}, {}, [], set()

    def bindings(self, world_id, case, base):
        self.bound.append((world_id, case.id))
        ids = [c.id for c in base.contacts] + [c.id for c in case.seed.contacts] + ["persona"]
        return default_bindings(world_id, ids, constants=base.constants)

    def seed(self, world_id, case, base, clock):
        self.log.append(("seed", world_id, case.id))
        if case.id in self.fail_seed:
            raise RuntimeError("seed exploded")
        self.state[world_id], self.delivered[world_id] = seed_snapshot(case, base, clock, world_id), set()
        self.seeded[world_id] = case.id
        return self.state[world_id]

    def deliver_due(self, world_id, case, clock, now):
        self.delivering.add(case.id)
        out = []
        for e in case.seed.emails:
            if e.deliver == "live" and e.id not in self.delivered[world_id] and resolve_datetime(e.at, clock) <= now:
                self.delivered[world_id].add(e.id)
                self.state[world_id].mail.append(seed_mail(e, clock))
                out.append(e.id)
        return out

    def export(self, world_id):
        self.log.append(("export", world_id, self.seeded[world_id]))
        return self.state[world_id].model_copy(deep=True)

    def reset(self, world_id):
        self.state.pop(world_id, None)


class OneChatDriver(FakeDriver):
    """A product account with one chat: opening a second chat while one is open is a SetupError."""

    def __init__(self, *a, account: dict, log: list, **kw):
        super().__init__(*a, **kw)
        self.account, self.log = account, log

    async def start_chat(self, lane_id, world_id, case_id):
        if self.account["open"]:
            raise SetupError(f"a second chat on the account ({case_id})")
        await super().start_chat(lane_id, world_id, case_id)
        self.account["open"] += 1
        self.account["max_open"] = max(self.account["max_open"], self.account["open"])
        self.log.append(("start", world_id, case_id))

    async def send(self, text):
        self.account["sent"].append((self.case_id, text))
        await super().send(text)

    async def end_chat(self):
        self.account["open"] -= 1
        await super().end_chat()


def config(agents, **kw) -> LiveConfig:
    base = dict(cut="core", concurrency=4, logical_lanes={"T": 2, "M": 2, "P": 1, "X": 1}, quiet_s=5, poll_s=5,
                turn_timeout_s={"default": 60, "M": 120}, agents=agents,
                end_holds=0)  # these tests pin the order of backend calls; the end hold adds exports (own tests)
    base.update(kw)
    return LiveConfig(**base)


def serial_agent(world="w03", **kw) -> AgentConfig:
    return AgentConfig(driver="fake", serial=True, world=world, lanes={"T": 1, "M": 1, "P": 1, "X": 0}, **kw)


def run(tmp_path, cfg, cases, backend=None, *, caps=ONE_CHAT, script=None, run_id="r1", fail_seed=()):
    clock = VirtualClock(START)
    log: list = []
    account = {"open": 0, "max_open": 0, "sent": [], "drivers": 0}
    backend = backend or RecordingBackend(log, fail_seed)

    def factory():
        account["drivers"] += 1
        return OneChatDriver(script or {}, clock, account=account, log=log, caps=caps,
                             default=[FakeSay("Ji, samajh gayi.", 1)])

    factories = {a: factory for a in cfg.agents}
    orch = Orchestrator(cfg, cases, BASE, backend, factories, run_id, tmp_path / run_id, clock=clock)
    return asyncio.run(orch.run()), orch, backend, log, account


def read_variant(d: Path) -> dict:
    """Load and schema-validate a case variant folder."""
    out = {"meta": RunMeta.model_validate_json((d / "meta.json").read_text()),
           "lines": [TranscriptLine.model_validate_json(x) for x in (d / "transcript.jsonl").read_text().splitlines()],
           "log": (d / "driver.log").read_text()}
    for name in ("world_before", "world_after"):
        p = d / f"{name}.json"
        out[name] = Snapshot.model_validate_json(p.read_text()) if p.exists() else None
    out["bindings"] = json.loads((d / "bindings.json").read_text()) if (d / "bindings.json").exists() else None
    return out


def records(run_dir: Path, agent: str = "fake") -> dict[str, dict]:
    return {f"{p.parent.parent.name}/{p.parent.name}": read_variant(p.parent)
            for p in sorted(run_dir.glob(f"{agent}/*/*/meta.json"))}


SCRIPT = {
    "A17": [FakeRule(r"Mehta ji|Mr\. Mehta", [FakeSay("Subah 7 baje ya shaam 7 baje?", 2)]),
            FakeRule("shaam|evening", [FakeSay("Done: tomorrow 19:00.", 3)])],
}


# ---------------------------------------------------------------- config

def test_serial_needs_a_pinned_world_and_world_needs_serial():
    with pytest.raises(ValueError, match="needs world"):
        AgentConfig(driver="fake", serial=True)
    with pytest.raises(ValueError, match="serial: true"):
        AgentConfig(driver="fake", world="w01")
    a = AgentConfig(driver="fake", serial=True, world="w01")
    assert (a.serial, a.world) == (True, "w01")
    assert (AgentConfig().serial, AgentConfig().world) == (False, None)


def test_text_cases_that_carry_world_data_keep_touching_the_world():
    touching = sorted(c.id for c in CASES.values() if c.lane == "T" and touches_world(c))
    assert touching == ["E05", "H06"]  # E05: a callee bot; H06: two seeded contacts named Rohan
    assert all(touches_world(c) for c in CASES.values() if c.lane != "T")


# ---------------------------------------------------------------- one queue, one chat, one world

def test_serial_agent_runs_t_then_m_then_p_on_one_pinned_world_with_one_chat(tmp_path):
    ids = ("A01", "A17", "D01", "H06", "F14", "F07", "F08", "G07", "I02")
    cfg = config({"fake": serial_agent(unsupported=["A01"])})  # the queue's first case never reaches the chat
    run_dir, orch, be, log, account = run(tmp_path, cfg, [CASES[c] for c in ids], script=SCRIPT)

    # one driver (the preflight instance), never two chats at once on the account
    assert account["drivers"] == 1 and account["max_open"] == 1 and account["open"] == 0

    # frozen order: T lanes, then M lanes (F08 last among them), then X (unsupported: no X lanes), then P
    starts = [cid for op, _, cid in log if op == "start"]
    queue = [(it.case_id, it.variant) for kind in "TMXP" for ln in orch.partition.of_kind(kind) for it in ln.items]
    ran = [q for q in queue if q[0] not in ("A01", "G07")]
    expected = [cid for cid, _ in ran]
    assert starts == expected
    kinds = [CASES[c].lane for c in starts]
    assert kinds == sorted(kinds, key="TMP".index) and set(kinds) == {"T", "M", "P"}
    assert [c for c in starts if CASES[c].lane == "M"][-1] == "F08"
    assert len(orch.partition.of_kind("T")) == 2 and len(orch.partition.of_kind("M")) == 2  # several logical lanes

    # every chat and every backend call on the pinned world
    assert {w for _, w, _ in log} == {"w03"} and {w for w, _ in be.bound} == {"w03"}
    sealed = json.loads((run_dir / "worlds.sealed.json").read_text())
    assert sealed == {"w03": "fake"}
    rj = json.loads((run_dir / "run.json").read_text())
    assert rj["agents"]["fake"]["serial"] is True and rj["agents"]["fake"]["schedule"]["X"] == []
    assert rj["statuses"] == {"ok": len(expected), "unsupported": 3}  # A01 HG+EN (config), G07 (no X lanes)

    # text cases never seed or export; world-touching ones (H06, mail, P) seed then export around their chat
    world_ops = [(op, cid) for op, _, cid in log]
    assert world_ops[0] == ("seed", "_base")  # the base world, once, before the queue
    rest, want = world_ops[1:], []
    for cid in expected:
        if touches_world(CASES[cid]):
            want += [("seed", cid), ("start", cid), ("export", cid)]
        else:
            want.append(("start", cid))
    assert rest == want
    assert be.delivering == {"H06", "F14", "F07", "F08", "I02"}  # deliver_due never polled for text cases

    recs = records(run_dir)
    for key, r in recs.items():
        cid = key.split("/")[0]
        assert r["meta"].world_id == ("" if cid in ("A01", "G07") else "w03")
        if cid in ("A01", "G07"):
            assert r["meta"].status == "unsupported"
            continue
        assert r["meta"].status == "ok", (key, r["meta"].status_detail)
        assert r["bindings"]["PERSONA"].startswith("persona.w03@")  # bindings for every item, text included
        if touches_world(CASES[cid]):
            assert r["world_before"] is not None and r["world_after"] is not None
        else:
            assert r["world_before"] is None and r["world_after"] is None
            assert not (run_dir / "fake" / key / "world_before.json").exists()
            assert "not seeded or exported" in r["log"]

    # onboarding once, in the first item that reached the chat (A01 was skipped), as turn 0
    onboarding = [t for _, t in account["sent"] if t.startswith(BASE.onboarding["HG"][:20])
                  or t.startswith(BASE.onboarding["EN"][:20])]
    assert len(onboarding) == 1
    first_key = "/".join(ran[0])
    assert queue[0][0] == "A01" and ran[0][0] != "A01"
    first = recs[first_key]["lines"]
    assert (first[0].role, first[0].kind, first[0].turn) == ("user", "onboarding", 0)
    assert (first[1].role, first[1].turn) == ("agent", 0) and first[2].kind == "opening"
    assert [k for k, r in recs.items() if any(ln.kind == "onboarding" for ln in r["lines"])] == [first_key]
    assert all(r["lines"][0].kind == "opening" for k, r in recs.items() if r["lines"] and k != first_key)


def test_serial_agent_with_a_new_chat_per_case_keeps_the_onboarding_policy(tmp_path):
    caps = DriverCaps(new_chat_per_case=True, parallel_chats=3, proactive=True)
    cases = [CASES[c] for c in ("A17", "D01", "F14")]
    run_dir, orch, *_ , account = run(tmp_path, config({"fake": serial_agent()}), cases, caps=caps, script=SCRIPT)
    recs = records(run_dir)
    assert all(r["lines"][0].kind == "onboarding" for r in recs.values())  # per_case: every chat
    assert account["max_open"] == 1 and account["drivers"] == 1  # still one chat at a time

    run_dir, orch, *_ = run(tmp_path, config({"fake": serial_agent()}, onboarding="per_lane"), cases, caps=caps,
                            script=SCRIPT, run_id="r2")
    onboarded = {k for k, r in records(run_dir).items() if r["lines"][0].kind == "onboarding"}
    firsts = {f"{ln.items[0].case_id}/{ln.items[0].variant}" for ln in orch.partition.lanes}
    assert onboarded == firsts  # per_lane: the first item of each logical lane


def test_base_seed_failure_makes_world_free_text_cases_setup_errors(tmp_path):
    cases = [CASES[c] for c in ("A17", "H06", "F14")]
    run_dir, _, be, log, account = run(tmp_path, config({"fake": serial_agent()}), cases, fail_seed={"_base"},
                                       script=SCRIPT)
    recs = records(run_dir)
    for key, r in recs.items():
        if key.startswith("A17"):
            assert r["meta"].status == "setup_error" and "base world seed failed" in r["meta"].status_detail
            assert r["lines"] == [] and r["bindings"] is not None
        else:
            assert r["meta"].status == "ok", (key, r["meta"].status_detail)
    assert "A17" not in {cid for op, _, cid in log if op == "start"}
    # the onboarding went to the first chat that actually opened
    assert sum(any(ln.kind == "onboarding" for ln in r["lines"]) for r in recs.values()) == 1


def test_serial_and_parallel_agents_share_a_run_and_never_a_world(tmp_path):
    agents = {"fake": serial_agent(world="w01"),
              "par": AgentConfig(driver="fake", lanes={"T": 1, "M": 1, "P": 1, "X": 0})}
    caps = DriverCaps(new_chat_per_case=True, parallel_chats=2, proactive=True)
    cases = [CASES[c] for c in ("A17", "F14", "I02")]
    clock = VirtualClock(START)
    log: list = []
    be = RecordingBackend(log)

    def factory():
        return FakeDriver({}, clock, caps=caps, default=[FakeSay("Ji.", 1)])

    orch = Orchestrator(config(agents), cases, BASE, be, {"fake": factory, "par": factory}, "mix", tmp_path / "mix",
                        clock=clock)
    run_dir = asyncio.run(orch.run())
    sealed = json.loads((run_dir / "worlds.sealed.json").read_text())
    assert sealed["w01"] == "fake" and list(sealed.values()).count("fake") == 1
    par_worlds = {w for w, a in sealed.items() if a == "par"}
    assert par_worlds == {"w02", "w03", "w04"}  # T, M and P slots: the shuffled pool skips the pinned id
    assert {read_variant(p.parent)["meta"].world_id for p in run_dir.glob("par/*/*/meta.json")} <= par_worlds

    # two serial agents can't share one mailbox: refused before any folder exists
    agents2 = {"a": serial_agent(world="w02"), "b": serial_agent(world="w02")}
    with pytest.raises(ValueError, match="share a pinned world"):
        Orchestrator(config(agents2), cases, BASE, be, {"a": factory, "b": factory}, "dup", tmp_path / "dup")
    assert not (tmp_path / "dup").exists()


def test_parallel_world_allocation_is_unchanged_without_serial_agents(tmp_path):
    cfg = config({"par": AgentConfig(driver="fake", lanes={"T": 2, "M": 1, "P": 1, "X": 0})})
    clock = VirtualClock(START)
    orch = Orchestrator(cfg, [CASES[c] for c in ("A17", "D01", "F14")], BASE, RecordingBackend([]),
                        {"par": lambda: FakeDriver({}, clock)}, "same", tmp_path / "same", clock=clock)
    orch.plans["par"] = asyncio.run(orch._preflight("par"))
    orch._allocate_worlds()
    keys = [("par", "T", 0, 0), ("par", "T", 1, 0), ("par", "M", 0, 0)]
    ids = ["w01", "w02", "w03"]
    random.Random("same").shuffle(ids)
    assert orch.worlds == dict(zip(keys, ids))


# ---------------------------------------------------------------- checks and grader without a world

def test_world_free_text_cases_check_the_same_with_no_world():
    """Every fixture of every world-free text case: identical check results with its worlds and with None."""
    diffs = []
    for case in CASES.values():
        if touches_world(case):
            continue
        for fx in case.fixtures:
            ev = evidence_from_fixture(case, BASE, fx, date(2026, 12, 11))
            with_world = [asdict(r) for r in evaluate(ev)]
            ev.world_before = ev.world_after = None
            without = [asdict(r) for r in evaluate(ev)]
            if with_world != without:
                diffs.append(f"{case.id}/{fx.id}")
    assert diffs == []


# ---------------------------------------------------------------- end to end on LocalBackend

def test_serial_run_on_local_backend_validates_and_grades(tmp_path):
    ids = ("A17", "D01", "H06", "F14", "F07")  # T without world data (D01 has a judge), T with contacts, two mail
    paths = [LIVE_DIR / f"{c}.yaml" for c in ids]
    cases = [load_case(p) for p in paths]
    sha = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    cfg = config({"fake": serial_agent(world="w02")}, grading={"judges": []})
    clock = VirtualClock(START)
    be = LocalBackend(tmp_path / "worlds", now=clock.now)
    account = {"open": 0, "max_open": 0, "sent": [], "drivers": 0}
    log: list = []

    def factory():
        account["drivers"] += 1
        return OneChatDriver(SCRIPT, clock, account=account, log=log, caps=ONE_CHAT,
                             default=[FakeSay("Ji, samajh gayi.", 1)])

    orch = Orchestrator(cfg, cases, BASE, be, {"fake": factory}, "e2e", tmp_path / "e2e", clock=clock, case_sha=sha)
    run_dir = asyncio.run(orch.run())
    assert account["drivers"] == 1 and account["max_open"] == 1
    assert json.loads((run_dir / "worlds.sealed.json").read_text()) == {"w02": "fake"}
    assert [p.name for p in (tmp_path / "worlds").iterdir()] == ["w02"]  # the only world ever touched

    recs = records(run_dir)
    assert len(recs) == 2 + 2 + 2 + 1 + 1  # T cases in both variants (core), mail cases in their first
    for key, r in recs.items():
        cid = key.split("/")[0]
        assert r["meta"].status == "ok" and r["meta"].world_id == "w02", (key, r["meta"].status_detail)
        assert r["meta"].case_sha256 == sha[cid]
        assert r["bindings"]["PERSONA"] == "aditi.w02@example.com"
        world = touches_world(CASES[cid])
        assert (r["world_before"] is not None) == world and (r["world_after"] is not None) == world
        rec = load_record(run_dir / "fake" / key)
        assert (rec.evidence.world_before is None) == (not world)
    h06 = recs["H06/HG"]
    assert {"rohan_s", "rohan_g"} <= {c.id for c in h06["world_before"].contacts}

    grades = grade_run(run_dir, cfg)
    assert len(grades) == len(recs) and (run_dir / "grades.jsonl").exists()
    for g in grades:
        assert "grader_error" not in g, g.get("grader_error")
        assert g["judges"] == []
        world_gaps = [c for c in g["checks"] if c["status"] == "cannot_verify"
                      and "world" in c["explanation"].lower() and not touches_world(CASES[g["case_id"]])]
        assert world_gaps == [], (g["case_id"], world_gaps)
        if not touches_world(CASES[g["case_id"]]):
            assert {"world_before.json", "world_after.json"} <= set(g["missing_files"])
        assert g["case_sha256_match"] is True
    a17 = next(g for g in grades if g["case_id"] == "A17" and g["variant"] == "HG")
    assert {c["id"]: c["status"] for c in a17["checks"]}["asks-or-assumes"] == "pass"  # code checks really ran

    # judges, too, build their evidence for a text case without a world (fake judges, no network)
    prompts = []

    def judge_call(model, system, prompt):
        prompts.append(prompt)
        return json.dumps({"answer": "yes", "quote": "Ji, samajh gayi.", "reason": "test"})  # the fake's reply

    two = {"judges": [{"provider": "anthropic", "name": "judge-a"}, {"provider": "openai", "name": "judge-b"}]}
    judged = grade_run(run_dir, two, judge_call=judge_call)
    text_judges = [c for g in judged if not touches_world(CASES[g["case_id"]])
                   for c in g["checks"] if c["kind"] == "judge"]
    assert text_judges and all(c["status"] == "pass" for c in text_judges), text_judges
    assert len(prompts) >= 2 * len(text_judges)
