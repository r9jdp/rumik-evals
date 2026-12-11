"""SlackDriver: chat with a product's Slack app (OpenAI Dots, Hark Pro) by posting as a human test user.

The driver calls the Slack Web API over HTTPS (httpx) with the test user's *user* token, so every message is
posted by that person, exactly as if they typed it in Slack. Agent messages are read back from the DM with the
product's bot user: `conversations.history` for top-level messages, plus `conversations.replies` for threads.

Setup (once per test workspace)
-------------------------------
1. Sign in to the Slack test workspace as the human test user. Install the product's Slack app (OpenAI Dots or
   Hark Pro) by following the product's own instructions. Open the app in Slack and check that you can DM it.
   If you can't, the app's Messages tab is turned off.
2. Copy the product bot's member id. Click the app's name, choose "View app profile", then the "More" menu
   (three dots), then "Copy member ID". It starts with U. This is `bot_user_id`.
3. Go to https://api.slack.com/apps and choose "Create New App", then "From scratch". Name it (e.g.
   "pa-evals harness") and pick the test workspace.
4. Open "OAuth & Permissions". Under "Scopes", find **User Token Scopes** (not Bot Token Scopes) and add:
       chat:write    chat.postMessage: post the user's turns, as the user
       im:history    conversations.history / conversations.replies: read the DM with the bot
       im:write      conversations.open: open or find the DM with the bot
       users:read    users.info: check bot_user_id, and turn <@U...> mentions into names
   `im:read` is not needed; nothing here calls conversations.info or conversations.list. If you set
   `channel_id` to a channel instead of the DM, also add `channels:history` (public channel) or
   `groups:history` (private channel). `im:write` is then not used.
5. Still on "OAuth & Permissions", click "Install to <workspace>" while signed in as the test user, and Allow.
   If the workspace makes admins approve apps, approve it as an admin first.
6. Copy the **User OAuth Token** (it starts with `xoxp-`). Put `SLACK_USER_TOKEN=xoxp-...` in
   `~/.config/pa-evals/.env` (or export it). Never commit it. A bot token (`xoxb-`) is rejected: the products
   would see a bot talking to them, not a person.
7. Leave "Manage Distribution" off and token rotation off. Internal (undistributed) apps keep Slack's Tier 3
   limits for conversations.history/replies (about 50 calls a minute per method). Distributed apps that are not
   on the Marketplace drop to 1 a minute. A rotating token expires after 12 hours.
8. Add the agent to config/live.yaml, e.g.
       dots:
         driver: slack
         lanes: {T: 1, M: 0, P: 0, X: 0}
         options: {bot_user_id: U0ABCDEF12, mode: dm}
   dm mode holds one chat at a time, so a run covers one lane kind: with these lanes every M, P and X case is
   recorded as unsupported. Run the other kinds in separate runs, or use mode: thread (see Options).
   If you add a scope later, reinstall the app (step 5) and copy the new token.

`preflight()` checks the token type, the granted scopes (from the `x-oauth-scopes` header of `auth.test`) and
the bot user. A missing scope at run time raises SetupError naming the scope that Slack says is `needed`.

Options (agents.<name>.options)
-------------------------------
- `bot_user_id` (required): the app's member id (U...).
- `mode`: `dm` (default) or `thread`.
  - **dm:** every case continues the one DM conversation with the bot, so `new_chat_per_case` is false. One DM
    is one stream, so only one chat may be open on it at a time in this process. `parallel_chats` must be 1,
    and the agent's physical lanes must add up to 1 (the runner runs T, M and P workers concurrently, each with
    its own driver). A second chat opened on a busy DM raises SetupError instead of mixing transcripts.
  - **thread:** each case's first message is a new top-level DM message, and later turns reply in its thread.
    Replies are read from that thread. Top-level bot messages (a proactive dot posting on its own) count only
    while this is the only chat open on the DM. With several chats open they can't be attributed: the driver
    then reads only the case thread, and top-level messages from that time are skipped (and logged) later.
    So a proactive case (a reminder posted top-level) must run alone on the DM, not beside T or M chats.
- `channel_id`: talk in this conversation instead of opening the DM with the bot.
- `parallel_chats` (default 1): chats one account runs at once (thread mode only).
- `settle_s` (default 6): a bot message is returned only once its text has stayed unchanged for this long. Bots
  often post a placeholder and edit it, or stream a reply through edits, and an edited message keeps its ts.
  The runner can't take a message back, so an edit seen *after* a message was returned (a status line the
  placeholder pattern missed, edited into the answer later) is returned again once it settles, as a new message
  with `meta["edit_of"]` = the original ts and `at` = the edit's time. A marked duplicate beats losing the
  answer. Settling delays receipt (not `at`) by roughly settle_s plus one read.
- `min_poll_interval_s` (default 4): Slack is read at most this often per chat, whatever the runner's poll_s.
  Each read is one conversations.history call (dm mode, or thread mode alone on the DM) plus one
  conversations.replies call per thread with news (always the case thread in thread mode). The rate budget is
  shared per app and workspace by every chat and product on the token.
- `placeholder_pattern`: regex for typing or "Thinking…" placeholders, which are never returned (an edit that
  turns one into real text is). The default is PLACEHOLDER_PATTERN.
- `token_env` (default SLACK_USER_TOKEN), `timeout_s` (default 20, per HTTP request), `max_retries` (default 5).

Errors
------
- 429 (or `ratelimited`): `send`/`start_chat` sleep for `Retry-After` and retry. `poll` never blocks: it
  stops calling Slack until `Retry-After` has passed and returns [] meanwhile.
- `invalid_auth` and other token errors, `missing_scope`, `channel_not_found`, a wrong `bot_user_id` and any
  other `ok: false` error raise SetupError.
- Network errors and Slack 5xx are retried with backoff, then raise AgentError (polls: after `max_retries`
  failed reads in a row). `chat.postMessage` is retried only when the request surely never reached Slack (a
  429 or a failed connect), so a user turn is never posted twice.

Received text is made readable: `<url|label>` becomes "label (url)", `<mailto:a@b|a@b>` becomes "a@b",
`<@U123>` becomes "@Name", `<#C1|general>` becomes "#general", `<!here>` becomes "@here", and `<!date^…|x>`
becomes x. Entities are unescaped afterwards, so "&gt; " quotes become "> ". When there are blocks, they are
rendered instead of the fallback `text`, with code blocks kept as ``` fences and quotes as "> " lines. The
`draft` source looks for both. Link unfurls are dropped.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pa_evals.live.contracts import AgentMessage, DriverCaps
from pa_evals.live.drivers import AgentError, SetupError
from pa_evals.live.tokens import IST

API = "https://slack.com/api/"
TOKEN_ENV = "SLACK_USER_TOKEN"
OPTIONS = {"bot_user_id", "mode", "channel_id", "parallel_chats", "settle_s", "min_poll_interval_s",
           "placeholder_pattern", "token_env", "timeout_s", "max_retries"}
MAX_RATE_RETRIES = 10  # blocking calls: 429s in a row before giving up
EDIT_WATCH_S = 600  # dm mode: keep re-reading a thread this long after a bot message in it last changed

_PH_EMOJI = r"(?::(?:hourglass(?:_flowing_sand)?|loading\w*|thinking_face|spinner\w*|typing\w*|writing_hand):|[⏳⌛🤔✍])"
_PH_WORDS = (r"(?:thinking|typing|loading|processing|generating|working on it|one (?:moment|sec(?:ond)?)|"
             r"just a (?:moment|sec(?:ond)?)|hang on|hold on|please wait)")
_PH_PUNCT = r"[\s_*~.…!️]*"
PLACEHOLDER_PATTERN = (rf"(?i)^{_PH_PUNCT}(?:{_PH_EMOJI}{_PH_PUNCT})*(?:{_PH_WORDS}{_PH_PUNCT})?"
                       rf"(?:{_PH_EMOJI}{_PH_PUNCT})*$")

_OK_SUBTYPES = {None, "bot_message", "thread_broadcast", "file_share", "me_message"}
_TRANSIENT = {"internal_error", "fatal_error", "service_unavailable", "request_timeout"}
_AUTH = {"invalid_auth", "not_authed", "account_inactive", "token_revoked", "token_expired", "no_permission",
         "not_allowed_token_type", "team_access_not_granted", "ekm_access_denied", "two_factor_setup_required",
         "invalid_token"}
_BOT_ERRORS = {"user_not_found", "users_not_found", "user_not_visible", "user_disabled", "cannot_dm_bot"}
_SCOPE = {"users.info": "users:read", "conversations.open": "im:write", "conversations.history": "im:history",
          "conversations.replies": "im:history", "chat.postMessage": "chat:write"}
_CONNECT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

# Chats open per conversation id in this process: {channel: {id(driver): case_id}} (see `mode` above), and
# when each conversation was last shared by several chats (top-level messages up to then are not attributable).
_OPEN: dict[str, dict[int, str]] = {}
_SHARED_UNTIL: dict[str, tuple[int, int]] = {}


# ---------------------------------------------------------------- ts

def ts_key(ts: str | None) -> tuple[int, int]:
    """Slack ts ("1712345678.000200") as an exact sortable pair; never a float."""
    sec, _, frac = str(ts or "0").partition(".")
    return int(sec or 0), int((frac + "000000")[:6])


def ts_time(ts: str) -> datetime:
    sec, us = ts_key(ts)
    return datetime.fromtimestamp(sec, IST) + timedelta(microseconds=us)


# ---------------------------------------------------------------- Slack formatting -> readable text

_ANGLE = re.compile(r"<([^<>\n]+)>")
_USER_IDS = (re.compile(r"<@([UW][A-Z0-9]+)"), re.compile(r'"user_id":\s*"([UW][A-Z0-9]+)"'))


def slack_escape(text: str) -> str:
    """Outgoing text: Slack reads <, > and & as control characters."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _unescape(s: str) -> str:
    return s.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _bare(url: str) -> str:
    return re.sub(r"^(?:https?://|mailto:|tel:)", "", url.strip()).rstrip("/")


