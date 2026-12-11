"""Assistant protocol: the runner never knows which adapter it is driving."""

from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel

from pa_evals.schemas.case import Case
from pa_evals.world.gateway import ToolGateway


class TurnTimeout(Exception):
    pass


class AssistantInfo(BaseModel):
    name: str
    version: str | None = None
    model: str | None = None
    session_ids: list[str] = []
    transcript: list[Any] = []


class Assistant(Protocol):
    name: str
    session_id: str | None

    def start(self, case: Case, run_dir: Path, world_url: str | None, gateway: ToolGateway) -> None: ...
    def send(self, turn: int, message: str) -> str: ...
    def end(self) -> AssistantInfo: ...
