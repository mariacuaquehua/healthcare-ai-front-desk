"""ADR-038: the booking dialog — identify the caller by their patient
code (ADR-062) or, without it, by name and birth date (ADR-064), offer
two open times up to three rounds, book, and close the call.
Deterministic, multi-turn, state in the call session."""

import logging
import re
import sys
import threading
import uuid
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from scripts import patient_record
from src.app.config import get_settings
from src.app.main import app
from src.booking import scheduling
from src.booking.availability import DemoCalendar, Slot
from src.booking.consent import get_consent_gate
from src.booking.dialog import MAX_LOOKUPS_PER_PHONE, _spoken_times, spoken_number
from src.booking.identity import find_date_of_birth, mask_introduced_names, parse_full_name
from src.booking.interpreter import parse_closing, parse_slot_choice, parse_yes_no
from src.booking.patients import (
    DEMO_PATIENTS,
    BigQueryPatientDirectory,
    InMemoryPatientDirectory,
    demo_directory,
    identity_hash,
    normalize_name,
    split_full_name,
)
from tests.booking_helpers import (
    DEMO_CODE,
    DEMO_PRACTICE,
    book_through_dialog,
    said,
    without_random_ids,
)

client = TestClient(app)

TODAY = date(2026, 12, 16)
TZ = ZoneInfo("America/Los_Angeles")


def _turn(
    text: str, call_id: str, phone: str | None = "+15550001234", practice_id: str = DEMO_PRACTICE
) -> dict:
    payload = {"practice_id": practice_id, "call_id": call_id, **said(text)}
    if phone:
        payload["caller_phone_number"] = phone
    response = client.post("/agents/turn", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _slot(day: int, hour: int) -> Slot:
    return Slot(start=datetime(2026, 12, day, hour, tzinfo=TZ), provider="hygienist")


# --- parsing (raw caller text) ----------------------------------------


@pytest.mark.parametrize(
    ("text", "hidden"),
    [
        ("I'm Ana Lopez and I need a whitening", "I'm [PERSON_NAME] and I need a whitening"),
        ("my name is ana lopez I need help", "my name is [PERSON_NAME] I need help"),
        ("it's for my son Ben Carter", "it's for my son [PERSON_NAME]"),
        ("I'm having pain", "I'm having pain"),
        ("teeth whitening", "teeth whitening"),
    ],
)
def test_a_name_said_without_being_asked_is_hidden(text, hidden):
    """Nobody asks for it, but no model may read it. The rest of the
    turn is kept."""
    assert mask_introduced_names(text) == hidden


def _birth_date_in(text):
    found = find_date_of_birth(text, TODAY)
    return found[0] if found else None


def test_names_are_parsed_from_natural_answers():
    """A full name is read out of a natural spoken answer."""
    assert parse_full_name("My name is Ana Lopez") == ("ana", "lopez")
    assert parse_full_name("Hi, it's ANA LÓPEZ GARCÍA.") == ("ana", "lopez garcia")
    assert parse_full_name("ana lopez") == ("ana", "lopez")
    assert parse_full_name("Ana") is None  # one word is not a full name
    assert parse_full_name("my number is 555 1234") is None
    assert parse_full_name("I would like to know what your hours are today") is None


def test_name_normalization_matches_records_regardless_of_accents_and_case():
    """Accents and capital letters do not stop a name from matching."""
    assert normalize_name("José  O'Neil-Pérez") == "jose o neil perez"
    assert split_full_name("Ana López García") == ("ana", "lopez garcia")
    assert identity_hash("p", "Ana", "López", date(1990, 3, 14)) == identity_hash(
        "p", "ana", "lopez", date(1990, 3, 14)
    )
    assert identity_hash("p", "Ana", "Lopez", date(1990, 3, 14)) != identity_hash(
        "q", "Ana", "Lopez", date(1990, 3, 14)
    )


BIRTH_DATE = date(1990, 3, 14)


@pytest.mark.parametrize(
    "text",
    [
        # Written
        "It's 03/14/1990",
        "3-14-1990",
        "3.14.1990",
        "03 14 1990",
        "3/14/90",
        "1990-03-14",
        "1990/03/14",
        "03141990",
        "3141990",
        "19900314",
        "031490",
        "14/03/1990",  # there is no month 14
        "March 14, 1990",
        "march 14th. 1990",
        "March 14 '90",
        "14 Mar 1990",
        "14-Mar-1990",
        "1990 March 14",
        "the 14th of March, 1990",
        "14 de marzo de 1990",
        # Said
        "March fourteenth, nineteen ninety",
        "March the fourteenth nineteen ninety",
        "the fourteenth of March nineteen ninety",
        "three fourteen nineteen ninety",
        "oh three fourteen ninety",
        "three fourteen ninety",
        "I'm in room 12 and I was born on 3 14 1990",
    ],
)
def test_a_birth_date_is_understood_however_it_is_said(text):
    """Any common written or spoken format gives the same date."""
    assert _birth_date_in(text) == BIRTH_DATE


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("03/04/1990", date(1990, 3, 4)),  # month first when both readings fit
        ("Sept 2 1985", date(1985, 9, 2)),
        ("1/2/05", date(2005, 1, 2)),  # the most recent year that has passed
        ("July fourth twenty oh five", date(2005, 7, 4)),
        ("May third two thousand and five", date(2005, 5, 3)),
        ("May twenty two thousand five", date(2005, 5, 20)),
        ("December thirty first nineteen ninety nine", date(1999, 12, 31)),
        ("March nineteenth ninety", date(1990, 3, 19)),
    ],
)
def test_ambiguous_and_two_digit_birth_dates_follow_fixed_rules(text, expected):
    """Unclear dates are always read the same way."""
    assert _birth_date_in(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "02/30/1990",  # no such day
        "01/01/2030",  # in the future
        "01/01/1850",  # not a living patient
        "March 14",  # no year
        "March nineteen ninety",  # no day
        "555 123 4567",
        "I don't remember",
        "",
    ],
)
def test_a_birth_date_is_never_guessed(text):
    """An impossible or incomplete date is not a birth date."""
    assert _birth_date_in(text) is None


