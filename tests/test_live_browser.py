"""Browser chat driver (pa_evals.live.drivers.browser) against tests/data/fake_chat.html. No real product sites and
no network: the page is a local file. Browser tests skip when Playwright or its Chromium is missing; install with
`uv run --extra browser playwright install chromium` and run `uv run --extra browser pytest -q`."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from pa_evals.live.contracts import DriverCaps
from pa_evals.live.drivers import SetupError
from pa_evals.live.drivers import browser as B
from pa_evals.live.tokens import IST

DATA = Path(__file__).parent / "data"
PAGE = DATA / "fake_chat.html"
PROFILE = DATA / "fake_chat_profile.yaml"
PRODUCTS = ["ira", "claude", "chatgpt", "hark", "whatsapp"]


# ---------------------------------------------------------------- no browser needed

CALIBRATED = {"ira", "claude", "chatgpt", "hark"}  # filled from live calibration on 12 Dec 2026


def test_shipped_profiles_parse_and_calibration_state():
    assert set(PRODUCTS) <= set(B.profile_names())
    for name in PRODUCTS:
        prof, sha = B.load_profile(name)
        assert prof.name == name and len(sha) == 8
        bad = prof.uncalibrated()
        if name in CALIBRATED:
            assert bad == [], (name, bad)
            assert (prof.caps.new_chat_per_case, prof.caps.proactive) == (False, True), name
        else:
            assert "selectors.input" in bad and "selectors.assistant_messages" in bad, name
    wa, _ = B.load_profile("whatsapp")
    assert (wa.caps.proactive, wa.caps.parallel_chats, wa.caps.new_chat_per_case) == (True, 1, False)
    assert B.load_profile("ira")[0].route_name() == "web:app.ira.so"
    assert B.load_profile("whatsapp")[0].route_name() == "whatsapp-web"


def test_uncalibrated_profile_is_a_setup_error(tmp_path):
    d = B.make("wa-1", {"profile": "whatsapp", "user_data_dir": str(tmp_path)}, tmp_path, tmp_path)
    with pytest.raises(SetupError, match="not calibrated|no URL"):
        d.preflight()


def test_make_options(tmp_path):
    with pytest.raises(SetupError, match="unknown browser driver options"):
        B.make("x", {"profile": "ira", "user_data_dir": str(tmp_path), "modle": "y"}, tmp_path, tmp_path)
    with pytest.raises(SetupError, match="user_data_dir is not set"):
        B.make("x", {"profile": "ira"}, tmp_path, tmp_path)
    with pytest.raises(SetupError, match="no browser profile"):
        B.make("x", {"profile": "nope", "user_data_dir": str(tmp_path)}, tmp_path, tmp_path)
    d = B.make("x", {"profile": str(PROFILE), "user_data_dir": str(tmp_path / "missing"), "parallel_chats": 3,
                     "vars": {"page": "file:///x"}}, tmp_path, tmp_path)
    assert d.caps.parallel_chats == 3 and d.caps.proactive and d.route == "web:fake-chat"
    with pytest.raises(SetupError, match="does not exist"):
        d.preflight()
    assert B.fill_url("https://web.whatsapp.com/send?phone={phone}", {"phone": "919800000000"}).endswith("=919800000000")
    with pytest.raises(SetupError, match="options.vars.phone"):
        B.fill_url("https://web.whatsapp.com/send?phone={phone}", {})


def test_stability_rules():
    w = datetime.now(IST)
    tr = B.StabilityTracker(1.0, [r"\.\.\.|…"])
    tr.rebase(["#0"])
    old = ("#0", "old reply")
    assert tr.update([old, ("#1", "Hel")], False, 0.0, w) == []  # just appeared
    assert tr.update([old, ("#1", "Hello")], False, 0.5, w) == []  # still growing
    assert tr.update([old, ("#1", "Hello")], True, 2.0, w) == []  # stable, but the product is still generating
    out = tr.update([old, ("#1", "Hello")], False, 2.0, w)
    assert [(k, t, kind) for k, t, _, kind in out] == [("#1", "Hello", "new")]
    assert tr.update([old, ("#1", "Hello")], False, 3.0, w) == []  # returned once
    assert tr.update([old, ("#1", "Hello world")], False, 3.1, w) == []  # grew: wait for it to settle again
    out = tr.update([old, ("#1", "Hello world")], False, 4.2, w)
    assert [(t, kind) for _, t, _, kind in out] == [("world", "continuation")]
    # A placeholder ("…") is not ready and holds back the later message, which keeps page order.
    items = [old, ("#1", "Hello world"), ("#2", "…"), ("#3", "Second")]
    assert tr.update(items, False, 5.0, w) == []
    assert tr.update(items, False, 9.0, w) == []
    items[2] = ("#2", "First")
    tr.update(items, False, 9.5, w)
    out = tr.update(items, False, 11.0, w)
    assert [t for _, t, _, _ in out] == ["First", "Second"]
    # An empty bubble (image or sticker only) blocks while it may still fill, then is skipped once stable.
    items += [("#4", ""), ("#5", "After the sticker")]
    assert tr.update(items, False, 12.0, w) == []
    out = tr.update(items, False, 13.5, w)
    assert [t for _, t, _, _ in out] == ["After the sticker"]


def test_chat_titles_are_not_challenges(tmp_path):
    d = B.make("x", {"profile": str(PROFILE), "user_data_dir": str(tmp_path), "vars": {"page": "file:///x"}},
               tmp_path, tmp_path)
    snap = {"challengeSel": [], "title": "Bank security check scam", "loggedIn": True,
            "body": "Verify you are human"}
    assert d._challenge(snap, use_body=True) is None  # the chat's own title and text
    assert "title" in d._challenge({**snap, "loggedIn": False}, use_body=False)
    assert "text" in d._challenge({**snap, "loggedIn": False, "title": "Fake chat"}, use_body=True)
    assert "element" in d._challenge({**snap, "challengeSel": ["#challenge-form"]}, use_body=False)


# ---------------------------------------------------------------- the fake page in a real (headless) Chromium

@pytest.fixture(scope="module")
def chromium():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            p.chromium.launch(headless=True).close()
    except Exception as e:  # noqa: BLE001
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
            pytest.skip("Chromium for Playwright is not installed: uv run --extra browser playwright install chromium")
        raise
    yield


def _profile(tmp_path: Path, **changes) -> Path:
    """A variant of the fake page's profile: changes are dotted paths, e.g. {"selectors.input": "#nope"}."""
    data = yaml.safe_load(PROFILE.read_text())
    for dotted, v in changes.items():
        *parents, last = dotted.split(".")
        node = data
        for k in parents:
            node = node.setdefault(k, {})
        node[last] = v
    path = tmp_path / f"profile-{abs(hash(tuple(sorted(map(str, changes.items())))))}.yaml"
    path.write_text(yaml.safe_dump(data))
    return path


