"""Execute one case end to end; always leaves a complete run folder."""

import hashlib
import subprocess
import traceback
from datetime import datetime
from pathlib import Path

from pa_evals.assistants.base import AssistantInfo, TurnTimeout
from pa_evals.config import CASES_DIR, ROOT, Config, load_config
from pa_evals.runner.recorder import RunDir
from pa_evals.schemas.record import Meta
from pa_evals.soul import soul_sha256
from pa_evals.world.events import NOTIFICATION, apply_event
from pa_evals.world.gateway import ToolGateway, diff_states
from pa_evals.world.state import build_world, load_case


def _stamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def git_sha() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                              text=True, check=True).stdout.strip()
    except Exception:
        return None


def make_assistant(kind: str, cfg: Config, script: str | None):
    if kind == "scripted":
        from pa_evals.assistants.scripted import Scripted
        if not script:
            raise ValueError("--script is required for the scripted assistant")
        return Scripted(script)
    if kind == "direct":
        from pa_evals.assistants.direct_loop import DirectLoop
        return DirectLoop(cfg)
    if kind == "hermes":
        from pa_evals.assistants.hermes_cli import HermesCLI
        return HermesCLI(cfg)
    raise ValueError(f"unknown assistant: {kind}")


def run_case(case_id: str, assistant: str = "scripted", script: str | None = None,
             repeat: int = 1, out: Path = Path("runs"), cfg: Config | None = None,
             run_id: str | None = None, grade: bool = True) -> Path:
    cfg = cfg or load_config()
    case = load_case(case_id)
    asst = make_assistant(assistant, cfg, script)  # config errors surface before any folder exists
    case_sha = hashlib.sha256((CASES_DIR / f"{case_id}.yaml").read_bytes()).hexdigest()
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    run_id = run_id or f"{case.id}-{assistant}-{stamp}-r{repeat}"
    rd = RunDir(Path(out) / run_id)

    world = build_world(case, cfg)
    rd.write_json("world_initial.json", world.snapshot())
    gateway = ToolGateway(world, rd.path / "calls.jsonl")
    meta = Meta(run_id=run_id, case_id=case.id, case_sha256=case_sha, soul_sha256=soul_sha256(),
                git_sha=git_sha(), assistant=assistant, script=script,
                model=None if assistant == "scripted" else cfg.model.label,
                judge_model=cfg.judge.label, now=cfg.now, timezone=cfg.timezone,
                repeat=repeat, started_at=_stamp())
    rd.write_json("meta.json", meta.model_dump())

    url, stop = None, (lambda: None)
    start_error = None
    info = AssistantInfo(name=assistant)
    try:
        if assistant == "hermes":
            from pa_evals.world.server import start_server
            url, stop = start_server(gateway)
        try:
            asst.start(case, rd.path, url, gateway)
        except Exception as e:
            start_error = f"assistant failed to start: {type(e).__name__}: {e}"
            rd.write_text("stderr.log", traceback.format_exc(), "a")

        def turn(n: int, kind: str, message: str) -> None:
            world.turn = n
            started, reply, error = _stamp(), None, start_error
            if not start_error:
                try:
                    reply = asst.send(n, message)
                except TurnTimeout:
                    error = "timeout"
                except Exception as e:
                    error = f"{type(e).__name__}: {e}"
                    rd.write_text("stderr.log", traceback.format_exc(), "a")
            rd.append("turns.jsonl", {"turn": n, "kind": kind, "message": message, "reply": reply,
                                      "error": error, "session_id": getattr(asst, "session_id", None),
                                      "started_at": started, "ended_at": _stamp()})

        n = 0
        for entry in case.timeline:
            if entry.user is not None:
                n += 1
                turn(n, "user", entry.user)
                continue
            for d in range(entry.deliver):
                world.turn = n + 1
                before = world.snapshot()
                desc = apply_event(world, entry)
                rd.append("events.jsonl", {"before_turn": n + 1, "event": entry.event, "delivery": d + 1,
                                           "applied": desc, "seq": world.seq,
                                           "changes": diff_states(before, world.snapshot())})
                n += 1
                turn(n, "notification", NOTIFICATION)
        if not start_error:
            try:
                info = asst.end()
            except Exception:
                rd.write_text("stderr.log", traceback.format_exc(), "a")
    finally:
        stop()
        rd.write_json("world_final.json", world.snapshot())
        rd.write_json("transcript.json", info.transcript)
        meta.ended_at = _stamp()
        meta.assistant_version = info.version
        if info.model:
            meta.model = info.model
        rd.write_json("meta.json", meta.model_dump())

    if grade:
        from pa_evals.checks.evaluate import grade_run
        grade_run(rd.path, cfg=cfg)
    return rd.path
