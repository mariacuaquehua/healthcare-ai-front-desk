"""
Booking policy shared by every booking path.

Two callers book appointments: the deterministic booking branch in
src/agents/scheduler_agent.py (the Fake orchestrator, and the ADK
orchestrator's fallback) and the `book_appointment` MCP tool
(src/mcp_server/server.py) that the ADK booking agent calls over the
protocol. Both MUST apply the same rules, so the rules live here, once:

- the appointment reason (PRD: "appointment purpose", minimum-necessary),
- the INC-104 idempotency key — patient + reason, never per call (ADR-029),
- what happens without a callback number, a pending token, or a down ledger,
- and the exact sentence the caller hears. The caller is told what the
  ledger and PMS actually returned, never what a model thinks happened
  (Quality Bar: "confirmed back to the caller").
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Literal

from src.booking.scheduling import BookingInProgress, BookingLedgerUnavailable, BookingWriter

logger = logging.getLogger("healthcare_ai_front_desk.booking")

# INC-104 + PRD "appointment purpose": a coarse reason, part of the key.
# Order matters: the first match wins, most specific first. English keywords
# only, like the cancel/reschedule classifier (KNOWN_GAPS §8).
_REASON_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("cleaning", re.compile(r"\b(clean\w*|hygien\w*|polish\w*)\b", re.IGNORECASE)),
    ("tooth_pain", re.compile(r"\b(tooth ?ache|pain\w*|hurts?|sore|molar|wisdom tooth)\b", re.IGNORECASE)),
    ("filling", re.compile(r"\b(filling|cavit\w*)\b", re.IGNORECASE)),
    ("extraction", re.compile(r"\b(extract\w*|pull(ed)? (a |my )?tooth)\b", re.IGNORECASE)),
    ("crown", re.compile(r"\b(crown|bridge|veneer)s?\b", re.IGNORECASE)),
    ("whitening", re.compile(r"\bwhiten\w*\b", re.IGNORECASE)),
    ("checkup", re.compile(r"\b(check[- ]?up|exam\w*|x-?rays?)\b", re.IGNORECASE)),
    ("consultation", re.compile(r"\b(consult\w*|second opinion|new patient)\b", re.IGNORECASE)),
]

APPOINTMENT_REASONS: tuple[str, ...] = tuple(reason for reason, _ in _REASON_PATTERNS) + ("general",)

AppointmentReason = Literal[
    "cleaning", "tooth_pain", "filling", "extraction", "crown", "whitening", "checkup", "consultation", "general"
]


def classify_appointment_reason(text: str) -> str:
    for reason, pattern in _REASON_PATTERNS:
        if pattern.search(text):
            return reason
    return "general"


def normalize_reason(reason: str | None) -> str:
    """A reason from a model or a client is only trusted if it is one of the
    known values; anything else becomes 'general'."""
    return reason if reason in APPOINTMENT_REASONS else "general"


def booking_idempotency_key(practice_id: str, caller_phone_number: str, reason: str) -> str:
    """INC-104 key, decided with the product owner: one open appointment per
    PATIENT per REASON, not per call — a patient never needs two separate
    bookings to have the same molar checked, and a retry of the same request
    must not create a second one. The patient is identified by the callback
    number (the only identity this build has, PRD minimum-necessary fields);
    it is hashed so the ledger never stores a raw phone number."""
    customer_id = hashlib.sha256(f"{practice_id}:{caller_phone_number}".encode()).hexdigest()[:16]
    return f"{practice_id}:{customer_id}:{reason}"


BookingStatus = Literal["booked", "already_booked", "in_progress", "unavailable", "need_callback"]


@dataclass(frozen=True)
class BookingOutcome:
    status: BookingStatus
    reason: str
    confirmation_id: str | None = None


def book_for_caller(
    *, practice_id: str, caller_phone_number: str | None, reason: str, booking_writer: BookingWriter
) -> BookingOutcome:
    reason = normalize_reason(reason)
    # No callback number = no patient identity = no idempotency key. Booking
    # anyway under a shared "unknown" key would make every anonymous caller
    # collide, so hand off instead.
    if not caller_phone_number:
        logger.info("booking without a callback number handed off to staff, no appointment written")
        return BookingOutcome(status="need_callback", reason=reason)
    try:
        confirmation = booking_writer.book_appointment(
            practice_id=practice_id,
            patient_name="(caller, not yet identified)",
            provider="(unassigned — no slot-matching logic in this build)",
            start_time="(unscheduled — stub, Phase 8 does real PMS slot-finding)",
            duration_minutes=30,
            idempotency_key=booking_idempotency_key(practice_id, caller_phone_number, reason),
        )
    except BookingInProgress:
        logger.info("booking token still pending (reason=%s), handed off without a second write", reason)
        return BookingOutcome(status="in_progress", reason=reason)
    except BookingLedgerUnavailable:
        return BookingOutcome(status="unavailable", reason=reason)
    status: BookingStatus = "already_booked" if confirmation.was_duplicate_request else "booked"
    return BookingOutcome(status=status, reason=reason, confirmation_id=confirmation.confirmation_id)


_NEED_CALLBACK_RESPONSE = (
    "I can help you book, but I need a callback number to set up the appointment. "
    "Let me connect you with a staff member who can take your details."
)
_BOOKING_IN_PROGRESS_RESPONSE = (
    "I'm still confirming a booking for you from a moment ago, so I won't create a second one. "
    "A staff member will confirm it with you shortly."
)
_BOOKING_UNAVAILABLE_RESPONSE = (
    "I can't confirm bookings right now, so I haven't scheduled anything. "
    "Let me connect you with a staff member who can book it for you."
)


# How an approved confirmation SMS actually leaves the system. "simulated":
# no SMS provider is connected (real telephony is out of the MVP — PRD), so
# the consent check runs for real but nothing reaches the phone. Every
# outward-facing surface reports this value (TurnResponse.sms_delivery, the
# MCP tool result, turn_telemetry, the simulator) and the caller is told the
# truth, so "sms_sent" is never mistaken for a delivered message. Switch to
# "provider" only together with a real SMS integration (KNOWN_GAPS §14).
SmsDelivery = Literal["simulated", "provider"]
SMS_DELIVERY: SmsDelivery = "simulated"


def booking_response_text(outcome: BookingOutcome, sms_sent: bool) -> str:
    """The sentence the caller hears, built from what the ledger/PMS returned."""
    if outcome.status == "need_callback":
        return _NEED_CALLBACK_RESPONSE
    if outcome.status == "in_progress":
        return _BOOKING_IN_PROGRESS_RESPONSE
    if outcome.status == "unavailable":
        return _BOOKING_UNAVAILABLE_RESPONSE
    if outcome.status == "already_booked":
        # Same patient, same reason, already booked: say so, never "booked
        # again", and the SMS is not re-sent.
        return (
            f"You already have an appointment booked for {outcome.reason.replace('_', ' ')} "
            f"(confirmation {outcome.confirmation_id}), so I haven't created a second one. "
            "A staff member will confirm the exact time with you."
        )
    if sms_sent and SMS_DELIVERY == "provider":
        return (
            f"You're booked (confirmation {outcome.confirmation_id}) and I've texted you a confirmation. "
            "A staff member will confirm the exact time with you shortly."
        )
    if sms_sent:
        # Consent is on file, but no SMS provider is connected: never claim a
        # text was sent when nothing will arrive.
        return (
            f"You're booked (confirmation {outcome.confirmation_id}). You're opted in to text "
            "confirmations, but texting isn't connected in this build yet, so you won't receive one. "
            "Real-time slot-finding and PMS write-back aren't wired up yet either — "
            "a staff member will confirm the exact time with you shortly."
        )
    return (
        f"You're booked (confirmation {outcome.confirmation_id}), but I don't have permission on file "
        "to text you, so I can't send a confirmation that way. A staff member will follow up with the exact time."
    )


def confirmation_sms_text(confirmation_id: str) -> str:
    """Fixed template: appointment basics only (Quality Bar §3), never
    composed by a model."""
    return (
        f"Your appointment request is confirmed (ref {confirmation_id}). "
        "Our team will text or call you with the exact time. Reply STOP to opt out."
    )
