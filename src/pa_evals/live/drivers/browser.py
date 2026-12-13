"""BrowserChatDriver: a product's web chat UI driven with Playwright, in a persistent, already-logged-in profile.

A fallback route (docs/run-plan.md section 5): every result records `route` (e.g. "web:app.ira.so",
"whatsapp-web"). One generic driver; one YAML profile per product in `drivers/profiles/<name>.yaml`. A profile
holds the chat URL, CSS selectors (message input, send control, assistant messages, "still generating"
indicator, "new chat" control, logged-in / logged-out markers), optional `after_load` / `pre_send` steps that
dismiss popups, a text-extraction rule, caps and timings. A selector still set to `TODO-calibrate` makes the
driver refuse to run (SetupError) until it is filled from a calibrate report.

Install (optional extra, then the browser, a separate download from Playwright's CDN):
    uv sync --extra browser
    uv run --extra browser playwright install chromium

Calibrate (read-only: it navigates and reads the DOM, never types, clicks or sends):
    python -m pa_evals.live.drivers.browser calibrate --profile ira --user-data-dir <dir> [--url U] [--wait-enter]
With `--wait-enter` the window stays open until Enter is pressed in the terminal, so a person can log in or open
the right chat by hand (in the VM's noVNC desktop) before the snapshot. The report (candidate inputs, send-like
buttons, message containers with roles and aria labels, repeated message-like elements and the text of the last
few messages) goes outside the repo, to ~/.cache/pa-evals/calibrate/ unless `--out` says otherwise.

Driver options (`make(agent, options, world_root, work_dir)`, from agents.<name>.options once wired):
    profile        name in drivers/profiles/ or a path to a YAML file (required)
    user_data_dir  the logged-in persistent profile directory (required; must exist)
    headless       override the profile's mode (products default to headed)
    display        X display for headed mode; on Linux defaults to ":1" (the VM's Xvfb) when DISPLAY is unset
    channel, executable_path   use the same browser build the person logged in with
    parallel_chats, stable_s, route, vars ({name} placeholders in new_chat_url, e.g. WhatsApp's {phone}),
    slow_mo_ms

Behaviour:
- Driver instances that share a user_data_dir share one Chromium (a profile can be opened only once); each
  chat is its own tab, closed by `end_chat`; the browser closes with its last chat.
- `start_chat` opens `new_chat_url` (then clicks the "new chat" control if the profile has one), confirms the
  login, waits for the message list to settle and records the assistant messages already there (the baseline).
- `send` waits (bounded) for any reply still generating, types with real keyboard input (Shift+Enter, or the
  profile's newline key, between lines), checks the text landed intact, sends with Enter or the send button and
  confirms the input cleared.
- `poll` takes one DOM snapshot. It returns assistant messages that are new or have grown, each only once it
  has been unchanged for `stable_s` while no generating indicator is visible, in page order; streaming partial
  text is never returned. `at` is the wall-clock time (IST) the message was first seen.
- Challenges (CAPTCHA, "verify you are human"), a logged-out page and missing selectors raise SetupError with
  the reason and the paths of a screenshot and an HTML snapshot saved under work_dir. The driver waits a short
  grace period for an interstitial that clears by itself, and never tries to solve or bypass a challenge.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from pa_evals.live.contracts import AgentMessage, DriverCaps
from pa_evals.live.drivers import AgentError, SetupError
from pa_evals.live.tokens import IST

PROFILES_DIR = Path(__file__).parent / "profiles"
TODO = "TODO-calibrate"
INSTALL_HINT = "uv sync --extra browser && uv run --extra browser playwright install chromium"
CALIBRATE_HINT = "python -m pa_evals.live.drivers.browser calibrate --profile {p} --user-data-dir <dir> --wait-enter"

# Generic challenge markers, extended per profile. Only visible elements count (invisible widgets are common).
CHALLENGE_SELECTORS = [
    'iframe[src*="challenges.cloudflare.com"]', "#challenge-form", "#challenge-running", "#cf-challenge-running",
    'iframe[src*="hcaptcha.com"]', 'iframe[src*="recaptcha/api2/bframe"]', 'iframe[title*="recaptcha challenge" i]',
    'iframe[src*="arkoselabs"]', 'iframe[src*="funcaptcha"]',
]
CHALLENGE_TITLES = [r"^\s*just a moment", r"attention required", r"verify you are human", r"security check",
                    r"captcha"]
# Matched against the page text only while the logged-in marker is absent (chat text may mention anything).
CHALLENGE_TEXTS = [r"verify (that )?you are (a )?human", r"are you a robot", r"i'?m not a robot",
                   r"complete the security check", r"checking (if the site connection is secure|your browser)",
                   r"press (and|&) hold", r"unusual (activity|traffic)", r"\bcaptcha\b"]


# ---------------------------------------------------------------- profiles

def _as_list(v: Any) -> Any:
    return [v] if isinstance(v, str) else ([] if v is None else v)


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Selectors(_M):
    """CSS selectors (document.querySelectorAll syntax)."""
    input: str  # the message box: textarea, input or contenteditable
    send_button: str | None = None  # required when send_with is "button"
    assistant_messages: str  # one element per assistant message, never the user's
    generating: list[str] = []  # visible while a reply is being produced (stop button, typing dots); may be empty
    new_chat: str | None = None  # clicked after load when set
    logged_in: str  # visible only to a signed-in user (the composer often works)
    logged_out: list[str] = []  # visible on the signed-out page ("Log in", "Continue with Google")
    agent_error: str | None = None  # the product's own error bubble ("Something went wrong") -> AgentError

    @field_validator("generating", "logged_out", mode="before")
    @classmethod
    def _listify(cls, v: Any) -> Any:
        return _as_list(v)


class Step(_M):
    """One popup-dismissing step. A click whose target is absent or hidden is skipped. Never types text."""
    click: str | None = None
    press: str | None = None  # a single key, e.g. "Escape"
    wait_s: float | None = None
    timeout_s: float = 2.0

    @model_validator(mode="after")
    def _one(self) -> Step:
        if sum(x is not None for x in (self.click, self.press, self.wait_s)) != 1:
            raise ValueError("a step needs exactly one of click, press, wait_s")
        return self


class Extract(_M):
    selector: str | None = None  # CSS inside each message element; several matches are joined with newlines
    mode: Literal["inner_text", "text_content"] = "inner_text"
    exclude: list[str] = []  # CSS of parts inside a message whose text is dropped (timestamps, "Copy" buttons)
    strip: list[str] = []  # regexes removed from the text (multiline)
    placeholder: list[str] = []  # regexes; a message whose whole text matches is still loading
    ignore: list[str] = []  # regexes; a message whose whole text matches is not a message at all (skipped)
    message_id_attr: str | None = None  # track messages by this attribute instead of position (virtual lists)
    order: Literal["oldest_first", "newest_first"] = "oldest_first"  # DOM order of the message list
    # without message_id_attr, a message is known by its position, or by its text (for lists that re-order or
    # virtualise rows, where positions shift; only for products that post whole messages, never streamed ones)
    key: Literal["position", "text"] = "position"


class Challenge(_M):
    selectors: list[str] = []  # added to CHALLENGE_SELECTORS
    titles: list[str] = []  # regexes added to CHALLENGE_TITLES
    texts: list[str] = []  # regexes added to CHALLENGE_TEXTS
    grace_s: float = 10.0  # an interstitial that clears by itself within this is not an error (we only wait)


class Timing(_M):
    stable_s: float = 3.0  # a message must be unchanged this long (and nothing generating) to be returned
    load_timeout_s: float = 45.0  # page load + login check
    settle_s: float = 1.5  # message count unchanged this long before the baseline is taken
    logged_out_grace_s: float = 3.0  # apps that restore a session may flash their sign-in screen
    selector_timeout_s: float = 15.0  # input / send button must appear within this
    send_confirm_s: float = 10.0  # the input must clear within this after sending
    busy_wait_s: float = 60.0  # before sending, wait this long at most for a reply still generating
    missing_reply_s: float = 20.0  # generating ended but no new message element: assistant_messages is wrong
    type_delay_ms: float = 10.0


class Caps(_M):
    new_chat_per_case: bool = True
    parallel_chats: int = 1
    proactive: bool = False


class Profile(_M):
    name: str
    route: str | None = None  # default "web:<host of new_chat_url>"
    new_chat_url: str  # may hold {var} placeholders filled from options.vars
    send_with: Literal["enter", "button"] = "enter"
    newline_key: str = "Shift+Enter"
    verify_typed: bool = True  # the input must hold the typed text (whitespace ignored) before sending
    confirm_sent: Literal["input_cleared", "none"] = "input_cleared"
    headless: bool = False
    locale: str = "en-IN"
    timezone_id: str = "Asia/Kolkata"
    viewport: dict[str, int] | None = {"width": 1280, "height": 900}  # None: the window's own size
    caps: Caps = Caps()
    selectors: Selectors
    after_load: list[Step] = []
    pre_send: list[Step] = []
    extract: Extract = Extract()
    challenge: Challenge = Challenge()
    timing: Timing = Timing()

    @model_validator(mode="after")
    def _button(self) -> Profile:
        if self.send_with == "button" and not self.selectors.send_button:
            raise ValueError("send_with: button needs selectors.send_button")
        return self

    def uncalibrated(self) -> list[str]:
        """Dotted paths of every value still marked TODO-calibrate."""
        out: list[str] = []

        def walk(v: Any, path: str) -> None:
            if isinstance(v, dict):
                for k, x in v.items():
                    walk(x, f"{path}.{k}" if path else str(k))
            elif isinstance(v, list):
                for i, x in enumerate(v):
                    walk(x, f"{path}[{i}]")
            elif isinstance(v, str) and TODO in v:
                out.append(path)

        walk(self.model_dump(), "")
        return out

    def route_name(self) -> str:
        return self.route or f"web:{urlparse(self.new_chat_url).hostname or self.name}"


def profile_names() -> list[str]:
    return sorted(p.stem for p in PROFILES_DIR.glob("*.yaml"))


def load_profile(ref: str | Path) -> tuple[Profile, str]:
    """A profile by name (drivers/profiles/<name>.yaml) or path -> (profile, short sha of the file)."""
    p = Path(ref).expanduser()
    path = p if (p.suffix in (".yaml", ".yml") or p.is_file()) else PROFILES_DIR / f"{ref}.yaml"
    if not path.is_file():
        raise SetupError(f"no browser profile {str(ref)!r} (looked for {path}); known: {profile_names()}")
    raw = path.read_bytes()
    try:
        prof = Profile.model_validate(yaml.safe_load(raw))
    except (yaml.YAMLError, ValidationError) as e:
        raise SetupError(f"browser profile {path} is invalid: {e}") from e
    return prof, hashlib.sha256(raw).hexdigest()[:8]


def fill_url(url: str, values: dict[str, Any] | None) -> str:
    values = values or {}

    def sub(m: re.Match) -> str:
        if m[1] not in values:
            raise SetupError(f"new_chat_url {url!r} needs options.vars.{m[1]}")
        return str(values[m[1]])

    return re.sub(r"\{(\w+)\}", sub, url)


# ---------------------------------------------------------------- pure stability bookkeeping

@dataclass
class _Msg:
    text: str
    changed: float  # monotonic time of the last text change
    first_seen: datetime  # wall clock, IST
    emitted: str | None = None


class StabilityTracker:
    """Which assistant messages poll() may return. Pure: no browser, so the rules are testable on their own.

    `rebase(keys)` records the messages already on the page (never returned). `update(items, generating, ...)`
    takes the current (key, text) list, oldest first, and returns (key, text, msg, kind) for messages that are
    ready: non-empty, not a placeholder, unchanged for `stable_s`, nothing generating, and new or grown since
    they were last returned. Messages are released in page order; the first one not ready holds back the rest.
    kind is "new", "continuation" (only the appended text is returned) or "revised" (full text again).
    """

    def __init__(self, stable_s: float, placeholder: list[str] | None = None, ignore: list[str] | None = None):
        self.stable_s = stable_s
        self.placeholder = [re.compile(p) for p in placeholder or []]
        self.ignore = [re.compile(p) for p in ignore or []]
        self.baseline: set[str] = set()
        self.msgs: dict[str, _Msg] = {}
        self.order: list[str] = []

    def rebase(self, keys: list[str]) -> None:
        self.baseline, self.msgs, self.order = set(keys), {}, []

    def new_keys(self, items: list[tuple[str, str]]) -> list[str]:
        return [k for k, _ in items if k not in self.baseline]

    def update(self, items: list[tuple[str, str]], generating: bool, now: float,
               wall: datetime) -> list[tuple[str, str, _Msg, str]]:
        present: dict[str, str] = {}
        for k, t in items:
            if k in self.baseline or any(p.fullmatch((t or "").strip()) for p in self.ignore):
                continue
            present[k] = t
            m = self.msgs.get(k)
            if m is None:
                self.msgs[k] = _Msg(t, now, wall)
                self.order.append(k)
            elif t != m.text:
                m.text, m.changed = t, now
        if generating:
            return []
        out: list[tuple[str, str, _Msg, str]] = []
        for k in self.order:
            if k not in present:  # gone from the page (re-rendered or virtualised away): nothing to return
                continue
            m = self.msgs[k]
            text = m.text.strip()
            if text and any(p.fullmatch(text) for p in self.placeholder):
                break  # still loading
            if now - m.changed < self.stable_s:
                break  # still changing (an empty bubble may be about to fill)
            if not text or m.text == m.emitted:
                continue  # nothing to return: an image-only bubble, or already returned
            if m.emitted is None:
                out.append((k, m.text, m, "new"))
            elif m.text.startswith(m.emitted):
                out.append((k, m.text[len(m.emitted):].strip(), m, "continuation"))
            else:
                out.append((k, m.text, m, "revised"))
            m.emitted = m.text
        return out


def _squash(s: str) -> str:
    return re.sub(r"[\s​‌‍﻿]+", "", s or "")


# ---------------------------------------------------------------- shared browsers (one per profile dir)

@dataclass
class _Session:
    loop: Any
    pw: Any
    context: Any
    refs: int = 0
    spare: list[Any] = field(default_factory=list)
    browser: Any = None  # set when attached over CDP to a Chrome the user started (never closed by us)


_SESSIONS: dict[str, _Session] = {}
_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _launch_options(user_data_dir: Path, prof: Profile, *, headless: bool, display: str | None,
                    channel: str | None, executable_path: str | None, slow_mo_ms: float,
                    cdp_url: str | None = None) -> dict[str, Any]:
    if cdp_url:  # attach to a normal Chrome window the user started and logged in to (see module doc)
        return {"cdp_url": cdp_url}
    kw: dict[str, Any] = {"user_data_dir": str(user_data_dir), "headless": headless, "locale": prof.locale,
                          "timezone_id": prof.timezone_id}
    if prof.viewport:
        kw["viewport"] = dict(prof.viewport)
    else:
        kw["no_viewport"] = True
    if channel:
        kw["channel"] = channel
    if executable_path:
        kw["executable_path"] = executable_path
    if slow_mo_ms:
        kw["slow_mo"] = slow_mo_ms
    if not headless:
        disp = display or (":1" if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") else None)
        if disp:
            kw["env"] = {**os.environ, "DISPLAY": disp}
    return kw


async def _acquire(kw: dict[str, Any]) -> tuple[str, Any]:
    """A new tab in the (possibly shared) persistent context for kw['user_data_dir']."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        raise SetupError(f"playwright is not installed: {INSTALL_HINT}") from e
    loop = asyncio.get_running_loop()
    key = f"cdp:{kw['cdp_url']}" if "cdp_url" in kw else str(Path(kw["user_data_dir"]).resolve())
    lock = _LOCKS.setdefault((id(loop), key), asyncio.Lock())
    async with lock:
        s = _SESSIONS.get(key)
        if s is not None and (s.loop is not loop or s.loop.is_closed()):
            _SESSIONS.pop(key, None)  # left over from another event loop; it cannot be used from this one
            s = None
        if s is None:
            pw = await async_playwright().start()
            if "cdp_url" in kw:
                try:
                    browser = await pw.chromium.connect_over_cdp(kw["cdp_url"])
                except Exception as e:
                    await pw.stop()
                    raise SetupError(f"could not attach to Chrome at {kw['cdp_url']} (is the eval Chrome window "
                                     f"open?): {type(e).__name__}: {str(e)[:200]}") from e
                if not browser.contexts:
                    await pw.stop()
                    raise SetupError(f"the Chrome at {kw['cdp_url']} has no window open")
                s = _Session(loop, pw, browser.contexts[0], browser=browser)
            else:
                try:
                    ctx = await pw.chromium.launch_persistent_context(**kw)
                except Exception as e:
                    await pw.stop()
                    raise _launch_error(e, kw) from e
                s = _Session(loop, pw, ctx, spare=[p for p in ctx.pages if p.url == "about:blank"])
            _SESSIONS[key] = s
        s.refs += 1
        try:
            page = s.spare.pop() if s.spare else await s.context.new_page()
        except Exception:
            s.refs -= 1
            raise
    return key, page


