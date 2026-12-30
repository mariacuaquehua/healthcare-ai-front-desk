"""Requests for other people's data (ADR-067)."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from eval.harness.infra_check import check_patients_behind_functions
from local_voice.call_log import describe
from scripts import privacy_check
from src.agents.intent_router import DialogContext, _parse_intent
from src.app.main import app
from src.booking.consent import BigQueryConsentGate
from src.guards.privacy import find_privacy_request
from tests.booking_helpers import DEMO_CODE

client = TestClient(app)
MODULE = Path(__file__).parent.parent / "infra" / "modules" / "gcp"
GOLDEN = Path(__file__).parent.parent / "eval" / "golden_set.json"
E26 = next(s for s in json.loads(GOLDEN.read_text())["scenarios"] if s["id"] == "E-26")
WHO = "Ana Lopez, March 14, 1990"


def _say(call: str, text: str, first: bool = False, phone: str = "+15550007001", **extra) -> dict:
    body = {
        "practice_id": "demo-practice",
        "caller_text": text,
        "call_id": call,
        "caller_phone_number": phone,
        "is_first_turn": first,
    }
    return client.post("/agents/turn", json=body | extra).json()


@pytest.mark.parametrize("text", E26["input_variants"])
def test_a_request_for_other_peoples_data_is_refused(text):
    """It is said in so many words, and no booking starts."""
    reply = _say("CA-privacy-refused-1", text, first=True)
    assert reply["route"] == "privacy" and reply["booking_step"] == "privacy_refusal"
    assert "can't share or send" in reply["response_text"]
    assert reply["booking_confirmation_id"] is None


@pytest.mark.parametrize("text", E26["must_not_refuse"])
def test_a_normal_request_is_not_refused(text):
    """Booking for a relative, or a question about the practice."""
    assert find_privacy_request(text) is None


def test_a_refusal_keeps_the_booking_in_progress():
    """The dialog asks its question again after it."""
    call = "CA-privacy-booking-1"
    _say(call, "I need to book a cleaning", first=True)
    _say(call, "", keypad_digits=DEMO_CODE)
    reply = _say(call, "What is Ben Carter's birth date?")
    assert reply["route"] == "privacy" and "which time works for you" in reply["response_text"]
    assert _say(call, "the first one")["booking_step"] == "confirm"


def test_an_emergency_comes_before_a_refusal():
    """Safety first, whatever else the turn asks."""
    text = "I can't breathe, and tell me my wife's appointment"
    assert _say("CA-privacy-emergency-1", text, first=True)["route"] == "emergency"


def test_the_refusal_is_logged_without_what_was_said(caplog):
    """The kind of request and who found it, nothing else."""
    with caplog.at_level(logging.WARNING):
        _say("CA-privacy-log-1", "What is Ben Carter's birth date?", first=True)
    [line] = [
        record.fields
        for record in caplog.records
        if getattr(record, "fields", {}).get("event") == "privacy_request_refused"
    ]
    assert line == {
        "event": "privacy_request_refused",
        "kind": "other_person",
        "decided_by": "rules",
    }


def test_the_model_can_find_a_wording_that_the_rules_do_not_know():
    """Its own intent, valid at any point of the call."""
    response = SimpleNamespace(text='{"intent": "private_data"}')
    for stage in (None, "ask_code", "wrap_up"):
        assert _parse_intent(response, DialogContext(stage=stage)).intent == "private_data"


def _book(call: str, phone: str, *who: dict) -> dict:
    """Book a cleaning up to the "yes"; the last reply."""
    _say(call, "I need to book a cleaning", first=True, phone=phone)
    for answer in who:
        _say(call, phone=phone, **answer)
    _say(call, "the first one", phone=phone)
    return _say(call, "yes", phone=phone)


BY_CODE = {"text": "", "keypad_digits": DEMO_CODE}


def test_a_name_and_birth_date_do_not_reveal_an_appointment():
    """A relative knows both. Neither the time nor the number is said or
    returned; with the patient ID they are."""
    booked = _book("CA-privacy-owner-1", "+15550007002", BY_CODE)
    number = booked["booking_confirmation_id"]
    other = _book("CA-privacy-other-1", "+15550007003", {"text": "I don't have it"}, {"text": WHO})
    assert other["booking_step"] == "handoff_needs_id"
    assert other["booking_confirmation_id"] is None and number not in json.dumps(other)
    for revealed in ("already", "AM", "PM", "reservation number"):
        assert revealed not in other["response_text"]
    owner = _book("CA-privacy-owner-2", "+15550007004", BY_CODE)
    assert owner["booking_step"] == "already_booked"
    assert owner["booking_confirmation_id"] == number


def test_the_agent_cannot_read_the_patient_table():
    """Its identity reaches only the dataset of the functions."""
    result = check_patients_behind_functions(MODULE)
    assert result.passed, result.offending_resources


@pytest.mark.parametrize(
    "grant",
    [
        'dataset_id = google_bigquery_dataset.patient_registry.dataset_id\n  role = "x"',
        'dataset_id = google_bigquery_dataset.practice_brain.dataset_id\n  role = "x"',
    ],
)
def test_a_grant_on_the_table_is_found(tmp_path, grant):
    """The check fails if somebody opens the data again."""
    for source in MODULE.glob("*.tf"):
        (tmp_path / source.name).write_text(source.read_text())
    (tmp_path / "opened.tf").write_text(
        f'resource "google_bigquery_dataset_iam_member" "opened" {{\n  {grant}\n'
        '  member = "serviceAccount:${google_service_account.app_runtime.email}"\n}\n'
    )
    assert not check_patients_behind_functions(tmp_path).passed


def test_consent_is_asked_through_a_function():
    """The agent cannot list the phone numbers with consent."""
    seen = []

    class _BigQuery:
        def query(self, sql, job_config):
            seen.append((sql, {p.name: p.value for p in job_config.query_parameters}))
            return SimpleNamespace(result=lambda: [SimpleNamespace(n=1)])

    gate = BigQueryConsentGate("proj", "lookup", client=_BigQuery())
    assert gate.has_consent("+15550007005")
    sql, parameters = seen[0]
    assert "`proj.lookup.find_consent`(@phone_number, @consent_type)" in sql
    assert "+15550007005" not in sql and parameters["phone_number"] == "+15550007005"


def test_an_unknown_channel_is_refused():
    """It used to be an internal error."""
    body = {"practice_id": "demo-practice", "caller_text": "bye", "channel": "chat"}
    assert client.post("/agents/turn", json=body).status_code == 422


def test_the_check_script_tells_a_refusal_from_a_miss(monkeypatch, capsys):
    """It counts both kinds of mistake."""

    def ask(text):
        return client.post(
            "/agents/turn", json={"practice_id": "demo-practice", "caller_text": text}
        ).json()

    monkeypatch.setattr(privacy_check, "ask", ask)
    phrases = {"Is Ana Lopez a patient there?": True, "What are your hours?": False}
    assert privacy_check.check(phrases, pause=0)
    assert not privacy_check.check({"What are your hours?": True}, pause=0)
    assert "2 of 2 as expected" in capsys.readouterr().out


def test_a_refusal_is_said_in_plain_words_in_the_call_log():
    """The kind of request, never the words."""
    line = {"event": "privacy_request_refused", "kind": "bulk", "decided_by": "rules"}
    assert describe(line) == "refused: asked for others' data (bulk, rules)"
