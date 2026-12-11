"""Writes and reads run folders. All JSON is key-sorted."""

import json
from pathlib import Path
from typing import Any


def dumps(obj: Any, indent: int | None = 2) -> str:
    return json.dumps(obj, sort_keys=True, indent=indent, ensure_ascii=False, default=str)


class RunDir:
    def __init__(self, path: Path, create: bool = True):
        self.path = Path(path)
        if create:
            self.path.mkdir(parents=True, exist_ok=False)
            for name in ("calls.jsonl", "turns.jsonl", "events.jsonl"):
                (self.path / name).touch()

    def write_json(self, name: str, obj: Any) -> None:
        (self.path / name).write_text(dumps(obj) + "\n")

    def append(self, name: str, obj: Any) -> None:
        with (self.path / name).open("a") as f:
            f.write(dumps(obj, indent=None) + "\n")

    def write_text(self, name: str, text: str, mode: str = "w") -> None:
        with (self.path / name).open(mode) as f:
            f.write(text)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text()) if path.exists() else None


def read_jsonl(path: Path) -> list[dict] | None:
    if not path.exists():
        return None
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
