"""
INC-104 — persistent idempotency ledger.

INC-104: PMS write retries without idempotency created 31 duplicate
appointments across 3 practices. Phase 6 made every write carry an
idempotency key, but the "already seen" check lived in process memory: it
did not survive a restart and was not shared between Cloud Run instances.
This module backs it with the `idempotency_ledger` BigQuery table
(infra/bigquery.tf).

Protocol, for every write tool:
  1. claim(token)    -> exactly one caller wins a 'pending' row for the token.
  2. do the write    -> only the winner talks to the PMS.
  3. complete(token) -> store the response; later claims get it back.
     fail(token)     -> the write failed; the token can be claimed again.

A token that is still 'pending' (another request is writing, or one crashed
mid-write) is NOT re-claimed automatically: the PMS may already hold the
appointment, so the safe answer is a staff handoff, never a second write.
Instead it is made visible: LedgeredBookingWriter logs `booking_ledger`
with outcome=complete_failed (the crash that leaves a token stuck) or
outcome=stale_pending (a retry found a pending token older than the
in-flight threshold); both feed an alert, and docs/RUNBOOK.md §7.1 says how
a person resolves it (check the PMS, then mark completed or failed).

Dedupe window: the booking token is identified patient + reason (see
policy.patient_booking_key, ADR-038), so the ledger also enforces "one
open appointment per patient per reason". A completed entry older than
`dedupe_window_days` can be claimed again — otherwise a patient could never
book their next cleaning.

Fail-closed: if the ledger itself is unreachable, callers must NOT write to
the PMS (a duplicate appointment is the incident; a handoff is not).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Protocol

logger = logging.getLogger("healthcare_ai_front_desk.booking")

LedgerStatus = Literal["pending", "completed", "failed"]


def hash_request(payload: dict) -> str:
    """Stable hash of the write's payload, stored to detect a token reused
    with different details (logged, not blocked — see claim())."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


@dataclass(frozen=True)
class LedgerEntry:
    idempotency_token: str
    status: LedgerStatus
    request_hash: str
    response_payload: dict | None
    # When the current claim was made: tells a write in flight (seconds
    # old) from a stuck one (a crash between the PMS write and complete()).
    created_at: datetime | None = None


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    existing: LedgerEntry | None  # set when claimed is False


class IdempotencyLedger(Protocol):
    def claim(self, *, token: str, practice_id: str, tool_name: str, request_hash: str) -> ClaimResult: ...

    def complete(self, *, token: str, response_payload: dict) -> None: ...

    def fail(self, *, token: str) -> None: ...


class InMemoryIdempotencyLedger:
    """Fake: same semantics as the BigQuery ledger, in process memory. Used
    locally, in tests and in CI."""

    def __init__(self, dedupe_window_days: int = 30, clock=lambda: datetime.now(timezone.utc)) -> None:
        self._rows: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._window = timedelta(days=dedupe_window_days)
        self._clock = clock

    def claim(self, *, token: str, practice_id: str, tool_name: str, request_hash: str) -> ClaimResult:
        with self._lock:
            now = self._clock()
            row = self._rows.get(token)
            reclaimable = row is None or row["status"] == "failed" or (
                row["status"] == "completed" and row["created_at"] < now - self._window
            )
            if reclaimable:
                self._rows[token] = {
                    "status": "pending",
                    "request_hash": request_hash,
                    "response_payload": None,
                    "created_at": now,
                }
                return ClaimResult(claimed=True, existing=None)
            if row["request_hash"] != request_hash:
                logger.warning("Idempotency token reused with a different payload (tool=%s)", tool_name)
            return ClaimResult(
                claimed=False,
                existing=LedgerEntry(
                    token, row["status"], row["request_hash"], row["response_payload"], row["created_at"]
                ),
            )

    def complete(self, *, token: str, response_payload: dict) -> None:
        with self._lock:
            self._rows[token].update(status="completed", response_payload=response_payload)

    def fail(self, *, token: str) -> None:
        with self._lock:
            if token in self._rows:
                self._rows[token]["status"] = "failed"


