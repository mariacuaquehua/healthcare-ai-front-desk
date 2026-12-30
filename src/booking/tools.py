"""
The booking dialog's scheduling tools (ADR-040): find open times, book
one, send the confirmation SMS.

Two implementations of the same three operations:

- `McpSchedulingTools` (Cloud Run, `BOOKING_TOOLS_TRANSPORT=mcp`): calls
  the FastMCP tools (src/mcp_server/server.py) over the real MCP
  protocol, on loopback HTTP to the same container (`/mcp/`). Identity
  travels as headers (`x-practice-id`, `x-caller-phone`,
  `x-patient-id`), never as arguments, and the tools re-check
  everything: a slot is booked only if it is open right now, consent is
  checked inside the SMS tool, the ledger keeps the write idempotent
  (INC-1).
- `LocalSchedulingTools` (default: tests, evals, local runs without a
  server): the same policy functions, called in-process.

If the MCP call itself fails (server not reachable, timeout, protocol
error) — not a tool's own status like "slot_taken" — the turn falls back
to the local tools and records a `model_fallback` (component
"scheduling_tools"), so the existing fallback alert fires. Retrying a
booking locally is safe: the ledger returns the booking already written
(already_booked) or a pending token (in_progress), never a second one.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
from typing import Protocol

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from src.booking.availability import Slot, SlotFinder, parse_slot_id
from src.booking.consent import ConsentGate
from src.booking.policy import BookingResult, book_slot
from src.booking.scheduling import AppointmentConfirmation, BookingWriter
from src.observability.fallbacks import record_fallback
from src.observability.timings import timed

logger = logging.getLogger("healthcare_ai_front_desk.booking")

# Set by the client that identified the caller, never by a model.
PRACTICE_HEADER = "x-practice-id"
CALLER_PHONE_HEADER = "x-caller-phone"
PATIENT_HEADER = "x-patient-id"

WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class SchedulingTools(Protocol):
    """What the booking dialog needs from a calendar."""

    transport: str  # "local" or "mcp", for logs and tests

    def find_open_slots(
        self,
        practice_id: str,
        reason: str,
        limit: int,
        exclude: set[str],
        preference=None,
        not_before=None,
    ) -> list[Slot]:
        """Return open times that fit the request."""
        ...

    def book(self, *, practice_id: str, patient_id: str, reason: str, slot: Slot) -> BookingResult:
        """Book one open time for an identified patient."""
        ...

    def send_confirmation_sms(
        self, *, practice_id: str, caller_phone_number: str, confirmation_id: str
    ) -> bool:
        """Text the confirmation, if there is consent."""
        ...


class LocalSchedulingTools:
    """In-process: the slot finder, book_slot and the consent gate."""

    transport = "local"

    def __init__(
        self, slots: SlotFinder, booking_writer: BookingWriter, consent_gate: ConsentGate
    ) -> None:
        self._slots = slots
        self._booking_writer = booking_writer
        self._consent_gate = consent_gate

    def find_open_slots(
        self, practice_id, reason, limit, exclude, preference=None, not_before=None
    ) -> list[Slot]:
        """Return open times from the slot finder."""
        return self._slots.find_open_slots(
            practice_id, reason, limit, exclude, preference=preference, not_before=not_before
        )

    def book(self, *, practice_id: str, patient_id: str, reason: str, slot: Slot) -> BookingResult:
        """Book through the shared policy."""
        return book_slot(
            practice_id=practice_id,
            patient_id=patient_id,
            reason=reason,
            slot=slot,
            booking_writer=self._booking_writer,
        )

    def send_confirmation_sms(
        self, *, practice_id: str, caller_phone_number: str, confirmation_id: str
    ) -> bool:
        """Whether consent allows the text."""
        # Delivery is simulated (docs/KNOWN_GAPS.md): "sent" means
        # consent allowed it.
        return self._consent_gate.has_consent(caller_phone_number, consent_type="informational")


def _run(coro_factory):
    """Run an async MCP call from the sync turn handler. FastAPI runs
    the sync /agents/turn in a worker thread with no event loop, so
    asyncio.run works; if a loop is already running in this thread (an
    async caller), run it in a short-lived thread instead of failing."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coro_factory())).result()


