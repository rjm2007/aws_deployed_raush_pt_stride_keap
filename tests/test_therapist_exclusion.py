"""Two gaps the breaker found in Elliot by text (2026-11-29), and the strict rule after the review.

(a) "Not Alan": read word by word the name matched the very therapist ruled out (resolve_therapist /
    closest_therapist and the SMS surname retry searched Alan). Fix round (reviewer + breaker): an
    exclusion exists only when the whole value is "not <X>" (or "anyone but / except <X>") and <X>
    is exactly one therapist at this clinic or a gender word; every other value takes the path it
    took before (no voice change for what voice sends today).
(b) A therapist with no gender set is never counted as either, so "No clinic has a female
    therapist" could be wrong: the reply then says "lists" and the missing gender is logged.

No database: the directory is the demo's data built by hand (test_therapist_elsewhere)."""

import contextlib
import json
import logging

import pytest
from test_therapist_elsewhere import (
    ALAN,
    DANIEL,
    LAGUNA,
    MISSION,
    NAMES,
    PELVIC_FEMALE,
    PT,
    THAO,
    Conn,
    clinician,
    context,
    directory,
    row,
)

from rpt_agent.config import get_settings
from rpt_agent.observability import WorkflowTrace
from rpt_agent.services import slot_booking, sms_agent_tools
from rpt_agent.services.clinic_directory import build_directory


def names(pool):
    return [c["display_name"] for c in pool]


def search(name, ctx=None, conn=None):
    return slot_booking._search(ctx or context(), get_settings(), when="earliest",
                                specific_date=None, month=None, clinician_name=name,
                                conn=conn if conn is not None else Conn(row()))


def only_alan():
    ctx = context()
    ctx.clinicians = [clinician(ALAN)]
    return ctx


# --- (a) strict: only "not <one therapist here>" or "not <gender>" --------------------------------

@pytest.mark.parametrize("spoken", ["not Alan", "Not Alan", "  NOT   alan  ", "not Alan Rome",
                                    "anyone but Alan", "Anyone except Alan Rome", "not Dr. Rome"])
def test_not_one_therapist_here_searches_everyone_else(spoken):
    assert names(search(spoken).pool) == ["Daniel Blank", "Thao Nguyen"]


# The values voice (and a loose model) can send: exactly the result from before the change, checked
# against HEAD 65b5926 on 2026-11-29 (Dana Point, Physical Therapy).
BEFORE = {
    "No preference": None, "not sure": None, "no thanks": None, "None": None, "anyone": None,
    "Noah": None, "Dr. Nguyen": ["Thao Nguyen"], "Daniel or Alan": None,
    "Alan but mornings only": None, "Thao or no one": None, "not Alan Rome but Thao": None,
    "not Alan, not Thursday": None, "not Alen": None, "no Alan": None, "someone other than Daniel": None,
    "Thao not Alan": None, "Thao instead of Alan": None, "not the guy from last time": None,
    "Alan": ["Alan Rome"], "female": None,
}


@pytest.mark.parametrize("spoken,pool", BEFORE.items())
def test_every_other_value_gives_the_result_from_before(spoken, pool):
    found = search(spoken)
    if pool is None:
        # NO_SUCH_THERAPIST / NO_THERAPIST_OF_GENDER as before, never a search of everyone.
        assert isinstance(found, str), names(found.pool)
        assert found.startswith(("NO_SUCH_THERAPIST", "NO_THERAPIST_OF_GENDER"))
        assert "anyone but" not in found
    else:
        assert names(found.pool) == pool
    assert slot_booking.excluded_therapist(context().clinicians, spoken) is None
    assert slot_booking.excluded_gender(spoken) is None


def test_a_misspelt_name_after_not_never_searches_everyone():
    reply = search("not Alen")
    assert reply.startswith("NO_SUCH_THERAPIST: no therapist named not Alen")
    assert sms_agent_tools.surname_retry(context(), "not Alen", reply) is None
    assert sms_agent_tools.closest_therapist(context(), "not Alen") == "not Alen"


def test_a_therapist_at_another_clinic_is_no_exclusion_here():
    # Alan is not at Laguna Niguel: "not Alan" there is the old NO_SUCH_THERAPIST path.
    laguna = context(LAGUNA, PELVIC_FEMALE)
    assert slot_booking.excluded_therapist(laguna.clinicians, "not Alan") is None
    assert isinstance(search("not Alan", laguna), str)


