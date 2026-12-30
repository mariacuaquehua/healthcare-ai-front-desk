"""
Booking policy shared by every booking path.

Two callers book appointments: the booking dialog
(src/booking/dialog.py, used by /agents/turn) and the `book_appointment`
MCP tool (src/mcp_server/server.py). Both MUST apply the same rules, so
the rules live here, once:

- the appointment reason (PRD: "appointment purpose",
  minimum-necessary),
- the INC-1 idempotency key — identified PATIENT + reason, never per
  call (ADR-029; since ADR-038 the patient is a registry record, not the
  phone),
- the write itself: a ledger-backed write for one open slot, and what
  each failure means (slot taken, token pending, ledger down, PMS
  error).

The caller is told what the ledger and PMS actually returned, never what
a model thinks happened (Quality Bar: "confirmed back to the caller").
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Literal

from src.booking.availability import Slot
from src.booking.scheduling import (
    AppointmentConfirmation,
    BookingInProgressError,
    BookingLedgerUnavailableError,
    BookingWriter,
    SlotTakenError,
)

logger = logging.getLogger("healthcare_ai_front_desk.booking")

# INC-1 + PRD "appointment purpose": a coarse reason, part of the key.
# Order matters: the first match wins, most specific first. English
# keywords only, like the cancel/reschedule classifier (ADR-025).
_REASON_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("cleaning", re.compile(r"\b(clean\w*|hygien\w*|polish\w*)\b", re.IGNORECASE)),
    (
        "tooth_pain",
        re.compile(
            r"\b(tooth ?ache|pain\w*|hurt(?:s|ing)?|sore|molar|wisdom tooth)\b", re.IGNORECASE
        ),
    ),
    ("filling", re.compile(r"\b(filling|cavit\w*)\b", re.IGNORECASE)),
    ("extraction", re.compile(r"\b(extract\w*|pull(ed)? (a |my )?tooth)\b", re.IGNORECASE)),
    ("crown", re.compile(r"\b(crown|bridge|veneer)s?\b", re.IGNORECASE)),
    ("whitening", re.compile(r"\bwhite(?:n\w*|r)\b", re.IGNORECASE)),
    ("checkup", re.compile(r"\b(check[- ]?up|exam\w*|x-?rays?)\b", re.IGNORECASE)),
    ("consultation", re.compile(r"\b(consult\w*|second opinion|new patient)\b", re.IGNORECASE)),
]

APPOINTMENT_REASONS: tuple[str, ...] = tuple(reason for reason, _ in _REASON_PATTERNS) + (
    "general",
)

AppointmentReason = Literal[
    "cleaning",
    "tooth_pain",
    "filling",
    "extraction",
    "crown",
    "whitening",
    "checkup",
    "consultation",
    "general",
]

# How the reason is said to the caller ("a cleaning", "a visit for tooth
# pain").
_SPOKEN_REASON = {
    "cleaning": "a cleaning",
    "tooth_pain": "a visit for tooth pain",
    "filling": "a filling",
    "extraction": "an extraction",
    "crown": "a crown appointment",
    "whitening": "a whitening appointment",
    "checkup": "a checkup",
    "consultation": "a consultation",
    "general": "an appointment",
}


def classify_appointment_reason(text: str) -> str:
    """Return the known reason the text mentions."""
    for reason, pattern in _REASON_PATTERNS:
        if pattern.search(text):
            return reason
    return "general"


def normalize_reason(reason: str | None) -> str:
    """A reason from a model or a client is only trusted if it is one of
    the known values; anything else becomes 'general'."""
    return reason if reason in APPOINTMENT_REASONS else "general"


def spoken_reason(reason: str) -> str:
    """Return the reason as it is said to the caller."""
    return _SPOKEN_REASON.get(reason, "an appointment")


def patient_booking_key(practice_id: str, patient_id: str, reason: str) -> str:
    """INC-1 key, decided with the product owner: one open appointment
    per PATIENT per REASON, not per call — a patient never needs two
    separate bookings to have the same molar checked, and a retry of the
    same request must not create a second one. Since ADR-038 the patient
    is the identified registry record, so two patients sharing a phone
    no longer collide. Hashed so that the key itself never shows the
    patient id; the ledger keeps that in its own field (ADR-063)."""
    patient_ref = hashlib.sha256(f"{practice_id}:{patient_id}".encode()).hexdigest()[:16]
    return f"{practice_id}:{patient_ref}:{reason}"


BookingStatus = Literal[
    "booked", "already_booked", "slot_taken", "in_progress", "unavailable", "failed"
]


@dataclass(frozen=True)
class BookingResult:
    """What came out of one attempt to book."""

    status: BookingStatus
    reason: str
    confirmation: AppointmentConfirmation | None = None

    @property
    def confirmation_id(self) -> str | None:
        """The confirmation number, if there is one."""
        return self.confirmation.confirmation_id if self.confirmation else None


def book_slot(
    *, practice_id: str, patient_id: str, reason: str, slot: Slot, booking_writer: BookingWriter
) -> BookingResult:
    """One ledger-backed write for an identified patient and an open
    slot.

    - booked / already_booked: a confirmation exists (already_booked =
      this patient already has one for this reason; it is returned, not
      rewritten);
    - slot_taken: the PMS refused, someone took the time — offer others;
    - in_progress: the token is pending (a concurrent write, or a crash)
      — never write again, hand off (INC-1);
    - unavailable: the ledger is down — fail closed, nothing written;
    - failed: the PMS write raised; the token was released for a
      retry."""
    reason = normalize_reason(reason)
    try:
        confirmation = booking_writer.book_appointment(
            practice_id=practice_id,
            patient_id=patient_id,
            # The PMS needs to know whose appointment it is; the
            # registry id is enough for the demo PMS (a real PMS takes
            # its own PatNum).
            patient_name=f"patient:{patient_id}",
            provider=slot.provider,
            start_time=slot.start.isoformat(),
            duration_minutes=slot.duration_minutes,
            idempotency_key=patient_booking_key(practice_id, patient_id, reason),
        )
    except SlotTakenError:
        return BookingResult(status="slot_taken", reason=reason)
    except BookingInProgressError:
        logger.info(
            "booking token still pending (reason=%s), handed off without a second write", reason
        )
        return BookingResult(status="in_progress", reason=reason)
    except BookingLedgerUnavailableError:
        return BookingResult(status="unavailable", reason=reason)
    except Exception as exc:  # noqa: BLE001 — a PMS error must not become a 500 mid-call
        logger.warning("PMS write failed (%s); handed off", type(exc).__name__)
        return BookingResult(status="failed", reason=reason)
    status: BookingStatus = "already_booked" if confirmation.was_duplicate_request else "booked"
    return BookingResult(status=status, reason=reason, confirmation=confirmation)


# How an approved confirmation SMS actually leaves the system.
# "simulated": no SMS provider is connected (real telephony is out of
# the MVP — PRD), so the consent check runs for real but nothing reaches
# the phone. Every outward-facing surface reports this value
# (TurnResponse.sms_delivery, the MCP tool result, turn_telemetry, the
# simulator) and the caller is told the truth, so "sms_sent" is never
# mistaken for a delivered message. Switch to "provider" only together
# with a real SMS integration (docs/KNOWN_GAPS.md).
SmsDelivery = Literal["simulated", "provider"]
SMS_DELIVERY: SmsDelivery = "simulated"


def sms_sentence() -> str:
    """What a caller with consent hears about the confirmation text,
    always the truth. Without consent no text is mentioned."""
    if SMS_DELIVERY == "provider":
        return "I've texted you a confirmation."
    # No SMS provider is connected: never claim a text was sent when
    # nothing will arrive.
    return "Texting isn't connected in this demo, so you won't receive one."


def confirmation_sms_text(confirmation_id: str) -> str:
    """Fixed template: appointment basics only (Quality Bar §3), never
    composed by a model."""
    return (
        f"Your appointment is confirmed (ref {confirmation_id}). "
        "Call us if you need to change it. Reply STOP to opt out."
    )
