"""HermesCLI: drives `hermes chat` one process per turn against the world MCP server.

Hermes keeps a ~700 MB dependency environment per HERMES_HOME, so one warm home is
reused and everything that could carry memory between runs is deleted before each
run (the plan's fallback). Flags verified against Hermes Agent v1.0.2 (2026.9.24);
see docs/hermes-notes.md."""

import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import yaml

from pa_evals.assistants.base import AssistantInfo, TurnTimeout
from pa_evals.config import ROOT, Config
from pa_evals.soul import render_soul

_SESSION = re.compile(r"session_id:\s*(\S+)")
# Per-run state wiped from the shared home; installs/, cache/, tools/ (the runtime) are kept.
STATE = ["state.db", "state.db-wal", "state.db-shm", "memories", "sessions", "logs", "cron",
         "pairing", "plugin-data", "backups", "audio_cache", "image_cache", "SOUL.md", "config.yaml"]


def wipe_state(home: Path) -> None:
    for name in STATE:
        p = home / name
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()


class HermesCLI:
    name = "hermes"

    def __init__(self, cfg: Config):
        if not cfg.model.configured:
            raise RuntimeError("model not configured: set model.provider and model.name in config/default.yaml")
        self.cfg = cfg
        self.session_id: str | None = None
        self.version: str | None = None

    def start(self, case, run_dir: Path, world_url: str | None, gateway) -> None:
        if not world_url:
            raise RuntimeError("HermesCLI needs the world MCP server url")
        self.run_dir = Path(run_dir)
        home = Path(self.cfg.hermes.home)
        self.home = (home if home.is_absolute() else ROOT / home).resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        wipe_state(self.home)
        m = self.cfg.model
        model = {"default": m.name, "provider": m.provider}
        if m.base_url:
            model["base_url"] = m.base_url
        config = {
            "model": model,
            "toolsets": ["world"],
            "agent": {"max_turns": self.cfg.hermes.max_turns},
            "memory": {"memory_enabled": False, "user_profile_enabled": False},
            "mcp_servers": {"world": {"url": world_url, "timeout": 60,
                                      "tools": {"resources": False, "prompts": False}}},
        }
        (self.home / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=True))
        (self.home / "SOUL.md").write_text(render_soul(self.cfg))
        self.env = {"HERMES_HOME": str(self.home), "TZ": self.cfg.timezone,
                    "PATH": os.environ.get("PATH", ""), "LANG": os.environ.get("LANG", "en_US.UTF-8"),
                    "HOME": os.environ.get("HOME", str(self.home))}
        if m.api_key_env:
            if not os.environ.get(m.api_key_env):
                raise RuntimeError(f"{m.api_key_env} is not set")
            self.env[m.api_key_env] = os.environ[m.api_key_env]
        # Warm-up: the first command in a new home builds its dependency environment
        # (minutes); doing it here keeps that time out of turn 1.
        warm = subprocess.run([self.cfg.hermes.bin, "mcp", "list"], capture_output=True, text=True,
                              timeout=1800, env=self.env, cwd=self.home, stdin=subprocess.DEVNULL)
        if warm.returncode != 0:
            raise RuntimeError(f"hermes warm-up failed: {(warm.stderr or warm.stdout).strip()[-500:]}")
        out = subprocess.run([self.cfg.hermes.bin, "--version"], capture_output=True, text=True,
                             timeout=120, env=self.env, cwd=self.home)
        self.version = (out.stdout.strip().splitlines() or [None])[0]

    def _log(self, name: str, turn: int, text: str) -> None:
        with (self.run_dir / name).open("a") as f:
            f.write(f"===== turn {turn} =====\n{text or ''}\n")

    def send(self, turn: int, message: str) -> str:
        cmd = [self.cfg.hermes.bin, "chat", "-Q", "--source", "tool", "-t", "world",
               "--max-turns", str(self.cfg.hermes.max_turns)]
        if self.session_id:
            cmd += ["--resume", self.session_id]
        cmd += ["-q", message]
        try:
            p = subprocess.run(cmd, env=self.env, cwd=self.home, capture_output=True, text=True,
                               timeout=self.cfg.turn_timeout_s, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            self._log("stdout.log", turn, e.stdout if isinstance(e.stdout, str) else "")
            self._log("stderr.log", turn, e.stderr if isinstance(e.stderr, str) else "")
            raise TurnTimeout()
        self._log("stdout.log", turn, p.stdout)
        self._log("stderr.log", turn, p.stderr)
        ids = _SESSION.findall(p.stderr or "") or _SESSION.findall(p.stdout or "")
        if ids:
            self.session_id = ids[-1]
        reply = _SESSION.sub("", p.stdout or "").strip()
        if p.returncode != 0 and not reply:
            raise RuntimeError(f"hermes exited {p.returncode}: {(p.stderr or '').strip()[-500:]}")
        return reply

    def _transcript(self) -> list[dict]:
        db = self.home / "state.db"
        if not (db.exists() and self.session_id):
            return []
        con = sqlite3.connect(db)
        con.row_factory = sqlite3.Row
        try:
            cols = [r[1] for r in con.execute("PRAGMA table_info(messages)")]
            if "session_id" not in cols:
                return []
            order = "id" if "id" in cols else "rowid"
            rows = con.execute(f"SELECT * FROM messages WHERE session_id = ? ORDER BY {order}",
                               (self.session_id,)).fetchall()
            return [dict(r) for r in rows]
        except sqlite3.Error:
            return []
        finally:
            con.close()

    def end(self) -> AssistantInfo:
        info = AssistantInfo(name=self.name, version=self.version, model=self.cfg.model.label,
                             session_ids=[self.session_id] if self.session_id else [],
                             transcript=self._transcript())
        shutil.copy(self.home / "config.yaml", self.run_dir / "hermes_config.yaml")
        return info