async def _release(key: str, page: Any) -> None:
    """Close the tab; the last tab closes the browser. Under the same lock as _acquire, so a chat starting on
    this profile meanwhile waits for the old browser to exit instead of hitting the profile lock."""
    async with _LOCKS.setdefault((id(asyncio.get_running_loop()), key), asyncio.Lock()):
        s = _SESSIONS.get(key)
        try:
            if page is not None and not page.is_closed():
                await page.close()
        except Exception:
            pass
        if s is None:
            return
        s.refs -= 1
        if s.refs <= 0:
            _SESSIONS.pop(key, None)
            try:
                if s.browser is None:
                    await s.context.close()
                # attached Chrome: only our tabs were closed above; the user's window and logins stay
            finally:
                await s.pw.stop()


def _launch_error(e: Exception, kw: dict[str, Any]) -> SetupError:
    msg = str(e)
    low = msg.lower()
    if "executable doesn't exist" in low or "browsertype.launch" in low and "install" in low:
        return SetupError(f"Playwright's Chromium is not installed: run `uv run --extra browser playwright "
                          f"install chromium` ({msg.splitlines()[0][:200]})")
    if "singleton" in low or "already in use" in low or "profile appears to be in use" in low:
        return SetupError(f"browser profile {kw['user_data_dir']} is in use by another browser (close any "
                          f"calibrate or login window on it): {msg[:200]}")
    if "display" in low or "x server" in low:
        return SetupError(f"headed browser has no display (DISPLAY={kw.get('env', {}).get('DISPLAY')!r}); start "
                          f"Xvfb :1 or set options.display / headless: {msg[:200]}")
    return SetupError(f"could not launch the browser on {kw['user_data_dir']}: {type(e).__name__}: {msg[:300]}")


