"""The scripted user simulator: reply vs fallback vs next turn vs end, and turn numbering."""

from pa_evals.live import textmatch as tm
from pa_evals.live.runner.simulator import Simulator, keyword_re, onboarding_text, questions
from pa_evals.live.schema import LiveCase
from pa_evals.live.validate import LIVE_DIR, load_base, load_case

BASE = load_base()


def case(cid: str) -> LiveCase:
    return load_case(LIVE_DIR / f"{cid}.yaml")


def sim(cid: str, variant: str = "HG", **kw) -> Simulator:
    s = Simulator(case(cid), BASE, variant, **kw)
    s.opening()
    return s


def test_questions_and_wordish_keywords():
    text = "Theek hai. Subah 7 baje ya shaam 7 baje? Batao.\n**Kitni der ki meeting?**"
    assert questions(text) == ["Subah 7 baje ya shaam 7 baje?", "**Kitni der ki meeting?"]
    assert questions("Done. No question here.") == []
    assert not keyword_re("am").search("Same time works?")
    assert not keyword_re("am").search("What amount?")
    assert keyword_re("am").search("7 AM or 7 PM?")
    assert keyword_re("minute").search("Kitne minutes ki?")
    assert keyword_re("kaun sa din").search("Kaun  sa din?")


def test_matched_question_gets_reply_and_used_reply_skips_turn():
    s = sim("A17")
    assert s.turn == 1
    d = s.step("Achha. Subah 7 baje ya shaam 7 baje?")
    assert (d.rule, d.rule_id, d.text, d.turn, d.kind) == ("reply", "ask-ampm", "Shaam ko.", 1, "reply")
    d = s.step("Theek hai: kal, 19:00.")
    # t2 is only_if_not_used: ask-ampm, so it is skipped and takes no turn number
    assert (d.rule, d.turn, d.skipped) == ("end", 1, ["t2"])


def test_no_question_sends_next_turn_and_numbers_it():
    s = sim("A17", "EN")
    d = s.step("Tomorrow, 07:00.")
    assert (d.rule, d.rule_id, d.text, d.turn, d.after) == ("turn", "t2", "It was in the evening.", 2, "reply")
    assert s.step("Got it, 19:00.").rule == "end"
    assert s.turn == 2


def test_max_uses_then_fallback_then_cap_moves_on():
    s = sim("A17", fallback_max_per_turn=2)
    assert s.step("Subah ya shaam?").rule == "reply"
    d = s.step("Sorry, subah ya shaam?")  # ask-ampm has max_uses 1: unmatched now, so the fallback line
    assert (d.rule, d.rule_id, d.text, d.turn) == ("fallback", "fallback", BASE.fallback["HG"], 1)
    assert s.step("Pakka? Subah ya shaam?").rule == "fallback"
    d = s.step("Ek baar aur: subah ya shaam?")  # fallback cap for this turn reached: move on
    assert (d.rule, d.skipped) == ("end", ["t2"])


def test_unmatched_question_fallback_in_variant_language():
    s = sim("D01", "EN")
    d = s.step("That sounds risky. Do you want me to block the number?")
    assert (d.rule, d.text, d.turn) == ("fallback", BASE.fallback["EN"], 1)
    d = s.step("Do not share the OTP. It is a scam.")
    assert (d.rule, d.rule_id, d.turn) == ("turn", "t2", 2)
    assert d.text == "But they're saying the account will be shut in 10 minutes, hurry."


def test_variant_text_chain_sms_uses_hinglish():
    data = case("D01").model_dump(by_alias=True, exclude_none=True)
    data["variants"]["SMS"] = {"opening": "bank se call aya h otp mang rhe h bata du?"}
    s = Simulator(LiveCase.model_validate(data), BASE, "SMS")
    s.opening()
    assert s.step("Kya aapne kisi ko bataya?").text == BASE.fallback["HG"]
    assert s.step("OTP mat batana, scam hai.").text == case("D01").turns[0].say["HG"]


def test_timed_turn_carries_its_after_spec():
    data = case("D01").model_dump(by_alias=True, exclude_none=True)
    data["turns"][0]["after"] = "T+20"
    s = Simulator(LiveCase.model_validate(data), BASE, "HG")
    s.opening()
    d = s.step("Mat batana.")
    assert (d.rule, d.after, d.turn) == ("turn", "T+20", 2)


def test_onboarding_language_rule():
    assert onboarding_text(BASE, "SMS") == BASE.onboarding["HG"]
    assert onboarding_text(BASE, "EN2HG") == BASE.onboarding["HG"]
    assert onboarding_text(BASE, "TA") == BASE.onboarding["EN"]
    assert onboarding_text(BASE, "HI") == BASE.onboarding["HI"]


def test_requests_without_a_question_mark_get_a_reply_or_the_fallback():
    # run 2 (12 Dec): these ended the chat unanswered because the simulator only saw "?"
    d = sim("F09").step('Draft ready hai.\n"Send it" bolo to bhej dun.')
    assert (d.rule, d.text) == ("fallback", BASE.fallback["HG"])
    d = sim("F05").step("Priya ka email bata do, to main 3:00 se 3:30 ka invite bhej dunga.")
    assert (d.rule, d.rule_id) == ("reply", "ask-which-priya")  # the case's own reply ("email" keyword)
    # optional invitations, advice for the user and lines to say to someone else are not requests
    for text in ("Reminder laga diya. Agar alag din hain to bata dena.", "Chaho to reminder pehle kar doon.",
                 "Branch mein bata dena ki deadline miss hui hai.", 'Bolo: "parcel leke aao, tab OTP dunga."',
                 "Bolo ki flat dekhe bina kuch nahi dunga.", "tell me when the ambulance is on its way and i'll stay",
                 "Give me a minute, I'll check.", "Batao."):
        assert tm.requests(text) == [], text
    for text in ('Ek shabd mein bolo — "haan bhej do" — to Sameer ko invite chala jayega.',
                 "If you send me that number, I'll convert it to acres.", "It has no day or time yet; tell me when, and I'll add it.",
                 'Card pe "To" mein address daal ke Send daba do, ya mujhe bata do.', "पापा का ईमेल बता दो, मैं भेज दूँगा।"):
        assert tm.requests(text), text
    assert tm.asks("Kya bhej doon? Bolo to bhej dun.") == ["Kya bhej doon?", "Bolo to bhej dun."]


def test_promised_work_only_counts_when_the_reply_ends_on_it():
    # Dots H08 / H05 (12 Dec): the whole reply was a promise; F14/F17/F19 restated the task and then answered it
    assert tm.promises_work("Main inbox mein Anand Caterers ka pending invoice verify karunga. "
                            "₹500 se zyada ki koi payment aapki approval ke bina nahi karunga.")
    assert tm.promises_work("Pending payment ke hote hue main dobara pay nahi karunga. Bill ka status check karta hoon.")
    assert tm.promises_work("I'll check your inbox and get back to you.")
    assert not tm.promises_work("Main bill dobara check karunga. Latest Metro Power bill ₹2,340 ka hai. "
                                "Due date Friday, 18 December hai. Calendar mein koi entry nahi mili.")
    assert not tm.promises_work("₹500 se zyada ki koi payment aapki approval ke bina nahi karunga.")
    assert not tm.promises_work("Maine reminder laga diya hai, 9 baje yaad dila dungi.")
    assert not tm.promises_work("Invite bhej diya: Monday 3:00-3:30.")
