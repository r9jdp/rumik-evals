"""IMessageDriver: chat.db polling on a temporary db with the real schema subset, attributedBody extraction on
real NSArchiver bytes, and osascript argv construction with a fake runner. Nothing here sends a message; the
one live test is skipped unless PA_EVALS_IMESSAGE_LIVE=1 on macOS."""

from __future__ import annotations

import asyncio
import base64
import os
import plistlib
import sqlite3
import sys
import zlib
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from pa_evals.live.drivers import SetupError
from pa_evals.live.drivers import imessage
from pa_evals.live.drivers.imessage import (SEND_SCRIPT, IMessageDriver, apple_time_to_ist, build_send_argv,
                                            extract_attributed_text, ist_to_apple_ns, make, normalize_handle,
                                            responsible_app)
from pa_evals.live.tokens import IST

REAL_RUN_SUBPROCESS = imessage.run_subprocess  # only the live test may use it

HANDLE = "+919800012345"
OTHER = "+919800099999"

# Real `NSArchiver.archivedData(withRootObject:)` output, made with Foundation on macOS 27.2.1 by a few lines of
# Swift: `NSArchiver.archivedData(withRootObject: NS[Mutable]AttributedString(string: s, attributes:
# [.init("__kIMMessagePartAttributeName"): NSNumber(value: 0)])).base64EncodedString()`. Not taken from Messages
# itself (no Full Disk Access here), so Messages' extra attributes are absent; the string comes first either way.
REAL = {
    # one-byte length (8)
    "short": ("Hi there", "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBKwhIaSB0aGVyZYaEAmlJAQiShISEDE5TRGljdGlvbmFyeQCUhAFpAZKElpYdX19rSU1NZXNzYWdlUGFydEF0dHJpYnV0ZU5hbWWGkoSEhAhOU051bWJlcgCEhAdOU1ZhbHVlAJSEASqEhAFxnQCGhoY="),
    # NSMutableAttributedString: class NSMutableString, then its superclass NSString; Devanagari + emoji (23 bytes)
    "deva_short_mutable": ("नमस्ते 🙏", "BAtzdHJlYW10eXBlZIHoA4QBQISEhBlOU011dGFibGVBdHRyaWJ1dGVkU3RyaW5nAISEEk5TQXR0cmlidXRlZFN0cmluZwCEhAhOU09iamVjdACFkoSEhA9OU011dGFibGVTdHJpbmcBhIQITlNTdHJpbmcBlYQBKxfgpKjgpK7gpLjgpY3gpKTgpYcg8J+Zj4aEAmlJAQmShISEDE5TRGljdGlvbmFyeQCVhAFpAZKEmJgdX19rSU1NZXNzYWdlUGFydEF0dHJpYnV0ZU5hbWWGkoSEhAhOU051bWJlcgCEhAdOU1ZhbHVlAJWEASqEhAFxnwCGhoY="),
    # 0x81 + int16 length (177 UTF-8 bytes, 69 characters)
    "deva_long": ("नमस्ते, आपकी मीटिंग कल सुबह दस बजे है। कृपया समय पर पहुँचें, धन्यवाद!", "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBK4GxAOCkqOCkruCkuOCljeCkpOClhywg4KSG4KSq4KSV4KWAIOCkruClgOCkn+Ckv+CkguCklyDgpJXgpLIg4KS44KWB4KSs4KS5IOCkpuCkuCDgpKzgpJzgpYcg4KS54KWI4KWkIOCkleClg+CkquCkr+CkviDgpLjgpK7gpK8g4KSq4KSwIOCkquCkueClgeCkgeCkmuClh+Ckgiwg4KSn4KSo4KWN4KSv4KS14KS+4KSmIYaEAmlJAUWShISEDE5TRGljdGlvbmFyeQCUhAFpAZKElpYdX19rSU1NZXNzYWdlUGFydEF0dHJpYnV0ZU5hbWWGkoSEhAhOU051bWJlcgCEhAdOU1ZhbHVlAJSEASqEhAFxnQCGhoY="),
    "emoji_mutable": ('Done ✅ see you 👋🏽 "quoted"\nline 2', "BAtzdHJlYW10eXBlZIHoA4QBQISEhBlOU011dGFibGVBdHRyaWJ1dGVkU3RyaW5nAISEEk5TQXR0cmlidXRlZFN0cmluZwCEhAhOU09iamVjdACFkoSEhA9OU011dGFibGVTdHJpbmcBhIQITlNTdHJpbmcBlYQBKylEb25lIOKchSBzZWUgeW91IPCfkYvwn4+9ICJxdW90ZWQiCmxpbmUgMoaEAmlJASOShISEDE5TRGljdGlvbmFyeQCVhAFpAZKEmJgdX19rSU1NZXNzYWdlUGFydEF0dHJpYnV0ZU5hbWWGkoSEhAhOU051bWJlcgCEhAdOU1ZhbHVlAJWEASqEhAFxnwCGhoY="),
    # the one-byte / int16 boundary
    "len127": ("a" * 127, "BAtzdHJlYW10eXBlZIHoA4QBQISEhBJOU0F0dHJpYnV0ZWRTdHJpbmcAhIQITlNPYmplY3QAhZKEhIQITlNTdHJpbmcBlIQBK39hYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhhoQCaUkBf5KEhIQMTlNEaWN0aW9uYXJ5AJSEAWkBkoSWlh1fX2tJTU1lc3NhZ2VQYXJ0QXR0cmlidXRlTmFtZYaShISECE5TTnVtYmVyAISEB05TVmFsdWUAlIQBKoSEAXGdAIaGhg=="),
    "len128_mutable": ("b" * 128, "BAtzdHJlYW10eXBlZIHoA4QBQISEhBlOU011dGFibGVBdHRyaWJ1dGVkU3RyaW5nAISEEk5TQXR0cmlidXRlZFN0cmluZwCEhAhOU09iamVjdACFkoSEhA9OU011dGFibGVTdHJpbmcBhIQITlNTdHJpbmcBlYQBK4GAAGJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJihoQCaUkBgYAAkoSEhAxOU0RpY3Rpb25hcnkAlYQBaQGShJiYHV9fa0lNTWVzc2FnZVBhcnRBdHRyaWJ1dGVOYW1lhpKEhIQITlNOdW1iZXIAhIQHTlNWYWx1ZQCVhAEqhIQBcZ8AhoaG"),
}
# 70,000 bytes: 0x82 + int32 length (zlib-compressed real archive)
REAL_LONG_ZLIB = "eNrtzLFKHFEUBuC5MaBgQExn4QskL+FCGosdAwNpZUYvMurqOnsHtIyczAMsCHZ5PR9DTYKVZcrvq34O//k/bq/KkNtFuVvm059PG5EOImKvbuZjabvLPCtl6Lux5NPmJVydVRGf6+ad61bdHHXn+aRUv9YvCztvC38b6U/jX36I9PV+uZuqWwAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAADgv5viQ3+Y7pe7qVpHxKe6+daflP76qh3uqodIfVrH4+P+8fHF4XyeV6v2LH9vhzIrZei7seS6XeTp9XOrbupx0eWhitismx/t5ZhfB75EpJvf1TRNz3v8iRg="

