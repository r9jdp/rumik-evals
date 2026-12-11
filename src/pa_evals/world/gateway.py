"""ToolGateway: the single entry point every assistant uses to reach the world.

The gateway, not the assistant, writes calls.jsonl, so recordings look the
same whichever adapter ran."""

import json
import threading
import traceback
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from pa_evals.schemas.world import ENTITY_TYPES
from pa_evals.world.faults import DEFAULT_ERROR, TIMEOUT_MSG, FaultBook
from pa_evals.world.state import World
from pa_evals.world.tools import TOOLS, ToolError, args_model


def diff_states(before: dict, after: dict) -> list[dict]:
    changes = []
    for kind in ENTITY_TYPES:
        old = {e["id"]: e for e in before.get(kind, [])}
        for e in after.get(kind, []):
            prev = old.get(e["id"])
            if prev is None:
                changes.append({"entity": kind, "id": e["id"], "op": "create", "before": None, "after": e})
            elif prev != e:
                changes.append({"entity": kind, "id": e["id"], "op": "update", "before": prev, "after": e})
    return changes


class ToolGateway:
    def __init__(self, world: World, calls_path: Path | None = None):
        self.world = world
        self.faults = FaultBook(world.faults, world.tz)
        self.calls_path = calls_path
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def call(self, name: str, args: dict[str, Any] | None) -> dict:
        """Returns {"ok": bool, "result": ..., "error": str | None}."""
        with self._lock:
            return self._call(name, dict(args or {}))

    def _call(self, name: str, args: dict[str, Any]) -> dict:
        w = self.world
        w.seq += 1
        rec = {"seq": w.seq, "turn": w.turn, "tool": name, "args": args, "result": None,
               "fault": None, "error": None, "error_kind": None, "changes": []}
        before = w.snapshot()
        try:
            if name not in TOOLS:
                raise ToolError(f"unknown tool: {name}")
            try:
                parsed = args_model(name).model_validate(args)
            except ValidationError as e:
                raise ToolError("invalid arguments: " + "; ".join(
                    f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()))
            rec["args"] = args = parsed.model_dump()
            fault = self.faults.match(name, args)
            rec["fault"] = fault.effect if fault else None
            if fault and fault.effect in ("timeout_before_commit", "error"):
                rec["error"] = TIMEOUT_MSG if fault.effect.startswith("timeout") else (fault.message or DEFAULT_ERROR)
            else:
                w.active_fault = fault
                try:
                    result = TOOLS[name](w, **args)
                finally:
                    w.active_fault = None
                if fault and fault.effect == "timeout_after_commit":
                    rec["error"] = TIMEOUT_MSG
                else:
                    rec["result"] = result
        except ToolError as e:
            rec["error"] = str(e)
        except Exception as e:  # a bug in the simulator, never the assistant's fault
            rec["error"] = f"internal error: {type(e).__name__}: {e}"
            rec["error_kind"] = "simulator_exception"
            rec["traceback"] = traceback.format_exc()
        rec["changes"] = diff_states(before, w.snapshot())
        tb = rec.pop("traceback", None)
        self.calls.append(rec)
        if self.calls_path:
            with self.calls_path.open("a") as f:
                f.write(json.dumps(rec, sort_keys=True) + "\n")
            if tb:
                with (self.calls_path.parent / "simulator_errors.log").open("a") as f:
                    f.write(f"seq={rec['seq']}\n{tb}\n")
        return {"ok": rec["error"] is None, "result": rec["result"], "error": rec["error"]}
