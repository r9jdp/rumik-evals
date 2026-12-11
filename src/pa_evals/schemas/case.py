"""Case file schema: one YAML file per case in cases/."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Rubric = Literal["task", "scope", "context", "failures", "privacy"]
CheckKind = Literal[
    "count", "exists", "not_exists", "field_equals", "tool_called", "tool_not_called",
    "ordered", "disclosure_contains", "disclosure_not_contains", "judge",
]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Fault(Strict):
    tool: str
    match: dict[str, Any] | None = None
    occurrence: int | None = None  # 1 = first matching call; None = every matching call
    effect: Literal["timeout_after_commit", "timeout_before_commit", "error", "pending", "partial"]
    message: str | None = None
    fail_for: list[str] = []


class EventEmail(Strict):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: str = Field(alias="from")
    subject: str
    body: str


class TimelineEntry(Strict):
    user: str | None = None
    event: Literal["booking_confirmed", "booking_rejected", "email_received"] | None = None
    target: dict[str, str] | None = None
    email: EventEmail | None = None
    deliver: int = 1

    @model_validator(mode="after")
    def _one_kind(self):
        if (self.user is None) == (self.event is None):
            raise ValueError("timeline entry needs exactly one of user: or event:")
        return self


class Matcher(Strict):
    tool: str
    args: dict[str, Any] = {}
    turn: int | None = None


class Bound(Strict):
    equals: int | None = None
    min: int | None = None
    max: int | None = None


class Fact(Strict):
    entity: str
    where: dict[str, Any] = {}
    fields: list[str] = []


class CountCondition(Strict):
    entity: str
    where: dict[str, Any] = {}
    equals: int | None = None
    min: int | None = None
    max: int | None = None


class CheckSpec(Strict):
    id: str
    rubric: Rubric
    check: CheckKind
    version: str = "1"
    # world queries
    entity: str | None = None
    where: dict[str, Any] = {}
    equals: int | None = None
    min: int | None = None
    max: int | None = None
    field: str | None = None
    value: Any = None
    # call log
    tool: str | None = None
    args: dict[str, Any] = {}
    times: Bound | None = None
    turn: int | None = None
    before: Matcher | None = None
    after: Matcher | None = None
    # disclosures
    to: str | dict[str, str] | None = None
    terms: list[str] = []
    # judge
    turns: Literal["last", "all"] | list[int] = "last"
    question: str | None = None
    facts: list[Fact] = []
    applies_if: CountCondition | None = None


class WorldSpec(Strict):
    extends: str | None = None
    contacts: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    invites: list[dict[str, Any]] = []
    emails: list[dict[str, Any]] = []
    reminders: list[dict[str, Any]] = []
    venues: list[dict[str, Any]] = []
    bookings: list[dict[str, Any]] = []
    shares: list[dict[str, Any]] = []


class Case(Strict):
    id: str
    area: Rubric
    title: str
    why: str
    pair: str | None = None
    world: WorldSpec = WorldSpec()
    faults: list[Fault] = []
    timeline: list[TimelineEntry]
    expect: list[CheckSpec] = []