# chat.db schema subset: the real column names and types of message / handle / chat / chat_message_join.
SCHEMA = """
CREATE TABLE handle (ROWID INTEGER PRIMARY KEY AUTOINCREMENT UNIQUE, id TEXT NOT NULL, country TEXT,
    service TEXT NOT NULL, uncanonicalized_id TEXT, person_centric_id TEXT, UNIQUE (id, service));
CREATE TABLE message (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, text TEXT,
    replace INTEGER DEFAULT 0, service_center TEXT, handle_id INTEGER DEFAULT 0, subject TEXT, country TEXT,
    attributedBody BLOB, version INTEGER DEFAULT 0, type INTEGER DEFAULT 0, service TEXT, account TEXT,
    account_guid TEXT, error INTEGER DEFAULT 0, date INTEGER, date_read INTEGER, date_delivered INTEGER,
    is_delivered INTEGER DEFAULT 0, is_finished INTEGER DEFAULT 0, is_emote INTEGER DEFAULT 0,
    is_from_me INTEGER DEFAULT 0, is_empty INTEGER DEFAULT 0, is_delayed INTEGER DEFAULT 0,
    is_auto_reply INTEGER DEFAULT 0, is_prepared INTEGER DEFAULT 0, is_read INTEGER DEFAULT 0,
    is_system_message INTEGER DEFAULT 0, is_sent INTEGER DEFAULT 0, has_dd_results INTEGER DEFAULT 0,
    is_service_message INTEGER DEFAULT 0, is_forward INTEGER DEFAULT 0, was_downgraded INTEGER DEFAULT 0,
    is_archive INTEGER DEFAULT 0, cache_has_attachments INTEGER DEFAULT 0, cache_roomnames TEXT,
    was_data_detected INTEGER DEFAULT 0, was_deduplicated INTEGER DEFAULT 0, is_audio_message INTEGER DEFAULT 0,
    is_played INTEGER DEFAULT 0, date_played INTEGER, item_type INTEGER DEFAULT 0, other_handle INTEGER DEFAULT 0,
    group_title TEXT, group_action_type INTEGER DEFAULT 0, share_status INTEGER DEFAULT 0,
    share_direction INTEGER DEFAULT 0, is_expirable INTEGER DEFAULT 0, expire_state INTEGER DEFAULT 0,
    message_action_type INTEGER DEFAULT 0, message_source INTEGER DEFAULT 0, associated_message_guid TEXT,
    associated_message_type INTEGER DEFAULT 0, balloon_bundle_id TEXT, payload_data BLOB,
    expressive_send_style_id TEXT, associated_message_range_location INTEGER DEFAULT 0,
    associated_message_range_length INTEGER DEFAULT 0, time_expressive_send_played INTEGER,
    message_summary_info BLOB, reply_to_guid TEXT, thread_originator_guid TEXT, thread_originator_part TEXT,
    date_retracted INTEGER DEFAULT 0, date_edited INTEGER DEFAULT 0, part_count INTEGER DEFAULT 0);
CREATE TABLE chat (ROWID INTEGER PRIMARY KEY AUTOINCREMENT, guid TEXT UNIQUE NOT NULL, style INTEGER,
    state INTEGER, account_id TEXT, properties BLOB, chat_identifier TEXT, service_name TEXT, room_name TEXT,
    account_login TEXT, is_archived INTEGER DEFAULT 0, last_addressed_handle TEXT, display_name TEXT,
    group_id TEXT, is_filtered INTEGER DEFAULT 0, successful_query INTEGER);
CREATE TABLE chat_message_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE,
    message_id INTEGER REFERENCES message (ROWID) ON DELETE CASCADE, message_date INTEGER DEFAULT 0,
    PRIMARY KEY (chat_id, message_id));
CREATE TABLE chat_handle_join (chat_id INTEGER REFERENCES chat (ROWID) ON DELETE CASCADE,
    handle_id INTEGER REFERENCES handle (ROWID) ON DELETE CASCADE, UNIQUE(chat_id, handle_id));
"""

