"""
Registers one patient: asks for their name and birth date, makes their
8-digit code, and prints the BigQuery statement that adds them to the
registry (table `patients`, dataset `patient_registry`).

    python -m scripts.patient_record \\
        --project-id <PROJECT_ID> --practice-id demo-practice \\
        > patient.sql \\
        && bq query --use_legacy_sql=false "$(cat patient.sql)"

The code is shown on the screen: give it to the patient. The name and
birth date are only turned into a hash, the backup for whoever calls
without their code (ADR-064). The questions go to stderr, so they and
the answers stay out of patient.sql and of the shell history. Delete
patient.sql afterwards: it holds the code.

Somebody already registered is not added twice. If their record has no
code yet, it gets this one. "0 rows affected" means that nothing
changed: they already have a code, or this one was taken (very rare).

For a lost code, `--replace-code-of <PATIENT_ID>` gives that patient a
new one. The patient id does not change, so neither do their bookings.

Do not paste the statement inside double quotes yourself: the table name
is quoted with backticks, which bash would run as a command and remove.
"$(cat patient.sql)" is safe — command output is not expanded again.

Staff registers patients; the phone agent never does.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import date

from src.booking.patient_code import new_patient_code
from src.booking.patients import identity_hash, split_full_name


def _literal(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _code_is_free(table: str, practice_id: str, patient_code: str) -> str:
    # Staff run it by hand, and every value goes through _literal.
    return (
        f"NOT EXISTS (SELECT 1 FROM `{table}` WHERE practice_id = {_literal(practice_id)} "
        f"AND patient_code = {_literal(patient_code)})"  # nosec B608
    )


def build_registration(
    *,
    table: str,
    practice_id: str,
    patient_id: str,
    patient_code: str,
    hashed: str,
    status: str,
) -> str:
    """Return the statement that adds one patient, or gives a code to
    one registered without it."""
    # Staff run it by hand, and every value goes through _literal.
    return (
        f"MERGE `{table}` AS registered USING (SELECT {_literal(practice_id)} AS practice_id, "
        f"{_literal(hashed)} AS identity_hash, {_literal(patient_code)} AS patient_code "
        f"FROM UNNEST([1]) WHERE {_code_is_free(table, practice_id, patient_code)}) AS incoming "
        "ON registered.practice_id = incoming.practice_id "
        "AND registered.identity_hash = incoming.identity_hash "
        "WHEN MATCHED AND registered.patient_code IS NULL "
        "THEN UPDATE SET patient_code = incoming.patient_code "
        "WHEN NOT MATCHED THEN INSERT "
        "(patient_id, practice_id, identity_hash, patient_code, status, created_at) "
        f"VALUES ({_literal(patient_id)}, incoming.practice_id, incoming.identity_hash, "
        f"incoming.patient_code, {_literal(status)}, CURRENT_TIMESTAMP());"  # nosec B608
    )


def build_replacement(*, table: str, practice_id: str, patient_id: str, patient_code: str) -> str:
    """Return the UPDATE statement that changes a patient's code."""
    # Staff run it by hand, and every value goes through _literal.
    return (
        f"UPDATE `{table}` SET patient_code = {_literal(patient_code)} "
        f"WHERE practice_id = {_literal(practice_id)} AND patient_id = {_literal(patient_id)} "
        f"AND {_code_is_free(table, practice_id, patient_code)};"  # nosec B608
    )


def _ask(question: str) -> str:
    """Ask on stderr, so `> patient.sql` captures only the
    statement."""
    sys.stderr.write(question)
    sys.stderr.flush()
    return input()


def _ask_who(practice_id: str) -> str:
    """The hash of the patient's name and birth date."""
    name = split_full_name(_ask("Patient first and last name, as on the record: "))
    if name is None:
        raise SystemExit("A first and a last name are required.")
    try:
        born = date.fromisoformat(_ask("Date of birth (YYYY-MM-DD): ").strip())
    except ValueError:
        raise SystemExit("Date of birth must be YYYY-MM-DD.") from None
    return identity_hash(practice_id, *name, born)


def main() -> None:
    """Make a code and print the statement for one patient."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--dataset", default="patient_registry")
    parser.add_argument("--practice-id", required=True)
    parser.add_argument("--status", choices=["active", "inactive"], default="active")
    parser.add_argument("--replace-code-of", metavar="PATIENT_ID")
    args = parser.parse_args()

    patient = {
        "table": f"{args.project_id}.{args.dataset}.patients",
        "practice_id": args.practice_id,
        "patient_code": new_patient_code(),
    }
    if args.replace_code_of:
        statement = build_replacement(patient_id=args.replace_code_of, **patient)
    else:
        statement = build_registration(
            patient_id=str(uuid.uuid4()),
            hashed=_ask_who(args.practice_id),
            status=args.status,
            **patient,
        )
    sys.stderr.write(f"Patient code: {patient['patient_code']}\n")
    print(statement)


if __name__ == "__main__":
    main()
