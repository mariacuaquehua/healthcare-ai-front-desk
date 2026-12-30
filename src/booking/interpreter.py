"""
Slot answers (ADR-038): what the caller meant when offered times.

The intent agent (src/agents/intent_router.py) reads the caller's answer
to "which time works for you?" together with the rest of the turn and
returns it in its JSON; `slot_answer_from_model` validates that part.
This module also holds the deterministic interpreter used locally, in
CI, and when the model chain fails.

"The LLM interprets, the policy decides": an answer only maps onto a
closed set — choose option 1 or 2, decline, or unclear — plus an
optional preference for the next offer (a weekday, morning/afternoon,
later). An option outside the offered range is treated as unclear, so
the caller is simply asked again; nothing here can name a time that was
not offered.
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
        """Whether the caller expressed no preference."""
        return self.weekday is None and self.part_of_day is None and not self.later

    def matches(self, slot: Slot, not_before: date | None) -> bool:
        """Whether the slot fits the preference."""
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
    """What the caller answered to the offered times."""

    action: Literal["choose", "decline", "unclear"]
    index: int | None = None
    preference: SlotPreference = SlotPreference()


_MORNING = re.compile(r"\b(mornings?|a\.?m\.?|early)\b", re.IGNORECASE)
_AFTERNOON = re.compile(
    r"\b(afternoons?|evenings?|p\.?m\.?|after (work|lunch|school))\b", re.IGNORECASE
)
_LATER = re.compile(
    r"\b(later (in the|that|this) week|next week|later date|further out|after that)\b",
    re.IGNORECASE,
)


def parse_preference(text: str) -> SlotPreference:
    """Read a weekday, part of day or "later" from the text."""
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


# --- rule-based slot choice (fallback of the intent agent) ------------

_SECOND = re.compile(
    r"\b(second|2nd|latter|later one|last one|option (?:2|two)|number (?:2|two))\b", re.IGNORECASE
)
_FIRST = re.compile(
    r"\b(first|1st|former|earlier one|option (?:1|one)|number (?:1|one))\b", re.IGNORECASE
)
_BARE_NUMBER = re.compile(r"^\s*(?:the\s+)?([12])\s*\.?\s*$")
_YES = re.compile(
    r"\b(yes|yeah|yep|sure|ok(?:ay)?|sounds good|that works|perfect|great)\b", re.IGNORECASE
)
_DECLINE = re.compile(
    r"\b(neither|none|no|nope|other|another|different|something else|"
    r"(?:don'?t|doesn'?t|do not|does not) work|can'?t do|not good)\b",
    re.IGNORECASE,
)
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?(?=\W|$)", re.IGNORECASE)

Choice = int | Literal["decline", "unclear"]


def parse_slot_choice(text: str, offered: list[Slot]) -> Choice:
    """Index of the chosen slot, "decline" (wants other times) or
    "unclear". Order matters: an explicit ordinal wins over everything
    ("the second one" contains "one"); then a weekday or a time that
    matches exactly one offered slot; then yes (one slot offered); then
    a decline."""
    if not offered:
        return "unclear"
    lowered = text.lower()
    if _SECOND.search(lowered) and len(offered) > 1:
        return 1
    if _FIRST.search(lowered):
        return 0
    bare = _BARE_NUMBER.match(lowered)
    if bare and int(bare.group(1)) <= len(offered):
        return int(bare.group(1)) - 1

    by_day = [i for i, slot in enumerate(offered) if WEEKDAYS[slot.start.weekday()] in lowered]
    if len(by_day) == 1:
        return by_day[0]
    candidates = by_day or list(range(len(offered)))
    for match in _TIME.finditer(lowered):
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        meridiem = (match.group(3) or "").replace(".", "")
        if hour > 12 or minute > 59:
            continue
        hits = []
        for i in candidates:
            start = offered[i].start
            if start.minute != minute:
                continue
            if meridiem == "am" and start.hour >= 12 or meridiem == "pm" and start.hour < 12:
                continue
            if start.hour % 12 == hour % 12:
                hits.append(i)
        if len(hits) == 1:
            return hits[0]

    if len(offered) == 1 and _YES.search(lowered) and not _DECLINE.search(lowered):
        return 0
    if _DECLINE.search(lowered):
        return "decline"
    return "unclear"


_CONFIRM = re.compile(r"\b(correct|go ahead|book it|please do)\b", re.IGNORECASE)
_NOT = re.compile(r"\b(not|don'?t|wrong|wait)\b", re.IGNORECASE)


def parse_confirmation(text: str, slot: Slot) -> SlotInterpretation:
    """The answer to "shall I book it?". Only a plain yes books: naming
    the time again ("the first one") is not a yes, because a repeated
    earlier answer would then book without one."""
    preference = parse_preference(text)
    wants_another = preference.later or not preference.matches(slot, None)
    if _DECLINE.search(text) or _NOT.search(text) or wants_another:
        return SlotInterpretation(action="decline", preference=preference)
    if _YES.search(text) or _CONFIRM.search(text):
        return SlotInterpretation(action="choose", index=0)
    return SlotInterpretation(action="unclear")


_REFUSES = re.compile(r"\b(no|nope|nah|not|don'?t)\b", re.IGNORECASE)


def parse_yes_no(text: str) -> bool | None:
    """The answer to a plain question. None: neither yes nor no."""
    if _REFUSES.search(text):
        return False
    return True if _YES.search(text) or _CONFIRM.search(text) else None


_REPEAT = re.compile(
    r"\b(repeat|again|once more|one more time|slower|slowly|missed (it|that)|"
    r"(didn'?t|did not|couldn'?t) (get|catch|hear)|(what|which) (is|was) (it|the|my)\b.*\bnumber|"
    r"what'?s (it|the|my)\b.*\bnumber)\b",
    re.IGNORECASE,
)
_FINISHED = re.compile(
    r"\b(no|nope|nah|nothing|bye|goodbye|thanks|thank you|good|fine|all|it)\b", re.IGNORECASE
)
# Every word of an answer that only says "I'm done". One other word, and
# the caller may still need something.
_FINISHED_WORDS = frozenset(
    "no nope nah nothing else more thanks thank you so very much that that's thats is was will be "
    "all it i i'm im am we we're are good fine okay ok great perfect bye goodbye have a nice day "
    "one too for now everything got yes yeah".split()
)

ClosingAnswer = Literal["repeat", "finished", "unclear"]


def parse_closing(text: str) -> ClosingAnswer:
    """The answer to "shall I repeat the number, or is there anything
    else?". A plain yes is read as "repeat it". "Finished" ends the
    call, so nothing else may be in the answer."""
    if _REPEAT.search(text):
        return "repeat"
    words = re.findall(r"[^\W_]+(?:'[^\W_]+)?", text.lower().replace("’", "'"))
    if "?" not in text and _FINISHED.search(text) and set(words) <= _FINISHED_WORDS:
        return "finished"
    return "repeat" if parse_yes_no(text) else "unclear"


class RuleSlotInterpreter:
    """Deterministic: ordinals, a weekday or time that matches one
    offered slot, yes/no, plus keyword preferences."""

    def interpret(self, text: str, offered: list[Slot]) -> SlotInterpretation:
        """Read the answer with fixed patterns."""
        choice = parse_slot_choice(text, offered)
        preference = parse_preference(text)
        if isinstance(choice, int):
            slot = offered[choice]
            # "the Tuesday one, but in the afternoon" for a Tuesday
            # morning slot is a request for other times, not a yes.
            if preference.part_of_day and not preference.matches(slot, None):
                return SlotInterpretation(action="decline", preference=preference)
            return SlotInterpretation(action="choose", index=choice)
        if not preference.is_empty():
            return SlotInterpretation(action="decline", preference=preference)
        return SlotInterpretation(action=choice)


def slot_answer_from_model(data: object, offered: list[Slot]) -> SlotInterpretation:
    """Validates the `slot` object of the intent agent's JSON. Anything
    malformed, or a choice outside the offer, is "unclear": the dialog
    asks again instead of guessing."""
    if not isinstance(data, dict):
        return SlotInterpretation(action="unclear")
    action = data.get("action")
    if action == "choose":
        option = data.get("option")
        if (
            isinstance(option, bool)
            or not isinstance(option, int)
            or not 1 <= option <= len(offered)
        ):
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