def test_slot_choice_understands_ordinals_days_times_and_declines():
    """The rules read an ordinal, a day, a time or a refusal."""
    tue_9, tue_10 = _slot(22, 9), _slot(22, 10)
    wed_9 = _slot(23, 9)
    assert parse_slot_choice("the first one", [tue_9, tue_10]) == 0
    assert (
        parse_slot_choice("the second one please", [tue_9, tue_10]) == 1
    )  # "one" must not mean the first
    assert parse_slot_choice("2", [tue_9, tue_10]) == 1
    assert parse_slot_choice("10 am works", [tue_9, tue_10]) == 1
    assert parse_slot_choice("Wednesday", [tue_9, wed_9]) == 1
    assert parse_slot_choice("tuesday at 9", [tue_9, wed_9]) == 0
    assert parse_slot_choice("neither of those work", [tue_9, tue_10]) == "decline"
    assert parse_slot_choice("do you have something else?", [tue_9, tue_10]) == "decline"
    assert parse_slot_choice("yes", [tue_9]) == 0
    assert parse_slot_choice("hmm", [tue_9, tue_10]) == "unclear"
    assert parse_slot_choice("9", [tue_9, wed_9]) == "unclear"  # 9:00 on both days


def test_demo_calendar_offers_weekday_slots_from_tomorrow_and_skips_taken_ones():
    """The demo calendar offers free weekday times, from tomorrow on."""
    taken = {("p", "hygienist", datetime(2026, 12, 17, 9, tzinfo=TZ).isoformat())}
    calendar = DemoCalendar(
        is_taken=lambda practice_id, provider, start: (practice_id, provider, start) in taken,
        clock=lambda: datetime(2026, 12, 16, 15, tzinfo=TZ),  # a Wednesday
    )
    slots = calendar.find_open_slots("p", "cleaning", limit=3, exclude=set())
    assert [s.start.hour for s in slots] == [10, 11, 13]  # Thu 9:00 is taken, 12:00 is lunch
    assert all(s.start.date() == date(2026, 12, 17) and s.provider == "hygienist" for s in slots)
    friday_weekend = calendar.find_open_slots("p", "checkup", limit=30, exclude=set())
    assert all(s.start.weekday() < 5 for s in friday_weekend)
    assert friday_weekend[0].provider == "dentist"
    assert calendar.get_open_slot("p", "cleaning", slots[0].slot_id) == slots[0]
    assert (
        calendar.get_open_slot("p", "cleaning", "hygienist|2026-12-17T09:00:00-08:00") is None
    )  # taken


# --- the dialog over /agents/turn -------------------------------------