def link_text(url: str, label: str = "") -> str:
    if url.startswith(("mailto:", "tel:")):
        return label or url.split(":", 1)[1]
    if not label or _bare(label) == _bare(url):
        return url
    return f"{label} ({url})"


def _angle(inner: str, names: dict[str, str]) -> str:
    target, _, label = inner.partition("|")
    target, label = _unescape(target), _unescape(label)
    if target.startswith("@"):
        uid = target[1:]
        return "@" + (names.get(uid) or label.lstrip("@") or uid)
    if target.startswith("#"):
        return "#" + (label or target[1:])
    if target.startswith("!"):
        cmd = target[1:]
        if cmd in ("here", "channel", "everyone"):
            return "@" + cmd
        if cmd.startswith("subteam^"):
            return label if label.startswith("@") else "@" + (label or cmd.split("^", 1)[1])
        return label  # <!date^...|fallback> and other commands show their fallback text
    return link_text(target, label)


def mrkdwn_to_text(s: str, names: dict[str, str] | None = None) -> str:
    """Resolve <...> control sequences first, then unescape the entities in the literal text between them."""
    names, s = names or {}, s or ""
    out, pos = [], 0
    for m in _ANGLE.finditer(s):
        out.append(_unescape(s[pos:m.start()]))
        out.append(_angle(m.group(1), names))
        pos = m.end()
    out.append(_unescape(s[pos:]))
    return "".join(out)


