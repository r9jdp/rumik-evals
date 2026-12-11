"""IMessageDriver: text an agent (Instinct) from this Mac's Messages app and read its replies from chat.db.

Setup checklist (once per Mac, before the first run):
1. Messages is signed in to the test persona's Apple ID (Messages > Settings > iMessage). For `service: SMS`,
   enable this Mac on the persona's iPhone under Settings > Apps > Messages > Text Message Forwarding.
2. Full Disk Access for the app the harness runs in (Terminal, iTerm, VS Code, the Claude app, ...):
   System Settings > Privacy & Security > Full Disk Access > turn it on (add it with + if missing), then quit
   and reopen that app. Headless runs (launchd, cron, ssh) need the Python binary itself added instead.
   Without it chat.db cannot be read, and the SetupError names the app this process belongs to.
3. Automation permission for Messages: the first preflight or send asks "<app> wants to control Messages";
   click Allow. If it was denied: System Settings > Privacy & Security > Automation > <app> > Messages.
4. Add the handle once by hand: in Messages, start a conversation with the agent's number or email and send
   one message, so the participant exists on that account and the agent has onboarded the persona.

Config (`agents.<name>.options`): `handle` (required), `service` (iMessage | SMS), `chat_db` (default
~/Library/Messages/chat.db), `case_separator` (text sent at start_chat), `separator_wait_s`.

**Send.** `osascript` runs a fixed AppleScript: the participant with the handle, on the first Messages account
of that service type. The text is an argv item read by `on run argv` and is never part of the script source,
so quotes, newlines and anything script-like are sent verbatim.

**Read.** Each poll opens chat.db read-only (SQLite URI `mode=ro`). If it is locked, the driver reads a copy of
the db and its WAL in the work dir instead. A poll selects messages that are not from me, come from the handle
on any service, have a ROWID above the last seen and are dated after start_chat. It leaves out group chats, tapbacks and reactions (`associated_message_type != 0`) and non-text items
(`item_type != 0`). The body is `text`, or else the NSString inside `attributedBody` (a typedstream, the only
copy on recent macOS). A row with no body yet is retried for `empty_retry_s`, then reported as a placeholder.
Apple epoch nanoseconds become aware IST datetimes.

**One thread.** Every case shares the one Messages thread with the agent, so caps are `proactive=True`,
`new_chat_per_case=False` and `parallel_chats=1`. A second chat on the same handle while one is open is a
SetupError. The runner starts one driver per lane worker of each lane kind, so give this agent one physical
lane in total (one kind with 1, the others 0) and run the other kinds in separate invocations. With `case_separator` set, start_chat sends it, waits
`separator_wait_s` and discards whatever the agent says in that window, so a reply to the separator never
lands in a case. Our own message failing to deliver (chat.db `error != 0`) is a SetupError, never an agent
timeout.
"""

from __future__ import annotations

import asyncio
import os
import platform
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Awaitable, Callable
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pa_evals.live.contracts import AgentMessage, DriverCaps
from pa_evals.live.drivers import SetupError
from pa_evals.live.tokens import IST

APPLE_EPOCH = datetime(2001, 1, 1, tzinfo=timezone.utc)
DEFAULT_CHAT_DB = "~/Library/Messages/chat.db"
SERVICES = {"imessage": "iMessage", "sms": "SMS"}
GROUP_CHAT_STYLE = 43  # chat.style: 43 group, 45 one-to-one
OBJECT_REPLACEMENT = "￼"  # stands in for an attachment inside the message text

_SERVICE_LINES = ('if theService is "SMS" then',
                  "set theAccount to first account whose service type = SMS",
                  "else",
                  "set theAccount to first account whose service type = iMessage",
                  "end if")
SEND_SCRIPT = ("on run argv",
               "set theHandle to item 1 of argv",
               "set theService to item 2 of argv",
               "set theText to item 3 of argv",
               'tell application "Messages"',
               *_SERVICE_LINES,
               "set theParticipant to participant theHandle of theAccount",
               "send theText to theParticipant",
               "end tell",
               "end run")
CHECK_SCRIPT = ("on run argv",
                "set theService to item 1 of argv",
                'tell application "Messages"',
                *_SERVICE_LINES,
                'return (enabled of theAccount as text) & " " & (description of theAccount)',
                "end tell",
                "end run")