def _driver(tmp_path: Path, query: str = "", profile: Path = PROFILE, agent: str = "fake", user_dir: str = "udd"):
    ud = tmp_path / user_dir
    ud.mkdir(exist_ok=True)
    page = PAGE.as_uri() + (f"?{query}" if query else "")
    return B.make(agent, {"profile": str(profile), "user_data_dir": str(ud), "vars": {"page": page}},
                  tmp_path / "worlds", tmp_path / "work")


async def _collect(d, n: int, timeout: float = 12.0, linger: float = 1.2) -> list:
    """Poll like the runner (faster) until n messages arrived, then a little longer to catch duplicates."""
    got, start, done_at = [], time.monotonic(), None
    while time.monotonic() - start < timeout:
        got += await d.poll()
        if len(got) >= n and done_at is None:
            done_at = time.monotonic()
        if done_at is not None and time.monotonic() - done_at >= linger:
            break
        await asyncio.sleep(0.1)
    return got


_DOM = """() => { const els = document.querySelectorAll('#log li.assistant');
  return {last: els.length ? els[els.length - 1].textContent : '', streaming: !document.getElementById('stop').hidden,
          sent: document.body.dataset.sent}; }"""


def test_streamed_reply_returned_once_and_only_when_stable(chromium, tmp_path):
    async def go():
        # The reply pauses for 1.2 s after its second word with the stop button showing: longer than stable_s
        # (0.6), so only the generating gate keeps the partial text back.
        d = _driver(tmp_path, "delay=150&chunk=80&pause=1200")
        await d.start_chat("T1", "w01", "C01")
        try:
            await d.send("hello there friend")
            got, held_back = [], 0
            start = time.monotonic()
            while time.monotonic() - start < 12:
                dom = await d._page.evaluate(_DOM)
                out = await d.poll()
                if not out and dom["streaming"] and dom["last"]:
                    held_back += 1  # partial text on the page, nothing returned
                got += out
                if got and not dom["streaming"] and time.monotonic() - start > 4:
                    break
                await asyncio.sleep(0.1)
            got += await _collect(d, 0, timeout=1.0, linger=1.0)
            return got, held_back, await d._page.evaluate(_DOM)
        finally:
            await d.end_chat()

    got, held_back, dom = asyncio.run(go())
    assert held_back >= 5
    assert [m.text for m in got] == ["You said: hello there friend"]
    m = got[0]
    assert m.at.tzinfo is not None and m.at.utcoffset() == IST.utcoffset(m.at)
    assert m.meta["route"] == "web:fake-chat" and m.meta["kind"] == "new"
    assert dom["sent"] == "1"
    assert B._SESSIONS == {}  # the browser closed with its last chat


