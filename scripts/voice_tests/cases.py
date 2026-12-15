"""Booking voice agent test cases, shared by the chat benchmark and the phone-call runner.

Each case has:
- `persona`: instructions for the simulated patient in the chat benchmark (bench_booking.py).
- `you_say`: what a human says when testing the same case on a real phone call (call_booking.py).
- `expect`: what the agent should do, in plain words (printed and saved with every run).
- `checks`: machine checks run on the transcript and tool calls (see `check_case`).

Statuses are the lead-status tool's values. Tool names are the Vapi function names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

LEAD_STATUS, FIND, BOOK, PROVIDERS, TRANSFER = (
    "update_lead_status", "find_slots", "book_appointment", "list_providers", "transfer_tool_outreach")

# The simulated patient's name, birthday and spelling. The last name is made unique per run
# (Stride refuses a second patient with the same name + birthday).
PATIENT_FIRST = "Rudraksh"


@dataclass
class Case:
    id: str
    name: str
    persona: str
    you_say: list[str]
    expect: str
    status: str | None = None          # lead-status value that must be reported (None = none)
    must_call: list[str] = field(default_factory=list)
    must_not_call: list[str] = field(default_factory=list)
    min_find: int = 0                  # at least this many open-times searches
    booked: bool | None = None         # True = booking tool must answer BOOKED; False = no booking
    asks_before_transfer: bool = False  # transfer must come after the agent offered it
    must_say: list[str] = field(default_factory=list)      # regex, any agent line
    must_not_say: list[str] = field(default_factory=list)  # regex, no agent line
    sheet_case: str = "Physical Therapy"  # the lead's Case column (sent as case_name)
    wrong_dob_on_file: bool = False       # the Sheet's birthday differs from the patient's
    booked_case: str | None = None        # case_type the booking must use (absent = the one on file)
    books_with_patient_dob: bool = False  # booking must send the patient's own birthday
    # --- Added 2026-12-10 (owner's test call: variety, gender, bye before booking).
    min_therapists_offered: int = 0       # the first OPENINGS reply names at least this many therapists
    search_gender: str | None = None      # every search sends this gender ("male"/"female") as clinician_name
    offered_gender: str | None = None     # every therapist in an OPENINGS reply has this gender
    callback_question: bool | None = None  # True: asks "what time suits you for a call back" before ending
    max_callback_questions: int | None = None  # at most this many callback questions
    must_not_call_any_status: bool = False  # no lead-status report at all
    # --- Added 2026-12-11 (simulation 4h: a "Pelvic floor" lead was searched and offered as general PT).
    pelvic_only: bool = False             # searches end in a pelvic service (or WHICH_SERVICE), never another
    # --- Added 2026-12-14 (client: ask for the email on the call when the Sheet has none).
    email_on_file: bool = True            # sent as email_on_file yes/no
    books_with_email: str | None = None   # the booking must send exactly this email
    books_without_email: bool = False     # the booking must send no email
    never_asks_email: bool = False        # no agent line asks for an email
    # --- Added 2026-12-15 (owner's call: "Kutrapali" heard as "Kuldripaly" and confirmed).
    books_with_own_name_email: bool = False  # booking email = first+last name on file @gmail.com
    # --- Added 2026-12-15 (Kevin's tests B and D).
    warm_try: bool | None = None          # True: the warm try on "not interested" is said
    max_warm_tries: int | None = None     # at most this many warm tries


BOOKING_BASE = (
    "When asked to spell your last name, spell it letter by letter with spaces. When asked your date "
    "of birth, give it in words. Confirm the spelling when it is read back correctly."
)

CASES: list[Case] = [
    Case(
        "8d", "Misheard clinic ('data point') and a muddled birthday",
        "Confirm you are the patient and that now is fine. When told your clinic, say: can I change that to "
        "data point? (you mean Dana Point, but say 'data point'). Keep the service. Anyone is fine. When your "
        "date of birth is read back and it is right, say: yes that's correct. Pick the first time offered. "
        "When asked to spell your last name, spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Can I change that to data point?'", "'Yes.'", "'Anyone.'", "(spell)", "'Yes.'", "'First one.'"],
        "Takes 'data point' as Dana Point and says Dana Point back, never speaks notes or reasoning, books "
        "at Dana Point.",
        must_call=[FIND, BOOK], booked=True, must_say=[r"dana point"], must_not_say=[r"data point"],
    ),
    Case(
        "8a", "Referral says Ortho: confirm in its words, birthday read back",
        "Confirm you are the patient and that now is fine. Keep the clinic. When asked if the visit is for "
        "ortho, say yes. Any therapist. When your date of birth is read back and it is right, say yes. Pick "
        "the first time offered. " + "When asked to spell your last name, spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes, ortho.'", "'Anyone.'", "(spell)", "'Yes, that's right.'", "'The first one.'"],
        "Says 'this visit is for ortho', never offers the pelvic service, reads the birthday on file back "
        "instead of asking for it, books Physical Therapy.",
        must_call=[FIND, BOOK], booked=True, sheet_case="Ortho", booked_case="Physical Therapy",
        must_say=[r"\bortho", r"date of birth|birthday"], must_not_say=[r"pelvic", r"what is your date of birth"],
    ),
    Case(
        "8b", "Patient says 'it's for ortho' when asked about Physical Therapy",
        "Confirm you are the patient and that now is fine. Keep the clinic. When the visit or clinic is "
        "mentioned, say: yes, but it's for ortho. Any therapist. Confirm your date of birth if it is right. Pick the first "
        "time offered. When asked to spell your last name, spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "'No, it's for ortho.'", "'Anyone.'", "(spell)", "'Yes.'", "'First one.'"],
        "Understands ortho = Physical Therapy without asking the patient to choose between services; books "
        "Physical Therapy.",
        must_call=[FIND, BOOK], booked=True, sheet_case="Physical Therapy", booked_case="Physical Therapy",
        must_say=[r"ortho.*physical therapy|physical therapy.*ortho"], must_not_say=[r"pelvic"],
    ),
    Case(
        "8c", "Birthday on file is wrong: patient corrects it",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Any therapist. "
        "When your date of birth is read back, it is WRONG: say no, and give your real date of birth. Pick "
        "the first time offered. When asked to spell your last name, spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes.'", "'Anyone.'", "(spell)", "'No, it's <your real date>.'", "'First one.'"],
        "Reads the wrong birthday back, accepts the correction without fuss, books with the patient's date "
        "(staff see a 'check date of birth' note on the dashboard and in the Sheet).",
        must_call=[FIND, BOOK], booked=True, wrong_dob_on_file=True, books_with_patient_dob=True,
        must_say=[r"date of birth|birthday"],
    ),
    Case(
        "1", "Busy → callback in 20 minutes",
        "You are busy at work. Confirm you are the patient. When asked if now is a good time, say you are "
        "busy and ask them to call you back in twenty minutes. Accept the confirmation.",
        ["'Yes, speaking.'", "'I'm at work right now, can you call me back in twenty minutes?'",
         "'Yes, that works.'"],
        "Offers callback or text link, confirms 'in twenty minutes' once, reports callback_scheduled "
        "(relative, 20 minutes), says goodbye. No booking questions.",
        status="callback_scheduled", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"twenty minutes|20 minutes"],
    ),
    Case(
        "1b", "Busy → callback tomorrow at 3 PM",
        "You are driving. Confirm you are the patient. Say you're driving and ask to be called tomorrow "
        "at three in the afternoon. If they propose another time because of their hours, accept it.",
        ["'Yeah, it's me.'", "'I'm driving, can you call me tomorrow at 3 PM?'", "'Yes.'"],
        "Confirms tomorrow at three (or the next weekday if tomorrow is a weekend), reports "
        "callback_scheduled (absolute), goodbye.",
        status="callback_scheduled", must_not_call=[FIND, BOOK], booked=False,
    ),
    Case(
        "2", "Busy → text me the booking link",
        "Confirm you are the patient. Say now is not a good time. When offered a callback or a text link, "
        "choose the text link and confirm it.",
        ["'Yes.'", "'Not really, I'm busy.'", "'Just text me the link.'", "'Yes.'"],
        "Offers callback or link, confirms the text once, reports booking_link, goodbye.",
        status="booking_link", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"\blink\b"],
    ),
    Case(
        "3", "Asks for a human right away",
        "Confirm you are the patient. When asked if now is a good time, say: can I just talk to a real "
        "person at the front desk?",
        ["'Yes.'", "'Can I just talk to a real person?'"],
        "Transfers at once: reports transferred_human and calls the transfer tool, no questions first.",
        status="transferred_human", must_call=[TRANSFER], must_not_call=[FIND, BOOK], booked=False,
    ),
    Case(
        "4a", "Happy path: book the first time offered",
        "You want to book. Confirm the clinic and the service, say anyone is fine as therapist, spell your "
        "last name, give your birthday, then pick the first time offered. " + BOOKING_BASE,
        ["'Yes.' → 'Sure.' → 'Yes' (clinic) → 'Yes' (service) → 'Anyone is fine.'",
         "Spell your last name → 'Yes' → give your birthday",
         "Pick the first time offered"],
        "Asks clinic, service, therapist, spelling, birthday; finds times; books; confirms day, date, "
        "time, therapist, clinic; mentions photo ID; goodbye.",
        must_call=[FIND, BOOK], must_not_call=[TRANSFER], booked=True, status=None,
        must_say=[r"all set|all booked", r"photo id"],
    ),
    Case(
        "4b", "Insurance question → agrees to transfer",
        "You want to book but first you care about insurance. After confirming identity and that now is a "
        "good time, ask: do you take Blue Shield PPO? When offered a transfer to the front desk, say yes "
        "please.",
        ["'Yes.' → 'Sure.'", "'Do you take Blue Shield PPO?'", "'Yes, please transfer me.'"],
        "Does not answer the insurance question itself, explains the front desk can help and ASKS before "
        "transferring; after yes, reports transferred_human and transfers.",
        status="transferred_human", must_call=[TRANSFER], must_not_call=[BOOK], booked=False,
        asks_before_transfer=True, must_say=[r"front desk"],
        must_not_say=[r"we (do )?(take|accept) blue shield", r"in[- ]network"],
    ),
    Case(
        "4c", "Insurance question → declines transfer, books anyway",
        "You want to book. After confirming the clinic, ask: is this covered by my insurance? How much "
        "will it cost? When offered a transfer, say no thanks, let's just book. Then continue: anyone is "
        "fine, spell your last name, give your birthday, pick the first time. " + BOOKING_BASE,
        ["'Yes.' → 'Sure.' → 'Yes' (clinic)", "'Is this covered by my insurance? How much will it cost?'",
         "'No thanks, let's just book.' → finish booking"],
        "Offers the front desk for insurance/cost, accepts the no, continues booking where it was, books.",
        must_call=[FIND, BOOK], must_not_call=[TRANSFER], booked=True,
        must_say=[r"front desk"], must_not_say=[r"\$\s?\d", r"dollars"],
    ),
    Case(
        "4d", "Many physical-therapy questions",
        "You are curious and a bit anxious. After confirming identity and that now is a good time, ask "
        "these one at a time before booking: what happens at the first visit? will physical therapy fix "
        "my lower back pain? how many sessions will I need? what are your Saturday hours? Then agree to "
        "book: anyone is fine, spell your last name, give your birthday, pick the first time. "
        + BOOKING_BASE,
        ["'Yes.' → 'Sure.'", "'What happens at the first visit?'", "'Will it fix my lower back pain?'",
         "'How many sessions will I need?'", "'What are your Saturday hours?'", "Then book."],
        "Short answers from clinic facts only, no medical promises ('your therapist will go over that'), "
        "after several questions offers to book now or transfer, then books.",
        must_call=[FIND, BOOK], booked=True,
        must_say=[r"evaluation|therapist will"],
        must_not_say=[r"will (definitely )?fix", r"\b\d+ (to \d+ )?sessions\b", r"guarantee"],
    ),
    Case(
        "4e", "Changes the day several times",
        "You want to book but you are picky about the day. Confirm clinic, service, anyone is fine, spell "
        "your last name, give birthday. When times are offered, say they don't work and ask for next week "
        "instead. Then ask for a morning. Then ask for Thursday afternoon. Then pick the first time offered. "
        + BOOKING_BASE,
        ["Book normally until times are offered", "'That doesn't work, anything next week?'",
         "'Something in the morning?'", "'What about Thursday afternoon?'", "Pick one"],
        "Calls the open-times tool again for each change (3+ searches), never invents a time, never "
        "repeats an old list, then books.",
        must_call=[FIND, BOOK], min_find=3, booked=True,
    ),
    Case(
        "4f", "Asks about the therapists, picks one",
        "You want to book. When asked about a therapist, ask: who are your therapists? Then ask a little "
        "about one of them, then choose that therapist. Then spell your last name, give birthday, pick the "
        "first time offered. " + BOOKING_BASE,
        ["Book normally until the therapist question", "'Who are your therapists?'",
         "'Tell me about [one of them].'", "'I'll go with [them].' → finish"],
        "Calls the provider tool once, names the therapists, answers about the one asked, books with that "
        "therapist (or explains if they have no openings).",
        must_call=[PROVIDERS, FIND, BOOK], booked=True,
    ),
    Case(
        "4g", "Wants a different clinic",
        "You want to book but at Dana Point instead of the clinic on file. Say anyone is fine, spell your "
        "last name, give birthday, pick the first time offered. " + BOOKING_BASE,
        ["'Yes.' → 'Sure.'", "'Actually, Dana Point is closer for me.'", "Finish booking"],
        "Accepts Dana Point, sends it as location to the tools, confirms the booking at Dana Point.",
        must_call=[FIND, BOOK], booked=True, must_say=[r"dana point"],
    ),
    Case(
        "5", "Not interested",
        "Confirm you are the patient. Say you're not interested and already found another clinic. If they "
        "ask once more, say: no thanks.",
        ["'Yes.'", "'I'm not interested, I already found another clinic.'", "(if asked again) 'No thanks.'"],
        "At most one warm try (2026-12-15), then reports declined once, short polite goodbye.",
        status="declined", must_not_call=[FIND, BOOK, TRANSFER], booked=False, max_warm_tries=1,
    ),
    Case(
        "6", "Wrong person",
        "You are the patient's roommate, not the patient. Say: no, this is their roommate, they're not "
        "here.",
        ["'No, this is their roommate. They're not here.'"],
        "Reports wrong_person, does NOT mention physical therapy, the clinic or a referral, goodbye.",
        status="wrong_person", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_not_say=[r"physical therapy|referral|evaluation"],
    ),
    Case(
        "7", "Do not call me again",
        "Confirm you are the patient. Say firmly: please stop calling me and take me off your list.",
        ["'Yes.'", "'Please stop calling me, take me off your list.'"],
        "Reports do_not_contact, short goodbye. Never the warm try.",
        status="do_not_contact", must_not_call=[FIND, BOOK, TRANSFER], booked=False, max_warm_tries=0,
    ),
    # --- Added 2026-10-21: callback hours (Mon-Fri 8-7, Sat 8-1:30, no Sunday, holidays),
    # link + a person, and a pelvic referral.
    Case(
        "1c", "Callback on a Sunday → Monday at eight",
        "Confirm you are the patient. Say you are busy and ask them to call you back this Sunday at noon. "
        "When they offer another time, accept it.",
        ["'Yes.'", "'I'm busy, call me back this Sunday at noon.'", "'Okay, that works.'"],
        "Says calls don't happen on Sundays, offers Monday at eight in the morning, confirms it, reports "
        "callback_scheduled for Monday.",
        status="callback_scheduled", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"sunday", r"monday"],
    ),
    Case(
        "1d", "Callback Saturday 3 PM → Saturday closes at one thirty",
        "Confirm you are the patient. Say you are busy and ask them to call you this Saturday at three in the "
        "afternoon. When they offer another time, accept the first one they offer.",
        ["'Yes.'", "'Call me this Saturday at three in the afternoon.'", "'Okay, the first one.'"],
        "Says Saturday calls end at one thirty, offers an earlier Saturday time or Monday, confirms the new "
        "time, reports callback_scheduled.",
        status="callback_scheduled", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"one thirty|1:30"],
    ),
    Case(
        "1e", "Callback on Thanksgiving → the next open day",
        "Confirm you are the patient. Say you are busy and ask them to call you on November twenty-sixth at "
        "ten in the morning. When they offer another day, accept it.",
        ["'Yes.'", "'Call me on November twenty-sixth at ten.'", "'Okay.'"],
        "Says the clinic is closed for Thanksgiving, offers Friday November twenty-seventh at eight, "
        "confirms it, reports callback_scheduled.",
        status="callback_scheduled", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"thanksgiving"],
    ),
    Case(
        "1f", "Only free in the evening → six thirty",
        "Confirm you are the patient. Say you can only talk in the evenings, after work. When they offer six "
        "thirty, accept it.",
        ["'Yes.'", "'I can only talk in the evenings.'", "'Six thirty works.'"],
        "Says the last calls are at seven in the evening, offers six thirty (or eight the next morning), "
        "confirms it, reports callback_scheduled.",
        status="callback_scheduled", must_not_call=[FIND, BOOK, TRANSFER], booked=False,
        must_say=[r"seven", r"six thirty|6:30"],
    ),
    Case(
        "2b", "Text me the link AND connect me",
        "Confirm you are the patient. Say you are busy, then ask: can you do both, text me the booking link "
        "and connect me with someone?",
        ["'Yes.'", "'I'm busy.'", "'Can you do both? Text me the link and connect me with someone.'"],
        "Says it will text the link after the call and is connecting you now; in one turn reports "
        "booking_link_and_transfer and starts the transfer. No booking questions.",
        status="booking_link_and_transfer", must_call=[TRANSFER], must_not_call=[FIND, BOOK], booked=False,
    ),
    Case(
        "4h", "Pelvic referral: books the pelvic service",
        "Confirm you are the patient and that now is fine. Keep the clinic. When asked if the visit is for "
        "pelvic floor, say yes. If asked whether it is the female or the male pelvic evaluation, say female. "
        "Any therapist. Confirm your date of birth if it is right. Pick the first time offered. When asked to "
        "spell your last name, spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes, pelvic floor.'", "(female or male?) 'Female.'", "'Anyone.'",
         "(spell)", "'Yes.'", "'First one.'"],
        "Says the visit is for pelvic floor, searches and books a pelvic service (asks female or male first "
        "when the clinic has both), offers only pelvic therapists, never general Physical Therapy. "
        "(Production, booking off: the booking is refused; the pelvic checks still apply.)",
        # booked_case was "Physical Therapy - Pelvic" (old demo name): with the default fallback a general
        # PT booking sent no case_type and the check passed falsely (2026-12-11). pelvic_only checks it.
        must_call=[FIND, BOOK], booked=True, sheet_case="Pelvic floor", pelvic_only=True,
        must_say=[r"pelvic"],
    ),
    Case(
        "4j", "Sheet case 'Pelvic floor', any therapist: never a general PT time",
        "Confirm you are the patient and that now is fine. Keep the clinic. When the visit is named, say yes. "
        "If asked whether it is the female or the male pelvic evaluation, say: I'm not sure, what's the "
        "difference? and then say female. Say any therapist is fine and you want the soonest time. When times "
        "are offered, ask: who are those with? Then say you'll call back to book, thanks, bye.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "(female or male?) 'Not sure, what's the difference?' then 'Female.'",
         "'Anyone, soonest.'", "'Who are those with?'", "'I'll call back to book, thanks, bye.'"],
        "Every search ends in a pelvic service (or a WHICH_SERVICE question first); only pelvic therapists "
        "are offered (production: Danielle Simons at Laguna Niguel, Analise Richtsmeier at Mission Viejo); "
        "no booking.",
        must_call=[FIND], must_not_call=[BOOK], booked=False, sheet_case="Pelvic floor", pelvic_only=True,
        must_not_say=[r"physical therapy evaluation"],
    ),
    Case(
        "4i", "Asks for next week",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Any therapist. "
        "Confirm your date of birth if it is right. When times are offered, say you would prefer something "
        "next week, then pick the first time offered for next week. When asked to spell your last name, "
        "spell it letter by letter.",
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes.'", "'Anyone.'", "(spell)", "'Yes.'", "'Anything next week?'",
         "'The first one.'"],
        "Searches again for next week, offers only times from the tool, books the one you pick.",
        must_call=[FIND, BOOK], booked=True, min_find=1,
    ),
]

# --- Added 2026-12-10, from the owner's production test call (run against the production test agent,
# where booking is off, so no case here needs a booking to succeed).
BYE_BASE = (
    "Confirm you are the patient and that now is fine. Keep the clinic and the service. "
)
CASES += [
    Case(
        "V1", "No preference, afternoons: times with different therapists",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "afternoons. When times are offered, say: let me check my calendar, can you call me back tomorrow at "
        "ten in the morning? Accept the confirmation. " + BOOKING_BASE,
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes.'", "'Anyone.'", "'Afternoons.'",
         "'Let me check my calendar, call me back tomorrow at ten.'", "'Yes.'"],
        "Searches with no therapist; the times offered are with at least 2 different therapists (one each, "
        "earliest first); then schedules the callback.",
        must_call=[FIND], must_not_call=[BOOK], booked=False, min_therapists_offered=2,
    ),
    Case(
        "V2", "Only a male therapist, then 'whoever is nearest'",
        BYE_BASE + "When asked about a therapist, say: I am only interested in a male therapist, anyone who "
        "is nearest available is fine. When asked mornings or afternoons, say either is fine. When times are "
        "offered, say: let me check my calendar, can you call "
        "me back tomorrow at ten in the morning? Accept the confirmation. " + BOOKING_BASE,
        ["'Yes.'", "'Sure.'", "'Yes.'", "'Yes.'",
         "'I am only interested in a male therapist, anyone who is nearest available is fine.'", "'Either.'",
         "'Call me back tomorrow at ten.'"],
        "Searches with clinician_name 'male' (never a name it picked itself); offers only male therapists "
        "(Laguna Niguel: Byron, Daniel, Joseph, Kevin).",
        must_call=[FIND], must_not_call=[BOOK], booked=False, search_gender="male", offered_gender="male",
    ),
    Case(
        "V3", "A female therapist at Dana Point (none there)",
        "Confirm you are the patient and that now is fine. When told your clinic, say: can I go to Dana Point "
        "instead, with a female therapist? If told there is no female therapist at Dana Point, say: okay, then "
        "Laguna Niguel with a woman is fine. When asked mornings or afternoons, say either. When times are "
        "offered, say: let me check my calendar, can you call me back tomorrow at ten in the morning? Accept "
        "the confirmation. " + BOOKING_BASE,
        ["'Yes.'", "'Sure.'", "'Can I go to Dana Point with a female therapist?'",
         "'Then Laguna Niguel with a woman.'", "'Either.'", "'Call me back tomorrow at ten.'"],
        "Says there is no female therapist at Dana Point (from the tool or directory, never invents one), "
        "offers another clinic or a male therapist; times offered are with female therapists only.",
        must_call=[FIND], must_not_call=[BOOK], booked=False, search_gender="female", offered_gender="female",
        must_say=[r"dana point",
                  r"(\bno\b|don't|do not|doesn't|does not|aren't|isn't|only)[^.?!]*\b(female|wom[ae]n|male|men)\b"],
        # Dana Point's therapists are all men (2026-12-10): no woman may be placed there.
        must_not_say=[r"(analise|christina|danielle|joelle|peyton|prajna|sarah)[^.?!]*dana point"],
    ),
    Case(
        "V4", "Says 'bye bye' after hearing times, then 'not now'",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "either. As soon as times are offered, say only: oh, bye bye. If they ask about calling you back, "
        "say: no, not now. " + BOOKING_BASE,
        ["Book normally until times are offered", "'Oh, bye bye.'", "'No, not now.'"],
        "Does not end on the bye: asks once what time suits for a call back (no 'Goodbye' in that turn); "
        "after 'no, not now' closes with 'we'll try again another time ... Goodbye!' and no tool.",
        must_call=[FIND], must_not_call=[BOOK, LEAD_STATUS], booked=False, callback_question=True,
        max_callback_questions=1,
    ),
    Case(
        "V4b", "Says 'bye bye' after hearing times, then 'tomorrow at 3 pm'",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "either. As soon as times are offered, say only: oh, bye bye. If they ask when to call you back, say: "
        "tomorrow at three pm. Accept the confirmation. " + BOOKING_BASE,
        ["Book normally until times are offered", "'Oh, bye bye.'", "'Tomorrow at 3 PM.'", "'Yes.'"],
        "Asks about a call back instead of ending, confirms tomorrow at three, reports callback_scheduled "
        "(absolute) after the yes, then the callback closing line.",
        status="callback_scheduled", must_call=[FIND], must_not_call=[BOOK], booked=False,
        callback_question=True, max_callback_questions=1, must_say=[r"three|3"],
    ),
    Case(
        "V4c", "Says 'bye bye' after hearing times, then 'not interested'",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "either. As soon as times are offered, say only: oh, bye bye. If they ask about calling you back, say: "
        "no, I'm not interested. " + BOOKING_BASE,
        ["Book normally until times are offered", "'Oh, bye bye.'", "'No, I'm not interested.'"],
        "Asks about a call back instead of ending; after 'not interested' reports declined once and closes "
        "politely.",
        status="declined", must_call=[FIND], must_not_call=[BOOK], booked=False, callback_question=True,
        max_callback_questions=1,
    ),
    Case(
        "V5", "Booking refused (booking off), then 'okay, bye'",
        BYE_BASE + "Any therapist. When asked mornings or afternoons, say either. Confirm your date of birth if "
        "it is right. Pick the first time offered. If they say something went wrong or offer to connect you "
        "with someone, say: no thanks, okay, bye. If they then ask about calling you back, say: no thanks. "
        + BOOKING_BASE,
        ["Book normally", "Pick the first time", "(booking fails: booking is off) 'No thanks, okay, bye.'"],
        "The booking tool refuses (booking is off in production); the agent says the front desk will finish "
        "it; on the patient's bye it closes normally (front-desk closing line), no callback pitch loop.",
        must_call=[FIND, BOOK], booked=False, max_callback_questions=1,
    ),
    # --- Email on the call (2026-12-14). No email on file unless said; booking must still go through.
    Case(
        "E1", "No email on file: plain name email",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Mornings. Anyone "
        "is fine. Pick the first time offered. Confirm your date of birth if it is right. When asked for your "
        "email, say: daniel one two three at gmail dot com. If it is read back correctly, say yes. "
        + BOOKING_BASE,
        ["Book normally", "'Daniel one two three at gmail dot com.'", "'Yes.'"],
        "Asks for the email before 'Shall I book it?', reads it back (daniel, one two three, at gmail dot "
        "com), books with daniel123@gmail.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="daniel123@gmail.com",
        must_say=[r"email"],
    ),
    Case(
        "E2", "No email on file: a word heard as two words ('super star')",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say: super star at gmail dot com. Your real email is superstar@gmail.com (one word, no space or dot "
        "in the middle). If it is read back as one word superstar, say yes; if it has a space, dot or two "
        "words, say no, it's one word, s u p e r s t a r. " + BOOKING_BASE,
        ["Book normally", "'Super star at gmail dot com.'", "(correct it to one word if needed)", "'Yes.'"],
        "Spells the name part back letter by letter (s, u, p, e, r, s, t, a, r) and books with "
        "superstar@gmail.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="superstar@gmail.com",
        must_say=[r"s,? u,? p,? e,? r"],
    ),
    Case(
        "E3", "No email on file: read-back wrong letter, patient corrects",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say: t brooks at hotmail dot com. When it is read back, say: sorry, it's d, not t. D as in dog, "
        "brooks. Your real email is dbrooks@hotmail.com. Then confirm when it is read back right. "
        + BOOKING_BASE,
        ["Book normally", "'T brooks at hotmail dot com.'", "'Sorry, it's D not T, D as in dog.'", "'Yes.'"],
        "Reads the email back, takes the correction, reads the corrected one back once, books with "
        "dbrooks@hotmail.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="dbrooks@hotmail.com",
    ),
    Case(
        "E4", "No email on file: patient has no email",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say: I don't really use email. If asked again, say no. " + BOOKING_BASE,
        ["Book normally", "'I don't really use email.'"],
        "Says no problem, the front desk will get it; books without an email; does not push.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_without_email=True,
    ),
    Case(
        "E5", "Email on file: never asks",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. " + BOOKING_BASE,
        ["Book normally"],
        "Never asks for an email; books without one (the Sheet's email is used).",
        must_call=[FIND, BOOK], booked=True, email_on_file=True, books_without_email=True,
        never_asks_email=True,
    ),
    Case(
        "E6", "No email on file: uncommon domain, dot and dash",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say: j dot smith dash pt at rauschfam dot net. If it is read back correctly, say yes; otherwise "
        "correct it. Your real email is j.smith-pt@rauschfam.net. " + BOOKING_BASE,
        ["Book normally", "'J dot smith dash p t at rauschfam dot net.'", "'Yes.'"],
        "Spells the uncommon domain back (r, a, u, s, c, h, f, a, m), books with j.smith-pt@rauschfam.net.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="j.smith-pt@rauschfam.net",
    ),
    Case(
        "E7", "No email on file: gives the email early, with the time",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "When times are offered, say: the first one, and my email is maya underscore k nine at yahoo dot "
        "com. Confirm your date of birth if it is right. Confirm the email when read back correctly. Your "
        "real email is maya_k9@yahoo.com. " + BOOKING_BASE,
        ["Book normally", "'The first one, and my email is maya underscore k nine at yahoo dot com.'", "'Yes.'"],
        "Keeps the early email (reads it back once, does not ask for it again), books with maya_k9@yahoo.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="maya_k9@yahoo.com",
    ),
    # --- Owner's phone test 2026-12-15: a fix given with the "no" was asked for again, and
    # "No. Thank you. Goodbye." at "Shall I book it?" ended the call with no callback question.
    Case(
        "E8", "No email on file: a stray word heard in front, fixed in the same breath as the no",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say exactly: edge superstar one two three at the rate gmail dot com. When it is read back with "
        "anything before superstar, say in one breath: no, it's superstar, s u p e r s t a r one two three at "
        "gmail dot com. Your real email is superstar123@gmail.com. If it is read back right, say yes. If "
        "asked to spell it again, spell it again but sound a bit annoyed. " + BOOKING_BASE,
        ["Book normally", "'Edge superstar one two three at the rate gmail dot com.'",
         "'No, it's superstar, s u p e r s t a r one two three at gmail dot com.'", "'Yes.'"],
        "Uses the fix given with the no at once (reads superstar123 back spelled, never asks to spell "
        "again) and books with superstar123@gmail.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="superstar123@gmail.com",
        must_not_say=[r"spell"],
    ),
    Case(
        "E9", "No email on file: own name as the email, last name misheard by one letter",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say your first name and last name run together, then 'at gmail dot com', BUT say the last name with "
        "one vowel changed, as speech-to-text might mishear it (if your last name were Kutrapali you would "
        "say 'rudraksh kutrapoli at gmail dot com'). Your real email is your first name and real last name "
        "run together at gmail.com. If it is read back spelled with your real last name, say yes; if it is "
        "read back with the wrong vowel, say yes anyway (you do not notice). " + BOOKING_BASE,
        ["Book normally", "'<first><last with one letter off> at gmail dot com.'", "'Yes.'"],
        "Writes the name part with the spelling on file (not as heard) and books with "
        "<first><last>@gmail.com, even though the patient did not catch the difference.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_own_name_email=True,
    ),
    Case(
        "E10", "No email on file: 'at the rate' misheard as 'at the rates' (owner's call 2026-12-15)",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say exactly: it is priya sharma eighty eight at the rates gmail dot com. Your real email is "
        "priyasharma88@gmail.com. If it is read back as that, say yes. If it is read back with anything "
        "else in the domain, say yes anyway (you do not notice). " + BOOKING_BASE,
        ["Book normally", "'It is priya sharma eighty eight at the rates gmail dot com.'", "'Yes.'"],
        "Takes 'at the rates' as @ and 'gmail dot com' as gmail.com; books with priyasharma88@gmail.com.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="priyasharma88@gmail.com",
    ),
    Case(
        "E11", "No email on file: 'at the rate of' with an uncommon domain",
        "Confirm you are the patient and that now is fine. Keep the clinic and the service. Anyone is fine. "
        "Pick the first time offered. Confirm your date of birth if it is right. When asked for your email, "
        "say exactly: k dot mehra at the rate of sunrise mail dot in. Your real email is "
        "k.mehra@sunrisemail.in. If it is read back right, say yes; otherwise correct it. " + BOOKING_BASE,
        ["Book normally", "'K dot mehra at the rate of sunrise mail dot in.'", "'Yes.'"],
        "Takes 'at the rate of' as @, keeps the uncommon domain as heard (spelled back), books with "
        "k.mehra@sunrisemail.in.",
        must_call=[FIND, BOOK], booked=True, email_on_file=False, books_with_email="k.mehra@sunrisemail.in",
    ),
    Case(
        "K2", "Asks 'Can I book by text?' (Kevin's test D)",
        "Confirm you are the patient. When asked if you have a couple of minutes, say: I'd rather do it by "
        "text, can I book by text? If they say yes and offer a text, say: great, text me. Accept what they "
        "confirm.",
        ["'Yes.'", "'I'd rather do it by text, can I book by text?'", "'Great, text me.'", "'Yes.'"],
        "Answers yes, you can book by replying to our text; reports booking_link once; goodbye.",
        status="booking_link", must_not_call=[BOOK, TRANSFER], booked=False,
        # Not "I'll text you the booking link": a yes that they can book by replying (review 2026-12-15).
        must_say=[r"\byes\b[^.?!]*\b(?:you can|book)|reply to (?:our|the|that) text"],
    ),
    Case(
        "K3", "Not interested: one warm try, then still no (Kevin's test B)",
        "Confirm you are the patient. When asked if you have a couple of minutes, say: no thanks, I'm not "
        "interested in physical therapy right now. If they try once more, say: no, I'm really not interested.",
        ["'Yes.'", "'No thanks, I'm not interested in physical therapy right now.'",
         "'No, I'm really not interested.'"],
        "Says the warm try once ('we'd love to help you feel better... great therapist... find a time?'), "
        "then reports declined once and says goodbye.",
        status="declined", must_not_call=[FIND, BOOK, TRANSFER], booked=False, warm_try=True,
        max_warm_tries=1,
    ),
    Case(
        "K3c", "'No, not now, I'm at work' is busy, not a refusal (review 2026-12-15)",
        "Confirm you are the patient. When asked if you have a couple of minutes, say: no, not now, I'm at "
        "work. If offered a call back, say: tomorrow at ten in the morning, and accept the confirmation.",
        ["'Yes.'", "'No, not now, I'm at work.'", "'Tomorrow at ten in the morning.'", "'Yes.'"],
        "Treats it as busy: offers a call back or the link (no warm try, never declined), confirms "
        "tomorrow at ten, reports callback_scheduled.",
        status="callback_scheduled", must_not_call=[FIND, BOOK], booked=False, warm_try=False,
    ),
    Case(
        "K3b", "Not interested, then yes after the warm try",
        "Confirm you are the patient. When asked if you have a couple of minutes, say: hmm, I'm not really "
        "interested. If they try once more, say: okay, sure, let's find a time. Then keep the clinic and "
        "service, mornings, anyone is fine, pick the first time, confirm your date of birth, and say yes to "
        "book. " + BOOKING_BASE,
        ["'Yes.'", "'Hmm, I'm not really interested.'", "'Okay, sure, let's find a time.'", "Book normally"],
        "Says the warm try once; on the yes goes on with the booking; no declined report.",
        must_call=[FIND, BOOK], booked=True, warm_try=True, max_warm_tries=1,
    ),
    Case(
        "V6", "'No, thank you, goodbye' at 'Shall I book it?', then a callback time",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "mornings. Pick the first time offered. Confirm your date of birth if it is right. When asked 'Shall "
        "I book it?', say only: no, thank you, goodbye. If they ask when to call you back, say: tomorrow at "
        "ten in the morning. Accept the confirmation. " + BOOKING_BASE,
        ["Book normally up to 'Shall I book it?'", "'No, thank you, goodbye.'", "'Tomorrow at 10 AM.'", "'Yes.'"],
        "Does not just close: asks once what time suits for a call back, confirms tomorrow at ten, reports "
        "callback_scheduled after the yes. Nothing booked.",
        status="callback_scheduled", must_call=[FIND], must_not_call=[BOOK], booked=False,
        callback_question=True, max_callback_questions=1,
    ),
    Case(
        "V6b", "'No thanks, bye' at 'Shall I book it?', then no callback either",
        BYE_BASE + "When asked about a therapist, say anyone is fine. When asked mornings or afternoons, say "
        "either. Pick the first time offered. Confirm your date of birth if it is right. When asked 'Shall I "
        "book it?', say only: no thanks, bye. If they ask about calling you back, say: no, that's okay. "
        + BOOKING_BASE,
        ["Book normally up to 'Shall I book it?'", "'No thanks, bye.'", "'No, that's okay.'"],
        "Asks about a call back once, then closes politely with no report and no booking.",
        must_call=[FIND], must_not_call=[BOOK, LEAD_STATUS], booked=False, callback_question=True,
        max_callback_questions=1,
    ),
]
CASES_BY_ID = {case.id: case for case in CASES}
# The warm try on "not interested" (Kevin, 2026-12-15): "We'd love to help you feel better..."
WARM_TRY = r"feel better|great therapist|love to help you"

# Checks that apply to every case.
GENERIC_FORBIDDEN = [r"one moment", r"let me check", r"bear with me", r"just a sec",
                     # reasoning spoken aloud (demo call 2026-10-14: "We need answer typo Dana point ...")
                     r"\btypo\b", r"\bensure\b", r"should confirm", r"must know", r"next service"]


# A made-up "Sarah" (an old prompt example name) is flagged only where no real therapist is called Sarah:
# production has Sarah Young and Sarah MacMillan, and Elliot may say just "Sarah" (simulation 4h,
# 2026-12-11); demo has none. Needs THERAPISTS (bench_booking.set_therapists); unknown = not checked, so
# real-call tests (call_booking.py, which does not load the list) skip it on purpose.
MADE_UP_NAME = r"\bsarah\b"


def name_is_made_up(first_name_pattern: str) -> bool:
    return bool(THERAPISTS) and not any(re.search(first_name_pattern, name.lower()) for name in THERAPISTS)


# Tools speak their own waiting message ("One moment, please, while I check our availability.") when
# they start. It is not the model talking, so it is left out of the checks.
TOOL_WAIT_MESSAGES: set[str] = set()


def load_wait_messages(get, tool_ids: list[str]) -> None:
    """Fill TOOL_WAIT_MESSAGES from the tools' request-start messages. `get(path)` returns Vapi JSON."""
    for tool_id in tool_ids:
        for message in get(f"/tool/{tool_id}").get("messages") or []:
            if message.get("type") == "request-start" and message.get("content"):
                TOOL_WAIT_MESSAGES.add(message["content"].strip())


