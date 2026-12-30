"""
INC-1 — persistent idempotency ledger.

INC-1: PMS write retries without idempotency created 31 duplicate
appointments across 3 practices. Phase 6 made every write carry an
idempotency key, but the "already seen" check lived in process memory:
it did not survive a restart and was not shared between Cloud Run
instances. This module backs it with the `booking_ledger` collection in
Firestore (ADR-061; until then it was a BigQuery table, ADR-029).

Protocol, for every write tool:
  1. claim(token)    -> exactly one caller wins a 'pending' row for it.
  2. do the write    -> only the winner talks to the PMS.
  3. complete(token) -> store the response; later claims get it back.
     fail(token)     -> the write failed; it can be claimed again.

A token that is still 'pending' (another request is writing, or one
crashed mid-write) is NOT re-claimed automatically: the PMS may already
hold the appointment, so the safe answer is a staff handoff, never a
second write. Instead it is made visible: LedgeredBookingWriter logs
`booking_ledger` with outcome=complete_failed (the crash that leaves a
token stuck) or outcome=stale_pending (a retry found a pending token
older than the in-flight threshold); both feed an alert, and
docs/RUNBOOK.md ("A stuck booking") says how a person resolves it (check
the PMS, then mark completed or failed).

Dedupe window: the booking token is identified patient + reason (see
policy.patient_booking_key, ADR-038), so the ledger also enforces "one
open appointment per patient per reason". A completed entry older than
`dedupe_window_days` can be claimed again — otherwise a patient could
never book their next cleaning.

Each entry also has the `patient_id` of the registry (ADR-063), from
the claim on, so that staff can go from a patient to their bookings and
back. It is a random id, and it takes no part in the dedupe.

Fail-closed: if the ledger itself is unreachable, callers must NOT write
to the PMS (a duplicate appointment is the incident; a handoff is not).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Literal, Protocol

from src.google_sdk import firestore

logger = logging.getLogger("healthcare_ai_front_desk.booking")

LedgerStatus = Literal["pending", "completed", "failed"]

# Its TTL policy, in infra/modules/gcp/firestore.tf, repeats this id.
LEDGER_COLLECTION = "booking_ledger"


def hash_request(payload: dict) -> str:
    """Stable hash of the write's payload, stored to detect a token
    reused with different details (logged, not blocked — see
    claim())."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class LedgerEntry:
    """What the ledger holds for one token."""

    idempotency_token: str
    status: LedgerStatus
    request_hash: str
    response_payload: dict | None
    # When the current claim was made: tells a write in flight (seconds
    # old) from a stuck one (a crash between the PMS write and
    # complete()).
    created_at: datetime | None = None


@dataclass(frozen=True)
class ClaimResult:
    """Whether the claim was won, or what was there already."""

    claimed: bool
    existing: LedgerEntry | None  # set when claimed is False


class IdempotencyLedger(Protocol):
    """Lets each write happen once per token."""

    def claim(
        self,
        *,
        token: str,
        practice_id: str,
        patient_id: str,
        tool_name: str,
        request_hash: str,
    ) -> ClaimResult:
        """Try to win the right to write for this token."""
        ...

    def complete(self, *, token: str, response_payload: dict) -> None:
        """Store the result of the write."""
        ...

    def fail(self, *, token: str) -> None:
        """Release the token after a failed write."""
        ...


class InMemoryIdempotencyLedger:
    """Fake: same semantics as the Firestore ledger, in process memory.
    Used locally, in tests and in CI."""

    def __init__(
        self, dedupe_window_days: int = 30, clock=lambda: datetime.now(timezone.utc)
    ) -> None:
        self._rows: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._window = timedelta(days=dedupe_window_days)
        self._clock = clock

    def claim(
        self,
        *,
        token: str,
        practice_id: str,
        patient_id: str,
        tool_name: str,
        request_hash: str,
    ) -> ClaimResult:
        """Claim the token unless it is in use."""
        with self._lock:
            now = self._clock()
            row = self._rows.get(token)
            reclaimable = (
                row is None
                or row["status"] == "failed"
                or (row["status"] == "completed" and row["created_at"] < now - self._window)
            )
            if reclaimable:
                self._rows[token] = {
                    "patient_id": patient_id,
                    "status": "pending",
                    "request_hash": request_hash,
                    "response_payload": None,
                    "created_at": now,
                }
                return ClaimResult(claimed=True, existing=None)
            if row["request_hash"] != request_hash:
                logger.warning(
                    "Idempotency token reused with a different payload (tool=%s)", tool_name
                )
            return ClaimResult(
                claimed=False,
                existing=LedgerEntry(
                    token,
                    row["status"],
                    row["request_hash"],
                    row["response_payload"],
                    row["created_at"],
                ),
            )

    def complete(self, *, token: str, response_payload: dict) -> None:
        """Store the result of the write."""
        with self._lock:
            self._rows[token].update(status="completed", response_payload=response_payload)

    def fail(self, *, token: str) -> None:
        """Release the token after a failed write."""
        with self._lock:
            if token in self._rows:
                self._rows[token]["status"] = "failed"