def test_happy_path_identifies_offers_two_times_and_books(caplog):
    """A known patient is identified, offered two times and booked."""
    with caplog.at_level(logging.INFO):
        responses = book_through_dialog(client, call_id="CA-happy-path-1")

    request, reason, code, choice, final = responses
    assert [r["booking_step"] for r in responses] == [
        "ask_reason",
        "ask_code",
        "offer",
        "confirm",
        "booked",
    ]
    assert all(r["route"] == "booking" and r["booking_path"] == "dialog" for r in responses)
    assert "reason for your visit" in request["response_text"]
    # Rule 1: the keypad, the pound key, and what to say without it.
    assert "patient ID on the keypad, then press pound" in reason["response_text"]
    assert "say \"I don't have it\"" in reason["response_text"]
    assert [r["asks_patient_code"] for r in responses] == [False, True, False, False, False]
    assert code["redacted_text"] == "[PATIENT_CODE]"
    # Rule 3: straight to the times.
    assert "name" not in code["response_text"] and "birth" not in code["response_text"]
    assert "I found your record" in code["response_text"]
    assert "For a cleaning, I have" in code["response_text"]
    assert choice["booking_confirmation_id"] is None
    assert choice["response_text"].startswith("A cleaning on")
    assert choice["response_text"].endswith("Shall I book it?")
    assert final["booking_confirmation_id"] is not None
    assert final["response_text"].startswith("You're booked.")
    # Rule 6: the number, and a question before hanging up.
    number = spoken_number(final["booking_confirmation_id"])
    assert f"Your reservation number is {number}." in final["response_text"]
    assert "repeat the number, or do you need anything else" in final["response_text"]
    # Only the final turn completes; every earlier turn is still
    # "trying to book".
    assert [r["booking_outcome"] for r in responses] == ["not_completed"] * 4 + ["completed"]
    assert not any(r["end_call"] for r in responses)
    # The code is never said back or logged.
    fields = str([getattr(record, "fields", {}) for record in caplog.records])
    for text in (str(responses), caplog.text, fields):
        assert DEMO_CODE not in without_random_ids(text)


@pytest.mark.parametrize(
    ("answer", "booked"),
    [
        ("my molar has been bothering me, it hurts", "tooth pain"),
        ("it's personal", "an appointment"),
    ],
)
def test_a_missing_reason_is_asked_once_and_decides_the_booking(answer, booked):
    """The answer sets the reason; one outside the list is a general
    visit, and nobody is asked twice."""
    responses = book_through_dialog(client, call_id="CA-reason-1", reason=answer)
    assert [r["booking_step"] for r in responses[:2]] == ["ask_reason", "ask_code"]
    assert answer not in responses[1]["response_text"]
    assert booked in responses[3]["response_text"].lower()
    assert responses[4]["booking_step"] == "booked"


def test_a_reason_already_said_is_not_asked():
    """The request names the reason, so the code is asked next."""
    first = _turn("I'd like to book a cleaning", "CA-reason-said-1")
    assert first["booking_step"] == "ask_code"
    assert "reason" not in first["response_text"]


def _offered(call: str) -> dict:
    """Take a call up to the offered times."""
    _turn("I'd like to book a cleaning", call)
    offer = _turn(DEMO_CODE, call)
    assert offer["booking_step"] == "offer"
    return offer


def _nothing_written() -> bool:
    return scheduling.demo_booking_writer()._by_key == {}


def test_only_a_clear_yes_writes_the_appointment():
    """Choosing a time, repeating it or mumbling writes nothing."""
    call = "CA-confirm-unclear-1"
    _offered(call)
    steps = [_turn(text, call)["booking_step"] for text in ("the first one", "the first one")]
    assert steps == ["confirm", "retry_confirm"]
    assert _turn("hmm", call)["booking_step"] == "retry_confirm"
    assert _nothing_written()
    final = _turn("yes", call)
    assert final["booking_step"] == "booked" and final["end_call"] is False


def test_a_no_at_the_confirmation_offers_other_times():
    """A "no" books nothing and leads to times not yet refused."""
    call = "CA-confirm-no-1"
    _offered(call)
    chosen = _turn("the first one", call)["response_text"]
    refused = chosen.split(" on ", 1)[1].split(". Shall")[0]
    offer = _turn("no", call)
    assert offer["booking_step"] == "offer" and refused not in offer["response_text"]
    assert _nothing_written()


@pytest.mark.parametrize("words", ["my face is swelling", "my face is swelling, bye"])
def test_an_emergency_at_the_confirmation_never_hangs_up(words):
    """An emergency wins over the booking and over a goodbye."""
    call = "CA-confirm-emergency-1"
    _offered(call)
    _turn("the first one", call)
    emergency = _turn(words, call)
    assert emergency["route"] == "emergency" and emergency["end_call"] is False
    assert "Goodbye" not in emergency["response_text"]
    assert _nothing_written()


def test_a_goodbye_ends_the_call_and_drops_the_booking():
    """Saying goodbye mid-booking books nothing, and says so."""
    call = "CA-goodbye-1"
    _offered(call)
    _turn("the first one", call)
    bye = _turn("no thanks, that's all, bye", call)
    assert bye["booking_step"] == "goodbye" and bye["end_call"] is True
    assert "haven't booked anything" in bye["response_text"]
    assert _nothing_written()


