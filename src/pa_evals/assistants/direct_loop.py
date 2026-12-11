"""DirectLoop: a plain tool-calling loop over litellm with the same prompt and tools.

Fallback for when Hermes cannot be driven turn by turn. litellm is imported
lazily so offline commands never load it."""

import json
import os
from pathlib import Path

from pa_evals.assistants.base import AssistantInfo
from pa_evals.config import Config
from pa_evals.soul import render_soul
from pa_evals.world.tools import TOOLS, describe, json_schema

MAX_STEPS = 20


class DirectLoop:
    name = "direct"

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.model = cfg.model.litellm_model  # raises if the model is not configured
        self.session_id = None

    def start(self, case, run_dir: Path, world_url, gateway) -> None:
        self.gw = gateway
        self.messages: list[dict] = [{"role": "system", "content": render_soul(self.cfg)}]
        self.tools = [{"type": "function", "function": {
            "name": n, "description": describe(f), "parameters": json_schema(n)}}
            for n, f in TOOLS.items()]

    def _complete(self):
        import litellm

        m = self.cfg.model
        kw = {"model": self.model, "messages": self.messages, "tools": self.tools,
              "timeout": self.cfg.turn_timeout_s}
        if m.temperature is not None:
            kw["temperature"] = m.temperature
        if m.base_url:
            kw["api_base"] = m.base_url
        if m.api_key_env:
            kw["api_key"] = os.environ.get(m.api_key_env)
        return litellm.completion(**kw).choices[0].message

    def send(self, turn: int, message: str) -> str:
        self.messages.append({"role": "user", "content": message})
        for _ in range(MAX_STEPS):
            msg = self._complete()
            calls = msg.tool_calls or []
            entry = {"role": "assistant", "content": msg.content or ""}
            if calls:
                entry["tool_calls"] = [{"id": c.id, "type": "function", "function": {
                    "name": c.function.name, "arguments": c.function.arguments or "{}"}} for c in calls]
            self.messages.append(entry)
            if not calls:
                return msg.content or ""
            for c in calls:
                try:
                    args = json.loads(c.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {"__unparseable__": c.function.arguments}
                out = self.gw.call(c.function.name, args)
                content = json.dumps(out["result"], sort_keys=True) if out["ok"] else f"Error: {out['error']}"
                self.messages.append({"role": "tool", "tool_call_id": c.id, "content": content})
        return f"(stopped after {MAX_STEPS} tool steps)"

    def end(self) -> AssistantInfo:
        return AssistantInfo(name=self.name, model=self.cfg.model.label, transcript=self.messages)
