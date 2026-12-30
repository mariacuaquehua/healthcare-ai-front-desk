"""
Booking dialog (ADR-038, ADR-064): identify the caller, check they are a
patient, negotiate a time, book, and close the call, over many turns.

    booking request -> reason, if it was not said (ADR-051)
      -> patient code, on the keypad (ADR-062)
           -> found                 -> offer times
           -> not found, or "I don't have it"
                -> full name and birth date
                     -> found       -> offer times
                     -> not found (two tries) -> staff
      -> found, not eligible        -> staff
      -> "I'm a new patient"        -> staff
      -> offer 2 times (up to 3 rounds)
           -> caller picks one      -> "shall I book it?"
                -> yes              -> book (ledger, INC-1) -> close
                -> no               -> offer the next times
           -> slot taken meanwhile  -> offer the next times
           -> nothing fits          -> "transfer you to the front desk?"
                -> yes: staff; no: goodbye
           -> no open times         -> staff
      -> close: the reservation number, "repeat it, or anything else?"
           -> repeat it, or answer something else, and ask again
           -> nothing else          -> goodbye, hang up

Who decides what (product decision):
- The intent agent (src/agents/intent_router.py, Gemini on GCP) decides
  what the caller wants on each turn — answer, a question about the
  practice, talk to a person, cancel... — and, when times were offered,
  which one was chosen or what to offer instead (a weekday,
  morning/afternoon, later). The orchestrator routes the turn; this
  dialog only receives answers.
- This code decides everything with consequences: the order of the
  steps, which record matches, eligibility, and when to write.
- The writes and lookups with consequences go through the scheduling
  tools (ADR-040, src/booking/tools.py): on Cloud Run, the FastMCP tools
  over the MCP protocol, which re-check the slot, the ledger and consent
  themselves.

PHI rules:
- The caller is identified by a code (src/booking/patient_code.py). It
  is used in the turn that brings it and never kept, logged or shown to
  a model. Only the registry's patient_id stays.
- The name and birth date, asked only without a code, are read by
  Cloud DLP (src/booking/identity.py) and forgotten after the lookup.
- Nothing the dialog says repeats any of them.
- Every dialog turn reports a `step` label (turn_telemetry); never a
  value.

Between turns the dialog lives in the graph's checkpoint
(front_desk_agent/utils/state.py), without the name and birth date.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Callable, Literal

from src.booking.availability import Slot, SlotFinder
from src.booking.consent import ConsentGate
from src.booking.identity import (
    IdentityExtractor,
    RuleIdentityExtractor,
    log_birth_date_step,
)
from src.booking.interpreter import (
    RuleSlotInterpreter,
    SlotInterpretation,
    SlotPreference,
    parse_closing,
    parse_confirmation,
    parse_yes_no,
)
from src.booking.patient_code import CODE_LENGTH, says_new_patient, says_no_code
from src.booking.patients import Patient, PatientDirectory
from src.booking.policy import classify_appointment_reason, sms_sentence, spoken_reason
from src.booking.scheduling import BookingWriter
from src.booking.tools import LocalSchedulingTools, SchedulingTools
from src.observability.timings import timed

logger = logging.getLogger("healthcare_ai_front_desk.booking")

Stage = Literal[
    "ask_reason",
    "ask_code",
    "ask_identity",
    "offer_slots",
    "confirm",
    "offer_transfer",
    "wrap_up",  # booked: anything else?
]

MAX_OFFER_ROUNDS = 3  # offers of new times before the front desk is offered
MAX_RETRIES = 2  # unclear answers in a row at one step before staff takes over
MAX_LOOKUPS = 3  # codes tried in one call before staff takes over
MAX_NAME_LOOKUPS = 2  # searches by name and birth date in one call
# Searches of either kind from one phone in 24 hours, over any number
# of calls.
MAX_LOOKUPS_PER_PHONE = 10
SLOTS_PER_OFFER = 2


@dataclass
class BookingDialog:
    """Where one caller's booking is."""

    reason: str
    stage: Stage = "ask_reason"
    # The reason is asked once: "general" may be the caller's answer.
    reason_asked: bool = False
    # The caller has no code, or it was not found: ask who they are.
    without_code: bool = False
    # Identified by the code. A name and a birth date are known to
    # relatives: enough to book, not to hear about a booking.
    by_code: bool = False
    # PHI: held only until the lookup, then cleared. Never stored.
    first_name: str | None = field(default=None, repr=False)
    last_name: str | None = field(default=None, repr=False)
    birth_date: date | None = field(default=None, repr=False)
    patient_id: str | None = None
    # The times offered; at "confirm", only the one the caller chose.
    offered: list[Slot] = field(default_factory=list)
    excluded: set[str] = field(default_factory=set)
    offer_rounds: int = 0
    retries: int = 0
    lookups: int = 0
    name_lookups: int = 0
    # Set once it is booked, to repeat it.
    confirmation_id: str | None = None


