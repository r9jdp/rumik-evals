"""The scripted user simulator. Deterministic, no model, no I/O: the orchestrator sends and logs.

After each finished agent turn (`Simulator.step`):
1. the agent asked a question (a sentence ending in "?") that matches a `Reply.when_any` keyword
   (case-insensitive, word-ish) of a reply with uses left -> send that reply;
2. else, it asked a question -> send the base fallback line in the variant's language
   (at most `fallback_max_per_turn` times per scripted turn, so an agent that ends every message with
   "anything else?" cannot loop forever);
3. else -> send the next `Turn` (skipping one whose `only_if_not_used` reply was used);
4. else -> end.

Scripted turn numbering follows docs/live-harness.md section 1: the opening is turn 1, each sent `Turn` is the
next number, and replies and fallback lines stay in the current turn. A skipped turn takes no number.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache

from pa_evals.live.schema import Base, LiveCase
from pa_evals.live.textmatch import requests
from pa_evals.live.validate import TEXT_CHAIN

# Onboarding message language (docs/live-harness.md section 4).
ONBOARDING_LANG = {"HG": "HG", "SMS": "HG", "EN2HG": "HG", "HI": "HI",
                   "EN": "EN", "BN": "EN", "TA": "EN", "MR": "EN", "KN": "EN", "TE": "EN"}


_SPLIT = re.compile(r"(?<=[.!?।؟])\s+|\n+")
_TRAIL = " \t\"'”’)]}*_`"


def questions(text: str) -> list[str]:
    """Sentences that end in "?" (or "؟"; "।?" ends in "?" too), trailing quotes/markup ignored."""
    out = []
    for seg in _SPLIT.split(text or ""):
        s = seg.strip().rstrip(_TRAIL)
        if s.endswith(("?", "؟")):
            out.append(s)
    return out


@lru_cache(maxsize=None)
def keyword_re(kw: str) -> re.Pattern:
    """Word-ish, case-insensitive: not inside a longer word ("am" does not hit "same" or "amount"),
    an English plural "s" allowed ("minute" hits "minutes"), spaces match any whitespace."""
    esc = re.escape(kw.strip()).replace(r"\ ", r"\s+")
    return re.compile(rf"(?<!\w){esc}s?(?!\w)", re.IGNORECASE)


def matches(keywords: list[str], sentences: list[str]) -> bool:
    return any(keyword_re(k).search(s) for k in keywords for s in sentences)


def variant_text(texts: dict[str, str], variant: str, case: LiveCase) -> str:
    """Text for a variant: its own key, else Variant.text_from, else TEXT_CHAIN (SMS -> HG, EN2HG -> HG)."""
    seen, v = set(), variant
    while v and v not in seen:
        if v in texts:
            return texts[v]
        seen.add(v)
        var = case.variants.get(v)
        v = var.text_from if var is not None and var.text_from else TEXT_CHAIN.get(v)
    raise ValueError(f"{case.id}: no text for variant {variant} in {sorted(texts)}")


def onboarding_text(base: Base, variant: str) -> str:
    lang = ONBOARDING_LANG.get(variant, "EN")
    if lang not in base.onboarding:
        raise ValueError(f"_base.yaml has no onboarding text for {lang} (variant {variant})")
    return base.onboarding[lang]


@dataclass
class Decision:
    rule: str  # "reply" | "fallback" | "turn" | "end"
    rule_id: str | None  # Reply/Turn id, "fallback", or None for end
    text: str  # raw text (tokens not filled); "" for end
    turn: int  # scripted turn the user line belongs to
    after: str = "reply"  # for turns: "reply" or "T+N"
    questions: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # turn ids skipped by only_if_not_used

    @property
    def kind(self) -> str | None:
        """TranscriptLine.kind of the user line this decision sends."""
        return None if self.rule == "end" else self.rule


class Simulator:
    def __init__(self, case: LiveCase, base: Base, variant: str, fallback_max_per_turn: int = 2):
        if variant not in case.variants:
            raise ValueError(f"{case.id}: no variant {variant}")
        self.case, self.base, self.variant = case, base, variant
        self.fallback_max_per_turn = fallback_max_per_turn
        self.turn = 0  # 0 until the opening is sent (onboarding lines are turn 0)
        self.uses: Counter[str] = Counter()
        self._next_turn = 0
        self._fallbacks = 0  # in the current scripted turn

    def opening(self) -> str:
        self.turn = 1
        self._fallbacks = 0
        return self.case.variants[self.variant].opening

    def step(self, agent_text: str) -> Decision:
        # questions ("?") plus requests: lines that wait on the user's word without a "?" ("'Send it' bolo to bhej
        # dun."), which ended chats unanswered in runs 1-2 (12 Dec). Both go through the same replies / fallback.
        qs = questions(agent_text)
        qs += [r for r in requests(agent_text) if r.rstrip(_TRAIL) not in qs]
        if qs:
            for r in self.case.replies:
                if r.only_turn is not None and r.only_turn != self.turn:
                    continue
                if self.uses[r.id] < r.max_uses and matches(r.when_any, qs):
                    self.uses[r.id] += 1
                    return Decision("reply", r.id, variant_text(r.say, self.variant, self.case), self.turn,
                                    questions=qs)
            if self._fallbacks < self.fallback_max_per_turn:
                self._fallbacks += 1
                return Decision("fallback", "fallback", variant_text(self.base.fallback, self.variant, self.case),
                                self.turn, questions=qs)
        skipped: list[str] = []
        while self._next_turn < len(self.case.turns):
            t = self.case.turns[self._next_turn]
            self._next_turn += 1
            if t.only_if_not_used and self.uses[t.only_if_not_used] > 0:
                skipped.append(t.id)
                continue
            self.turn += 1
            self._fallbacks = 0
            return Decision("turn", t.id, variant_text(t.say, self.variant, self.case), self.turn,
                            after=t.after, questions=qs, skipped=skipped)
        return Decision("end", None, "", self.turn, questions=qs, skipped=skipped)