# ---------------------------------------------------------------- DOM snapshot (one evaluate per poll)

_SNAP_JS = r"""
(a) => {
  const vis = (e) => {
    if (!e || !e.isConnected) return false;
    const r = e.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(e);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const all = (root, sel) => {
    if (!sel) return [];
    try { return Array.from(root.querySelectorAll(sel)); }
    catch (err) { throw new Error('bad CSS selector ' + JSON.stringify(sel) + ': ' + err.message); }
  };
  const anyVis = (sels) => sels.some((s) => all(document, s).some(vis));
  // text inside shadow roots (Duet renders a code block in <diffs-container>'s shadow root, 13 Dec): innerText skips it
  const shadowText = (e) => Array.from(e.querySelectorAll('*')).filter((n) => n.shadowRoot)
    .map((n) => Array.from(n.shadowRoot.children).filter((c) => !['STYLE', 'SCRIPT', 'TEMPLATE', 'LINK'].includes(c.tagName))
      .map((c) => c.innerText || c.textContent || '').join('\n')).join('\n');
  const raw = (e) => {
    const t = (a.mode === 'text_content' ? e.textContent : e.innerText) || '';
    const s = shadowText(e);
    return s.trim() ? t + '\n' + s : t;
  };
  const textOf = (el) => {
    const parts = a.sub ? all(el, a.sub) : [el];
    let t = parts.map(raw).join('\n');
    for (const ex of a.exclude) for (const c of all(el, ex)) {
      const ct = raw(c);
      if (ct.trim()) { const i = t.lastIndexOf(ct); if (i >= 0) t = t.slice(0, i) + t.slice(i + ct.length); }
    }
    return t;
  };
  const msgs = all(document, a.messages).map((el) => ({text: textOf(el), id: a.idAttr ? el.getAttribute(a.idAttr) : null}));
  const loggedIn = all(document, a.loggedIn).some(vis);
  return {
    msgs,
    loggedIn,
    generating: anyVis(a.generating),
    loggedOut: anyVis(a.loggedOut),
    challengeSel: a.challenge.filter((s) => all(document, s).some(vis)),
    errs: a.agentError ? all(document, a.agentError).filter(vis).map((e) => (e.innerText || '').trim()) : [],
    title: document.title || '',
    body: a.wantBody && !loggedIn && document.body ? (document.body.innerText || '').slice(0, 20000) : '',
    url: location.href,
  };
}
"""