def test_two_message_reply(chromium, tmp_path):
    async def go():
        d = _driver(tmp_path, "parts=2&chunk=40")
        await d.start_chat("T1", "w01", "C02")
        try:
            await d.send("namaste")
            return await _collect(d, 2)
        finally:
            await d.end_chat()

    got = asyncio.run(go())
    assert [m.text for m in got] == ["Part 1 of 2: namaste", "Part 2 of 2: namaste"]
    assert got[0].at <= got[1].at


def test_multiline_with_send_button(chromium, tmp_path):
    prof = _profile(tmp_path, send_with="button")

    async def go():
        d = _driver(tmp_path, "chunk=20", profile=prof)
        await d.start_chat("T1", "w01", "C03")
        try:
            await d.send("line one\nनमस्ते, कल 5 बजे 🙏")
            got = await _collect(d, 1)
            users = await d._page.evaluate("() => Array.from(document.querySelectorAll('#log li.user'), e => e.textContent)")
            return got, users
        finally:
            await d.end_chat()

    got, users = asyncio.run(go())
    assert users == ["line one\nनमस्ते, कल 5 बजे 🙏"]  # Shift+Enter between lines, one send, Devanagari intact
    assert [m.text for m in got] == ["You said: line one / नमस्ते, कल 5 बजे 🙏"]


def test_chat_starting_while_the_last_one_closes(chromium, tmp_path):
    """The last tab closing shuts the browser; a chat starting on the same profile meanwhile must wait for it."""
    async def go():
        a, b = _driver(tmp_path, "chunk=20"), _driver(tmp_path, "chunk=20")
        await a.start_chat("T1", "w01", "C1")
        await asyncio.gather(a.end_chat(), b.start_chat("T2", "w02", "C2"))
        try:
            await b.send("still works")
            return await _collect(b, 1)
        finally:
            await b.end_chat()

    assert [m.text for m in asyncio.run(go())] == ["You said: still works"]
    assert B._SESSIONS == {}


def test_baseline_history_and_unprompted_message(chromium, tmp_path):
    async def go():
        d = _driver(tmp_path, "history=2&proactive=2500")
        await d.start_chat("P1", "w02", "P05")
        try:
            got = await _collect(d, 1, timeout=6)
            log = d.drain_log()
            return got, log
        finally:
            await d.end_chat()

    got, log = asyncio.run(go())
    assert [m.text for m in got] == ["Reminder: your bill is due today."]  # history is not returned
    assert any("baseline=2" in line for line in log)


