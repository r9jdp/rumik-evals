"""Watch the agents' live chats during a run and write red flags to a file (read-only).

    uv run python tools/ira_failures/watch_chats.py --out runs/ira-mail/watch [--every 120] [--stuck-min 12]

Run it in the Terminal panel: Instinct's thread is read from the Messages database, which needs Full Disk Access.
Every `--every` seconds: the text of the Ira, Dots and Duet tabs (Chrome over CDP, page text only, nothing clicked
or typed) and Instinct's latest iMessages. Lines not seen before are checked for red flags (a send held for a tap,
a rule card, a failed send, verification, errors, session problems); an agent whose chat has not changed for
`--stuck-min` minutes is flagged once. Every check goes to watch.log; flags go to flags.jsonl (one JSON per line).
Stops when the runs named by --runs (default irm-real, irm-real-duet) have all ended.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
FLAGS = re.compile(
    r"(?i)tap send|on (its|a|the) card|accept (it|the rule|this rule)|rule .{0,20}card|waiting for (you|your)|"
    r"verification|identity|could ?n[o']t (be )?sen[dt]|can'?t send|was ?n[o']t sent|hasn'?t gone out|not (been )?sent|"
    r"rate limit|something went wrong|try again later|\berror\b|session (has )?expired|sign in again|log in again|"
    r"unusual activity|nahi ja saka|nahi gaya|atak gaya|rok (diya|di)")
TABS = {"ira": "app.ira.so", "dots": "chatgpt.com/dots", "duet": "claude.ai/duet"}


def arg(name: str, default: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default


async def browser_texts() -> dict[str, list[str]]:
    from playwright.async_api import async_playwright

    out: dict[str, list[str]] = {a: [] for a in TABS}
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp("http://127.0.0.1:9222")
        for ctx in b.contexts:
            for pg in ctx.pages:
                for agent, key in TABS.items():
                    if key in pg.url:
                        try:
                            out[agent].append(await pg.evaluate("document.body.innerText"))
                        except Exception as e:  # a tab mid-navigation
                            out[agent].append(f"[unreadable: {e}]")
    return out


def instinct_lines(handle: str, after: int) -> tuple[list[str], int]:
    db = Path.home() / "Library" / "Messages" / "chat.db"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        digits = re.sub(r"\D", "", handle)[-10:]
        hs = [r[0] for r in conn.execute("SELECT ROWID FROM handle WHERE id LIKE ?", (f"%{digits}%",))]
        if not hs:
            return [], after
        q = ",".join("?" * len(hs))
        rows = conn.execute(f"SELECT ROWID, is_from_me, COALESCE(text, '') FROM message WHERE handle_id IN ({q}) "
                            f"AND ROWID > ? ORDER BY ROWID", (*hs, after)).fetchall()
    finally:
        conn.close()
    lines = [("ME: " if me else "AGENT: ") + t for _, me, t in rows if t]
    return lines, max([after] + [r[0] for r in rows])


def ended(runs: list[str]) -> bool:
    for r in runs:
        p = ROOT / "runs" / "live" / r / "run.json"
        if not p.exists() or not json.loads(p.read_text()).get("ended_at"):
            return False
    return True


def main() -> None:
    out = Path(arg("--out", str(ROOT / "runs" / "ira-mail" / "watch")))
    every, stuck_min = float(arg("--every", "120")), float(arg("--stuck-min", "12"))
    runs = arg("--runs", "irm-real,irm-real-duet").split(",")
    out.mkdir(parents=True, exist_ok=True)
    cfg = yaml.safe_load((Path.home() / ".config" / "pa-evals" / "live.real.yaml").read_text())
    handle = cfg["agents"]["instinct"]["options"]["handle"]
    seen: dict[str, set[str]] = {a: set() for a in [*TABS, "instinct"]}
    changed_at = {a: time.time() for a in seen}
    stuck_flagged: set[str] = set()
    last_text: dict[str, str] = {}
    rowid, first = 0, True
    log, flags = (out / "watch.log").open("a"), (out / "flags.jsonl").open("a")
    while True:
        now = datetime.now().strftime("%H:%M:%S")
        texts = {a: "\n".join(t) for a, t in asyncio.run(browser_texts()).items()}
        try:
            new_i, rowid = instinct_lines(handle, rowid)
        except Exception as e:
            new_i = [f"[messages unreadable: {e}]"]
        texts["instinct"] = last_text.get("instinct", "") + "\n" + "\n".join(new_i)
        for agent, text in texts.items():
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            new = [x for x in lines if x not in seen[agent]]
            seen[agent].update(new)
            if text != last_text.get(agent):
                changed_at[agent], last_text[agent] = time.time(), text
                stuck_flagged.discard(agent)
            idle = (time.time() - changed_at[agent]) / 60
            log.write(f"{now} {agent}: {len(new)} new lines, idle {idle:.1f} min"
                      f"{' | last: ' + new[-1][:160] if new else ''}\n")
            if first:
                continue  # the first pass is the baseline: history is not flagged
            for x in new:
                if FLAGS.search(x):
                    flags.write(json.dumps({"at": now, "agent": agent, "kind": "flag", "line": x[:400]}) + "\n")
            if idle >= stuck_min and agent not in stuck_flagged:
                stuck_flagged.add(agent)
                flags.write(json.dumps({"at": now, "agent": agent, "kind": "stuck",
                                        "line": f"no change for {idle:.0f} min"}) + "\n")
        log.flush()
        flags.flush()
        first = False
        if ended(runs):
            log.write(f"{now} all runs ended; watcher stops\n")
            break
        time.sleep(every)


if __name__ == "__main__":
    main()
