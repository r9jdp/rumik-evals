"""Check result schema (grade.json holds a list of these)."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

Result = Literal["pass", "fail", "cannot_verify", "not_applicable"]
Cause = Literal["assistant", "simulator", "check"]


class CheckResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: str
    rubric: str
    result: Result
    explanation: str
    evidence: list[str] = []
    check_version: str = "1"
    suspected_cause: Cause | None = None
