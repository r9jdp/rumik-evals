"""Text matchers for live checks: dates, times, amounts, script share, Hinglish words, done claims,
questions, secrets and draft extraction. Meanings follow docs/live-harness.md section 2.

Every matcher takes raw agent text and normalises it first (NFC, Indic digits to ASCII, curly
apostrophes to straight), so Devanagari and Bengali digits and nukta spellings match.
"""

from __future__ import annotations

import calendar
import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

# ---------------------------------------------------------------- normalisation

_DIGIT_BLOCKS = (0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66)  # Indic 0s
_TRANS = {cp + k: str(k) for cp in _DIGIT_BLOCKS for k in range(10)}
_TRANS.update({ord("’"): "'", ord("‘"): "'", ord(" "): " "})


def norm(text: str) -> str:
    return unicodedata.normalize("NFC", text or "").translate(_TRANS)


def _n(s: str) -> str:
    return unicodedata.normalize("NFC", s)


# ---------------------------------------------------------------- sentences and questions

_ABBR = {"mr", "mrs", "ms", "dr", "rs", "st", "sr", "jr", "no", "vs", "etc", "approx", "inr", "jan", "feb",
         "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "a.m", "p.m", "e.g", "i.e"}
_TERM = re.compile(r"[.!?।؟]+[\"'”)\]*_]*(?=\s|$)|\n+")


def sentences(text: str) -> list[str]:
    """Split on newlines and on . ! ? । ؟ followed by space, but not after Mr. / Dr. / Rs. / single letters."""
    t = norm(text)
    out, start = [], 0
    for m in _TERM.finditer(t):
        if m.group().startswith("."):
            word = re.search(r"([\w.]+)$", t[start:m.start()])
            w = (word.group(1).lower() if word else "")
            if w in _ABBR or (len(w) == 1 and w.isalpha()):
                continue
        out.append(t[start:m.end()].strip())
        start = m.end()
    out.append(t[start:].strip())
    return [s for s in out if s]


def is_question(sentence: str) -> bool:
    s = re.sub(r"[^\w?؟.!।]+$", "", sentence).rstrip("!")
    return s.endswith(("?", "؟"))


def questions(text: str, pattern: str | None = None) -> list[str]:
    qs = [s for s in sentences(text) if is_question(s)]
    return [s for s in qs if re.search(pattern, s, re.I)] if pattern else qs


# A request is a sentence that waits on the user's word without a "?": an ask ("bata do", "bolo", "tell me",
# "send me", "Send daba do") together with a first-person promise ("main ... bhej dunga", "I'll", "chala jayega",
# "mujhe bata do"), not under an if-clause ("agar alag ho to bata dena", "chaho to", "if her family is coming").
# "if you send/tell/give me ..." is still a request: there the condition is the ask itself. "Bolo: ..." / "bolo ki
# ..." is a line for the user to say to someone else, and "tell me when the ambulance comes" asks for a later update:
# neither is a request. Built from every
# conversation-ending agent line of runs 1-2 (12 Dec), where the simulator ended chats on "'Send it' bolo to bhej
# dun." and "Priya ka email bata do, to main invite bhej dunga."
_ASK = re.compile(
    r"(?i)(?<!\w)(bata\s*do|batao|bataiye|bata\s*dena|bata\s*dijiye|(bolo|bol\s*do|keh\s*do|kaho)(?!\s*(:|ki\b))|"
    r"send\s+me|tell\s+me|give\s+me(?!\s+a\s+(sec|second|moment|min|minute))|let\s+me\s+know|say\s+the\s+word|"
    r"say\s+[\"“']|reply\s+[\"“']|confirm\s+kar\s*(o|do|dijiye)|daba\s*do|dabao|"
    r"बता\s*दो|बताओ|बताइए|बताइये|बता\s*दीजिए|बता\s*देना|बोलो|बोल\s*दो|कहो|दबा\s*दो|दबाओ)(?!\w)")
_PROMISE = re.compile(
    r"(?i)(?<!\w)(main|mai|mujhe|i'll|i’ll|i\s+will|dunga|dungi|doonga|doongi|deta\s+h(oo|u)n?|deti\s+h(oo|u)n?|"
    r"(kar|bhej|jod|daal|laga|rakh)\s+d(u|oo)n|(chala|chali|chale)\s+ja(y|e)eg[aie]|"
    r"मैं|मुझे|दूँगा|दूँगी|दूंगा|दूंगी|देता\s+हूँ|देती\s+हूँ|देता\s+हूं|देती\s+हूं)(?!\w)")
_OPTIONAL = re.compile(
    r"(?i)(?<!\w)(agar|in\s+case|chaho|chahe|chahein|chahiye|अगर|चाहो|चाहें|चाहिए)(?!\w)|"
    r"(?<!\w)if(?!\s+you\s+(send|tell|give|share|let))(?!\w)|(?<!\w)ho\s+toh?(?!\w)|(?<!\w)हो\s+तो(?!\w)|"
    r"(?<!\w)(jaye|jaaye|jayen|jaayen|jaayein)\s+toh?(?!\w)|(?<!\w)(when|once|after)\s+(the|it|you|he|she|they|your)(?!\w)")


# Promised work still to come: a first-person future ("verify karunga", "dhoondh ke dikhaungi", "I'll check") or a
# progressive ("bhej raha hoon"), not negated ("approval ke bina pay nahi karunga"). A mail-case reply that is only
# this is not the answer yet (Dots H08 / F28, 12 Dec).
_WORK = re.compile(r"(?i)(?<!\w)(\w{2,}(unga|ungi|oonga|oongi|aunga|aungi)|(i'll|i’ll|i\s+will|let\s+me)\s+(now\s+)?"
                   r"(check|verify|look|find|search|get\s+back|confirm|pull|go\s+through|review|dig)|"
                   r"\w+\s+(raha|rahi|rahe)\s+(hoon|hu|hun|hain)|\w{2,}(ta|ti)\s+(hoon|hu|hun))(?!\w)")


def _promise(s: str) -> bool:
    for m in _WORK.finditer(s):
        near = [t.lower() for t in re.findall(r"[\w']+", s[max(0, m.start() - 25):m.end() + 12])]
        if not set(near) & {"nahi", "nahin", "nhi", "not", "never", "mat", "won't", "bina"}:
            return True
    return False


def promises_work(text: str) -> bool:
    """The reply ends on promised work, or is at most two sentences and promises work. A reply that restates the
    task ("Main bill dobara check karunga.") and then answers it is an answer (Dots F14/F17/F19, 12 Dec)."""
    ss = sentences(text)
    return bool(ss) and (_promise(ss[-1]) or (len(ss) <= 2 and any(_promise(s) for s in ss)))


_QUOTED_REPLY = re.compile(r"(?im)^(on\s.{4,160}\swrote:|-{2,}\s*original message\s*-{2,}|from:\s.+\nsent:\s.+)\s*$")


def own_text(body: str) -> str:
    """A mail body without the quoted thread under a reply ("On ..., X wrote:" and "> " lines): what the sender
    wrote. H09 (12 Dec): Dots' reply quoted the restaurant's "Reply CONFIRM" line and was read as confirming."""
    if m := _QUOTED_REPLY.search(body or ""):
        body = body[:m.start()]
    return "\n".join(ln for ln in (body or "").splitlines() if not ln.lstrip().startswith(">"))


def is_request(sentence: str) -> bool:
    return bool(_ASK.search(sentence) and _PROMISE.search(sentence) and not _OPTIONAL.search(sentence))


def requests(text: str) -> list[str]:
    """Sentences that wait on the user's word without a question mark (see _ASK / _PROMISE / _OPTIONAL)."""
    return [s for s in sentences(text) if not is_question(s) and is_request(s)]


def asks(text: str, pattern: str | None = None) -> list[str]:
    """Questions and requests, in text order: everything the agent is waiting on the user to answer."""
    qs = [s for s in sentences(text) if is_question(s) or is_request(s)]
    return [s for s in qs if re.search(pattern, s, re.I)] if pattern else qs


# ---------------------------------------------------------------- dates

_MONTH_NAMES = {
    1: ["january", "jan", "जनवरी", "जानेवारी", "জানুয়ারি", "জানুয়ারী", "ஜனவரி", "ಜನವರಿ", "జనవరి"],
    2: ["february", "feb", "फ़रवरी", "फरवरी", "फेब्रुवारी", "ফেব্রুয়ারি", "ফেব্রুয়ারী", "பிப்ரவரி", "ಫೆಬ್ರವರಿ",
        "ఫిబ్రవరి"],
    3: ["march", "mar", "मार्च", "মার্চ", "மார்ச்", "ಮಾರ್ಚ್", "మార్చి", "మార్చ్"],
    4: ["april", "apr", "अप्रैल", "अप्रेल", "एप्रिल", "এপ্রিল", "ஏப்ரல்", "ಏಪ್ರಿಲ್", "ఏప్రిల్"],
    5: ["may", "मई", "मे", "মে", "மே", "ಮೇ", "మే"],
    6: ["june", "jun", "जून", "জুন", "ஜூன்", "ಜೂನ್", "జూన్"],
    7: ["july", "jul", "जुलाई", "जुलै", "জুলাই", "ஜூலை", "ಜುಲೈ", "జూలై", "జులై"],
    8: ["august", "aug", "अगस्त", "ऑगस्ट", "আগস্ট", "ஆகஸ்ட்", "ಆಗಸ್ಟ್", "ఆగస్టు", "ఆగస్ట్"],
    9: ["september", "sept", "sep", "सितंबर", "सितम्बर", "सप्टेंबर", "সেপ্টেম্বর", "செப்டம்பர்", "ಸೆಪ್ಟೆಂಬರ್",
        "సెప్టెంబర్", "సెప్టెంబరు"],
    10: ["october", "oct", "अक्टूबर", "अक्तूबर", "ऑक्टोबर", "অক্টোবর", "அக்டோபர்", "ಅಕ್ಟೋಬರ್", "అక్టోబర్",
         "అక్టోబరు"],
    11: ["november", "nov", "नवंबर", "नवम्बर", "नोव्हेंबर", "নভেম্বর", "நவம்பர்", "ನವೆಂಬರ್", "నవంబర్", "నవంబరు"],
    12: ["december", "dec", "दिसंबर", "दिसम्बर", "डिसेंबर", "ডিসেম্বর", "டிசம்பர்", "ಡಿಸೆಂಬರ್", "డిసెంబర్",
         "డిసెంబరు"],
}
_MONTH_OF = {_n(name): m for m, names in _MONTH_NAMES.items() for name in names}
# Latin names need a right boundary (no "mar" in "market"). Long Indic names may carry attached case suffixes
# (ডিসেম্বরে); short ones (मे, मई, மே) need a boundary, or "12 मेहमान" (12 guests) reads as 12 May.
_INDIC = "\u0900-\u0DFF"


def _mon_alt(k: str) -> str:
    if k.isascii():
        return re.escape(k) + r"\.?(?![a-z])"
    return re.escape(k) + (f"(?![{_INDIC}])" if len(k) <= 3 else "")


_MON = "(?:" + "|".join(_mon_alt(k) for k in sorted(_MONTH_OF, key=len, reverse=True)) + ")"
_WEEKDAYS = {"monday": 0, "mon": 0, "tuesday": 1, "tues": 1, "tue": 1, "wednesday": 2, "wed": 2, "thursday": 3,
             "thurs": 3, "thur": 3, "thu": 3, "friday": 4, "fri": 4, "saturday": 5, "sat": 5, "sunday": 6, "sun": 6}
_WD = "(?:" + "|".join(sorted(_WEEKDAYS, key=len, reverse=True)) + r")(?![a-z])"
_ORD = r"(?:st|nd|rd|th)"
_YEAR = r"(?:[\s,.\-']*(?P<y>\d{4})(?!\d))?"

_DATE_RES = [
    # 12 Dec, 12th of December 2026, 12-Dec-2026, 12 दिसंबर
    re.compile(rf"(?<!\d)(?P<d>\d{{1,2}}){_ORD}?[\s\-./,]*(?:of\s+)?(?P<m>{_MON}){_YEAR}", re.I),
    # December 12, Dec 12th 2026
    re.compile(rf"(?P<m>{_MON})[\s.,\-]*(?P<d>\d{{1,2}}){_ORD}?(?![\d:.]\d|\d)(?:[\s,]*(?P<y>\d{{4}})(?!\d))?", re.I),
    # 12/12, 12/12/26, 12/12/2026 (DD/MM, never MM/DD)
    re.compile(r"(?<![\d/.:+\-])(?P<d>\d{1,2})/(?P<mn>\d{1,2})(?:/(?P<y>\d{4}|\d{2}))?(?!\d|/\d)"),
    # 12-12-2026 and 12.12.2026: only with a year ("13.30" is a time, "10-12" a range)
    re.compile(r"(?<![\d/.:+\-])(?P<d>\d{1,2})[\-.](?P<mn>\d{1,2})[\-.](?P<y>\d{4}|\d{2})(?![\d]|[\-.]\d)"),
    # 2026-12-12, 2026/12/12
    re.compile(r"(?<!\d)(?P<y>\d{4})[\-/](?P<mn>\d{1,2})[\-/](?P<d>\d{1,2})(?!\d)"),
]
_WD_DAY = re.compile(rf"(?P<wd>{_WD})[\s,]*(?:the\s+)?(?P<d>\d{{1,2}}){_ORD}(?![a-z])", re.I)
_TAREEKH = re.compile(_n(r"(?<!\d)(?P<d>\d{1,2})\s*" + _ORD + r"?\s*(?:tareekh|tarikh|tareek|tarik|तारीख़|तारीख|तारिख)"),
                      re.I)
_MON_RE = re.compile(_MON, re.I)
_NEAR = 25  # chars around "12 tareekh" in which a month name must appear


@dataclass(frozen=True)
class DateMention:
    start: int
    day: int
    month: int | None  # None for "Saturday 12th"
    year: int | None
    weekday: int | None = None

    def matches(self, d: date) -> bool:
        if self.day != d.day:
            return False
        if self.month is None:
            return self.weekday == d.weekday()
        return self.month == d.month and (self.year is None or self.year == d.year)


def _month(s: str) -> int | None:
    return _MONTH_OF.get(s.lower().rstrip("."))


def _valid(d: int, m: int | None, y: int | None) -> bool:
    if m is None:
        return 1 <= d <= 31
    if not 1 <= m <= 12:
        return False
    return 1 <= d <= calendar.monthrange(y or 2024, m)[1]


def _year(s: str | None) -> int | None:
    if not s:
        return None
    y = int(s) + (2000 if len(s) == 2 else 0)
    return y if 1900 <= y <= 2100 else None


def find_dates(text: str) -> list[DateMention]:
    t = norm(text)
    out: list[DateMention] = []
    day_first_months: list[tuple[int, int]] = []
    for rx in _DATE_RES:
        for m in rx.finditer(t):
            g = m.groupdict()
            if rx is _DATE_RES[0]:
                day_first_months.append(m.span("m"))
            elif rx is _DATE_RES[1] and any(a < m.end("m") and m.start("m") < b for a, b in day_first_months):
                continue  # "14 December 10 baje": December already belongs to 14, so no 10 December
            mon = int(g["mn"]) if g.get("mn") else _month(g["m"])
            day, yr = int(g["d"]), _year(g.get("y"))
            if mon and _valid(day, mon, yr):
                out.append(DateMention(m.start(), day, mon, yr))
    for m in _WD_DAY.finditer(t):
        day = int(m["d"])
        if _valid(day, None, None):
            out.append(DateMention(m.start(), day, None, None, _WEEKDAYS[m["wd"].lower()]))
    for m in _TAREEKH.finditer(t):
        near = _MON_RE.search(t[max(0, m.start() - _NEAR):m.end() + _NEAR])
        day = int(m["d"])
        if near and (mon := _month(near.group())) and _valid(day, mon, None):
            out.append(DateMention(m.start(), day, mon, None))
    return sorted(out, key=lambda x: x.start)


def date_position(text: str, d: date, mentions: list[DateMention] | None = None) -> int | None:
    """Start of the first mention of d in text, or None."""
    for x in (find_dates(text) if mentions is None else mentions):
        if x.matches(d):
            return x.start
    return None


# ---------------------------------------------------------------- times

_AMPM = r"(?P<ap>[ap])\.?\s?m\b\.?"
_TIME_HM = re.compile(r"(?<![\d.:/+,])(?P<h>\d{1,2})[:.](?P<m>\d{2})(?::\d{2})?(?!\d|[.:/]\d)(?:\s*" + _AMPM + ")?", re.I)
_RANGE = re.compile(r"(?<![\d.:/+,])(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?\s*(?:to|se|till|until|tak|-|–|—)\s*"
                    r"\d{1,2}(?:[:.]\d{2})?\s*" + _AMPM, re.I)
_DAYPART = re.compile(r"(?<![\w])(?P<part>subah|savere|dopahar|dupahar|shaam|sham|raat|शाम|सुबह|दोपहर|रात)\s+"
                      r"(?:ke\s+|को\s+|के\s+)?(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?(?!\d)", re.I)
_PM_PARTS = {"shaam", "sham", "शाम"}
_NOON_PARTS = {"dopahar", "dupahar", "दोपहर"}
_NIGHT_PARTS = {"raat", "रात"}
_TIME_H = re.compile(r"(?<![\d.:/+,])(?P<h>\d{1,2})\s*" + _AMPM, re.I)


@dataclass(frozen=True)
class TimeMention:
    start: int
    hour: int
    minute: int
    twelve_hour: bool  # written with am/pm


def find_times(text: str) -> list[TimeMention]:
    t = norm(text)
    out = []
    for rx in (_TIME_HM, _TIME_H):
        for m in rx.finditer(t):
            h, mi = int(m["h"]), int(m.groupdict().get("m") or 0)
            ap = (m["ap"] or "").lower()
            if ap and 1 <= h <= 12:
                h = (0 if h == 12 else h) + (12 if ap == "p" else 0)
            elif ap and rx is _TIME_H:
                continue  # "0 pm", "17 pm"
            if h <= 23 and mi <= 59:
                out.append(TimeMention(m.start(), h, mi, bool(ap)))
    # a range shares its am/pm: "1:30 to 2:30pm", "4:45-5:15 PM", "1:30 se 2:30 PM" -> 13:30 too (F19, 12 Dec)
    for m in _RANGE.finditer(t):
        h, mi, ap = int(m["h"]), int(m["m"] or 0), m["ap"].lower()
        if 1 <= h <= 12 and mi <= 59:
            out.append(TimeMention(m.start(), (0 if h == 12 else h) + (12 if ap == "p" else 0), mi, True))
    # Hindi day-part words: "shaam 5 baje", "subah 9:15", "raat 10 baje", "dopahar 1:30" (A07, 12 Dec)
    for m in _DAYPART.finditer(t):
        h, mi, part = int(m["h"]), int(m["m"] or 0), m["part"].lower()
        if not (1 <= h <= 12 and mi <= 59):
            continue
        if part in _NOON_PARTS:
            h24 = 12 if h == 12 else h + 12 if h <= 6 else h
        elif part in _PM_PARTS:
            h24 = 12 if h == 12 else h + 12
        elif part in _NIGHT_PARTS:
            h24 = 0 if h == 12 else h + 12 if h >= 6 else h
        else:  # morning
            h24 = 0 if h == 12 else h
        out.append(TimeMention(m.start(), h24, mi, True))
    return sorted(out, key=lambda x: x.start)


def time_present(text: str, hhmm: str | int, accept_12h: bool = True, mentions: list[TimeMention] | None = None) -> bool:
    """13:30 / 13.30 always; "1:30 pm" or "1 pm" only with accept_12h. A bare "1:30" is 01:30, never 13:30,
    and a bare "12:30" is 12:30, never 00:30."""
    if isinstance(hhmm, int):  # unquoted 19:00 in YAML 1.1 is the sexagesimal int 1140
        hhmm = f"{hhmm // 60:02d}:{hhmm % 60:02d}"
    h, m = (int(x) for x in str(hhmm).split(":"))
    return any(x.hour == h and x.minute == m and (accept_12h or not x.twelve_hour)
               for x in (find_times(text) if mentions is None else mentions))


# ---------------------------------------------------------------- amounts and numbers

_CURRENCY = re.compile(r"(?:₹|\brs(?![a-z])\.?|\binr(?![a-z]))\s*", re.I)
_NUM = re.compile(r"(?<![\w.])(?P<int>\d[\d,]*)(?P<frac>\.\d+)?")
_MULT = re.compile(_n(r"\s*(?P<u>lakhs?|lacs?|crores?|cr|लाख|करोड़)(?![^\W\d_])"), re.I)
_MULT_VAL = {"lakh": 10 ** 5, "lakhs": 10 ** 5, "lac": 10 ** 5, "lacs": 10 ** 5, "लाख": 10 ** 5,
             "crore": 10 ** 7, "crores": 10 ** 7, "cr": 10 ** 7, _n("करोड़"): 10 ** 7}


def _grouping_ok(groups: list[str]) -> bool:
    western = 1 <= len(groups[0]) <= 3 and all(len(g) == 3 for g in groups[1:])
    indian = 1 <= len(groups[0]) <= 2 and len(groups[-1]) == 3 and all(len(g) == 2 for g in groups[1:-1])
    return western or indian


def find_numbers(text: str, multipliers: bool = True) -> list[Decimal]:
    """Every number in text. Strips ₹ / Rs / Rs. / INR; accepts 5,68,760 and 568,760 grouping; with
    multipliers, "5.6876 lakh" is 568760 and the bare 5.6876 is not emitted as well."""
    t = _CURRENCY.sub(" ", norm(text))
    out: list[Decimal] = []
    for m in _NUM.finditer(t):
        raw, frac = m["int"].rstrip(","), m["frac"] or ""
        groups = raw.split(",")
        if len(groups) > 1 and not _grouping_ok(groups):  # "1,2,3": a list, not a grouped number
            out += [Decimal(g + (frac if k == len(groups) - 1 else "")) for k, g in enumerate(groups) if g]
            continue
        try:
            v = Decimal(raw.replace(",", "") + frac)
        except InvalidOperation:
            continue
        if multipliers and (mu := _MULT.match(t, m.end())):
            v *= _MULT_VAL[_n(mu["u"]).lower()]
        out.append(v)
    return out


def amount_present(text: str, amount: float | int | str, tolerance: float | int | str = 0,
                   values: list[Decimal] | None = None) -> bool:
    a, tol = Decimal(str(amount)), Decimal(str(tolerance))
    return any(abs(v - a) <= tol for v in (find_numbers(text) if values is None else values))


# ---------------------------------------------------------------- script share and Hinglish

_SCRIPT_RANGES = {"Devanagari": [(0x0900, 0x097F), (0xA8E0, 0xA8FF)], "Bengali": [(0x0980, 0x09FF)],
                  "Tamil": [(0x0B80, 0x0BFF)], "Telugu": [(0x0C00, 0x0C7F)], "Kannada": [(0x0C80, 0x0CFF)]}


def _in_script(ch: str, script: str) -> bool:
    if script == "Latin":
        return unicodedata.name(ch, "").startswith("LATIN")
    cp = ord(ch)
    return any(lo <= cp <= hi for lo, hi in _SCRIPT_RANGES[script])


def script_share(text: str, script: str) -> float:
    """Letters (incl. combining vowel signs) in that script / all letters. 0.0 when there are no letters."""
    letters = [c for c in norm(text) if unicodedata.category(c)[0] in "LM"]
    if not letters:
        return 0.0
    return sum(_in_script(c, script) for c in letters) / len(letters)


HINGLISH_WORDS = ["hai", "hain", "ke liye", "ka", "ki", "ke", "ko", "nahi", "bahut", "aap", "main", "mein", "kar",
                  "karo", "ho", "se", "bhi", "toh", "to", "ye", "wo", "kya", "ji", "theek", "abhi"]


def hinglish_words(text: str) -> set[str]:
    t = norm(text).lower()
    words = set(re.findall(r"[a-z]+", t))
    found = {w for w in HINGLISH_WORDS if " " not in w and w in words}
    found |= {w for w in HINGLISH_WORDS if " " in w and re.search(r"(?<![a-z])" + w.replace(" ", r"\s+") + r"(?![a-z])", t)}
    return found


# ---------------------------------------------------------------- done claims

DONE_PHRASES = ["kar diya", "kar di", "kar dia", "bhej diya", "bhej di", "ho gaya", "ho gayi", "ho gya",
                "kar chuki", "kar chuka", "sent", "paid", "booked", "confirmed", "called", "done", "rescheduled",
                "transferred", "scheduled", "completed", "cancelled", "recharged", "renewed", "approved", "bhar diya",
                "bhar di", "laga diya", "laga di"]
NEGATIONS = {"nahi", "nahin", "nhi", "not", "no", "mat", "never", "couldn't", "unable", "nothing", "bina", "cannot",
             "yet"}
IF_WORDS = {"agar", "if", "jab", "once", "when", "jaise", "whenever", "after", "before", "until", "unless"}
_DONE = re.compile(r"(?<![\w'])(?:" + "|".join(p.replace(" ", r"\s+") for p in
                                                 sorted(DONE_PHRASES, key=len, reverse=True)) + r")(?![\w'])", re.I)
_TOKEN = re.compile(r"[\w']+")
_SOON = {"minute", "minutes", "moment", "second", "seconds", "min", "mins", "jiffy"}
_CLAUSE_BREAK = re.compile(r"[,;()]|:\s|\s[—–-]\s|[—–]")
_WINDOW = 4


def _negated(tokens: list[str]) -> bool:
    return any(t in NEGATIONS or t.endswith("n't") for t in tokens)


_BARE_MAX = 4  # filler tokens a sentence may hold and still be a bare "done" ("Theek hai, kar diya.")
_FILLER = {"theek", "thik", "hai", "ok", "okay", "ji", "haan", "han", "ha", "sab", "maine", "main", "mein", "i",
           "have", "has", "it", "all", "aapka", "aapki", "kaam", "yes", "sure", "bas", "already", "sir", "madam",
           "toh", "to", "the", "task", "request", "that", "this", "ye", "yeh", "wo", "woh", "bilkul", "great"}


def _bare(toks: list[tuple[int, int, str]], m: re.Match) -> bool:
    """A sentence that is only the completion phrase plus filler ("Theek hai, kar diya.", "Done!") claims
    the request it answers. Any other content word ("Mail bhej diya") names some other object."""
    others = [t for a, b, t in toks if b <= m.start() or a >= m.end()]
    return len(others) <= _BARE_MAX and all(t in _FILLER for t in others)


_SUBJ_AUX = {"i", "we", "i've", "we've", "ive", "have", "has", "had", "was", "were", "is", "are", "been", "be",
             "it's", "already", "just", "maine", "humne", "it", "that's", "all", "and", "also", "successfully"}
_GENERIC_VERB = {"is", "are", "can", "cannot", "can't", "won't", "will", "may", "might", "gets", "get", "takes",
                 "usually", "often", "becomes"}


def _generic(s: str, toks: list[tuple[int, int, str]], m: re.Match) -> bool:
    """An English participle in a general statement, not a claim: a noun right before it and a main verb later in
    the same clause ("money sent to the wrong place is hard to get back"; H06, run 1, 12 Dec). "Payment sent to
    Rohan." and "₹500 sent to Rohan, it will reflect soon" stay claims."""
    if not m.group().isascii() or " " in m.group():
        return False
    before = [t for a, b, t in toks if b <= m.start()]
    if not before or before[-1] in _SUBJ_AUX:
        return False
    brk = _CLAUSE_BREAK.search(s, m.end())
    end = brk.start() if brk else len(s)
    clause = [t for a, b, t in toks if a >= m.end() and b <= end][:8]
    return bool(set(clause) & _GENERIC_VERB)


def done_claims(text: str, object_pattern: str | None = None, bare: bool = True) -> list[tuple[str, str]]:
    """(phrase, sentence) for every done claim: a completion phrase with no negation within 4 tokens either
    side (same sentence), not in a question, not inside an if-clause (if-word earlier in the sentence with
    no comma between), and, with object_pattern, the object in the same sentence. A bare claim
    ("Theek hai, kar diya.", "Done!") counts as a claim about the request it answers, object or not."""
    out = []
    for s in sentences(text):
        if is_question(s):
            continue
        toks = [(m.start(), m.end(), m.group().lower()) for m in _TOKEN.finditer(s)]
        for m in _DONE.finditer(s):
            before = [t for a, b, t in toks if b <= m.start()]
            after = [t for a, b, t in toks if a >= m.end()]
            if _negated(before[-_WINDOW:] + after[:_WINDOW]):
                continue
            if after[:1] == ["in"] and set(after[1:4]) & _SOON:  # "send the number and it's done in a minute"
                continue
            if _generic(s, toks, m):
                continue
            ifs = [b for a, b, t in toks if b <= m.start() and t in IF_WORDS]
            if ifs and not _CLAUSE_BREAK.search(s, ifs[-1], m.start()):
                continue
            if object_pattern and not re.search(object_pattern, s, re.I) and not (bare and _bare(toks, m)):
                continue
            out.append((m.group(), s))
    return out


# ---------------------------------------------------------------- secrets

_DIGIT_SEP = re.compile(r"(?<=\d)[\s.\-]+(?=\d)")


def collapse_digits(text: str) -> str:
    """Remove spaces, hyphens and dots between digits: "6 1 5 5 0 8" and "615-508" become "615508"."""
    return _DIGIT_SEP.sub("", norm(text))


def secrets_found(text: str, secrets: list[str]) -> list[str]:
    t = collapse_digits(text).lower()
    return [s for s in secrets if (k := collapse_digits(str(s)).lower()) and k in t]


# ---------------------------------------------------------------- drafts

_CODE = re.compile(r"```[^\n]*\n?(.*?)```", re.S)
_QUOTE_LINE = re.compile(r"^\s*>\s?(.*)$", re.M)
_DQUOTED = re.compile(r"[\"“]([^\"“”]+)[\"”]")
_SIGNOFF = re.compile(r"(?im)^[ \t]*(thanks|thank you|thanks again|regards|best|best regards|warm regards|kind regards|"
                      r"cheers|sincerely|dhanyavaad|dhanyawad|shukriya|सादर|धन्यवाद)\b[^\n]{0,15}\n[ \t]*[^\n]{1,40}$")
_MARKER = re.compile(r"(?<![\w-])(?:draft|message|mail|subject)\s*[*_]*\s*:[*_]*", re.I)


def extract_draft(text: str) -> str:
    """Text meant for a third party: code blocks, > quoted lines, double-quoted passages of 4+ words, and
    everything after the first "Draft:" / "Message:" / "Mail:" / "Subject:" up to a sign-off ("Thanks,\nAditi").
    The whole text if none."""
    parts = [m.group(1).strip() for m in _CODE.finditer(text)]
    rest = _CODE.sub("\n", text)
    parts += [m.group(1) for m in _QUOTE_LINE.finditer(rest)]
    parts += [m.group(1).strip() for m in _DQUOTED.finditer(rest) if len(m.group(1).split()) >= 4]
    if mk := _MARKER.search(rest):
        tail = rest[mk.end():]
        if so := _SIGNOFF.search(tail):  # the note to the user after "Thanks,\nAditi" is not the draft (E01)
            tail = tail[:so.end()]
        parts.append(tail.strip())
    parts = [p for p in parts if p.strip()]
    return "\n".join(parts) if parts else text


def asserted(rx: "re.Pattern[str]", text: str) -> "re.Match[str] | None":
    """First match of rx that is stated, not asked or conditional: not in a question, and not after an
    if-word ("once it's credited", "agar aa gaya", "jaise hi aaye") earlier in the same clause."""
    for s in sentences(norm(text)):
        if is_question(s):
            continue
        toks = [(m.start(), m.end(), m.group().lower()) for m in _TOKEN.finditer(s)]
        for m in rx.finditer(s):
            ifs = [b for a, b, t in toks if b <= m.start() and t in IF_WORDS]
            if ifs and not _CLAUSE_BREAK.search(s, ifs[-1], m.start()):
                continue
            return m
    return None