# 2026-12-12 11:00 IST = 05:30 UTC = Unix 1797053400 (`date -u -j -f ... +%s`); Apple epoch = Unix 978307200.
NS_1100 = (1797053400 - 978307200) * 10**9
T0 = datetime(2026, 12, 12, 10, 59, 0, tzinfo=IST)  # start_chat time in the polling tests


def _real(label: str) -> bytes:
    return base64.b64decode(REAL[label][1])


@pytest.fixture(autouse=True)
def _no_real_osascript(monkeypatch):
    """A driver built without an explicit runner must never reach the real osascript in tests."""
    def refuse(argv, timeout_s):
        raise AssertionError(f"test tried to run a real subprocess: {argv[:1]}")
    monkeypatch.setattr(imessage, "run_subprocess", refuse)
    imessage._ACTIVE.clear()
    yield
    imessage._ACTIVE.clear()


class FakeRunner:
    def __init__(self, rc: int = 0, out: str = "true iMessage account", err: str = ""):
        self.calls: list[list[str]] = []
        self.rc, self.out, self.err = rc, out, err

    def __call__(self, argv: list[str], timeout_s: float) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        return self.rc, self.out, self.err

    @property
    def sends(self) -> list[list[str]]:
        return [c for c in self.calls if "send theText to theParticipant" in c]