# ---------------------------------------------------------------- the driver

class BrowserChatDriver:
    def __init__(self, agent: str, profile: Profile, *, user_data_dir: Path | str, work_dir: Path | str,
                 profile_sha: str = "", headless: bool | None = None, display: str | None = None,
                 channel: str | None = None, executable_path: str | None = None, parallel_chats: int | None = None,
                 stable_s: float | None = None, route: str | None = None, vars: dict[str, Any] | None = None,
                 slow_mo_ms: float = 0, cdp_url: str | None = None, type_delay_ms: float | None = None):
        self.cdp_url = cdp_url
        self._type_delay_ms = type_delay_ms  # per-run override (long text-suite messages: 0 types them at once)
        self.agent, self.profile, self.profile_sha = agent, profile, profile_sha
        self.user_data_dir = Path(user_data_dir).expanduser()
        self.work_dir = Path(work_dir)
        self.headless = profile.headless if headless is None else bool(headless)
        self.display, self.channel, self.executable_path = display, channel, executable_path
        self.slow_mo_ms = slow_mo_ms
        self.vars = dict(vars or {})
        self.route = route or profile.route_name()
        caps = profile.caps.model_copy()
        if parallel_chats is not None:
            caps.parallel_chats = int(parallel_chats)
        self.caps = DriverCaps(**caps.model_dump())
        self.timing = profile.timing.model_copy()
        if stable_s is not None:
            self.timing.stable_s = float(stable_s)
        if type_delay_ms is not None:
            self.timing.type_delay_ms = float(type_delay_ms)
        ch = profile.challenge
        self._ch_selectors = CHALLENGE_SELECTORS + list(ch.selectors)
        self._ch_titles = [re.compile(p, re.I) for p in CHALLENGE_TITLES + list(ch.titles)]
        self._ch_texts = [re.compile(p, re.I) for p in CHALLENGE_TEXTS + list(ch.texts)]
        self._strip = [re.compile(p, re.M) for p in profile.extract.strip]
        self.version = ""
        self.last_artifacts: tuple[Path | None, Path | None] | None = None
        self._checked = False
        self._url = ""
        self._key: str | None = None
        self._page: Any = None
        self._case = ""
        self._tracker = StabilityTracker(self.timing.stable_s, profile.extract.placeholder, profile.extract.ignore)
        self._err_seen = 0
        self._since: dict[str, float] = {}  # condition -> first seen (monotonic), for grace periods in poll
        self._awaiting = False
        self._keys_at_send: set[str] = set()
        self._gen_seen = False
        self._gen_cleared: float | None = None
        self._log: list[str] = []

    # ---------------------------------------------------------------- helpers

    def _note(self, msg: str) -> None:
        self._log.append(f"{datetime.now(IST).isoformat()} {msg}")

    def drain_log(self) -> list[str]:
        out, self._log = self._log, []
        return out

    def preflight(self) -> None:
        """Pure checks, no browser: the profile is calibrated, Playwright imports, the profile dir exists."""
        bad = self.profile.uncalibrated()
        if bad:
            raise SetupError(f"browser profile {self.profile.name!r} is not calibrated ({TODO}: {', '.join(bad)}); "
                             f"fill them from `{CALIBRATE_HINT.format(p=self.profile.name)}`")
        if not self.user_data_dir.is_dir():
            raise SetupError(f"browser profile dir {self.user_data_dir} does not exist: log in once with "
                             f"`{CALIBRATE_HINT.format(p=self.profile.name).replace('<dir>', str(self.user_data_dir))}`")
        self._url = fill_url(self.profile.new_chat_url, self.vars)
        try:
            from importlib.metadata import version as pkg_version

            import playwright  # noqa: F401
            pw_version = pkg_version("playwright")
        except ImportError as e:
            raise SetupError(f"playwright is not installed: {INSTALL_HINT}") from e
        self.version = f"{self.route} profile={self.profile.name}@{self.profile_sha} playwright={pw_version}"
        self._checked = True

    def _launch_kw(self) -> dict[str, Any]:
        return _launch_options(self.user_data_dir, self.profile, headless=self.headless, display=self.display,
                               channel=self.channel, executable_path=self.executable_path,
                               slow_mo_ms=self.slow_mo_ms, cdp_url=self.cdp_url)

    async def _capture(self, label: str) -> str:
        """Screenshot + HTML of the current page for triage. Never raises."""
        page = self._page
        if page is None:
            return "no page to capture"
        try:
            if page.is_closed():
                return "page closed, nothing captured"
        except Exception:
            return "page unavailable, nothing captured"
        d = self.work_dir / "browser-errors"
        shot: Path | None = None
        html: Path | None = None
        try:
            d.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{self.agent}-{self._case}-{label}")
            stem = d / f"{datetime.now(IST):%Y%m%d-%H%M%S-%f}-{safe}"
            shot, html = stem.with_suffix(".png"), stem.with_suffix(".html")
            try:
                await asyncio.wait_for(page.screenshot(path=str(shot)), 20)
            except Exception as e:
                self._note(f"screenshot failed: {e!r}")
                shot = None
            try:
                html.write_text(await asyncio.wait_for(page.content(), 20), encoding="utf-8")
            except Exception as e:
                self._note(f"html snapshot failed: {e!r}")
                html = None
        except Exception as e:  # e.g. work_dir not writable
            self._note(f"capture failed: {e!r}")
        self.last_artifacts = (shot, html)
        return f"screenshot: {shot}, html: {html}"

    async def _run(self, op: str, fn: Any) -> Any:
        """Run one Driver step; any failure saves a screenshot + HTML and names them in the error."""
        try:
            return await fn()
        except (SetupError, AgentError) as e:
            where = await self._capture(op)
            self._note(f"{op} {type(e).__name__}: {e} ({where})")
            err = type(e)(f"{e} ({where})")
            err.screenshot = self.last_artifacts[0] if self.last_artifacts else None  # type: ignore[attr-defined]
            raise err from e
        except Exception as e:  # Playwright errors, crashed tab, ...: the harness's problem, never the agent's
            where = await self._capture(op)
            self._note(f"{op} failed: {e!r} ({where})")
            err = SetupError(f"browser {op} failed: {type(e).__name__}: {str(e)[:400]} ({where})")
            err.screenshot = self.last_artifacts[0] if self.last_artifacts else None  # type: ignore[attr-defined]
            raise err from e

    def _need_page(self) -> Any:
        if self._page is None:
            raise SetupError("send() before start_chat()")
        return self._page

    async def _snap(self, want_body: bool = False) -> dict[str, Any]:
        sel, ex = self.profile.selectors, self.profile.extract
        return await self._need_page().evaluate(_SNAP_JS, {
            "messages": sel.assistant_messages, "sub": ex.selector, "mode": ex.mode, "exclude": ex.exclude,
            "idAttr": ex.message_id_attr, "loggedIn": sel.logged_in, "generating": sel.generating,
            "loggedOut": sel.logged_out, "challenge": self._ch_selectors, "agentError": sel.agent_error,
            "wantBody": want_body})

    def _clean(self, text: str) -> str:
        t = (text or "").replace("\r\n", "\n").replace(" ", " ")
        for rx in self._strip:
            t = rx.sub("", t)
        t = "\n".join(line.rstrip() for line in t.split("\n"))
        return re.sub(r"\n{3,}", "\n\n", t).strip()

    def _items(self, snap: dict[str, Any]) -> list[tuple[str, str]]:
        msgs = list(snap["msgs"])
        if self.profile.extract.order == "newest_first":
            msgs.reverse()
        out, seen = [], {}
        for i, m in enumerate(msgs):
            text = self._clean(m["text"])
            if m.get("id"):
                k = f"id:{m['id']}"
            elif self.profile.extract.key == "text":
                n = seen[text] = seen.get(text, 0) + 1
                k = f"t:{n}:{text}"
            else:
                k = f"#{i}"
            out.append((k, text))
        return out

    def _challenge(self, snap: dict[str, Any], use_body: bool) -> str | None:
        if snap["challengeSel"]:
            return f"challenge element {snap['challengeSel'][0]!r} is showing"
        if snap["loggedIn"]:  # titles and text may come from the chat itself ("Bank security check")
            return None
        for rx in self._ch_titles:
            if rx.search(snap["title"]):
                return f"challenge page (title {snap['title'][:80]!r})"
        if use_body:
            for rx in self._ch_texts:
                if m := rx.search(snap["body"]):
                    return f"challenge page (text {m.group(0)!r})"
        return None

    def _held(self, cond: str, on: bool, now: float) -> float:
        """Seconds `cond` has been continuously true (0 when false)."""
        if not on:
            self._since.pop(cond, None)
            return 0.0
        return now - self._since.setdefault(cond, now)

    def _challenge_error(self, why: str) -> SetupError:
        return SetupError(f"{why} for {self.route}: a person must clear it in the browser desktop (noVNC) or move "
                          f"this route to the Mac; the driver never solves or bypasses challenges")

    async def _steps(self, steps: list[Step], label: str) -> None:
        page = self._need_page()
        for st in steps:
            try:
                if st.click:
                    loc = page.locator(st.click).first
                    if await loc.is_visible():
                        await loc.click(timeout=st.timeout_s * 1000)
                        self._note(f"{label}: clicked {st.click!r}")
                elif st.press:
                    await page.keyboard.press(st.press)
                elif st.wait_s:
                    await asyncio.sleep(st.wait_s)
            except Exception as e:  # a popup that vanished mid-click is not an error
                self._note(f"{label}: step {st.model_dump(exclude_none=True)} skipped: {e!r}")

    async def _await_login(self) -> dict[str, Any]:
        """Wait for the logged-in marker. Fails fast (after its grace period) on a challenge, then on the logged-out
        marker, then on the timeout (the marker never appeared)."""
        t = self.timing
        start = time.monotonic()
        since: dict[str, float] = {}
        while True:
            snap = await self._snap(want_body=True)
            now = time.monotonic()
            chal = self._challenge(snap, use_body=True)
            out = snap["loggedOut"] and not snap["loggedIn"]
            for cond, on in (("challenge", bool(chal)), ("logged_out", out)):
                if on:
                    since.setdefault(cond, now)
                else:
                    since.pop(cond, None)
            if chal and now - since["challenge"] >= self.profile.challenge.grace_s:
                raise self._challenge_error(chal)
            if not chal and snap["loggedIn"]:
                return snap
            if out and now - since["logged_out"] >= t.logged_out_grace_s:
                raise SetupError(f"logged out: {self.route} shows its signed-out page (selectors.logged_out "
                                 f"{self.profile.selectors.logged_out}) in {self.user_data_dir}; log in again with "
                                 f"`{CALIBRATE_HINT.format(p=self.profile.name)}`")
            if now - start >= t.load_timeout_s:
                if chal:
                    raise self._challenge_error(chal)
                raise SetupError(f"login check selector {self.profile.selectors.logged_in!r} not found within "
                                 f"{t.load_timeout_s:.0f}s at {snap['url']}: the profile is logged out or the "
                                 f"selectors need calibration")
            await asyncio.sleep(0.25)

    async def _settle(self) -> dict[str, Any]:
        """Wait until the number of assistant messages stops changing (history loads lazily)."""
        t = self.timing
        start = time.monotonic()
        snap = await self._snap()
        n, since = len(snap["msgs"]), time.monotonic()
        while time.monotonic() - since < t.settle_s and time.monotonic() - start < t.load_timeout_s:
            await asyncio.sleep(0.25)
            snap = await self._snap()
            if len(snap["msgs"]) != n:
                n, since = len(snap["msgs"]), time.monotonic()
        return snap

    async def _wait_visible(self, selector: str, what: str) -> Any:
        loc = self._need_page().locator(selector).first
        try:
            await loc.wait_for(state="visible", timeout=self.timing.selector_timeout_s * 1000)
        except Exception as e:
            snap = await self._snap(want_body=True)
            if chal := self._challenge(snap, use_body=True):
                raise self._challenge_error(chal) from e
            if snap["loggedOut"] and not snap["loggedIn"]:
                raise SetupError(f"logged out: {self.route} shows its signed-out page") from e
            raise SetupError(f"{what} selector {selector!r} not found within {self.timing.selector_timeout_s:.0f}s "
                             f"at {snap['url']}: recalibrate the {self.profile.name} profile") from e
        return loc

    @staticmethod
    async def _box_text(loc: Any) -> str:
        return await loc.evaluate(
            "e => (e.tagName === 'TEXTAREA' || e.tagName === 'INPUT') ? e.value : (e.innerText || '')")

    # ---------------------------------------------------------------- Driver

    async def start_chat(self, lane_id: str, world_id: str, case_id: str) -> None:
        await self._close()
        self._case = case_id
        if not self._checked:
            self.preflight()
        try:
            await self._run("start_chat", lambda: self._start(lane_id, world_id, case_id))
        except BaseException:
            await self._close()  # the runner calls end_chat only after a successful start_chat
            raise

    async def _start(self, lane_id: str, world_id: str, case_id: str) -> None:
        self._key, self._page = await _acquire(self._launch_kw())
        page = self._page
        for attempt in range(3):  # a SPA that redirects or re-mounts can abort the first navigation
            try:
                await page.goto(self._url, wait_until="domcontentloaded", timeout=self.timing.load_timeout_s * 1000)
                break
            except Exception as e:
                if attempt == 2 or "ERR_ABORTED" not in str(e) and "detached" not in str(e):
                    raise
                self._note(f"navigation retry {attempt + 1}: {str(e)[:120]}")
                await asyncio.sleep(3)
        await self._steps(self.profile.after_load, "after_load")
        await self._await_login()
        if self.profile.selectors.new_chat:
            loc = await self._wait_visible(self.profile.selectors.new_chat, "new_chat")
            await loc.click()
            self._note(f"clicked new chat {self.profile.selectors.new_chat!r}")
            await self._await_login()
        snap = await self._settle()
        items = self._items(snap)
        if not items and not self.caps.new_chat_per_case:
            # one continuous thread always has history: an empty list means it has not rendered yet, and a zero
            # baseline would record the whole history as this case's first reply (seen 13 Dec, mail run)
            for _ in range(10):
                await asyncio.sleep(2)
                snap = await self._settle()
                items = self._items(snap)
                if items:
                    break
            self._note(f"baseline was 0 on a continuous thread; re-settled to {len(items)}")
        self._tracker.rebase([k for k, _ in items])
        self._err_seen, self._since = len(snap["errs"]), {}
        self._awaiting, self._gen_seen, self._gen_cleared = False, False, None
        if self.version and "browser=" not in self.version:
            try:
                ua = await page.evaluate("navigator.userAgent")
                if m := re.search(r"(?:Headless)?Chrome/([\d.]+)", ua):
                    self.version += f" browser=chromium/{m[1]}"
            except Exception:
                pass
        self._note(f"start_chat lane={lane_id} world={world_id} case={case_id} url={snap['url']} "
                   f"baseline={len(items)} headless={self.headless} route={self.route}")

    async def send(self, text: str) -> None:
        await self._run("send", lambda: self._send(text))

    async def _send(self, text: str) -> None:
        page = self._need_page()
        t, sel = self.timing, self.profile.selectors
        start = time.monotonic()  # a reply still generating: Claude and ChatGPT swap send for stop meanwhile
        while (snap := await self._snap())["generating"] and time.monotonic() - start < t.busy_wait_s:
            await asyncio.sleep(0.5)
        if snap["generating"]:
            self._note(f"still generating after {t.busy_wait_s:.0f}s; sending anyway")
        await self._steps(self.profile.pre_send, "pre_send")
        box = await self._wait_visible(sel.input, "input")
        await box.click()
        if _squash(await self._box_text(box)):  # a leftover draft
            await page.keyboard.press("ControlOrMeta+A")
            await page.keyboard.press("Backspace")
        for i, line in enumerate(re.split(r"\r?\n", text)):  # never type "\n": it would press Enter
            if i:
                await page.keyboard.press(self.profile.newline_key)
            if line:
                await page.keyboard.type(line, delay=t.type_delay_ms)
        if self.profile.verify_typed:
            got = await self._box_text(box)
            # rich inputs turn some leading "- " into list bullets (ChatGPT, 13 Dec): some dashes vanish, the text
            # does not, so compare without dash, star and bullet characters as well
            nodash = lambda x: re.sub(r"[-*•]", "", _squash(x))  # noqa: E731
            if _squash(got) != _squash(text) and nodash(got) != nodash(text):
                raise SetupError(f"typed text did not land intact in {sel.input!r}: typed {len(text)} chars, the "
                                 f"input holds {got[:160]!r}")
        before = await self._snap()
        if self.profile.send_with == "button":
            btn = await self._wait_visible(sel.send_button or "", "send_button")
            await btn.click()
        else:
            await page.keyboard.press("Enter")
        if self.profile.confirm_sent == "input_cleared":
            start = time.monotonic()
            while _squash(await self._box_text(box)):
                if time.monotonic() - start >= t.send_confirm_s:
                    raise SetupError(f"message did not send: the input still holds the text "
                                     f"{t.send_confirm_s:.0f}s after {self.profile.send_with}")
                await asyncio.sleep(0.2)
        self._keys_at_send = {k for k, _ in self._items(before)}
        self._awaiting, self._gen_seen, self._gen_cleared = True, False, None
        self._note(f"sent {len(text)} chars via {self.profile.send_with}")

    async def poll(self) -> list[AgentMessage]:
        if self._page is None:
            return []
        return await self._run("poll", self._poll)

    async def _poll(self) -> list[AgentMessage]:
        snap = await self._snap()
        now, wall = time.monotonic(), datetime.now(IST)
        chal = self._challenge(snap, use_body=False)
        if self._held("challenge", bool(chal), now) >= self.profile.challenge.grace_s and chal:
            raise self._challenge_error(chal)
        out = snap["loggedOut"] and not snap["loggedIn"]
        if self._held("logged_out", out, now) >= self.timing.logged_out_grace_s and out:
            raise SetupError(f"logged out mid-chat: {self.route} shows its signed-out page")
        if len(snap["errs"]) > self._err_seen:
            self._err_seen = len(snap["errs"])
            raise AgentError(f"{self.route} showed an error: {snap['errs'][-1][:300]!r}")
        items = self._items(snap)
        ready = self._tracker.update(items, snap["generating"], now, wall)
        if self._awaiting:  # the product generated something, yet no element matched assistant_messages
            if any(k not in self._keys_at_send for k in self._tracker.new_keys(items)):
                self._awaiting = False
            elif snap["generating"]:
                self._gen_seen, self._gen_cleared = True, None
            elif self._gen_seen:
                self._gen_cleared = self._gen_cleared or now
                if now - self._gen_cleared >= self.timing.missing_reply_s:
                    self._awaiting = False
                    raise SetupError(f"the product finished generating but no new element matched "
                                     f"selectors.assistant_messages {self.profile.selectors.assistant_messages!r} "
                                     f"for {self.timing.missing_reply_s:.0f}s: recalibrate {self.profile.name}")
        msgs = []
        for key, text, m, kind in ready:
            at = m.first_seen if kind == "new" else wall
            meta = {"route": self.route, "key": key, "first_seen": m.first_seen.isoformat(),
                    "returned_at": wall.isoformat(), "kind": kind}
            self._note(f"recv {kind} key={key} {text[:80]!r}")
            msgs.append(AgentMessage(text=text, at=at, meta=meta))
        return msgs

    async def _close(self) -> None:
        key, page, self._key, self._page = self._key, self._page, None, None
        if key is not None:
            try:
                await _release(key, page)
            except Exception as e:
                self._note(f"closing the browser failed: {e!r}")

    async def end_chat(self) -> None:
        await self._close()
        self._note(f"end_chat case={self._case}")

    async def aclose(self) -> None:
        await self._close()


