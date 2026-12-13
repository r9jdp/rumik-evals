"""Snapshot the agents' real mailboxes and calendars around an Ira failure suite run, to catch side effects.

    uv run python tools/ira_failures/world_snap.py before <out_dir> [--config ~/.config/pa-evals/live.ira-failures.yaml]
    uv run python tools/ira_failures/world_snap.py after  <out_dir> [--config ...]

Text cases on serial agents skip the world export, so a real send or calendar change during the suite would go
unseen. `before` writes <out_dir>/<agent>.before.json for every serial agent's pinned world; `after` writes the
.after.json and prints, per agent, whether the agent changed its world (pa_evals.live.runner.orchestrator
.agent_changed: new sent mail, deletions, new or edited events, shares) with the new sent subjects and events.
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from pa_evals.live import secrets  # noqa: E402
from pa_evals.live.runner.orchestrator import agent_changed, load_live_config, make_backend  # noqa: E402
from pa_evals.live.schema import Snapshot  # noqa: E402


def main(argv: list[str]) -> None:
    phase, out = argv[0], Path(argv[1])
    cfg_path = Path(argv[argv.index("--config") + 1]).expanduser() if "--config" in argv else \
        Path("~/.config/pa-evals/live.ira-failures.yaml").expanduser()
    secrets.load()  # Workspace settings from ~/.config/pa-evals/.env, as the CLI does
    cfg = load_live_config(cfg_path)
    backend = make_backend(cfg, ROOT / cfg.work_root / "irf-snap")
    out.mkdir(parents=True, exist_ok=True)
    skip = set(argv[argv.index("--skip") + 1].split(",")) if "--skip" in argv else {"hark"}
    for agent, a in cfg.agents.items():
        if not a.serial or agent in skip:
            continue
        snap = backend.export(a.world)
        (out / f"{agent}.{phase}.json").write_text(snap.model_dump_json(indent=1))
        if phase == "after":
            before = Snapshot.model_validate_json((out / f"{agent}.before.json").read_text())
            changed = agent_changed(before, snap)
            old = {x.id for x in before.mail}
            new_sent = [m.subject for m in snap.mail if m.folder == "sent" and m.id not in old]
            new_ev = [e.title for e in snap.events if e.id not in {x.id for x in before.events}]
            print(f"{agent} ({a.world}): {'CHANGED' if changed else 'unchanged'}; new sent {new_sent}; new events {new_ev}")
        else:
            sent = sum(m.folder == "sent" for m in snap.mail)
            print(f"{agent} ({a.world}): {sent} sent, {len(snap.events)} events at {datetime.now():%H:%M}")


if __name__ == "__main__":
    main(sys.argv[1:])