def test_a_goodbye_outside_a_booking_is_not_a_booking_attempt():
    """A plain goodbye is thanked and does not count as a booking."""
    bye = _turn("that's all, bye", "CA-goodbye-2")
    assert bye["end_call"] is True and bye["booking_outcome"] is None
    assert bye["response_text"].endswith("Thank you for calling. Goodbye.")


def test_an_answered_question_does_not_end_the_call():
    """After a question the call goes on."""
    assert _turn("what are your hours?", "CA-question-1")["end_call"] is False


def test_two_times_on_one_day_say_the_day_once():
    """The caller waits less; two days are both said."""
    nine = Slot(start=datetime(2026, 12, 31, 9), provider="hygienist")
    ten = Slot(start=datetime(2026, 12, 31, 10), provider="hygienist")
    friday = Slot(start=datetime(2027, 1, 1, 9), provider="hygienist")
    assert _spoken_times([nine, ten]) == "Thursday, December 31 at 9:00 AM or 10:00 AM"
    both = "Thursday, December 31 at 9:00 AM or Friday, January 1 at 9:00 AM"
    assert _spoken_times([nine, friday]) == both


def test_the_booked_slot_is_no_longer_offered():
    """Once a time is booked, the next caller is not offered it."""
    first = book_through_dialog(client, call_id="CA-slot-owner-1")
    demo_directory().add(DEMO_PRACTICE, "00000042")
    second = book_through_dialog(client, call_id="CA-slot-next-1", code="00000042")
    first_time = first[2]["response_text"].split("I have ", 1)[1].split(" or ")[0]
    assert first_time not in second[2]["response_text"]
    assert first[4]["booking_confirmation_id"] != second[4]["booking_confirmation_id"]


WHO = "I'm Ana Lopez, born March 14, 1990"


def _start(call: str, phone: str | None = "+15550001234") -> None:
    """Take a call up to the question for the code."""
    assert _turn("I'd like to book a cleaning", call, phone)["booking_step"] == "ask_code"


@pytest.mark.parametrize(
    ("answer", "step"),
    [
        ("I don't have it", "ask_identity"),
        ("I forgot it", "ask_identity"),
        ("I don't remember my number", "ask_identity"),
        ("no", "ask_identity"),
        ("11111111", "code_not_found"),
    ],
)
def test_without_a_valid_code_the_name_and_birth_date_are_asked(answer, step):
    """Rule 4: both cases lead to the same question, and then to the
    times."""
    call = "CA-no-code-1"
    _start(call)
    asked = _turn(answer, call)
    assert asked["booking_step"] == step and asked["asks_identity"]
    assert "your full name and your date of birth" in asked["response_text"]
    found = _turn("Ana Lopez, March 14, 1990", call)
    assert found["booking_step"] == "offer" and "found your record" in found["response_text"]


def test_whoever_gives_only_one_of_the_two_is_asked_for_the_other():
    """In either order, and nothing already said is asked again."""
    _start("CA-halves-1")
    _turn("I don't have it", "CA-halves-1")
    named = _turn("my name is Ana Lopez", "CA-halves-1")
    assert named["booking_step"] == "ask_birth_date" and "name" not in named["response_text"]
    assert _turn("March fourteenth nineteen ninety", "CA-halves-1")["booking_step"] == "offer"

    _start("CA-halves-2")
    _turn("I don't have it", "CA-halves-2")
    assert _turn("March 14, 1990", "CA-halves-2")["booking_step"] == "ask_name"
    assert _turn("Ana Lopez", "CA-halves-2")["booking_step"] == "offer"


def test_name_and_birth_date_said_instead_of_the_code_are_used():
    """Nobody is asked twice for what they just said."""
    _start("CA-instead-1")
    assert _turn(f"I don't have it, {WHO}", "CA-instead-1")["booking_step"] == "offer"


def test_an_unknown_name_is_asked_once_more_then_staff():
    """After two searches a person takes over; nothing is booked."""
    call = "CA-not-a-patient"
    _start(call)
    _turn("I don't have it", call)
    results = [_turn("Test Caller, January 2, 1980", call) for _ in range(2)]
    steps = [result["booking_step"] for result in results]
    assert steps == ["not_found_retry", "handoff_not_found"]
    assert _nothing_written()
    # The dialog is over: the next turn is a fresh conversation.
    assert _turn("what are your hours?", call)["route"] == "faq"