@dataclass(frozen=True)
class DialogReply:
    """What the caller hears, and what this turn did."""

    text: str
    # Telemetry label for this turn, e.g. ask_code, offer, booked,
    # handoff_not_found. Never contains caller data.
    step: str
    done: bool
    confirmation_id: str | None = None
    sms_sent: bool = False

    @property
    def outcome(self) -> str:
        """INC-3 per-call milestone: "completed" once a confirmation
        exists, otherwise "not_completed" (the call is trying to
        book)."""
        return "completed" if self.confirmation_id else "not_completed"

    @property
    def end_call(self) -> bool:
        """Whether to say goodbye and hang up: only once the caller
        needs nothing else. Never true when a person takes over."""
        return self.step == "goodbye"


# --- what the caller hears --------------------------------------------

_FOUND = "I found your record. "
_HANDOFF_EXIT = "No problem. I'll connect you with a member of our team."
_HANDOFF_UNCLEAR = (
    "I'm having trouble understanding, so let me connect you with a member of our "
    "team who can help."
)
_HANDOFF_NOT_FOUND = (
    "I still couldn't find your patient record. Let me connect you with a "
    "staff member who can help."
)
_HANDOFF_NEW_PATIENT = (
    "Welcome! Our team registers new patients, so let me connect you with a staff member "
    "who can help."
)
_HANDOFF_TOO_MANY_LOOKUPS = (
    "I can't look up any more records from this phone today. Let me connect you with a staff "
    "member who can help."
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
_TRANSFER_QUESTION = "Would you like me to transfer you to the front desk?"
_HANDOFF_REQUESTED = "Of course. Let me transfer you to the front desk."
_NOTHING_BOOKED = "Okay, I haven't booked anything."
_ANYTHING_ELSE = "Do you need anything else?"
_REPEAT_OR_ELSE = "Should I repeat the number, or do you need anything else?"
# Says nothing about an existing appointment (ADR-067).
_HANDOFF_NEEDS_ID = (
    "I can't finish this booking without your patient ID. Let me connect you with the front "
    "desk, who can help."
)
_HANDOFF_IN_PROGRESS = (
    "I'm still confirming a booking for you from a moment ago, so I won't create a second one. "
    "A staff member will confirm it with you shortly."
)
_HANDOFF_UNAVAILABLE = (
    "I can't confirm bookings right now, so I haven't scheduled anything. "
    "Let me connect you with a staff member who can book it for you."
)


def _code_request(by_keypad: bool) -> str:
    """How to give the code: on the keypad in a call, typed in a text
    conversation. The caller hears "patient ID"."""
    without = 'Or say "I don\'t have it".'
    if by_keypad:
        return f"enter your patient ID on the keypad, then press pound. {without}"
    return f"reply with your {CODE_LENGTH}-digit patient ID. {without}"


def _identity_request(dialog: BookingDialog) -> tuple[str, str]:
    """(step, question) for what is still missing of the name and birth
    date."""
    if dialog.first_name is None and dialog.birth_date is None:
        return "ask_identity", "Please tell me your full name and your date of birth."
    if dialog.first_name is None:
        return "ask_name", "And what is your first and last name?"
    return "ask_birth_date", "And what is your date of birth?"


def _spoken_times(slots: list[Slot]) -> str:
    """The offered times; one day said once: "Thursday, December 31 at
    9:00 AM or 10:00 AM"."""
    first, *others = slots
    parts = [first.spoken()]
    for slot in others:
        same_day = slot.start.date() == first.start.date()
        parts.append(slot.spoken().rsplit(" at ", 1)[1] if same_day else slot.spoken())
    return " or ".join(parts)


def spoken_number(confirmation_id: str) -> str:
    """The reservation number as it is said, one character at a time:
    "conf-000012" -> "0, 0, 0, 0, 1, 2"."""
    return ", ".join(c for c in confirmation_id.rsplit("-", 1)[-1].upper() if c.isalnum())


def _when(start_time: str) -> str | None:
    try:
        start = datetime.fromisoformat(start_time)
    except ValueError:
        return None
    return Slot(start=start, provider="").spoken()


class BookingFlow:
    """Runs one dialog step per turn. Holds no per-call state itself:
    the BookingDialog it is given does (one per call, in the call
    session)."""

    def __init__(
        self,
        *,
        patients: PatientDirectory,
        slots: SlotFinder,
        booking_writer: BookingWriter,
        consent_gate: ConsentGate,
        identity: IdentityExtractor | None = None,
        count_lookup: Callable[[str, str], int] | None = None,
        tools: SchedulingTools | None = None,
        bookable_reasons: set[str] | None = None,
        cancellation_policy: str = ("To cancel or change it, call us at least 24 hours before."),
    ) -> None:
        self._patients = patients
        # ADR-040: open times, the booking and the SMS go through the
        # scheduling tools — the MCP tools on Cloud Run, in-process
        # otherwise.
        self._tools = tools or LocalSchedulingTools(slots, booking_writer, consent_gate)
        self._identity = identity or RuleIdentityExtractor()
        # (practice, phone) -> searches made from it in 24 hours, this
        # one included.
        self._count_lookup = count_lookup
        self._bookable = bookable_reasons
        self._cancellation_policy = cancellation_policy

    @property
    def tools_transport(self) -> str:
        """ "mcp" or "local" (turn_telemetry.booking_tools, ADR-040)."""
        return self._tools.transport

    def start(
        self,
        reason: str,
        *,
        practice_id: str = "",
        caller_phone_number: str | None = None,
        patient_code: str | None = None,
        by_keypad: bool = True,
    ) -> tuple[BookingDialog, DialogReply]:
        """Open a booking with whatever the caller already said, and ask
        for the first thing missing."""
        dialog = BookingDialog(reason=reason)
        prefix = "Sure. "
        if patient_code:
            stopped = self._identify(
                dialog, practice_id, patient_code, caller_phone_number, by_keypad
            )
            if stopped is not None:
                return dialog, stopped
            prefix = _FOUND
        return dialog, self._next(dialog, practice_id, prefix, by_keypad)

    def handle(
        self,
        dialog: BookingDialog,
        *,
        practice_id: str,
        raw_text: str,
        caller_phone_number: str | None,
        slot_answer: SlotInterpretation | None = None,
        reason: str | None = None,
        patient_code: str | None = None,
        by_keypad: bool = True,
        says_name: bool = False,
        says_birth_date: bool = False,
    ) -> DialogReply:
        """One ANSWER to the dialog's question — the intent agent
        already decided this turn is an answer. `slot_answer` is the
        intent agent's reading of the answer to the offered times;
        without one (direct use), the rules read it. `reason` is its
        reading of the reason for the visit, with the same rule.
        `patient_code`: the digits entered in this turn, even if the
        dialog asked something else; `by_keypad`: how to ask for
        them. `says_name` and `says_birth_date`: the turn has them, even
        if the dialog asked for the code."""
        stage = dialog.stage
        if stage == "wrap_up":
            return self._on_closing(dialog, raw_text, by_keypad)
        if stage == "offer_transfer":
            return self._on_transfer(dialog, raw_text)
        if reason is None:
            reason = classify_appointment_reason(raw_text) if stage == "ask_reason" else "general"
        new_reason = reason not in ("general", dialog.reason)
        if new_reason:
            dialog.reason = reason

        if stage in ("offer_slots", "confirm"):
            if new_reason:
                return self._offer_for_new_reason(dialog, practice_id)
            if stage == "confirm":
                answer = slot_answer or parse_confirmation(raw_text, dialog.offered[0])
                return self._on_confirmation(
                    dialog, practice_id, answer, caller_phone_number, by_keypad
                )
            answer = slot_answer or RuleSlotInterpreter().interpret(raw_text, dialog.offered)
            return self._on_slot_choice(dialog, practice_id, answer)
        if patient_code:
            stopped = self._identify(
                dialog, practice_id, patient_code, caller_phone_number, by_keypad
            )
            return stopped or self._next(dialog, practice_id, _FOUND, by_keypad)
        if stage == "ask_reason" or new_reason:
            return self._next(dialog, practice_id, "Thank you. ", by_keypad)
        if says_new_patient(raw_text):
            return DialogReply(text=_HANDOFF_NEW_PATIENT, step="handoff_new_patient", done=True)
        if stage == "ask_identity" or says_name or says_birth_date or says_no_code(raw_text):
            return self._on_identity(
                dialog,
                practice_id,
                raw_text,
                caller_phone_number,
                by_keypad,
                says_name=says_name,
                says_birth_date=says_birth_date,
            )
        return self._retry_code(dialog, "Sorry, I didn't get your patient ID.", by_keypad)

    @staticmethod
    def exit() -> DialogReply:
        """The caller asked for a person or to stop."""
        return DialogReply(text=_HANDOFF_EXIT, step="caller_exit", done=True)

    @staticmethod
    def goodbye(dialog: BookingDialog) -> DialogReply:
        """The caller says goodbye. In the middle of a booking it is
        dropped, and the caller is told so."""
        text = "" if dialog.stage == "wrap_up" else _NOTHING_BOOKED
        return DialogReply(text=text, step="goodbye", done=True)

    @staticmethod
    def resume(dialog: BookingDialog, by_keypad: bool = True) -> str:
        """The dialog's question again, after the caller asked something
        else in the middle (a faq detour)."""
        if dialog.stage == "ask_reason":
            return "Now, back to your appointment: what is the reason for your visit?"
        if dialog.stage == "ask_code":
            return f"Now, back to your appointment: please {_code_request(by_keypad)}"
        if dialog.stage == "ask_identity":
            return f"Now, back to your appointment. {_identity_request(dialog)[1]}"
        if dialog.stage == "offer_transfer":
            return _TRANSFER_QUESTION
        if dialog.stage == "wrap_up":
            return _ANYTHING_ELSE
        if dialog.stage == "confirm":
            return (
                f"Now, back to your appointment: shall I book {spoken_reason(dialog.reason)} "
                f"on {dialog.offered[0].spoken()}?"
            )
        options = _spoken_times(dialog.offered)
        return f"Now, back to your appointment: which time works for you, {options}?"

    # -- steps --

    def _retry(self, dialog: BookingDialog, step: str, text: str) -> DialogReply:
        dialog.retries += 1
        if dialog.retries > MAX_RETRIES:
            return DialogReply(text=_HANDOFF_UNCLEAR, step="handoff_unclear", done=True)
        return DialogReply(text=text, step=step, done=False)

    def _retry_code(self, dialog: BookingDialog, problem: str, by_keypad: bool) -> DialogReply:
        return self._retry(dialog, "retry_code", f"{problem} Please {_code_request(by_keypad)}")

    def _next(
        self, dialog: BookingDialog, practice_id: str, prefix: str, by_keypad: bool
    ) -> DialogReply:
        """Ask for the first thing still missing: the reason, then who
        the caller is; with both, offer times."""
        dialog.retries = 0
        if dialog.reason == "general" and not dialog.reason_asked:
            dialog.reason_asked = True
            dialog.stage = "ask_reason"
            return DialogReply(
                text=f"{prefix}What is the reason for your visit?", step="ask_reason", done=False
            )
        if dialog.patient_id is not None:
            return self._offer(dialog, practice_id, prefix=prefix)
        if dialog.without_code:
            dialog.stage = "ask_identity"
            step, question = _identity_request(dialog)
            if dialog.birth_date is None:
                log_birth_date_step("asked", why="missing", retries=0)
            return DialogReply(text=f"{prefix}{question}", step=step, done=False)
        dialog.stage = "ask_code"
        return DialogReply(
            text=f"{prefix}Please {_code_request(by_keypad)}", step="ask_code", done=False
        )

    def _identify(
        self,
        dialog: BookingDialog,
        practice_id: str,
        patient_code: str,
        caller_phone_number: str | None,
        by_keypad: bool,
    ) -> DialogReply | None:
        """Find the caller's record by their code. None: found, and the
        booking can go on."""
        if dialog.patient_id is not None:
            return None
        if len(patient_code) != CODE_LENGTH:
            if dialog.stage != "ask_identity":
                dialog.stage = "ask_code"
            return self._retry_code(dialog, "That ID doesn't have 8 digits.", by_keypad)
        if self._lookup_limit_reached(practice_id, caller_phone_number):
            return DialogReply(
                text=_HANDOFF_TOO_MANY_LOOKUPS, step="handoff_too_many_lookups", done=True
            )
        with timed("booking.patient_lookup"):
            matches = self._patients.find(practice_id, patient_code)
        dialog.lookups += 1
        self._log_lookup("code", matches, dialog.lookups)
        if matches:
            dialog.by_code = True
            return self._accept(dialog, matches)
        if dialog.lookups >= MAX_LOOKUPS:
            return DialogReply(text=_HANDOFF_NOT_FOUND, step="handoff_not_found", done=True)
        dialog.without_code = True
        reply = self._next(
            dialog,
            practice_id,
            "I couldn't find a patient record with that ID, so let me look you up another way. ",
            by_keypad,
        )
        return replace(reply, step="code_not_found")

    def _on_identity(
        self,
        dialog: BookingDialog,
        practice_id: str,
        raw_text: str,
        caller_phone_number: str | None,
        by_keypad: bool,
        *,
        says_name: bool,
        says_birth_date: bool,
    ) -> DialogReply:
        """The caller has no code: read the name and the birth date, and
        look them up once both are known."""
        asked = dialog.stage == "ask_identity"
        dialog.without_code = True
        heard = self._listen(
            dialog,
            raw_text,
            name=says_name or (asked and dialog.first_name is None),
            birth_date=says_birth_date or (asked and dialog.birth_date is None),
        )
        if not dialog.first_name or not dialog.birth_date:
            if heard or not asked:
                prefix = "Thank you. " if heard else "No problem. "
                return self._next(dialog, practice_id, prefix, by_keypad)
            _, question = _identity_request(dialog)
            example = " For example, March 14, 1990." if dialog.birth_date is None else ""
            reply = self._retry(
                dialog, "retry_identity", f"Sorry, I didn't catch that. {question}{example}"
            )
            if not reply.done and dialog.birth_date is None:
                log_birth_date_step("asked", why="not_understood", retries=dialog.retries)
            return reply

        first_name, last_name, birth_date = dialog.first_name, dialog.last_name, dialog.birth_date
        # Not needed after the lookup: forget them.
        dialog.first_name = dialog.last_name = dialog.birth_date = None
        if self._lookup_limit_reached(practice_id, caller_phone_number):
            return DialogReply(
                text=_HANDOFF_TOO_MANY_LOOKUPS, step="handoff_too_many_lookups", done=True
            )
        with timed("booking.patient_lookup"):
            matches = self._patients.find_by_identity(
                practice_id, first_name, last_name or "", birth_date
            )
        dialog.name_lookups += 1
        self._log_lookup("name", matches, dialog.name_lookups)
        if matches:
            stopped = self._accept(dialog, matches)
            return stopped or self._next(dialog, practice_id, _FOUND, by_keypad)
        if dialog.name_lookups >= MAX_NAME_LOOKUPS:
            return DialogReply(text=_HANDOFF_NOT_FOUND, step="handoff_not_found", done=True)
        dialog.stage, dialog.retries = "ask_identity", 0
        return DialogReply(
            text=(
                "I couldn't find a patient record with that name and date of birth. Let's try "
                "once more: please tell me your full name, as it appears on your record, and "
                "your date of birth."
            ),
            step="not_found_retry",
            done=False,
        )

    def _listen(
        self, dialog: BookingDialog, raw_text: str, *, name: bool, birth_date: bool
    ) -> bool:
        """Keep the name and birth date said in this turn; True if there
        was any. Called only for what is expected: each reading is a
        Cloud DLP call."""
        heard = False
        if not (name or birth_date):
            return heard
        with timed("booking.identity"):
            if name:
                full_name = self._identity.full_name(raw_text)
                if full_name is not None:
                    dialog.first_name, dialog.last_name = full_name
                    heard = True
            if birth_date:
                said = self._identity.date_of_birth(raw_text, date.today())
                if said is not None:
                    dialog.birth_date = said
                    heard = True
                log_birth_date_step("read", understood=said is not None)
        return heard

    def _lookup_limit_reached(self, practice_id: str, caller_phone_number: str | None) -> bool:
        """Count this search; True if the phone made too many today."""
        if self._count_lookup is None or not caller_phone_number:
            return False
        if self._count_lookup(practice_id, caller_phone_number) <= MAX_LOOKUPS_PER_PHONE:
            return False
        logger.warning(
            "patient lookup limit reached",
            extra={"fields": {"event": "patient_lookup_limit", "practice_id": practice_id}},
        )
        return True

    @staticmethod
    def _log_lookup(by: str, matches: list[Patient], attempt: int) -> None:
        """How many records matched; never what was searched."""
        logger.info(
            "patient looked up",
            extra={
                "fields": {
                    "event": "patient_lookup",
                    "by": by,
                    "matches": len(matches),
                    "attempt": attempt,
                }
            },
        )

    @staticmethod
    def _accept(dialog: BookingDialog, matches: list[Patient]) -> DialogReply | None:
        """Keep the record that was found. None: the booking can go
        on."""
        if len(matches) > 1:
            return DialogReply(text=_HANDOFF_AMBIGUOUS, step="handoff_ambiguous", done=True)
        if matches[0].status != "active":
            return DialogReply(text=_HANDOFF_INACTIVE, step="handoff_ineligible", done=True)
        dialog.patient_id = matches[0].patient_id
        dialog.first_name = dialog.last_name = dialog.birth_date = None
        return None

    def _offer_for_new_reason(self, dialog: BookingDialog, practice_id: str) -> DialogReply:
        """The caller changed the reason after hearing the times:
        another provider may see them, so offer again. It is not a "no",
        so it does not use a round."""
        dialog.offered = []
        reply = self._offer(dialog, practice_id, prefix="Of course. ")
        if reply.step == "offer":
            dialog.offer_rounds -= 1
        return reply

    def _offer(
        self,
        dialog: BookingDialog,
        practice_id: str,
        prefix: str,
        preference: SlotPreference | None = None,
    ) -> DialogReply:
        if self._bookable is not None and dialog.reason not in self._bookable:
            return DialogReply(
                text=(
                    f"{prefix}{spoken_reason(dialog.reason).capitalize()} has to be scheduled "
                    "with our team, so let me connect you with a staff member."
                ),
                step="handoff_not_bookable",
                done=True,
            )
        slots: list[Slot] = []
        if preference is not None and not preference.is_empty():
            # "Later" means after the last time already offered.
            not_before = max((s.start.date() for s in dialog.offered), default=None)
            if not_before is not None and preference.later:
                not_before += timedelta(days=1)
            slots = self._tools.find_open_slots(
                practice_id,
                dialog.reason,
                SLOTS_PER_OFFER,
                dialog.excluded,
                preference=preference,
                not_before=not_before,
            )
            if not slots:
                prefix += "I don't have openings that match that, but here are the closest. "
        if not slots:
            slots = self._tools.find_open_slots(
                practice_id, dialog.reason, SLOTS_PER_OFFER, dialog.excluded
            )
        if not slots:
            return DialogReply(text=prefix + _HANDOFF_NO_SLOTS, step="handoff_no_slots", done=True)
        dialog.offered = slots
        dialog.offer_rounds += 1
        dialog.stage = "offer_slots"
        dialog.retries = 0
        reason = spoken_reason(dialog.reason)
        if len(slots) == 1:
            options = f"For {reason}, I have {slots[0].spoken()}. Does that work?"
        else:
            options = f"For {reason}, I have {_spoken_times(slots)}. Which one works?"
        return DialogReply(text=prefix + options, step="offer", done=False)

    def _on_slot_choice(
        self,
        dialog: BookingDialog,
        practice_id: str,
        answer: SlotInterpretation,
    ) -> DialogReply:
        # The interpreter only maps onto the offer; the dialog re-checks
        # it.
        if (
            answer.action == "choose"
            and answer.index is not None
            and 0 <= answer.index < len(dialog.offered)
        ):
            chosen = dialog.offered[answer.index]
            dialog.offered = [chosen]
            dialog.stage = "confirm"
            dialog.retries = 0
            visit = self._summary(dialog)
            return DialogReply(
                text=f"{visit[0].upper()}{visit[1:]}. Shall I book it?",
                step="confirm",
                done=False,
            )
        if answer.action == "decline":
            return self._offer_others(dialog, practice_id, answer.preference)
        options = _spoken_times(dialog.offered)
        return self._retry(
            dialog,
            "retry_offer",
            f"Sorry, which time would you like: {options}? You can also ask for other times.",
        )

    def _on_confirmation(
        self,
        dialog: BookingDialog,
        practice_id: str,
        answer: SlotInterpretation,
        caller_phone_number: str | None,
        by_keypad: bool,
    ) -> DialogReply:
        """Only a clear yes writes the appointment."""
        if answer.action == "choose":
            return self._book(
                dialog, practice_id, dialog.offered[0], caller_phone_number, by_keypad
            )
        if answer.action == "decline":
            return self._offer_others(dialog, practice_id, answer.preference)
        return self._retry(
            dialog,
            "retry_confirm",
            f"Sorry, I need a yes or a no. Shall I book {self._summary(dialog)}?",
        )

    @staticmethod
    def _summary(dialog: BookingDialog) -> str:
        return f"{spoken_reason(dialog.reason)} on {dialog.offered[0].spoken()}"

    def _offer_others(
        self, dialog: BookingDialog, practice_id: str, preference: SlotPreference
    ) -> DialogReply:
        """The caller refused: offer other times or, after three rounds,
        the front desk."""
        dialog.excluded.update(slot.slot_id for slot in dialog.offered)
        if dialog.offer_rounds >= MAX_OFFER_ROUNDS:
            dialog.stage, dialog.retries, dialog.offered = "offer_transfer", 0, []
            return DialogReply(
                text=f"I'm sorry I couldn't find a time that works. {_TRANSFER_QUESTION}",
                step="offer_transfer",
                done=False,
            )
        return self._offer(dialog, practice_id, prefix="No problem. ", preference=preference)

    def _on_transfer(self, dialog: BookingDialog, raw_text: str) -> DialogReply:
        """The answer to "transfer you to the front desk?"."""
        answer = parse_yes_no(raw_text)
        if answer is None:
            return self._retry(
                dialog, "retry_transfer", f"Sorry, I need a yes or a no. {_TRANSFER_QUESTION}"
            )
        if answer:
            return DialogReply(text=_HANDOFF_REQUESTED, step="handoff_requested", done=True)
        return self.goodbye(dialog)

    def _on_closing(self, dialog: BookingDialog, raw_text: str, by_keypad: bool) -> DialogReply:
        """It is booked: repeat the number as often as asked, and end
        only when the caller needs nothing else."""
        answer = parse_closing(raw_text)
        if answer == "finished":
            return self.goodbye(dialog)
        if answer == "repeat":
            dialog.retries = 0
            number = self._number(dialog.confirmation_id or "", by_keypad)
            return DialogReply(
                text=f"Your reservation number is {number}. {_REPEAT_OR_ELSE}",
                step="repeat_number",
                done=False,
            )
        dialog.retries += 1
        if dialog.retries > MAX_RETRIES:
            return self.goodbye(dialog)  # nothing is pending
        return DialogReply(
            text=f"Sorry, I didn't catch that. {_ANYTHING_ELSE}", step="retry_closing", done=False
        )

    @staticmethod
    def _number(confirmation_id: str, by_keypad: bool) -> str:
        """One character at a time in a call; as it is in a text."""
        return spoken_number(confirmation_id) if by_keypad else confirmation_id

    def _close(self, dialog: BookingDialog, confirmation_id: str) -> None:
        """Wait for "anything else?" before hanging up."""
        dialog.stage, dialog.retries, dialog.offered = "wrap_up", 0, []
        dialog.confirmation_id = confirmation_id

    def _book(
        self,
        dialog: BookingDialog,
        practice_id: str,
        slot: Slot,
        caller_phone_number: str | None,
        by_keypad: bool,
    ) -> DialogReply:
        with timed("booking.write"):
            result = self._tools.book(
                practice_id=practice_id,
                patient_id=dialog.patient_id or "",
                reason=dialog.reason,
                slot=slot,
            )
        if result.status == "slot_taken":
            # Someone took the time during the call. Offer the next
            # ones; a conflict is not the caller's "no", so it does not
            # use a round.
            dialog.excluded.add(slot.slot_id)
            reply = self._offer(dialog, practice_id, prefix="Sorry, that time was just taken. ")
            if reply.step != "offer":
                return reply
            dialog.offer_rounds -= 1
            return DialogReply(text=reply.text, step="slot_taken", done=False)
        if result.status in ("in_progress", "already_booked") and not dialog.by_code:
            return DialogReply(text=_HANDOFF_NEEDS_ID, step="handoff_needs_id", done=True)
        if result.status == "in_progress":
            return DialogReply(text=_HANDOFF_IN_PROGRESS, step="in_progress", done=True)
        if result.status in ("unavailable", "failed"):
            return DialogReply(
                text=_HANDOFF_UNAVAILABLE, step=f"handoff_{result.status}", done=True
            )

        confirmation = result.confirmation
        self._close(dialog, confirmation.confirmation_id)
        number = self._number(confirmation.confirmation_id, by_keypad)
        if result.status == "already_booked":
            when = _when(confirmation.start_time)
            at = f" for {when}" if when else ""
            return DialogReply(
                text=(
                    f"You already have {spoken_reason(dialog.reason)} booked{at}, so I haven't "
                    f"created a second one. Your reservation number is {number}. "
                    f"{_REPEAT_OR_ELSE}"
                ),
                step="already_booked",
                done=False,
                confirmation_id=confirmation.confirmation_id,
            )
        # Consent is checked inside the SMS tool (INC-5); no phone, no
        # SMS.
        sms_sent = bool(
            caller_phone_number
            and self._tools.send_confirmation_sms(
                practice_id=practice_id,
                caller_phone_number=caller_phone_number,
                confirmation_id=confirmation.confirmation_id,
            )
        )
        # The visit was just confirmed, so it is not said again.
        about_text = f"{sms_sentence()} " if sms_sent else ""
        return DialogReply(
            text=(
                f"You're booked. Your reservation number is {number}. "
                f"{about_text}{self._cancellation_policy} {_REPEAT_OR_ELSE}"
            ),
            step="booked",
            done=False,
            confirmation_id=confirmation.confirmation_id,
            sms_sent=sms_sent,
        )