@pytest.mark.parametrize("spoken,clinic,pool", [
    ("not female", LAGUNA, ["Marcus Hill"]), ("anyone except a man", LAGUNA, ["Priya Desai"]),
    ("not a woman", LAGUNA, ["Marcus Hill"]), ("not male", None, None),
])
def test_a_ruled_out_gender_is_the_other_gender(spoken, clinic, pool):
    ctx = context(LAGUNA, PELVIC_FEMALE) if clinic else context()
    found = search(spoken, ctx)
    if pool is None:
        # Dana Point has only men: "not male" = a female therapist = the no-gender reply.
        assert found.startswith("NO_THERAPIST_OF_GENDER: no female therapist sees")
        assert "No clinic has a female therapist" in found
    else:
        assert names(found.pool) == pool
        assert slot_booking.gender_request(ctx.clinicians, spoken) == (
            "male" if pool == ["Marcus Hill"] else "female")


def test_ruling_out_the_only_therapist_names_where_others_are():
    reply = search("not Alan", only_alan())
    assert reply.startswith("NO_OTHER_THERAPIST: Alan Rome is the only therapist who sees "
                            "Physical Therapy Evaluation patients at Dana Point. Never search for "
                            "Alan Rome.")
    assert "Others see Physical Therapy Evaluation at: Mission Viejo (Daniel Blank and Thao Nguyen)" \
        in reply
    alone = row()
    alone["pairs"] = [p for p in alone["pairs"]
                      if p["service_id"] != PT or p["therapist_id"] == ALAN]
    reply = search("not Alan", only_alan(), Conn(alone))
    assert "No other clinic has another therapist for Physical Therapy Evaluation" in reply


def test_sms_resolve_and_closest_never_pick_the_therapist_ruled_out():
    """The breaker's case: closest_therapist("not Alan") returned Alan Rome."""
    for spoken in ("not Alan", "anyone but Alan", "no Alan", "someone other than Daniel",
                   "Anyone but Alan, mornings"):
        assert sms_agent_tools.closest_therapist(context(), spoken) in (spoken,)
        reply = slot_booking.no_such_therapist_message(context(), spoken, directory())
        assert sms_agent_tools.surname_retry(context(), spoken, reply) is None
    with pytest.raises(ValueError, match="NO_OTHER_THERAPIST"):
        sms_agent_tools.resolve_therapist(only_alan(), "not Alan", Conn(row()))
    assert sms_agent_tools.resolve_therapist(context(), "not Alan") == "not Alan"
    wrong = slot_booking.no_such_therapist_message(context(), "Alan Brooks", directory())
    assert sms_agent_tools.surname_retry(context(), "Alan Brooks", wrong) == "Alan Rome"


def test_the_card_check_takes_not_alan_as_any_card_but_alans():
    assert not sms_agent_tools.same_therapist("Alan Rome", "not Alan")
    assert sms_agent_tools.same_therapist("Thao Nguyen", "not Alan")
    assert not sms_agent_tools.same_therapist("Alan Rome", "no Alan")
    assert sms_agent_tools.same_therapist("Alan Rome", "Alan Brooks")


def test_the_openings_reply_says_who_was_ruled_out():
    assert slot_booking.spoken_therapist(context().clinicians, "not Alan") == \
        "anyone but Alan Rome"
    assert slot_booking.spoken_therapist(context(LAGUNA, PELVIC_FEMALE).clinicians,
                                         "not female") == "a male therapist"


def test_no_openings_with_an_exclusion_never_says_search_without_a_therapist():
    """Reviewer #1 / breaker #7: it said "Daniel Blank has no openings ... search again without a
    therapist name", which offers Alan."""
    ctx = context()
    pool = slot_booking.match_clinicians(ctx.clinicians, "not Alan")
    reply = slot_booking._no_openings(ctx, pool, "not Alan", days=14)
    assert reply.startswith("NO_OPENINGS_FOR_THERAPIST: No one but Alan Rome has Physical "
                            "Therapy Evaluation openings at Dana Point in the next 14 days.")
    assert "Never search without a therapist" in reply and "Daniel Blank" not in reply
    # A named therapist and a gender: as before.
    assert "Thao Nguyen has no openings" in slot_booking._no_openings(
        ctx, [clinician(THAO)], "Thao", days=14)


class _SlotsSpy:
    def __init__(self, monkeypatch):
        self.ids = []
        monkeypatch.setattr(slot_booking, "transaction", lambda: contextlib.nullcontext(None))
        monkeypatch.setattr(slot_booking, "search_slots", self.search)

    def search(self, conn, context, *, start, end, clinician_ids, **_):
        self.ids.append(list(clinician_ids))
        return []