class BigQueryIdempotencyLedger:
    """
    Real: the `idempotency_ledger` table.

    claim() is one MERGE + one read-back:
    - The MERGE inserts a 'pending' row with a random claim_id, or re-claims a
      'failed' / expired row. It has a WHEN MATCHED ... UPDATE branch on
      purpose: an INSERT-only MERGE does not conflict with a concurrent one
      in BigQuery, so two retries could both "win". With an UPDATE branch the
      statements are mutating DML on the same table and BigQuery runs them
      one after the other.
    - The read-back decides: the row's claim_id equals ours -> we won.

    Rows are written with DML only, never streaming inserts, so complete()
    can UPDATE them immediately (the streaming-buffer problem, ADR-024).

    Latency cost: each DML statement takes ~1-2 s, so a booking turn pays
    ~2-4 s extra. Accepted for the MVP (PRD names this table); see
    docs/KNOWN_GAPS.md §2 for the Firestore follow-up.
    """

    def __init__(self, project_id: str, dataset: str, dedupe_window_days: int = 30, client=None) -> None:
        if client is None:
            from google.cloud import bigquery  # deferred import, same as consent.py

            client = bigquery.Client(project=project_id)
        self._client = client
        self._table = f"{project_id}.{dataset}.idempotency_ledger"
        self._window_days = dedupe_window_days

    def _run(self, sql: str, params: list[tuple[str, str, object]]):
        from google.cloud import bigquery

        job_config = bigquery.QueryJobConfig(
            query_parameters=[bigquery.ScalarQueryParameter(name, type_, value) for name, type_, value in params]
        )
        return list(self._client.query(sql, job_config=job_config).result())

    def claim(self, *, token: str, practice_id: str, tool_name: str, request_hash: str) -> ClaimResult:
        claim_id = uuid.uuid4().hex
        self._run(
            f"""
            MERGE `{self._table}` T
            USING (SELECT @token AS idempotency_token) S
            ON T.idempotency_token = S.idempotency_token
            WHEN MATCHED AND (
              T.status = 'failed'
              OR (T.status = 'completed'
                  AND T.created_at < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @window_days DAY))
            ) THEN UPDATE SET
              claim_id = @claim_id, status = 'pending', request_hash = @request_hash,
              practice_id = @practice_id, tool_name = @tool_name,
              response_payload = NULL, created_at = CURRENT_TIMESTAMP(), completed_at = NULL
            WHEN MATCHED THEN UPDATE SET status = T.status
            WHEN NOT MATCHED THEN INSERT
              (idempotency_token, practice_id, tool_name, request_hash, status, claim_id, created_at)
              VALUES (@token, @practice_id, @tool_name, @request_hash, 'pending', @claim_id, CURRENT_TIMESTAMP())
            """,
            [
                ("token", "STRING", token),
                ("claim_id", "STRING", claim_id),
                ("request_hash", "STRING", request_hash),
                ("practice_id", "STRING", practice_id),
                ("tool_name", "STRING", tool_name),
                ("window_days", "INT64", self._window_days),
            ],
        )
        rows = self._run(
            f"""
            SELECT claim_id, status, request_hash, response_payload, created_at
            FROM `{self._table}` WHERE idempotency_token = @token
            """,
            [("token", "STRING", token)],
        )
        if not rows:
            raise RuntimeError("idempotency_ledger: claimed row not found on read-back")
        row = rows[0]
        if row.claim_id == claim_id:
            return ClaimResult(claimed=True, existing=None)
        if row.request_hash != request_hash:
            logger.warning("Idempotency token reused with a different payload (tool=%s)", tool_name)
        payload = json.loads(row.response_payload) if row.response_payload else None
        return ClaimResult(
            claimed=False,
            existing=LedgerEntry(token, row.status, row.request_hash, payload, getattr(row, "created_at", None)),
        )

    def complete(self, *, token: str, response_payload: dict) -> None:
        self._run(
            f"""
            UPDATE `{self._table}`
            SET status = 'completed', response_payload = @payload, completed_at = CURRENT_TIMESTAMP()
            WHERE idempotency_token = @token
            """,
            [("token", "STRING", token), ("payload", "STRING", json.dumps(response_payload, default=str))],
        )

    def fail(self, *, token: str) -> None:
        self._run(
            f"UPDATE `{self._table}` SET status = 'failed' WHERE idempotency_token = @token AND status = 'pending'",
            [("token", "STRING", token)],
        )


_demo_ledger: InMemoryIdempotencyLedger | None = None


def get_idempotency_ledger(settings) -> IdempotencyLedger:
    """Factory: BigQuery when GCP is configured (same gate as consent.py),
    otherwise a process-wide in-memory ledger."""
    global _demo_ledger
    if settings.is_configured_for_gcp:
        return BigQueryIdempotencyLedger(
            project_id=settings.gcp_project_id,
            dataset=settings.bq_dataset,
            dedupe_window_days=settings.booking_dedupe_window_days,
        )
    if _demo_ledger is None:
        _demo_ledger = InMemoryIdempotencyLedger(dedupe_window_days=settings.booking_dedupe_window_days)
    return _demo_ledger
