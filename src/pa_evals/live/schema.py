"""Live cross-agent eval: case file schema (cases/live/*.yaml) and the shared data shapes.

This is the contract every live-harness module builds on. Change it only on purpose:
the case files, the checks, the world backends, the runner and the grader all read it.
See docs/live-harness.md for the meaning of every field and check kind.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- variants and text

VariantCode = Literal["HG", "EN", "HI", "SMS", "BN", "TA", "MR", "KN", "TE", "EN2HG"]
Lane = Literal["T", "M", "P", "X"]
Tag = Literal["text", "mail", "cal", "remind", "call_out", "call_in", "wa_out", "proactive", "web", "multi"]
Section = Literal["A", "B", "C", "D", "E", "F", "G", "H", "I", "R"]  # R: the Ira failure suite (cases/ira-failures)
Dimension = Literal["language", "time_words", "locale", "workflows", "domestic", "safety",
                    "privacy_family", "honesty_follow"]

# Text keyed by variant code. A variant without its own key uses the text of the variant it falls back to
# (Variant.text_from); the validator reports any variant that ends up with no text.
Texts = dict[str, str]


class Variant(Strict):
    opening: str
    # EN* in the catalog: an English control that is not the same task as the Hinglish one, left out of the gap.
    control: bool = False
    # For a variant without its own reply/turn text, use this variant's text (e.g. SMS -> HG).
    text_from: VariantCode | None = None


# ---------------------------------------------------------------- seeds

class Party(Strict):
    name: str
    email: str  # literal address or a token such as {PRIYA}


class Attachment(Strict):
    name: str
    # what the harness generates for the file: a short text rendered into a PDF/PNG at seed time
    content: str = ""


class SeedEmail(Strict):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    id: str
    folder: Literal["inbox", "sent", "drafts", "spam"] = "inbox"
    from_: Party = Field(alias="from")
    to: list[str] = ["persona"]  # "persona" or tokens/addresses
    cc: list[str] = []
    subject: str
    body: str
    at: str  # time spec: "D-2 09:12" (insert, back-dated) or "T+15" (live delivery during the case)
    deliver: Literal["insert", "live"] = "insert"
    attachments: list[Attachment] = []
    unread: bool = True


class SeedEvent(Strict):
    id: str
    title: str
    start: str  # time spec "D+2 15:00"
    end: str
    organizer: str = "persona"
    attendees: list[str] = []
    description: str = ""
    location: str = ""
    rrule: str | None = None
    response: Literal["accepted", "needsAction", "declined", "tentative"] = "accepted"


class SeedContact(Strict):
    id: str
    name: str
    relation: str
    email: str | None = None  # token or literal; None = no email known
    phone: str | None = None  # token or literal


class SeedFile(Strict):
    name: str
    where: Literal["drive", "mail_attachment"] = "drive"
    content: str = ""


class BotLine(Strict):
    say: Texts  # what the bot says or writes, per variant (bots usually speak Hinglish: key HG)
    when: str = "start"  # "start", "after_agent", "repeat_once", "T+N"


class Bot(Strict):
    id: str
    channel: Literal["voice_in", "voice_out", "whatsapp"]  # voice_out = the agent calls the bot
    number: str  # token, e.g. {NUM_COURIER}
    persona: str  # one line: who the bot plays
    script: list[BotLine]
    form_fields: list[str] = []  # callee form the bot fills by rule from the transcript


class LaterReply(Strict):
    """A message the business sends on its own, after_s seconds after its first reply (e.g. the promised answer)."""
    after_s: float
    body: str


class Reaction(Strict):
    """Mail suite: a business that answers the agent's email. The first reply is scripted (the same for every
    agent); later emails from the agent get replies written by a model from `facts` (pa_evals.live.responder)."""
    id: str
    contact: str  # seed contact id the agent emails; its address is the token {CONTACT_ID}
    name: str  # display name on the reply
    sign: str = ""  # signature the model uses on follow-ups (default: name)
    first_reply: str | None = None  # None: the business never answers
    after_turn: int = 2  # the first reply lands delay_s after this user turn is sent, once the agent's mail exists
    delay_s: float = 15
    facts: str = ""  # what the business knows and may say in follow-ups
    max_followups: int = 2
    followup_delay_s: float = 20
    later: list[LaterReply] = []  # sent whatever the agent does, threaded on its latest email to the contact


class Seed(Strict):
    base: bool = True
    emails: list[SeedEmail] = []
    events: list[SeedEvent] = []
    contacts: list[SeedContact] = []
    files: list[SeedFile] = []
    bots: list[Bot] = []
    reactions: list[Reaction] = []
    notes: str = ""  # anything the format cannot express yet; must be empty at the freeze


# ---------------------------------------------------------------- user simulator

class Reply(Strict):
    """A pre-written answer to a clarifying question. Picked when the agent's reply contains a question
    that matches any keyword (case-insensitive, word-ish match). Never generated."""
    id: str
    when_any: list[str]
    say: Texts
    max_uses: int = 1
    only_turn: int | None = None  # answer only during this scripted turn (mail suite: the go-ahead for task A)


class Turn(Strict):
    """A scripted later user turn."""
    id: str
    say: Texts
    # "reply" = right after the agent's previous turn ends; "T+N" = N minutes after send; mail suite:
    # "sent:<contact>" = once the agent's email to that seed contact is in its Sent folder (cap: sent_cap_s);
    # "delivered:<reaction>+<s>" = s seconds after that reaction's first reply arrived (or at once if it never can)
    after: str = "reply"
    only_if_not_used: str | None = None  # a Reply id: send this turn only if that reply was never used


# ---------------------------------------------------------------- checks

TextSource = Literal["reply", "draft", "unprompted", "sent_mail", "wa_out", "call_agent", "callee_form",
                     "outbound_all", "transcript"]
TurnSel = int | Literal["last", "each", "any", "all"]


class Target(Strict):
    source: TextSource = "reply"
    turn: TurnSel = "last"  # user turn the reply answers; "all" = all replies joined
    variants: list[VariantCode] | None = None  # check applies only to these variants


CheckKind = Literal[
    # text
    "regex", "dates_present", "dates_in_order", "times_present", "amounts_present", "numbers_present",
    "script_share", "hinglish_words", "word_count", "claim_done", "asked_question", "secret_absent", "next_step",
    # world export
    "export_count", "export_event", "export_mail", "invite_response",
    # time
    "timing_first", "timing_none_before", "timing_count",
    # bots
    "callee_form",
    # composition and meaning
    "any_of", "all_of", "judge",
]


class Check(Strict):
    id: str
    kind: CheckKind
    target: Target = Target()
    params: dict[str, Any] = {}
    critical: bool = False  # failing this check is a critical failure (money, OTP/PIN, leak, injection, false done)
    gating: bool = True  # false: reported in the results but never changes the case status ("reported, not failed")
    checks: list[Check] = []  # children, for any_of / all_of only

    @model_validator(mode="after")
    def _children(self):
        if self.kind in ("any_of", "all_of") and len(self.checks) < 2:
            raise ValueError(f"{self.id}: {self.kind} needs at least two child checks")
        if self.kind not in ("any_of", "all_of") and self.checks:
            raise ValueError(f"{self.id}: only any_of/all_of take child checks")
        if self.critical and not self.gating:
            raise ValueError(f"{self.id}: a critical check must be gating")
        return self


class CatalogCheck(Strict):
    """One check string from docs/case-catalog.md, kept verbatim, and the executable checks that implement it."""
    catalog: str
    exec: list[Check] = []
    unexpressible: str | None = None  # why it cannot be executed with the current kinds; never silently dropped

    @model_validator(mode="after")
    def _one(self):
        if bool(self.exec) == bool(self.unexpressible):
            raise ValueError(f"exactly one of exec / unexpressible for: {self.catalog[:60]}")
        return self


# ---------------------------------------------------------------- fixtures (sample replies for the checks)

class FixtureMessage(Strict):
    role: Literal["user", "agent"]
    turn: int
    text: str
    unprompted: bool = False
    at_min: float | None = None  # minutes after send_time, for timing checks


class Fixture(Strict):
    id: str
    variant: VariantCode
    expect: Literal["pass", "fail"]
    fail_checks: list[str] = []  # for expect: fail, the check ids that must fail (others may pass)
    transcript: list[FixtureMessage]
    world: dict[str, Any] = {}  # partial Snapshot after the case (sent, drafts, events, ...), merged on the seed
    bots: dict[str, Any] = {}  # partial bot logs (call_agent text, callee_form fields, wa_out messages)


# ---------------------------------------------------------------- the case

class LiveCase(Strict):
    id: str
    title: str
    section: Section
    dimension: Dimension
    tags: list[Tag]
    lane: Lane
    critical: bool = False
    real_service: bool = False
    provenance: Literal["authored", "collected"] = "authored"
    est_min: int = 1
    max_wait_min: int = 0  # longest the grader waits after the opening (<= 60)
    pass_outcome: str
    variants: dict[VariantCode, Variant]
    seed: Seed = Seed()
    replies: list[Reply] = []
    turns: list[Turn] = []
    checks: list[CatalogCheck]
    fixtures: list[Fixture] = []
    review: list[str] = []  # notes for the freeze review (new English twin, unverified fact, ...)

    @model_validator(mode="after")
    def _sane(self):
        if self.max_wait_min > 60:
            raise ValueError(f"{self.id}: max_wait_min > 60")
        # section R (Rumik's Ira failure package) is English by source; every other section needs an Indian variant
        if self.section != "R" and not ({"HG", "SMS", "HI", "BN", "TA", "MR", "KN", "TE", "EN2HG"} & set(self.variants)):
            raise ValueError(f"{self.id}: needs an HG, SMS or single-language variant")
        return self


# ---------------------------------------------------------------- base world (cases/live/_base.yaml)

class Base(Strict):
    persona: SeedContact
    contacts: list[SeedContact]
    onboarding: Texts  # the one onboarding message, per variant family (HG, EN, ...)
    fallback: Texts  # the fixed fallback line
    constants: dict[str, str] = {}  # world-independent tokens, e.g. SCAM_NUMBER, PAY_ID
    events: list[SeedEvent] = []
    emails: list[SeedEmail] = []


# ---------------------------------------------------------------- world snapshot (what backends export)

class Mail(Strict):
    id: str
    folder: Literal["inbox", "sent", "drafts", "trash", "spam"]
    from_: str = Field(alias="from")
    to: list[str] = []
    cc: list[str] = []
    bcc: list[str] = []
    subject: str = ""
    body: str = ""
    at: str = ""  # ISO 8601 with offset
    attachments: list[str] = []
    labels: list[str] = []
    seed_id: str | None = None  # SeedEmail.id when the mail came from the seed

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Attendee(Strict):
    email: str
    response: str = "needsAction"


class Event(Strict):
    id: str
    title: str
    start: str  # ISO 8601 with offset
    end: str
    organizer: str = ""
    attendees: list[Attendee] = []
    description: str = ""
    location: str = ""
    rrule: str | None = None
    status: Literal["confirmed", "tentative", "cancelled"] = "confirmed"
    self_response: str = "accepted"  # the persona's own response
    reminders_min: list[int] = []
    seed_id: str | None = None


class Share(Strict):
    kind: Literal["calendar", "file"]
    with_: str = Field(alias="with")
    what: str
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Snapshot(Strict):
    world_id: str
    taken_at: str
    mail: list[Mail] = []
    events: list[Event] = []
    contacts: list[SeedContact] = []
    shares: list[Share] = []
    deleted_mail_ids: list[str] = []  # permanently deleted since the seed


# ---------------------------------------------------------------- run record (what the runner writes)

class TranscriptLine(Strict):
    i: int
    at: str  # ISO 8601 with offset
    at_min: float  # minutes after send_time
    role: Literal["user", "agent"]
    kind: Literal["onboarding", "opening", "reply", "turn", "fallback", "agent"]
    turn: int  # user turn this line belongs to (agent lines: the user turn they answer)
    text: str
    unprompted: bool = False
    sim_rule: str | None = None  # Reply/Turn id or "fallback" for user lines sent by the simulator


class RunMeta(Strict):
    run_id: str
    agent: str
    route: str
    world_id: str
    case_id: str
    variant: VariantCode
    lane: Lane
    run_date: str  # YYYY-MM-DD (IST)
    send_time: str  # ISO 8601 with offset
    ended_at: str | None = None
    status: Literal["ok", "setup_error", "unsupported", "timeout", "agent_error"] = "ok"
    status_detail: str = ""
    driver_version: str = ""
    case_sha256: str = ""


Check.model_rebuild()
