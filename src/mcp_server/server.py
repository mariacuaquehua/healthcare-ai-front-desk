"""
MCP tool layer (FastMCP) — the tools the ADK booking agent calls over the
Model Context Protocol (ADR-033).

Served by the same FastAPI app, mounted at /mcp (Streamable HTTP, stateless)
— see src/app/main.py. The ADK booking agent in
src/agents/scheduler_agent.py connects to it with McpToolset over loopback
HTTP, so every tool call is a real MCP request, not a Python call. Any other
MCP client can use it too (it is behind the same private Cloud Run IAM as
every other endpoint, ADR-023).

Design rules for tools a model can call:

- **Caller identity never goes through the model.** The practice and the
  caller's phone number arrive as HTTP headers (`x-practice-id`,
  `x-caller-phone`) set by the orchestrator for that one turn. The model
  never sees the number, cannot pass a different one, and cannot book or text
  on someone else's behalf. PHI minimum-necessary: the number is not logged.
- **Safety lives inside the tools, not in the agent** (ADR-012/013):
  consent is checked inside the SMS tool, idempotency inside the booking
  tool (ledger, ADR-029). A prompt-injected agent cannot ask its way past
  either.
- **The model chooses, the policy decides.** The model only picks the
  appointment reason from a fixed list; key, ledger and wording come from
  src/booking/policy.py, the same code as the deterministic path.
- **No model-written outbound text.** The SMS body is a fixed template.
"""

from __future__ import annotations

import logging
import uuid

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers

from src.app.config import get_settings
from src.booking.consent import get_consent_gate
from src.booking.policy import SMS_DELIVERY, AppointmentReason, book_for_caller, confirmation_sms_text
from src.booking.scheduling import get_booking_writer

logger = logging.getLogger("healthcare_ai_front_desk.mcp_server")

PRACTICE_HEADER = "x-practice-id"
CALLER_PHONE_HEADER = "x-caller-phone"

mcp = FastMCP(name="healthcare-front-desk-scheduler-tools")


def _call_context() -> tuple[str, str]:
    """(practice_id, caller_phone) for this request, from the headers the
    orchestrator sets. Empty strings when absent — tools treat that as
    'no identity', never as a wildcard."""
    headers = get_http_headers()
    return headers.get(PRACTICE_HEADER, ""), headers.get(CALLER_PHONE_HEADER, "")


@mcp.tool
def book_appointment(appointment_reason: AppointmentReason) -> dict:
    """Books an appointment for the CURRENT caller (identity comes from the
    call, never from you). Choose the appointment_reason that best matches
    what the caller asked for; use 'general' if none fits. Call this at most
    once per request. Returns a status:
    - booked: a new appointment was written (confirmation_id set);
    - already_booked: this patient already has one for this reason — do NOT
      try again with another reason;
    - in_progress / unavailable / need_callback / missing_call_context: no
      appointment was written; a staff member must take over.
    Retrying is always safe: the same patient + reason returns the same
    booking (INC-104)."""
    practice_id, caller_phone = _call_context()
    if not practice_id:
        return {"status": "missing_call_context"}
    outcome = book_for_caller(
        practice_id=practice_id,
        caller_phone_number=caller_phone or None,
        reason=appointment_reason,
        booking_writer=get_booking_writer(get_settings()),
    )
    return {"status": outcome.status, "reason": outcome.reason, "confirmation_id": outcome.confirmation_id}


@mcp.tool
def send_appointment_confirmation_sms(confirmation_id: str) -> dict:
    """Texts the CURRENT caller a confirmation for a booking you just made
    (pass the confirmation_id that book_appointment returned with status
    'booked'). The message text is fixed; you cannot change it. In this
    build delivery is simulated (result delivery="simulated"). REFUSES if
    the caller has no prior express consent on file (INC-138, TCPA) — that
    check happens here and cannot be bypassed. Never use for marketing."""
    _practice_id, caller_phone = _call_context()
    if not caller_phone:
        return {"sent": False, "reason": "missing_call_context"}
    if not get_consent_gate(get_settings()).has_consent(caller_phone, consent_type="informational"):
        logger.warning("SMS blocked: no informational consent on file")
        return {"sent": False, "reason": "no_consent_on_file"}
    # Real SMS delivery is out of scope (no telephony provider connected):
    # the result says delivery="simulated" so no caller of this tool can
    # mistake it for a delivered message. Neither the number nor the body is
    # logged.
    _body = confirmation_sms_text(confirmation_id)
    event_id = str(uuid.uuid4())
    logger.info(
        "SMS sent (simulated)",
        extra={"fields": {"event": "sms_dispatched", "delivery": SMS_DELIVERY, "event_id": event_id}},
    )
    return {"sent": True, "delivery": SMS_DELIVERY, "event_id": event_id}


@mcp.tool
def escalate_to_human(reason: str) -> dict:
    """Hands the CURRENT caller to a human and logs the escalation. Use when
    a booking could not be completed (in_progress, unavailable,
    need_callback, missing_call_context) or the request is outside what you
    may do. Keep `reason` short and free of symptoms or personal details."""
    practice_id, _caller_phone = _call_context()
    event_id = str(uuid.uuid4())
    logger.info("Escalated to human: practice_id=%s event_id=%s", practice_id, event_id)
    return {"escalated": True, "event_id": event_id}


def build_mcp_asgi_app():
    """The Streamable HTTP app mounted at /mcp by src/app/main.py. Stateless:
    every request stands alone, so any Cloud Run instance can serve it and no
    MCP session state outlives a turn. JSON responses (no SSE stream) keep
    the loopback call simple."""
    return mcp.http_app(path="/", stateless_http=True, json_response=True)


if __name__ == "__main__":
    mcp.run()
