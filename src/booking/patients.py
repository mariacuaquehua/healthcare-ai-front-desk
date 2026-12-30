"""
Patient registry lookup: who is calling, and are they a patient?

Before booking, the caller is identified by their patient code, 8 random
digits given by staff (ADR-062). Whoever does not have it is looked up
by full name and birth date (ADR-064). The phone number is NOT the
identity: two patients who share a phone stay two patients.

Design rules:

- **The registry holds no name and no birth date.** Only an opaque
  `patient_id` (UUID), the code, the status and `identity_hash` =
  SHA-256 of practice + normalized name + birth date, used only as the
  backup. Known limit: name + birth date is a small search space, so
  the hash resists a casual reader, not a determined attacker with
  access to the table.
- **Never in a log, a checkpoint or a model.** The code, the name and
  the birth date are used for the lookup and then forgotten. Only
  `patient_id` stays in the call.
- **The agent never registers anyone.** A caller without a record, or
  without their code, is handed to staff. `scripts/patient_record.py`
  makes the code and prints the statement for one patient.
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

from src.booking.patient_code import new_patient_code
from src.google_sdk import bigquery

PatientStatus = str  # "active" | "inactive"


@dataclass(frozen=True)
class Patient:
    """A registry record, without personal data."""

    # Minimum necessary: an opaque id and whether the record may book.
    # The id is a UUID, one per person: two people with one id would
    # share their bookings. No name is stored or returned, so none can
    # reach a response (which the Post-Guard model also reviews) or a
    # log.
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
    words. Limit: a caller who adds a middle name the
    record does not have will not match; the dialog offers one retry,
    then staff."""
    tokens = normalize_name(full_name).split()
    if len(tokens) < 2:
        return None
    return tokens[0], " ".join(tokens[1:])


def identity_hash(practice_id: str, first_name: str, last_name: str, date_of_birth: date) -> str:
    """Hash a practice's patient by name and birth date."""
    material = (
        f"{practice_id}|{normalize_name(first_name)}|{normalize_name(last_name)}"
        f"|{date_of_birth.isoformat()}"
    )
    return hashlib.sha256(material.encode()).hexdigest()


class PatientDirectory(Protocol):
    """Finds patients by their code or, without it, by who they are."""

    def find(self, practice_id: str, patient_code: str) -> list[Patient]:
        """Every record that matches. The dialog books only on exactly
        one: two or more = ambiguous (staff)."""
        ...

    def find_by_identity(
        self, practice_id: str, first_name: str, last_name: str, date_of_birth: date
    ) -> list[Patient]:
        """Every record with this name and birth date, with the same
        rule."""
        ...


class InMemoryPatientDirectory:
    """Fake: used locally and in tests. Seeded with fictional demo
    patients (see DEMO_PATIENTS) so the simulator can book end to
    end."""

    def __init__(self) -> None:
        # (practice, code) and (practice, identity hash) -> records.
        self._records: dict[tuple[str, str], list[Patient]] = {}
        self._lock = threading.Lock()

    def add(
        self,
        practice_id: str,
        patient_code: str | None = None,
        status: PatientStatus = "active",
        patient_id: str | None = None,
        identity: tuple[str, str, date] | None = None,
    ) -> Patient:
        """Register a fictional patient. `identity`: first name, last
        name and birth date."""
        patient = Patient(patient_id=patient_id or str(uuid.uuid4()), status=status)
        keys = [patient_code or new_patient_code()]
        if identity is not None:
            keys.append(identity_hash(practice_id, *identity))
        with self._lock:
            for key in keys:
                self._records.setdefault((practice_id, key), []).append(patient)
        return patient

    def find(self, practice_id: str, patient_code: str) -> list[Patient]:
        """Return every record that matches."""
        with self._lock:
            return list(self._records.get((practice_id, patient_code), []))

    def find_by_identity(
        self, practice_id: str, first_name: str, last_name: str, date_of_birth: date
    ) -> list[Patient]:
        """Return every record that matches."""
        return self.find(
            practice_id, identity_hash(practice_id, first_name, last_name, date_of_birth)
        )


class BigQueryPatientDirectory:
    """Real: two functions over the `patients` table
    (infra/modules/gcp/patient_lookup.tf), with parameters. Each finds
    one patient; the app's identity cannot read the table (ADR-067). The
    name and birth date never leave the process."""

    def __init__(self, project_id: str, dataset: str, client=None) -> None:
        if client is None:
            client = bigquery.Client(project=project_id)
        self._client = client
        self._functions = f"{project_id}.{dataset}"

    def find(self, practice_id: str, patient_code: str) -> list[Patient]:
        """Return every record that matches."""
        return self._call("find_patient_by_code", practice_id, patient_code)

    def find_by_identity(
        self, practice_id: str, first_name: str, last_name: str, date_of_birth: date
    ) -> list[Patient]:
        """Return every record that matches."""
        hashed = identity_hash(practice_id, first_name, last_name, date_of_birth)
        return self._call("find_patient_by_identity", practice_id, hashed)

    def _call(self, function: str, practice_id: str, value: str) -> list[Patient]:
        # Fixed names; the values go as parameters.
        query = (
            f"SELECT patient_id, status FROM `{self._functions}.{function}`"  # nosec B608
            "(@practice_id, @value)"
        )
        job_config = bigquery.QueryJobConfig(
            query_parameters=[
                bigquery.ScalarQueryParameter("practice_id", "STRING", practice_id),
                bigquery.ScalarQueryParameter("value", "STRING", value),
            ]
        )
        rows = self._client.query(query, job_config=job_config).result()
        return [Patient(patient_id=r.patient_id, status=r.status) for r in rows]


# Fictional demo patients for local runs and the simulator: code,
# status, id, and who they are. Not real people.
DEMO_PRACTICE_ID = "demo-practice"
DEMO_PATIENTS: list[tuple[str, PatientStatus, str, tuple[str, str, date]]] = [
    (
        "40718263",
        "active",
        "5c1f0c0e-6d0b-4b7e-9a53-2f4f1f0a7d11",
        ("Ana", "Lopez", date(1990, 3, 14)),
    ),
    (
        "59302817",
        "inactive",
        "b8a7e3d2-91c4-4f36-8e0d-7c65d1b9e422",
        ("Ben", "Carter", date(1985, 7, 2)),
    ),
]


def _seeded_demo_directory() -> InMemoryPatientDirectory:
    directory = InMemoryPatientDirectory()
    for code, status, patient_id, identity in DEMO_PATIENTS:
        directory.add(DEMO_PRACTICE_ID, code, status, patient_id, identity)
    return directory


_demo_directory = _seeded_demo_directory()


def get_patient_directory(settings) -> PatientDirectory:
    """Factory: BigQuery when a project is configured (same
    is_configured_for_gcp pattern as the consent gate), otherwise the
    shared in-memory directory with the demo patients."""
    if settings.is_configured_for_gcp:
        return BigQueryPatientDirectory(
            project_id=settings.gcp_project_id, dataset=settings.patient_lookup_dataset
        )
    return _demo_directory


def demo_directory() -> InMemoryPatientDirectory:
    """The shared in-memory directory, looked up at call time (tests
    reset it)."""
    return _demo_directory


def reset_demo_directory() -> InMemoryPatientDirectory:
    """Tests: a fresh, re-seeded in-memory directory."""
    global _demo_directory
    _demo_directory = _seeded_demo_directory()
    return _demo_directory
