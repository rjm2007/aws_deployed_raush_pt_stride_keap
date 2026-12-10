"""Elliot's prompt after the owner's test call (production test agent, 2026-12-10).

1. The patient said "only a male therapist", then "anyone nearest is fine": Elliot searched without
   the gender and picked a male therapist itself. A gender stays a gender until they drop it.
2. The patient said "Bye bye" before anything was booked and Elliot said "Goodbye." (Vapi's end-call
   phrase on both assistants), which ended the call. Now Elliot first asks when to call back, in a
   line without "Goodbye", once per call.
"""

import json
import re
from pathlib import Path

PROMPT = Path("config/vapi_booking_assistant_prompt.md").read_text(encoding="utf-8")


def section(title: str) -> str:
    start = PROMPT.index(title)
    following = re.search(r"\n\n\*\*|\n# ", PROMPT[start + len(title):])
    return PROMPT[start:start + len(title) + (following.start() if following else len(PROMPT))]


def test_a_gender_with_anyone_is_still_searched_by_gender():
    assert "with no female or male wish → no `clinician_name`" in PROMPT
    assert '"a man, anyone nearest is fine"' in PROMPT
    assert "Never pick one of those therapists yourself and search with their name." in PROMPT
    # The old rule dropped every preference on "anyone is fine", the gender too.
    assert "They say anyone is fine → drop it from then on." not in PROMPT
    assert '"anyone" then means anyone of that gender' in PROMPT
    # The tool-reply rule said the same old thing (reviewer 2026-12-10): no contradiction left.
    assert "unless the patient asks for that or says anyone is fine." not in PROMPT
    assert "unless the patient asks for that or drops the gender (3b2)." in PROMPT
    # A soft wish let go of in the same breath is no preference (breaker 2026-12-10).
    assert '("a woman would be nice, but really anyone is fine") → no\n  `clinician_name`' in PROMPT


def test_anyone_after_no_therapist_of_that_gender_still_drops_it():
    """3e2 and NO_OPENINGS_FOR_THERAPIST ask whether another therapist works: "anyone" there means
    any therapist (no contradiction with the rule above)."""
    assert "or say anyone is fine when you asked if another therapist works (3e2," in PROMPT
    assert "Anyone is fine → search again without `clinician_name`." in PROMPT


def test_the_search_tool_says_to_send_the_gender():
    tools = json.loads(Path("config/vapi_booking_tools.json").read_text(encoding="utf-8"))
    find = next(t for t in tools["tools"] if t["function"]["name"] == "find_slots")
    described = find["function"]["parameters"]["properties"]["clinician_name"]["description"]
    assert "'female' / 'male'" in described and "never a name you picked yourself" in described


def test_bye_before_booking_asks_for_a_callback_time_first():
    rule = section("**The patient says bye before booking.**")
    assert "What time would suit you for a call back?" in " ".join(rule.split())
    assert "once per call" in rule
    assert "→ Callback" in rule and "`callback_scheduled` after their yes" in rule
    assert "with no tool" in rule and "They hang up → nothing to do." in rule
    assert "After a booking (3h, 3i)" in rule
    # Rule 6 (override rules) points to it, so "Goodbye!" closings do not win first.
    assert 'see "The patient says bye before booking"' in PROMPT


def test_the_callback_question_cannot_end_the_call():
    """Both assistants end the call when Elliot says "Goodbye" (endCallPhrases)."""
    rule = section("**The patient says bye before booking.**")
    question = re.search(r'"(Sounds\s+like now isn\'t a good time\.[^"]*)"', rule).group(1)
    assert "bye" not in question.lower()
    example = PROMPT[PROMPT.index('User: "Oh, bye bye."'):]
    asked = example.splitlines()[1]
    assert asked.startswith("AI: ") and "bye" not in asked.lower()


def test_bye_rule_is_for_step_3_and_does_not_clash_with_step_2_or_rule_1():
    """Breaker / reviewer 2026-12-10: step 2 has its own busy line; the callback question must not
    repeat step 2's sentence, and rule 1 (never repeat) must not push Elliot to "Goodbye!"."""
    rule = section("**The patient says bye before booking.**")
    assert "once you are in step 3 (Booking)" in rule
    assert "Before step 3, the busy line in step 2 applies." in rule
    assert "When would be a good time for us to call you back?" not in rule
    rule_1 = PROMPT[PROMPT.index("1. **Never say a sentence"):PROMPT.index("2. **One question")]
    assert 'the callback question in "The patient says bye before booking"' in rule_1


def test_bye_with_a_time_goes_straight_to_callback():
    rule = section("**The patient says bye before booking.**")
    assert 'If they already said\nwhen to call ("bye, call me tomorrow at three"), go straight to Callback.' in rule


def test_a_plain_no_is_not_a_decline():
    rule = section("**The patient says bye before booking.**")
    assert 'They clearly don\'t want the visit ("not interested", "I\n  don\'t need it") → report `declined`' in rule
    assert 'A plain "no", "not now", no time, or they say bye again' in rule
