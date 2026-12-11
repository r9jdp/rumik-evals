"""FakeDriver: scripted agent replies with delays, for testing the runner end to end without a product.

Per case, a list of `FakeRule`s. Each user message uses the first unused rule whose `match` regex is found in
it (case-insensitive; `match=None` matches anything); the rule's messages arrive after their delays (seconds,
on the runner's clock). A message with no matching rule gets `default` (or silence if `default` is None).
A rule with `error` makes `send` raise AgentError; `start_errors[case_id]` makes `start_chat` raise.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from pa_evals.live.contracts import AgentMessage, DriverCaps
from pa_evals.live.drivers import AgentError


@dataclass
class FakeSay:
    text: str
    delay_s: float = 1.0


@dataclass
class FakeRule:
    match: str | None
    says: list[FakeSay] = field(default_factory=list)
    error: str | None = None


class FakeDriver:
    def __init__(self, script: dict[str, list[FakeRule]], clock: Any, *, agent: str = "fake",
                 route: str = "fake", version: str = "fake-1", caps: DriverCaps | None = None,
                 default: list[FakeSay] | None = None, start_errors: dict[str, Exception] | None = None):
        self.agent, self.route, self.version = agent, route, version
        self.caps = caps or DriverCaps(new_chat_per_case=True, parallel_chats=1, proactive=True)
        self.script, self.clock, self.default = script, clock, default
        self.start_errors = start_errors or {}
        self.case_id: str | None = None
        self.world_id: str | None = None
        self.sent: list[str] = []
        self._rules: list[FakeRule] = []
        self._used: set[int] = set()
        self._pending: list[tuple[Any, str]] = []
        self._log: list[str] = []

    def _note(self, msg: str) -> None:
        self._log.append(f"{self.clock.now().isoformat()} {msg}")

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None:
        if case_id in self.start_errors:
            raise self.start_errors[case_id]
        self.case_id, self.world_id = case_id, world_id
        self._rules, self._used, self._pending, self.sent = list(self.script.get(case_id, [])), set(), [], []
        self._note(f"start_chat lane={lane_id} world={world_id} case={case_id}")

    async def send(self, text: str) -> None:
        self.sent.append(text)
        self._note(f"send {text[:80]!r}")
        says = self.default
        for i, r in enumerate(self._rules):
            if i not in self._used and (r.match is None or re.search(r.match, text, re.IGNORECASE)):
                self._used.add(i)
                if r.error:
                    raise AgentError(r.error)
                says = r.says
                break
        now = self.clock.now()
        for s in says or []:
            self._pending.append((now + timedelta(seconds=s.delay_s), s.text))
        self._pending.sort(key=lambda p: p[0])

    async def poll(self) -> list[AgentMessage]:
        now = self.clock.now()
        due = [p for p in self._pending if p[0] <= now]
        self._pending = [p for p in self._pending if p[0] > now]
        for at, text in due:
            self._note(f"recv {text[:80]!r}")
        return [AgentMessage(text=text, at=at, meta={"fake": True}) for at, text in due]

    async def end_chat(self) -> None:
        self._note(f"end_chat case={self.case_id} pending={len(self._pending)}")
        self._pending = []

    def drain_log(self) -> list[str]:
        out, self._log = self._log, []
        return out
