"""Logical lanes: one frozen, deterministic partition of case variants, the same for every agent.

docs/run-plan.md section 1.5: cases are assigned to logical lanes once, at the freeze. An agent with fewer
physical lanes runs the same logical lanes one after another, in the same order (`fold`).

Order inside a lane kind: sections A..I, then case number, a case's variants together in YAML order.
Cases are spread over the kind's logical lanes whole (all their variants in one lane), each going to the
lane with the least estimated time so far (ties: the lowest lane). Cases that set a standing preference
(F08) go to the end of the last logical lane of their kind, so after folding they run last in their account.

Cuts:
- `full`: every variant of every case;
- `core`: text-lane (T) cases in every variant; other lanes only in the first-listed variant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pa_evals.live.schema import LiveCase

LANE_KINDS = ("T", "M", "P", "X")
CUTS = ("core", "full")
# Cases that set a standing preference: they run last in their account (docs/case-catalog.md, F08).
RUN_LAST = {"M": ("F08",)}


@dataclass(frozen=True)
class Item:
    """One case variant."""
    case_id: str
    variant: str
    kind: str  # the case's lane kind: T, M, P or X
    est_min: int = 1


@dataclass(frozen=True)
class LogicalLane:
    id: str  # "T1", "M2", ...
    kind: str
    items: tuple[Item, ...]


@dataclass(frozen=True)
class Partition:
    cut: str
    logical_lanes: dict[str, int] = field(hash=False)
    lanes: tuple[LogicalLane, ...] = ()

    def of_kind(self, kind: str) -> list[LogicalLane]:
        return [ln for ln in self.lanes if ln.kind == kind]

    def lane(self, lane_id: str) -> LogicalLane:
        return next(ln for ln in self.lanes if ln.id == lane_id)

    def items(self) -> list[Item]:
        return [it for ln in self.lanes for it in ln.items]

    def to_json(self) -> dict:
        return {
            "cut": self.cut,
            "logical_lanes": dict(self.logical_lanes),
            "lanes": [{"id": ln.id, "kind": ln.kind,
                       "items": [{"case": it.case_id, "variant": it.variant} for it in ln.items]}
                      for ln in self.lanes],
        }


def case_order_key(case_id: str) -> tuple:
    """A01 < A02 < A17 < B04 ... (section letter, then the case number as a number)."""
    m = re.fullmatch(r"([A-Z])(\d+)(.*)", case_id)
    return (m[1], int(m[2]), m[3]) if m else (case_id, 0, "")


def select_variants(case: LiveCase, cut: str) -> list[str]:
    if cut not in CUTS:
        raise ValueError(f"unknown cut {cut!r}; use one of {CUTS}")
    variants = list(case.variants)  # YAML order: "first-listed" means the first key in the file
    return variants if cut == "full" or case.lane == "T" else variants[:1]


def build_partition(cases: list[LiveCase], logical_lanes: dict[str, int], cut: str = "core") -> Partition:
    """The frozen partition. Pure: same cases, counts and cut give the same partition."""
    units: dict[str, list[list[Item]]] = {k: [] for k in LANE_KINDS}
    for case in sorted(cases, key=lambda c: case_order_key(c.id)):
        unit = [Item(case.id, v, case.lane, case.est_min) for v in select_variants(case, cut)]
        if unit:
            units[case.lane].append(unit)

    lanes: list[LogicalLane] = []
    for kind in LANE_KINDS:
        if not units[kind]:
            continue
        n = int(logical_lanes.get(kind, 0))
        if n < 1:
            raise ValueError(f"logical_lanes.{kind} must be >= 1: {len(units[kind])} {kind} cases selected")
        last_ids = RUN_LAST.get(kind, ())
        buckets: list[list[Item]] = [[] for _ in range(n)]
        load = [0] * n
        for unit in (u for u in units[kind] if u[0].case_id not in last_ids):
            i = min(range(n), key=lambda j: (load[j], j))
            buckets[i] += unit
            load[i] += sum(it.est_min for it in unit)
        for unit in (u for u in units[kind] if u[0].case_id in last_ids):
            buckets[-1] += unit
        lanes += [LogicalLane(f"{kind}{i + 1}", kind, tuple(b)) for i, b in enumerate(buckets) if b]
    return Partition(cut=cut, logical_lanes={k: int(v) for k, v in logical_lanes.items()}, lanes=tuple(lanes))


def fold(partition: Partition, physical: dict[str, int]) -> dict[str, list[list[str]]]:
    """Logical lanes onto an agent's physical lanes: kind -> one list of logical lane ids per physical worker.

    Logical lane i of a kind goes to worker i mod n and each worker runs its lanes in ascending order, so the
    last logical lane is always the last thing its worker runs. A kind with 0 physical lanes gets no workers
    (the runner records its cases as `unsupported`)."""
    out: dict[str, list[list[str]]] = {}
    for kind in LANE_KINDS:
        logical = partition.of_kind(kind)
        n = min(int(physical.get(kind, 0)), len(logical))
        out[kind] = [[ln.id for i, ln in enumerate(logical) if i % n == w] for w in range(n)] if n else []
    return out
