"""INC-104 gap closure: persistent idempotency ledger, keyed by patient +
appointment reason."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.agents.scheduler_agent import classify_appointment_reason, patient_booking_key
from src.app.main import app
from src.booking.idempotency import BigQueryIdempotencyLedger, InMemoryIdempotencyLedger
from src.booking.scheduling import (
    BookingInProgress,
    BookingLedgerUnavailable,
    FakeBookingWriter,
    LedgeredBookingWriter,
)
from tests.booking_helpers import book_through_dialog

client = TestClient(app)

_BOOKING = dict(
    practice_id="p1", patient_name="x", provider="y", start_time="z", duration_minutes=30, idempotency_key="k1"
)


class _CountingWriter(FakeBookingWriter):
    def __init__(self, fail: bool = False):
        super().__init__()
        self.calls = 0
        self._fail = fail

    def book_appointment(self, **kwargs):
        self.calls += 1
        if self._fail:
            raise RuntimeError("PMS down")
        return super().book_appointment(**kwargs)


class _Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


# --- in-memory ledger -------------------------------------------------------------


def test_first_claim_wins_and_second_sees_pending():
    ledger = InMemoryIdempotencyLedger()
    assert ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h").claimed
    second = ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    assert not second.claimed and second.existing.status == "pending"


def test_failed_token_can_be_claimed_again():
    ledger = InMemoryIdempotencyLedger()
    ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    ledger.fail(token="t")
    assert ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h").claimed


def test_completed_token_blocks_until_dedupe_window_expires():
    clock = _Clock()
    ledger = InMemoryIdempotencyLedger(dedupe_window_days=30, clock=clock)
    ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    ledger.complete(token="t", response_payload={"confirmation_id": "c1"})

    clock.now += timedelta(days=29)
    blocked = ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    assert not blocked.claimed and blocked.existing.response_payload == {"confirmation_id": "c1"}

    clock.now += timedelta(days=2)
    assert ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h").claimed


# --- LedgeredBookingWriter -----------------------------------------------------------


def test_retry_after_restart_does_not_write_twice():
    """The INC-104 scenario: the process restarts (new inner writer, empty
    memory) but the ledger persists, so the retry never reaches the PMS."""
    ledger = InMemoryIdempotencyLedger()
    first_process = _CountingWriter()
    first = LedgeredBookingWriter(first_process, ledger).book_appointment(**_BOOKING)

    restarted_process = _CountingWriter()
    retry = LedgeredBookingWriter(restarted_process, ledger).book_appointment(**_BOOKING)

    assert restarted_process.calls == 0
    assert retry.confirmation_id == first.confirmation_id
    assert retry.was_duplicate_request is True


def test_pending_token_raises_in_progress_without_writing():
    ledger = InMemoryIdempotencyLedger()
    ledger.claim(token="k1", practice_id="p1", tool_name="book_appointment", request_hash="h")
    inner = _CountingWriter()
    with pytest.raises(BookingInProgress):
        LedgeredBookingWriter(inner, ledger).book_appointment(**_BOOKING)
    assert inner.calls == 0


def test_ledger_down_fails_closed():
    class _BrokenLedger:
        def claim(self, **_):
            raise ConnectionError("BigQuery unreachable")

    inner = _CountingWriter()
    with pytest.raises(BookingLedgerUnavailable):
        LedgeredBookingWriter(inner, _BrokenLedger()).book_appointment(**_BOOKING)
    assert inner.calls == 0


def test_pms_failure_releases_token_for_retry():
    ledger = InMemoryIdempotencyLedger()
    with pytest.raises(RuntimeError):
        LedgeredBookingWriter(_CountingWriter(fail=True), ledger).book_appointment(**_BOOKING)
    healthy = _CountingWriter()
    confirmation = LedgeredBookingWriter(healthy, ledger).book_appointment(**_BOOKING)
    assert healthy.calls == 1 and confirmation.was_duplicate_request is False


# --- key: patient + reason ------------------------------------------------------------


def test_reason_classifier():
    assert classify_appointment_reason("I'd like to book a cleaning next week") == "cleaning"
    assert classify_appointment_reason("my molar hurts, can I come in?") == "tooth_pain"
    assert classify_appointment_reason("I need a checkup") == "checkup"
    assert classify_appointment_reason("I want to book an appointment") == "general"


def test_key_is_per_identified_patient_and_never_contains_the_patient_id():
    key = patient_booking_key("p1", "pat-123", "cleaning")
    assert "pat-123" not in key
    assert key.startswith("p1:") and key.endswith(":cleaning")
    assert key == patient_booking_key("p1", "pat-123", "cleaning")
    assert key != patient_booking_key("p2", "pat-123", "cleaning")
    assert key != patient_booking_key("p1", "pat-456", "cleaning")


def test_same_patient_different_reason_gets_a_new_booking():
    cleaning = book_through_dialog(client, call_id="CA-reason-cleaning")[3]
    pain = book_through_dialog(client, call_id="CA-reason-pain", request="I need to book an appointment, my molar hurts")[3]
    assert cleaning["booking_step"] == pain["booking_step"] == "booked"
    assert cleaning["booking_confirmation_id"] != pain["booking_confirmation_id"]


def test_turn_endpoint_dedupes_through_the_default_ledger():
    first = book_through_dialog(client, call_id="CA-dedupe-first")[3]
    second = book_through_dialog(client, call_id="CA-dedupe-second")[3]
    assert first["booking_confirmation_id"] == second["booking_confirmation_id"]
    assert "haven't created a second one" in second["response_text"]


# --- BigQuery ledger, against a fake client -------------------------------------------


class _FakeBigQueryClient:
    """Records every query. The read-back returns a row owned by whoever the
    test says won the MERGE."""

    def __init__(self, winner: str):
        self.queries: list[tuple[str, dict]] = []
        self._winner = winner  # "us" | "other"

    def query(self, sql, job_config):
        params = {p.name: p.value for p in job_config.query_parameters}
        self.queries.append((sql, params))
        rows = []
        if sql.strip().startswith("SELECT"):
            merge_params = next(p for s, p in self.queries if "MERGE" in s)
            claim_id = merge_params["claim_id"] if self._winner == "us" else "someone-else"
            rows = [
                SimpleNamespace(
                    claim_id=claim_id,
                    status="completed",
                    request_hash=merge_params["request_hash"],
                    response_payload='{"confirmation_id": "c-9"}',
                )
            ]
        return SimpleNamespace(result=lambda: rows)


def test_bigquery_claim_won_when_read_back_has_our_claim_id():
    fake = _FakeBigQueryClient(winner="us")
    ledger = BigQueryIdempotencyLedger("proj", "ds", client=fake)
    result = ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    assert result.claimed
    merge_sql, merge_params = fake.queries[0]
    assert "MERGE `proj.ds.idempotency_ledger`" in merge_sql
    # A WHEN MATCHED UPDATE branch is what makes concurrent MERGEs serialize.
    assert "WHEN MATCHED THEN UPDATE" in merge_sql
    assert merge_params["window_days"] == 30


def test_bigquery_claim_lost_returns_the_stored_confirmation():
    ledger = BigQueryIdempotencyLedger("proj", "ds", client=_FakeBigQueryClient(winner="other"))
    result = ledger.claim(token="t", practice_id="p", tool_name="book", request_hash="h")
    assert not result.claimed
    assert result.existing.response_payload == {"confirmation_id": "c-9"}
