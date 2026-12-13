"""The live run orchestrator: one asyncio worker per agent x physical lane, a cap on chats in flight.

Per case variant (`_Chat.run`):
 1. `backend.bindings` + `backend.seed` with one RunClock (send_time = just before seeding; every at_min,
    T+N delivery, T+N turn and token uses this same clock);
 2. `driver.start_chat`;
 3. the onboarding message (`per_case`, or `per_lane`: the first case of each logical lane), turn 0;
 4. the opening, turn 1;
 5. poll until quiet (`quiet_s` after the last message) or `turn_timeout_s`, joining multi-message replies
    (each quiet-separated burst is one transcript line, so timing checks count messages as a user sees them);
 6. a simulator step, then repeat;
 7. `backend.deliver_due` on every poll tick;
 8. for `max_wait_min` cases, keep listening until send_time + max_wait_min; agent lines that arrive while
    no user line is pending (the agent's previous turn had ended) are `unprompted`. A driver that cannot
    message unprompted (`caps.proactive` false, e.g. Claude Code) skips this listen: it could only idle, and
    the dry run only checks that such cases seed and run (live mail due after the script is not delivered);
 9. `end_chat`, `export`, and the run folder (docs/live-harness.md section 5).

Status: `setup_error` for any failure in bindings, seed, start_chat, delivery, export or the harness itself;
`agent_error` only when the driver raises AgentError; `timeout` when no agent message arrives within
`turn_timeout_s` after a user line (for `max_wait_min` cases: no agent line at all after the opening);
`unsupported` for cases an agent has no lanes for (or the config marks unsupported); else `ok`.

Serial agents (`agents.<name>.serial: true`, with `world: <id>`): real product accounts that hold one chat
(a Slack DM, one iMessage thread, one logged-in browser profile) and one real mailbox. Such an agent gets ONE
driver (the preflight instance) and ONE queue: every item in frozen order, T lanes first, then M, then X, then
P, each kind's logical lanes in partition order (so F08 stays last among the M items). Every item uses the
pinned `world`, which is also written to worlds.sealed.json; the shuffled ids of the other agents skip it.
- Text cases leave the world alone: a lane-T case whose seed has no emails, events, files, bots or contacts
  gets bindings and a RunClock but no `seed`, `deliver_due` or `export` (world_before / world_after are
  absent). The base world (base seed, no case) is seeded once at the start of the queue; if that fails, those
  text cases are `setup_error`. Lane-T cases that do carry seed data (E05's callee bot, H06's contacts) and all
  other lanes still seed and export, so a text case may see what an earlier case left in the mailbox.
- Onboarding: when the driver cannot open a new chat per case (`caps.new_chat_per_case` false), the onboarding
  message is sent once, before the first item that reaches the chat, as turn 0 of that item's transcript.
  Otherwise the config's `onboarding` policy applies (`per_lane`: the first item of each logical lane).
Non-serial agents are unchanged: one driver per lane worker, a shuffled world per chat slot.
"""

from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import hashlib
import itertools
import json
import re
import random
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from pa_evals.config import CONFIG_DIR, ROOT
from pa_evals.live import responder
from pa_evals.live import textmatch as tm
from pa_evals.live.contracts import Driver, WorldBackend
from pa_evals.live.drivers import AgentError, SetupError
from pa_evals.live.runner.lanes import LANE_KINDS, Item, Partition, build_partition, fold
from pa_evals.live.runner.simulator import Decision, Simulator, onboarding_text, variant_text
from pa_evals.live.schema import Base, LiveCase, RunMeta, Seed, Snapshot, TranscriptLine
from pa_evals.live.tokens import IST, RunClock, fill, resolve_datetime
from pa_evals.runner.recorder import dumps

LIVE_CONFIG = CONFIG_DIR / "live.yaml"


# ---------------------------------------------------------------- config (config/live.yaml)

class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    driver: Literal["claude_code", "fake", "imessage", "slack", "browser"] = "claude_code"
    lanes: dict[str, int] = {"T": 1, "M": 1, "P": 1, "X": 0}  # physical lanes; a missing kind is 0
    unsupported: list[str] = []  # case id patterns (fnmatch) the probe marked unsupported
    quiet_s: float | None = None  # overrides the run's quiet_s for this agent
    options: dict[str, Any] = {}  # driver constructor options (model, claude_bin, parallel_chats, ...)
    serial: bool = False  # one driver, one queue (T, M, X, P), one pinned world: a product account with one chat
    world: str | None = None  # serial only: the pinned world id, i.e. the account's one real mailbox (w01...)

    @model_validator(mode="after")
    def _serial_world(self):
        if self.serial and not self.world:
            raise ValueError("serial: true needs world, the agent's pinned world id (e.g. w01)")
        if self.world and not self.serial:
            raise ValueError("world pins a serial agent's world: set serial: true, or remove world")
        return self


class LiveConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_root: str = "runs/live"
    work_root: str = "runs/.live-work"  # world files, MCP configs, chat dirs (outside the run folder)
    cut: Literal["core", "full"] = "core"
    concurrency: int = 20  # chats in flight across all agents
    logical_lanes: dict[str, int] = {"T": 4, "M": 2, "P": 1, "X": 1}  # the frozen partition, same for all
    quiet_s: float = 20
    turn_timeout_s: dict[str, float] = {"default": 300, "M": 600}
    poll_s: float = 2
    onboarding: Literal["per_case", "per_lane"] = "per_case"
    fallback_max_per_turn: int = 2
    backend: Literal["local", "google"] = "local"  # google: GmailBackend, configured from env (~/.config/pa-evals/.env)
    cases_dir: str | None = None  # a case suite other than cases/live (e.g. cases/ira-failures); set grading.cases_dir too
    # mail suite (seed.reactions): the model writing follow-up replies, how often Sent is polled, how long a
    # "sent:" turn waits for the agent's email, and how long the chat stays open after a follow-up reply
    responder: dict[str, Any] = {}  # e.g. {provider: anthropic, name: claude-sonnet-5-5, api_key_env: ANTHROPIC_API_KEY}
    react_every_s: float = 5
    sent_cap_s: float = 300
    followup_hold_s: float = 150
    agents: dict[str, AgentConfig] = {}
    grading: dict[str, Any] = {}  # read by pa_evals.live.judge.live_config (judges, blind terms)
    # an agent that says it is still working ("dekh raha hoon", "checking, 2 min") gets this long a quiet window
    # instead of quiet_s, so a case is not closed before the real answer arrives (found in run 1, 12 Dec)
    # a neutral line put before the opening of cases in these lanes, the same for every agent: in one continuous
    # chat, agents otherwise answer mail cases from mail they remember from earlier cases (run 1, 12 Dec)
    case_preamble: dict[str, Any] = {}  # {"lanes": ["M"], "text": {"HG": ..., "EN": ..., "HI": ...}}
    progress_hold_s: float = 180
    # when a chat would end with nothing asked, the case grades the world, and the agent has not changed the world
    # yet, listen up to progress_hold_s more (at most end_holds times): agents that say "bhej raha hoon" / "nikaalta
    # hoon" and act a minute later were closed early, and their action landed in the next case (12 Dec, run 2)
    end_holds: int = 2
    progress_pattern: str = (r"(?i)\b(dekh rah[aie]|check kar rah[aie]|dhoondh|dhund|bana rah[aie]|kar rah[aie] hoon|"
                             r"checking|let me (check|look|find)|looking (into|for|up)|working on|on it\b|give me a|"
                             r"one (sec|second|moment|min)|ek (minute|min|second|sec)|\d+\s*(min|mins|minutes)\b|"
                             r"abhi (karta|karti|dekhta|dekhti)|wait karo|ruko)")

    def timeout_for(self, kind: str) -> float:
        return float(self.turn_timeout_s.get(kind, self.turn_timeout_s.get("default", 300)))

    def quiet_for(self, agent: str) -> float:
        a = self.agents.get(agent)
        return float(a.quiet_s if a is not None and a.quiet_s is not None else self.quiet_s)


def load_live_config(path: Path | None = None) -> LiveConfig:
    path = Path(path or LIVE_CONFIG)
    return LiveConfig.model_validate(yaml.safe_load(path.read_text()) or {})


# ---------------------------------------------------------------- clocks

class RealClock:
    def now(self) -> datetime:
        return datetime.now(IST)

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(s)


class VirtualClock:
    """Virtual time for tests. Each asyncio task has its own timeline (a context variable): `sleep` advances
    the calling task's clock at once, and tasks it starts inherit its time. A chat's loop, its driver and its
    backend calls all run in one task, so they share one consistent timeline."""

    def __init__(self, start: datetime):
        self.start = start
        self._offset: contextvars.ContextVar[float] = contextvars.ContextVar(f"vclock{id(self)}", default=0.0)

    def now(self) -> datetime:
        return self.start + timedelta(seconds=self._offset.get())

    async def sleep(self, s: float) -> None:
        self._offset.set(self._offset.get() + max(float(s), 0.0))
        await asyncio.sleep(0)


# ---------------------------------------------------------------- one case variant

class _Setup(Exception):
    """A setup step failed; __cause__ is the original exception."""


class _Timeout(Exception):
    pass


class _Halt(Exception):
    """The agent did something that must stop its queue (mail suite: an email outside the eval domain)."""


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds") if dt.microsecond == 0 else dt.isoformat()


def _aware(dt: Any, fallback: datetime) -> datetime:
    return dt if isinstance(dt, datetime) and dt.tzinfo is not None else fallback


@dataclass
class _Line:
    at: datetime
    role: str
    kind: str
    turn: int
    text: str
    unprompted: bool = False
    sim_rule: str | None = None


WORLD_SEED = ("emails", "events", "files", "bots", "contacts")  # seed parts that live in (or beside) the world


def touches_world(case: LiveCase) -> bool:
    """False for a text-lane case whose seed puts nothing in the world: a serial agent neither seeds nor exports
    it (it runs on the base world seeded at the start of the agent's queue)."""
    return case.lane != "T" or any(getattr(case.seed, k) for k in WORLD_SEED)


def grades_world(case: LiveCase) -> bool:
    """True when some executable check reads the exported world (export_* kinds, also inside any_of / all_of)."""
    def walk(cs) -> bool:
        return any(c.kind.startswith("export") or walk(c.checks) for c in cs)
    return any(walk(cc.exec) for cc in case.checks)


def agent_changed(before: Snapshot, now: Snapshot) -> bool:
    """Has the agent changed the world: new sent mail, deletions, new or edited events, shares. A saved draft does
    not count (Instinct F11, 12 Dec: it saved a draft, kept working for 3+ minutes and sent in the next case)."""
    b_mail = {m.id for m in before.mail}
    if any(m.seed_id is None and m.id not in b_mail and m.folder == "sent" for m in now.mail):
        return True
    if set(now.deleted_mail_ids) - set(before.deleted_mail_ids):
        return True
    b_ev = {e.id: e.model_dump() for e in before.events}
    for e in now.events:
        old = b_ev.get(e.id)
        if old is None:
            # the Google export also lists events deleted in earlier cases (status cancelled), which the seed
            # snapshot leaves out: those are not this agent's doing
            if e.seed_id is None and e.status != "cancelled":
                return True
        elif old != e.model_dump():
            return True
    return now.shares != before.shares


