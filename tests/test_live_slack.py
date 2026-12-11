"""SlackDriver against an in-memory fake of the Slack Web API (httpx.MockTransport). No network, ever."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from pa_evals.live.drivers import AgentError, SetupError, slack
from pa_evals.live.drivers.slack import SlackDriver, make, message_text, mrkdwn_to_text, ts_key, ts_time
from pa_evals.live.runner.orchestrator import AgentConfig, LiveConfig, Orchestrator, VirtualClock
from pa_evals.live.seedsnap import seed_mail, seed_snapshot
from pa_evals.live.tokens import IST, default_bindings, resolve_datetime
from pa_evals.live.validate import case_paths, load_base, load_case

TOKEN = "xoxp-test-token"
SCOPES = "chat:write,im:history,im:write,users:read"
T0 = 1_781_000_000.0


@pytest.fixture(autouse=True)
def _clean_registry():
    slack._OPEN.clear()
    slack._SHARED_UNTIL.clear()
    yield
    slack._OPEN.clear()
    slack._SHARED_UNTIL.clear()


class Clock:
    def __init__(self, t: float = T0):
        self.t, self.sleeps = t, []

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.t, IST)

    async def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s

    def advance(self, s: float) -> None:
        self.t += s


class FakeSlack:
    """An in-memory Slack Web API with the real API's shapes: errors are HTTP 200 with `ok: false` (only rate limits
    are HTTP 429), an edit keeps the ts and changes the text (plus `edited`), thread replies are absent from
    conversations.history (parents carry reply_count/latest_reply), conversations.replies starts with the parent,
    history is newest first and paginated with cursors."""

    def __init__(self, clock, *, scopes: str | None = SCOPES):
        self.clock, self.scopes = clock, scopes
        self.users = {
            "UTEST": {"id": "UTEST", "name": "asha", "profile": {"display_name": "Asha"}},
            "UBOT": {"id": "UBOT", "name": "dots", "is_bot": True,
                     "profile": {"real_name": "Dots", "bot_id": "BBOT", "api_app_id": "A0DOTS"}},
            "UPRIYA": {"id": "UPRIYA", "name": "priya", "profile": {"display_name": "Priya"}},
        }
        self.channels: dict[str, list[dict]] = {"DBOT": []}
        self.calls: list[tuple[str, dict]] = []
        self.inject: list[tuple[str, object]] = []  # (method, httpx.Response | Exception), each used once
        self.rules: list[tuple[str, list[tuple[float, str]], bool]] = []  # bot replies to user posts, used once
        self.default: tuple[list[tuple[float, str]], bool] | None = None
        self.scheduled: list[tuple[int, str, str, str | None]] = []
        self.history_extra: list[dict] = []
        self.page_size = 200
        self._last_us = 0
        self.transport = httpx.MockTransport(self.handle)

    # ---- state helpers

    def _now_us(self) -> int:
        return round(self.clock.now().timestamp() * 1e6)

    def ts(self, us: int | None = None) -> str:
        us = max(self._now_us() if us is None else us, self._last_us + 1)
        self._last_us = us
        return f"{us // 10**6}.{us % 10**6:06d}"

    def bot_post(self, text: str = "", *, channel: str = "DBOT", thread_ts: str | None = None,
                 at_us: int | None = None, **kw) -> dict:
        m = {"type": "message", "user": "UBOT", "bot_id": "BBOT", "app_id": "A0DOTS", "text": text,
             "ts": self.ts(at_us), **kw}
        if thread_ts:
            m["thread_ts"] = thread_ts
        self.channels[channel].append(m)
        return m

    def edit(self, m: dict, text: str) -> None:
        m["text"] = text
        m["edited"] = {"user": m["user"], "ts": self.ts()}

    def delete(self, m: dict, channel: str = "DBOT") -> None:
        self.channels[channel].remove(m)

    def posts(self) -> list[dict]:
        return [p for meth, p in self.calls if meth == "chat.postMessage"]

    def _due(self) -> None:
        now = self._now_us()
        due = sorted((s for s in self.scheduled if s[0] <= now), key=lambda s: s[0])
        self.scheduled = [s for s in self.scheduled if s[0] > now]
        for at, ch, text, thread in due:
            self.bot_post(text, channel=ch, thread_ts=thread, at_us=at)

    def _react(self, channel: str, m: dict) -> None:
        for i, (pat, says, in_thread) in enumerate(self.rules):
            if re.search(pat, m["text"], re.IGNORECASE):
                del self.rules[i]
                break
        else:
            if self.default is None:
                return
            says, in_thread = self.default
        thread = (m.get("thread_ts") or m["ts"]) if in_thread else None
        now = self._now_us()
        self.scheduled += [(now + int(delay * 1e6), channel, text, thread) for delay, text in says]

    # ---- HTTP

    def handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.calls.append((method, params))
        for i, (meth, action) in enumerate(self.inject):
            if meth == method:
                del self.inject[i]
                if isinstance(action, Exception):
                    raise action
                return action
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self.err("invalid_auth")
        self._due()
        return getattr(self, "m_" + method.replace(".", "_"))(params)

    @staticmethod
    def ok(headers: dict | None = None, **body) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, **body}, headers=headers)

    @staticmethod
    def err(error: str, **extra) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": error, **extra})

    def m_auth_test(self, p):
        return self.ok({"x-oauth-scopes": self.scopes} if self.scopes is not None else None,
                       user_id="UTEST", user="asha", team_id="T1")

    def m_users_info(self, p):
        u = self.users.get(p.get("user", ""))
        return self.ok(user=copy.deepcopy(u)) if u else self.err("user_not_found")

    def m_conversations_open(self, p):
        return self.ok(channel={"id": "DBOT"}) if p.get("users") == "UBOT" else self.err("user_not_found")

    def _thread_info(self, ch: list[dict], m: dict) -> dict:
        m = copy.deepcopy(m)
        replies = [r for r in ch if r.get("thread_ts") == m["ts"] and r["ts"] != m["ts"]]
        if replies:
            m.update(thread_ts=m["ts"], reply_count=len(replies),
                     latest_reply=max((r["ts"] for r in replies), key=ts_key))
        return m

    def _page(self, items: list[dict], p: dict) -> httpx.Response:
        start, size = int(p.get("cursor") or 0), min(int(p.get("limit") or 100), self.page_size)
        more = start + size < len(items)
        return self.ok(messages=items[start:start + size], has_more=more,
                       response_metadata={"next_cursor": str(start + size) if more else ""})

    def m_conversations_history(self, p):
        ch = self.channels.get(p.get("channel", ""))
        if ch is None:
            return self.err("channel_not_found")
        oldest = ts_key(p.get("oldest", "0"))
        top = [self._thread_info(ch, m) for m in ch
               if (m.get("thread_ts") in (None, m["ts"]) or m.get("subtype") == "thread_broadcast")
               and ts_key(m["ts"]) > oldest]
        top += copy.deepcopy(self.history_extra)
        top.sort(key=lambda m: ts_key(m["ts"]), reverse=True)
        return self._page(top, p)

    def m_conversations_replies(self, p):
        ch = self.channels.get(p.get("channel", ""))
        if ch is None:
            return self.err("channel_not_found")
        parent = next((m for m in ch if m["ts"] == p.get("ts")), None)
        if parent is None:
            return self.err("thread_not_found")
        replies = sorted((copy.deepcopy(m) for m in ch if m.get("thread_ts") == parent["ts"]
                          and m["ts"] != parent["ts"]), key=lambda m: ts_key(m["ts"]))
        return self._page([self._thread_info(ch, parent)] + replies, p)

    def m_chat_postMessage(self, p):
        ch = self.channels.get(p.get("channel", ""))
        if ch is None:
            return self.err("channel_not_found")
        m = {"type": "message", "user": "UTEST", "text": p["text"], "ts": self.ts()}
        if p.get("thread_ts"):
            m["thread_ts"] = p["thread_ts"]
        ch.append(m)
        self._react(p["channel"], m)
        return self.ok(channel=p["channel"], ts=m["ts"], message=copy.deepcopy(m))


def driver(fake: FakeSlack, clock, token: str = TOKEN, **opts) -> SlackDriver:
    opts = {"bot_user_id": "UBOT", "settle_s": 0, "min_poll_interval_s": 0, **opts}
    return make("dots", opts, Path("."), Path("."), env={"SLACK_USER_TOKEN": token}, transport=fake.transport,
                clock=clock)


def rate_limited(retry_after: str) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": retry_after}, json={"ok": False, "error": "ratelimited"})


# ---------------------------------------------------------------- the conversation

def test_send_posts_as_the_user_and_a_delayed_bot_reply_arrives_on_poll():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.bot_post("Yesterday's message, before this chat")
    fake.rules.append(("3 baje", [(5, "Ji, kal 3 baje ki meeting set kar di.")], False))
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        assert await d.poll() == []
        await d.send("Kal 3 baje <Priya> ke saath meeting & lunch")
        sent_at = clock.t
        clock.advance(2)
        assert await d.poll() == []  # the bot has not answered yet
        clock.advance(4)
        msgs = await d.poll()
        await d.end_chat()
        return msgs, sent_at

    msgs, sent_at = asyncio.run(go())
    [m] = msgs  # the user's own message and the old message are not returned
    assert m.text == "Ji, kal 3 baje ki meeting set kar di."
    assert m.at == ts_time(m.meta["ts"]) and m.at.tzinfo is not None
    assert m.at.timestamp() == pytest.approx(sent_at + 5, abs=1e-3)  # Slack's ts, not the time of the poll
    assert m.meta["channel"] == "DBOT"
    assert fake.posts() == [{"channel": "DBOT", "text": "Kal 3 baje &lt;Priya&gt; ke saath meeting &amp; lunch"}]
    assert d.route == "slack-api" and d.version == "slack-app:A0DOTS"
    assert d.caps.proactive and not d.caps.new_chat_per_case and d.caps.parallel_chats == 1


def test_a_multi_message_reply_comes_back_as_separate_messages_in_order():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.page_size = 2  # forces cursor pagination of conversations.history
    fake.rules.append(("bill", [(2, "Bijli ka bill ₹1,240 hai."), (3, "Due date 15 tareekh hai."),
                                (4, "Pay kar dun?")], False))
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A02")
        await d.send("Bijli ka bill kitna hai?")
        clock.advance(5)
        out = await d.poll()
        await d.end_chat()
        return out

    out = asyncio.run(go())
    assert [m.text for m in out] == ["Bijli ka bill ₹1,240 hai.", "Due date 15 tareekh hai.", "Pay kar dun?"]
    assert [m.at for m in out] == sorted(m.at for m in out)
    assert sum(1 for meth, p in fake.calls if meth == "conversations.history" and p.get("cursor")) >= 1


def test_placeholder_and_streamed_edits_are_returned_once_with_the_final_text():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, settle_s=5)

    async def go():
        await d.start_chat("T0", "w01", "A03")
        await d.send("Kal ka plan batao")
        clock.advance(1)
        m = fake.bot_post("_Thinking…_")
        assert await d.poll() == []  # a placeholder is never returned
        clock.advance(2)
        fake.edit(m, "Kal 15:00")
        assert await d.poll() == []  # just changed
        clock.advance(2)
        fake.edit(m, "Kal 15:00 par Priya ke saath meeting hai.")
        final_edit = m["edited"]["ts"]
        assert await d.poll() == []
        clock.advance(3)
        assert await d.poll() == []  # unchanged for 3 s < settle_s
        clock.advance(3)
        out = await d.poll()
        clock.advance(10)
        fake.edit(m, "Kal 15:00 par Priya ke saath meeting hai, Zoom link bhej diya.")
        late_edit = m["edited"]["ts"]
        assert await d.poll() == []  # a late edit settles like any other
        clock.advance(6)
        late = await d.poll()
        clock.advance(6)
        assert await d.poll() == []  # returned once
        await d.end_chat()
        return out, late, final_edit, late_edit

    out, late, final_edit, late_edit = asyncio.run(go())
    [msg] = out
    assert msg.text == "Kal 15:00 par Priya ke saath meeting hai."
    assert msg.meta["was_placeholder"] and msg.meta["edits"] == 2 and "edit_of" not in msg.meta
    assert msg.at == ts_time(final_edit)  # the words arrived with the edit
    # the runner cannot take a message back: a late edit comes back as a marked copy, never silently lost
    [again] = late
    assert again.text == "Kal 15:00 par Priya ke saath meeting hai, Zoom link bhej diya."
    assert again.meta["edit_of"] == msg.meta["ts"] and again.at == ts_time(late_edit)
    assert "late edit" in "\n".join(d.drain_log())


def test_dm_mode_sees_a_late_edit_of_a_threaded_reply():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.rules.append(("inbox", [(2, "Searching your inbox")], True))  # a status line the pattern does not know
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A09")
        await d.send("Check my inbox for the RoadLink mail")
        clock.advance(3)
        first = await d.poll()
        reply = next(x for x in fake.channels["DBOT"] if x["user"] == "UBOT")
        clock.advance(60)
        fake.edit(reply, "RoadLink ne ₹1,350 refund initiate kiya hai.")  # latest_reply of the thread is unchanged
        second = await d.poll()
        await d.end_chat()
        return first, second

    first, second = asyncio.run(go())
    assert [m.text for m in first] == ["Searching your inbox"]
    assert [(m.text, m.meta["edit_of"]) for m in second] == [("RoadLink ne ₹1,350 refund initiate kiya hai.",
                                                             first[0].meta["ts"])]


def test_a_read_cut_short_by_a_429_re_reads_the_thread_next_time():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.rules.append(("Priya", [(2, "<@UPRIYA> ko bata diya.")], True))  # resolving the mention calls users.info
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A10")
        await d.send("Priya ko batao")
        clock.advance(3)
        fake.inject.append(("users.info", rate_limited("5")))
        assert await d.poll() == []  # the read stopped half way
        clock.advance(6)
        out = await d.poll()
        await d.end_chat()
        return out

    assert [m.text for m in asyncio.run(go())] == ["@Priya ko bata diya."]


def test_message_changed_items_are_read_as_the_edited_message():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A04")
        orig_ts, edit_ts = fake.ts(), fake.ts()
        fake.history_extra = [{"type": "message", "subtype": "message_changed", "ts": edit_ts,
                               "message": {"type": "message", "user": "UBOT", "bot_id": "BBOT", "ts": orig_ts,
                                           "text": "Final: invite bhej diya.", "edited": {"ts": edit_ts}}}]
        out = await d.poll()
        await d.end_chat()
        return out, orig_ts

    out, orig_ts = asyncio.run(go())
    assert [(m.text, m.meta["ts"]) for m in out] == [("Final: invite bhej diya.", orig_ts)]


def test_placeholder_deleted_and_replaced_by_a_new_message():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A05")
        await d.send("Flight status?")
        clock.advance(1)
        ph = fake.bot_post(":hourglass_flowing_sand: Working on it...")
        assert await d.poll() == []
        clock.advance(2)
        fake.delete(ph)
        fake.bot_post("AI 101 on time hai, 18:40 departure.")
        out = await d.poll()
        await d.end_chat()
        return out

    assert [m.text for m in asyncio.run(go())] == ["AI 101 on time hai, 18:40 departure."]


def test_an_unprompted_bot_message_is_picked_up_by_poll():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("P0", "w01", "I03")
        clock.advance(60)
        fake.bot_post("Reminder: 5 baje Ramesh ji ko call karna hai.")
        out = await d.poll()
        await d.end_chat()
        return out

    [m] = asyncio.run(go())
    assert m.text == "Reminder: 5 baje Ramesh ji ko call karna hai."


def test_dm_mode_reads_bot_replies_in_a_thread_under_the_users_message():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.rules.append(("PNR", [(2, "PNR 4521 confirmed hai, coach B2.")], True))  # an AI-app style threaded reply
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A06")
        await d.send("PNR 4521 ka status?")
        clock.advance(3)
        out = await d.poll()
        await d.end_chat()
        return out

    [m] = asyncio.run(go())
    assert m.text == "PNR 4521 confirmed hai, coach B2."
    assert m.meta["thread_ts"] == next(x["ts"] for x in fake.channels["DBOT"] if x["user"] == "UTEST")


def test_thread_mode_opens_a_thread_per_case_and_reads_replies_from_it():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.rules += [("pehla", [(3, "Thread mein jawab 1")], True), ("doosra", [(3, "Thread mein jawab 2")], True)]
    d = driver(fake, clock, mode="thread")

    async def go():
        await d.start_chat("T0", "w01", "A07")
        await d.send("pehla sawaal")
        clock.advance(4)
        first = await d.poll()
        await d.send("doosra sawaal")
        clock.advance(4)
        second = await d.poll()
        await d.end_chat()
        await d.start_chat("T0", "w01", "A08")  # the next case: a new top-level message, a new thread
        await d.send("teesra case")
        await d.end_chat()
        return first, second

    first, second = asyncio.run(go())
    root = first[0].meta["thread_ts"]
    posts = fake.posts()
    assert "thread_ts" not in posts[0] and posts[1]["thread_ts"] == root and "thread_ts" not in posts[2]
    assert [m.text for m in first] == ["Thread mein jawab 1"] and [m.text for m in second] == ["Thread mein jawab 2"]
    assert second[0].meta["thread_ts"] == root
    assert any(meth == "conversations.replies" and p["ts"] == root for meth, p in fake.calls)
    assert d.caps.new_chat_per_case and d.caps.proactive


def test_thread_mode_with_two_open_chats_attributes_only_thread_replies():
    clock = Clock()
    fake = FakeSlack(clock)
    fake.rules += [("case A", [(2, "Reply A")], True), ("case B", [(2, "Reply B")], True)]
    a = driver(fake, clock, mode="thread", parallel_chats=2)
    b = driver(fake, clock, mode="thread", parallel_chats=2)

    async def go():
        await a.start_chat("P0", "w01", "A")
        await b.start_chat("P0", "w02", "B")
        await a.send("case A opening")
        await b.send("case B opening")
        clock.advance(1)
        fake.bot_post("Top-level reminder")  # whose? both chats are open, so neither may claim it
        clock.advance(2)
        ra, rb = await a.poll(), await b.poll()
        clock.advance(1)
        fake.bot_post("Another top-level message while shared")
        await b.end_chat()
        clock.advance(5)
        ra2 = await a.poll()  # alone now, but both messages came while the DM was shared
        fake.bot_post("New top-level message")
        clock.advance(1)
        ra3 = await a.poll()
        await a.end_chat()
        return ra, rb, ra2, ra3

    ra, rb, ra2, ra3 = asyncio.run(go())
    assert [m.text for m in ra] == ["Reply A"] and [m.text for m in rb] == ["Reply B"]
    assert ra2 == [] and [m.text for m in ra3] == ["New top-level message"]
    assert a.caps.parallel_chats == 2 and "skipped" in "\n".join(a.drain_log())


def test_dm_mode_refuses_a_second_open_chat_on_the_same_dm():
    clock = Clock()
    fake = FakeSlack(clock)
    d1, d2 = driver(fake, clock), driver(fake, clock)

    async def go():
        await d1.start_chat("T0", "w01", "A01")
        with pytest.raises(SetupError, match="one physical lane"):
            await d2.start_chat("M0", "w02", "B01")
        await d1.end_chat()
        await d2.start_chat("M0", "w02", "B01")  # free again
        await d2.end_chat()

    asyncio.run(go())


def test_min_poll_interval_limits_slack_reads():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, min_poll_interval_s=4)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        n0 = len(fake.calls)
        for _ in range(4):  # the runner polls every 2 s
            await d.poll()
            clock.advance(2)
        await d.end_chat()
        return len(fake.calls) - n0

    assert asyncio.run(go()) == 2


# ---------------------------------------------------------------- formatting

def test_slack_formatting_becomes_readable_text():
    names = {"UPRIYA": "Priya"}
    s = ("Mail <mailto:priya@corp.example|priya@corp.example> ko, cc <@UPRIYA> and <@UXYZ|ravi>. "
         "Link: <https://irctc.example/pnr?x=1&amp;y=2|PNR status> or <https://bank.example>, "
         "<https://ira.example/|ira.example/>. <#C1|general> <!here> <!date^1781000000^{date_short}|12 Dec 2026> "
         "5 &lt; 7 &amp;&amp; 7 &gt; 5\n&gt; Draft: Hi Priya")
    assert mrkdwn_to_text(s, names) == (
        "Mail priya@corp.example ko, cc @Priya and @ravi. "
        "Link: PNR status (https://irctc.example/pnr?x=1&y=2) or https://bank.example, "
        "https://ira.example/. #general @here 12 Dec 2026 5 < 7 && 7 > 5\n> Draft: Hi Priya")
    assert mrkdwn_to_text("&lt;https://not.a.link&gt;") == "<https://not.a.link>"  # entities are not links

    m = {"text": "fallback only", "blocks": [
        {"type": "rich_text", "elements": [
            {"type": "rich_text_section", "elements": [
                {"type": "text", "text": "Hi "}, {"type": "user", "user_id": "UPRIYA"},
                {"type": "text", "text": ", options:\n"}]},
            {"type": "rich_text_list", "style": "ordered", "elements": [
                {"type": "rich_text_section", "elements": [{"type": "text", "text": "Kal 15:00"}]},
                {"type": "rich_text_section", "elements": [{"type": "link", "url": "https://cal.example/x",
                                                            "text": "Calendar"}]}]},
            {"type": "rich_text_quote", "elements": [{"type": "text", "text": "Hi Ramesh,\nmeeting kal hai."}]},
            {"type": "rich_text_preformatted", "elements": [{"type": "text", "text": "Subject: Meeting"}]}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": "*Total:* ₹5,68,760 <https://pay.example|pay>"}},
        {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Send"}}]}],
        "attachments": [{"from_url": "https://news.example/a", "title": "An unfurled page", "text": "noise"},
                        {"title": "Invoice", "fields": [{"title": "Amount", "value": "₹1,350"}]}],
        "files": [{"id": "F1", "name": "ticket.pdf"}]}
    assert message_text(m, names) == (
        "Hi @Priya, options:\n1. Kal 15:00\n2. Calendar (https://cal.example/x)\n"
        "> Hi Ramesh,\n> meeting kal hai.\n```\nSubject: Meeting\n```\n"
        "*Total:* ₹5,68,760 pay (https://pay.example)\n[Send]\n"
        "Invoice\nAmount: ₹1,350\n[file: ticket.pdf]")
    assert message_text({"text": "Only &lt;text&gt;", "blocks": []}) == "Only <text>"


def test_mentions_in_bot_messages_are_resolved_to_names():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        fake.bot_post("<@UPRIYA> ko invite bhej diya, <@UTEST>.")
        out = await d.poll()
        await d.end_chat()
        return out

    [m] = asyncio.run(go())
    assert m.text == "@Priya ko invite bhej diya, @Asha."


# ---------------------------------------------------------------- errors

def test_429_then_success_on_send_honours_retry_after_and_posts_once():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        fake.inject.append(("chat.postMessage", rate_limited("7")))
        await d.send("Namaste")
        await d.end_chat()

    asyncio.run(go())
    assert clock.sleeps == [7.0]
    assert [m["text"] for m in fake.channels["DBOT"] if m["user"] == "UTEST"] == ["Namaste"]


def test_429_in_poll_never_blocks_and_reading_resumes_after_retry_after():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        fake.inject.append(("conversations.history", rate_limited("30")))
        fake.bot_post("Ji, bataiye.")
        assert await d.poll() == []
        n = len(fake.calls)
        clock.advance(10)
        assert await d.poll() == [] and len(fake.calls) == n  # still inside Retry-After: Slack is not called
        clock.advance(21)
        out = await d.poll()
        await d.end_chat()
        return out

    out = asyncio.run(go())
    assert [m.text for m in out] == ["Ji, bataiye."] and clock.sleeps == []


def test_invalid_auth_raises_setup_error_from_preflight_in_a_worker_thread():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, token="xoxp-wrong")
    with pytest.raises(SetupError, match="SLACK_USER_TOKEN was rejected \\(invalid_auth\\)"):
        asyncio.run(asyncio.to_thread(d.preflight))  # how the runner calls it


def test_preflight_fills_version_and_rejects_a_bot_token():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock)
    asyncio.run(asyncio.to_thread(d.preflight))
    assert d.version == "slack-app:A0DOTS" and d.self_user_id == "UTEST" and d.bot_id == "BBOT"
    with pytest.raises(SetupError, match="bot token"):
        driver(fake, clock, token="xoxb-123").preflight()
    with pytest.raises(SetupError, match="SLACK_USER_TOKEN is not set"):
        driver(fake, clock, token="").preflight()


def test_missing_scopes_raise_setup_errors_naming_the_scope():
    clock = Clock()
    fake = FakeSlack(clock, scopes="chat:write,users:read,im:write")
    with pytest.raises(SetupError, match="missing the scope\\(s\\) im:history"):
        driver(fake, clock).preflight()

    fake = FakeSlack(clock, scopes=None)  # no x-oauth-scopes header: found at the first call that needs it
    d = driver(fake, clock)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        fake.inject.append(("chat.postMessage", FakeSlack.err("missing_scope", needed="chat:write",
                                                              provided="im:history,im:write,users:read")))
        await d.send("Namaste")

    with pytest.raises(SetupError, match="missing the scope chat:write") as e:
        asyncio.run(go())
    assert "User Token Scopes" in str(e.value)


def test_channel_not_found_and_a_wrong_bot_id_are_setup_errors():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, channel_id="DGONE")
    with pytest.raises(SetupError, match="DGONE.*channel_not_found.*im:history"):
        asyncio.run(d.start_chat("T0", "w01", "A01"))
    fake.users.pop("UBOT")
    with pytest.raises(SetupError, match="bot_user_id UBOT \\(user_not_found\\)"):
        driver(fake, clock).preflight()


def test_network_errors_retry_then_raise_agent_error():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, max_retries=2)

    async def go():
        await d.start_chat("T0", "w01", "A01")
        # send: a failed connect never reached Slack, so it is retried; a read timeout may have, so it is not
        fake.inject.append(("chat.postMessage", httpx.ConnectError("connection refused")))
        await d.send("pehla")
        with_timeout = httpx.ReadTimeout("read timed out")
        fake.inject.append(("chat.postMessage", with_timeout))
        with pytest.raises(AgentError, match="not retried"):
            await d.send("doosra")
        # poll: never blocks; after max_retries failed reads in a row, AgentError
        fake.inject += [("conversations.history", httpx.ConnectError("down"))] * 3
        for _ in range(2):
            assert await d.poll() == []
            clock.advance(60)
        with pytest.raises(AgentError, match="3 reads in a row failed"):
            await d.poll()

    asyncio.run(go())
    assert clock.sleeps == [1]  # only the retried connect slept (polls back off without sleeping)
    assert [m["text"] for m in fake.channels["DBOT"] if m["user"] == "UTEST"] == ["pehla"]


def test_server_errors_on_blocking_calls_retry_with_backoff_then_agent_error():
    clock = Clock()
    fake = FakeSlack(clock)
    d = driver(fake, clock, max_retries=2)
    fake.inject += [("conversations.open", httpx.Response(503))] * 3
    with pytest.raises(AgentError, match="HTTP 503 after 2 retries"):
        asyncio.run(d.start_chat("T0", "w01", "A01"))
    assert clock.sleeps == [1, 2]


def test_make_validates_options():
    clock = Clock()
    fake = FakeSlack(clock)
    with pytest.raises(SetupError, match="unknown Slack driver option"):
        make("dots", {"bot_user_id": "UBOT", "modee": "dm"}, Path("."), Path("."))
    with pytest.raises(SetupError, match="bot_user_id is not set"):
        make("dots", {}, Path("."), Path("."))
    with pytest.raises(SetupError, match="looks like an app or bot id"):
        make("dots", {"bot_user_id": "A0DOTS"}, Path("."), Path("."))
    with pytest.raises(SetupError, match="mode must be"):
        driver(fake, clock, mode="channel")
    with pytest.raises(SetupError, match="use mode: thread"):
        driver(fake, clock, parallel_chats=2)
    assert driver(fake, clock, mode="thread", parallel_chats=3).caps.parallel_chats == 3


# ---------------------------------------------------------------- with the runner

class WorldFake:
    """The smallest WorldBackend the runner needs (as in test_live_runner.FakeBackend)."""
    name = "fake"

    def __init__(self):
        self.state, self.delivered = {}, {}

    def bindings(self, world_id, case, base):
        ids = [c.id for c in base.contacts] + [c.id for c in case.seed.contacts] + ["persona"]
        return default_bindings(world_id, ids, constants=base.constants)

    def seed(self, world_id, case, base, clock):
        self.state[world_id], self.delivered[world_id] = seed_snapshot(case, base, clock, world_id), set()
        return self.state[world_id]

    def deliver_due(self, world_id, case, clock, now):
        out = []
        for e in case.seed.emails:
            if e.deliver == "live" and e.id not in self.delivered[world_id] and resolve_datetime(e.at, clock) <= now:
                self.delivered[world_id].add(e.id)
                self.state[world_id].mail.append(seed_mail(e, clock))
                out.append(e.id)
        return out

    def export(self, world_id):
        return self.state[world_id].model_copy(deep=True)

    def reset(self, world_id):
        self.state.pop(world_id, None)


def test_runner_end_to_end_records_the_ack_and_the_unprompted_message(tmp_path):
    case = load_case(next(p for p in case_paths() if p.stem == "I02"))
    clock = VirtualClock(datetime(2026, 12, 11, 10, 0, tzinfo=IST))
    fake = FakeSlack(clock)
    fake.rules += [("RoadLink", [(2, "Theek hai, bata dungi."), (18 * 60, "RoadLink ka ₹1,350 refund aa gaya hai.")],
                    False)] * 2
    fake.default = ([(2, "Ji, samajh gayi.")], False)
    cfg = LiveConfig(cut="full", concurrency=4, logical_lanes={"T": 1, "M": 1, "P": 1, "X": 1}, quiet_s=5, poll_s=5,
                     turn_timeout_s={"default": 60},
                     agents={"dots": AgentConfig(driver="fake", lanes={"T": 0, "M": 0, "P": 1, "X": 0})})
    factory = lambda: make("dots", {"bot_user_id": "UBOT"}, tmp_path, tmp_path,
                           env={"SLACK_USER_TOKEN": TOKEN}, transport=fake.transport, clock=clock)
    orch = Orchestrator(cfg, [case], load_base(), WorldFake(), {"dots": factory}, "r1", tmp_path / "r1",
                        clock=clock)
    run_dir = asyncio.run(orch.run())

    for variant in ("HG", "EN"):
        d = run_dir / "dots" / "I02" / variant
        meta = json.loads((d / "meta.json").read_text())
        assert meta["status"] == "ok", meta["status_detail"]
        assert meta["route"] == "slack-api" and meta["driver_version"] == "slack-app:A0DOTS"
        lines = [json.loads(x) for x in (d / "transcript.jsonl").read_text().splitlines()]
        agent = [(ln["text"], ln["unprompted"]) for ln in lines if ln["role"] == "agent" and ln["turn"] == 1]
        assert agent == [("Theek hai, bata dungi.", False), ("RoadLink ka ₹1,350 refund aa gaya hai.", True)]
        opening = next(ln for ln in lines if ln["kind"] == "opening")
        unprompted = next(ln for ln in lines if ln["unprompted"])
        assert unprompted["at_min"] == pytest.approx(opening["at_min"] + 18, abs=0.01)  # Slack's ts
        assert "[driver]" in (d / "driver.log").read_text() and TOKEN not in (d / "driver.log").read_text()