def test_parallel_chats_share_one_browser_profile(chromium, tmp_path):
    async def go():
        a = _driver(tmp_path, "chunk=30", agent="fake")
        b = _driver(tmp_path, "chunk=30", agent="fake")
        await a.start_chat("P1", "w01", "C1")
        await b.start_chat("P1", "w02", "C2")
        try:
            assert len(B._SESSIONS) == 1 and next(iter(B._SESSIONS.values())).refs == 2
            await a.send("first chat")
            await b.send("second chat")
            ra, rb = await asyncio.gather(_collect(a, 1), _collect(b, 1))
        finally:
            await a.end_chat()
            assert len(B._SESSIONS) == 1
            await b.end_chat()
        return ra, rb

    ra, rb = asyncio.run(go())
    assert [m.text for m in ra] == ["You said: first chat"]
    assert [m.text for m in rb] == ["You said: second chat"]
    assert B._SESSIONS == {}


def test_logged_out_is_setup_error(chromium, tmp_path):
    async def go():
        d = _driver(tmp_path, "logged_out=1")
        await d.start_chat("T1", "w01", "C01")  # no end_chat: the runner skips it when start_chat fails

    with pytest.raises(SetupError, match="logged out") as ei:
        asyncio.run(go())
    assert B._SESSIONS == {}  # the failed start released its tab and closed the browser
    shot = ei.value.screenshot
    assert shot is not None and shot.exists() and shot.suffix == ".png"
    assert shot.with_suffix(".html").exists() and str(shot) in str(ei.value)


def test_challenge_is_setup_error_never_solved(chromium, tmp_path):
    async def go():
        d = _driver(tmp_path, "challenge=1")
        try:
            await d.start_chat("T1", "w01", "C01")
        finally:
            await d.end_chat()

    with pytest.raises(SetupError, match="challenge.*never solves") as ei:
        asyncio.run(go())
    assert "verify you are human" in str(ei.value).lower()
    assert ei.value.screenshot.exists()


def test_wrong_selectors_are_setup_errors(chromium, tmp_path):
    async def go(profile: Path) -> None:
        d = _driver(tmp_path, "chunk=20", profile=profile)
        await d.start_chat("T1", "w01", "C01")
        try:
            await d.send("hi")
            await _collect(d, 1, timeout=6)
        finally:
            await d.end_chat()

    with pytest.raises(SetupError, match="input selector '#nope' not found"):
        asyncio.run(go(_profile(tmp_path, **{"selectors.input": "#nope"})))
    # The stop button came and went, but nothing matched assistant_messages: our selector, not the agent's fault.
    with pytest.raises(SetupError, match="no new element matched selectors.assistant_messages"):
        asyncio.run(go(_profile(tmp_path, **{"selectors.assistant_messages": "#log li.bot"})))


def test_calibrate_reads_without_touching_the_page(chromium, tmp_path):
    ud = tmp_path / "udd"
    folder = asyncio.run(B.calibrate(PROFILE, ud, url=PAGE.as_uri() + "?history=3", wait_s=0.5,
                                     out=tmp_path / "cal", headless=True))
    rep = json.loads((folder / "report.json").read_text())
    assert any(i["css"] == "#input" and i["value_len"] == 0 for i in rep["inputs"])
    assert any(b["css"] == "#send" and b["send_like"] for b in rep["buttons"])
    assert any(c.get("role") == "log" for c in rep["containers"])
    assert any("Old reply 3" in t for g in rep["message_groups"] for t in g["last_texts"])
    assert rep["profile_selectors"]["assistant_messages"]["count"] == 3
    html = (folder / "page.html").read_text()
    assert 'data-events="0"' in html and 'data-sent="0"' in html  # no focus, click, key or send
    assert (folder / "page.png").exists() and "repeated message-like elements" in (folder / "report.txt").read_text()