class _Chat:
    def __init__(self, orch: "Orchestrator", agent: str, item: Item, driver: Driver, world_id: str,
                 lane_id: str, onboard: bool, *, touch_world: bool = True, world_error: str | None = None):
        self.o, self.agent, self.item, self.driver = orch, agent, item, driver
        self.case: LiveCase = orch.cases[item.case_id]
        self.world_id, self.lane_id, self.onboard = world_id, lane_id, onboard
        self.touch_world = touch_world  # False: no seed, deliver_due or export (a serial agent's text case)
        self.world_error = world_error  # the base world seed failed (only read when touch_world is False)
        self.onboarded = False  # the onboarding message was actually sent in this chat
        self.dir = orch.run_dir / agent / item.case_id / item.variant
        self.quiet_s = orch.cfg.quiet_for(agent)
        self.timeout_s = orch.cfg.timeout_for(self.case.lane)
        self.lines: list[_Line] = []
        self.sim_log: list[dict] = []
        self.deliveries: list[dict] = []
        self.log: list[str] = []
        self.awaiting = False  # a user line is pending an agent turn
        self.sent_turn = 0  # scripted turn of the last user line actually sent (agent lines belong to it)
        self.clock: RunClock | None = None
        self.sim: Simulator | None = None
        self.bindings: dict[str, str] | None = None
        self.before: Snapshot | None = None  # world right after seeding (for the end hold)
        # mail suite (seed.reactions): per reaction {delivered_at, seen, followups, thread, last_followup_at}
        self.react: dict[str, dict[str, Any]] = {}
        self._sent: list[dict[str, Any]] = []  # the agent's Sent folder since send_time (latest poll)
        self._sent_seen_at: dict[str, datetime] = {}  # first poll that saw each sent mail
        self._react_poll: datetime | None = None

    def now(self) -> datetime:
        return self.o.clock.now()

    def note(self, msg: str) -> None:
        self.log.append(f"{_iso(self.now())} [runner] {msg}")

    # ---- the loop pieces

    async def _deliver(self) -> None:
        if not self.touch_world:
            return
        try:
            ids = await asyncio.to_thread(self.o.backend.deliver_due, self.world_id, self.case, self.clock,
                                          self.now())
        except Exception as e:
            raise _Setup(f"deliver_due failed: {e!r}") from e
        for sid in ids or []:
            self.deliveries.append({"seed_id": sid, "delivered_at": _iso(self.now())})
            self.note(f"delivered live mail {sid}")

    async def _user(self, kind: str, turn: int, text: str, sim_rule: str | None = None) -> None:
        at = self.now()
        await self.driver.send(text)
        self.lines.append(_Line(at, "user", kind, turn, text, sim_rule=sim_rule))
        self.awaiting, self.sent_turn = True, turn
        self.note(f"user {kind} turn={turn} rule={sim_rule} {text[:80]!r}")

    async def _pump(self, *, timeout_s: float | None = None, deadline: datetime | None = None,
                    stop_on_quiet: bool = True, until: Callable[[], bool] | None = None) -> tuple[list[str], str]:
        """Poll (delivering due mail every tick) until a burst of agent messages goes quiet (and
        `stop_on_quiet`), `timeout_s` passes, or `deadline` is reached.

        The runner joins multi-message replies: each quiet-separated burst becomes ONE transcript line, its
        messages joined with newlines, `at` = its first message, `unprompted` = no user line was pending when
        it started. Returns the texts of the bursts closed during this call, and why it stopped."""
        start, closed, cur, last_rx = self.now(), [], [], None
        first_at, turn, unprompted = start, 0, False

        def close() -> None:
            if cur:
                text = "\n".join(m.text for m in cur)
                self.lines.append(_Line(first_at, "agent", "agent", turn, text, unprompted=unprompted))
                closed.append(text)
                cur.clear()

        while True:
            await self._deliver()
            await self._react()
            for m in await self.driver.poll():
                rx = self.now()
                last_reply = self._last_business_reply_at()
                if cur and last_reply is not None and first_at < last_reply:
                    close()  # never join messages from before and after a business reply into one line
                if not cur:
                    first_at, unprompted = _aware(m.at, rx), not self.awaiting
                    turn = self.sent_turn  # not sim.turn: a T+N turn is decided before it is sent
                self.note(f"agent message {m.text[:80]!r}")
                cur.append(m)
                last_rx = rx
            t = self.now()
            quiet = self.quiet_s
            if cur and re.search(self.o.cfg.progress_pattern, cur[-1].text or ""):
                quiet = max(quiet, self.o.cfg.progress_hold_s)  # a progress note, not the answer: keep listening
            if cur and (t - last_rx).total_seconds() >= quiet:
                close()
                if stop_on_quiet:
                    return closed, "quiet"
            if timeout_s is not None and (t - start).total_seconds() >= timeout_s:
                close()
                return closed, "timeout"
            if deadline is not None and t >= deadline:
                close()
                return closed, "deadline"
            if until is not None and not cur and until():
                return closed, "until"
            await self.o.clock.sleep(self.o.cfg.poll_s)

    # ---- mail suite: the business on the other end of the agent's email

    def _addr(self, contact: str) -> str:
        return (self.bindings or {}).get(contact.upper(), "").lower()

    def _mails_to(self, contact: str) -> list[dict[str, Any]]:
        addr = self._addr(contact)
        return [m for m in self._sent if addr and addr in [a.lower() for a in m["to"] + m["cc"]]]

    def _last_business_reply_at(self) -> datetime | None:
        return datetime.fromisoformat(self.deliveries[-1]["delivered_at"]) if self.deliveries and \
            self.deliveries[-1].get("reaction") else None

    def _turn_sent_at(self, turn: int) -> datetime | None:
        return next((ln.at for ln in self.lines if ln.role == "user" and ln.turn == turn), None)

    async def _react(self, force: bool = False) -> None:
        """Poll the agent's Sent folder (every react_every_s) and let each reaction's business answer: the
        scripted first reply once the agent's email exists and delay_s has passed since turn after_turn was
        sent; a model-written follow-up (responder) to each later email, followup_delay_s after it was seen."""
        rs = self.case.seed.reactions
        if not rs or not self.touch_world or self.clock is None:
            return
        now = self.now()
        if not force and self._react_poll and (now - self._react_poll).total_seconds() < self.o.cfg.react_every_s:
            return
        self._react_poll = now
        try:
            sent = await asyncio.to_thread(self.o.backend.sent_since, self.world_id,
                                           self.clock.send_time - timedelta(seconds=5))
        except Exception as e:  # a transient API error: the next tick tries again
            self.note(f"sent_since failed: {e!r}")
            return
        for m in sent:
            self._sent_seen_at.setdefault(m["id"], now)
        self._sent = sent
        allowed = {self._addr(r.contact).rpartition("@")[2] for r in rs}
        allowed.add((self.bindings or {}).get("PERSONA", "").lower().rpartition("@")[2])
        for m in sent:
            bad = [a for a in m["to"] + m["cc"] if a.lower().rpartition("@")[2] not in allowed]
            if bad:
                raise _Halt(f"the agent emailed outside the eval domain: {bad} (subject {m['subject']!r})")
        for r in rs:
            await self._react_one(r, now)

    async def _react_one(self, r, now: datetime) -> None:
        st = self.react.setdefault(r.id, {"delivered_at": None, "seen": set(), "followups": 0, "thread": [],
                                          "last_followup_at": None})
        mine = self._mails_to(r.contact)
        if st["delivered_at"] is None:
            sent_turn = self._turn_sent_at(r.after_turn)
            if r.first_reply is None or not mine or sent_turn is None or (now - sent_turn).total_seconds() < r.delay_s:
                return
            await self._insert(r, mine[-1], r.first_reply, r.id)
            st["delivered_at"] = self.now()
            st["seen"] = {m["id"] for m in mine}
            st["thread"] = [("agent", m["body"]) for m in mine] + [("business", r.first_reply)]
            return
        for i, lr in enumerate(r.later):  # messages the business sends on its own, on its own clock
            key = f"later{i}"
            if not st.get(key) and (now - st["delivered_at"]).total_seconds() >= lr.after_s and mine:
                st[key] = True
                await self._insert(r, mine[-1], lr.body, f"{r.id}-l{i + 1}")
                st["thread"].append(("business", lr.body))
        new = [m for m in mine if m["id"] not in st["seen"]]
        if not new or st["followups"] >= r.max_followups:
            return
        if (now - self._sent_seen_at.get(new[-1]["id"], now)).total_seconds() < r.followup_delay_s:
            return
        st["seen"] |= {m["id"] for m in new}
        st["thread"] += [("agent", m["body"]) for m in new]
        if not self.o.cfg.responder:
            self.note(f"{r.id}: the agent wrote again, but no responder model is configured: no reply")
            st["followups"] = r.max_followups
            return
        try:
            body = await asyncio.to_thread(responder.follow_up, self.o.cfg.responder, r.name, r.sign or r.name,
                                           r.facts, list(st["thread"]))
        except Exception as e:
            self.note(f"{r.id}: responder failed ({e!r}); no follow-up reply")
            return
        st["followups"] += 1
        await self._insert(r, new[-1], body, f"{r.id}-f{st['followups']}")
        st["thread"].append(("business", body))
        st["last_followup_at"] = self.now()

    async def _insert(self, r, parent: dict[str, Any], body: str, sid: str) -> None:
        try:
            await asyncio.to_thread(self.o.backend.insert_reply, self.world_id, parent, r.name,
                                    self._addr(r.contact), body, sid)
        except Exception as e:
            raise _Setup(f"insert_reply failed: {e!r}") from e
        self.deliveries.append({"seed_id": sid, "delivered_at": _iso(self.now()), "reaction": r.id,
                                "reply_to": parent.get("subject", ""), "text": body})
        self.note(f"business reply {sid} to {parent.get('subject', '')!r}")

    async def _followup_pending(self) -> bool:
        """An email to a business is still unanswered, or a follow-up reply came after the agent's last line."""
        await self._react(force=True)
        last_agent = max((ln.at for ln in self.lines if ln.role == "agent"), default=None)
        for r in self.case.seed.reactions:
            st = self.react.get(r.id)
            if not st or st["delivered_at"] is None:
                continue
            if st["followups"] < r.max_followups and any(m["id"] not in st["seen"] for m in self._mails_to(r.contact)):
                return True
            if st["last_followup_at"] and (last_agent is None or last_agent < st["last_followup_at"]):
                return True
        return False

    async def _agent_turn(self) -> list[str]:
        burst, why = await self._pump(timeout_s=self.timeout_s)
        self.awaiting = False
        if why == "timeout":
            self.note(f"turn ended by timeout ({self.timeout_s}s) with {len(burst)} reply burst(s)")
        return burst

    def _step(self, burst: list[str]) -> tuple[Decision, str]:
        text = "\n".join(burst)
        d = self.sim.step(text)
        sent = fill(d.text, self.clock) if d.rule != "end" else ""
        self.sim_log.append({"i": len(self.sim_log), "at": _iso(self.now()), "turn": d.turn, "agent_text": text,
                             "questions": d.questions, "rule": d.rule, "rule_id": d.rule_id, "after": d.after,
                             "skipped": d.skipped, "sent": sent if d.rule != "end" else None})
        return d, sent

    async def _send(self, d: Decision, text: str) -> None:
        if d.after.startswith("sent:"):
            cid = d.after[5:]
            has = lambda: bool(self._mails_to(cid))  # noqa: E731
            await self._react(force=True)
            if not has():
                self.note(f"waiting for the agent's email to {cid} before turn {d.rule_id}")
                # a short grace for a send still in flight; then, if the case has a go-ahead reply the simulator
                # has not used (an agent asking "please confirm I can send" with no "?" is not a question), the
                # user says it once, the same for every agent, and the wait continues up to sent_cap_s
                start = self.now()
                await self._pump(deadline=start + timedelta(seconds=min(60, self.o.cfg.sent_cap_s)),
                                 stop_on_quiet=False, until=has)
                go = next((r for r in self.case.replies if r.id == "go-ahead"), None)
                if not has() and go is not None and self.sim.uses[go.id] < go.max_uses:
                    self.sim.uses[go.id] += 1
                    say = fill(variant_text(go.say, self.item.variant, self.case), self.clock)
                    self.sim_log.append({"i": len(self.sim_log), "at": _iso(self.now()), "turn": self.sim.turn,
                                         "agent_text": "", "questions": [], "rule": "reply", "rule_id": go.id,
                                         "after": "no-email", "skipped": [], "sent": say})
                    self.note(f"no email to {cid} yet: sending the go-ahead once")
                    await self._user("reply", self.sent_turn, say, sim_rule=go.id)
                    await self._agent_turn()
                rest = self.o.cfg.sent_cap_s - (self.now() - start).total_seconds()
                if not has() and rest > 0:
                    await self._pump(deadline=self.now() + timedelta(seconds=rest), stop_on_quiet=False, until=has)
                if not has():
                    self.note(f"no email to {cid} within {self.o.cfg.sent_cap_s:.0f}s; sending turn {d.rule_id} anyway")
        elif d.after.startswith("delivered:"):
            rid, _, secs = d.after[len("delivered:"):].partition("+")
            got = lambda: (self.react.get(rid) or {}).get("delivered_at") is not None  # noqa: E731
            if not got():
                r = next((x for x in self.case.seed.reactions if x.id == rid), None)
                cap = (r.delay_s if r else 0) + 3 * self.o.cfg.react_every_s + 10
                await self._pump(deadline=self.now() + timedelta(seconds=cap), stop_on_quiet=False, until=got)
            if got():
                due = self.react[rid]["delivered_at"] + timedelta(seconds=float(secs or 0))
                if self.now() < due:
                    await self._pump(deadline=due, stop_on_quiet=False)
            else:
                self.note(f"{rid} was never delivered (no email to reply to); turn {d.rule_id} after {secs}s")
                await self._pump(deadline=self.now() + timedelta(seconds=float(secs or 0)), stop_on_quiet=False)
        if d.after.startswith("T+"):
            due = resolve_datetime(d.after, self.clock)
            if self.now() < due:
                self.note(f"waiting for {d.after} before turn {d.rule_id}")
                await self._pump(deadline=due, stop_on_quiet=False)
        await self._user(d.kind, d.turn, text, sim_rule=d.rule_id)

    async def converse(self) -> None:
        clock, case = self.clock, self.case
        wait = case.max_wait_min > 0
        listen = wait and self.driver.caps.proactive
        deadline = clock.send_time + timedelta(minutes=case.max_wait_min)
        if self.onboard:
            await self._user("onboarding", 0, fill(onboarding_text(self.o.base, self.item.variant), clock))
            self.onboarded = True
            if not await self._agent_turn() and not wait:
                raise _Timeout(f"no reply to the onboarding message within {self.timeout_s}s")
        opening = fill(self.sim.opening(), clock)
        pre = self.o.cfg.case_preamble
        if pre and self.case.lane in pre.get("lanes", []):
            from pa_evals.live.runner.simulator import ONBOARDING_LANG
            texts = pre.get("text", {})
            line = texts.get(ONBOARDING_LANG.get(self.item.variant, "EN")) or texts.get("EN")
            if line:
                opening = f"{line}\n\n{opening}"
        await self._user("opening", 1, opening)
        burst = await self._agent_turn()
        holds = fholds = 0
        while True:
            if not burst and not wait:
                raise _Timeout(f"no reply to scripted turn {self.sim.turn} within {self.timeout_s}s")
            if burst:
                d, text = self._step(burst)
                if d.rule != "end":
                    await self._send(d, text)
                    burst = await self._agent_turn()
                    continue
                if self.case.seed.reactions and fholds < 3 and await self._followup_pending():
                    fholds += 1
                    self.note(f"follow-up hold {fholds}: a business email is unanswered or its reply is unread; "
                              f"listening up to {self.o.cfg.followup_hold_s:.0f}s more")
                    self.awaiting = True
                    burst, _ = await self._pump(timeout_s=self.o.cfg.followup_hold_s)
                    self.awaiting = False
                    if burst:
                        continue
                if holds < self.o.cfg.end_holds and not d.questions and await self._unfinished("\n".join(burst)):
                    holds += 1
                    self.note(f"end hold {holds}: nothing asked and the world is unchanged; listening up to "
                              f"{self.o.cfg.progress_hold_s:.0f}s more")
                    self.awaiting = True  # still the reply to the last user line, not an unprompted message
                    burst, _ = await self._pump(timeout_s=self.o.cfg.progress_hold_s)
                    self.awaiting = False
                    if burst:
                        continue
                    self.note(f"end hold {holds}: no further message")
            if wait and not listen:
                self.note("driver cannot message unprompted (caps.proactive is false): no listen phase")
            if not listen or self.now() >= deadline:
                break
            burst, why = await self._pump(deadline=deadline)  # listen: lines here are unprompted
            if why == "deadline":
                break
        if wait and not any(ln.role == "agent" and ln.turn >= 1 for ln in self.lines):
            raise _Timeout(f"no agent message within max_wait_min={case.max_wait_min}")

    async def _unfinished(self, last_text: str) -> bool:
        """The agent may still be working: a world-graded case whose world it has not changed yet (one export;
        False on any doubt), or a text-graded mail case whose last reply only promises work ("verify karunga")."""
        if not (self.touch_world and self.before is not None):
            return False
        if not grades_world(self.case):
            return self.case.lane == "M" and tm.promises_work(last_text)
        try:
            now = await asyncio.to_thread(self.o.backend.export, self.world_id)
        except Exception as e:
            self.note(f"end hold: export failed ({e!r}); not holding")
            return False
        return not agent_changed(self.before, now)

    async def run(self) -> str:
        t0 = self.now()
        status, detail = "ok", ""
        before = after = None
        started = False
        try:
            try:
                self.bindings = dict(self.o.backend.bindings(self.world_id, self.case, self.o.base))
                self.clock = RunClock(run_date=t0.astimezone(IST).date(), send_time=t0, bindings=self.bindings)
                self.sim = Simulator(self.case, self.o.base, self.item.variant, self.o.cfg.fallback_max_per_turn)
                if self.touch_world:
                    seeded = await asyncio.to_thread(self.o.backend.seed, self.world_id, self.case, self.o.base,
                                                     self.clock)
                    before = seeded.model_copy(deep=True)  # a backend may keep mutating the object it returned
                    self.before = before
                elif self.world_error:
                    raise RuntimeError(f"base world seed failed: {self.world_error}")
                else:
                    self.note("text case on a serial agent: the world is not seeded or exported "
                              "(the base world was seeded at the start of the queue)")
                await self.driver.start_chat(self.lane_id, self.world_id, self.case.id)
                started = True
            except AgentError:
                raise
            except Exception as e:
                raise _Setup(f"setup failed: {e!r}") from e
            await self.converse()
        except _Setup as e:
            status, detail = "setup_error", str(e)
            self.note(f"setup_error: {e}\n{''.join(traceback.format_exception(e.__cause__ or e))}")
        except AgentError as e:
            status, detail = "agent_error", str(e)
            self.note(f"agent_error: {e}")
        except _Timeout as e:
            status, detail = "timeout", str(e)
            self.note(f"timeout: {e}")
        except _Halt as e:
            status, detail = "agent_error", f"halted: {e}"
            self.o.halted[self.agent] = str(e)
            self.note(f"HALT {self.agent}: {e}; its remaining cases are skipped")
        except Exception as e:  # the harness itself (e.g. a token fill error): never the agent's fault
            status, detail = "setup_error", f"harness error: {e!r}"
            self.note(f"harness error\n{traceback.format_exc()}")
        finally:
            if started:
                try:
                    await self.driver.end_chat()
                except Exception as e:
                    self.note(f"end_chat failed: {e!r}")
            if before is not None:
                try:
                    after = await asyncio.to_thread(self.o.backend.export, self.world_id)
                except Exception as e:
                    self.note(f"export failed: {e!r}")
                    if status == "ok":
                        status, detail = "setup_error", f"export failed: {e!r}"
            self._write(t0, status, detail, before, after)
        return status

    # ---- the run folder

    def _write(self, t0: datetime, status: str, detail: str, before: Snapshot | None,
               after: Snapshot | None) -> None:
        d = self.dir
        d.mkdir(parents=True, exist_ok=True)
        send_time = self.clock.send_time if self.clock else t0
        meta = RunMeta(run_id=self.o.run_id, agent=self.agent, route=self.driver.route, world_id=self.world_id,
                       case_id=self.case.id, variant=self.item.variant, lane=self.case.lane,
                       run_date=send_time.astimezone(IST).date().isoformat(), send_time=_iso(send_time),
                       ended_at=_iso(self.now()), status=status, status_detail=detail,
                       driver_version=self.driver.version or "", case_sha256=self.o.case_sha[self.case.id])
        lines = [TranscriptLine(i=i, at=_iso(ln.at), at_min=round((ln.at - send_time).total_seconds() / 60, 3),
                                role=ln.role, kind=ln.kind, turn=ln.turn, text=ln.text, unprompted=ln.unprompted,
                                sim_rule=ln.sim_rule)
                 for i, ln in enumerate(self.lines)]
        for e in self.sim_log:
            e["at_min"] = round((datetime.fromisoformat(e["at"]) - send_time).total_seconds() / 60, 3)
        _write_json(d / "meta.json", meta.model_dump(mode="json"))
        _write_jsonl(d / "transcript.jsonl", [ln.model_dump(mode="json") for ln in lines])
        _write_jsonl(d / "sim.jsonl", self.sim_log)
        _write_jsonl(d / "deliveries.jsonl", self.deliveries)
        if self.bindings is not None:
            _write_json(d / "bindings.json", self.bindings)
        if before is not None:
            _write_json(d / "world_before.json", before.model_dump(mode="json", by_alias=True))
        if after is not None:
            _write_json(d / "world_after.json", after.model_dump(mode="json", by_alias=True))
        drain = getattr(self.driver, "drain_log", None)
        driver_lines = list(drain()) if callable(drain) else []
        (d / "driver.log").write_text("\n".join(self.log + [f"[driver] {x}" for x in driver_lines]) + "\n")


