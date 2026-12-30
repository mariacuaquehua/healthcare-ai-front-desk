"""INC-1 gap closure: concurrent retries write once, and a token stuck
in 'pending' is made visible (logged + alerted) instead of being
re-claimed — re-claiming could write a second appointment, which IS the
incident."""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from src.booking.idempotency import InMemoryIdempotencyLedger
from src.booking.scheduling import (
    AppointmentConfirmation,
    BookingInProgressError,
    LedgeredBookingWriter,
)

_REQUEST = dict(
    practice_id="p1",
    patient_id="id-1",
    patient_name="caller",
    provider="(unassigned)",
    start_time="(unscheduled)",
    duration_minutes=30,
    idempotency_key="p1:abc123:cleaning",
)


class _CountingWriter:
    """Inner PMS writer that counts real writes; optionally slow, so
    concurrent retries overlap the write."""

    def __init__(self, delay: float = 0.0):
        self.writes = 0
        self._delay = delay
        self._lock = threading.Lock()

    def book_appointment(self, **kwargs):
        time.sleep(self._delay)
        with self._lock:
            self.writes += 1
            n = self.writes
        return AppointmentConfirmation(
            confirmation_id=f"conf-{n}",
            was_duplicate_request=False,
            **{
                k: kwargs[k]
                for k in (
                    "practice_id",
                    "patient_name",
                    "provider",
                    "start_time",
                    "duration_minutes",
                    "idempotency_key",
                )
            },
        )


class _LedgerFailingComplete(InMemoryIdempotencyLedger):
    def complete(self, *, token, response_payload):
        raise RuntimeError("BigQuery DML timeout")


def _ledger_events(caplog):
    return [
        r.fields
        for r in caplog.records
        if getattr(r, "fields", {}).get("event") == "booking_ledger"
    ]


def test_concurrent_retries_write_once(caplog):
    """Simultaneous retries of one booking reach the PMS once."""
    inner = _CountingWriter(delay=0.2)
    writer = LedgeredBookingWriter(inner, InMemoryIdempotencyLedger())
    barrier = threading.Barrier(8)
    results = []

    def retry():
        barrier.wait()
        try:
            results.append(writer.book_appointment(**_REQUEST).confirmation_id)
        except BookingInProgressError:
            results.append("in_progress")

    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk.booking"):
        threads = [threading.Thread(target=retry) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert inner.writes == 1  # the incident is a second write
    assert results.count("conf-1") == 1 and results.count("in_progress") == 7
    outcomes = sorted(e["outcome"] for e in _ledger_events(caplog))
    assert outcomes == ["booked"] + ["in_progress"] * 7

    # Once the winner completed, a late retry gets the same confirmation
    # back.
    late = writer.book_appointment(**_REQUEST)
    assert late.confirmation_id == "conf-1" and late.was_duplicate_request and inner.writes == 1


def test_crash_after_the_pms_write_is_logged_as_stuck_and_never_rewritten(caplog):
    """A crash after the PMS write is logged and never written again."""
    inner = _CountingWriter()
    writer = LedgeredBookingWriter(inner, _LedgerFailingComplete())
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk.booking"):
        first = writer.book_appointment(**_REQUEST)  # the caller still gets the booking
        try:
            writer.book_appointment(**_REQUEST)
            raise AssertionError("a stuck token must hand off, not write again")
        except BookingInProgressError:
            pass

    assert first.confirmation_id == "conf-1" and inner.writes == 1
    events = _ledger_events(caplog)
    stuck = [e for e in events if e["outcome"] == "complete_failed"]
    assert len(stuck) == 1 and stuck[0]["confirmation_id"] == "conf-1"
    assert stuck[0]["error_type"] == "RuntimeError"
    assert "abc123" not in caplog.text  # only the hashed token_ref is logged
    assert len(stuck[0]["token_ref"]) == 16


def test_old_pending_token_is_reported_as_stale(caplog):
    """A booking pending for too long is reported as stale."""
    # A claim made an hour ago and never completed: not a write in
    # flight.
    an_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    ledger = InMemoryIdempotencyLedger(clock=lambda: an_hour_ago)
    ledger.claim(
        token=_REQUEST["idempotency_key"],
        practice_id="p1",
        patient_id="id-1",
        tool_name="book_appointment",
        request_hash="h",
    )
    writer = LedgeredBookingWriter(
        _CountingWriter(), ledger, stale_pending_after=timedelta(minutes=10)
    )
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk.booking"):
        try:
            writer.book_appointment(**_REQUEST)
        except BookingInProgressError:
            pass
    events = _ledger_events(caplog)
    assert [e["outcome"] for e in events] == ["stale_pending"]
    assert 3500 < events[0]["pending_seconds"] < 3700


def test_recent_pending_token_is_in_flight_not_stale(caplog):
    """A recent pending booking counts as in progress, not stale."""
    ledger = InMemoryIdempotencyLedger()
    ledger.claim(
        token=_REQUEST["idempotency_key"],
        practice_id="p1",
        patient_id="id-1",
        tool_name="book_appointment",
        request_hash="h",
    )
    writer = LedgeredBookingWriter(
        _CountingWriter(), ledger, stale_pending_after=timedelta(minutes=10)
    )
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk.booking"):
        try:
            writer.book_appointment(**_REQUEST)
        except BookingInProgressError:
            pass
    assert [e["outcome"] for e in _ledger_events(caplog)] == ["in_progress"]


def test_failed_write_is_logged_and_can_be_retried(caplog):
    """A failed PMS write is logged and leaves the booking retryable."""

    class _PmsDown(_CountingWriter):
        def book_appointment(self, **kwargs):
            raise ConnectionError("PMS down")

    ledger = InMemoryIdempotencyLedger()
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk.booking"):
        try:
            LedgeredBookingWriter(_PmsDown(), ledger).book_appointment(**_REQUEST)
        except ConnectionError:
            pass
        retry = LedgeredBookingWriter(_CountingWriter(), ledger).book_appointment(**_REQUEST)
    assert retry.confirmation_id == "conf-1"
    assert [e["outcome"] for e in _ledger_events(caplog)] == ["write_failed", "booked"]