Runner = Callable[[list[str], float], tuple[int, str, str]]

# ---------------------------------------------------------------- pure helpers


def apple_time_to_ist(value: int | float | None) -> datetime | None:
    """chat.db `date` (nanoseconds since 2001-01-01 UTC; seconds before macOS 10.13) -> aware IST datetime."""
    if value is None or value == 0:
        return None
    v = int(value)
    delta = timedelta(microseconds=v // 1000) if abs(v) > 10**11 else timedelta(seconds=v)
    return (APPLE_EPOCH + delta).astimezone(IST)


def ist_to_apple_ns(dt: datetime) -> int:
    """Aware datetime -> chat.db nanoseconds since 2001-01-01 UTC."""
    d = dt - APPLE_EPOCH
    return (d.days * 86400 + d.seconds) * 10**9 + d.microseconds * 1000


def normalize_handle(handle: str) -> str:
    """An email is lowercased; a phone number loses spaces, dashes, dots and brackets (chat.db keeps E.164)."""
    h = handle.strip()
    if h.lower().startswith(("tel:", "sms:", "mailto:", "imessage:")):
        h = h.split(":", 1)[1]
    if "@" in h:
        return h.lower()
    return re.sub(r"[\s\-(). ]", "", h)


def _handle_candidates(handle: str) -> set[str]:
    n = normalize_handle(handle)
    out = {n}
    if n.isdigit():
        out.add("+" + n)
    elif n.startswith("+") and n[1:].isdigit():
        out.add(n[1:])
    return out


def build_send_argv(handle: str, service: str, text: str, osascript: str = "osascript") -> list[str]:
    """osascript argv: the fixed script as -e lines, then handle, service and the text as argv items."""
    argv = [osascript]
    for line in SEND_SCRIPT:
        argv += ["-e", line]
    return argv + [handle, service, text.replace("\x00", "")]


def build_check_argv(service: str, osascript: str = "osascript") -> list[str]:
    argv = [osascript]
    for line in CHECK_SCRIPT:
        argv += ["-e", line]
    return argv + [service]


def run_subprocess(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    p = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, timeout=timeout_s)
    return p.returncode, p.stdout, p.stderr


_APP_BY_BUNDLE = {
    "com.apple.Terminal": "Terminal", "com.googlecode.iterm2": "iTerm", "com.microsoft.VSCode": "Visual Studio Code",
    "com.todesktop.230313mzl4w4u92": "Cursor", "dev.warp.Warp-Stable": "Warp", "com.mitchellh.ghostty": "Ghostty",
    "net.kovidgoyal.kitty": "kitty", "org.alacritty": "Alacritty", "com.github.wez.wezterm": "WezTerm",
    "com.anthropic.claudefordesktop": "Claude", "com.jetbrains.pycharm": "PyCharm",
    "com.jetbrains.pycharm.ce": "PyCharm CE", "dev.zed.Zed": "Zed",
}
_APP_BY_TERM = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code",
                "WarpTerminal": "Warp", "ghostty": "Ghostty", "WezTerm": "WezTerm", "kitty": "kitty"}


def responsible_app(env: dict[str, str] | None = None) -> str:
    """The app macOS privacy settings attribute this process to (the terminal or IDE that launched it)."""
    env = dict(os.environ if env is None else env)
    bundle = env.get("__CFBundleIdentifier", "")
    if bundle in _APP_BY_BUNDLE:
        return _APP_BY_BUNDLE[bundle]
    term = env.get("TERM_PROGRAM", "")
    if term in _APP_BY_TERM:
        return _APP_BY_TERM[term]
    if bundle:
        return f"the app with bundle id {bundle}"
    return "the terminal app that runs the harness"


def full_disk_access_error(path: Path, env: dict[str, str] | None = None) -> SetupError:
    app = responsible_app(env)
    py = os.path.realpath(sys.executable)
    return SetupError(
        f"cannot read {path}: Full Disk Access is missing. Open System Settings > Privacy & Security > Full Disk "
        f"Access, turn on {app} (add it with + if it is not listed), then quit and reopen {app} and run again. "
        f"If the harness runs without a terminal (launchd, cron, ssh), add the Python binary instead: {py}")


# ---------------------------------------------------------------- attributedBody


