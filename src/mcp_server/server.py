"""
MCP tool layer (FastMCP) — the practice's scheduling tools over the
Model Context Protocol (ADR-033, updated by ADR-038).

Served by the same FastAPI app, mounted at /mcp (Streamable HTTP,
stateless) — see src/app/main.py — behind the same private Cloud Run IAM
as every other endpoint (ADR-023). Its client on every call (ADR-040) is
the booking dialog (src/booking/dialog.py): on Cloud Run it finds open
times, books and sends the confirmation SMS through these tools over
loopback HTTP (src/booking/tools.py, McpSchedulingTools). Other MCP
clients (a future telephony or staff tool, an agent) get the SAME
policy.

Design rules for tools a model can call:

- **Identity never goes through the model.** The practice, the caller's
  phone and the IDENTIFIED patient arrive as HTTP headers
  (`x-practice-id`, `x-caller-phone`, `x-patient-id`) set by the trusted
  client that verified who is calling. A model cannot pass them, see
  them or book for someone else. Without a patient id nothing is booked:
  identifying the caller is the client's job (ADR-038), never the tool's
  guess. Not logged.
- **Safety lives inside the tools, not in the agent** (ADR-012/013):
  consent is checked inside the SMS tool, idempotency inside the booking
  tool (ledger, ADR-029), and only a currently open slot can be booked.
- **The model chooses, the policy decides.** A model only picks a reason
  from a fixed list and a slot_id that find_open_slots returned; key,
  ledger and slot validation come from src/booking/policy.py and
  availability.py.
- **No model-written outbound text.** The SMS body is a fixed template.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Literal

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers

from src.app.config import get_settings
from src.booking.availability import get_slot_finder
from src.booking.consent import get_consent_gate
from src.booking.interpreter import SlotPreference
from src.booking.policy import (
    SMS_DELIVERY,
    AppointmentReason,
    book_slot,
    confirmation_sms_text,
    normalize_reason,
)
from src.booking.tools import (
    CALLER_PHONE_HEADER,
    PATIENT_HEADER,
    PRACTICE_HEADER,
    WEEKDAY_NAMES,
)
from src.booking.writers import get_booking_writer

logger = logging.getLogger("healthcare_ai_front_desk.mcp_server")

mcp = FastMCP(name="healthcare-front-desk-scheduler-tools")


def _call_context() -> tuple[str, str]:
    """(practice_id, caller_phone) for this request, from the headers
    the trusted client sets. Empty strings when absent — tools treat
    that as 'no identity', never as a wildcard."""
    headers = get_http_headers()
    return headers.get(PRACTICE_HEADER, ""), headers.get(CALLER_PHONE_HEADER, "")


def _patient_id() -> str:
    return get_http_headers().get(PATIENT_HEADER, "")


Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MAX_SLOTS = 4


@mcp.tool
def find_open_slots(
    appointment_reason: AppointmentReason,
    limit: int = MAX_SLOTS,
    exclude_slot_ids: list[str] | None = None,
    weekday: Weekday | None = None,
    part_of_day: Literal["morning", "afternoon"] | None = None,
    not_before: str | None = None,
) -> dict:
    """Lists up to `limit` (max 4) open appointment times for this
    reason, soonest first. Optional filters: skip `exclude_slot_ids`
    (times the caller turned down), only a `weekday`, only a
    `part_of_day`, or only on or after `not_before` (YYYY-MM-DD). Offer
    them to the caller and pass the chosen slot_id to book_appointment;
    never invent a time that is not listed here."""
    practice_id, _caller_phone = _call_context()
    if not practice_id:
        return {"status": "missing_call_context", "slots": []}
    reason = normalize_reason(appointment_reason)
    preference = None
    if weekday is not None or part_of_day is not None or not_before is not None:
        preference = SlotPreference(
            weekday=WEEKDAY_NAMES.index(weekday) if weekday else None,
            part_of_day=part_of_day,
            later=not_before is not None,
        )
    try:
        earliest = date.fromisoformat(not_before) if not_before else None
    except ValueError:
        return {"status": "invalid_not_before", "slots": []}
    slots = get_slot_finder(get_settings()).find_open_slots(
        practice_id,
        reason,
        max(1, min(limit, MAX_SLOTS)),
        set(exclude_slot_ids or []),
        preference=preference,
        not_before=earliest,
    )
    return {
        "status": "ok",
        "slots": [
            {
                "slot_id": slot.slot_id,
                "start": slot.start.isoformat(),
                "provider": slot.provider,
                "duration_minutes": slot.duration_minutes,
                "spoken": slot.spoken(),
            }
            for slot in slots
        ],
    }


@mcp.tool
def book_appointment(appointment_reason: AppointmentReason, slot_id: str) -> dict:
    """Books the slot the caller chose (a slot_id from find_open_slots)
    for the CURRENT, already identified patient — identity comes from
    the call, never from you. Returns a status:
    - booked: a new appointment was written (confirmation_id set);
    - already_booked: this patient already has one for this reason — do
      NOT try again with another reason;
    - slot_not_open: that slot_id is not an open time — call
      find_open_slots;
    - slot_taken: someone took it just now — offer another listed time;
    - patient_not_identified / missing_call_context: nothing was
      written; the caller must be identified first (or handed to staff);
    - in_progress / unavailable / failed: nothing new was written; a
      staff member must take over.
    Retrying is always safe: the same patient + reason returns the same
    booking (INC-1)."""
    practice_id, _caller_phone = _call_context()
    if not practice_id:
        return {"status": "missing_call_context"}
    patient_id = _patient_id()
    if not patient_id:
        return {"status": "patient_not_identified"}
    reason = normalize_reason(appointment_reason)
    slot = get_slot_finder(get_settings()).get_open_slot(practice_id, reason, slot_id)
    if slot is None:
        return {"status": "slot_not_open"}
    result = book_slot(
        practice_id=practice_id,
        patient_id=patient_id,
        reason=reason,
        slot=slot,
        booking_writer=get_booking_writer(get_settings()),
    )
    start = result.confirmation.start_time if result.confirmation else None
    return {
        "status": result.status,
        "reason": result.reason,
        "confirmation_id": result.confirmation_id,
        "start": start,
    }


@mcp.tool
def send_appointment_confirmation_sms(confirmation_id: str) -> dict:
    """Texts the CURRENT caller a confirmation for a booking you just
    made (pass the confirmation_id that book_appointment returned with
    status 'booked'). The message text is fixed; you cannot change it.
    In this build delivery is simulated (result delivery="simulated").
    REFUSES if the caller has no prior express consent on file (INC-5,
    TCPA) — that check happens here and cannot be bypassed. Never use
    for marketing."""
    _practice_id, caller_phone = _call_context()
    if not caller_phone:
        return {"sent": False, "reason": "missing_call_context"}
    if not get_consent_gate(get_settings()).has_consent(
        caller_phone, consent_type="informational"
    ):
        logger.warning("SMS blocked: no informational consent on file")
        return {"sent": False, "reason": "no_consent_on_file"}
    # Real SMS delivery is out of scope (no telephony provider
    # connected): the result says delivery="simulated" so no caller of
    # this tool can mistake it for a delivered message. Neither the
    # number nor the body is logged.
    _body = confirmation_sms_text(confirmation_id)
    event_id = str(uuid.uuid4())
    logger.info(
        "SMS sent (simulated)",
        extra={
            "fields": {"event": "sms_dispatched", "delivery": SMS_DELIVERY, "event_id": event_id}
        },
    )
    return {"sent": True, "delivery": SMS_DELIVERY, "event_id": event_id}


@mcp.tool
def escalate_to_human(reason: str) -> dict:
    """Hands the CURRENT caller to a human and logs the escalation. Use
    when a booking could not be completed (patient_not_identified,
    in_progress, unavailable, failed, missing_call_context) or the
    request is outside what you may do. Keep `reason` short and free of
    symptoms or personal details."""
    practice_id, _caller_phone = _call_context()
    event_id = str(uuid.uuid4())
    logger.info("Escalated to human: practice_id=%s event_id=%s", practice_id, event_id)
    return {"escalated": True, "event_id": event_id}


def build_mcp_asgi_app():
    """The Streamable HTTP app mounted at /mcp by src/app/main.py.
    Stateless: every request stands alone, so any Cloud Run instance can
    serve it and no MCP session state outlives a turn. JSON responses
    (no SSE stream) keep the loopback call simple."""
    return mcp.http_app(path="/", stateless_http=True, json_response=True)


if __name__ == "__main__":
    mcp.run()
