"""Load KEY=VALUE secrets from a private file outside the repo into the environment.

Default file: ~/.config/pa-evals/.env (override with PA_EVALS_ENV). Existing environment variables win.
Values are never printed; `names()` reports only which keys are set."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT = Path.home() / ".config" / "pa-evals" / ".env"


def env_file() -> Path:
    return Path(os.environ.get("PA_EVALS_ENV", DEFAULT))


def load(path: Path | None = None) -> list[str]:
    """Set every KEY=VALUE from the file that is not already set. Returns the names it set."""
    p = Path(path or env_file())
    if not p.is_file():
        return []
    loaded = []
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip().removeprefix("export ").strip(), val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val
            loaded.append(key)
    return loaded
