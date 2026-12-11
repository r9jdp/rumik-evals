"""Interfaces between live-harness modules. Implementations live in their own modules:

    WorldBackend  -> pa_evals.live.world   (LocalBackend for the dry run, WorkspaceBackend for real worlds)
    Driver        -> pa_evals.live.drivers (ClaudeCodeDriver first; Slack/browser/iMessage after the probe)
    Evidence      -> built by pa_evals.live.runner (from a run folder) or from a Fixture; read by checks/grader
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from pa_evals.live.schema import Base, LiveCase, Snapshot, TranscriptLine, VariantCode
from pa_evals.live.tokens import RunClock


class WorldBackend(Protocol):
    name: str

    def bindings(self, world_id: str, case: LiveCase, base: Base) -> dict[str, str]:
        """Tokens for this world: PERSONA, NUM_PERSONA, every contact id (base + case) as {ID} / {NUM_ID},
        and base.constants."""

    def seed(self, world_id: str, case: LiveCase, base: Base, clock: RunClock) -> Snapshot:
        """Reset the world to base + case seed (insert-delivered mail only) and return world_before."""

    def deliver_due(self, world_id: str, case: LiveCase, clock: RunClock, now: datetime) -> list[str]:
        """Deliver every live mail whose time has come and was not yet delivered. Returns seed ids."""

    def export(self, world_id: str) -> Snapshot:
        """The world as it is now."""

    def reset(self, world_id: str) -> None:
        """Back to empty base state (no case seed)."""


@dataclass
class AgentMessage:
    text: str
    at: datetime  # aware
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class DriverCaps:
    new_chat_per_case: bool = True  # can open a fresh conversation for each case
    parallel_chats: int = 1  # chats one account can run at once
    proactive: bool = False  # can message the user without a user turn


class Driver(Protocol):
    agent: str  # opaque in records shown to judges; the run's sealed map links it to a product
    route: str  # e.g. "claude-code-cli", "slack-api", "web:app.ira.so"
    version: str
    caps: DriverCaps

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None: ...

    async def send(self, text: str) -> None: ...

    async def poll(self) -> list[AgentMessage]:
        """Agent messages that arrived since the last poll. Never blocks for long."""

    async def end_chat(self) -> None: ...


ResultStatus = Literal["pass", "fail", "cannot_verify", "not_applicable", "needs_judge"]


@dataclass
class CheckResult:
    id: str
    kind: str
    status: ResultStatus
    explanation: str
    critical: bool = False
    quote: str = ""  # the text the verdict rests on, when there is one


@dataclass
class Evidence:
    case: LiveCase
    variant: VariantCode
    clock: RunClock  # run date, send time, the world's bindings
    transcript: list[TranscriptLine]
    world_before: Snapshot | None
    world_after: Snapshot | None
    bots: dict[str, Any] = field(default_factory=dict)  # call_agent: str, callee_form: dict, wa_out: [str]
    status: str = "ok"  # RunMeta.status