def _typedstream_len(b: bytes, i: int) -> tuple[int, int] | None:
    """A typedstream unsigned integer at b[i]: one byte below 0x80, 0x81 + int16 LE, 0x82 + int32 LE."""
    if i >= len(b):
        return None
    tag = b[i]
    if tag == 0x81:
        return (int.from_bytes(b[i + 1:i + 3], "little"), i + 3) if i + 3 <= len(b) else None
    if tag == 0x82:
        return (int.from_bytes(b[i + 1:i + 5], "little"), i + 5) if i + 5 <= len(b) else None
    return (tag, i + 1) if tag < 0x80 else None


def _from_typedstream(b: bytes) -> str | None:
    """The first NSString in an NSArchiver typedstream: after the class name (NSString, or NSMutableString
    followed by its superclass NSString) comes the new type string "+" (84 01 2b), the UTF-8 byte length,
    then the bytes."""
    starts = [i for i in (b.find(b"NSString"), b.find(b"NSMutableString")) if i >= 0]
    if not starts:
        return None
    start = min(starts)
    mark = b.find(b"\x84\x01+", start, start + 64)
    if mark >= 0:
        got = _typedstream_len(b, mark + 3)
        if got is not None:
            n, j = got
            if 0 < n and j + n <= len(b):
                try:
                    return b[j:j + n].decode("utf-8")
                except UnicodeDecodeError:
                    pass
    # Fallback: the longest UTF-8 run between the class name and the end of the string object (0x86).
    end = b.find(b"\x86", start)
    chunk = b[(mark + 3 if mark >= 0 else start):(end if end > 0 else len(b))]
    text = chunk.decode("utf-8", errors="ignore")
    runs = re.findall(r"[^\x00-\x08\x0b-\x1f\x7f-\x9f]{2,}", text)
    runs = [r for r in runs if r not in ("NSString", "NSMutableString", "NSObject")]
    return max(runs, key=len) if runs else None


def _from_keyed_archive(b: bytes) -> str | None:
    """An NSKeyedArchiver bplist: root object -> NSString -> NS.string (or any NS.string as a last resort)."""
    try:
        top = plistlib.loads(b)
    except Exception:  # noqa: BLE001 - any parse failure means "not this format"
        return None
    objs = top.get("$objects") if isinstance(top, dict) else None
    if not isinstance(objs, list):
        return None

    def deref(x: Any) -> Any:
        return objs[x.data] if isinstance(x, plistlib.UID) and x.data < len(objs) else x

    def as_text(x: Any) -> str | None:
        x = deref(x)
        if isinstance(x, str) and x != "$null":
            return x
        if isinstance(x, dict) and "NS.string" in x:
            return as_text(x["NS.string"])
        return None

    root = deref((top.get("$top") or {}).get("root"))
    if isinstance(root, dict) and "NSString" in root and (t := as_text(root["NSString"])):
        return t
    for o in objs:
        if isinstance(o, dict) and "NS.string" in o and (t := as_text(o["NS.string"])):
            return t
    return None


def extract_attributed_text(blob: bytes | None) -> str | None:
    """The message text inside chat.db `attributedBody`, or None if none can be found."""
    if not blob:
        return None
    b = bytes(blob)
    if b.startswith(b"bplist"):
        return _from_keyed_archive(b)
    return _from_typedstream(b)


def message_body(text: str | None, attributed: bytes | None) -> str:
    body = text if text and text.strip(OBJECT_REPLACEMENT + " \n") else (extract_attributed_text(attributed) or "")
    return body.replace(OBJECT_REPLACEMENT, "").strip()


# ---------------------------------------------------------------- the driver

_ACTIVE: dict[str, "IMessageDriver"] = {}  # normalized handle -> the driver whose chat holds that thread


