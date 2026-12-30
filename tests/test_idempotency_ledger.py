"""INC-1 gap closure: persistent idempotency ledger, keyed by patient +
appointment reason."""

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.app.main import app
from src.booking import idempotency
from src.booking.availability import Slot
from src.booking.idempotency import FirestoreIdempotencyLedger, InMemoryIdempotencyLedger
from src.booking.patients import DEMO_PATIENTS
from src.booking.policy import book_slot, classify_appointment_reason, patient_booking_key
from src.booking.scheduling import (
    BookingInProgressError,
    BookingLedgerUnavailableError,
    FakeBookingWriter,
    LedgeredBookingWriter,
)
from tests.booking_helpers import book_through_dialog

client = TestClient(app)

_BOOKING = dict(
    practice_id="p1",
    patient_id="id-1",
    patient_name="x",
    provider="y",
    start_time="z",
    duration_minutes=30,
    idempotency_key="k1",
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


# --- in-memory ledger -------------------------------------------------


def test_first_claim_wins_and_second_sees_pending():
    """The first claim gets the booking; the second sees it pending."""
    ledger = InMemoryIdempotencyLedger()
    assert ledger.claim(
        token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h"
    ).claimed
    second = ledger.claim(
        token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h"
    )
    assert not second.claimed and second.existing.status == "pending"


def test_failed_token_can_be_claimed_again():
    """A failed booking can be claimed again."""
    ledger = InMemoryIdempotencyLedger()
    ledger.claim(token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h")
    ledger.fail(token="t")
    assert ledger.claim(
        token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h"
    ).claimed


@pytest.mark.parametrize("days", [7, 30])
def test_completed_token_blocks_until_dedupe_window_expires(days):
    """A finished booking blocks repeats until the window ends."""
    clock = _Clock()
    ledger = InMemoryIdempotencyLedger(dedupe_window_days=days, clock=clock)
    ledger.claim(token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h")
    ledger.complete(token="t", response_payload={"confirmation_id": "c1"})

    clock.now += timedelta(days=days - 1)
    blocked = ledger.claim(
        token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h"
    )
    assert not blocked.claimed and blocked.existing.response_payload == {"confirmation_id": "c1"}

    clock.now += timedelta(days=2)
    assert ledger.claim(
        token="t", practice_id="p", patient_id="id-1", tool_name="book", request_hash="h"
    ).claimed


def test_terraform_expires_bookings_and_patients_with_one_setting():
    """Bookings (Firestore), patients (BigQuery) and the app's window
    follow the same setting."""
    module = Path(__file__).parent.parent / "infra" / "modules" / "gcp"
    tables = (module / "bigquery.tf").read_text(encoding="utf-8")
    block = tables.split('"google_bigquery_table" "patients"')[1].split("\nresource ")[0]
    assert re.search(r'field\s+= "created_at"\s+expiration_ms = local.test_data_ttl_ms', block)
    assert "var.test_data_ttl_days * 24 * 60 * 60 * 1000" in tables
    policies = (module / "firestore.tf").read_text(encoding="utf-8")
    assert f'"{idempotency.LEDGER_COLLECTION}"' in policies
    service = (module / "cloud_run.tf").read_text(encoding="utf-8")
    for name in ("BOOKING_DEDUPE_WINDOW_DAYS", "BOOKING_RETENTION_DAYS"):
        assert "var.test_data_ttl_days" in service.split(f'"{name}"')[1].split("}")[0]


# --- LedgeredBookingWriter --------------------------------------------


def test_retry_after_restart_does_not_write_twice():
    """The INC-1 scenario: the process restarts (new inner writer, empty
    memory) but the ledger persists, so the retry never reaches the
    PMS."""
    ledger = InMemoryIdempotencyLedger()
    first_process = _CountingWriter()
    first = LedgeredBookingWriter(first_process, ledger).book_appointment(**_BOOKING)

    restarted_process = _CountingWriter()
    retry = LedgeredBookingWriter(restarted_process, ledger).book_appointment(**_BOOKING)

    assert restarted_process.calls == 0
    assert retry.confirmation_id == first.confirmation_id
    assert retry.was_duplicate_request is True


def test_pending_token_raises_in_progress_without_writing():
    """A pending booking raises an error and writes nothing."""
    ledger = InMemoryIdempotencyLedger()
    ledger.claim(
        token="k1",
        practice_id="p1",
        patient_id="id-1",
        tool_name="book_appointment",
        request_hash="h",
    )
    inner = _CountingWriter()
    with pytest.raises(BookingInProgressError):
        LedgeredBookingWriter(inner, ledger).book_appointment(**_BOOKING)
    assert inner.calls == 0


def test_ledger_down_fails_closed():
    """If the ledger is down, nothing is booked."""

    class _BrokenLedger:
        def claim(self, **_):
            raise ConnectionError("Firestore unreachable")

    inner = _CountingWriter()
    with pytest.raises(BookingLedgerUnavailableError):
        LedgeredBookingWriter(inner, _BrokenLedger()).book_appointment(**_BOOKING)
    assert inner.calls == 0


def test_pms_failure_releases_token_for_retry():
    """A PMS failure frees the booking for another try."""
    ledger = InMemoryIdempotencyLedger()
    with pytest.raises(RuntimeError):
        LedgeredBookingWriter(_CountingWriter(fail=True), ledger).book_appointment(**_BOOKING)
    healthy = _CountingWriter()
    confirmation = LedgeredBookingWriter(healthy, ledger).book_appointment(**_BOOKING)
    assert healthy.calls == 1 and confirmation.was_duplicate_request is False


# --- key: patient + reason --------------------------------------------


def test_reason_classifier():
    """The visit reason is read from the text, or is "general"."""
    assert classify_appointment_reason("I'd like to book a cleaning next week") == "cleaning"
    assert classify_appointment_reason("my molar hurts, can I come in?") == "tooth_pain"
    assert classify_appointment_reason("I need a checkup") == "checkup"
    assert classify_appointment_reason("I want to book an appointment") == "general"


def test_key_is_per_identified_patient_and_never_contains_the_patient_id():
    """The key is unique per patient and does not reveal their id."""
    key = patient_booking_key("p1", "pat-123", "cleaning")
    assert "pat-123" not in key
    assert key.startswith("p1:") and key.endswith(":cleaning")
    assert key == patient_booking_key("p1", "pat-123", "cleaning")
    assert key != patient_booking_key("p2", "pat-123", "cleaning")
    assert key != patient_booking_key("p1", "pat-456", "cleaning")


def test_same_patient_different_reason_gets_a_new_booking():
    """The same patient can book a visit for a different reason."""
    cleaning = book_through_dialog(client, call_id="CA-reason-cleaning")[-1]
    pain = book_through_dialog(client, call_id="CA-reason-pain", reason="my molar hurts")[-1]
    assert cleaning["booking_step"] == pain["booking_step"] == "booked"
    assert cleaning["booking_confirmation_id"] != pain["booking_confirmation_id"]


def test_turn_endpoint_dedupes_through_the_default_ledger():
    """Repeated bookings are caught through the turn endpoint too."""
    first = book_through_dialog(client, call_id="CA-dedupe-first")[-1]
    second = book_through_dialog(client, call_id="CA-dedupe-second")[-1]
    assert first["booking_confirmation_id"] == second["booking_confirmation_id"]
    assert "haven't created a second one" in second["response_text"]


# --- Firestore ledger, against a stand-in -----------------------------


class _Firestore:
    """One collection, whose transactions run one after the other, as
    Firestore does with two that touch the same document."""

    def __init__(self):
        self.documents, self.collections = {}, set()
        self._lock = threading.Lock()

    def transactional(self, step):
        """Stand in for firestore.transactional."""

        def run(transaction):
            with self._lock:
                return step(transaction)

        return run

    def transaction(self):
        return SimpleNamespace(
            set=lambda document, data: document.set(data),
            update=lambda document, data: document.update(data),
        )

    def collection(self, name):
        self.collections.add(name)
        return SimpleNamespace(document=lambda key: _Document(self.documents, key))


class _Document:
    def __init__(self, documents, key):
        self._documents, self._key = documents, key

    def get(self, transaction=None):
        data = self._documents.get(self._key)
        return SimpleNamespace(to_dict=lambda: None if data is None else dict(data))

    def set(self, data):
        self._documents[self._key] = dict(data)

    def update(self, data):
        self._documents[self._key].update(data)  # KeyError, as NotFound


@pytest.fixture
def store(monkeypatch):
    """A Firestore stand-in, in place of the SDK's module."""
    store = _Firestore()
    monkeypatch.setattr(idempotency, "firestore", store)
    return store


_CLAIM = dict(practice_id="p", patient_id="id-1", tool_name="book", request_hash="h")


def test_firestore_keeps_the_rules_of_the_ledger(store):
    """Pending blocks, failed frees, completed returns the
    confirmation until the window ends."""
    clock = _Clock()
    ledger = FirestoreIdempotencyLedger(store, dedupe_window_days=7, clock=clock)
    assert ledger.claim(token="t", **_CLAIM).claimed
    assert ledger.claim(token="t", **_CLAIM).existing.status == "pending"
    ledger.fail(token="t")
    assert ledger.claim(token="t", **_CLAIM).claimed
    ledger.complete(token="t", response_payload={"confirmation_id": "c1"})
    ledger.fail(token="t")  # too late: it is booked
    clock.now += timedelta(days=6)
    again = ledger.claim(token="t", **_CLAIM)
    assert not again.claimed and again.existing.response_payload == {"confirmation_id": "c1"}
    clock.now += timedelta(days=2)
    assert ledger.claim(token="t", **_CLAIM).claimed


def test_only_one_of_many_simultaneous_claims_wins(store):
    """INC-1: twenty retries at once write one appointment."""
    inner = _CountingWriter()
    writer = LedgeredBookingWriter(inner, FirestoreIdempotencyLedger(store))

    def book(_):
        try:
            return writer.book_appointment(**_BOOKING).confirmation_id
        except BookingInProgressError:
            return None

    with ThreadPoolExecutor(20) as pool:
        confirmations = set(pool.map(book, range(20)))
    assert inner.calls == 1 and len(confirmations - {None}) == 1


def test_a_transaction_that_runs_twice_keeps_its_own_claim(store, monkeypatch):
    """If the answer to a commit is lost and the step runs again, the
    claim is still ours and the booking goes on."""
    monkeypatch.setattr(store, "transactional", lambda step: lambda t: (step(t), step(t))[1])
    assert FirestoreIdempotencyLedger(store).claim(token="t", **_CLAIM).claimed


def test_a_booking_survives_a_restart_in_firestore(store):
    """A new process finds the booking and does not write again."""
    first = LedgeredBookingWriter(_CountingWriter(), FirestoreIdempotencyLedger(store))
    booked = first.book_appointment(**_BOOKING)
    inner = _CountingWriter()
    retry = LedgeredBookingWriter(inner, FirestoreIdempotencyLedger(store))
    again = retry.book_appointment(**_BOOKING)
    assert inner.calls == 0 and again.was_duplicate_request
    assert again.confirmation_id == booked.confirmation_id


def test_bookings_expire_only_when_a_retention_is_set(store):
    """An expired document counts as gone even before Firestore deletes
    it. Without a retention, nothing expires."""
    clock = _Clock()
    FirestoreIdempotencyLedger(store, clock=clock).claim(token="kept", **_CLAIM)
    assert "expire_at" not in store.documents["kept"]
    ledger = FirestoreIdempotencyLedger(store, retention_days=7, clock=clock)
    ledger.claim(token="t", **_CLAIM)
    assert store.documents["t"]["expire_at"] == clock.now + timedelta(days=7)
    clock.now += timedelta(days=7)
    assert ledger.claim(token="t", **_CLAIM).claimed


def test_completing_a_missing_claim_is_an_error(store):
    """So that it is logged as stuck, not taken for a success."""
    with pytest.raises(KeyError):
        FirestoreIdempotencyLedger(store).complete(token="gone", response_payload={})


_SLOT = Slot(
    provider="our hygienist",
    start=datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc),
    duration_minutes=30,
)


def _book(ledger, patient_id, inner=None):
    writer = LedgeredBookingWriter(inner or _CountingWriter(), ledger)
    return book_slot(
        practice_id="p1",
        patient_id=patient_id,
        reason="cleaning",
        slot=_SLOT,
        booking_writer=writer,
    )


def test_each_booking_says_whose_it_is(store, caplog):
    """Two patients with the same reason have a document each, with
    their own id. The id is not logged."""
    ledger = FirestoreIdempotencyLedger(store)
    with caplog.at_level(logging.INFO):
        assert [_book(ledger, p).status for p in ("id-1", "id-2")] == ["booked"] * 2
    assert {key: row["patient_id"] for key, row in store.documents.items()} == {
        patient_booking_key("p1", patient, "cleaning"): patient for patient in ("id-1", "id-2")
    }
    logged = f"{caplog.text} {[getattr(record, 'fields', {}) for record in caplog.records]}"
    assert "booked" in logged and "id-1" not in logged


def test_an_unfinished_booking_also_says_whose_it_is(store):
    """The patient is known before the write, so a failed or stuck
    booking can be resolved with them."""
    seen = []

    class _PmsDown:
        def book_appointment(self, **_):
            seen.extend(dict(row) for row in store.documents.values())
            raise ConnectionError("PMS down")

    assert _book(FirestoreIdempotencyLedger(store), "id-1", _PmsDown()).status == "failed"
    seen.extend(store.documents.values())
    assert [(row["status"], row["patient_id"]) for row in seen] == [
        ("pending", "id-1"),
        ("failed", "id-1"),
    ]


def test_a_booking_from_before_the_field_is_still_found(store):
    """A repeated request gets the same confirmation, not an error."""
    ledger = FirestoreIdempotencyLedger(store)
    first = _book(ledger, "id-1")
    for row in store.documents.values():
        del row["patient_id"]
        payload = json.loads(row["response_payload"])
        assert "id-1" not in str(payload)  # said once, in patient_id
        row["response_payload"] = json.dumps(payload | {"patient_name": "patient:id-1"})
    again = _book(ledger, "id-1")
    assert again.status == "already_booked"
    assert again.confirmation_id == first.confirmation_id


def test_a_whole_conversation_records_the_registry_id():
    """The id in the booking is the one of the patient's record."""
    book_through_dialog(client, call_id="CA-whose-1")
    rows = idempotency._demo_ledger._rows.values()
    assert [row["patient_id"] for row in rows] == [DEMO_PATIENTS[0][2]]
