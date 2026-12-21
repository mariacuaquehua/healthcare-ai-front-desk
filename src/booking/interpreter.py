"""
Slot answers (ADR-038): what the caller meant when offered times.

The intent agent (src/agents/intent_router.py) reads the caller's answer to
"which time works for you?" together with the rest of the turn and returns
it in its JSON; `slot_answer_from_model` validates that part. This module
also holds the deterministic interpreter used locally, in CI, and when the
model chain fails.

"The LLM interprets, the policy decides": an answer only maps onto a closed
set — choose option 1 or 2, decline, or unclear — plus an optional
preference for the next offer (a weekday, morning/afternoon, later). An
option outside the offered range is treated as unclear, so the caller is
simply asked again; nothing here can name a time that was not offered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

from src.booking.availability import Slot

PartOfDay = Literal["morning", "afternoon"]
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclass(frozen=True)
class SlotPreference:
    """Constraints for the next offer. Empty = no constraint."""

    weekday: int | None = None  # 0 = Monday
    part_of_day: PartOfDay | None = None
    later: bool = False  # after the times already offered ("later in the week", "next week")

    def is_empty(self) -> bool:
        return self.weekday is None and self.part_of_day is None and not self.later

    def matches(self, slot: Slot, not_before: date | None) -> bool:
        if self.weekday is not None and slot.start.weekday() != self.weekday:
            return False
        if self.part_of_day == "morning" and slot.start.hour >= 12:
            return False
        if self.part_of_day == "afternoon" and slot.start.hour < 12:
            return False
        if self.later and not_before is not None and slot.start.date() < not_before:
            return False
        return True


@dataclass(frozen=True)
class SlotInterpretation:
    action: Literal["choose", "decline", "unclear"]
    index: int | None = None
    preference: SlotPreference = SlotPreference()


_MORNING = re.compile(r"\b(mornings?|a\.?m\.?|early)\b", re.IGNORECASE)
_AFTERNOON = re.compile(r"\b(afternoons?|evenings?|p\.?m\.?|after (work|lunch|school))\b", re.IGNORECASE)
_LATER = re.compile(r"\b(later (in the|that|this) week|next week|later date|further out|after that)\b", re.IGNORECASE)


def parse_preference(text: str) -> SlotPreference:
    lowered = text.lower()
    weekdays = [i for i, name in enumerate(WEEKDAYS) if name in lowered]
    part: PartOfDay | None = None
    if _AFTERNOON.search(lowered):
        part = "afternoon"
    elif _MORNING.search(lowered):
        part = "morning"
    return SlotPreference(
        weekday=weekdays[0] if len(weekdays) == 1 else None,
        part_of_day=part,
        later=bool(_LATER.search(lowered)),
    )


class RuleSlotInterpreter:
    """Deterministic: ordinals, a weekday or time that matches one offered
    slot, yes/no, plus keyword preferences."""

    def interpret(self, text: str, offered: list[Slot]) -> SlotInterpretation:
        from src.booking.dialog import parse_slot_choice  # dialog imports this module

        choice = parse_slot_choice(text, offered)
        preference = parse_preference(text)
        if isinstance(choice, int):
            slot = offered[choice]
            # "the Tuesday one, but in the afternoon" for a Tuesday morning slot
            # is a request for other times, not a yes.
            if preference.part_of_day and not preference.matches(slot, None):
                return SlotInterpretation(action="decline", preference=preference)
            return SlotInterpretation(action="choose", index=choice)
        if not preference.is_empty():
            return SlotInterpretation(action="decline", preference=preference)
        return SlotInterpretation(action=choice)


def slot_answer_from_model(data: object, offered: list[Slot]) -> SlotInterpretation:
    """Validates the `slot` object of the intent agent's JSON. Anything
    malformed, or a choice outside the offer, is "unclear": the dialog asks
    again instead of guessing."""
    if not isinstance(data, dict):
        return SlotInterpretation(action="unclear")
    action = data.get("action")
    if action == "choose":
        option = data.get("option")
        if isinstance(option, bool) or not isinstance(option, int) or not 1 <= option <= len(offered):
            return SlotInterpretation(action="unclear")
        return SlotInterpretation(action="choose", index=option - 1)
    if action != "decline":
        return SlotInterpretation(action="unclear")
    weekday = data.get("weekday")
    part = data.get("part_of_day")
    return SlotInterpretation(
        action="decline",
        preference=SlotPreference(
            weekday=WEEKDAYS.index(weekday) if weekday in WEEKDAYS else None,
            part_of_day=part if part in ("morning", "afternoon") else None,
            later=data.get("later") is True,
        ),
    )