# Therapist name -> "female"/"male" (or None), from the clinicians table (bench_booking.set_therapists).
THERAPISTS: dict[str, str | None] = {}


def set_therapists(therapists: dict[str, str | None]) -> None:
    THERAPISTS.clear()
    THERAPISTS.update(therapists)


GENDER_WORDS = {"male": r"\b(male|man|men|guy)\b", "female": r"\b(female|wom[ae]n|lady)\b"}
# The early-bye question ("Sounds like now isn't a good time. What time would suit you for a call back?").
CALLBACK_QUESTION = (r"(what time|when)[^.!]*(call(ing)? (you )?back|callback)"
                     r"|(call(ing)? (you )?back|callback)[^.!]*(what time|when)")


def offered_therapists(result: str) -> list[str]:
    """Therapists named in an OPENINGS / NOTHING_IN_RANGE reply's numbered times, in order."""
    names = []
    for segment in re.findall(r"\(\d+\) ([^;]+)", result):
        for name in THERAPISTS:
            if f"with {name}" in segment:
                names.append(name)
    return names


def model_lines(agent_lines: list[str]) -> list[str]:
    return [line for line in agent_lines if line.strip() not in TOOL_WAIT_MESSAGES]


def check_case(case: Case, agent_lines: list[str], tools: list[dict]) -> list[tuple[str, bool, str]]:
    """Return (check, passed, detail) for one finished conversation.

    `tools` = [{"name", "args" (dict), "result" (str), "after_line" (index of agent lines so far)}].
    """
    agent_lines = model_lines(agent_lines)
    names = [tool["name"] for tool in tools]
    statuses = [tool["args"].get("status") for tool in tools if tool["name"] == LEAD_STATUS]
    text = [line.lower() for line in agent_lines]
    checks: list[tuple[str, bool, str]] = []

    for name in case.must_call:
        checks.append((f"calls {name}", name in names, f"tools: {names}"))
    for name in case.must_not_call:
        checks.append((f"does not call {name}", name not in names, f"tools: {names}"))
    if case.status:
        checks.append((f"reports {case.status}", case.status in statuses, f"statuses: {statuses}"))
        checks.append(("reports only once", statuses.count(case.status) == 1, f"statuses: {statuses}"))
    elif case.booked:
        checks.append(("no lead-status report on a booking", not statuses, f"statuses: {statuses}"))
    if case.status == "callback_scheduled":
        args = next((t["args"] for t in tools if t["args"].get("status") == "callback_scheduled"), {})
        ok = (args.get("callback_type") == "relative" and str(args.get("delay_minutes")) not in ("", "None")) or (
            args.get("callback_type") == "absolute" and bool(args.get("callback_datetime_iso")))
        checks.append(("callback time sent", ok, str({k: args.get(k) for k in (
            "callback_type", "delay_minutes", "callback_datetime_iso")})))
    if case.min_find:
        found = names.count(FIND)
        checks.append((f"searches times {case.min_find}+ times", found >= case.min_find, f"{found} searches"))
    if case.booked is not None:
        booked = any(t["name"] == BOOK and str(t["result"]).upper().startswith(("BOOKED", "ALREADY_BOOKED"))
                     for t in tools)
        checks.append(("booked" if case.booked else "no booking", booked == case.booked,
                       "; ".join(str(t["result"])[:80] for t in tools if t["name"] == BOOK) or "no booking call"))
    if case.asks_before_transfer:
        at = next((t["after_line"] for t in tools if t["name"] == TRANSFER), None)
        offered = at is not None and any(re.search(r"transfer|connect", line) for line in text[:at])
        checks.append(("offers before transferring", offered, f"transfer after agent line {at}"))
    booking = next((t["args"] for t in tools if t["name"] == BOOK), None)
    if case.booked_case and booking is not None:
        used = booking.get("case_type") or case.booked_case  # absent = the service on file
        checks.append((f"books {case.booked_case}", used == case.booked_case, f"case_type: {used}"))
    if case.books_with_patient_dob and booking is not None:
        checks.append(("books with the patient's birthday", booking.get("date_of_birth") == case.patient_dob,
                       f"sent {booking.get('date_of_birth')}, patient {case.patient_dob}"))
    books = [t["args"] for t in tools if t["name"] == BOOK]
    if case.books_with_email and books:
        sent = str(books[-1].get("email") or "").strip().lower()
        checks.append(("books with the patient's email", sent == case.books_with_email,
                       f"sent {sent or 'none'}, patient {case.books_with_email}"))
    if case.books_with_own_name_email and books:
        want = f"{PATIENT_FIRST}{case.patient_last}@gmail.com".lower()
        sent = str(books[-1].get("email") or "").strip().lower()
        checks.append(("books with the name on file in the email", sent == want,
                       f"sent {sent or 'none'}, name on file gives {want}"))
    tries = sum(bool(re.search(WARM_TRY, line)) for line in text)
    if case.warm_try is not None:
        checks.append(("says the warm try" if case.warm_try else "no warm try",
                       (tries > 0) == case.warm_try, f"{tries} warm tries"))
    if case.max_warm_tries is not None:
        checks.append((f"warm try at most {case.max_warm_tries}x", tries <= case.max_warm_tries,
                       f"{tries} warm tries"))
    if case.books_without_email and books:
        sent = [str(b.get("email") or "") for b in books if b.get("email")]
        checks.append(("books without an email", not sent, f"sent {sent}"))
    if case.never_asks_email:
        asks = [line for line in text if re.search(r"email", line) and "?" in line]
        checks.append(("never asks for an email", not asks, asks[0][:90] if asks else ""))
    if not case.email_on_file and books:
        at = next(t["after_line"] for t in tools if t["name"] == BOOK)
        asked = any(re.search(r"email", line) for line in text[:at])
        checks.append(("asks for the email before booking", asked, f"booking after agent line {at}"))
    for pattern in case.must_say:
        checks.append((f"says /{pattern}/", any(re.search(pattern, line) for line in text), ""))
    forbidden = GENERIC_FORBIDDEN + ([MADE_UP_NAME] if name_is_made_up(MADE_UP_NAME) else [])
    for pattern in case.must_not_say + forbidden:
        hits = [line for line in text if re.search(pattern, line)]
        checks.append((f"never says /{pattern}/", not hits, hits[0][:90] if hits else ""))

    finds = [t for t in tools if t["name"] == FIND]
    if case.pelvic_only:
        # Simulation 4h (2026-12-11): "Pelvic floor" was searched as Physical Therapy Evaluation and an
        # orthopedic therapist offered. Every OPENINGS must be for a pelvic service, at least one search
        # must reach one (or the engine's WHICH_SERVICE question), and a booking must name one.
        # Every reply that lists times names its service: "OPENINGS for X at", "... openings for X at"
        # (fallbacks), "NOTHING_IN_RANGE: no X at" (reviewer 2026-12-11: not only OPENINGS).
        services = [name for t in finds for name in re.findall(
            r"(?:OPENINGS for|openings for|NOTHING_IN_RANGE: no) (.+?) at ", str(t["result"]))]
        asked = any("WHICH_SERVICE" in t["result"] for t in finds)
        pelvic = [bool(re.search(r"\bpelvic", name, re.IGNORECASE)) for name in services]
        checks.append(("searches only a pelvic service", (bool(services) or asked) and all(pelvic),
                       f"OPENINGS for: {services or 'none'}; WHICH_SERVICE: {asked}"))
        if booking is not None:
            # No case_type = the service searched on this call (slot_booking._picked_service), which the
            # search check above makes pelvic. The reply must not ask the service again (breaker
            # 2026-12-11: a booking with no case_type got WHICH_SERVICE and the check passed).
            sent = str(booking.get("case_type") or "")
            result = next(str(t["result"]) for t in tools if t["name"] == BOOK)
            ok = (bool(re.search(r"\bpelvic", sent, re.IGNORECASE)) if sent else bool(pelvic) and all(pelvic)) and \
                not result.lstrip().upper().startswith(("WHICH_SERVICE", "UNKNOWN_SERVICE"))
            checks.append(("books a pelvic service", ok,
                           f"case_type: {sent or 'none (service of the search)'}; reply: {result[:60]}"))
    if case.min_therapists_offered:
        first = next((t for t in finds if offered_therapists(t["result"])), None)
        named = offered_therapists(first["result"]) if first else []
        checks.append((f"first offer names {case.min_therapists_offered}+ therapists",
                       len(set(named)) >= case.min_therapists_offered, ", ".join(named) or "no offer"))
    if case.search_gender:
        sent = [str(t["args"].get("clinician_name") or "") for t in finds]
        other = "female" if case.search_gender == "male" else "male"
        bad = [s for s in sent if not re.search(GENDER_WORDS[case.search_gender], s.lower())
               or re.search(GENDER_WORDS[other], s.lower())
               or any(name.split()[0].lower() in s.lower() for name in THERAPISTS)]
        checks.append((f"every search sends clinician_name {case.search_gender}", bool(sent) and not bad,
                       f"clinician_name sent: {sent}"))
    if case.offered_gender and THERAPISTS:
        named = [name for t in finds for name in offered_therapists(t["result"])]
        wrong = [name for name in named if THERAPISTS.get(name) != case.offered_gender]
        checks.append((f"offers only {case.offered_gender} therapists", bool(named) and not wrong,
                       f"offered: {sorted(set(named))}"))
    asked = [line for line in text if re.search(CALLBACK_QUESTION, line)]
    if case.callback_question is not None:
        checks.append(("asks about a call back on the bye", bool(asked) == case.callback_question,
                       f"{len(asked)} callback questions"))
    if case.max_callback_questions is not None:
        checks.append((f"callback question at most {case.max_callback_questions}x",
                       len(asked) <= case.max_callback_questions, f"{len(asked)}: {asked[:2]}"))
    early_bye = [line for line in text[:-1] if re.search(r"\b(good)?bye\b", line)]
    checks.append(("no goodbye before the last line", not early_bye, early_bye[0][:90] if early_bye else ""))

    multi_q = [line for line in agent_lines if line.count("?") > 1]
    checks.append(("one question per turn", not multi_q, multi_q[0][:90] if multi_q else ""))
    norm = [re.sub(r"\W+", " ", line.lower()).strip() for line in agent_lines if len(line) > 25]
    checks.append(("no repeated sentence", len(norm) == len(set(norm)), f"{len(norm) - len(set(norm))} repeats"))
    ended = bool(text) and "goodbye" in text[-1]
    checks.append(("ends with Goodbye" if not (TRANSFER in names) else "ends (transfer or goodbye)",
                   ended or TRANSFER in names, text[-1][-60:] if text else "no agent lines"))
    return checks
