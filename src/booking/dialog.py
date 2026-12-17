"""
Booking dialog (ADR-038): identify the caller, check they are a patient,
negotiate a time, then book — over several turns of one call.

    booking request -> ask name -> ask date of birth -> registry lookup
      -> not found (one retry)      -> staff (new patients are registered by a person)
      -> found, not eligible        -> staff
      -> found, eligible            -> offer 2 open times (up to 3 rounds)
           -> caller picks one      -> book (ledger, INC-104) -> confirm
           -> slot taken meanwhile  -> offer the next times
           -> nothing fits          -> staff will call back
           -> no open times         -> staff

Who decides what (product decision):
- The intent agent (src/agents/intent_router.py, Gemini on GCP) decides what
  the caller wants on each turn — answer, a question about the practice,
  talk to a person, cancel... — and, when times were offered, which one was
  chosen or what to offer instead (a weekday, morning/afternoon, later).
  The orchestrator routes the turn; this dialog only receives answers.
- Cloud DLP extracts the name and date of birth (src/booking/identity.py).
- This code decides everything with consequences: the order of the steps,
  which record matches, eligibility, and when to write.
- The writes and lookups with consequences go through the scheduling tools
  (ADR-040, src/booking/tools.py): on Cloud Run, the FastMCP tools over the
  MCP protocol, which re-check the slot, the ledger and consent themselves.

PHI rules:
- The caller's name and date of birth are read from the RAW turn text by
  the identity extractor (Cloud DLP, rules as fallback) — never by a
  generative model, which only sees the redacted turn. They live only in
  this dialog, in memory, until the lookup; then they are cleared. Only the
  registry's patient_id is kept.
- Nothing the dialog says repeats the name or the birth date, so no
  response (which the Post-Guard model reviews) carries them.
- Every dialog turn reports a `step` label (turn_telemetry); never a value.

State lives in the call session (src/app/call_session.py), in memory per
Cloud Run instance, like the per-call budget (KNOWN_GAPS §11).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Callable, Literal

from src.booking.availability import Slot, SlotFinder
from src.booking.consent import ConsentGate
from src.booking.identity import (  # noqa: F401 — parsers re-exported for tests and callers
    IdentityExtractor,
    RuleIdentityExtractor,
    parse_date_of_birth,
    parse_full_name,
)
from src.booking.interpreter import WEEKDAYS, RuleSlotInterpreter, SlotInterpretation, SlotPreference
from src.booking.patients import PatientDirectory
from src.booking.policy import sms_sentence, spoken_reason
from src.booking.scheduling import BookingWriter
from src.booking.tools import LocalSchedulingTools, SchedulingTools
from src.observability.timings import timed

logger = logging.getLogger("healthcare_ai_front_desk.booking")

Stage = Literal["ask_name", "ask_dob", "offer_slots"]

MAX_OFFER_ROUNDS = 3  # offers of new times before staff calls back
MAX_RETRIES = 2  # unclear answers in a row at one step before staff takes over
MAX_LOOKUPS = 2  # name + birth date attempts before staff takes over
SLOTS_PER_OFFER = 2


@dataclass
class BookingDialog:
    reason: str
    stage: Stage = "ask_name"
    # PHI: held only between the name and the lookup, then cleared.
    first_name: str | None = field(default=None, repr=False)
    last_name: str | None = field(default=None, repr=False)
    patient_id: str | None = None
    offered: list[Slot] = field(default_factory=list)
    excluded: set[str] = field(default_factory=set)
    offer_rounds: int = 0
    retries: int = 0
    lookups: int = 0


@dataclass(frozen=True)
class DialogReply:
    text: str
    # Telemetry label for this turn, e.g. ask_name, offer, booked,
    # handoff_not_found. Never contains caller data.
    step: str
    done: bool
    confirmation_id: str | None = None
    sms_sent: bool = False

    @property
    def outcome(self) -> str:
        """INC-123 per-call milestone: "completed" once a confirmation
        exists, otherwise "not_completed" (the call is trying to book)."""
        return "completed" if self.confirmation_id else "not_completed"


# --- rule-based slot choice (fallback of the intent agent) ----------------------------

_SECOND = re.compile(r"\b(second|2nd|latter|later one|last one|option (?:2|two)|number (?:2|two))\b", re.IGNORECASE)
_FIRST = re.compile(r"\b(first|1st|former|earlier one|option (?:1|one)|number (?:1|one))\b", re.IGNORECASE)
_BARE_NUMBER = re.compile(r"^\s*(?:the\s+)?([12])\s*\.?\s*$")
_YES = re.compile(r"\b(yes|yeah|yep|sure|ok(?:ay)?|sounds good|that works|perfect|great)\b", re.IGNORECASE)
_DECLINE = re.compile(
    r"\b(neither|none|no|nope|other|another|different|something else|"
    r"(?:don'?t|doesn'?t|do not|does not) work|can'?t do|not good)\b",
    re.IGNORECASE,
)
_WEEKDAYS = WEEKDAYS
_TIME = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?(?=\W|$)", re.IGNORECASE)

Choice = int | Literal["decline", "unclear"]


def parse_slot_choice(text: str, offered: list[Slot]) -> Choice:
    """Index of the chosen slot, "decline" (wants other times) or "unclear".
    Order matters: an explicit ordinal wins over everything ("the second
    one" contains "one"); then a weekday or a time that matches exactly one
    offered slot; then yes (one slot offered); then a decline."""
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

    by_day = [i for i, slot in enumerate(offered) if _WEEKDAYS[slot.start.weekday()] in lowered]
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


# --- what the caller hears -----------------------------------------------------------

_HANDOFF_EXIT = "No problem. I'll connect you with a member of our team."
_HANDOFF_UNCLEAR = (
    "I'm having trouble understanding, so let me connect you with a member of our team who can help."
)
_HANDOFF_NOT_FOUND = (
    "I still couldn't find a patient record with those details. New patients are registered by our team, "
    "so let me connect you with a staff member who can help."
)
_HANDOFF_AMBIGUOUS = (
    "I found more than one record that matches, so let me connect you with a staff member "
    "to make sure we book the right person."
)
_HANDOFF_INACTIVE = (
    "I found your record, but it needs a quick review by our team before I can book. "
    "Let me connect you with a staff member."
)
_HANDOFF_NO_SLOTS = (
    "I don't see any open times in the next two weeks. Let me connect you with our team, "
    "who can add you to the waitlist or offer another option."
)
_FOLLOW_UP = (
    "I'm sorry I couldn't find a time that works. I've noted your request, and our team will call you back "
    "to find a time."
)
_HANDOFF_IN_PROGRESS = (
    "I'm still confirming a booking for you from a moment ago, so I won't create a second one. "
    "A staff member will confirm it with you shortly."
)
_HANDOFF_UNAVAILABLE = (
    "I can't confirm bookings right now, so I haven't scheduled anything. "
    "Let me connect you with a staff member who can book it for you."
)


def _when(start_time: str) -> str | None:
    try:
        start = datetime.fromisoformat(start_time)
    except ValueError:
        return None
    return Slot(start=start, provider="").spoken()


class BookingFlow:
    """Runs one dialog step per turn. Holds no per-call state itself: the
    BookingDialog it is given does (one per call, in the call session)."""

    def __init__(
        self,
        *,
        patients: PatientDirectory,
        slots: SlotFinder,
        booking_writer: BookingWriter,
        consent_gate: ConsentGate,
        identity: IdentityExtractor | None = None,
        tools: SchedulingTools | None = None,
        bookable_reasons: set[str] | None = None,
        cancellation_policy: str = "If you need to cancel or change it, please call us at least 24 hours before.",
        today: Callable[[], date] = date.today,
    ) -> None:
        self._patients = patients
        # ADR-040: open times, the booking and the SMS go through the
        # scheduling tools — the MCP tools on Cloud Run, in-process otherwise.
        self._tools = tools or LocalSchedulingTools(slots, booking_writer, consent_gate)
        self._identity = identity or RuleIdentityExtractor()
        self._bookable = bookable_reasons
        self._cancellation_policy = cancellation_policy
        self._today = today

    @property
    def tools_transport(self) -> str:
        """"mcp" or "local" (turn_telemetry.booking_tools, ADR-040)."""
        return self._tools.transport

    def start(self, reason: str) -> tuple[BookingDialog, DialogReply]:
        dialog = BookingDialog(reason=reason)
        return dialog, DialogReply(
            text=(
                f"I can help you book {spoken_reason(reason)}. First, I need to confirm who you are. "
                "What is your first and last name?"
            ),
            step="ask_name",
            done=False,
        )

    def handle(
        self,
        dialog: BookingDialog,
        *,
        practice_id: str,
        raw_text: str,
        caller_phone_number: str | None,
        slot_answer: SlotInterpretation | None = None,
    ) -> DialogReply:
        """One ANSWER to the dialog's question — the intent agent already
        decided this turn is an answer. `raw_text` is read only by the
        identity extractor (name, birth date). `slot_answer` is the intent
        agent's reading of the answer to the offered times; without one
        (direct use), the rules read it."""
        if dialog.stage == "ask_name":
            return self._on_name(dialog, raw_text)
        if dialog.stage == "ask_dob":
            return self._on_date_of_birth(dialog, practice_id, raw_text)
        answer = slot_answer or RuleSlotInterpreter().interpret(raw_text, dialog.offered)
        return self._on_slot_choice(dialog, practice_id, answer, caller_phone_number)

    @staticmethod
    def exit() -> DialogReply:
        """The caller asked for a person or to stop."""
        return DialogReply(text=_HANDOFF_EXIT, step="caller_exit", done=True)

    @staticmethod
    def resume(dialog: BookingDialog) -> str:
        """The dialog's question again, after the caller asked something
        else in the middle (a faq detour)."""
        if dialog.stage == "ask_name":
            return "Now, back to your appointment: what is your first and last name?"
        if dialog.stage == "ask_dob":
            return "Now, back to your appointment: what is your date of birth?"
        options = " or ".join(slot.spoken() for slot in dialog.offered)
        return f"Now, back to your appointment: which time works for you, {options}?"

    # -- steps --

    def _retry(self, dialog: BookingDialog, step: str, text: str) -> DialogReply:
        dialog.retries += 1
        if dialog.retries > MAX_RETRIES:
            return DialogReply(text=_HANDOFF_UNCLEAR, step="handoff_unclear", done=True)
        return DialogReply(text=text, step=step, done=False)

    def _on_name(self, dialog: BookingDialog, raw_text: str) -> DialogReply:
        with timed("booking.identity"):
            name = self._identity.full_name(raw_text)
        if name is None:
            return self._retry(dialog, "retry_name", "Sorry, I didn't catch that. Please tell me your first and last name.")
        dialog.first_name, dialog.last_name = name
        dialog.stage = "ask_dob"
        dialog.retries = 0
        return DialogReply(text="Thank you. And what is your date of birth?", step="ask_dob", done=False)

    def _on_date_of_birth(self, dialog: BookingDialog, practice_id: str, raw_text: str) -> DialogReply:
        with timed("booking.identity"):
            dob = self._identity.date_of_birth(raw_text, self._today())
        if dob is None:
            return self._retry(
                dialog, "retry_dob", "Sorry, I didn't catch that. What is your date of birth, for example March 14, 1990?"
            )
        with timed("booking.patient_lookup"):
            matches = self._patients.find(practice_id, dialog.first_name or "", dialog.last_name or "", dob)
        # The name and birth date are not needed after the lookup: forget them.
        dialog.first_name = dialog.last_name = None
        dialog.lookups += 1
        dialog.retries = 0

        if not matches:
            if dialog.lookups < MAX_LOOKUPS:
                dialog.stage = "ask_name"
                return DialogReply(
                    text=(
                        "I couldn't find a patient record with that name and date of birth. Let's try once more: "
                        "please tell me your first and last name, as they appear on your record."
                    ),
                    step="not_found_retry",
                    done=False,
                )
            return DialogReply(text=_HANDOFF_NOT_FOUND, step="handoff_not_found", done=True)
        if len(matches) > 1:
            return DialogReply(text=_HANDOFF_AMBIGUOUS, step="handoff_ambiguous", done=True)

        patient = matches[0]
        if patient.status != "active":
            return DialogReply(text=_HANDOFF_INACTIVE, step="handoff_ineligible", done=True)
        if self._bookable is not None and dialog.reason not in self._bookable:
            return DialogReply(
                text=(
                    f"I found your record. {spoken_reason(dialog.reason).capitalize()} has to be scheduled "
                    "with our team, so let me connect you with a staff member."
                ),
                step="handoff_not_bookable",
                done=True,
            )
        dialog.patient_id = patient.patient_id
        return self._offer(dialog, practice_id, prefix="Thank you, I found your record. ")

    def _offer(
        self, dialog: BookingDialog, practice_id: str, prefix: str, preference: SlotPreference | None = None
    ) -> DialogReply:
        slots: list[Slot] = []
        if preference is not None and not preference.is_empty():
            # "Later" means after the last time already offered.
            not_before = max((s.start.date() for s in dialog.offered), default=None)
            if not_before is not None and preference.later:
                not_before += timedelta(days=1)
            slots = self._tools.find_open_slots(
                practice_id, dialog.reason, SLOTS_PER_OFFER, dialog.excluded, preference=preference, not_before=not_before
            )
            if not slots:
                prefix += "I don't have openings that match that, but here are the closest. "
        if not slots:
            slots = self._tools.find_open_slots(practice_id, dialog.reason, SLOTS_PER_OFFER, dialog.excluded)
        if not slots:
            return DialogReply(text=prefix + _HANDOFF_NO_SLOTS, step="handoff_no_slots", done=True)
        dialog.offered = slots
        dialog.offer_rounds += 1
        dialog.stage = "offer_slots"
        dialog.retries = 0
        provider = slots[0].provider
        if len(slots) == 1:
            options = f"I have one opening for {spoken_reason(dialog.reason)} with our {provider}: {slots[0].spoken()}. Does that work for you?"
        else:
            options = (
                f"I have two openings for {spoken_reason(dialog.reason)} with our {provider}: "
                f"{slots[0].spoken()}, or {slots[1].spoken()}. Which one works for you? "
                "You can also ask for other times."
            )
        return DialogReply(text=prefix + options, step="offer", done=False)

    def _on_slot_choice(
        self, dialog: BookingDialog, practice_id: str, answer: SlotInterpretation, caller_phone_number: str | None
    ) -> DialogReply:
        # The interpreter only maps onto the offer; the dialog re-checks it.
        if answer.action == "choose" and answer.index is not None and 0 <= answer.index < len(dialog.offered):
            return self._book(dialog, practice_id, dialog.offered[answer.index], caller_phone_number)
        if answer.action == "decline":
            dialog.excluded.update(slot.slot_id for slot in dialog.offered)
            if dialog.offer_rounds >= MAX_OFFER_ROUNDS:
                # The pseudocode's "schedule a follow-up": no CRM exists yet,
                # so the request is logged for staff (KNOWN_GAPS §2).
                logger.info(
                    "booking follow-up requested",
                    extra={"fields": {"event": "booking_follow_up", "practice_id": practice_id, "reason": dialog.reason}},
                )
                return DialogReply(text=_FOLLOW_UP, step="follow_up", done=True)
            return self._offer(dialog, practice_id, prefix="No problem. ", preference=answer.preference)
        options = " or ".join(slot.spoken() for slot in dialog.offered)
        return self._retry(
            dialog, "retry_offer", f"Sorry, which time would you like: {options}? You can also ask for other times."
        )

    def _book(
        self, dialog: BookingDialog, practice_id: str, slot: Slot, caller_phone_number: str | None
    ) -> DialogReply:
        with timed("booking.write"):
            result = self._tools.book(practice_id=practice_id, patient_id=dialog.patient_id or "", reason=dialog.reason, slot=slot)
        if result.status == "slot_taken":
            # Someone took the time during the call. Offer the next ones; a
            # conflict is not the caller's "no", so it does not use a round.
            dialog.excluded.add(slot.slot_id)
            reply = self._offer(dialog, practice_id, prefix="Sorry, that time was just taken. ")
            if reply.step != "offer":
                return reply
            dialog.offer_rounds -= 1
            return DialogReply(text=reply.text, step="slot_taken", done=False)
        if result.status == "in_progress":
            return DialogReply(text=_HANDOFF_IN_PROGRESS, step="in_progress", done=True)
        if result.status in ("unavailable", "failed"):
            return DialogReply(text=_HANDOFF_UNAVAILABLE, step=f"handoff_{result.status}", done=True)

        confirmation = result.confirmation
        if result.status == "already_booked":
            when = _when(confirmation.start_time)
            at = f" for {when}" if when else ""
            return DialogReply(
                text=(
                    f"You already have {spoken_reason(dialog.reason)} booked{at} "
                    f"(confirmation {confirmation.confirmation_id}), so I haven't created a second one."
                ),
                step="already_booked",
                done=True,
                confirmation_id=confirmation.confirmation_id,
            )
        # Consent is checked inside the SMS tool (INC-138); no phone, no SMS.
        sms_sent = bool(
            caller_phone_number
            and self._tools.send_confirmation_sms(
                practice_id=practice_id,
                caller_phone_number=caller_phone_number,
                confirmation_id=confirmation.confirmation_id,
            )
        )
        return DialogReply(
            text=(
                f"You're booked for {spoken_reason(dialog.reason)} on {slot.spoken()} with our {slot.provider} "
                f"(confirmation {confirmation.confirmation_id}). {sms_sentence(sms_sent)} {self._cancellation_policy}"
            ),
            step="booked",
            done=True,
            confirmation_id=confirmation.confirmation_id,
            sms_sent=sms_sent,
        )