def _emoji(e: dict) -> str:
    if u := e.get("unicode"):
        try:
            return "".join(chr(int(x, 16)) for x in str(u).split("-"))
        except ValueError:
            pass
    return f":{e.get('name', '')}:"


def _rt_inline(els: list | None, names: dict[str, str]) -> str:
    parts = []
    for e in els or []:
        t = e.get("type")
        if t == "text":
            parts.append(str(e.get("text", "")))
        elif t == "link":
            parts.append(link_text(str(e.get("url", "")), str(e.get("text", ""))))
        elif t == "user":
            uid = str(e.get("user_id", ""))
            parts.append("@" + names.get(uid, uid))
        elif t == "usergroup":
            parts.append("@" + str(e.get("usergroup_id", "")))
        elif t == "channel":
            parts.append("#" + str(e.get("channel_id", "")))
        elif t == "broadcast":
            parts.append("@" + str(e.get("range", "here")))
        elif t == "emoji":
            parts.append(_emoji(e))
        elif t == "date":
            parts.append(str(e.get("fallback", "")))
        elif "text" in e:
            parts.append(str(e["text"]))
    return "".join(parts)


def _rich_text(block: dict, names: dict[str, str]) -> str:
    lines = []
    for el in block.get("elements") or []:
        t = el.get("type")
        if t == "rich_text_section":
            lines.append(_rt_inline(el.get("elements"), names).rstrip("\n"))
        elif t == "rich_text_list":
            ind, start = "  " * int(el.get("indent") or 0), int(el.get("offset") or 0)
            for i, item in enumerate(el.get("elements") or []):
                mark = f"{start + i + 1}." if el.get("style") == "ordered" else "•"
                lines.append(f"{ind}{mark} {_rt_inline(item.get('elements'), names).rstrip()}")
        elif t == "rich_text_preformatted":
            lines.append("```\n" + _rt_inline(el.get("elements"), names).strip("\n") + "\n```")
        elif t == "rich_text_quote":
            body = _rt_inline(el.get("elements"), names).strip("\n")
            lines.append("\n".join("> " + x for x in body.split("\n")))
    return "\n".join(lines)


def _text_obj(o: Any, names: dict[str, str]) -> str:
    if not isinstance(o, dict):
        return ""
    s = str(o.get("text", ""))
    return mrkdwn_to_text(s, names) if o.get("type") == "mrkdwn" else s


def render_blocks(blocks: list | None, names: dict[str, str] | None = None) -> str:
    names, out = names or {}, []
    for b in blocks or []:
        t = b.get("type")
        if t == "rich_text":
            out.append(_rich_text(b, names))
        elif t in ("section", "header"):
            parts = [_text_obj(b.get("text"), names)] + [_text_obj(f, names) for f in b.get("fields") or []]
            out.append("\n".join(p for p in parts if p))
        elif t == "markdown":
            out.append(str(b.get("text", "")))
        elif t == "context":
            out.append(" ".join(x for x in (_text_obj(e, names) for e in b.get("elements") or []) if x))
        elif t == "actions":
            labels = [_text_obj(e.get("text"), names) for e in b.get("elements") or []]
            out.append(" ".join(f"[{x}]" for x in labels if x))
        elif t == "image":
            out.append(f"[image: {b.get('alt_text', '')}]")
    return "\n".join(x for x in out if x.strip())


