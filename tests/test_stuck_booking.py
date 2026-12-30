"""The script that finds and resolves a stuck booking."""

import json
import sys
from datetime import datetime, timezone

import pytest

from scripts import stuck_booking
from src.booking.idempotency import LEDGER_COLLECTION
from src.booking.scheduling import AppointmentConfirmation

TOKEN = "demo-practice:fake123:cleaning"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def _row(created, token=TOKEN, **fields):
    name = f"projects/p/databases/d/documents/booking_ledger/{token}"
    fields["created_at"] = {"timestampValue": created}
    return {"document": {"name": name, "fields": fields}}


def test_only_old_pending_bookings_are_listed():
    """A write in progress is not stuck. The patient is shown, if the
    document has one."""
    rows = [
        _row("2026-12-30T11:40:00.123456Z", patient_id={"stringValue": "id-1"}),
        _row("2026-12-30T11:40:00Z", "old"),
        _row("2026-12-30T11:59:00Z", "new"),
        {},
    ]
    since = "pending since 2026-12-30 11:40:00 UTC"
    assert stuck_booking.stuck(rows, NOW) == [
        f"{TOKEN}  {since}  patient id-1",
        f"old  {since}  patient unknown",
    ]
    assert stuck_booking.COLLECTION == LEDGER_COLLECTION


def _run(monkeypatch, status, *action):
    """Run the script against a stand-in; returns the changes sent."""
    sent = []

    def call(url, body=None, method="GET"):
        if method == "PATCH":
            sent.append((url, body))
        return {
            "fields": {"status": {"stringValue": status}},
            "updateTime": "2026-12-30T11:40:00Z",
        }

    monkeypatch.setattr(stuck_booking, "_call", call)
    monkeypatch.setattr(sys, "argv", ["x", "--project-id", "p", "--database", "d", *action])
    stuck_booking.main()
    return sent


def test_a_booking_that_exists_is_completed_with_its_confirmation(monkeypatch):
    """The app can read back what the script stores."""
    details = ["--confirmation-id", "c-9", "--provider", "Dr. X", "--start-time", "2027-01-04"]
    url, body = _run(monkeypatch, "pending", "completed", TOKEN, *details)[0]
    stored = json.loads(body["fields"]["response_payload"]["stringValue"])
    assert "patient_name" not in stored  # the document says whose it is
    assert AppointmentConfirmation(patient_name="x", **stored).confirmation_id == "c-9"
    assert stored["practice_id"] == "demo-practice"
    assert "currentDocument.updateTime=" in url


def test_only_a_pending_booking_can_be_released(monkeypatch):
    """Releasing a finished one would allow a second appointment."""
    assert _run(monkeypatch, "pending", "failed", TOKEN)[0][1] == {
        "fields": {"status": {"stringValue": "failed"}}
    }
    with pytest.raises(SystemExit, match="not pending"):
        _run(monkeypatch, "completed", "failed", TOKEN)


@pytest.mark.parametrize("url", ["file:///etc/hosts", "https://example.com/v1/"])
def test_the_token_only_goes_to_firestore(monkeypatch, url):
    """Another address is refused before the token is even read."""
    monkeypatch.setattr(stuck_booking.subprocess, "run", lambda *a, **k: pytest.fail("token read"))
    with pytest.raises(ValueError):
        stuck_booking._call(url)