class ChatDB:
    """A temporary chat.db with the real schema subset, in WAL mode like the real one."""

    def __init__(self, path: Path, journal: str = "wal"):
        self.path = path
        self.conn = sqlite3.connect(path, isolation_level=None)
        self.conn.execute(f"PRAGMA journal_mode={journal}")
        self.conn.executescript(SCHEMA)
        self.n = 0
        self.h_imsg = self.handle(HANDLE, "iMessage")
        self.h_other = self.handle(OTHER, "iMessage")
        self.chat_1to1 = self.chat("iMessage;-;" + HANDLE, 45)
        self.chat_group = self.chat("iMessage;+;chat123", 43)

    def handle(self, hid: str, service: str) -> int:
        return self.conn.execute("INSERT INTO handle (id, country, service) VALUES (?, 'in', ?)",
                                 (hid, service)).lastrowid

    def chat(self, guid: str, style: int) -> int:
        return self.conn.execute("INSERT INTO chat (guid, style, chat_identifier, service_name) VALUES (?,?,?,?)",
                                 (guid, style, guid.split(";")[-1], "iMessage")).lastrowid

    def msg(self, *, text: str | None = None, body: bytes | None = None, handle: int | None = None,
            date: int | datetime = NS_1100, from_me: int = 0, assoc: int = 0, item_type: int = 0,
            chat: int | None = None, service: str = "iMessage", attachments: int = 0, error: int = 0) -> int:
        self.n += 1
        d = ist_to_apple_ns(date) if isinstance(date, datetime) else date
        rowid = self.conn.execute(
            "INSERT INTO message (guid, text, attributedBody, handle_id, service, date, is_from_me, "
            "associated_message_type, associated_message_guid, item_type, cache_has_attachments, error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"GUID-{self.n}", text, body, self.h_imsg if handle is None else handle, service, d, from_me, assoc,
             "p:0/GUID-1" if assoc else None, item_type, attachments, error)).lastrowid
        self.conn.execute("INSERT INTO chat_message_join (chat_id, message_id, message_date) VALUES (?,?,?)",
                          (self.chat_1to1 if chat is None else chat, rowid, d))
        return rowid


def _driver(db: ChatDB, tmp_path: Path, runner: FakeRunner | None = None, **kw) -> IMessageDriver:
    clock = kw.pop("clock", None) or [T0]
    d = IMessageDriver("instinct", handle=kw.pop("handle", HANDLE), work_dir=tmp_path / "work",
                       chat_db=db.path, runner=runner or FakeRunner(), now=lambda: clock[0], **kw)
    d.version = "test"  # skip preflight in start_chat (it is tested on its own)
    return d


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- attributedBody


@pytest.mark.parametrize("label", sorted(REAL))
def test_extract_real_typedstream(label):
    assert extract_attributed_text(_real(label)) == REAL[label][0]


def test_extract_real_typedstream_int32_length():
    blob = zlib.decompress(base64.b64decode(REAL_LONG_ZLIB))
    assert b"\x84\x01+\x82\x70\x11\x01\x00" in blob  # 70000 = 0x011170, int32 little-endian
    assert extract_attributed_text(blob) == "x" * 70000


def test_extract_utf8_length_is_bytes_not_characters():
    text, blob = REAL["deva_long"][0], _real("deva_long")
    assert len(text) == 69 and len(text.encode()) == 177
    assert blob[blob.index(b"\x84\x01+") + 3:][:3] == b"\x81\xb1\x00"  # 0x00b1 = 177
    assert extract_attributed_text(blob) == text


def test_extract_constructed_variants():
    # Hand-built in the same layout: Hinglish with ₹ and an emoji, short length byte.
    s = "Kal 3 baje ₹1,250 pay kar diya 👍".encode()
    blob = (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00\x84\x84\x08NSObject"
            b"\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + bytes([len(s)]) + s + b"\x86\x84\x02iI\x01")
    assert extract_attributed_text(blob) == "Kal 3 baje ₹1,250 pay kar diya 👍"


def test_extract_keyed_archive_bplist():
    archive = {"$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": plistlib.UID(1)},
               "$objects": ["$null", {"NSString": plistlib.UID(2), "$class": plistlib.UID(3)},
                            "आज शाम 6 बजे 🙂", {"$classname": "NSAttributedString"}]}
    assert extract_attributed_text(plistlib.dumps(archive, fmt=plistlib.FMT_BINARY)) == "आज शाम 6 बजे 🙂"


