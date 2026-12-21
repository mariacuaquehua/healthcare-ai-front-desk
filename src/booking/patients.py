"""
Patient registry lookup (ADR-038): who is calling, and are they a patient?

Before booking, the caller is identified by full name + date of birth —
the standard front-desk check, and the fields Open Dental's patient search
uses. The origin phone number is NOT the identity any more: two patients
who share a phone (a parent booking for a child) stay two patients.

Design rules:

- **Never through a model, never in a log.** Cloud DLP strips names and
  dates of birth before any model sees the turn, so the booking dialog
  (src/booking/dialog.py) reads them from the raw caller text, looks the
  patient up here and then forgets them. Only `patient_id` stays in the
  call session.
- **The registry stores a hash, not the name or the date of birth.**
  `identity_hash` = SHA-256 of practice + normalized first name + normalized
  last name + date of birth. A lookup compares hashes, so the BigQuery table
  holds no name and no birth date — only patient_id, status and the hash. Known limit (KNOWN_GAPS §2): name +
  birth date is a small search space, so the hash resists a casual reader,
  not a determined attacker with table access; a keyed hash (HMAC with a
  Secret Manager key) is the post-MVP fix.
- **The agent never registers anyone.** A caller with no record is handed to
  staff (product decision: new patients are registered by a person).
  Records come from the practice: `scripts/patient_record.py` prints the
  INSERT for one patient.
"""

from __future__ import annotations

import hashlib
import re
import threading
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Protocol

PatientStatus = str  # "active" | "inactive"


@dataclass(frozen=True)
class Patient:
    # Minimum necessary: an opaque id and whether the record may book. No
    # name is stored or returned, so none can reach a response (which the
    # Post-Guard model also reviews) or a log.
    patient_id: str
    status: PatientStatus


def normalize_name(text: str) -> str:
    """Lowercase, accents removed, letters only, single spaces:
    "José  O'Neil-Pérez" -> "jose o neil perez". Applied to both the
    stored record and the caller's words, so they compare equal."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-z\s]", " ", text.lower())
    return " ".join(text.split())


def split_full_name(full_name: str) -> tuple[str, str] | None:
    """First token = first name, the rest = last name(s), so a double
    surname ("Ana Lopez Garcia") is kept whole. None with fewer than two
    words. Limit (KNOWN_GAPS §2): a caller who adds a middle name the record
    does not have will not match; the dialog offers one retry, then staff."""
    tokens = normalize_name(full_name).split()
    if len(tokens) < 2:
        return None
    return tokens[0], " ".join(tokens[1:])


def identity_hash(practice_id: str, first_name: str, last_name: str, date_of_birth: date) -> str:
    material = f"{practice_id}|{normalize_name(first_name)}|{normalize_name(last_name)}|{date_of_birth.isoformat()}"
    return hashlib.sha256(material.encode()).hexdigest()


class PatientDirectory(Protocol):
    def find(self, practice_id: str, first_name: str, last_name: str, date_of_birth: date) -> list[Patient]:
        """Every record that matches. The dialog books only on exactly one:
        zero = not a patient (staff), two or more = ambiguous (staff)."""
        ...


class InMemoryPatientDirectory:
    """Fake: used locally and in tests. Seeded with fictional demo patients
    (see DEMO_PATIENTS) so the simulator can book end to end."""

    def __init__(self) -> None:
        self._by_hash: dict[tuple[str, str], list[Patient]] = {}
        self._lock = threading.Lock()

    def add(
        self,
        practice_id: str,
        first_name: str,
        last_name: str,
        date_of_birth: date,
        status: PatientStatus = "active",
        patient_id: str | None = None,
    ) -> Patient:
        patient = Patient(patient_id=patient_id or f"pat-{uuid.uuid4().hex[:12]}", status=status)
        key = (practice_id, identity_hash(practice_id, first_name, last_name, date_of_birth))
        with self._lock:
            self._by_hash.setdefault(key, []).append(patient)
        return patient

    def find(self, practice_id: str, first_name: str, last_name: str, date_of_birth: date) -> list[Patient]:
        key = (practice_id, identity_hash(practice_id, first_name, last_name, date_of_birth))
        with self._lock:
            return list(self._by_hash.get(key, []))


class BigQueryPatientDirectory:
    """Real: the `patients` table (infra/bigquery.tf). Parameterized query on
    the identity hash; the raw name and birth date never leave the process."""

    def __init__(self, project_id: str, dataset: str, client=None) -> None:
        if client is None:
            from google.cloud import bigquery  # deferred import, same as consent.py

            client = bigquery.Client(project=project_id)
        self._client = client
        self._table_fqn = f"{project_id}.{dataset}.patients"

    def find(self, practice_id: str, first_name: str, last_name: str, date_of_birth: date) -> list[Patient]:
        from google.cloud import bigquery

        query = f"""
        SELECT patient_id, status
        FROM `{self._table_fqn}`
        WHERE practice_id = @practice_id AND identity_hash = @identity_hash
        LIMIT 5
        """
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("practice_id", "STRING", practice_id),
                bigquery.ScalarQueryParameter(
                    "identity_hash", "STRING", identity_hash(practice_id, first_name, last_name, date_of_birth)
                ),
            ]
        )
        rows = self._client.query(query, job_config=job_config).result()
        return [Patient(patient_id=r.patient_id, status=r.status) for r in rows]


# Fictional demo patients for local runs and the simulator. Not real people.
DEMO_PRACTICE_ID = "demo-practice"
DEMO_PATIENTS: list[tuple[str, str, date, PatientStatus, str]] = [
    ("Ana", "Lopez", date(1990, 3, 14), "active", "pat-demo-ana"),
    ("Ben", "Carter", date(1985, 7, 2), "inactive", "pat-demo-ben"),
]


def _seeded_demo_directory() -> InMemoryPatientDirectory:
    directory = InMemoryPatientDirectory()
    for first, last, dob, status, patient_id in DEMO_PATIENTS:
        directory.add(DEMO_PRACTICE_ID, first, last, dob, status=status, patient_id=patient_id)
    return directory


_demo_directory = _seeded_demo_directory()


def get_patient_directory(settings) -> PatientDirectory:
    """Factory: BigQuery when a project is configured (same
    is_configured_for_gcp pattern as the consent gate), otherwise the shared
    in-memory directory with the demo patients."""
    if settings.is_configured_for_gcp:
        return BigQueryPatientDirectory(project_id=settings.gcp_project_id, dataset=settings.bq_dataset)
    return _demo_directory


def demo_directory() -> InMemoryPatientDirectory:
    """The shared in-memory directory, looked up at call time (tests reset it)."""
    return _demo_directory


def reset_demo_directory() -> InMemoryPatientDirectory:
    """Tests: a fresh, re-seeded in-memory directory."""
    global _demo_directory
    _demo_directory = _seeded_demo_directory()
    return _demo_directory