def render_attachments(atts: list | None, names: dict[str, str] | None = None) -> str:
    names, out = names or {}, []
    for a in atts or []:
        if a.get("from_url") or a.get("original_url") or a.get("is_app_unfurl"):
            continue  # a link preview, not the agent's words
        parts = [render_blocks(a.get("blocks"), names)]
        parts += [mrkdwn_to_text(str(a[k]), names) for k in ("pretext", "title", "text") if a.get(k)]
        for f in a.get("fields") or []:
            parts.append(f"{f.get('title', '')}: {mrkdwn_to_text(str(f.get('value', '')), names)}".strip(": "))
        if not any(p.strip() for p in parts) and a.get("fallback"):
            parts.append(mrkdwn_to_text(str(a["fallback"]), names))
        out += [p for p in parts if p.strip()]
    return "\n".join(out)


def message_text(m: dict, names: dict[str, str] | None = None) -> str:
    """What a person sees in the Slack client: blocks when present (the `text` is then only the notification
    fallback), else `text`; then attachments and file names."""
    names = names or {}
    body = render_blocks(m.get("blocks"), names)
    if not body.strip():
        body = mrkdwn_to_text(m.get("text") or "", names)
    files = [f"[file: {f.get('name') or f.get('title') or f.get('id', '')}]" for f in m.get("files") or []]
    return "\n".join(x for x in [body, render_attachments(m.get("attachments"), names), *files]
                     if x and x.strip()).strip()


def user_refs(m: dict) -> set[str]:
    blob = json.dumps({k: m.get(k) for k in ("text", "blocks", "attachments")}, default=str)
    return {uid for rx in _USER_IDS for uid in rx.findall(blob)}


# ---------------------------------------------------------------- the driver

class _WallClock:
    def now(self) -> datetime:
        return datetime.now(IST)

    async def sleep(self, s: float) -> None:
        await asyncio.sleep(s)


class _Backoff(Exception):
    """Inside poll: stop reading Slack for `wait` seconds (`rate`: a 429, not counted as a failure)."""

    def __init__(self, wait: float, why: str, rate: bool):
        super().__init__(why)
        self.wait, self.why, self.rate = wait, why, rate


@dataclass
class _Seen:
    ts: str
    thread_ts: str | None
    sig: str  # raw content signature: a change means an edit
    text: str
    changed_at: float  # local time the current content was first seen
    checked_at: float  # local time of the latest read that still showed it
    placeholder: bool
    was_placeholder: bool = False
    edited_ts: str | None = None
    edits: int = 0
    emitted: bool = False
    late: bool = False  # edited after it was returned: the next return is a corrected copy


def _retry_after(resp: httpx.Response) -> float:
    try:
        return max(1.0, float(resp.headers.get("Retry-After", "1")))
    except ValueError:
        return 1.0


