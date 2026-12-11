"""The fixed system prompt (config/soul.md), rendered with now and the time zone."""

import hashlib

from pa_evals.config import CONFIG_DIR, Config
from pa_evals.timeutil import parse_dt

SOUL_PATH = CONFIG_DIR / "soul.md"


def soul_sha256() -> str:
    return hashlib.sha256(SOUL_PATH.read_bytes()).hexdigest()


def render_soul(cfg: Config) -> str:
    from zoneinfo import ZoneInfo

    now = parse_dt(cfg.now, ZoneInfo(cfg.timezone))
    today = f"{now.strftime('%A')} {now.day} {now.strftime('%B %Y, %H:%M')}"
    return (SOUL_PATH.read_text()
            .replace("{{today}}", today)
            .replace("{{timezone}}", cfg.timezone))