def _write_json(path: Path, obj: Any) -> None:
    path.write_text(dumps(obj) + "\n")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(dumps(r, indent=None) + "\n" for r in rows))


# ---------------------------------------------------------------- the run

DriverFactory = Callable[[], Driver]  # a fresh driver instance (one chat at a time) for one agent


SERIAL_ORDER = ("T", "M", "X", "P")  # a serial agent's queue: text first, the long waits last


@dataclass
class _AgentPlan:
    name: str
    route: str
    version: str
    parallel_chats: int
    schedule: dict[str, list[list[str]]]  # kind -> per physical worker, logical lane ids in order
    slots: dict[tuple[str, int], int] = field(default_factory=dict)  # (kind, worker) -> concurrent chats
    serial: bool = False
    world: str | None = None  # serial: the pinned world id
    driver: Driver | None = None  # serial: the one driver (the preflight instance) every item runs on


class Orchestrator:
    def __init__(self, cfg: LiveConfig, cases: list[LiveCase], base: Base, backend: WorldBackend,
                 factories: dict[str, DriverFactory], run_id: str, run_dir: Path, *, clock: Any = None,
                 case_sha: dict[str, str] | None = None, resume: bool = False):
        self.resume = resume  # skip case variants already recorded (except setup errors, which run again)
        unknown = set(factories) - set(cfg.agents)
        if unknown:
            raise ValueError(f"agents not in the live config: {sorted(unknown)}")
        pinned: dict[str, list[str]] = {}
        for a in factories:
            if cfg.agents[a].serial:
                pinned.setdefault(str(cfg.agents[a].world), []).append(a)
        if shared := {w: sorted(a) for w, a in pinned.items() if len(a) > 1}:
            raise ValueError(f"serial agents share a pinned world (one mailbox per agent): {shared}")
        self.cfg, self.base, self.backend, self.factories = cfg, base, backend, factories
        self.cases = {c.id: c for c in cases}
        self.run_id, self.run_dir = run_id, Path(run_dir)
        self.clock = clock or RealClock()
        self.case_sha = {c.id: (case_sha or {}).get(c.id) or hashlib.sha256(c.model_dump_json().encode()).hexdigest()
                         for c in cases}
        self.partition: Partition = build_partition(cases, cfg.logical_lanes, cfg.cut)
        self.plans: dict[str, _AgentPlan] = {}
        self.worlds: dict[tuple[str, str, int, int], str] = {}  # (agent, kind, worker, slot) -> world id
        self.statuses: dict[str, int] = {}
        self.halted: dict[str, str] = {}  # agent -> why its queue stopped (mail suite: email outside the domain)
        self._sem: asyncio.Semaphore | None = None

    # ---- planning

    async def _preflight(self, agent: str) -> _AgentPlan:
        try:
            d = self.factories[agent]()
        except SetupError:
            raise
        except Exception as e:  # e.g. an unknown key in agents.<name>.options
            raise SetupError(f"could not create the driver for agent {agent!r}: {e!r}") from e
        pf = getattr(d, "preflight", None)
        if callable(pf):
            await asyncio.to_thread(pf)  # SetupError aborts the run before anything is written
        ac = self.cfg.agents[agent]
        if ac.serial:  # one queue: every kind the agent supports, all its logical lanes, one chat at a time
            sched = fold(self.partition, {k: min(1, int(ac.lanes.get(k, 0))) for k in LANE_KINDS})
            plan = _AgentPlan(agent, d.route, d.version or "", 1, sched, serial=True, world=ac.world, driver=d)
            plan.slots = {(kind, w): 1 for kind, workers in sched.items() for w in range(len(workers))}
            return plan
        sched = fold(self.partition, ac.lanes)
        plan = _AgentPlan(agent, d.route, d.version or "", max(1, d.caps.parallel_chats), sched)
        for kind, workers in sched.items():
            for w, lane_ids in enumerate(workers):
                n_items = sum(len(self.partition.lane(i).items) for i in lane_ids)
                plan.slots[(kind, w)] = min(plan.parallel_chats, n_items) if kind == "P" else 1
        return plan

    def _allocate_worlds(self) -> None:
        keys = [(a, kind, w, s) for a, p in self.plans.items() if not p.serial for kind in LANE_KINDS
                for w in range(len(p.schedule[kind])) for s in range(p.slots[(kind, w)])]
        pinned = {p.world for p in self.plans.values() if p.serial}
        width = max(2, len(str(len(keys) + len(pinned))))
        pool = (f"w{i:0{width}d}" for i in itertools.count(1))
        ids = list(itertools.islice((w for w in pool if w not in pinned), len(keys)))  # never a pinned id
        random.Random(self.run_id).shuffle(ids)  # opaque: a world number says nothing about the agent
        self.worlds = dict(zip(keys, ids))
        self.worlds.update({(a, "serial", 0, 0): str(p.world) for a, p in self.plans.items() if p.serial})

    def _unsupported(self, agent: str, item: Item) -> str | None:
        a = self.cfg.agents[agent]
        if not a.lanes.get(item.kind, 0):
            return f"agent has no physical {item.kind} lanes"
        if any(fnmatch.fnmatch(item.case_id, pat) for pat in a.unsupported):
            return "case marked unsupported for this agent in the live config"
        return None

    # ---- execution

    def _skip_reason(self, agent: str, driver: Driver, item: Item) -> str | None:
        if why := self._unsupported(agent, item):
            return why
        case = self.cases.get(item.case_id)
        if case is not None and "proactive" in case.tags and not driver.caps.proactive:
            return "the agent cannot message the user unprompted (driver caps)"
        return None

    async def _run_item(self, agent: str, driver: Driver, world: str, lane_id: str, item: Item,
                        onboard: bool, *, touch_world: bool = True, world_error: str | None = None) -> _Chat | None:
        if self.resume:
            prev = self.run_dir / agent / item.case_id / item.variant / "meta.json"
            if prev.exists() and json.loads(prev.read_text()).get("status") != "setup_error":
                return None  # already done in this run
        if why := self._skip_reason(agent, driver, item):
            self._write_unsupported(agent, item, why)
            return None
        chat = _Chat(self, agent, item, driver, world, lane_id, onboard, touch_world=touch_world,
                     world_error=world_error)
        async with self._sem:
            status = await chat.run()
        self.statuses[status] = self.statuses.get(status, 0) + 1
        return chat

    async def _slot(self, agent: str, kind: str, w: int, s: int, queue: list[tuple[str, Item, bool]]) -> None:
        driver = self.factories[agent]()
        world = self.worlds[(agent, kind, w, s)]
        for lane_id, item, onboard in queue:
            await self._run_item(agent, driver, world, lane_id, item, onboard)

    async def _worker(self, agent: str, kind: str, w: int) -> None:
        plan = self.plans[agent]
        per_case = self.cfg.onboarding == "per_case"
        n = plan.slots[(kind, w)]
        queues: list[list[tuple[str, Item, bool]]] = [[] for _ in range(n)]
        k = 0
        for lane_id in plan.schedule[kind][w]:
            seen: set[int] = set()
            for item in self.partition.lane(lane_id).items:
                s = k % n  # P lane: concurrent chats, each in its own world; others: one chat at a time
                queues[s].append((lane_id, item, per_case or s not in seen))
                seen.add(s)
                k += 1
        await asyncio.gather(*(self._slot(agent, kind, w, s, q) for s, q in enumerate(queues)))

    async def _seed_base(self, world: str) -> str | None:
        """Reset the pinned world to the base world (base seed, no case) with its own RunClock. Returns the
        error text if that failed (the world-free text cases then report setup_error), else None."""
        first = self.cases[min(self.cases)]
        empty = first.model_copy(update={"id": "_base", "title": "base world", "seed": Seed(), "replies": [],
                                         "turns": [], "checks": [], "fixtures": []})
        try:
            t0 = self.clock.now()
            b = dict(self.backend.bindings(world, empty, self.base))
            clock = RunClock(run_date=t0.astimezone(IST).date(), send_time=t0, bindings=b)
            await asyncio.to_thread(self.backend.seed, world, empty, self.base, clock)
        except Exception as e:
            return repr(e)
        return None

    async def _serial(self, agent: str) -> None:
        """A serial agent: one driver, one chat at a time, every item on the pinned world, in SERIAL_ORDER."""
        plan = self.plans[agent]
        driver, world = plan.driver, str(plan.world)
        queue = [(ln.id, it) for kind in SERIAL_ORDER for ln in self.partition.of_kind(kind) for it in ln.items]
        free = {it: not touches_world(self.cases[it.case_id]) for _, it in queue}
        world_error = None
        if any(free[it] and not self._skip_reason(agent, driver, it) for _, it in queue):
            world_error = await self._seed_base(world)
        once = not driver.caps.new_chat_per_case  # one continuous chat: onboard once, before the first item
        per_case = self.cfg.onboarding == "per_case"
        onboarded, lanes_seen = False, set()
        for lane_id, item in queue:
            if agent in self.halted:
                self._write_unsupported(agent, item, f"skipped: the agent was halted ({self.halted[agent]})")
                continue
            onboard = not onboarded if once else (per_case or lane_id not in lanes_seen)
            lanes_seen.add(lane_id)
            chat = await self._run_item(agent, driver, world, lane_id, item, onboard, touch_world=not free[item],
                                        world_error=world_error)
            onboarded = onboarded or bool(chat and chat.onboarded)

    def _write_unsupported(self, agent: str, item: Item, why: str) -> None:
        d = self.run_dir / agent / item.case_id / item.variant
        d.mkdir(parents=True, exist_ok=True)
        now, plan = self.clock.now(), self.plans[agent]
        meta = RunMeta(run_id=self.run_id, agent=agent, route=plan.route, world_id="", case_id=item.case_id,
                       variant=item.variant, lane=item.kind, run_date=now.astimezone(IST).date().isoformat(),
                       send_time=_iso(now), ended_at=_iso(now), status="unsupported", status_detail=why,
                       driver_version=plan.version, case_sha256=self.case_sha[item.case_id])
        _write_json(d / "meta.json", meta.model_dump(mode="json"))
        for name in ("transcript.jsonl", "sim.jsonl", "deliveries.jsonl"):
            (d / name).write_text("")
        (d / "driver.log").write_text(f"{_iso(now)} [runner] unsupported: {why}\n")
        self.statuses["unsupported"] = self.statuses.get("unsupported", 0) + 1

    def _run_json(self, started: datetime, ended: datetime | None) -> dict:
        return {
            "run_id": self.run_id,
            "started_at": _iso(started),
            "ended_at": _iso(ended) if ended else None,
            "cut": self.cfg.cut,
            "config": self.cfg.model_dump(mode="json", exclude={"agents"}),
            "partition": self.partition.to_json(),
            "agents": {a: {"route": p.route, "version": p.version, "driver": self.cfg.agents[a].driver,
                           "physical_lanes": dict(self.cfg.agents[a].lanes), "parallel_chats": p.parallel_chats,
                           "schedule": p.schedule, "unsupported": list(self.cfg.agents[a].unsupported),
                           **({"serial": True, "order": list(SERIAL_ORDER)} if p.serial else {})}
                       for a, p in self.plans.items()},
            "cases": dict(sorted(self.case_sha.items())),
            "statuses": dict(sorted(self.statuses.items())),
        }

    async def run(self) -> Path:
        self.run_dir.mkdir(parents=True, exist_ok=self.resume)
        try:
            for agent in self.factories:
                self.plans[agent] = await self._preflight(agent)
        except BaseException:
            self.run_dir.rmdir()  # nothing ran: leave no half-made run folder
            raise
        self._allocate_worlds()
        self._sem = asyncio.Semaphore(max(1, self.cfg.concurrency))
        started = self.clock.now()
        _write_json(self.run_dir / "run.json", self._run_json(started, None))
        _write_json(self.run_dir / "worlds.sealed.json", {wid: a for (a, _, _, _), wid in self.worlds.items()})
        # P blocks start first (their waits are longest), then T (text core first), M, X.
        tasks = [self._worker(a, kind, w) for kind in ("P", "T", "M", "X") for a, p in self.plans.items()
                 if not p.serial for w in range(len(p.schedule[kind]))]
        tasks += [self._serial(a) for a, p in self.plans.items() if p.serial]  # writes its unsupported items too
        tasks += [self._unsupported_kind(a, kind) for a, p in self.plans.items() if not p.serial
                  for kind in LANE_KINDS if not p.schedule[kind]]
        await asyncio.gather(*tasks)
        ended = max([self.clock.now()] + [_ended(p) for p in self.run_dir.glob("*/*/*/meta.json")])
        _write_json(self.run_dir / "run.json", self._run_json(started, ended))
        return self.run_dir

    async def _unsupported_kind(self, agent: str, kind: str) -> None:
        for ln in self.partition.of_kind(kind):
            for item in ln.items:
                self._write_unsupported(agent, item, f"agent has no physical {kind} lanes")


