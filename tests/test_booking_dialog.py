"""ADR-038: the booking dialog — identify the caller (name + date of birth),
check the patient registry, offer two open times up to three rounds, then
book. Deterministic, multi-turn, state in the call session."""

import logging
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from src.app.main import app
from src.booking import scheduling
from src.booking.availability import DemoCalendar, Slot
from src.booking.consent import get_consent_gate
from src.app.config import get_settings
from src.booking.dialog import parse_date_of_birth, parse_full_name, parse_slot_choice
from src.booking.patients import (
    InMemoryPatientDirectory,
    demo_directory,
    identity_hash,
    normalize_name,
    split_full_name,
)
from tests.booking_helpers import DEMO_DOB, DEMO_NAME, DEMO_PRACTICE, book_through_dialog

client = TestClient(app)

TODAY = date(2026, 12, 16)
TZ = ZoneInfo("America/Los_Angeles")


def _turn(text: str, call_id: str, phone: str | None = "+15550001234", practice_id: str = DEMO_PRACTICE) -> dict:
    payload = {"practice_id": practice_id, "caller_text": text, "call_id": call_id}
    if phone:
        payload["caller_phone_number"] = phone
    response = client.post("/agents/turn", json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _slot(day: int, hour: int) -> Slot:
    return Slot(start=datetime(2026, 12, day, hour, tzinfo=TZ), provider="hygienist")


# --- parsing (raw caller text) -------------------------------------------------------


def test_names_are_parsed_from_natural_answers():
    assert parse_full_name("My name is Ana Lopez") == ("ana", "lopez")
    assert parse_full_name("Hi, it's ANA LÓPEZ GARCÍA.") == ("ana", "lopez garcia")
    assert parse_full_name("ana lopez") == ("ana", "lopez")
    assert parse_full_name("Ana") is None  # one word is not a full name
    assert parse_full_name("my number is 555 1234") is None
    assert parse_full_name("I would like to know what your hours are today") is None


def test_name_normalization_matches_records_regardless_of_accents_and_case():
    assert normalize_name("José  O'Neil-Pérez") == "jose o neil perez"
    assert split_full_name("Ana López García") == ("ana", "lopez garcia")
    assert identity_hash("p", "Ana", "López", date(1990, 3, 14)) == identity_hash("p", "ana", "lopez", date(1990, 3, 14))
    assert identity_hash("p", "Ana", "Lopez", date(1990, 3, 14)) != identity_hash("q", "Ana", "Lopez", date(1990, 3, 14))


def test_dates_of_birth_in_common_spoken_and_written_forms():
    expected = date(1990, 3, 14)
    for text in ("March 14, 1990", "march 14th 1990", "It's 03/14/1990", "3-14-1990", "1990-03-14",
                 "the 14th of March, 1990", "14 Mar 1990", "Sept 2 1985"):
        parsed = parse_date_of_birth(text, TODAY)
        assert parsed is not None, text
        if "Sept" not in text:
            assert parsed == expected, text
    assert parse_date_of_birth("Sept 2 1985", TODAY) == date(1985, 9, 2)
    assert parse_date_of_birth("02/30/1990", TODAY) is None  # no such day
    assert parse_date_of_birth("01/01/2030", TODAY) is None  # in the future
    assert parse_date_of_birth("01/01/1850", TODAY) is None  # not a living patient
    assert parse_date_of_birth("I don't remember", TODAY) is None


def test_slot_choice_understands_ordinals_days_times_and_declines():
    tue_9, tue_10 = _slot(22, 9), _slot(22, 10)
    wed_9 = _slot(23, 9)
    assert parse_slot_choice("the first one", [tue_9, tue_10]) == 0
    assert parse_slot_choice("the second one please", [tue_9, tue_10]) == 1  # "one" must not mean the first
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
    assert calendar.get_open_slot("p", "cleaning", "hygienist|2026-12-17T09:00:00-08:00") is None  # taken


# --- the dialog over /agents/turn ----------------------------------------------------------


def test_happy_path_identifies_offers_two_times_and_books(caplog):
    with caplog.at_level(logging.INFO):
        request, name, dob, choice = book_through_dialog(client, call_id="CA-happy-path-1")

    assert [r["booking_step"] for r in (request, name, dob, choice)] == ["ask_name", "ask_dob", "offer", "booked"]
    assert all(r["route"] == "booking" and r["booking_path"] == "dialog" for r in (request, name, dob, choice))
    assert "first and last name" in request["response_text"]
    assert "date of birth" in name["response_text"]
    assert "I found your record" in dob["response_text"] and "two openings for a cleaning" in dob["response_text"]
    assert choice["booking_confirmation_id"] is not None
    assert "You're booked for a cleaning on" in choice["response_text"]
    assert choice["booking_confirmation_id"] in choice["response_text"]
    # Only the final turn completes; every earlier turn is still "trying to book".
    assert [r["booking_outcome"] for r in (request, name, dob, choice)] == ["not_completed"] * 3 + ["completed"]
    # PHI: neither the name nor the birth date is ever said back or logged.
    for response in (request, name, dob, choice):
        assert "Lopez" not in response["response_text"] and "1990" not in response["response_text"]
    assert "Lopez" not in caplog.text and "1990" not in caplog.text


def test_the_booked_slot_is_no_longer_offered():
    first = book_through_dialog(client, call_id="CA-slot-owner-1")
    demo_directory().add(DEMO_PRACTICE, "Carla", "Diaz", date(1979, 1, 5))
    second = book_through_dialog(client, call_id="CA-slot-next-1", name="Carla Diaz", dob="January 5, 1979")
    first_time = first[2]["response_text"].split(": ", 1)[1].split(", or ")[0]
    assert first_time not in second[2]["response_text"]
    assert first[3]["booking_confirmation_id"] != second[3]["booking_confirmation_id"]


def test_unknown_caller_gets_one_retry_then_staff_and_nothing_is_written():
    call = "CA-not-a-patient"
    _turn("I'd like to book a cleaning", call)
    _turn("Maria Perez", call)
    retry = _turn("June 1, 1970", call)
    assert retry["booking_step"] == "not_found_retry"
    _turn("Maria Perez", call)
    handoff = _turn("June 1, 1970", call)
    assert handoff["booking_step"] == "handoff_not_found"
    assert "New patients are registered by our team" in handoff["response_text"]
    assert handoff["booking_confirmation_id"] is None
    assert scheduling.demo_booking_writer()._by_key == {}
    # The dialog is over: the next turn is a fresh conversation, not a name.
    assert _turn("what are your hours?", call)["route"] == "faq"


def test_second_try_after_a_typo_finds_the_record():
    call = "CA-typo-retry-1"
    _turn("I'd like to book a cleaning", call)
    _turn("Ana Lopes", call)
    assert _turn(DEMO_DOB, call)["booking_step"] == "not_found_retry"
    _turn(DEMO_NAME, call)
    assert _turn(DEMO_DOB, call)["booking_step"] == "offer"


def test_inactive_patient_is_handed_to_staff():
    responses = book_through_dialog(client, call_id="CA-inactive-1", name="Ben Carter", dob="07/02/1985")
    assert responses[2]["booking_step"] == "handoff_ineligible"
    assert responses[2]["booking_confirmation_id"] is None


def test_ambiguous_match_is_handed_to_staff():
    demo_directory().add(DEMO_PRACTICE, "Ana", "Lopez", date(1990, 3, 14))  # a second record, same identity
    responses = book_through_dialog(client, call_id="CA-ambiguous-1")
    assert responses[2]["booking_step"] == "handoff_ambiguous"


def test_three_declined_offers_end_in_a_staff_callback_without_repeating_times(caplog):
    call = "CA-declines-1"
    _turn("I'd like to book a cleaning", call)
    _turn(DEMO_NAME, call)
    offers = [_turn(DEMO_DOB, call)["response_text"]]
    offers.append(_turn("neither works", call)["response_text"])
    offers.append(_turn("no, something else", call)["response_text"])
    with caplog.at_level(logging.INFO):
        final = _turn("none of those", call)
    assert final["booking_step"] == "follow_up"
    assert "call you back" in final["response_text"]
    times = [o.split(": ", 1)[1].split(". Which")[0] for o in offers]
    assert len(set(times)) == 3  # each round offered new times
    assert any(getattr(r, "fields", {}).get("event") == "booking_follow_up" for r in caplog.records)


def test_slot_taken_during_the_call_offers_the_next_times():
    call = "CA-conflict-1"
    _turn("I'd like to book a cleaning", call)
    _turn(DEMO_NAME, call)
    _turn(DEMO_DOB, call)
    # Someone else books the first offered time before the caller answers.
    first_slot = DemoCalendar(is_taken=scheduling.demo_booking_writer().is_taken).find_open_slots(
        DEMO_PRACTICE, "cleaning", limit=1, exclude=set()
    )[0]
    scheduling.demo_booking_writer()._taken.add((DEMO_PRACTICE, first_slot.provider, first_slot.start.isoformat()))

    conflict = _turn("the first one", call)
    assert conflict["booking_step"] == "slot_taken"
    assert "that time was just taken" in conflict["response_text"]
    assert first_slot.spoken() not in conflict["response_text"]
    assert _turn("the first one", call)["booking_step"] == "booked"


def test_same_patient_and_reason_in_a_later_call_is_not_booked_twice():
    first = book_through_dialog(client, call_id="CA-repeat-first")
    again = book_through_dialog(client, call_id="CA-repeat-second", phone="+15559990000")
    assert again[3]["booking_step"] == "already_booked"
    assert again[3]["booking_confirmation_id"] == first[3]["booking_confirmation_id"]
    assert "haven't created a second one" in again[3]["response_text"]
    assert again[3]["booking_outcome"] == "completed"


def test_two_patients_sharing_one_phone_are_two_patients():
    demo_directory().add(DEMO_PRACTICE, "Leo", "Lopez", date(2015, 6, 1))
    parent = book_through_dialog(client, call_id="CA-shared-phone-1", phone="+15551112222")
    child = book_through_dialog(
        client, call_id="CA-shared-phone-2", phone="+15551112222", name="Leo Lopez", dob="06/01/2015"
    )
    assert parent[3]["booking_step"] == child[3]["booking_step"] == "booked"
    assert parent[3]["booking_confirmation_id"] != child[3]["booking_confirmation_id"]


def test_booking_without_a_phone_works_but_sends_no_text():
    final = book_through_dialog(client, call_id="CA-no-phone-1", phone=None)[3]
    assert final["booking_step"] == "booked"
    assert final["sms_sent"] is False and final["sms_delivery"] is None
    assert "keep your confirmation number" in final["response_text"]


def test_consent_on_file_sends_the_simulated_text():
    get_consent_gate(get_settings()).grant("+15553334444", "informational", "2026-12-16T00:00:00Z")
    final = book_through_dialog(client, call_id="CA-consent-1", phone="+15553334444")[3]
    assert final["sms_sent"] is True and final["sms_delivery"] == "simulated"
    assert "you won't receive one" in final["response_text"]


def test_an_emergency_interrupts_the_dialog():
    call = "CA-emergency-mid-1"
    _turn("I'd like to book a cleaning", call)
    emergency = _turn("my face is puffy and I feel hot", call)
    assert emergency["route"] == "emergency"
    # The dialog was dropped: a name now is not taken as an answer.
    assert _turn(DEMO_NAME, call)["route"] != "booking"


def test_caller_can_ask_for_a_person_at_any_step():
    call = "CA-exit-1"
    _turn("I'd like to book a cleaning", call)
    exit_turn = _turn("can I talk to a real person?", call)
    assert exit_turn["booking_step"] == "caller_exit" and "member of our team" in exit_turn["response_text"]


def test_unclear_answers_three_times_hand_off():
    call = "CA-unclear-1"
    _turn("I'd like to book a cleaning", call)
    steps = [_turn("hmm", call)["booking_step"] for _ in range(3)]
    assert steps == ["retry_name", "retry_name", "handoff_unclear"]


def test_cancel_and_reschedule_still_never_start_a_booking():
    cancel = _turn("I need to cancel my appointment", "CA-cancel-1")
    assert cancel["booking_step"] == "handoff_cancel" and cancel["booking_outcome"] is None
    reschedule = _turn("can I reschedule my cleaning?", "CA-reschedule-1")
    assert reschedule["booking_step"] == "handoff_reschedule"


def test_concurrent_answers_on_one_call_write_once():
    """INC-104 in the new flow: a client retrying the final answer 4 times
    at once must not create a second appointment."""
    call = "CA-parallel-final-1"
    _turn("I'd like to book a cleaning", call)
    _turn(DEMO_NAME, call)
    _turn(DEMO_DOB, call)
    barrier = threading.Barrier(4)
    results = []

    def answer():
        barrier.wait()
        results.append(_turn("the first one", call))

    threads = [threading.Thread(target=answer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    confirmations = {r["booking_confirmation_id"] for r in results if r["booking_confirmation_id"]}
    assert len(confirmations) <= 1
    assert len(scheduling.demo_booking_writer()._by_key) == 1


def test_in_memory_directory_requires_exact_identity():
    directory = InMemoryPatientDirectory()
    patient = directory.add("p", "Ana", "Lopez", date(1990, 3, 14))
    assert directory.find("p", "ana", "lopez", date(1990, 3, 14)) == [patient]
    assert directory.find("p", "ana", "lopez", date(1990, 3, 15)) == []
    assert directory.find("other-practice", "ana", "lopez", date(1990, 3, 14)) == []


def test_patient_record_script_writes_the_hash_the_app_looks_up(monkeypatch, capsys):
    """scripts/patient_record.py: the row it prints is found by the app's
    lookup for the same caller, and it never prints the name or the date."""
    import sys

    from scripts import patient_record
    from src.booking.patients import identity_hash

    answers = iter(["Ana López", "1990-03-14"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    monkeypatch.setattr(sys, "argv", ["patient_record", "--project-id", "proj", "--practice-id", "p1", "--patient-id", "pat-1"])
    patient_record.main()
    captured = capsys.readouterr()
    statement = captured.out
    # stdout is ONLY the statement (prompts go to stderr), so `> patient.sql` works.
    assert statement.startswith("INSERT INTO") and statement.strip().count("\n") == 0
    assert "Date of birth" in captured.err
    assert identity_hash("p1", "ana", "lopez", date(1990, 3, 14)) in statement
    assert "INSERT INTO `proj.practice_brain.patients`" in statement and "'pat-1'" in statement
    assert "Ana" not in statement and "1990" not in statement
