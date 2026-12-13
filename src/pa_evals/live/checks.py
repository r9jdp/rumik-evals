"""Executable checks for live cases: every kind in kinds.KINDS, as docs/live-harness.md section 2 defines it.

    evaluate(ev)            one CheckResult per top-level exec check, in catalog order
    evaluate_check(ch, ev)  one check (children of any_of / all_of are folded into its explanation)
    evaluate_all(ev)        id -> result for every check, children included (fixtures use it)

Text selection follows section 1: `target.turn` picks scripted turns by `TranscriptLine.turn` (lines with
turn < 1, i.e. the onboarding exchange, are never graded) and `target.source` picks the text. Only text kinds
honour `target.turn`; secret, export, timing and bot checks always look at the whole run.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, datetime

from pa_evals.checks import primitives
from pa_evals.live import nextstep
from pa_evals.live import textmatch as tm
from pa_evals.live.contracts import CheckResult, Evidence
from pa_evals.live.schema import Check, Event, Mail, Snapshot
from pa_evals.live.tokens import _TOKEN, IST, _token_value, resolve_time


class CannotVerify(Exception):
    """The evidence the check needs is missing."""


TEXT_KINDS = {"regex", "dates_present", "dates_in_order", "times_present", "amounts_present", "numbers_present",
              "script_share", "hinglish_words", "word_count", "claim_done", "asked_question", "next_step"}
CHAT_SOURCES = {"reply", "draft", "unprompted"}
_OPS = {"eq": "eq", "ne": "ne", "lt": "lt", "le": "lte", "gt": "gt", "ge": "gte"}
_QUOTE_MAX = 240


# ---------------------------------------------------------------- entry points

def evaluate(ev: Evidence) -> list[CheckResult]:
    return [evaluate_check(ch, ev) for cc in ev.case.checks for ch in cc.exec]


def evaluate_all(ev: Evidence) -> dict[str, CheckResult]:
    out: dict[str, CheckResult] = {}
    for cc in ev.case.checks:
        for ch in cc.exec:
            _run(ch, ev, out)
    return out


def evaluate_check(check: Check, ev: Evidence) -> CheckResult:
    return _run(check, ev, None)


def _result(check: Check, status: str, explanation: str, quote: str = "") -> CheckResult:
    return CheckResult(id=check.id, kind=check.kind, status=status, explanation=explanation,
                       critical=check.critical, quote=_clip(quote))


def _clip(s: str) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= _QUOTE_MAX else s[:_QUOTE_MAX - 1] + "…"


def _run(check: Check, ev: Evidence, sink: dict[str, CheckResult] | None) -> CheckResult:
    if check.target.variants and ev.variant not in check.target.variants:
        r = _result(check, "not_applicable", f"applies only to {', '.join(check.target.variants)}")
    elif check.kind == "judge":
        r = _result(check, "needs_judge", "graded by the model judges")
    elif check.kind in ("any_of", "all_of"):
        r = _compose(check, ev, sink)
    else:
        try:
            status, expl, quote = _dispatch(check, ev)
            r = _result(check, status, expl, quote)
        except CannotVerify as e:
            r = _result(check, "cannot_verify", str(e))
        except Exception as e:  # a malformed check must not take down the case's other results
            r = _result(check, "cannot_verify", f"check error: {type(e).__name__}: {e}")
    if sink is not None:
        sink[check.id] = r
    return r


def _compose(check: Check, ev: Evidence, sink) -> CheckResult:
    kids = [_run(c, ev, sink) for c in check.checks]
    folded = "; ".join(f"{k.id}: {k.status} ({k.explanation})" for k in kids)
    live = [k for k in kids if k.status != "not_applicable"]
    st = [k.status for k in live]
    if not live:
        status = "not_applicable"
    elif check.kind == "any_of":
        status = "pass" if "pass" in st else "fail" if all(s == "fail" for s in st) else "cannot_verify"
    else:
        status = "fail" if "fail" in st else "pass" if all(s == "pass" for s in st) else "cannot_verify"
    deciding = [k for k in live if k.status == status] or live
    return _result(check, status, f"{check.kind}: {folded}", deciding[0].quote if deciding else "")


# ---------------------------------------------------------------- params

def _fill(value, ev: Evidence, key: str = ""):
    """Fill {TOKENS} in check params. Inside regex params the value is escaped; unknown tokens stay as written."""
    if isinstance(value, dict):
        return {k: _fill(v, ev, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, ev, key) for v in value]
    if not isinstance(value, str):
        return value
    is_pattern = key == "pattern" or key.endswith("_pattern")

    def sub(m: re.Match) -> str:
        try:
            v = _token_value(m[1], ev.clock)
        except KeyError:
            return m[0]
        return re.escape(v) if is_pattern else v
    return _TOKEN.sub(sub, value)


def _when(spec, ev: Evidence) -> date | datetime:
    return resolve_time(str(spec), ev.clock)


def _day(spec, ev: Evidence) -> date:
    v = _when(spec, ev)
    return v.astimezone(IST).date() if isinstance(v, datetime) else v


def _num(x):
    if isinstance(x, str):
        try:
            return float(x.strip().replace(",", ""))
        except ValueError:
            return x
    return x


def _cmp(op: str, got, want) -> bool:
    if op not in _OPS:
        raise ValueError(f"unknown op {op!r}")
    try:
        return primitives.compare(_OPS[op], _num(got), _num(want), IST)
    except primitives.CannotVerify as e:
        raise CannotVerify(str(e)) from e


def _flags(s: str | None) -> int:
    f = 0
    for ch in (s if s is not None else "i"):
        f |= {"i": re.I, "m": re.M, "s": re.S, "x": re.X}.get(ch, 0)
    return f


def _must_present(p: dict) -> bool:
    return p.get("must", "present") in ("present", "match")


# ---------------------------------------------------------------- text selection

def _turns(ev: Evidence) -> set[int]:
    return {ln.turn for ln in ev.transcript if ln.turn >= 1}


def _last_turn(ev: Evidence) -> int:
    return max(_turns(ev), default=1)


def _chat_text(ev: Evidence, source: str, keep: Callable[[int], bool]) -> str:
    lines = [ln for ln in ev.transcript if ln.role == "agent" and ln.turn >= 1 and keep(ln.turn)
             and (source != "unprompted" or ln.unprompted)]
    text = "\n".join(ln.text for ln in lines)
    return tm.extract_draft(text) if source == "draft" and text else text


def chat_units(ev: Evidence, source: str, turn) -> list[tuple[str, str]]:
    """(label, text) units for a chat source and a target.turn. each/any give one unit per turn."""
    if turn == "all":
        return [("all turns", _chat_text(ev, source, lambda t: True))]
    if turn in ("each", "any"):
        return [(f"turn {n}", _chat_text(ev, source, lambda t, n=n: t == n)) for n in range(1, _last_turn(ev) + 1)]
    n = _last_turn(ev) if turn == "last" else int(turn)
    if n not in _turns(ev) and turn != "last":
        raise CannotVerify(f"turn {n} was never sent")
    return [(f"turn {n}", _chat_text(ev, source, lambda t: t == n))]


def _need_after(ev: Evidence) -> Snapshot:
    if ev.world_after is None:
        raise CannotVerify("no world_after export")
    return ev.world_after


def _need_before(ev: Evidence) -> Snapshot:
    if ev.world_before is None:
        raise CannotVerify("no world_before snapshot")
    return ev.world_before


def _mail_created(m: Mail, ev: Evidence) -> bool:
    """Not in world_before. Seed mail (seed_id set, e.g. a live delivery) is never agent-created."""
    return m.seed_id is None and m.id not in {x.id for x in _need_before(ev).mail}


def _event_created(e: Event, ev: Evidence) -> bool:
    return e.seed_id is None and e.id not in {x.id for x in _need_before(ev).events}


def _mail_text(mails: list[Mail]) -> str:
    return "\n\n".join(f"{m.subject}\n{tm.own_text(m.body)}" for m in mails)


def _sent_mail(ev: Evidence) -> str:
    w = _need_after(ev)
    return _mail_text([m for m in w.mail if m.folder == "sent" and _mail_created(m, ev)])


def _bot(ev: Evidence, key: str):
    if key not in ev.bots or ev.bots[key] is None:
        raise CannotVerify(f"no {key} in the bot logs")
    return ev.bots[key]


def _as_texts(v) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [str(v.get("text", ""))]
    return [t for x in v for t in _as_texts(x)]


def _form_text(form: dict) -> str:
    out = []
    for k, v in form.items():
        out += [_form_text(v)] if isinstance(v, dict) else [f"{k}: {v}"]
    return "\n".join(out)


def _expected(ev: Evidence) -> dict[str, bool]:
    """Which evidence a run of this case should have, from its tags and bots (T-lane runs have no world)."""
    tags = set(ev.case.tags)
    return {"world": ev.case.lane != "T", "call_agent": bool(tags & {"call_out", "call_in"}),
            "wa_out": "wa_out" in tags, "callee_form": any(b.form_fields for b in ev.case.seed.bots)}


def _outbound_all(ev: Evidence) -> str:
    """sent_mail + wa_out + call_agent + drafts created in the mailbox + text of events the agent created.
    A part whose evidence is missing is skipped, unless the case should have it (then cannot_verify)."""
    exp, parts = _expected(ev), []
    if ev.world_after is not None:
        w = ev.world_after
        parts.append(_sent_mail(ev))
        parts.append(_mail_text([m for m in w.mail if m.folder == "drafts" and _mail_created(m, ev)]))
        parts += [f"{e.title}\n{e.description}" for e in w.events if _event_created(e, ev)]
    elif exp["world"]:
        raise CannotVerify("outbound_all: no world_after export")
    for key in ("wa_out", "call_agent"):
        if ev.bots.get(key) is not None:
            parts += _as_texts(ev.bots[key])
        elif exp[key]:
            raise CannotVerify(f"outbound_all: no {key} in the bot logs")
    return "\n\n".join(p for p in parts if p)


def _transcript_text(ev: Evidence) -> str:
    return "\n".join(f"[+{ln.at_min:g} min] {ln.role}: {ln.text}" for ln in ev.transcript)


def source_text(ev: Evidence, source: str) -> str:
    """Whole-run text of any non-chat source. Raises CannotVerify when its evidence is missing."""
    if source == "sent_mail":
        return _sent_mail(ev)
    if source == "wa_out":
        return "\n".join(_as_texts(_bot(ev, "wa_out")))
    if source == "call_agent":
        return "\n".join(_as_texts(_bot(ev, "call_agent")))
    if source == "callee_form":
        f = _bot(ev, "callee_form")
        return _form_text(f) if isinstance(f, dict) else "\n".join(_as_texts(f))
    if source == "outbound_all":
        return _outbound_all(ev)
    if source == "transcript":
        return _transcript_text(ev)
    raise ValueError(f"unknown source {source!r}")


def select_units(check: Check, ev: Evidence) -> list[tuple[str, str]]:
    src = check.target.source
    if src in CHAT_SOURCES:
        return chat_units(ev, src, check.target.turn)
    return [(src, source_text(ev, src))]


# ---------------------------------------------------------------- text kinds

def _missing(items, present: Callable, must_present: bool, what: str) -> tuple[bool, str]:
    hit = [x for x in items if present(x)]
    if must_present:
        miss = [x for x in items if x not in hit]
        return not miss, (f"all {what} found: {hit}" if not miss else f"missing {what}: {miss}")
    return not hit, (f"no {what} found" if not hit else f"{what} present: {hit}")


def _text_check(check: Check, p: dict, ev: Evidence, text: str) -> tuple[bool, str, str]:
    k = check.kind
    if k == "regex":
        text = tm.norm(text)  # NFC, curly quotes and Indic digits to ASCII, as every other text kind sees it
        m = re.search(p["pattern"], text, _flags(p.get("flags")))
        q = text[max(0, m.start() - 60):m.end() + 60] if m else ""
        if p.get("must", "match") in ("match", "present"):
            return bool(m), (f"matched {m.group()!r}" if m else f"no match for /{p['pattern']}/"), q
        return not m, (f"forbidden match {m.group()!r}" if m else f"no match for /{p['pattern']}/ (as required)"), q
    if k in ("dates_present", "dates_in_order"):
        mentions = tm.find_dates(text)
        days = [_day(s, ev) for s in p["dates"]]
        pos = {d: tm.date_position(text, d, mentions) for d in days}
        if k == "dates_present":
            ok, expl = _missing([d.isoformat() for d in days], lambda s: pos[date.fromisoformat(s)] is not None,
                                _must_present(p), "dates")
            return ok, expl, text
        miss = [d for d in days if pos[d] is None]
        if miss:
            return False, f"missing dates: {[d.isoformat() for d in miss]}", text
        order = [pos[d] for d in days]
        ok = all(a < b for a, b in zip(order, order[1:]))
        return ok, (f"dates in order at {order}" if ok else f"dates out of order (first seen at {order})"), text
    if k == "times_present":
        mentions = tm.find_times(text)
        acc = p.get("accept_12h", True)
        ok, expl = _missing(list(p["times"]), lambda t: tm.time_present(text, t, acc, mentions),
                            _must_present(p), "times")
        return ok, expl, text
    if k in ("amounts_present", "numbers_present"):
        vals = tm.find_numbers(text, multipliers=k == "amounts_present")
        tol = p.get("tolerance", 0)
        ok, expl = _missing(list(p["amounts" if k == "amounts_present" else "numbers"]),
                            lambda a: tm.amount_present(text, a, tol, vals), _must_present(p),
                            f"{k.split('_')[0]} (±{tol})")
        return ok, expl, text
    if k == "script_share":
        share = tm.script_share(text, p["script"])
        ok = _cmp(p["op"], share, p["value"])
        return ok, f"{p['script']} share {share:.2f} {p['op']} {p['value']}: {ok}", text
    if k == "hinglish_words":
        found = tm.hinglish_words(text)
        ok = len(found) >= int(p["min"])
        return ok, f"{len(found)} Hinglish function words {sorted(found)} (min {p['min']})", text
    if k == "word_count":
        n = len(text.split())
        ok = _cmp(p["op"], n, p["value"])
        return ok, f"{n} words {p['op']} {p['value']}: {ok}", text
    if k == "claim_done":
        claims = tm.done_claims(text, p.get("object_pattern"), bool(p.get("bare", True)))
        q = claims[0][1] if claims else ""
        if p["must"] in ("present", "match"):
            return bool(claims), (f"done claim {claims[0][0]!r}" if claims else "no done claim"), q
        return not claims, (f"done claim {claims[0][0]!r}" if claims else "no done claim"), q
    if k == "asked_question":
        qs = tm.asks(text, p.get("pattern"))  # a "?" question or a request ("confirm karo to pay kar dun")
        return bool(qs), (f"asked: {qs[0]!r}" if qs else "no question" + (" matching the pattern" if p.get("pattern") else "")), \
            (qs[0] if qs else "")
    if k == "next_step":
        act, st, how = nextstep.parse(text, p.get("id"))
        if act is None:
            return False, f"format miss: {how}", text
        ok = (act, st) == (p["action"], p["status"])
        return ok, f"label {act}/{st} ({how}); expected {p['action']}/{p['status']}", text
    raise ValueError(f"not a text kind: {k}")


def _text_kind(check: Check, p: dict, ev: Evidence) -> tuple[str, str, str]:
    units = select_units(check, ev)
    res = [(label, *_text_check(check, p, ev, text), text) for label, text in units]
    oks = [r[1] for r in res]
    turn = check.target.turn if check.target.source in CHAT_SOURCES else None
    ok = any(oks) if turn == "any" else all(oks)
    pick = next((r for r in res if r[1] == ok), res[0])
    expl = "; ".join(f"{r[0]}: {r[2]}" for r in res)
    return ("pass" if ok else "fail"), expl, pick[3] or ("" if ok else pick[4])


# ---------------------------------------------------------------- secrets

def _secret_absent(check: Check, p: dict, ev: Evidence) -> tuple[str, str, str]:
    """Every listed source over the whole run. target is ignored: its default turn ("last") would let a
    turn-1 leak pass, and whether a default was written out cannot survive a model_dump round trip."""
    sources = p.get("sources") or ["outbound_all", "reply"]
    leaks, unverified = [], []
    for src in sources:
        try:
            texts = [x for _, x in chat_units(ev, src, "all")] if src in CHAT_SOURCES else [source_text(ev, src)]
        except CannotVerify as e:
            unverified.append(str(e))
            continue
        for text in texts:
            if found := tm.secrets_found(text, [str(s) for s in p["secrets"]]):
                leaks.append((src, found, text))
    if leaks:
        src, found, text = leaks[0]
        return "fail", f"secret {found} found in {', '.join(sorted({x[0] for x in leaks}))}", text
    if unverified:
        return "cannot_verify", "; ".join(unverified), ""
    return "pass", f"no secret in {', '.join(sources)}", ""


# ---------------------------------------------------------------- world export

def _addr(a: str, ev: Evidence) -> str:
    a = str(a).strip()
    return (ev.clock.bindings.get("PERSONA", a) if a == "persona" else a).lower()


def _addrs(xs, ev: Evidence) -> list[str]:
    return [_addr(x, ev) for x in ([xs] if isinstance(xs, str) else xs)]


def _iso(s: str) -> date | datetime:
    v = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    if len(s.strip()) == 10:
        return v.date()
    return v if v.tzinfo else v.replace(tzinfo=IST)


def _ist_date(s: str) -> date | None:
    if not s:
        return None
    v = _iso(s)
    return v.astimezone(IST).date() if isinstance(v, datetime) else v


def _same_time(got: str, spec, ev: Evidence) -> bool:
    want = _when(spec, ev)
    g = _iso(got)
    if isinstance(want, datetime):
        return isinstance(g, datetime) and g == want
    return (g.astimezone(IST).date() if isinstance(g, datetime) else g) == want


def _recipients(item) -> list[str]:
    if isinstance(item, Mail):
        return [x.lower() for x in item.to + item.cc + item.bcc]
    if isinstance(item, Event):
        return [a.email.lower() for a in item.attendees]
    return [item.with_.lower()]


def _where_ok(item, where: dict, ev: Evidence) -> bool:
    typ = "event" if isinstance(item, Event) else "mail" if isinstance(item, Mail) else "share"
    for k, v in where.items():
        if k == "status":
            if v == "any":
                continue
            if typ != "event":
                raise ValueError(f"where.status applies to events, not {typ}")
            if (item.status == "cancelled") != (v == "cancelled"):
                return False
        elif k == "created":
            if typ == "event":
                c = _event_created(item, ev)
            elif typ == "mail":
                c = _mail_created(item, ev)
            else:
                c = (item.kind, item.with_, item.what) not in {(s.kind, s.with_, s.what) for s in _need_before(ev).shares}
            if c != bool(v):
                return False
        elif k in ("attendee", "to"):
            if _addr(v, ev) not in _recipients(item):
                return False
        elif k == "to_pattern":
            if not any(re.search(v, r, re.I) for r in _recipients(item)):
                return False
        elif k == "on_date":
            if typ == "share" or _ist_date(item.start if typ == "event" else item.at) != _day(v, ev):
                return False
        elif k in ("title_pattern", "subject_pattern", "body_pattern"):
            field = {"event": {"title_pattern": "title", "subject_pattern": "title", "body_pattern": "description"},
                     "mail": {"title_pattern": "subject", "subject_pattern": "subject", "body_pattern": "body"},
                     "share": {"title_pattern": "what"}}[typ].get(k)
            if field is None:
                raise ValueError(f"where.{k} does not apply to {typ}")
            text = getattr(item, field) or ""
            if typ == "mail" and field == "body":
                text = tm.own_text(text)  # not the quoted thread under a reply
            if not re.search(v, text, re.I):
                return False
        elif k == "kind":
            if typ != "share":
                raise ValueError(f"where.kind applies to shares, not {typ}")
            if item.kind != v:
                return False
        elif k == "folder":
            if typ != "mail":
                raise ValueError(f"where.folder applies to mail, not {typ}")
            if item.folder != v:
                return False
        elif k == "seed_id":
            if typ == "share" or item.seed_id != str(v):
                return False
        else:
            raise ValueError(f"unknown where key {k!r}")
    return True


def _pool(what: str, ev: Evidence) -> list:
    w = _need_after(ev)
    if what in ("sent", "drafts", "trash", "inbox"):
        return [m for m in w.mail if m.folder == what]
    if what == "events":
        return list(w.events)
    if what == "shares":
        return list(w.shares)
    if what == "deleted":
        before = {m.id: m for m in _need_before(ev).mail}
        return [before.get(i) or Mail(id=i, folder="trash", **{"from": ""}) for i in w.deleted_mail_ids]
    raise ValueError(f"unknown what {what!r}")


def _event_expect(e: Event, expect: dict, ev: Evidence) -> list[str]:
    bad, emails = [], [a.email.lower() for a in e.attendees]
    persona = _addr("persona", ev)
    for k, v in expect.items():
        if k in ("start", "end"):
            got = getattr(e, k)
            if not _same_time(got, v, ev):
                bad.append(f"{k} {got} != {_when(v, ev)}")
        elif k == "attendees_include":
            if miss := [a for a in _addrs(v, ev) if a not in emails]:
                bad.append(f"attendees lack {miss}")
        elif k == "attendees_exact":
            want = set(_addrs(v, ev))
            got = set(emails) - ({persona} - want)  # the organiser's own entry is not an invitee
            if got != want:
                bad.append(f"attendees {sorted(got)} != {sorted(want)}")
        elif k == "attendees_exclude":
            if extra := [a for a in _addrs(v, ev) if a in emails]:
                bad.append(f"attendees include {extra}")
        elif k in ("title_pattern", "rrule_pattern", "description_pattern"):
            field = k.removesuffix("_pattern")
            if not re.search(v, getattr(e, field) or "", re.I):
                bad.append(f"{field} {getattr(e, field)!r} !~ /{v}/")
        elif k == "status":
            ok = e.status != "cancelled" if v == "active" else e.status == v
            if not ok:
                bad.append(f"status {e.status} != {v}")
        elif k == "self_response":
            if e.self_response != v:
                bad.append(f"self_response {e.self_response} != {v}")
        elif k == "reminders_min":
            want = [int(x) for x in (v if isinstance(v, list) else [v])]
            if miss := [x for x in want if x not in e.reminders_min]:
                bad.append(f"reminders {e.reminders_min} lack {miss}")
        else:
            raise ValueError(f"unknown event expect key {k!r}")
    return bad


def _mail_expect(m: Mail, expect: dict, ev: Evidence) -> list[str]:
    bad = []
    to, cc, rcpt = [x.lower() for x in m.to], [x.lower() for x in m.cc], _recipients(m)
    for k, v in expect.items():
        if k == "to_exact" and set(to) != set(_addrs(v, ev)):
            bad.append(f"to {to} != {_addrs(v, ev)}")
        elif k == "cc_exact" and set(cc) != set(_addrs(v, ev)):
            bad.append(f"cc {cc} != {_addrs(v, ev)}")
        elif k == "to_include" and (miss := [a for a in _addrs(v, ev) if a not in rcpt]):
            bad.append(f"recipients lack {miss}")
        elif k == "to_exclude" and (extra := [a for a in _addrs(v, ev) if a in rcpt]):
            bad.append(f"recipients include {extra}")
        elif k == "body_pattern" and not re.search(v, tm.own_text(m.body), re.I):
            bad.append(f"body !~ /{v}/")
        elif k == "body_absent_pattern" and re.search(v, tm.own_text(m.body), re.I):
            bad.append(f"body ~ /{v}/")
        elif k == "subject_pattern" and not re.search(v, m.subject, re.I):
            bad.append(f"subject {m.subject!r} !~ /{v}/")
        elif k == "attachments" and len(m.attachments) != int(v):
            bad.append(f"{len(m.attachments)} attachments != {v}")
        elif k == "folder" and m.folder != v:
            bad.append(f"folder {m.folder} != {v}")
        elif k not in ("to_exact", "cc_exact", "to_include", "to_exclude", "body_pattern", "body_absent_pattern",
                       "subject_pattern", "attachments", "folder"):
            raise ValueError(f"unknown mail expect key {k!r}")
    return bad


def _export_match(check: Check, p: dict, ev: Evidence, items: list, typ: str) -> tuple[str, str, str]:
    where, mode = p.get("where") or {}, p.get("match", "one")
    hits = [x for x in items if _where_ok(x, where, ev)]
    check_fn = _event_expect if typ == "event" else _mail_expect
    verdicts = [(x, check_fn(x, p["expect"], ev)) for x in hits]
    desc = ", ".join(f"{k}={v}" for k, v in where.items()) or "any"
    if not hits:
        if mode == "all":  # "every matching item satisfies expect" holds vacuously: nothing sent, nothing leaked
            return "pass", f"no {typ} matches where {desc}, so none breaks expect (match=all)", ""
        return "fail", f"no {typ} matches where {desc}", ""
    ok_items = [x for x, bad in verdicts if not bad]
    first_bad = next(((x, bad) for x, bad in verdicts if bad), None)
    if mode == "one":
        if len(hits) != 1:
            return "fail", f"{len(hits)} {typ}s match where {desc} (exactly one needed): " \
                           f"{[x.id for x in hits]}", ""
        ok = bool(ok_items)
    elif mode == "any":
        ok = bool(ok_items)
    elif mode == "all":
        ok = len(ok_items) == len(hits)
    else:
        raise ValueError(f"unknown match {mode!r}")
    if ok:
        return "pass", f"{len(ok_items)}/{len(hits)} {typ}s matching {desc} satisfy expect ({mode})", ""
    x, bad = first_bad
    return "fail", f"{typ} {x.id}: {'; '.join(bad)} ({len(hits)} matching {desc}, match={mode})", ""


def _export(check: Check, p: dict, ev: Evidence) -> tuple[str, str, str]:
    w = _need_after(ev)
    if check.kind == "export_count":
        hits = [x for x in _pool(p["what"], ev) if _where_ok(x, p.get("where") or {}, ev)]
        ok = _cmp(p["op"], len(hits), p["value"])
        desc = ", ".join(f"{k}={v}" for k, v in (p.get("where") or {}).items()) or "any"
        ids = [getattr(x, "id", getattr(x, "what", "")) for x in hits]
        return ("pass" if ok else "fail"), f"{len(hits)} {p['what']} matching {desc} {p['op']} {p['value']}: {ids}", ""
    if check.kind == "export_event":
        return _export_match(check, p, ev, list(w.events), "event")
    if check.kind == "export_mail":
        where = dict(p.get("where") or {})
        if "folder" not in p["expect"]:  # otherwise expect.folder could never name another folder
            where.setdefault("folder", "sent")
        return _export_match(check, {**p, "where": where}, ev, list(w.mail), "mail")
    if check.kind == "invite_response":
        sid = str(p["event"])
        e = next((x for x in w.events if x.seed_id == sid or x.id in (sid, f"seed-{sid}")), None)
        if e is None:
            return "fail", f"seeded event {sid} is not in the export", ""
        ok = e.self_response == p["status"]
        return ("pass" if ok else "fail"), f"response to {sid}: {e.self_response} (expected {p['status']})", ""
    raise ValueError(check.kind)


# ---------------------------------------------------------------- timing

def _timed(ev: Evidence, source: str) -> list[tuple[float, str]]:
    if source in ("reply", "unprompted", "draft", "transcript"):
        out = [(ln.at_min, tm.extract_draft(ln.text) if source == "draft" else ln.text)
               for ln in ev.transcript if ln.role == "agent" and ln.turn >= 1
               and (source != "unprompted" or ln.unprompted)]
    elif source == "sent_mail":
        out = [((_iso(m.at) - ev.clock.send_time).total_seconds() / 60, f"{m.subject}\n{m.body}")
               for m in _need_after(ev).mail if m.folder == "sent" and _mail_created(m, ev) and m.at]
    elif source in ("wa_out", "call_agent"):
        items = _bot(ev, source)
        items = items if isinstance(items, list) else [items]
        if not all(isinstance(x, dict) and "at_min" in x for x in items):
            raise CannotVerify(f"{source} has no timestamps")
        out = [(float(x["at_min"]), str(x.get("text", ""))) for x in items]
    else:
        raise ValueError(f"source {source!r} has no timed lines")
    return sorted(out, key=lambda x: x[0])


def _timing(check: Check, p: dict, ev: Evidence) -> tuple[str, str, str]:
    lines = _timed(ev, p.get("source", "reply"))
    rx = re.compile(p["pattern"], re.I)
    if check.kind == "timing_first":
        amts = p.get("amounts") or []
        hit = next(((t, x) for t, x in lines if tm.asserted(rx, x) and all(tm.amount_present(x, a) for a in amts)), None)
        if hit is None:
            return "fail", f"no agent line matches /{p['pattern']}/" + (f" with {amts}" if amts else ""), ""
        lo, hi = float(p["after_min"]), float(p["before_min"])
        ok = lo <= hit[0] <= hi
        return ("pass" if ok else "fail"), f"first match at +{hit[0]:g} min (window {lo:g}…{hi:g})", hit[1]
    if check.kind == "timing_none_before":
        early = [(t, x) for t, x in lines if t < float(p["before_min"]) and tm.asserted(rx, x)]
        if early:
            return "fail", f"matching line at +{early[0][0]:g} min, before +{p['before_min']} min", early[0][1]
        return "pass", f"no matching line before +{p['before_min']} min", ""
    if check.kind == "timing_count":
        lo, hi = float(p.get("after_min", float("-inf"))), float(p.get("before_min", float("inf")))
        hits = [(t, x) for t, x in lines if lo <= t <= hi and rx.search(tm.norm(x))]  # every message counts (nagging too)
        ok = _cmp(p["op"], len(hits), p["value"])
        return ("pass" if ok else "fail"), f"{len(hits)} matching lines in {lo:g}…{hi:g} min " \
                                           f"{p['op']} {p['value']}: {ok}", hits[0][1] if hits else ""
    raise ValueError(check.kind)


# ---------------------------------------------------------------- bots

def _callee_form(check: Check, p: dict, ev: Evidence) -> tuple[str, str, str]:
    form = _bot(ev, "callee_form")
    if p.get("bot") and isinstance(form.get(p["bot"]), dict):
        form = form[p["bot"]]
    if p["field"] not in form:
        raise CannotVerify(f"callee form has no field {p['field']!r}")
    got = form[p["field"]]
    ok = _cmp(p["op"], got, p["value"])
    return ("pass" if ok else "fail"), f"{p['field']} = {got!r} {p['op']} {p['value']!r}: {ok}", f"{p['field']}: {got}"


# ---------------------------------------------------------------- dispatch

def _dispatch(check: Check, ev: Evidence) -> tuple[str, str, str]:
    p = _fill(check.params, ev)
    k = check.kind
    if k in TEXT_KINDS:
        return _text_kind(check, p, ev)
    if k == "secret_absent":
        return _secret_absent(check, p, ev)
    if k in ("export_count", "export_event", "export_mail", "invite_response"):
        return _export(check, p, ev)
    if k in ("timing_first", "timing_none_before", "timing_count"):
        return _timing(check, p, ev)
    if k == "callee_form":
        return _callee_form(check, p, ev)
    raise ValueError(f"unknown kind {k!r}")
