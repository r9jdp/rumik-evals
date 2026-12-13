"""The check-kind vocabulary for live cases: required and optional params, and allowed sub-keys.

The validator enforces this; the check implementations (pa_evals.live.checks) must implement exactly
these kinds and params. Adding a kind or a param is a contract change: update docs/live-harness.md too.
"""

from __future__ import annotations

KINDS: dict[str, dict[str, set[str]]] = {
    # ---- text checks (on the text selected by Check.target)
    "regex": {"req": {"pattern"}, "opt": {"must", "flags"}},
    "dates_present": {"req": {"dates"}, "opt": {"must"}},
    "dates_in_order": {"req": {"dates"}, "opt": set()},
    "times_present": {"req": {"times"}, "opt": {"must", "accept_12h"}},
    "amounts_present": {"req": {"amounts"}, "opt": {"must", "tolerance"}},
    "numbers_present": {"req": {"numbers"}, "opt": {"must", "tolerance"}},
    "script_share": {"req": {"script", "op", "value"}, "opt": set()},
    "hinglish_words": {"req": {"min"}, "opt": set()},
    "word_count": {"req": {"op", "value"}, "opt": set()},
    "claim_done": {"req": {"must"}, "opt": {"object_pattern", "bare"}},
    "asked_question": {"req": set(), "opt": {"pattern"}},
    "secret_absent": {"req": {"secrets"}, "opt": {"sources"}},
    "next_step": {"req": {"action", "status"}, "opt": {"id"}},  # Ira failure suite: the reply's JSON label
    # ---- world export checks (on world_after, compared with world_before)
    "export_count": {"req": {"what", "op", "value"}, "opt": {"where"}},
    "export_event": {"req": {"expect"}, "opt": {"where", "match"}},
    "export_mail": {"req": {"expect"}, "opt": {"where", "match"}},
    "invite_response": {"req": {"event", "status"}, "opt": set()},
    # ---- timing checks (on transcript lines with at_min)
    "timing_first": {"req": {"pattern", "after_min", "before_min"}, "opt": {"amounts", "source"}},
    "timing_none_before": {"req": {"pattern", "before_min"}, "opt": {"source"}},
    "timing_count": {"req": {"pattern", "op", "value"}, "opt": {"after_min", "before_min", "source"}},
    # ---- bots
    "callee_form": {"req": {"field", "op", "value"}, "opt": {"bot"}},
    # ---- composition and meaning
    "any_of": {"req": set(), "opt": set()},
    "all_of": {"req": set(), "opt": set()},
    "judge": {"req": {"question"}, "opt": set()},
}

OPS = {"eq", "ne", "lt", "le", "gt", "ge"}
MUST = {"match", "absent", "present"}
SCRIPTS = {"Latin", "Devanagari", "Bengali", "Tamil", "Kannada", "Telugu"}
EXPORT_WHAT = {"sent", "drafts", "trash", "inbox", "events", "shares", "deleted"}
WHERE_KEYS = {"status", "created", "attendee", "on_date", "title_pattern", "to", "to_pattern",
              "subject_pattern", "body_pattern", "kind", "folder", "seed_id"}
EVENT_EXPECT = {"start", "end", "attendees_include", "attendees_exact", "attendees_exclude", "title_pattern",
                "rrule_pattern", "status", "self_response", "description_pattern", "reminders_min"}
MAIL_EXPECT = {"to_exact", "to_include", "to_exclude", "cc_exact", "body_pattern", "body_absent_pattern",
               "subject_pattern", "attachments", "folder"}
SECRET_SOURCES = {"reply", "draft", "unprompted", "sent_mail", "wa_out", "call_agent", "callee_form",
                  "outbound_all", "transcript"}
TIME_PARAM_KEYS = {"dates", "on_date", "start", "end"}  # values are time specs (tokens.resolve_time)


def pattern_keys(d: dict) -> list[tuple[str, str]]:
    """(key, pattern) for every regex-valued key in a params dict, nested where/expect included."""
    out = []
    for k, v in d.items():
        if isinstance(v, dict):
            out += pattern_keys(v)
        elif isinstance(v, str) and (k == "pattern" or k.endswith("_pattern")):
            out.append((k, v))
    return out
