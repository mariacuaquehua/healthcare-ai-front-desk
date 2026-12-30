"""
Finds and resolves a stuck booking (docs/RUNBOOK.md, "A stuck booking"):
a ledger document that stayed 'pending' because the app stopped between
writing the appointment and recording it.

    python3 -m scripts.stuck_booking --project-id P --database D list
    python3 -m scripts.stuck_booking --project-id P --database D \\
        failed <token>
    python3 -m scripts.stuck_booking --project-id P --database D \\
        completed <token> --confirmation-id ID --provider NAME \\
        --start-time TIME

Look for the appointment in the practice's system first: `failed` lets
the patient book again, so using it on a booking that exists would
create a second one. It uses your own gcloud session, changes only a
document that is still 'pending', and never deletes one.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

COLLECTION = "booking_ledger"  # src/booking/idempotency.py
FIRESTORE = "https://firestore.googleapis.com/v1/"
STUCK_AFTER = timedelta(minutes=10)


def _call(url: str, body: dict | None = None, method: str = "GET") -> object:
    """Ask Firestore. The gcloud token goes to no other address."""
    if not url.startswith(FIRESTORE):
        raise ValueError("Not a Firestore address.")
    token = subprocess.run(
        ["gcloud", "auth", "print-access-token"], capture_output=True, text=True, check=True
    ).stdout.strip()
    request = urllib.request.Request(  # noqa: S310 — always https, checked above
        url,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method=method,
    )
    # Always https, checked above.
    with urllib.request.urlopen(request, timeout=30) as answer:  # noqa: S310  # nosec B310
        return json.load(answer)


def stuck(rows: list[dict], now: datetime) -> list[str]:
    """One line per document pending for over ten minutes, with its
    patient: "unknown" in a document older than that field."""
    lines = []
    for row in rows:
        document = row.get("document")
        if not document:
            continue
        created = document["fields"]["created_at"]["timestampValue"]
        since = datetime.fromisoformat(created.split(".")[0].rstrip("Z") + "+00:00")
        if now - since > STUCK_AFTER:
            token = document["name"].rsplit("/", 1)[1]
            patient = document["fields"].get("patient_id", {}).get("stringValue", "unknown")
            lines.append(f"{token}  pending since {since:%F %T} UTC  patient {patient}")
    return lines


def resolution(token: str, args: argparse.Namespace) -> dict[str, dict]:
    """The fields that a resolved document gets."""
    if args.action == "failed":
        return {"status": {"stringValue": "failed"}}
    payload = {
        "confirmation_id": args.confirmation_id,
        "practice_id": token.split(":")[0],
        "provider": args.provider,
        "start_time": args.start_time,
        "duration_minutes": args.duration_minutes,
        "idempotency_key": token,
        "was_duplicate_request": False,
    }
    return {
        "status": {"stringValue": "completed"},
        "response_payload": {"stringValue": json.dumps(payload)},
        "completed_at": {"timestampValue": f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ}"},
    }


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Find and resolve a stuck booking.")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--database", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("failed").add_argument("token")
    completed = actions.add_parser("completed")
    completed.add_argument("token")
    for name in ("--confirmation-id", "--provider", "--start-time"):
        completed.add_argument(name, required=True)
    completed.add_argument("--duration-minutes", type=int, default=30)
    return parser.parse_args()


def main() -> None:
    """Run one action."""
    args = _arguments()
    base = (
        f"{FIRESTORE}projects/{quote(args.project_id)}/databases/{quote(args.database)}/documents"
    )
    if args.action == "list":
        status = {"field": {"fieldPath": "status"}, "op": "EQUAL"}
        status["value"] = {"stringValue": "pending"}
        query = {"from": [{"collectionId": COLLECTION}], "where": {"fieldFilter": status}}
        rows = _call(f"{base}:runQuery", {"structuredQuery": query}, "POST")
        print("\n".join(stuck(rows, datetime.now(timezone.utc))) or "No stuck bookings.")
        return
    url = f"{base}/{COLLECTION}/{quote(args.token, safe='')}"
    document = _call(url)
    if document["fields"]["status"]["stringValue"] != "pending":
        sys.exit("Nothing changed: it is not pending any more.")
    fields = resolution(args.token, args)
    # Only if nobody changed it since it was read.
    options = [("updateMask.fieldPaths", name) for name in fields]
    options.append(("currentDocument.updateTime", document["updateTime"]))
    _call(f"{url}?{urlencode(options)}", {"fields": fields}, "PATCH")
    print(f"Marked {args.action}.")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        sys.exit(f"Firestore answered {error.code}: {error.read().decode()[:300]}")
    except subprocess.CalledProcessError as error:
        sys.exit(error.stderr.strip())
