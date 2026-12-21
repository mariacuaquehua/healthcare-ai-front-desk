"""
Prints the BigQuery INSERT that adds one patient to the registry the booking
dialog checks (ADR-038, table `patients` in infra/bigquery.tf).

The name and date of birth are typed at the prompt — not passed as
arguments — so they never land in the shell history, and they are not
printed: the statement carries only the identity hash, computed exactly as
the app computes it (src/booking/patients.py: identity_hash).

    python -m scripts.patient_record --project-id <PROJECT_ID> --practice-id demo-practice > patient.sql
    bq query --use_legacy_sql=false "$(cat patient.sql)"

The prompts go to stderr, so the file holds only the statement. Do not
paste the statement inside double quotes yourself: the table name is
quoted with backticks, which bash would run as a command and remove.
"$(cat patient.sql)" is safe — command output is not expanded again.

Staff registers patients; the phone agent never does (new callers are
handed to a person).
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import date

from src.booking.patients import identity_hash, split_full_name


def build_insert(
    *, project_id: str, dataset: str, practice_id: str, patient_id: str, status: str, hashed: str
) -> str:
    def literal(value: str) -> str:
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

    return (
        f"INSERT INTO `{project_id}.{dataset}.patients` "
        "(patient_id, practice_id, identity_hash, status, created_at) VALUES "
        f"({literal(patient_id)}, {literal(practice_id)}, {literal(hashed)}, {literal(status)}, CURRENT_TIMESTAMP());"
    )


def _ask(prompt: str) -> str:
    """Prompt on stderr, so `> patient.sql` captures only the statement."""
    sys.stderr.write(prompt)
    sys.stderr.flush()
    return input()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--dataset", default="practice_brain")
    parser.add_argument("--practice-id", required=True)
    parser.add_argument("--status", choices=["active", "inactive"], default="active")
    parser.add_argument("--patient-id", help="the PMS patient id; a random pat-... id if omitted")
    args = parser.parse_args()

    name = split_full_name(_ask("Patient first and last name, as on the record: "))
    if name is None:
        raise SystemExit("A first and a last name are required.")
    try:
        born = date.fromisoformat(_ask("Date of birth (YYYY-MM-DD): ").strip())
    except ValueError:
        raise SystemExit("Date of birth must be YYYY-MM-DD.") from None

    print(
        build_insert(
            project_id=args.project_id,
            dataset=args.dataset,
            practice_id=args.practice_id,
            patient_id=args.patient_id or f"pat-{uuid.uuid4().hex[:12]}",
            status=args.status,
            hashed=identity_hash(args.practice_id, name[0], name[1], born),
        )
    )


if __name__ == "__main__":
    main()