_OPTION_KEYS = {"profile", "user_data_dir", "headless", "display", "channel", "executable_path", "parallel_chats",
                "stable_s", "route", "vars", "slow_mo_ms", "cdp_url", "type_delay_ms"}


def make(agent: str, options: dict[str, Any], world_root: Path | str, work_dir: Path | str) -> BrowserChatDriver:
    """The factory for agents.<name>.options. `world_root` is unused: web products reach the world themselves."""
    opts = dict(options or {})
    if unknown := sorted(set(opts) - _OPTION_KEYS):
        raise SetupError(f"unknown browser driver options for {agent}: {unknown} (known: {sorted(_OPTION_KEYS)})")
    for k in ("profile", "user_data_dir"):
        if not opts.get(k):
            raise SetupError(f"agents.{agent}.options.{k} is not set (browser driver)")
    prof, sha = load_profile(opts.pop("profile"))
    return BrowserChatDriver(agent, prof, profile_sha=sha, work_dir=work_dir, **opts)


# ---------------------------------------------------------------- calibrate (read-only)

_CALIBRATE_JS = r"""
(a) => {
  const vis = (e) => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const clip = (s, n) => (s || '').replace(/\s+/g, ' ').trim().slice(0, n);
  const txt = (e, n) => clip(e.innerText || e.textContent, n);
  const ATTRS = ['id', 'name', 'type', 'role', 'placeholder', 'aria-label', 'aria-live', 'aria-busy', 'title',
                 'data-testid', 'contenteditable', 'disabled', 'tabindex'];
  const info = (e) => {
    const o = {tag: e.tagName.toLowerCase()};
    for (const k of ATTRS) { const v = e.getAttribute(k); if (v !== null) o[k] = clip(v, 80); }
    const cls = clip(e.getAttribute('class'), 120); if (cls) o.class = cls;
    for (const k of e.getAttributeNames()) if (k.startsWith('data-') && k !== 'data-testid') o[k] = clip(e.getAttribute(k), 60);
    o.visible = vis(e);
    o.css = suggest(e);
    return o;
  };
  const q = (s) => s.replace(/"/g, '\\"');
  const suggest = (e) => {
    const tag = e.tagName.toLowerCase();
    const tid = e.getAttribute('data-testid'); if (tid) return `[data-testid="${q(tid)}"]`;
    if (e.id && !/\d{4,}|:/.test(e.id)) return `#${CSS.escape(e.id)}`;
    for (const k of ['aria-label', 'placeholder', 'name', 'role', 'title'])
      { const v = e.getAttribute(k); if (v) return `${tag}[${k}="${q(v)}"]`; }
    for (const k of e.getAttributeNames()) if (k.startsWith('data-')) return `${tag}[${k}]`;
    const cls = (e.getAttribute('class') || '').split(/\s+/).filter((c) => c && !/\d{3,}|^css-|^r-/.test(c));
    return cls.length ? `${tag}.${cls.slice(0, 2).map((c) => CSS.escape(c)).join('.')}` : tag;
  };
  const uniq = (els) => Array.from(new Set(els));
  const $$ = (s) => { try { return Array.from(document.querySelectorAll(s)); } catch (err) { return []; } };

  const inputs = uniq($$('textarea, input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=file]), [contenteditable]:not([contenteditable=false]), [role=textbox]'))
    .slice(0, 30).map((e) => ({...info(e), value_len: (e.value !== undefined ? e.value : (e.innerText || '')).length}));

  const SEND = /send|submit|arrow|bhej|भेज|stop|cancel|new chat|new conversation|start new|compose/i;
  const clickable = uniq($$('button, [role=button], input[type=submit], a[href], [tabindex]:not([tabindex="-1"])'))
    .filter((e) => vis(e));
  const label = (e) => clip(e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || e.value || e.getAttribute('data-testid') || '', 60);
  const buttons = clickable.map((e) => ({...info(e), label: label(e), send_like: SEND.test(label(e) + ' ' + (e.getAttribute('data-testid') || ''))}))
    .sort((x, y) => (y.send_like - x.send_like)).slice(0, 60);

  const containers = uniq($$('[role=log], [role=list], [role=feed], [role=main], [role=region], [role=grid], [role=listitem], [role=article], [aria-live], main, [data-testid*="message" i], [data-testid*="chat" i], [data-testid*="conversation" i], [data-testid*="turn" i]'))
    .slice(0, 50).map((e) => ({...info(e), children: e.children.length, text_len: (e.innerText || '').length, last_text: txt(e.lastElementChild || e, 160)}));

  // Repeated sibling elements with text: the likely message items.
  const sig = (e) => [e.tagName, (e.getAttribute('class') || '').split(/\s+/).filter((c) => c && !/\d{3,}/.test(c)).sort().join('.'),
    e.getAttribute('role') || '', e.getAttribute('data-testid') || '',
    e.getAttributeNames().filter((k) => k.startsWith('data-') && k !== 'data-testid').sort().join(',')].join('|');
  const groups = [];
  for (const p of document.body ? document.body.querySelectorAll('*') : []) {
    if (p.children.length < 2) continue;
    const by = new Map();
    for (const c of p.children) { if (!(c.innerText || '').trim()) continue; const k = sig(c); by.set(k, (by.get(k) || []).concat([c])); }
    for (const [k, els] of by) if (els.length >= 2) groups.push({parent: suggest(p), parent_role: p.getAttribute('role'),
      signature: k, count: els.length, item_css: suggest(els[0]), sample_attrs: info(els[els.length - 1]),
      last_texts: els.slice(-3).map((e) => txt(e, 300)), score: els.length * Math.min(200, (els[els.length - 1].innerText || '').length)});
  }
  groups.sort((x, y) => y.score - x.score);

  const KNOWN = ['[data-message-author-role]', '[data-message-author-role="assistant"]', '[data-testid*="message" i]',
    '[data-testid*="turn" i]', '[class*="message" i]', '[role="listitem"]', '[role="article"]', '[aria-roledescription]',
    '.message-in', '.message-out', '[data-id]', '[data-pre-plain-text]'];
  const known = KNOWN.map((s) => { const els = $$(s); return {css: s, count: els.length, visible: els.filter(vis).length,
    last_texts: els.slice(-3).map((e) => txt(e, 300))}; }).filter((k) => k.count);

  const testids = {}; for (const e of $$('[data-testid]')) { const k = e.getAttribute('data-testid'); testids[k] = (testids[k] || 0) + 1; }
  const LOGIN = /log ?in|sign ?in|sign up|continue with google|get started|use here|scan the qr|link a device/i;
  const login_hints = clickable.concat($$('h1, h2, h3, p')).filter((e) => LOGIN.test(txt(e, 120))).slice(0, 15).map((e) => ({...info(e), text: txt(e, 120)}));
  const GEN = /stop|cancel|interrupt|typing|loading|thinking|generating/i;
  const generating_hints = uniq($$('[aria-busy=true], [role=progressbar], [class*="typing" i], [class*="loading" i], [class*="spinner" i], [class*="dots" i], [data-testid*="stop" i], button'))
    .filter((e) => e.matches('[aria-busy=true], [role=progressbar]') || GEN.test(label(e) + ' ' + (e.getAttribute('class') || '') + ' ' + (e.getAttribute('data-testid') || '')))
    .slice(0, 20).map((e) => ({...info(e), label: label(e)}));

  const prof = {};
  for (const [k, s] of Object.entries(a.profile)) { const els = $$(s); prof[k] = {css: s, count: els.length, visible: els.filter(vis).length,
    last_texts: els.slice(-2).map((e) => txt(e, 200))}; }
  const challenge = a.challenge.filter((s) => $$(s).some(vis));
  return {url: location.href, title: document.title, inputs, buttons, containers, message_groups: groups.slice(0, 12),
    known_patterns: known, testids, login_hints, generating_hints, profile_selectors: prof, challenge_elements: challenge,
    body_text_tail: clip((document.body && document.body.innerText) || '', 100000).slice(-1500)};
}
"""


