"""
FrontDeskState: what the graph remembers about a call.

The state is checkpointed (Firestore on GCP), so it holds plain JSON
values and NO caller PHI: only the redacted turn, the registry's opaque
`patient_id`, and the booking step. The raw turn, the phone number, the
patient code from the keypad, and a name or birth date said before the
registry lookup travel in `TurnContext`, LangGraph's run-scoped context,
which is never checkpointed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

from src.agents.intent_router import TurnIntent
from src.booking.availability import Slot
from src.booking.dialog import BookingDialog
from src.booking.interpreter import SlotInterpretation, SlotPreference


class FrontDeskState(TypedDict, total=False):
    """State of one call. Every node returns only the keys it
    changed."""

    # The conversation, redacted caller turns and reviewed replies only.
    messages: Annotated[list[AnyMessage], add_messages]
    practice_id: str
    channel: Literal["voice", "sms"]
    is_first_turn: bool

    # Kept across the turns of a call.
    patient_id: str | None
    booking: dict[str, Any] | None  # the booking dialog in progress (dialog_to_state)

    # Decisions of the current turn, cleared by the `redact` node.
    redacted_text: str
    screening: dict[str, Any] | None  # {"blocked": bool, "reason": str}
    guard: dict[str, Any] | None  # GuardDecision
    intent: dict[str, Any] | None  # TurnIntent (intent_to_state)
    draft: dict[str, Any] | None  # the reply before the Post-Guard
    result: dict[str, Any] | None  # TurnResult, what the caller gets


@dataclass
class TurnContext:
    """Run-scoped data of ONE turn, never checkpointed and never
    logged."""

    raw_text: str | None = None
    caller_phone_number: str | None = None
    # Pressed on the phone's keypad in this turn: the patient code.
    keypad_digits: str | None = None
    # Said by a caller without a code, kept only until the registry
    # lookup: (first, last) and the birth date.
    caller_name: tuple[str, str] | None = None
    caller_birth_date: date | None = None
    # Future of the intent agent's model call, started in parallel with
    # the Guard. Typed Any: Studio builds a JSON schema from this class.
    early_intent: Any = None

    def remember_caller(self, dialog: BookingDialog | None) -> None:
        """Keep for the next turn what the dialog heard and has not used
        yet; without a dialog, forget it."""
        named = dialog is not None and dialog.first_name and dialog.last_name
        self.caller_name = (dialog.first_name, dialog.last_name) if named else None
        self.caller_birth_date = dialog.birth_date if dialog is not None else None


# --- codecs: domain objects <-> plain JSON ----------------------------


def dialog_to_state(dialog: BookingDialog | None) -> dict[str, Any] | None:
    """The dialog without the caller's name and birth date, which must
    not be stored."""
    if dialog is None:
        return None
    return {
        "reason": dialog.reason,
        "reason_asked": dialog.reason_asked,
        "stage": dialog.stage,
        "without_code": dialog.without_code,
        "by_code": dialog.by_code,
        "patient_id": dialog.patient_id,
        "offered": [
            {
                "start": s.start.isoformat(),
                "provider": s.provider,
                "duration_minutes": s.duration_minutes,
            }
            for s in dialog.offered
        ],
        "excluded": sorted(dialog.excluded),
        "offer_rounds": dialog.offer_rounds,
        "retries": dialog.retries,
        "lookups": dialog.lookups,
        "name_lookups": dialog.name_lookups,
        "confirmation_id": dialog.confirmation_id,
    }


def dialog_from_state(
    data: dict[str, Any] | None, turn: TurnContext | None = None
) -> BookingDialog | None:
    """Rebuild the dialog stored by `dialog_to_state`. What the caller
    said about who they are comes from the turn."""
    if data is None:
        return None
    first_name, last_name = (turn.caller_name if turn else None) or (None, None)
    offered = [
        Slot(
            start=datetime.fromisoformat(s["start"]),
            provider=s["provider"],
            duration_minutes=s["duration_minutes"],
        )
        for s in data["offered"]
    ]
    return BookingDialog(
        **{**data, "offered": offered, "excluded": set(data["excluded"])},
        first_name=first_name,
        last_name=last_name,
        birth_date=turn.caller_birth_date if turn else None,
    )


def intent_to_state(intent: TurnIntent) -> dict[str, Any]:
    """Turn the intent into plain JSON for the checkpoint."""
    return asdict(intent)


def intent_from_state(data: dict[str, Any]) -> TurnIntent:
    """Rebuild the intent stored by `intent_to_state`."""
    slot = data["slot"]
    if slot is not None:
        slot = SlotInterpretation(**{**slot, "preference": SlotPreference(**slot["preference"])})
    return TurnIntent(**{**data, "slot": slot})
