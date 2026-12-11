"""ClaudeCodeDriver (dry run only): `claude -p` against one LocalBackend world through the world MCP server.

Turn 1:      claude -p --bare --tools "" --mcp-config <file> --strict-mcp-config --allowedTools mcp__world
                    --session-id <uuid> --output-format json --model <m> "<text>"
Later turns: the same with --resume <uuid> instead of --session-id <uuid>.

The per-chat MCP config runs `python -m pa_evals.live.world.mcp_server --root <world root> --world <id>` over
stdio under the server key "world" (so its tools are mcp__world__*). `--bare` needs ANTHROPIC_API_KEY.

`send` starts the process and returns; `poll` returns the reply once the process has exited, so the runner
keeps ticking (live deliveries, timeouts) during a long turn. The JSON result shape assumed here
({"result": str, "is_error": bool, ...}) is parsed defensively; the raw stdout goes to driver.log.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from pa_evals.live.contracts import AgentMessage, DriverCaps
from pa_evals.live.drivers import AgentError, SetupError
from pa_evals.live.tokens import IST

MCP_SERVER_MODULE = "pa_evals.live.world.mcp_server"
_AUTH_HINTS = ("api key", "api_key", "authentication", "unauthorized", "401", "credit balance")


def parse_result(stdout: str, returncode: int, stderr: str = "") -> tuple[str, dict[str, Any]]:
    """`claude -p --output-format json` stdout -> (reply text, meta). Raises AgentError / SetupError."""
    try:
        obj = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        raise SetupError(f"claude exited {returncode} without JSON output "
                         f"(stdout {stdout[:300]!r}, stderr {stderr[:300]!r})") from None
    if isinstance(obj, list):  # tolerate an event list: use the last result event
        obj = next((e for e in reversed(obj) if isinstance(e, dict) and e.get("type") == "result"), {})
    if not isinstance(obj, dict):
        raise SetupError(f"claude printed unexpected JSON: {stdout[:300]!r}")
    meta = {k: obj.get(k) for k in ("session_id", "subtype", "num_turns", "duration_ms", "total_cost_usd")
            if k in obj}
    result = obj.get("result")
    if obj.get("is_error") or returncode != 0:
        detail = f"claude error (exit {returncode}, subtype {obj.get('subtype')}): {str(result)[:300]}"
        if any(h in str(result).lower() for h in _AUTH_HINTS):
            raise SetupError(detail)
        raise AgentError(detail)
    if not isinstance(result, str):
        raise AgentError(f"claude result has no text: {stdout[:300]!r}")
    return result, meta


class ClaudeCodeDriver:
    route = "claude-code-cli"

    def __init__(self, agent: str = "claude-code", *, model: str, world_root: Path | str,
                 work_dir: Path | str, claude_bin: str = "claude", parallel_chats: int = 1,
                 process_timeout_s: float = 900, python: str | None = None, env: dict[str, str] | None = None,
                 auth: str = "subscription", system_prompt: str | None = None):
        if auth not in ("subscription", "api"):
            raise SetupError(f"auth must be 'subscription' or 'api', not {auth!r}")
        self.auth = auth  # subscription: the installed Claude Code login; api: --bare with ANTHROPIC_API_KEY
        self.system_prompt = system_prompt
        self.agent, self.model, self.claude_bin = agent, model, claude_bin
        self.world_root, self.work_dir = Path(world_root), Path(work_dir)
        self.caps = DriverCaps(new_chat_per_case=True, parallel_chats=parallel_chats, proactive=False)
        self.process_timeout_s = process_timeout_s
        self.python = python or sys.executable
        self.env = dict(os.environ if env is None else env)
        self.version = ""
        self.session_id: str | None = None
        self.mcp_path: Path | None = None
        self._turns = 0
        self._chat_dir: Path | None = None
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._log: list[str] = []

    # ---------------------------------------------------------------- helpers

    def _note(self, msg: str) -> None:
        self._log.append(f"{datetime.now(IST).isoformat()} {msg}")

    def drain_log(self) -> list[str]:
        out, self._log = self._log, []
        return out

    def _check_key(self) -> None:
        if self.auth == "subscription":
            return
        if not self.env.get("ANTHROPIC_API_KEY"):
            raise SetupError("ANTHROPIC_API_KEY is not set: `claude -p --bare` needs it (the dry run spends API "
                             "credit); export it and run again")

    def _bin(self) -> str:
        path = shutil.which(self.claude_bin, path=self.env.get("PATH"))
        if not path:
            raise SetupError(f"{self.claude_bin!r} not found on PATH; install Claude Code or set "
                             f"agents.<name>.options.claude_bin in config/live.yaml")
        return path

    def preflight(self) -> None:
        """Check the key and the binary, and read the version from `claude --version`."""
        self._check_key()
        try:
            out = subprocess.run([self._bin(), "--version"], capture_output=True, text=True, timeout=30,
                                 env=self.env)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SetupError(f"`claude --version` failed: {e}") from e
        if out.returncode != 0:
            raise SetupError(f"`claude --version` exited {out.returncode}: {out.stderr.strip()[:300]}")
        self.version = out.stdout.strip()

    def mcp_config(self, world_id: str) -> dict:
        return {"mcpServers": {"world": {
            "type": "stdio", "command": self.python,
            "args": ["-m", MCP_SERVER_MODULE, "--root", str(self.world_root), "--world", world_id]}}}

    async def _mcp_selfcheck(self, world_id: str, timeout_s: float = 60) -> None:
        """Start the world MCP server once and list its tools, so a broken world or server is a setup error,
        never something the agent is graded on (claude -p carries on silently without a failed MCP server)."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        srv = self.mcp_config(world_id)["mcpServers"]["world"]
        params = StdioServerParameters(command=srv["command"], args=srv["args"], env=self.env)

        async def _list() -> int:
            async with stdio_client(params) as (r, w), ClientSession(r, w) as sess:
                await sess.initialize()
                return len((await sess.list_tools()).tools)

        try:
            n = await asyncio.wait_for(_list(), timeout_s)
        except Exception as e:  # noqa: BLE001 - any failure here is the harness's, not the agent's
            raise SetupError(f"world MCP server for {world_id} did not start: {type(e).__name__}: {e}") from e
        if n == 0:
            raise SetupError(f"world MCP server for {world_id} exposes no tools")
        self._note(f"mcp selfcheck ok: {n} tools")

    def build_args(self, text: str) -> list[str]:
        if self.session_id is None or self.mcp_path is None:
            raise SetupError("send() before start_chat()")
        args = [self._bin(), "-p"]
        if self.auth == "api":
            args += ["--bare"]
        else:  # the user's own login, isolated: no user/local settings, hooks, plugins, skills or other MCP servers
            args += ["--setting-sources", "project", "--disable-slash-commands"]
        args += ["--tools", "", "--mcp-config", str(self.mcp_path), "--strict-mcp-config", "--allowedTools", "mcp__world"]
        if self.system_prompt:  # every turn: -p builds its prompt per invocation, also on --resume
            now = datetime.now(IST)
            args += ["--system-prompt", self.system_prompt.replace("{today}", now.strftime("%A, %d %B %Y, %H:%M IST"))]
        args += ["--session-id", self.session_id] if self._turns == 0 else ["--resume", self.session_id]
        return args + ["--output-format", "json", "--model", self.model, text]

    async def _kill(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            self._proc.kill()
            self._note(f"killed pid {self._proc.pid}")
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task, self._proc = None, None

    async def _wait(self, proc: asyncio.subprocess.Process) -> tuple[int, str, str]:
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.process_timeout_s)
        except asyncio.TimeoutError:
            proc.kill()
            raise AgentError(f"claude did not finish within {self.process_timeout_s}s") from None
        return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")

    # ---------------------------------------------------------------- Driver

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None:
        await self._kill()
        if not self.version:
            await asyncio.to_thread(self.preflight)
        self._check_key()
        self.session_id, self._turns = str(uuid.uuid4()), 0
        self._chat_dir = self.work_dir / "chats" / self.session_id
        self._chat_dir.mkdir(parents=True, exist_ok=True)
        self.mcp_path = self.work_dir / "mcp" / f"{self.session_id}.json"
        self.mcp_path.parent.mkdir(parents=True, exist_ok=True)
        self.mcp_path.write_text(json.dumps(self.mcp_config(world_id), indent=2) + "\n")
        await self._mcp_selfcheck(world_id)
        self._note(f"start_chat lane={lane_id} world={world_id} case={case_id} session={self.session_id} "
                   f"version={self.version!r}")

    async def send(self, text: str) -> None:
        if self._task is not None and not self._task.done():
            self._note("previous turn still running at send(); killing it")
            await self._kill()
        args = self.build_args(text)
        self._note("exec " + json.dumps(args[:-1] + ["<text>"], ensure_ascii=False))
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=self._chat_dir, env=self.env)
        except OSError as e:
            raise SetupError(f"could not start claude: {e}") from e
        self._turns += 1
        self._task = asyncio.create_task(self._wait(self._proc))

    async def poll(self) -> list[AgentMessage]:
        if self._task is None or not self._task.done():
            return []
        task, self._task, self._proc = self._task, None, None
        rc, out, err = task.result()  # AgentError on process timeout
        self._note(f"exit {rc} stdout={out[:2000]!r}" + (f" stderr={err[:1000]!r}" if err.strip() else ""))
        text, meta = parse_result(out, rc, err)
        return [AgentMessage(text=text, at=datetime.now(IST), meta=meta)]

    async def end_chat(self) -> None:
        await self._kill()
        self._note(f"end_chat session={self.session_id} turns={self._turns}")
        self.session_id = None