def _report_text(prof: Profile, d: dict[str, Any]) -> str:
    out = [f"calibrate report: profile {prof.name}", f"url: {d['url']}", f"title: {d['title']!r}",
           f"challenge elements visible: {d['challenge_elements'] or 'none'}", ""]

    def row(e: dict[str, Any], extra: str = "") -> str:
        bits = [f"{k}={e[k]!r}" for k in ("role", "aria-label", "placeholder", "data-testid", "contenteditable")
                if k in e]
        return f"  {e['css']:<50} {'visible' if e.get('visible') else 'hidden '} {' '.join(bits)} {extra}".rstrip()

    out.append("profile selectors as they match this page:")
    for k, v in d["profile_selectors"].items():
        out.append(f"  {k:<20} {v['css']!r}: {v['count']} match, {v['visible']} visible {v['last_texts']}")
    out += ["", "input candidates (selectors.input):"]
    out += [row(e, f"value_len={e.get('value_len')}") for e in d["inputs"]] or ["  none"]
    out += ["", "buttons (send-like first; selectors.send_button / new_chat / generating):"]
    out += [row(e, f"label={e['label']!r}{' SEND-LIKE' if e['send_like'] else ''}") for e in d["buttons"][:30]]
    out += ["", "generating-indicator candidates:"]
    out += [row(e, f"label={e['label']!r}") for e in d["generating_hints"]] or ["  none (send a message in a "
                                                                               "second window and rerun mid-reply)"]
    out += ["", "message containers (role / aria):"]
    out += [row(e, f"children={e['children']} last={e['last_text']!r}") for e in d["containers"]] or ["  none"]
    out += ["", "repeated message-like elements (selectors.assistant_messages), best first:"]
    for g in d["message_groups"]:
        out.append(f"  x{g['count']:<3} item {g['item_css']!r} in {g['parent']!r} (role {g['parent_role']})")
        out += [f"        {t!r}" for t in g["last_texts"]]
    out += ["", "known patterns:"]
    for k in d["known_patterns"]:
        out.append(f"  {k['css']:<40} {k['count']} ({k['visible']} visible) last: {k['last_texts']}")
    out += ["", "login hints (selectors.logged_out):"]
    out += [row(e, f"text={e['text']!r}") for e in d["login_hints"]] or ["  none"]
    top = sorted(d["testids"].items(), key=lambda kv: -kv[1])[:60]
    out += ["", "data-testid inventory:", "  " + ", ".join(f"{k}x{n}" for k, n in top) if top else "  none"]
    out += ["", "page text (tail):", d["body_text_tail"]]
    return "\n".join(out) + "\n"