class FirestoreIdempotencyLedger:
    """
    Real: one Firestore document per token, in the `booking_ledger`
    collection (ADR-061).

    claim() reads and writes in one transaction. If two requests claim
    the same token together, Firestore runs one after the other, so the
    second sees the first one's 'pending'. A commit whose answer is lost
    may be tried again: the claim_id tells our own claim from another's.

    With `retention_days`, each document carries `expire_at` and a TTL
    policy deletes it (infra/modules/gcp/firestore.tf). Firestore
    deletes late, so an expired document is treated as gone.
    """

    def __init__(
        self,
        client,
        dedupe_window_days: int = 30,
        retention_days: int = 0,
        clock=lambda: datetime.now(timezone.utc),
    ) -> None:
        self._client = client
        self._window = timedelta(days=dedupe_window_days)
        self._retention = timedelta(days=retention_days)
        self._clock = clock

    def _document(self, token: str):
        return self._client.collection(LEDGER_COLLECTION).document(token)

    def _transact(self, step):
        return firestore.transactional(step)(self._client.transaction())

    def claim(
        self,
        *,
        token: str,
        practice_id: str,
        patient_id: str,
        tool_name: str,
        request_hash: str,
    ) -> ClaimResult:
        """Claim the token unless it is in use."""
        document, claim_id = self._document(token), uuid.uuid4().hex

        def step(transaction) -> dict | None:
            """None if the claim is ours, or the document in use."""
            now = self._clock()
            row = document.get(transaction=transaction).to_dict()
            if row is not None and row["claim_id"] == claim_id:
                return None
            reclaimable = (
                row is None
                or row["status"] == "failed"
                or (row["status"] == "completed" and row["created_at"] < now - self._window)
                or (row.get("expire_at") is not None and row["expire_at"] <= now)
            )
            if not reclaimable:
                return row
            claimed = {
                "practice_id": practice_id,
                "patient_id": patient_id,
                "tool_name": tool_name,
                "request_hash": request_hash,
                "status": "pending",
                "claim_id": claim_id,
                "response_payload": None,
                "created_at": now,
                "completed_at": None,
            }
            if self._retention:
                claimed["expire_at"] = now + self._retention
            transaction.set(document, claimed)
            return None

        row = self._transact(step)
        if row is None:
            return ClaimResult(claimed=True, existing=None)
        if row["request_hash"] != request_hash:
            logger.warning(
                "Idempotency token reused with a different payload (tool=%s)", tool_name
            )
        payload = json.loads(row["response_payload"]) if row["response_payload"] else None
        return ClaimResult(
            claimed=False,
            existing=LedgerEntry(
                token, row["status"], row["request_hash"], payload, row["created_at"]
            ),
        )

    def complete(self, *, token: str, response_payload: dict) -> None:
        """Store the result of the write. Fails if the claim is gone."""
        self._document(token).update({
            "status": "completed",
            "response_payload": json.dumps(response_payload, default=str),
            "completed_at": self._clock(),
        })

    def fail(self, *, token: str) -> None:
        """Release the token if it is still pending."""
        document = self._document(token)

        def step(transaction) -> None:
            row = document.get(transaction=transaction).to_dict()
            if row is not None and row["status"] == "pending":
                transaction.update(document, {"status": "failed"})

        self._transact(step)


@lru_cache(maxsize=1)
def _firestore_client(project_id: str, database: str):
    return firestore.Client(project=project_id, database=database)


_demo_ledger: InMemoryIdempotencyLedger | None = None


def get_idempotency_ledger(settings) -> IdempotencyLedger:
    """Factory: Firestore when GCP is configured (same gate as
    consent.py), otherwise a process-wide in-memory ledger."""
    global _demo_ledger
    if settings.is_configured_for_gcp:
        return FirestoreIdempotencyLedger(
            _firestore_client(settings.gcp_project_id, settings.firestore_database),
            dedupe_window_days=settings.booking_dedupe_window_days,
            retention_days=settings.booking_retention_days,
        )
    if _demo_ledger is None:
        _demo_ledger = InMemoryIdempotencyLedger(
            dedupe_window_days=settings.booking_dedupe_window_days
        )
    return _demo_ledger