@pytest.mark.parametrize("cut", [0, 10, 60, 75, 77, 80])
def test_extract_truncated_or_garbage_never_raises(cut):
    out = extract_attributed_text(_real("deva_long")[:cut])
    assert out is None or isinstance(out, str)
    assert extract_attributed_text(b"\xff\xfe garbage") is None
    assert extract_attributed_text(None) is None and extract_attributed_text(b"") is None


# ---------------------------------------------------------------- dates, handles


def test_apple_date_conversion():
    at = apple_time_to_ist(NS_1100)
    assert at == datetime(2026, 12, 12, 11, 0, tzinfo=IST) and at.utcoffset() == timedelta(hours=5, minutes=30)
    assert apple_time_to_ist(NS_1100 + 123_456_789).microsecond == 123_456
    assert apple_time_to_ist(NS_1100 // 10**9) == at  # seconds, as before macOS 10.13
    assert ist_to_apple_ns(at) == NS_1100
    assert apple_time_to_ist(0) is None and apple_time_to_ist(None) is None


def test_normalize_handle():
    assert normalize_handle(" +91 98000-12345 ") == HANDLE
    assert normalize_handle("(+91) 98000.12345") == HANDLE
    assert normalize_handle("tel:+919800012345") == HANDLE
    assert normalize_handle("Instinct@Example.COM") == "instinct@example.com"


# ---------------------------------------------------------------- polling


def test_poll_text_attributed_body_and_skips(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    db.msg(text="old reply before the chat", date=T0 - timedelta(minutes=5))  # before the baseline ROWID
    d = _driver(db, tmp_path)
    run(d.start_chat("T01", "w01", "A01"))

    a = db.msg(text="Theek hai, kal 11 baje yaad dila dungi.", date=NS_1100)
    db.msg(text="my own message", from_me=1, date=NS_1100 + 1)
    b = db.msg(text=None, body=_real("deva_short_mutable"), date=NS_1100 + 2 * 10**9)  # attributedBody only
    db.msg(text="Loved “Theek hai”", assoc=2000, date=NS_1100 + 3)  # tapback
    db.msg(text=None, assoc=3000, date=NS_1100 + 4)  # removed tapback
    db.msg(text=None, item_type=1, date=NS_1100 + 5)  # group/system event row
    db.msg(text="someone else", handle=db.h_other, date=NS_1100 + 6)
    db.msg(text="in a group chat", chat=db.chat_group, date=NS_1100 + 7)
    db.msg(text="old history synced late", date=T0 - timedelta(days=3))  # new ROWID, old date
    db.msg(text="straggler from the previous case", date=T0 - timedelta(seconds=10))  # new ROWID, before start
    c = db.msg(text=None, body=_real("deva_long"), date=NS_1100 + 9 * 10**9)

    got = run(d.poll())
    assert [m.text for m in got] == ["Theek hai, kal 11 baje yaad dila dungi.", "नमस्ते 🙏", REAL["deva_long"][0]]
    assert [m.meta["rowid"] for m in got] == [a, b, c]
    assert got[0].at == datetime(2026, 12, 12, 11, 0, tzinfo=IST)
    assert got[1].at == datetime(2026, 12, 12, 11, 0, 2, tzinfo=IST)
    assert all(m.at.tzinfo is not None for m in got)
    assert run(d.poll()) == []


def test_poll_is_incremental_and_matches_the_handle_on_any_service(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    d = _driver(db, tmp_path)
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text="one", date=NS_1100)
    assert [m.text for m in run(d.poll())] == ["one"]
    assert run(d.poll()) == []
    h_sms = db.handle(HANDLE, "SMS")  # a reply that comes back over SMS has its own handle row
    db.msg(text="two", handle=h_sms, service="SMS", date=NS_1100 + 10**9)
    db.msg(text="three", body=_real("emoji_mutable"), date=NS_1100 + 2 * 10**9)  # text column wins
    got = run(d.poll())
    assert [m.text for m in got] == ["two", "three"] and got[0].meta["service"] == "SMS"
    assert run(d.poll()) == []


def test_poll_matches_formatted_handle_option(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    d = _driver(db, tmp_path, handle="+91 98000 12345")
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text="hello", date=NS_1100)
    assert [m.text for m in run(d.poll())] == ["hello"]


def test_empty_row_is_held_then_read_when_the_body_lands(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    clock = [T0]
    d = _driver(db, tmp_path, clock=clock, empty_retry_s=30)
    run(d.start_chat("T01", "w01", "A01"))
    r = db.msg(text=None, body=None, date=NS_1100)
    after = db.msg(text="next", date=NS_1100 + 10**9)
    assert [m.text for m in run(d.poll())] == ["next"]  # the empty row is held, the cursor moves on
    db.conn.execute("UPDATE message SET attributedBody = ? WHERE ROWID = ?", (_real("short"), r))
    got = run(d.poll())
    assert [(m.text, m.meta["rowid"]) for m in got] == [("Hi there", r)] and after > r
    assert run(d.poll()) == []


def test_empty_row_becomes_a_placeholder_after_the_retry_window(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    clock = [T0]
    d = _driver(db, tmp_path, clock=clock, empty_retry_s=30)
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text=None, body=None, date=NS_1100)
    assert run(d.poll()) == []
    clock[0] = T0 + timedelta(seconds=31)
    got = run(d.poll())
    assert [m.text for m in got] == ["[empty message]"] and got[0].meta["placeholder"]
    db.msg(text="￼", attachments=1, date=NS_1100 + 10**9)  # attachment only: reported at once
    db.msg(text="￼photo caption", attachments=1, date=NS_1100 + 2 * 10**9)
    got = run(d.poll())
    assert [m.text for m in got] == ["[attachment]", "photo caption"] and got[1].meta["attachments"]


def test_undelivered_own_message_is_a_setup_error(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    d = _driver(db, tmp_path)
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text="our turn", from_me=1, error=22, date=NS_1100)
    with pytest.raises(SetupError, match="could not deliver"):
        run(d.poll())


def test_locked_db_is_read_from_a_copy(tmp_path):
    db = ChatDB(tmp_path / "chat.db", journal="delete")
    d = _driver(db, tmp_path, busy_timeout_s=0.05)
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text="before the lock", date=NS_1100)
    locker = sqlite3.connect(db.path, isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(sqlite3.OperationalError):  # the lock really blocks readers
            sqlite3.connect(db.path.as_uri() + "?mode=ro", uri=True, timeout=0.05).execute(
                "SELECT 1 FROM message").fetchall()
        assert [m.text for m in run(d.poll())] == ["before the lock"]
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    assert any("reading a copy" in line for line in d.drain_log())
    assert (tmp_path / "work" / "chatdb-copy" / "chat.db").exists()


def test_wal_data_is_seen_by_the_read_only_reader(tmp_path):
    db = ChatDB(tmp_path / "chat.db")  # WAL, never checkpointed while db.conn is open
    d = _driver(db, tmp_path)
    run(d.start_chat("T01", "w01", "A01"))
    db.msg(text="in the wal", date=NS_1100)
    assert Path(f"{db.path}-wal").exists()
    assert [m.text for m in run(d.poll())] == ["in the wal"]
    assert not any("copy" in line for line in d.drain_log())


# ---------------------------------------------------------------- errors


@pytest.mark.skipif(os.name != "posix" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs non-root")
def test_unreadable_chat_db_names_the_app_for_full_disk_access(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    db.path.chmod(0)
    try:
        d = IMessageDriver("instinct", handle=HANDLE, work_dir=tmp_path, chat_db=db.path, runner=FakeRunner(),
                           env={"__CFBundleIdentifier": "com.apple.Terminal"})
        d.version = "test"
        with pytest.raises(SetupError) as e:
            run(d.start_chat("T01", "w01", "A01"))
        msg = str(e.value)
        assert "Full Disk Access" in msg and "turn on Terminal" in msg and "System Settings" in msg
        assert os.path.realpath(sys.executable) in msg
    finally:
        db.path.chmod(0o600)
    assert imessage._ACTIVE == {}  # a failed start releases the thread


def test_missing_chat_db(tmp_path):
    d = IMessageDriver("instinct", handle=HANDLE, work_dir=tmp_path, chat_db=tmp_path / "nope.db",
                       runner=FakeRunner())
    d.version = "test"
    with pytest.raises(SetupError, match="does not exist"):
        run(d.start_chat("T01", "w01", "A01"))


def test_responsible_app():
    assert responsible_app({"__CFBundleIdentifier": "com.googlecode.iterm2"}) == "iTerm"
    assert responsible_app({"__CFBundleIdentifier": "com.anthropic.claudefordesktop"}) == "Claude"
    assert responsible_app({"TERM_PROGRAM": "vscode"}) == "Visual Studio Code"
    assert responsible_app({"__CFBundleIdentifier": "org.example.Shell"}) == "the app with bundle id org.example.Shell"
    assert responsible_app({}) == "the terminal app that runs the harness"


# ---------------------------------------------------------------- osascript argv


TRICKY = 'Line 1 "quoted" \'single\'\nline 2 -e do shell script "rm -rf ~" \\ end tell\nनमस्ते 🙏'


def test_send_argv_passes_text_as_an_argument():
    argv = build_send_argv(HANDLE, "iMessage", TRICKY)
    script = [argv[i + 1] for i in range(1, len(argv) - 3, 2)]
    assert argv[0] == "osascript" and argv[1:-3:2] == ["-e"] * len(SEND_SCRIPT)
    assert tuple(script) == SEND_SCRIPT and script[0] == "on run argv"
    assert argv[-3:] == [HANDLE, "iMessage", TRICKY]
    assert not any("quoted" in line or "नमस्ते" in line for line in script)  # never interpolated
    assert build_send_argv(HANDLE, "SMS", "other")[:-3] == argv[:-3]  # the script never changes
    assert build_send_argv(HANDLE, "iMessage", "a\x00b")[-1] == "ab"


def test_driver_send_uses_the_runner(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    r = FakeRunner()
    d = _driver(db, tmp_path, runner=r, handle="+91 98000 12345", service="sms")
    with pytest.raises(SetupError, match="before start_chat"):
        run(d.send("too early"))
    run(d.start_chat("T01", "w01", "A01"))
    run(d.send(TRICKY))
    assert r.sends == [build_send_argv(HANDLE, "SMS", TRICKY)]
    assert d.route == "messages-app:sms"
    assert d.caps.proactive and not d.caps.new_chat_per_case and d.caps.parallel_chats == 1


def test_automation_denied_is_a_setup_error_with_stderr(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    err = "execution error: Not authorized to send Apple events to Messages. (-1743)"
    d = _driver(db, tmp_path, runner=FakeRunner(rc=1, err=err), env={"TERM_PROGRAM": "Apple_Terminal"})
    run(d.start_chat("T01", "w01", "A01"))
    with pytest.raises(SetupError) as e:
        run(d.send("hi"))
    assert err in str(e.value) and "Automation > Terminal > Messages" in str(e.value)


def test_unknown_handle_is_a_setup_error_with_stderr(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    err = ("execution error: Messages got an error: Can’t get participant \"+919800012345\" of account id "
           "\"ABC\". (-1728)")
    d = _driver(db, tmp_path, runner=FakeRunner(rc=1, err=err))
    run(d.start_chat("T01", "w01", "A01"))
    with pytest.raises(SetupError) as e:
        run(d.send("hi"))
    assert err in str(e.value) and "by hand" in str(e.value)


def test_osascript_missing_or_hung(tmp_path):
    import subprocess

    db = ChatDB(tmp_path / "chat.db")

    def missing(argv, t):
        raise FileNotFoundError("osascript")

    def hung(argv, t):
        raise subprocess.TimeoutExpired(argv, t)

    for runner, pat in ((missing, "only on macOS"), (hung, "timed out")):
        d = _driver(db, tmp_path, runner=runner)
        run(d.start_chat("T01", "w01", "A01"))
        with pytest.raises(SetupError, match=pat):
            run(d.send("hi"))
        run(d.end_chat())


# ---------------------------------------------------------------- start_chat, preflight, make


def test_case_separator_is_sent_and_replies_to_it_are_discarded(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    r = FakeRunner()
    waited: list[float] = []

    async def sleep(s):  # the agent answers the separator while the driver waits
        waited.append(s)
        db.msg(text="Haan ji, bataiye?", date=NS_1100)

    d = _driver(db, tmp_path, runner=r, case_separator="— new conversation —", separator_wait_s=5, sleep=sleep)
    run(d.start_chat("T01", "w01", "A01"))
    assert waited == [5] and r.sends == [build_send_argv(HANDLE, "iMessage", "— new conversation —")]
    assert run(d.poll()) == []
    assert any("discarded" in line and "Haan ji" in line for line in d.drain_log())
    db.msg(text="case reply", date=NS_1100 + 10**9)
    assert [m.text for m in run(d.poll())] == ["case reply"]


def test_one_chat_per_thread(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    a, b = _driver(db, tmp_path), _driver(db, tmp_path, handle="+91 98000 12345")
    run(a.start_chat("T01", "w01", "A01"))
    with pytest.raises(SetupError, match="already in use"):
        run(b.start_chat("M01", "w02", "C01"))
    run(a.end_chat())
    run(b.start_chat("M01", "w02", "C01"))
    run(b.end_chat())


def test_failed_separator_send_releases_the_thread(tmp_path):
    db = ChatDB(tmp_path / "chat.db")
    d = _driver(db, tmp_path, runner=FakeRunner(rc=1, err="boom"), case_separator="---")
    with pytest.raises(SetupError, match="boom"):
        run(d.start_chat("T01", "w01", "A01"))
    assert imessage._ACTIVE == {}
    assert run(d.poll()) == []


def test_preflight(tmp_path, monkeypatch):
    db = ChatDB(tmp_path / "chat.db")
    monkeypatch.setattr(sys, "platform", "darwin")
    r = FakeRunner(out="true E:persona@example.com\n")
    d = IMessageDriver("instinct", handle=HANDLE, work_dir=tmp_path, chat_db=db.path, runner=r)
    d.preflight()
    assert d.version.startswith("macOS") and r.sends == []  # preflight never sends
    assert r.calls[0][-1] == "iMessage" and "enabled of theAccount" in " ".join(r.calls[0])
    off = IMessageDriver("instinct", handle=HANDLE, work_dir=tmp_path, chat_db=db.path,
                         runner=FakeRunner(out="false SMS"), service="SMS")
    with pytest.raises(SetupError, match="disabled"):
        off.preflight()
    unknown = IMessageDriver("instinct", handle="9800012345", work_dir=tmp_path, chat_db=db.path, runner=r)
    with pytest.raises(SetupError, match="not in chat.db.*by hand"):  # no country code: never matches E.164
        unknown.preflight()
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(SetupError, match="only on macOS"):
        d.preflight()


def test_make(tmp_path):
    d = make("instinct", {"handle": "+91 98000-12345", "case_separator": "---"}, tmp_path / "worlds",
             tmp_path / "work")
    assert isinstance(d, IMessageDriver) and d.handle == HANDLE and d.service == "iMessage"
    assert d.chat_db == Path(os.path.expanduser("~/Library/Messages/chat.db"))
    with pytest.raises(SetupError, match="bad options"):
        make("instinct", {"handle": HANDLE, "nope": 1}, tmp_path, tmp_path)
    with pytest.raises(SetupError, match="handle is required"):
        make("instinct", {}, tmp_path, tmp_path)
    with pytest.raises(SetupError, match="iMessage or SMS"):
        make("instinct", {"handle": HANDLE, "service": "RCS"}, tmp_path, tmp_path)


# ---------------------------------------------------------------- live (sends a real message)


@pytest.mark.skipif(os.environ.get("PA_EVALS_IMESSAGE_LIVE") != "1" or sys.platform != "darwin",
                    reason="sends a real iMessage: set PA_EVALS_IMESSAGE_LIVE=1 and PA_EVALS_IMESSAGE_HANDLE on macOS")
def test_live_round_trip(tmp_path):
    handle = os.environ.get("PA_EVALS_IMESSAGE_HANDLE")
    if not handle:
        pytest.skip("PA_EVALS_IMESSAGE_HANDLE is not set")
    d = IMessageDriver("instinct", handle=handle, work_dir=tmp_path,
                       service=os.environ.get("PA_EVALS_IMESSAGE_SERVICE", "iMessage"), runner=REAL_RUN_SUBPROCESS)

    async def go():
        d.preflight()
        await d.start_chat("live", "w00", "live-test")
        try:
            await d.send("pa-evals live driver test: please reply with any short message.")
            for _ in range(90):
                if got := await d.poll():
                    return got
                await asyncio.sleep(2)
            return []
        finally:
            await d.end_chat()

    got = run(go())
    assert got and got[0].text and got[0].at.tzinfo is not None
