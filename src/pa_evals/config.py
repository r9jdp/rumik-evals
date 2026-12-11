"""Suite configuration (config/default.yaml) and repository paths."""

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict

ROOT = Path(os.environ.get("PA_EVALS_ROOT", Path(__file__).resolve().parents[2]))
CASES_DIR = ROOT / "cases"
CONFIG_DIR = ROOT / "config"
FIXTURES_DIR = ROOT / "fixtures"
LABELS_DIR = ROOT / "labels"


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str | None = None
    name: str | None = None
    base_url: str | None = None
    temperature: float | None = None
    api_key_env: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self.provider and self.name)

    @property
    def litellm_model(self) -> str:
        if not self.configured:
            raise RuntimeError(
                "model not configured: set provider and name in config/default.yaml"
            )
        return f"{self.provider}/{self.name}"

    @property
    def label(self) -> str | None:
        return f"{self.provider}/{self.name}" if self.configured else None


class HermesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bin: str = "hermes"
    max_turns: int = 20
    home: str = "runs/.hermes_home"  # reused across runs; its state is wiped before each run


class RepeatsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cases: list[str] = []
    n: int = 5


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    now: str
    timezone: str
    turn_timeout_s: int = 300
    model: ModelConfig = ModelConfig()
    judge: ModelConfig = ModelConfig(temperature=0)
    hermes: HermesConfig = HermesConfig()
    repeats: RepeatsConfig = RepeatsConfig()


def load_config(path: Path | None = None) -> Config:
    path = path or Path(os.environ.get("PA_EVALS_CONFIG", CONFIG_DIR / "default.yaml"))
    return Config.model_validate(yaml.safe_load(path.read_text()))


def _plain(v):
    """YAML turns unquoted timestamps into datetime/date objects; keep them as ISO strings."""
    from datetime import date, datetime

    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, datetime):
        return v.isoformat(timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    return v


def load_yaml(path: Path):
    return _plain(yaml.safe_load(Path(path).read_text()))