class McpSchedulingTools:
    """The FastMCP tools over Streamable HTTP. One short MCP session per
    tool call (the server is stateless). Falls back to `local` when the
    protocol call fails, and records it."""

    transport = "mcp"

    def __init__(
        self, url: str, local: LocalSchedulingTools, timeout_seconds: float = 10.0
    ) -> None:
        self._url = url
        self._local = local
        self._timeout = timeout_seconds

    def _call(self, tool: str, arguments: dict, headers: dict[str, str]) -> dict:
        async def call() -> dict:
            async with Client(
                StreamableHttpTransport(self._url, headers=headers), timeout=self._timeout
            ) as client:
                result = await client.call_tool(tool, arguments)
                return result.structured_content or {}

        with timed(f"mcp.{tool}"):
            return _run(call)

    def _fallback(self, operation: str, error: BaseException) -> None:
        record_fallback(
            component="scheduling_tools", from_model="mcp", to_model="local", error=error
        )
        logger.warning("MCP %s failed (%s); used the local tools", operation, type(error).__name__)

    def find_open_slots(
        self, practice_id, reason, limit, exclude, preference=None, not_before=None
    ) -> list[Slot]:
        """Return open times from the MCP tool."""
        arguments: dict = {
            "appointment_reason": reason,
            "limit": limit,
            "exclude_slot_ids": sorted(exclude),
        }
        if preference is not None:
            if preference.weekday is not None:
                arguments["weekday"] = WEEKDAY_NAMES[preference.weekday]
            if preference.part_of_day is not None:
                arguments["part_of_day"] = preference.part_of_day
            # `not_before` only filters a "later" request
            # (SlotPreference.matches).
            if preference.later and not_before is not None:
                arguments["not_before"] = not_before.isoformat()
        try:
            result = self._call("find_open_slots", arguments, {PRACTICE_HEADER: practice_id})
        except Exception as exc:  # noqa: BLE001 — any transport failure falls back
            self._fallback("find_open_slots", exc)
            return self._local.find_open_slots(
                practice_id, reason, limit, exclude, preference, not_before
            )
        slots = []
        for item in result.get("slots", []):
            parsed = parse_slot_id(item.get("slot_id", ""))
            if parsed is not None:
                provider, start = parsed
                slots.append(
                    Slot(
                        start=start,
                        provider=provider,
                        duration_minutes=int(item.get("duration_minutes", 60)),
                    )
                )
        return slots

    def book(self, *, practice_id: str, patient_id: str, reason: str, slot: Slot) -> BookingResult:
        """Book through the MCP tool."""
        headers = {PRACTICE_HEADER: practice_id, PATIENT_HEADER: patient_id}
        try:
            result = self._call(
                "book_appointment",
                {"appointment_reason": reason, "slot_id": slot.slot_id},
                headers,
            )
        except Exception as exc:  # noqa: BLE001 — the ledger makes the local retry safe
            self._fallback("book_appointment", exc)
            return self._local.book(
                practice_id=practice_id, patient_id=patient_id, reason=reason, slot=slot
            )
        status = result.get("status")
        if status == "slot_not_open":
            # Taken between the offer and the choice: same handling as a
            # PMS conflict.
            status = "slot_taken"
        if status not in (
            "booked",
            "already_booked",
            "slot_taken",
            "in_progress",
            "unavailable",
            "failed",
        ):
            # patient_not_identified / missing_call_context: the dialog
            # always sends both, so this is a bug — fail closed, nothing
            # was written.
            logger.warning("MCP book_appointment returned %s; handed off", status)
            status = "failed"
        confirmation = None
        if result.get("confirmation_id"):
            start = result.get("start") or slot.start.isoformat()
            confirmation = AppointmentConfirmation(
                confirmation_id=result["confirmation_id"],
                practice_id=practice_id,
                patient_name=f"patient:{patient_id}",
                provider=slot.provider,
                start_time=start,
                duration_minutes=slot.duration_minutes,
                idempotency_key="",
                was_duplicate_request=status == "already_booked",
            )
        return BookingResult(
            status=status, reason=result.get("reason", reason), confirmation=confirmation
        )

    def send_confirmation_sms(
        self, *, practice_id: str, caller_phone_number: str, confirmation_id: str
    ) -> bool:
        """Text the confirmation through the MCP tool."""
        headers = {PRACTICE_HEADER: practice_id, CALLER_PHONE_HEADER: caller_phone_number}
        try:
            result = self._call(
                "send_appointment_confirmation_sms", {"confirmation_id": confirmation_id}, headers
            )
        except Exception as exc:  # noqa: BLE001
            self._fallback("send_appointment_confirmation_sms", exc)
            return self._local.send_confirmation_sms(
                practice_id=practice_id,
                caller_phone_number=caller_phone_number,
                confirmation_id=confirmation_id,
            )
        return bool(result.get("sent"))


def get_scheduling_tools(settings, local: LocalSchedulingTools) -> SchedulingTools:
    """`mcp` only when BOOKING_TOOLS_TRANSPORT=mcp (set on Cloud Run by
    Terraform): it needs this app's own server listening at
    mcp_server_url, which tests and TestClient do not have."""
    if settings.booking_tools_transport == "mcp":
        return McpSchedulingTools(
            settings.mcp_server_url, local, timeout_seconds=settings.mcp_tool_timeout_seconds
        )
    return local
