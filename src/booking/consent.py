"""
Phase 6 — Consent gate (ADR-010, implemented now).

In Phase 3, ADR-010 recorded that the INC-5 consent gate was not
implemented yet because no real outbound action existed in the system.
This is that outbound action: confirming an appointment by SMS. The gate
is implemented here, not earlier, exactly as ADR-010 anticipated.

Business rule (INC-5, TCPA §13): an informational SMS (appointment
confirmation) needs "prior express consent"; it is never sent to a
number without a current consent record. This is independent of whether
the appointment itself was written — booking and notification are two
steps, and the second can fail without undoing the first (the
appointment stays in the system; the patient simply does not get the
SMS, and the flow must tell them to confirm it another way).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from src.google_sdk import bigquery

logger = logging.getLogger("healthcare_ai_front_desk.booking")


@dataclass(frozen=True)
class ConsentRecord:
    """One consent a caller gave."""

    phone_number: str
    consent_type: str  # "informational" | "marketing" — TCPA consent categories
    granted_at: str


class ConsentGate(Protocol):
    """Tells whether a caller may be texted."""

    def has_consent(self, phone_number: str, consent_type: str = "informational") -> bool:
        """Whether consent of this type is on file."""
        ...


class InMemoryConsentGate:
    """Fake: in-memory consent registry, explicitly seeded in tests. It
    never assumes consent by default — no record = no consent, just like
    the real gate."""

    def __init__(self, records: list[ConsentRecord] | None = None) -> None:
        self._records = {(r.phone_number, r.consent_type) for r in (records or [])}

    def grant(self, phone_number: str, consent_type: str, granted_at: str) -> None:
        """Record a caller's consent."""
        self._records.add((phone_number, consent_type))

    def has_consent(self, phone_number: str, consent_type: str = "informational") -> bool:
        """Whether consent of this type was recorded."""
        return (phone_number, consent_type) in self._records


class BigQueryConsentGate:
    """Real: a function over the `consent_registry` table (one record
    per number + consent type, with a timestamp and the consent source —
    never inferred from an inbound call, which is exactly the INC-5
    mistake: inbound-call consent is not the same as outbound consent).
    The app's identity cannot read the table, so it cannot list phone
    numbers (ADR-067)."""

    def __init__(self, project_id: str, dataset: str, client=None) -> None:
        self._client = client or bigquery.Client(project=project_id)
        self._function = f"{project_id}.{dataset}.find_consent"

    def has_consent(self, phone_number: str, consent_type: str = "informational") -> bool:
        """Whether consent of this type is in the table."""
        # A fixed name; the caller's data goes as parameters.
        query = f"SELECT n FROM `{self._function}`(@phone_number, @consent_type)"  # nosec B608
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("phone_number", "STRING", phone_number),
                bigquery.ScalarQueryParameter("consent_type", "STRING", consent_type),
            ]
        )
        rows = list(self._client.query(query, job_config=job_config).result())
        return rows[0].n > 0 if rows else False


_demo_consent_gate = InMemoryConsentGate()


def get_consent_gate(settings) -> ConsentGate:
    """Factory: real only if a project_id is configured, same
    is_configured_for_gcp pattern as the other get_*(). Fake by default:
    an InMemoryConsentGate SHARED at module level (same reason as
    _demo_writer in practice_brain.py) — with NO record seeded by
    default, so the failure mode is "blocks too much" and never "lets
    too much through" when someone forgets to seed consent in a test."""
    if settings.is_configured_for_gcp:
        return BigQueryConsentGate(
            project_id=settings.gcp_project_id, dataset=settings.patient_lookup_dataset
        )
    return _demo_consent_gate