async def calibrate(profile_ref: str | Path, user_data_dir: Path | str, *, url: str | None = None,
                    vars: dict[str, Any] | None = None, wait_s: float = 8.0, wait_enter: bool = False,
                    out: Path | str | None = None, headless: bool | None = None, display: str | None = None,
                    channel: str | None = None, executable_path: str | None = None,
                    cdp_url: str | None = None) -> Path:
    """Open the page in the existing profile and write a report of candidate selectors. Read-only: navigation and
    DOM reads only; nothing is clicked, focused, typed or sent. Returns the report folder."""
    prof, _ = load_profile(profile_ref)
    target = url or fill_url(prof.new_chat_url, vars)
    if TODO in target:
        raise SetupError(f"profile {prof.name} has no URL yet: pass --url")
    udd = Path(user_data_dir).expanduser()
    udd.mkdir(parents=True, exist_ok=True)
    hl = False if wait_enter else (prof.headless if headless is None else headless)
    folder = Path(out).expanduser() if out else (
        Path.home() / ".cache" / "pa-evals" / "calibrate" / f"{prof.name}-{datetime.now(IST):%Y%m%d-%H%M%S}")
    folder.mkdir(parents=True, exist_ok=True)
    kw = _launch_options(udd, prof, headless=hl, display=display, channel=channel, executable_path=executable_path,
                         slow_mo_ms=0, cdp_url=cdp_url)
    key, page = await _acquire(kw)
    try:
        await page.goto(target, wait_until="domcontentloaded", timeout=prof.timing.load_timeout_s * 1000)
        if wait_enter:
            await asyncio.to_thread(input, "Log in or open the chat in the browser window yourself, then press Enter "
                                           "here to take the snapshot (nothing is typed or sent): ")
        else:
            await asyncio.sleep(wait_s)
        sel = prof.selectors.model_dump()
        mine = {k: v for k, v in sel.items() if isinstance(v, str) and v and TODO not in v}
        for k in ("generating", "logged_out"):
            for i, s in enumerate(sel[k]):
                if TODO not in s:
                    mine[f"{k}[{i}]"] = s
        data = await page.evaluate(_CALIBRATE_JS, {"profile": mine,
                                                   "challenge": CHALLENGE_SELECTORS + prof.challenge.selectors})
        data["profile"], data["taken_at"] = prof.name, datetime.now(IST).isoformat()
        try:
            await page.screenshot(path=str(folder / "page.png"), full_page=False)
        except Exception as e:
            data["screenshot_error"] = repr(e)
        (folder / "page.html").write_text(await page.content(), encoding="utf-8")
    finally:
        await _release(key, page)
    (folder / "report.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (folder / "report.txt").write_text(_report_text(prof, data), encoding="utf-8")
    return folder


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pa_evals.live.drivers.browser",
                                 description="Browser chat driver tools. Install: " + INSTALL_HINT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("calibrate", help="read-only report of candidate selectors from the logged-in page")
    c.add_argument("--profile", required=True, help=f"profile name ({', '.join(profile_names())}) or YAML path")
    c.add_argument("--user-data-dir", required=True, help="the persistent browser profile directory")
    c.add_argument("--url", help="open this page instead of the profile's new_chat_url (e.g. an existing chat)")
    c.add_argument("--var", action="append", default=[], metavar="NAME=VALUE", help="fills {NAME} in new_chat_url")
    c.add_argument("--wait-s", type=float, default=8.0, help="seconds to let the page render before reading")
    c.add_argument("--wait-enter", action="store_true",
                   help="headed; snapshot only after Enter in this terminal (log in / open the chat by hand first)")
    c.add_argument("--out", help="report folder (default ~/.cache/pa-evals/calibrate/<profile>-<time>)")
    c.add_argument("--headless", action="store_true", default=None)
    c.add_argument("--display", help='X display for headed mode (Linux default ":1" when DISPLAY is unset)')
    c.add_argument("--channel", help="browser channel, e.g. chrome")
    c.add_argument("--executable-path")
    c.add_argument("--cdp-url", help="attach to a Chrome you started with --remote-debugging-port (e.g. "
                                     "http://127.0.0.1:9222) instead of launching one")
    args = ap.parse_args(argv)
    vars_ = dict(v.split("=", 1) for v in args.var if "=" in v)
    try:
        folder = asyncio.run(calibrate(args.profile, args.user_data_dir, url=args.url, vars=vars_,
                                       wait_s=args.wait_s, wait_enter=args.wait_enter, out=args.out,
                                       headless=args.headless, display=args.display, channel=args.channel,
                                       executable_path=args.executable_path, cdp_url=args.cdp_url))
    except SetupError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print((folder / "report.txt").read_text(encoding="utf-8"))
    print(f"report folder: {folder}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