class IMessageDriver:
    def __init__(self, agent: str = "instinct", *, handle: str = "", work_dir: Path | str, service: str = "iMessage",
                 chat_db: str | Path = DEFAULT_CHAT_DB, case_separator: str | None = None,
                 separator_wait_s: float = 10.0, empty_retry_s: float = 30.0, osascript: str = "osascript",
                 osascript_timeout_s: float = 60.0, busy_timeout_s: float = 2.0, runner: Runner | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None,
                 now: Callable[[], datetime] | None = None, env: dict[str, str] | None = None):
        if not isinstance(handle, str) or not handle.strip():
            raise SetupError("options.handle is required: the phone number (E.164, e.g. +91...) or email we text")
        self.handle = normalize_handle(handle)
        if not self.handle or self.handle.startswith("-"):
            raise SetupError(f"options.handle {handle!r} is not a phone number or email")
        svc = SERVICES.get(str(service).strip().lower())
        if svc is None:
            raise SetupError(f"options.service must be iMessage or SMS, not {service!r}")
        self.agent, self.service = agent, svc
        self.route = f"messages-app:{svc.lower()}"
        self.version = ""
        self.caps = DriverCaps(new_chat_per_case=False, parallel_chats=1, proactive=True)
        self.chat_db = Path(os.path.expanduser(str(chat_db)))
        self.work_dir = Path(work_dir)
        self.case_separator = case_separator or None
        self.separator_wait_s, self.empty_retry_s = float(separator_wait_s), float(empty_retry_s)
        self.osascript, self.osascript_timeout_s = osascript, float(osascript_timeout_s)
        self.busy_timeout_s = float(busy_timeout_s)
        self.runner: Runner = runner or run_subprocess
        self._sleep = sleep or asyncio.sleep
        self._now = now or (lambda: datetime.now(IST))
        self.env = dict(os.environ if env is None else env)
        self._candidates = _handle_candidates(self.handle)
        self._start: datetime | None = None
        self._start_ns = 0
        self._last_rowid = 0
        self._err_rowid = 0
        self._retry: dict[int, datetime] = {}  # empty rows held back: ROWID -> first seen
        self._chat = ""
        self._copy_noted = False
        self._log: list[str] = []

    # ---------------------------------------------------------------- log

    def _note(self, msg: str) -> None:
        self._log.append(f"{datetime.now(IST).isoformat()} {msg}")

    def drain_log(self) -> list[str]:
        out, self._log = self._log, []
        return out

    # ---------------------------------------------------------------- osascript

    def _osascript(self, argv: list[str], what: str) -> str:
        try:
            rc, out, err = self.runner(argv, self.osascript_timeout_s)
        except FileNotFoundError:
            raise SetupError(f"{self.osascript!r} not found: the iMessage driver runs only on macOS") from None
        except subprocess.TimeoutExpired:
            raise SetupError(f"osascript timed out after {self.osascript_timeout_s:.0f}s while {what}: is Messages "
                             f"stuck on a dialog or sign-in prompt?") from None
        except OSError as e:
            raise SetupError(f"could not run osascript while {what}: {e}") from e
        if rc != 0:
            raise SetupError(f"osascript failed while {what} (exit {rc}): {err.strip()[:600]}{self._hint(err)}")
        return out

    def _hint(self, err: str) -> str:
        e = err.lower().replace("’", "'")
        app = responsible_app(self.env)
        if "-1743" in e or "not authori" in e or "not allowed to send apple events" in e:
            return (f". Allow {app} to control Messages: System Settings > Privacy & Security > Automation > {app} "
                    f"> Messages")
        if "participant" in e or "buddy" in e:
            return (f". Messages does not know {self.handle} on its {self.service} account: open Messages, start a "
                    f"conversation with it and send one message by hand")
        if "account" in e:
            return (f". Messages has no usable {self.service} account: sign in to iMessage in Messages > Settings"
                    + (", and turn on Text Message Forwarding for this Mac on the iPhone" if self.service == "SMS"
                       else ""))
        return ""

    # ---------------------------------------------------------------- chat.db

    def _probe_access(self) -> None:
        try:
            with open(self.chat_db, "rb") as f:
                f.read(16)
        except PermissionError:
            raise full_disk_access_error(self.chat_db, self.env) from None
        except FileNotFoundError:
            raise SetupError(f"{self.chat_db} does not exist: is Messages signed in on this Mac? (or set "
                             f"options.chat_db)") from None
        except OSError as e:
            raise SetupError(f"cannot read {self.chat_db}: {e}") from e

    def _with_db(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Run fn on a read-only connection; if the db is locked or unreadable in place, on a fresh copy."""
        self._probe_access()
        try:
            with closing(sqlite3.connect(self.chat_db.resolve().as_uri() + "?mode=ro", uri=True,
                                         timeout=self.busy_timeout_s)) as conn:
                return fn(conn)
        except sqlite3.DatabaseError as e:
            if not self._copy_noted:
                self._note(f"read-only read of chat.db failed ({e}); reading a copy instead")
                self._copy_noted = True
            return self._with_copy(fn)

    def _with_copy(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        d = self.work_dir / "chatdb-copy"
        dst = d / "chat.db"
        try:
            d.mkdir(parents=True, exist_ok=True)
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{dst}{suffix}").unlink(missing_ok=True)
            shutil.copyfile(self.chat_db, dst)
            wal = Path(f"{self.chat_db}-wal")
            if wal.exists():  # no -shm: SQLite rebuilds the WAL index from the copied WAL on open
                shutil.copyfile(wal, f"{dst}-wal")
        except PermissionError:
            raise full_disk_access_error(self.chat_db, self.env) from None
        except OSError as e:
            raise SetupError(f"could not copy {self.chat_db} to {d}: {e}") from e
        try:
            with closing(sqlite3.connect(dst, timeout=self.busy_timeout_s)) as conn:
                return fn(conn)
        except sqlite3.DatabaseError as e:
            raise SetupError(f"cannot read {self.chat_db} (also from a copy): {e}") from e

    def _handle_rowids(self, conn: sqlite3.Connection) -> list[int]:
        """Every handle row (one per service: iMessage, SMS, RCS) whose id is our handle."""
        rows = conn.execute("SELECT ROWID, id FROM handle").fetchall()
        return [r[0] for r in rows if r[1] and normalize_handle(r[1]) in self._candidates]

    @staticmethod
    def _max_rowid(conn: sqlite3.Connection) -> int:
        return int(conn.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()[0])

    def _fetch(self, conn: sqlite3.Connection) -> list[AgentMessage]:
        ids = self._handle_rowids(conn)
        if not ids:
            return []
        cols = {r[1] for r in conn.execute("PRAGMA table_info(message)")}

        def col(name: str, default: str = "NULL") -> str:
            return f"m.{name}" if name in cols else default

        hq = ",".join("?" * len(ids))
        if "error" in cols:
            bad = conn.execute(
                f"SELECT m.ROWID, m.error FROM message m WHERE m.is_from_me = 1 AND m.handle_id IN ({hq}) "
                f"AND m.ROWID > ? AND {col('date', '0')} > ? AND COALESCE(m.error, 0) != 0 ORDER BY m.ROWID",
                [*ids, self._err_rowid, self._start_ns]).fetchall()
            if bad:
                self._err_rowid = max(r[0] for r in bad)
                raise SetupError(f"Messages could not deliver our message to {self.handle} over {self.service} "
                                 f"(chat.db message {bad[0][0]} error {bad[0][1]}): check the sign-in, the handle "
                                 f"and, for SMS, Text Message Forwarding")
        retry = sorted(self._retry)
        rq = ",".join("?" * len(retry)) or "NULL"
        rows = conn.execute(
            f"SELECT m.ROWID, m.guid, {col('text')}, {col('attributedBody')}, {col('date', '0')}, "
            f"{col('service')}, {col('cache_has_attachments', '0')} "
            f"FROM message m "
            f"WHERE m.is_from_me = 0 AND m.handle_id IN ({hq}) "
            f"AND (m.ROWID > ? OR m.ROWID IN ({rq})) "
            f"AND {col('date', '0')} > ? "
            f"AND COALESCE({col('associated_message_type', '0')}, 0) = 0 "
            f"AND COALESCE({col('item_type', '0')}, 0) = 0 "
            f"AND NOT EXISTS (SELECT 1 FROM chat_message_join j JOIN chat c ON c.ROWID = j.chat_id "
            f"WHERE j.message_id = m.ROWID AND c.style = {GROUP_CHAT_STYLE}) "
            f"ORDER BY m.ROWID",
            [*ids, self._last_rowid, *retry, self._start_ns]).fetchall()
        now = self._now()
        out: list[AgentMessage] = []
        for rowid, guid, text, attributed, date, service, has_att in rows:
            self._last_rowid = max(self._last_rowid, rowid)
            body = message_body(text, attributed)
            meta: dict[str, Any] = {"rowid": rowid, "guid": guid, "service": service}
            if has_att:
                meta["attachments"] = True
            if not body:
                if has_att:
                    body, meta["placeholder"] = "[attachment]", True
                else:
                    first = self._retry.setdefault(rowid, now)
                    if (now - first).total_seconds() < self.empty_retry_s:
                        continue  # the body may still be written; look again next poll
                    body, meta["placeholder"] = "[empty message]", True
                    self._note(f"message {rowid} still has no text after {self.empty_retry_s:.0f}s")
            self._retry.pop(rowid, None)
            out.append(AgentMessage(text=body, at=apple_time_to_ist(date) or now, meta=meta))
        return out

    # ---------------------------------------------------------------- Driver

    def preflight(self) -> None:
        """Check macOS, chat.db access (Full Disk Access) and the Messages account (Automation); fill `version`.
        Sends nothing."""
        if not sys.platform.startswith("darwin"):
            raise SetupError("the iMessage driver runs only on macOS (Messages app and chat.db)")
        if not self._with_db(self._handle_rowids):  # replies could never be matched: every case would time out
            raise SetupError(f"{self.handle} is not in chat.db: in Messages, send it one message by hand, and set "
                             f"options.handle exactly as Messages shows it (phone numbers with country code, "
                             f"e.g. +91...)")
        out = self._osascript(build_check_argv(self.service, self.osascript), "checking the Messages account")
        if out.strip().lower().startswith("false"):
            raise SetupError(f"the {self.service} account in Messages is disabled ({out.strip()}): enable it in "
                             f"Messages > Settings")
        self.version = f"macOS {platform.mac_ver()[0] or '?'}; Messages {self.service}"
        self._note(f"preflight ok: {out.strip()!r} version={self.version!r}")

    async def _send_text(self, text: str) -> None:
        argv = build_send_argv(self.handle, self.service, text, self.osascript)
        self._note(f"send {len(text)} chars to {self.handle} over {self.service}")
        await asyncio.to_thread(self._osascript, argv, f"sending to {self.handle}")

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None:
        holder = _ACTIVE.get(self.handle)
        if holder is not None and holder is not self:
            raise SetupError(f"the Messages thread with {self.handle} is already in use by another chat "
                             f"({holder._chat}); one thread carries one chat at a time, so give this agent a "
                             f"single physical lane")
        _ACTIVE[self.handle] = self
        try:
            if not self.version:
                await asyncio.to_thread(self.preflight)
            self._chat = f"lane={lane_id} world={world_id} case={case_id}"
            self._start = self._now()
            self._start_ns = ist_to_apple_ns(self._start)
            self._last_rowid = self._err_rowid = await asyncio.to_thread(self._with_db, self._max_rowid)
            self._retry.clear()
            if self.case_separator:
                await self._send_text(self.case_separator)
                if self.separator_wait_s > 0:
                    await self._sleep(self.separator_wait_s)
                dropped = await asyncio.to_thread(self._with_db, self._fetch)
                for m in dropped:
                    self._note(f"discarded agent message during the separator wait: {m.text[:120]!r}")
                self._last_rowid = max(self._last_rowid,
                                       await asyncio.to_thread(self._with_db, self._max_rowid))
                self._retry.clear()
            self._note(f"start_chat {self._chat} handle={self.handle} service={self.service} "
                       f"from_rowid={self._last_rowid}")
        except BaseException:
            self._start = None
            if _ACTIVE.get(self.handle) is self:
                del _ACTIVE[self.handle]
            raise

    async def send(self, text: str) -> None:
        if self._start is None:
            raise SetupError("send() before start_chat()")
        await self._send_text(text)

    async def poll(self) -> list[AgentMessage]:
        if self._start is None:
            return []
        msgs = await asyncio.to_thread(self._with_db, self._fetch)
        for m in msgs:
            self._note(f"recv rowid={m.meta.get('rowid')} {m.text[:80]!r}")
        return msgs

    async def end_chat(self) -> None:
        self._note(f"end_chat {self._chat} last_rowid={self._last_rowid}")
        self._start = None
        self._retry.clear()
        if _ACTIVE.get(self.handle) is self:
            del _ACTIVE[self.handle]


def make(agent: str, options: dict[str, Any], world_root: Path | str, work_dir: Path | str) -> IMessageDriver:
    """Factory for the runner. `world_root` is unused: the agent reaches its world through its own account."""
    opts = dict(options or {})
    try:
        return IMessageDriver(agent, work_dir=work_dir, **opts)
    except TypeError as e:
        raise SetupError(f"bad options for the iMessage driver of agent {agent!r}: {e}") from e