def test_other_times_after_not_available_keep_the_exclusion(monkeypatch):
    """Reviewer #2 / breaker #1: after NOT_AVAILABLE, "not Alan" got Alan's times."""
    spy = _SlotsSpy(monkeypatch)
    ctx = context()
    day = ctx.now_local.date()
    slot_booking.alternatives(WorkflowTrace("t", "test"), ctx, None, day, "not Alan")
    assert spy.ids and all(ALAN not in ids and set(ids) == {DANIEL, THAO} for ids in spy.ids)
    spy.ids.clear()
    reply = slot_booking.alternatives(WorkflowTrace("t", "test"), only_alan(), None, day,
                                      "not Alan")
    assert spy.ids == [] and "anyone but Alan Rome" in reply
    # A named therapist: any therapist, as before.
    slot_booking.alternatives(WorkflowTrace("t", "test"), ctx, None, day, "Thao")
    assert set(spy.ids[0]) == {ALAN, DANIEL, THAO}


# --- (b) a therapist with no gender set ------------------------------------------------------------

def test_all_genders_set_keeps_the_plain_no_clinic_reply():
    reply = slot_booking.no_gender_message(context(), "female", directory())
    assert "No clinic has a female therapist for Physical Therapy Evaluation" in reply
    assert "listed" not in reply


def test_a_therapist_with_no_gender_makes_the_reply_say_lists(caplog):
    data = row()
    for pair in data["pairs"]:
        if pair["therapist_id"] == THAO:
            pair["gender"] = None
    ctx = context()
    ctx.clinicians = [clinician(ALAN), clinician(DANIEL),
                      {**clinician(THAO), "gender": None}]
    with caplog.at_level(logging.WARNING, logger=slot_booking.logger.name):
        reply = slot_booking.no_gender_message(ctx, "female", build_directory(1, data))
    assert reply.startswith("NO_THERAPIST_OF_GENDER: no female therapist is listed for Physical "
                            "Therapy Evaluation patients at Dana Point.")
    assert "No clinic lists a female therapist for Physical Therapy Evaluation" in reply
    assert "No clinic has" not in reply
    assert [r.getMessage() for r in caplog.records] == ["therapist_gender_missing"]
    # Staff names only in the reply, never in the log.
    assert NAMES[THAO] not in caplog.text


def test_a_therapist_with_no_gender_at_another_clinic_counts_too():
    data = row((MISSION, PT, 16))
    for pair in data["pairs"]:
        if pair["therapist_id"] == 16:
            pair["gender"] = None
    reply = slot_booking.no_gender_message(context(), "female", build_directory(1, data))
    assert "No clinic lists a female therapist" in reply


def test_the_search_path_uses_the_same_wording():
    data = row((MISSION, PT, 16))
    for pair in data["pairs"]:
        if pair["therapist_id"] == 16:
            pair["gender"] = None
    reply = search("female", conn=Conn(data))
    assert reply.startswith("NO_THERAPIST_OF_GENDER") and "No clinic lists" in reply


# --- the SMS prompt follows the voice agent's therapist rules (owner, 2026-11-29) ------------------

def test_sms_prompt_and_tools_carry_the_therapist_rules():
    """Test chat 2026-11-29: "anyone other than Alan" searched with no therapist and got only Alan's
    times; "None of our offices" was said as "not at Dana Point"; no front desk choice for a
    therapist who doesn't see the service; "Thursday morning" lost mornings on the next search."""
    from rpt_agent.services import sms_agent

    prompt = sms_agent.load_prompt()
    for rule in ('exactly "not [full name]"', "Never add a gender or a second name",
                 '"Alan, or\n   anyone but Alan?"', "None of our offices has a female therapist for",
                 "Never ask the preference again", '"anyone is\n   fine" drops the therapist only',
                 "also one said with a day", "No repeat search (Booking 1d)",
                 "going back to an earlier clinic, day or therapist, is a new search",
                 "Another clinic only when a tool reply names it",
                 "or would you like our front desk?", "NO_OTHER_THERAPIST: \"[Therapist] is the only"):
        assert rule in prompt, rule
    assert "Never run the same search" not in prompt
    tools = {tool["name"]: tool for tool in sms_agent.load_tools()}
    find_times = tools["find_times"]
    assert "NO_OTHER_THERAPIST" in find_times["description"]
    therapist = find_times["parameters"]["properties"]["therapist"]["description"]
    assert '\\"not Alan Rome\\"' in json.dumps(therapist) and "Never add a gender" in therapist
    assert "after 'No one but [therapist]' never search without one" in find_times["description"]