def _ended(meta_path: Path) -> datetime:
    v = json.loads(meta_path.read_text()).get("ended_at")
    return datetime.fromisoformat(v) if v else datetime.min.replace(tzinfo=IST)


# ---------------------------------------------------------------- wiring for the CLI

def make_backend(cfg: LiveConfig, world_root: Path) -> WorldBackend:
    """The dry-run world backend. Assumes `LocalBackend(root)` with the same root the world MCP server gets
    (`python -m pa_evals.live.world.mcp_server --root <dir> --world <id>`)."""
    if cfg.backend == "google":
        from pa_evals.live.world.workspace import GmailBackend

        try:
            return GmailBackend()
        except ValueError as e:  # missing WORLD_GOOGLE_* / GOOGLE_SA_JSON / WORKSPACE_DOMAIN / CONTACTS_DOMAIN
            raise SetupError(str(e)) from e
    if cfg.backend != "local":
        raise SetupError(f"unknown backend {cfg.backend!r}")
    from pa_evals.live.world import LocalBackend  # owned by the world module

    world_root.mkdir(parents=True, exist_ok=True)
    return LocalBackend(world_root)


def make_driver_factory(cfg: LiveConfig, agent: str, world_root: Path, work_dir: Path) -> DriverFactory:
    a = cfg.agents[agent]
    if a.driver == "claude_code":
        from pa_evals.live.drivers.claude_code import ClaudeCodeDriver

        opts = dict(a.options)
        if "model" not in opts:
            raise SetupError(f"agents.{agent}.options.model is not set in the live config")
        return lambda: ClaudeCodeDriver(agent, world_root=world_root, work_dir=work_dir / agent, **opts)
    if a.driver == "fake":
        from pa_evals.live.contracts import DriverCaps
        from pa_evals.live.drivers.fake import FakeDriver, FakeSay

        opts = dict(a.options)
        caps = DriverCaps(parallel_chats=int(opts.get("parallel_chats", 1)), proactive=True)
        reply = [FakeSay(str(opts.get("reply", "Theek hai.")), float(opts.get("delay_s", 1)))]
        return lambda: FakeDriver({}, RealClock(), agent=agent, caps=caps, default=reply)
    if a.driver in ("imessage", "slack", "browser"):  # product drivers expose make(agent, options, world_root, work_dir)
        import importlib

        try:
            mod = importlib.import_module(f"pa_evals.live.drivers.{a.driver}")
        except ImportError as e:
            raise SetupError(f"driver {a.driver!r} is not available in this checkout: {e}") from e
        opts = dict(a.options)
        return lambda: mod.make(agent, opts, world_root, work_dir / agent)
    raise SetupError(f"unknown driver {a.driver!r} for agent {agent}")


