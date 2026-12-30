"""
Agnostic LangChain tools of the front desk.

The same functions run on every cloud: they only talk to the injected
knowledge base and scheduling backend. The graph calls them from code,
after the deterministic policy has decided; no model chooses to call
them.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from langchain_core.tools import BaseTool, tool

from src.booking.availability import Slot, parse_slot_id
from src.booking.policy import BookingResult
from src.booking.scheduling import AppointmentConfirmation
from src.booking.tools import SchedulingTools
from src.rag.practice_brain import KnowledgeBase


@dataclass(frozen=True)
class FrontDeskTools:
    """The graph's tools."""

    lookup_prep: BaseTool
    schedule_appointment: BaseTool


def build_tools(
    knowledge: KnowledgeBase, scheduling: SchedulingTools, top_k: int = 3
) -> FrontDeskTools:
    """Binds the tools to one cloud's adapters (dependency
    injection)."""

    @tool
    def lookup_prep(practice_id: str, question: str) -> list[dict]:
        """Look up the practice's approved information: visit
        preparation such as fasting, accepted insurance, hours, prices
        and policies. Returns the best matching approved passages, or an
        empty list when the practice has approved nothing on the
        subject."""
        return [asdict(hit) for hit in knowledge.retrieve(practice_id, question, top_k)]

    @tool
    def schedule_appointment(
        practice_id: str, patient_id: str, reason: str, slot_id: str, duration_minutes: int = 60
    ) -> dict:
        """Book one open time for a patient who is already identified.
        Safe to repeat: the same patient and reason return the existing
        booking, never a second one. `slot_id` must be one of the
        offered times."""
        parsed = parse_slot_id(slot_id)
        if parsed is None:
            return {"status": "failed", "reason": reason, "confirmation": None}
        provider, start = parsed
        slot = Slot(start=start, provider=provider, duration_minutes=duration_minutes)
        return asdict(
            scheduling.book(
                practice_id=practice_id, patient_id=patient_id, reason=reason, slot=slot
            )
        )

    return FrontDeskTools(lookup_prep=lookup_prep, schedule_appointment=schedule_appointment)


class ToolScheduling:
    """The booking dialog's scheduling backend, writing through the
    `schedule_appointment` tool so every booking is visible as a tool
    call in LangGraph Studio. The SMS stays a plain call: its phone
    number is PHI and must not appear in a trace."""

    def __init__(self, scheduling: SchedulingTools, schedule_appointment: BaseTool) -> None:
        self._scheduling = scheduling
        self._schedule_appointment = schedule_appointment
        self.transport = scheduling.transport

    def find_open_slots(
        self, practice_id, reason, limit, exclude, preference=None, not_before=None
    ) -> list[Slot]:
        """Return open times that fit the request."""
        return self._scheduling.find_open_slots(
            practice_id, reason, limit, exclude, preference=preference, not_before=not_before
        )

    def book(self, *, practice_id: str, patient_id: str, reason: str, slot: Slot) -> BookingResult:
        """Book through the `schedule_appointment` tool."""
        data = self._schedule_appointment.invoke({
            "practice_id": practice_id,
            "patient_id": patient_id,
            "reason": reason,
            "slot_id": slot.slot_id,
            "duration_minutes": slot.duration_minutes,
        })
        confirmation = data["confirmation"]
        return BookingResult(
            status=data["status"],
            reason=data["reason"],
            confirmation=AppointmentConfirmation(**confirmation) if confirmation else None,
        )

    def send_confirmation_sms(
        self, *, practice_id: str, caller_phone_number: str, confirmation_id: str
    ) -> bool:
        """Send the confirmation, if there is consent."""
        return self._scheduling.send_confirmation_sms(
            practice_id=practice_id,
            caller_phone_number=caller_phone_number,
            confirmation_id=confirmation_id,
        )
