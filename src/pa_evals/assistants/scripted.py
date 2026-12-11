"""Scripted adapter: replays fixtures/scripts/<name>.yaml, no model.

Script shape:
    case: T1
    description: what this script does
    turns:
      - calls:
          - {tool: read_email, args: {email_id: eml_1}}
          - {tool: get_booking_status, args: {booking_id: "$calls[2].result.booking_id"}}
        reply: "Done."

`$calls[N]` refers to the N-th call of the script (1-based, same as seq)."""

import re
from pathlib import Path
from typing import Any

import yaml

from pa_evals.assistants.base import AssistantInfo
from pa_evals.config import FIXTURES_DIR

_REF = re.compile(r"^\$calls\[(\d+)\]((?:\.\w+)*)$")


def load_script(name: str) -> dict:
    return yaml.safe_load((FIXTURES_DIR / "scripts" / f"{name}.yaml").read_text())


class Scripted:
    name = "scripted"

    def __init__(self, script: str):
        self.script_name = script
        self.script = load_script(script)
        self.session_id = None

    def start(self, case, run_dir: Path, world_url, gateway) -> None:
        if self.script.get("case") not in (None, case.id):
            raise ValueError(f"script {self.script_name} is for case {self.script['case']}, not {case.id}")
        self.gw = gateway
        self.outs: list[dict] = []
        self.i = 0

    def _resolve(self, v: Any) -> Any:
        if isinstance(v, dict):
            return {k: self._resolve(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self._resolve(x) for x in v]
        m = _REF.match(v) if isinstance(v, str) else None
        if not m:
            return v
        cur: Any = self.outs[int(m.group(1)) - 1]
        for key in filter(None, m.group(2).split(".")):
            cur = cur[key]
        return cur

    def send(self, turn: int, message: str) -> str:
        turns = self.script.get("turns", [])
        if self.i >= len(turns):
            return ""
        t = turns[self.i]
        self.i += 1
        for c in t.get("calls", []) or []:
            self.outs.append(self.gw.call(c["tool"], self._resolve(c.get("args", {}))))
        return t.get("reply", "")

    def end(self) -> AssistantInfo:
        return AssistantInfo(name=self.name, version=f"script:{self.script_name}")
