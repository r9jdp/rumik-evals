"""Run record schemas: one folder per run, written by the recorder."""

from typing import Any

from pydantic import BaseModel, ConfigDict


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Meta(Strict):
    run_id: str
    case_id: str
    case_sha256: str
    soul_sha256: str
    git_sha: str | None
    assistant: str
    assistant_version: str | None = None
    script: str | None = None
    model: str | None
    judge_model: str | None
    now: str
    timezone: str
    repeat: int
    started_at: str
    ended_at: str | None = None


class CallRecord(Strict):
    seq: int
    turn: int
    tool: str
    args: dict[str, Any]
    result: Any = None
    fault: str | None = None
    error: str | None = None
    error_kind: str | None = None
    changes: list[dict[str, Any]] = []


class TurnRecord(Strict):
    turn: int
    kind: str  # user | notification
    message: str
    reply: str | None
    error: str | None = None
    session_id: str | None = None
    started_at: str
    ended_at: str


class EventRecord(Strict):
    before_turn: int
    event: str
    applied: str
