"""
Phase 6 — Idempotent appointment writes (INC-1).

INC-1: PMS write retries without idempotency created 31 duplicate
appointments across 3 practices. The case's fix was an idempotency token
on every write + a confirmation read-back in the call script. Here:
`idempotency_key` is mandatory, and a second write with the same key
returns the ALREADY EXISTING confirmation instead of creating a new row
— no matter how many times the call is retried.

The real PMS integration lives in src/booking/opendental.py (Phase 8,
Open Dental only — the one PMS in the case with an open, documented
API). This module holds the interface and the Fake used by default.
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

from src.booking.idempotency import hash_request

logger = logging.getLogger("healthcare_ai_front_desk.booking")


@dataclass(frozen=True)
class AppointmentConfirmation:
    """An appointment that exists in the PMS."""

    confirmation_id: str
    practice_id: str
    patient_name: str
    provider: str
    start_time: str
    duration_minutes: int
    idempotency_key: str
    was_duplicate_request: bool


class BookingWriter(Protocol):
    """Writes appointments to a PMS."""

    def book_appointment(
        self,
        *,
        practice_id: str,
        patient_id: str,
        patient_name: str,
        provider: str,
        start_time: str,
        duration_minutes: int,
        idempotency_key: str,
    ) -> AppointmentConfirmation:
        """Write once per key; repeats return the first. `patient_id` is
        the registry's id, recorded with the booking (ADR-063)."""
        ...


class SlotTakenError(Exception):
    """The PMS refused the write: that provider already has an
    appointment at that time (someone else took it during the call).
    Nothing was written."""


class FakeBookingWriter:
    """Default implementation — see the module docstring. Idempotent on
    `idempotency_key`: a repeated key returns the original confirmation
    flagged `was_duplicate_request=True` and never writes a new row,
    regardless of whether the other fields changed between retries.

    Like a real schedule, one provider cannot have two appointments at
    the same start time: a different key for a taken slot raises
    SlotTakenError (ADR-038). In memory, per Cloud Run instance
    (ADR-029)."""

    def __init__(self) -> None:
        self._by_key: dict[str, AppointmentConfirmation] = {}
        self._taken: set[tuple[str, str, str]] = set()
        self._lock = threading.Lock()
        self._next_id = 1

    def is_taken(self, practice_id: str, provider: str, start_time: str) -> bool:
        """Whether the provider is busy at that time."""
        return (practice_id, provider, start_time) in self._taken

    def book_appointment(
        self,
        *,
        practice_id: str,
        patient_id: str,
        patient_name: str,
        provider: str,
        start_time: str,
        duration_minutes: int,
        idempotency_key: str,
    ) -> AppointmentConfirmation:
        """Book in memory, once per idempotency key."""
        with self._lock:
            existing = self._by_key.get(idempotency_key)
            if existing is not None:
                logger.info(
                    "Idempotency key already processed — returning the existing confirmation"
                )
                return AppointmentConfirmation(**{
                    **existing.__dict__,
                    "was_duplicate_request": True,
                })

            slot = (practice_id, provider, start_time)
            if slot in self._taken:
                raise SlotTakenError()

            confirmation = AppointmentConfirmation(
                confirmation_id=f"conf-{self._next_id:06d}",
                practice_id=practice_id,
                patient_name=patient_name,
                provider=provider,
                start_time=start_time,
                duration_minutes=duration_minutes,
                idempotency_key=idempotency_key,
                was_duplicate_request=False,
            )
            self._next_id += 1
            self._by_key[idempotency_key] = confirmation
            self._taken.add(slot)
            return confirmation


class BookingInProgressError(Exception):
    """The token is claimed but not completed: another request is
    writing it, or a previous one crashed mid-write. Never write again —
    hand off."""


class BookingLedgerUnavailableError(Exception):
    """The idempotency ledger could not be reached. Fail closed: no PMS
    write."""