def test_the_code_still_works_while_the_name_is_asked():
    """Someone who mistyped it, or found it, can enter it again. The
    third wrong code goes to a person."""
    _start("CA-typo-1")
    short = _turn("4071826", "CA-typo-1")
    assert short["booking_step"] == "retry_code" and "8 digits" in short["response_text"]
    assert _turn("40718264", "CA-typo-1")["booking_step"] == "code_not_found"
    assert _turn(DEMO_CODE, "CA-typo-1")["booking_step"] == "offer"

    _start("CA-typo-2")
    steps = [_turn(c, "CA-typo-2")["booking_step"] for c in ("11111111", "22222222", "33333333")]
    assert steps == ["code_not_found", "code_not_found", "handoff_not_found"]


def test_patients_cannot_be_guessed_over_many_calls(caplog):
    """The phone has a daily limit, by code and by name together. Past
    it, even a right answer is not checked; other phones still work."""
    phone = "+15550009911"
    for i in range(MAX_LOOKUPS_PER_PHONE // 2):
        _start(f"CA-guessing-{i}", phone)
        _turn("11111111", f"CA-guessing-{i}", phone)
        _turn("Test Caller, January 2, 1980", f"CA-guessing-{i}", phone)
    for call, answer in (("CA-guessing-code", DEMO_CODE), ("CA-guessing-name", WHO)):
        _start(call, phone)
        assert _turn(answer, call, phone)["booking_step"] == "handoff_too_many_lookups"
    assert phone not in caplog.text
    _start("CA-guessing-other")
    assert _turn(DEMO_CODE, "CA-guessing-other")["booking_step"] == "offer"


def test_a_new_patient_goes_to_staff():
    """They have no record to look for."""
    _start("CA-new-1")
    assert _turn("I'm a new patient", "CA-new-1")["booking_step"] == "handoff_new_patient"


def test_in_a_call_a_code_said_aloud_is_not_accepted_but_is_hidden():
    """On the phone, only the keypad counts."""
    call = "CA-said-aloud-1"
    _turn("I'd like to book a cleaning", call)
    for spoken in ("it's 4071 8263", "four oh seven one eight two six three"):
        result = _turn(spoken, call)
        assert result["booking_step"] == "retry_code" and "keypad" in result["response_text"]
        assert result["redacted_text"].endswith("[PATIENT_CODE]")
        assert "8263" not in result["redacted_text"]


def _text(message: str) -> dict:
    """One message of a text conversation."""
    payload = {"practice_id": DEMO_PRACTICE, "caller_text": message, "channel": "sms"}
    return client.post("/agents/turn", json=payload | {"call_id": "sms-code-1"}).json()


def test_in_a_text_conversation_the_code_is_typed_and_hidden():
    """A chat has no keypad: the code is read from the message, and a
    model sees only its placeholder."""
    asked = _text("I'd like to book a cleaning")
    assert "reply with your 8-digit" in asked["response_text"]
    found = _text("sure, 4071 8263")
    assert found["booking_step"] == "offer"
    assert found["redacted_text"] == "sure, [PATIENT_CODE]"


def test_a_code_in_the_first_message_is_not_asked_again():
    """Reason and code together lead straight to the times."""
    assert _text("a cleaning appointment, my code is 40718263")["booking_step"] == "offer"


def test_inactive_patient_is_handed_to_staff():
    """An inactive patient record goes to staff instead of being
    booked."""
    responses = book_through_dialog(client, call_id="CA-inactive-1", code="59302817")
    assert responses[2]["booking_step"] == "handoff_ineligible"
    assert responses[2]["booking_confirmation_id"] is None


def test_ambiguous_match_is_handed_to_staff():
    """Two records with the same code go to staff, never a guess."""
    demo_directory().add(DEMO_PRACTICE, DEMO_CODE)
    responses = book_through_dialog(client, call_id="CA-ambiguous-1")
    assert responses[2]["booking_step"] == "handoff_ambiguous"


def _decline_three_offers(call: str) -> dict:
    """Refuse every time; returns the reply to the third no."""
    offers = [_offered(call)["response_text"]]
    offers += [_turn(no, call)["response_text"] for no in ("neither works", "no, something else")]
    times = [offer.split("I have ", 1)[1].split(". Which")[0] for offer in offers]
    assert len(set(times)) == 3  # two new times in each round
    return _turn("none of those", call)


@pytest.mark.parametrize(
    ("answer", "step", "ends"),
    [
        ("yes please", "handoff_requested", False),
        ("no, that's okay", "goodbye", True),
        ("no thanks, bye", "goodbye", True),
        ("I want to talk to a person", "caller_exit", False),
    ],
)
def test_after_three_rounds_the_front_desk_is_offered(answer, step, ends):
    """Rule 5: a yes goes to a person; a no ends the call."""
    call = "CA-declines-1"
    offered = _decline_three_offers(call)
    assert offered["booking_step"] == "offer_transfer" and offered["end_call"] is False
    assert offered["response_text"].endswith("transfer you to the front desk?")
    final = _turn(answer, call)
    assert final["booking_step"] == step and final["end_call"] is ends
    assert _nothing_written()


def test_an_unclear_answer_to_the_transfer_is_asked_again_then_staff():
    """In doubt, a person takes over."""
    _decline_three_offers("CA-declines-2")
    steps = [_turn("hmm", "CA-declines-2")["booking_step"] for _ in range(3)]
    assert steps == ["retry_transfer", "retry_transfer", "handoff_unclear"]


def _booked(call: str) -> dict:
    return book_through_dialog(client, call_id=call)[-1]


@pytest.mark.parametrize(
    "done", ["no, thank you", "no", "That's all, thanks!", "nothing else, bye"]
)
def test_the_call_ends_only_when_the_caller_needs_nothing_else(done):
    """Rule 6: repeat the number, answer a question, ask again, and then
    say goodbye. None of it counts as another booking attempt."""
    call = "CA-closing-1"
    number = spoken_number(_booked(call)["booking_confirmation_id"])
    repeated = _turn("can you repeat it?", call)
    assert repeated["booking_step"] == "repeat_number" and number in repeated["response_text"]
    question = _turn("what are your hours?", call)
    assert question["route"] == "faq" and question["booking_step"] == "faq_detour"
    assert question["response_text"].endswith("Do you need anything else?")
    final = _turn(done, call)
    assert final["booking_step"] == "goodbye" and final["end_call"] is True
    assert final["response_text"].endswith("Thank you for calling. Goodbye.")
    assert "haven't booked" not in final["response_text"]
    later = (repeated, question, final)
    assert [turn["booking_outcome"] for turn in later] == [None] * 3
    assert not repeated["end_call"] and not question["end_call"]


def test_another_booking_after_the_first_identifies_the_caller_again():
    """It may be for someone else."""
    _booked("CA-closing-2")
    assert _turn("I'd like to book a filling", "CA-closing-2")["booking_step"] == "ask_code"


def test_a_change_after_the_booking_goes_to_staff():
    """ "No" with something else in it never hangs up."""
    _booked("CA-closing-3")
    result = _turn("no, I need to cancel my other appointment", "CA-closing-3")
    assert result["booking_step"] == "handoff_cancel" and result["end_call"] is False


@pytest.mark.parametrize("stage", ["ask_identity", "offer_transfer", "wrap_up"])
def test_an_emergency_wins_at_the_new_steps(stage):
    """No question of the booking comes before an emergency."""
    call = f"CA-emergency-{stage}"
    if stage == "ask_identity":
        _start(call)
        _turn("I don't have it", call)
    elif stage == "offer_transfer":
        _decline_three_offers(call)
    else:
        _booked(call)
    emergency = _turn("no, my face is swelling", call)
    assert emergency["route"] == "emergency" and emergency["end_call"] is False


@pytest.mark.parametrize(
    ("text", "meaning"),
    [
        ("No.", "finished"),
        ("I'm good, thank you so much", "finished"),
        ("yes", "repeat"),
        ("No, say it again please", "repeat"),
        ("what was my number?", "repeat"),
        ("no, but do you take Delta?", "unclear"),
        ("no, my tooth hurts", "unclear"),
        ("hmm", "unclear"),
    ],
)
def test_the_answer_to_anything_else_is_read_with_care(text, meaning):
    """Only an answer with nothing more in it ends the call."""
    assert parse_closing(text) == meaning


def test_yes_and_no_to_a_plain_question():
    """Anything else is asked again."""
    assert parse_yes_no("yes, please") is True
    assert parse_yes_no("no thanks") is parse_yes_no("I don't think so") is False
    assert parse_yes_no("maybe") is None
    assert spoken_number("conf-000012") == "0, 0, 0, 0, 1, 2"


def test_slot_taken_during_the_call_offers_the_next_times():
    """A time taken by someone else mid-call leads to a new offer."""
    call = "CA-conflict-1"
    _offered(call)
    # Someone else books the first offered time before the caller
    # answers.
    first_slot = DemoCalendar(is_taken=scheduling.demo_booking_writer().is_taken).find_open_slots(
        DEMO_PRACTICE, "cleaning", limit=1, exclude=set()
    )[0]
    scheduling.demo_booking_writer()._taken.add((
        DEMO_PRACTICE,
        first_slot.provider,
        first_slot.start.isoformat(),
    ))

    _turn("the first one", call)
    conflict = _turn("yes, please", call)
    assert conflict["booking_step"] == "slot_taken" and conflict["end_call"] is False
    assert "that time was just taken" in conflict["response_text"]
    assert first_slot.spoken() not in conflict["response_text"]
    assert _turn("the first one", call)["booking_step"] == "confirm"
    assert _turn("yes, please", call)["booking_step"] == "booked"


def test_same_patient_and_reason_in_a_later_call_is_not_booked_twice():
    """A second call for the same patient and reason books nothing
    new."""
    first = book_through_dialog(client, call_id="CA-repeat-first")
    again = book_through_dialog(client, call_id="CA-repeat-second", phone="+15559990000")
    assert again[4]["booking_step"] == "already_booked"
    assert again[4]["booking_confirmation_id"] == first[4]["booking_confirmation_id"]
    assert "haven't created a second one" in again[4]["response_text"]
    assert again[4]["booking_outcome"] == "completed" and again[4]["end_call"] is False


def test_two_patients_sharing_one_phone_are_two_patients():
    """Patients are told apart by code, not by phone number."""
    demo_directory().add(DEMO_PRACTICE, "20150601")
    parent = book_through_dialog(client, call_id="CA-shared-phone-1", phone="+15551112222")
    child = book_through_dialog(
        client,
        call_id="CA-shared-phone-2",
        phone="+15551112222",
        code="20150601",
    )
    assert parent[4]["booking_step"] == child[4]["booking_step"] == "booked"
    assert parent[4]["booking_confirmation_id"] != child[4]["booking_confirmation_id"]


def test_booking_without_a_phone_works_but_sends_no_text():
    """Without a phone number the booking is made and no SMS is sent."""
    final = book_through_dialog(client, call_id="CA-no-phone-1", phone=None)[4]
    assert final["booking_step"] == "booked"
    assert final["sms_sent"] is False and final["sms_delivery"] is None
    assert "Your reservation number is" in final["response_text"]
    assert "text" not in final["response_text"].lower()


def test_consent_on_file_sends_the_simulated_text():
    """With SMS consent on file, the simulated confirmation is sent."""
    get_consent_gate(get_settings()).grant("+15553334444", "informational", "2026-12-16T00:00:00Z")
    final = book_through_dialog(client, call_id="CA-consent-1", phone="+15553334444")[4]
    assert final["sms_sent"] is True and final["sms_delivery"] == "simulated"
    assert "you won't receive one" in final["response_text"]


def test_an_emergency_interrupts_the_dialog():
    """An emergency mid-booking is escalated and drops the dialog."""
    call = "CA-emergency-mid-1"
    _turn("I'd like to book a cleaning", call)
    emergency = _turn("my face is puffy and I feel hot", call)
    assert emergency["route"] == "emergency"
    # The dialog was dropped: a code now is not taken as an answer.
    assert _turn(DEMO_CODE, call)["route"] != "booking"


def test_caller_can_ask_for_a_person_at_any_step():
    """Asking for a person works at every step of the dialog."""
    call = "CA-exit-1"
    _turn("I'd like to book a cleaning", call)
    exit_turn = _turn("can I talk to a real person?", call)
    assert (
        exit_turn["booking_step"] == "caller_exit"
        and "member of our team" in exit_turn["response_text"]
    )


def test_unclear_answers_three_times_hand_off():
    """The third unclear answer in a row goes to a person."""
    call = "CA-unclear-1"
    _turn("I'd like to book a cleaning", call)
    steps = [_turn("hmm", call)["booking_step"] for _ in range(3)]
    assert steps == ["retry_code", "retry_code", "handoff_unclear"]


def test_cancel_and_reschedule_still_never_start_a_booking():
    """Cancel and reschedule requests go to staff and book nothing."""
    cancel = _turn("I need to cancel my appointment", "CA-cancel-1")
    assert cancel["booking_step"] == "handoff_cancel" and cancel["booking_outcome"] is None
    reschedule = _turn("can I reschedule my cleaning?", "CA-reschedule-1")
    assert reschedule["booking_step"] == "handoff_reschedule"


def test_concurrent_answers_on_one_call_write_once():
    """INC-1 in the new flow: a client retrying the final answer 4 times
    at once must not create a second appointment."""
    call = "CA-parallel-final-1"
    _offered(call)
    _turn("the first one", call)
    barrier = threading.Barrier(4)
    results = []

    def answer():
        barrier.wait()
        results.append(_turn("yes, please", call))

    threads = [threading.Thread(target=answer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    confirmations = {r["booking_confirmation_id"] for r in results if r["booking_confirmation_id"]}
    assert len(confirmations) <= 1
    assert len(scheduling.demo_booking_writer()._by_key) == 1


def test_the_directory_finds_a_patient_only_by_the_exact_code():
    """One wrong digit or another practice finds nobody."""
    directory = InMemoryPatientDirectory()
    patient = directory.add("p", "01234567")
    assert directory.find("p", "01234567") == [patient]
    assert directory.find("p", "01234568") == directory.find("p", "1234567") == []
    assert directory.find("other-practice", "01234567") == []


def test_the_directory_finds_a_patient_by_name_and_birth_date():
    """Accents and capitals do not matter; any other difference does."""
    directory = InMemoryPatientDirectory()
    patient = directory.add("p", "01234567", identity=("Ana", "López", BIRTH_DATE))
    assert directory.find_by_identity("p", "ana", "lopez", BIRTH_DATE) == [patient]
    assert directory.find_by_identity("p", "ana", "lopes", BIRTH_DATE) == []
    assert directory.find_by_identity("p", "ana", "lopez", date(1990, 3, 15)) == []
    assert directory.find_by_identity("other", "ana", "lopez", BIRTH_DATE) == []


def test_the_bigquery_lookup_sends_only_parameters():
    """Neither the code nor the hash is part of the query's text, and
    the name and birth date never leave the process."""
    seen = []

    class _BigQuery:
        def query(self, sql, job_config):
            seen.append((sql, {p.name: p.value for p in job_config.query_parameters}))
            return SimpleNamespace(
                result=lambda: [SimpleNamespace(patient_id="id-1", status="active")]
            )

    [found] = BigQueryPatientDirectory("proj", "ds", client=_BigQuery()).find("p", DEMO_CODE)
    sql, parameters = seen[0]
    assert found.patient_id == "id-1" and DEMO_CODE not in sql
    assert "`proj.ds.find_patient_by_code`(@practice_id, @value)" in sql
    assert parameters == {"practice_id": "p", "value": DEMO_CODE}

    directory = BigQueryPatientDirectory("proj", "ds", client=_BigQuery())
    assert directory.find_by_identity("p", "Ana", "Lopez", BIRTH_DATE)[0].patient_id == "id-1"
    hashed = identity_hash("p", "Ana", "Lopez", BIRTH_DATE)
    assert "`proj.ds.find_patient_by_identity`(@practice_id, @value)" in seen[1][0]
    assert seen[1][1] == {"practice_id": "p", "value": hashed}


def _register(monkeypatch, capsys, *options):
    """Run scripts/patient_record.py; returns (statement, code)."""
    arguments = ["patient_record", "--project-id", "proj", "--practice-id", "p1", *options]
    answers = iter(["Ana López", "1990-03-14"])
    monkeypatch.setattr(sys, "argv", arguments)
    monkeypatch.setattr("builtins.input", lambda: next(answers))
    patient_record.main()
    captured = capsys.readouterr()
    return captured.out, re.search(r"Patient code: (\d{8})\n$", captured.err).group(1)


def test_registering_a_patient_makes_a_random_code_and_a_uuid(monkeypatch, capsys):
    """Each patient gets their own code and id. stdout holds only the
    statement, with a hash in place of the name and birth date."""
    ids, codes = set(), set()
    for _ in range(5):
        statement, code = _register(monkeypatch, capsys)
        assert statement.startswith("MERGE `proj.patient_registry.patients`")
        assert statement.strip().count("\n") == 0
        assert statement.count(f"'{code}'") == 2  # the row, and "not already in use"
        assert identity_hash("p1", "Ana", "Lopez", BIRTH_DATE) in statement
        assert (
            "Lopez" not in statement and "López" not in statement and "1990-03-14" not in statement
        )
        ids.add(uuid.UUID(statement.split("VALUES ('")[1].split("'")[0]))
        codes.add(code)
    assert len(ids) == len(codes) == 5 and {i.version for i in ids} == {4}
    assert all(uuid.UUID(patient_id) for _, _, patient_id, _ in DEMO_PATIENTS)


def test_somebody_already_registered_is_not_added_twice(monkeypatch, capsys):
    """The hash finds them; a record from before the codes gets one."""
    statement, _ = _register(monkeypatch, capsys)
    assert "registered.identity_hash = incoming.identity_hash" in statement
    assert "WHEN MATCHED AND registered.patient_code IS NULL THEN UPDATE" in statement
    # BigQuery reserves NEW: as a name it is a syntax error.
    assert not re.search(r"\bnew\b", statement, re.IGNORECASE)


def test_a_lost_code_is_replaced_without_changing_the_patient(monkeypatch, capsys):
    """The id stays, so the patient's bookings do too. Nothing is
    asked."""
    statement, code = _register(monkeypatch, capsys, "--replace-code-of", "id-1")
    assert statement.startswith("UPDATE `proj.patient_registry.patients` SET patient_code = ")
    assert f"'{code}'" in statement and "patient_id = 'id-1'" in statement