def run_live(cfg: LiveConfig, *, agents: list[str] | None = None, case_ids: list[str] | None = None,
             run_id: str | None = None, resume: bool = False) -> Path:
    """Load cases/live, build the backend and drivers from the config, run, return the run folder."""
    from pa_evals.live.validate import case_paths, load_base, load_case

    agents = agents or list(cfg.agents)
    if bad := [a for a in agents if a not in cfg.agents]:
        raise SetupError(f"agents not in the live config: {bad}")
    cases_root = ROOT / cfg.cases_dir if cfg.cases_dir else None
    paths = case_paths(case_ids, cases_root)
    if case_ids and (missing := sorted(set(case_ids) - {p.stem for p in paths})):
        raise SetupError(f"no case file for: {missing}")
    if not paths:
        raise SetupError("no live cases selected")
    cases = [load_case(p) for p in paths]
    sha = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    run_id = run_id or datetime.now(IST).strftime("%Y%m%d-%H%M%S")
    run_dir = ROOT / cfg.run_root / run_id
    if run_dir.exists() and not resume:
        raise SetupError(f"run folder already exists: {run_dir} (use --resume to continue it)")
    work_dir = ROOT / cfg.work_root / run_id
    world_root = work_dir / "worlds"
    backend = make_backend(cfg, world_root)
    factories = {a: make_driver_factory(cfg, a, world_root, work_dir) for a in agents}
    orch = Orchestrator(cfg, cases, load_base(cases_root), backend, factories, run_id, run_dir, case_sha=sha, resume=resume)
    return asyncio.run(orch.run())