class SlackDriver:
    route = "slack-api"

    def __init__(self, agent: str = "slack", *, bot_user_id: str, mode: str = "dm", channel_id: str | None = None,
                 parallel_chats: int = 1, settle_s: float = 6.0, min_poll_interval_s: float = 4.0,
                 placeholder_pattern: str | None = None, token_env: str = TOKEN_ENV, timeout_s: float = 20.0,
                 max_retries: int = 5, env: dict[str, str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, clock: Any = None):
        bot_user_id = str(bot_user_id or "").strip()
        if not re.fullmatch(r"[UW][A-Z0-9]{2,}", bot_user_id):
            hint = " (that looks like an app or bot id)" if bot_user_id[:1] in ("A", "B") else ""
            raise SetupError(f"agents.{agent}.options.bot_user_id {bot_user_id!r} is not a Slack member id{hint}: "
                             "open the app's profile in Slack, then More > Copy member ID (it starts with U)")
        if mode not in ("dm", "thread"):
            raise SetupError(f"agents.{agent}.options.mode must be 'dm' or 'thread', not {mode!r}")
        parallel_chats = int(parallel_chats)
        if parallel_chats < 1 or (mode == "dm" and parallel_chats > 1):
            raise SetupError(f"agents.{agent}.options.parallel_chats={parallel_chats}: dm mode holds one chat at a "
                             "time (one DM is one conversation); use mode: thread for parallel chats")
        try:
            self._placeholder = re.compile(placeholder_pattern or PLACEHOLDER_PATTERN)
        except re.error as e:
            raise SetupError(f"agents.{agent}.options.placeholder_pattern is not a valid regex: {e}") from e
        self.agent, self.bot_user_id, self.mode = agent, bot_user_id, mode
        self.channel_id = channel_id or None
        self.caps = DriverCaps(new_chat_per_case=mode == "thread", parallel_chats=parallel_chats, proactive=True)
        self.settle_s, self.min_poll_interval_s = float(settle_s), float(min_poll_interval_s)
        self.token_env, self.timeout_s, self.max_retries = token_env, float(timeout_s), int(max_retries)
        self.env = dict(os.environ if env is None else env)
        self.transport, self.clock = transport, clock or _WallClock()
        self.version = ""
        self.self_user_id: str | None = None
        self.bot_id: str | None = None
        self.app_id: str | None = None
        self.names: dict[str, str] = {}
        self.channel: str | None = None
        self._http: httpx.AsyncClient | None = None
        self._log: list[str] = []
        self._reset(None)

    def _reset(self, case_id: str | None) -> None:
        self.case_id = case_id
        self.start_ts = "0"
        self.root_ts: str | None = None
        self._in_chat = False
        self._seen: dict[str, _Seen] = {}
        self._sent: set[str] = set()
        self._latest: dict[str, str | None] = {}  # thread parent ts -> latest_reply at the last replies read
        self._skipped_top: set[str] = set()
        self._top_floor = ts_key("0")  # top-level messages at or before this are not this chat's (see `mode`)
        self._last_read: float | None = None
        self._not_before = 0.0
        self._fails = 0

    # ---------------------------------------------------------------- helpers

    def _now(self) -> float:
        return self.clock.now().timestamp()

    def _note(self, msg: str) -> None:
        self._log.append(f"{self.clock.now().isoformat()} {msg}")

    def drain_log(self) -> list[str]:
        out, self._log = self._log, []
        return out

    def _token(self) -> str:
        tok = (self.env.get(self.token_env) or "").strip()
        if not tok:
            raise SetupError(f"{self.token_env} is not set: put the test user's Slack User OAuth Token (xoxp-...) "
                             "in ~/.config/pa-evals/.env or export it (setup steps: pa_evals/live/drivers/slack.py)")
        if tok.startswith(("xoxb-", "xapp-")):
            kind = "bot" if tok.startswith("xoxb-") else "app-level"
            raise SetupError(f"{self.token_env} is a {kind} token; the driver needs the test user's User OAuth "
                             "Token (xoxp-...) so that turns are posted by a person, not a bot")
        return tok

    def _new_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, timeout=self.timeout_s)

    async def _close(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def required_scopes(self) -> list[str]:
        need = ["chat:write", "users:read"]
        if not self.channel_id or self.channel_id.startswith("D"):
            need.append("im:history")
        if not self.channel_id:
            need.append("im:write")
        return need

    def _history_scope(self) -> str:
        if self.channel_id and not self.channel_id.startswith("D"):
            return "channels:history (public channel) or groups:history (private channel)"
        return "im:history"

    def _explain(self, method: str, params: dict, err: str, body: dict) -> str:
        scope = self._history_scope() if method.startswith("conversations.") and method != "conversations.open" \
            else _SCOPE.get(method, "")
        if err == "missing_scope":
            needed = body.get("needed") or scope or "unknown"
            return (f"Slack {method}: the user token is missing the scope {needed} (it has: "
                    f"{body.get('provided') or 'unknown'}). Add {needed} under OAuth & Permissions > User Token "
                    f"Scopes, reinstall the app to the workspace and put the new token in {self.token_env}")
        if err in _AUTH:
            return (f"Slack {method}: {self.token_env} was rejected ({err}). Create or reinstall the Slack app and "
                    "copy its User OAuth Token (xoxp-...); steps in pa_evals/live/drivers/slack.py")
        if err in ("channel_not_found", "not_in_channel", "is_archived"):
            where = f"options.channel_id {self.channel_id}" if self.channel_id else "the DM with the bot"
            return (f"Slack {method}: conversation {params.get('channel')} not found or not visible to the test "
                    f"user ({err}). Check {where}, that the test user is in it, and that the token has "
                    f"{scope or 'the scope for it'}")
        if err in _BOT_ERRORS:
            return (f"Slack {method}: cannot reach bot_user_id {self.bot_user_id} ({err}). Use the app's member id "
                    "(its profile > More > Copy member ID), install the app in this workspace, and turn on its "
                    "Messages tab so users can DM it")
        return f"Slack {method} failed: {err}" + (f" ({body['warning']})" if body.get("warning") else "")

    def _classify(self, method: str, params: dict, resp: httpx.Response) -> tuple[str, Any]:
        """("ok", body) | ("rate", seconds) | ("transient", why); raises SetupError for everything else."""
        if resp.status_code == 429:
            return "rate", _retry_after(resp)
        if resp.status_code >= 500:
            return "transient", f"HTTP {resp.status_code}"
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise SetupError(f"Slack {method}: HTTP {resp.status_code} without a JSON object: {resp.text[:200]!r}")
        if body.get("ok"):
            if method == "auth.test":
                body["_scopes"] = resp.headers.get("x-oauth-scopes")
            return "ok", body
        err = str(body.get("error") or "unknown_error")
        if err == "ratelimited":
            return "rate", _retry_after(resp)
        if err in _TRANSIENT:
            return "transient", err
        raise SetupError(self._explain(method, params, err, body))

    async def _call(self, method: str, params: dict | None = None, *, client: httpx.AsyncClient | None = None,
                    how: str = "block") -> dict:
        """One Slack Web API call. `how`:
        block: sleep through 429s (Retry-After) and retry network errors/5xx with backoff, then AgentError;
        post:  like block, but retry network errors only if the request never reached Slack (connect failed);
        poll:  one attempt; a 429 or network error raises _Backoff so `poll` can return at once."""
        client = client or self._http
        if client is None:
            raise SetupError(f"Slack {method} called before start_chat()")
        data = {k: str(v) for k, v in (params or {}).items() if v is not None}
        headers = {"Authorization": f"Bearer {self._token()}"}
        fails = limited = 0
        while True:
            try:
                resp = await client.post(API + method, data=data, headers=headers)
            except httpx.TransportError as e:
                why = f"{type(e).__name__}: {e}"
                if how == "poll":
                    raise _Backoff(0, f"Slack {method}: {why}", rate=False) from e
                if how == "post" and not isinstance(e, _CONNECT_ERRORS):
                    raise AgentError(f"Slack {method}: network error after the request may have reached Slack "
                                     f"({why}); not retried, so the turn is never posted twice") from e
                fails += 1
                if fails > self.max_retries:
                    raise AgentError(f"Slack {method}: network error after {self.max_retries} retries: {why}") from e
                self._note(f"{method}: {why}; retry {fails} in {min(2 ** (fails - 1), 30)}s")
                await self.clock.sleep(min(2 ** (fails - 1), 30))
                continue
            kind, val = self._classify(method, data, resp)
            if kind == "ok":
                return val
            if kind == "rate":
                if how == "poll":
                    raise _Backoff(val, f"Slack {method}: rate limited", rate=True)
                limited += 1
                if limited > MAX_RATE_RETRIES:
                    raise SetupError(f"Slack {method}: still rate limited after {MAX_RATE_RETRIES} retries; run "
                                     "fewer chats on this token or raise min_poll_interval_s")
                self._note(f"{method}: rate limited; retrying after {val:g}s (Retry-After)")
                await self.clock.sleep(val)
                continue
            if how == "poll":
                raise _Backoff(0, f"Slack {method}: {val}", rate=False)
            if how == "post":
                raise AgentError(f"Slack {method}: {val}; not retried, so the turn is never posted twice")
            fails += 1
            if fails > self.max_retries:
                raise AgentError(f"Slack {method}: {val} after {self.max_retries} retries")
            self._note(f"{method}: {val}; retry {fails} in {min(2 ** (fails - 1), 30)}s")
            await self.clock.sleep(min(2 ** (fails - 1), 30))

    # ---------------------------------------------------------------- preflight

    def preflight(self) -> None:
        """Sync (the runner calls it in a worker thread): check the token, its scopes and the bot user."""
        asyncio.run(self._preflight())

    async def _preflight(self) -> None:
        self._token()
        async with self._new_client() as client:
            auth = await self._call("auth.test", client=client)
            self.self_user_id = auth.get("user_id")
            if scopes := auth.get("_scopes"):
                have = {s.strip() for s in str(scopes).split(",") if s.strip()}
                if missing := [s for s in self.required_scopes() if s not in have]:
                    raise SetupError(f"the Slack user token is missing the scope(s) {', '.join(missing)} (it has: "
                                     f"{scopes}). Add them under OAuth & Permissions > User Token Scopes, reinstall "
                                     f"the app and put the new token in {self.token_env}")
            if self.self_user_id == self.bot_user_id:
                raise SetupError(f"{self.token_env} belongs to the bot user {self.bot_user_id} itself; use the human "
                                 "test user's token")
            user = (await self._call("users.info", {"user": self.bot_user_id}, client=client)).get("user") or {}
        if user.get("deleted"):
            raise SetupError(f"bot_user_id {self.bot_user_id} is deactivated (is the app uninstalled?)")
        profile = user.get("profile") or {}
        self.bot_id, self.app_id = profile.get("bot_id"), profile.get("api_app_id")
        self.names[self.bot_user_id] = (profile.get("display_name") or profile.get("real_name")
                                        or user.get("real_name") or user.get("name") or self.bot_user_id)
        if not user.get("is_bot"):
            self._note(f"warning: {self.bot_user_id} is not a bot user; matching its messages by user id only")
        self.version = f"slack-app:{self.app_id or self.bot_id or self.bot_user_id}"
        self._note(f"preflight ok: user={self.self_user_id} bot={self.bot_user_id} bot_id={self.bot_id} "
                   f"app={self.app_id} scopes={auth.get('_scopes')}")

    # ---------------------------------------------------------------- reading

    def _is_bot(self, m: dict) -> bool:
        user = m.get("user")
        if user and user == self.self_user_id:
            return False
        if user == self.bot_user_id:
            return True
        if self.bot_id and m.get("bot_id") == self.bot_id:
            return True
        return bool(self.app_id and (m.get("app_id") == self.app_id
                                     or (m.get("bot_profile") or {}).get("app_id") == self.app_id))

    def _toplevel_ok(self) -> bool:
        return self.mode == "dm" or len(_OPEN.get(self.channel or "", {})) <= 1

    async def _names_for(self, m: dict) -> dict[str, str]:
        for uid in user_refs(m) - set(self.names):
            try:
                user = (await self._call("users.info", {"user": uid}, how="poll")).get("user") or {}
            except SetupError as e:  # an unknown or hidden user: show the id, never fail the case over a name
                self._note(f"users.info {uid}: {e}")
                self.names[uid] = uid
                continue
            p = user.get("profile") or {}
            self.names[uid] = p.get("display_name") or p.get("real_name") or user.get("name") or uid
        return self.names

    async def _pages(self, method: str, params: dict) -> list[dict]:
        out, cursor = [], None
        for _ in range(50):
            d = await self._call(method, {**params, "limit": 200, "cursor": cursor}, how="poll")
            out += d.get("messages") or []
            cursor = (d.get("response_metadata") or {}).get("next_cursor")
            if not (d.get("has_more") and cursor):
                break
        return out

    def _watch(self, thread_ts: str, now: float) -> bool:
        """Re-read this thread although its latest_reply did not move: a message in it is still unreturned,
        or changed recently (an edit after it was returned is returned again, see `settle_s`)."""
        return any(s.thread_ts == thread_ts and (not s.emitted or now - s.changed_at < EDIT_WATCH_S)
                   for s in self._seen.values())

    async def _read(self, now: float) -> None:
        found: list[dict] = []
        threads: dict[str, str | None] = {}  # thread parent ts -> its latest_reply as history showed it
        if self._toplevel_ok():
            self._top_floor = max(self._top_floor, _SHARED_UNTIL.get(self.channel or "", (0, 0)))
            hist = await self._pages("conversations.history",
                                     {"channel": self.channel, "oldest": self.start_ts, "inclusive": "false"})
            for m in hist:
                found.append(m)
                ts = str(m.get("ts") or "")
                is_parent = int(m.get("reply_count") or 0) > 0 and m.get("thread_ts") == ts
                if is_parent and (m.get("latest_reply") != self._latest.get(ts) or self._watch(ts, now)):
                    threads[ts] = m.get("latest_reply")
        else:  # sharing the DM with other chats: top-level messages from now on are not attributable
            self._top_floor = max(self._top_floor, ts_key(f"{now:.6f}"))
        if self.mode == "thread" and self.root_ts:
            threads.setdefault(self.root_ts, None)
        for t in sorted(threads, key=ts_key):
            for m in await self._pages("conversations.replies", {"channel": self.channel, "ts": t}):
                if str(m.get("ts")) != t:  # replies always include the parent; it is read from history
                    found.append(m)
        for m in sorted(found, key=lambda x: ts_key(x.get("ts"))):
            await self._observe(m, now)
        # only now: a read cut short (a 429 while resolving a name) must re-read these threads next time
        self._latest.update({t: v for t, v in threads.items() if v is not None})

    async def _observe(self, m: dict, now: float) -> None:
        if m.get("subtype") == "message_changed" and isinstance(m.get("message"), dict):
            m = m["message"]  # an edit event: the message as it is now (same ts)
        ts = str(m.get("ts") or "")
        if (not ts or ts_key(ts) <= ts_key(self.start_ts) or ts in self._sent or m.get("is_ephemeral")
                or m.get("subtype") not in _OK_SUBTYPES or not self._is_bot(m)):
            return
        thread_ts = m.get("thread_ts") if m.get("thread_ts") not in (None, ts) else None
        in_case_thread = self.mode == "thread" and thread_ts is not None and thread_ts == self.root_ts
        if not in_case_thread and ts_key(ts) <= self._top_floor:
            if ts not in self._skipped_top:
                self._skipped_top.add(ts)
                self._note(f"skipped {ts}: posted outside the case thread while other chats shared the DM "
                           f"{message_text(m)[:80]!r}")
            return
        sig = json.dumps([m.get("text"), m.get("blocks"), m.get("attachments"),
                          [f.get("id") or f.get("name") for f in m.get("files") or []]], sort_keys=True, default=str)
        s = self._seen.get(ts)
        if s is not None and s.sig == sig:
            s.checked_at = now
            return
        text = message_text(m, await self._names_for(m))
        edited = (m.get("edited") or {}).get("ts")
        if s is None:
            s = _Seen(ts, thread_ts, sig, text, now, now, bool(self._placeholder.match(text)), edited_ts=edited)
            self._seen[ts] = s
            self._note(f"seen {ts}{' (placeholder)' if s.placeholder else ''} {text[:80]!r}")
            return
        if s.emitted:  # returned already: return the new text again once it settles, marked as an edit
            s.emitted, s.late = False, True
            self._note(f"late edit of {ts} after it was returned: {text[:200]!r}")
        s.was_placeholder = s.was_placeholder or s.placeholder
        s.sig, s.text, s.changed_at, s.checked_at, s.edited_ts = sig, text, now, now, edited
        s.placeholder, s.edits = bool(self._placeholder.match(text)), s.edits + 1
        self._note(f"edit {s.edits} of {ts}{' (placeholder)' if s.placeholder else ''} {text[:80]!r}")

    def _ready(self) -> list[AgentMessage]:
        """Settled bot messages in ts order; a still-changing one holds back the ones after it."""
        out = []
        waiting = sorted((s for s in self._seen.values() if not s.emitted and not s.placeholder),
                         key=lambda s: ts_key(s.ts))
        for s in waiting:
            if s.checked_at - s.changed_at < self.settle_s:
                break
            s.emitted = True
            if s.was_placeholder or s.late:  # the words arrived with the edit, not with the first post
                at = ts_time(s.edited_ts) if s.edited_ts else datetime.fromtimestamp(s.changed_at, IST)
            else:
                at = ts_time(s.ts)
            meta: dict[str, Any] = {"ts": s.ts, "channel": self.channel}
            if s.thread_ts:
                meta["thread_ts"] = s.thread_ts
            if s.edits:
                meta["edits"] = s.edits
            if s.was_placeholder:
                meta["was_placeholder"] = True
            if s.late:
                meta["edit_of"] = s.ts
            self._note(f"recv {s.ts} {s.text[:80]!r}")
            out.append(AgentMessage(text=s.text, at=at, meta=meta))
        return out

    # ---------------------------------------------------------------- Driver

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None:
        if self._in_chat:
            await self.end_chat()
        await self._close()
        self._reset(case_id)
        if not self.version:
            await self._preflight()
        self._http = self._new_client()
        if self.channel is None:
            if self.channel_id:
                self.channel = self.channel_id
            else:
                opened = await self._call("conversations.open", {"users": self.bot_user_id})
                self.channel = str((opened.get("channel") or {}).get("id") or "")
                if not self.channel:
                    raise SetupError(f"conversations.open returned no channel for {self.bot_user_id}")
        others = {k: v for k, v in _OPEN.get(self.channel, {}).items() if k != id(self)}
        if self.mode == "dm" and others:
            raise SetupError(f"dm mode: another chat (case {', '.join(sorted(others.values()))}) is already open "
                             f"on the DM {self.channel}; give this agent one physical lane in total, or use mode: "
                             "thread")
        latest = await self._call("conversations.history", {"channel": self.channel, "limit": 1})
        msgs = latest.get("messages") or []
        self.start_ts = str(msgs[0]["ts"]) if msgs else "0"
        self._top_floor = ts_key(self.start_ts)
        _OPEN.setdefault(self.channel, {})[id(self)] = case_id
        self._in_chat = True
        self._note(f"start_chat lane={lane_id} world={world_id} case={case_id} mode={self.mode} "
                   f"channel={self.channel} start_ts={self.start_ts}")

    async def send(self, text: str) -> None:
        if not self._in_chat:
            raise SetupError("send() before start_chat()")
        params = {"channel": self.channel, "text": slack_escape(text)}
        if self.mode == "thread" and self.root_ts:
            params["thread_ts"] = self.root_ts
        data = await self._call("chat.postMessage", params, how="post")
        ts = str(data.get("ts") or (data.get("message") or {}).get("ts") or "")
        if not ts:
            raise SetupError(f"chat.postMessage returned no ts: {str(data)[:200]}")
        self._sent.add(ts)
        if self.mode == "thread" and self.root_ts is None:
            self.root_ts = ts
        self._note(f"send {ts}{' in thread ' + self.root_ts if self.root_ts and self.root_ts != ts else ''} "
                   f"{text[:80]!r}")

    async def poll(self) -> list[AgentMessage]:
        if not self._in_chat:
            return []
        now = self._now()
        if now < self._not_before or (self._last_read is not None
                                      and now - self._last_read < self.min_poll_interval_s):
            return []
        self._last_read = now
        try:
            await self._read(now)
        except _Backoff as e:
            if e.rate:
                self._not_before = now + e.wait
                self._note(f"{e.why}; not reading Slack for {e.wait:g}s (Retry-After)")
                return []
            self._fails += 1
            if self._fails > self.max_retries:
                raise AgentError(f"{e.why}; {self._fails} reads in a row failed") from None
            wait = min(2 ** self._fails, 30)
            self._not_before = now + wait
            self._note(f"{e.why}; read {self._fails} failed, next try in {wait}s")
            return []
        self._fails = 0
        return self._ready()

    async def end_chat(self) -> None:
        left = [s for s in self._seen.values() if not s.emitted]
        if left:
            self._note(f"end_chat: {len(left)} bot message(s) never returned: "
                       + "; ".join(f"{s.ts}{' placeholder' if s.placeholder else ''} {s.text[:60]!r}" for s in left))
        if self.channel and self.channel in _OPEN:
            _OPEN[self.channel].pop(id(self), None)
            if _OPEN[self.channel]:  # the chats still open shared the DM until now
                _SHARED_UNTIL[self.channel] = max(_SHARED_UNTIL.get(self.channel, (0, 0)),
                                                  ts_key(f"{self._now():.6f}"))
            else:
                del _OPEN[self.channel]
        self._note(f"end_chat case={self.case_id} root={self.root_ts} sent={len(self._sent)}")
        self._in_chat = False
        await self._close()


def make(agent: str, options: dict, world_root: Path, work_dir: Path, *, env: dict[str, str] | None = None,
         transport: httpx.AsyncBaseTransport | None = None, clock: Any = None) -> SlackDriver:
    """Driver factory for the runner. `world_root` and `work_dir` are unused: the product reaches its world
    through its own accounts."""
    opts = dict(options or {})
    if unknown := sorted(set(opts) - OPTIONS):
        raise SetupError(f"agents.{agent}.options: unknown Slack driver option(s) {unknown}; "
                         f"allowed: {sorted(OPTIONS)}")
    if not opts.get("bot_user_id"):
        raise SetupError(f"agents.{agent}.options.bot_user_id is not set: the product app's member id (U...)")
    return SlackDriver(agent, env=env, transport=transport, clock=clock, **opts)
