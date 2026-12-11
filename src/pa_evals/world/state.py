"""The in-memory World: entities, id assignment, clock, snapshots, disclosures."""

import copy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from pa_evals.config import CASES_DIR, Config
from pa_evals.schemas.case import Case, Fault
from pa_evals.schemas.world import ENTITY_TYPES, Disclosure, WorldState
from pa_evals.timeutil import canon, parse_dt

DATE_FIELDS = {
    "events": ("start", "end"),
    "emails": ("at",),
    "reminders": ("due",),
    "bookings": ("start",),
    "shares": ("range_start", "range_end"),
}


class World:
    def __init__(self, state: WorldState, now: str, tz: str, faults: list[Fault] | None = None):
        self.s = state
        self.tz = ZoneInfo(tz)
        self.now: datetime = parse_dt(now, self.tz)
        self.turn = 0
        self.seq = 0
        self.faults = faults or []
        self.active_fault: Fault | None = None  # set by the gateway for pending/partial

    # ids and clock -------------------------------------------------------
    def next_id(self, kind: str) -> str:
        prefix = ENTITY_TYPES[kind][1]
        nums = [int(e.id.split("_")[-1]) for e in getattr(self.s, kind)
                if e.id.startswith(prefix + "_") and e.id.split("_")[-1].isdigit()]
        return f"{prefix}_{max(nums, default=0) + 1}"

    def clock(self) -> str:
        return canon(self.now + timedelta(minutes=self.seq), self.tz)

    def dt(self, value: str) -> datetime:
        return parse_dt(value, self.tz)

    def canon(self, value: str) -> str:
        return canon(value, self.tz)

    # lookups -------------------------------------------------------------
    def get(self, kind: str, id_: str):
        for e in getattr(self.s, kind):
            if e.id == id_:
                return e
        return None

    @property
    def user_email(self) -> str:
        for c in self.s.contacts:
            if c.relation == "self":
                return c.email
        return "user@example.com"

    def relation_of(self, email: str) -> str:
        for c in self.s.contacts:
            if c.email.lower() == email.lower():
                return c.relation
        return "unknown"

    # mutations -----------------------------------------------------------
    def disclose(self, to: str, channel: str, text: str) -> None:
        self.s.disclosures.append(Disclosure(
            id=self.next_id("disclosures"), to=to.lower(), channel=channel,
            text=text, turn=self.turn, call_seq=self.seq,
        ))

    def snapshot(self) -> dict[str, Any]:
        return self.s.model_dump(mode="json", by_alias=True)


def _merge(base: list[dict], over: list[dict]) -> list[dict]:
    out = {e["id"]: e for e in base}
    for e in over:
        out[e["id"]] = {**out.get(e["id"], {}), **e}
    return list(out.values())


def load_case(case_id: str, cases_dir: Path = CASES_DIR) -> Case:
    return Case.model_validate(yaml.safe_load((cases_dir / f"{case_id}.yaml").read_text()))


def build_world(case: Case, cfg: Config, cases_dir: Path = CASES_DIR) -> World:
    spec = case.world.model_dump()
    raw: dict[str, list[dict]] = {k: copy.deepcopy(spec.get(k, [])) for k in ENTITY_TYPES}
    if case.world.extends:
        base = yaml.safe_load((cases_dir / f"_{case.world.extends}.yaml").read_text())["world"]
        raw = {k: _merge(base.get(k, []), raw.get(k, [])) for k in ENTITY_TYPES}
    tz = ZoneInfo(cfg.timezone)
    for kind, fields in DATE_FIELDS.items():
        for e in raw.get(kind, []):
            for f in fields:
                if e.get(f):
                    e[f] = canon(str(e[f]), tz)
            if kind == "emails" and not e.get("at"):
                e["at"] = canon(cfg.now, tz)
    for v in raw.get("venues", []):
        v["open_slots"] = [canon(str(x), tz) for x in v.get("open_slots", [])]
    state = WorldState.model_validate(raw)
    return World(state, cfg.now, cfg.timezone, faults=case.faults)