class LedgeredBookingWriter:
    """
    INC-1: wraps any BookingWriter with the persistent idempotency
    ledger (src/booking/idempotency.py), so the "already booked" check
    survives restarts and is shared by every Cloud Run instance. The
    inner writer's own in-memory check stays as a second line of
    defense.

    - claim won       -> write to the PMS, then record the confirmation.
    - already done    -> return the stored confirmation, marked
                         was_duplicate_request=True.
    - still pending   -> BookingInProgressError (no second write).
    - ledger down     -> BookingLedgerUnavailableError (no write).
    - PMS write fails -> ledger entry marked failed so a retry can try
      again.

    Every outcome writes one `booking_ledger` log line (outcome,
    practice, hashed token — never the phone). Two outcomes mean a token
    is stuck in 'pending' and a person has to resolve it
    (docs/RUNBOOK.md, "A stuck booking"); both feed the
    `booking_ledger_stuck` alert:
    - complete_failed: the PMS write succeeded but complete() did not —
      the token is now stuck, and this is the moment it happened.
    - stale_pending: a retry found a token pending for longer than
      `stale_pending_after` — not a write in flight any more.
    """

    def __init__(
        self, inner: BookingWriter, ledger, stale_pending_after: timedelta = timedelta(minutes=10)
    ) -> None:
        self._inner = inner
        self._ledger = ledger
        self._stale_after = stale_pending_after

    @staticmethod
    def _log(
        outcome: str, practice_id: str, token: str, level: int = logging.INFO, **extra
    ) -> None:
        logger.log(
            level,
            "booking ledger %s",
            outcome,
            extra={
                "fields": {
                    "event": "booking_ledger",
                    "outcome": outcome,
                    "practice_id": practice_id,
                    # The token already hashes the phone; hash it again
                    # so the log cannot be joined back to the ledger row
                    # by a casual reader.
                    "token_ref": hashlib.sha256(token.encode()).hexdigest()[:16],
                    **extra,
                }
            },
        )

    @property
    def inner(self) -> BookingWriter:
        """The wrapped writer."""
        return self._inner

    def book_appointment(
        self,
        *,
        practice_id: str,
        patient_id: str,
        patient_name: str,
        provider: str,
        start_time: str,
        duration_minutes: int,
        idempotency_key: str,
    ) -> AppointmentConfirmation:
        """Write only after winning the ledger's claim."""
        request = {
            "practice_id": practice_id,
            "patient_name": patient_name,
            "provider": provider,
            "start_time": start_time,
            "duration_minutes": duration_minutes,
        }
        try:
            claim = self._ledger.claim(
                token=idempotency_key,
                practice_id=practice_id,
                patient_id=patient_id,
                tool_name="book_appointment",
                request_hash=hash_request(request),
            )
        except Exception as exc:  # noqa: BLE001 — any ledger failure fails closed
            logger.exception("Idempotency ledger unavailable; refusing to write to the PMS")
            self._log(
                "ledger_unavailable",
                practice_id,
                idempotency_key,
                logging.WARNING,
                error_type=type(exc).__name__,
            )
            raise BookingLedgerUnavailableError() from exc

        if not claim.claimed:
            existing = claim.existing
            if (
                existing is not None
                and existing.status == "completed"
                and existing.response_payload
            ):
                self._log("duplicate", practice_id, idempotency_key)
                return AppointmentConfirmation(**{
                    "patient_name": patient_name,
                    **existing.response_payload,
                    "was_duplicate_request": True,
                })
            age = self._pending_age_seconds(existing)
            if age is not None and age > self._stale_after.total_seconds():
                self._log(
                    "stale_pending",
                    practice_id,
                    idempotency_key,
                    logging.WARNING,
                    pending_seconds=round(age),
                )
            else:
                self._log(
                    "in_progress",
                    practice_id,
                    idempotency_key,
                    pending_seconds=None if age is None else round(age),
                )
            raise BookingInProgressError()

        try:
            confirmation = self._inner.book_appointment(
                practice_id=practice_id,
                patient_id=patient_id,
                patient_name=patient_name,
                provider=provider,
                start_time=start_time,
                duration_minutes=duration_minutes,
                idempotency_key=idempotency_key,
            )
        except SlotTakenError:
            # Nothing was written: release the token so the same patient
            # can book another time in the same call (ADR-038).
            self._ledger.fail(token=idempotency_key)
            self._log("slot_taken", practice_id, idempotency_key)
            raise
        except Exception as exc:
            self._ledger.fail(token=idempotency_key)
            self._log(
                "write_failed",
                practice_id,
                idempotency_key,
                logging.WARNING,
                error_type=type(exc).__name__,
            )
            raise
        # The entry already says whose it is (patient_id): not twice.
        payload = {k: v for k, v in confirmation.__dict__.items() if k != "patient_name"}
        try:
            self._ledger.complete(token=idempotency_key, response_payload=payload)
        except Exception as exc:  # noqa: BLE001 — see below
            # The appointment exists: don't report a failure to the
            # caller. The row stays 'pending', so a retry hands off
            # instead of writing again — the safe side of INC-1. A
            # person resolves it (§7.1).
            logger.exception("Booked, but could not mark the idempotency token completed")
            self._log(
                "complete_failed",
                practice_id,
                idempotency_key,
                logging.ERROR,
                confirmation_id=confirmation.confirmation_id,
                error_type=type(exc).__name__,
            )
            return confirmation
        self._log(
            "booked", practice_id, idempotency_key, confirmation_id=confirmation.confirmation_id
        )
        return confirmation

    @staticmethod
    def _pending_age_seconds(existing) -> float | None:
        created_at = getattr(existing, "created_at", None)
        if created_at is None:
            return None
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created_at).total_seconds()


_demo_booking_writer = FakeBookingWriter()


def demo_booking_writer() -> FakeBookingWriter:
    """The shared demo PMS, looked up at call time (tests replace
    it)."""
    return _demo_booking_writer
