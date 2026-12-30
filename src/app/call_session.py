"""
Call sessions (ADR-036): one session per CALL, not per phone number.

Every turn belongs to a call, identified by `call_id`:
- a telephony client sends its own call identifier (e.g. the provider's
  call SID) on every turn;
- a client without one omits it on the first turn; the server opens a
  session, returns the new `call_id` in the response, and the client
  sends it back on the next turns (the simulator does this).

The session names the call's checkpoint thread (`thread_id`), where the
graph keeps the booking dialog in progress (ADR-038). A session that
expired and was opened again gets a new thread, so an old dialog never
comes back.

The session is what the two incident controls hang off:
- INC-4 (hold loop): spend and turns are added up per call; past either
  cap the call is handed to a human with no further model call. A
  session only expires after `idle_timeout` with no turns, so a loop
  never resets its own budget by running long.
- INC-3 (silent quality drop): each call reports, once, when it first
  tries to book and when it first completes a booking. The alert is on
  the share of CALLS that tried and did not complete — a caller who
  needed two tries and booked counts as a success.

This module holds the in-memory store used locally and in tests. On GCP
the sessions are in Firestore, shared by every instance and deleted
after 24 hours (FirestoreCallSessionStore,
front_desk_agent/utils/providers/gcp_adapter.py).
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

# Telephony call SIDs fit (Twilio: 34 chars); also rejects anything that
# could carry free text (and PHI) into the session key.
CALL_ID_PATTERN = r"^[A-Za-z0-9_-]{8,128}$"

_MAX_SESSIONS = 50_000  # memory bound; the longest-idle sessions are dropped first

_CALLER_WINDOW_SECONDS = 24 * 60 * 60

CALL_BUDGET_HANDOFF_TEXT = (
    "I want to make sure you get the help you need, so I'm connecting you with "
    "a member of our team now."
)


def new_call_id() -> str:
    """Return a random call id."""
    return f"call-{secrets.token_urlsafe(18)}"


def call_ref(practice_id: str, call_id: str) -> str:
    """Stable, non-reversible reference to a call for logs: groups the
    turns of one call without writing the call identifier itself."""
    return hashlib.sha256(f"{practice_id}:{call_id}".encode()).hexdigest()[:16]


def caller_ref(practice_id: str, phone_number: str) -> str:
    """Key of a caller's 24-hour message counter: a hash, never the
    number."""
    return hashlib.sha256(f"caller:{practice_id}:{phone_number}".encode()).hexdigest()[:32]


@dataclass
class CallSession:
    """One call's budget, counters and booking in progress."""

    ref: str
    last_seen: float
    # LangGraph checkpoint thread of this session.
    thread_id: str = ""
    turns: int = 0
    spent_usd: float = 0.0
    booking_attempted: bool = False
    booking_completed: bool = False


def budget_exceeded(session: CallSession, max_cost_usd: float, max_turns: int) -> str | None:
    """None if the call may take another turn; otherwise which cap it
    hit."""
    if session.turns >= max_turns:
        return "turns"
    if session.spent_usd >= max_cost_usd:
        return "cost"
    return None


class CallSessionStore:
    """Call sessions in this process's memory."""

    def __init__(
        self, idle_timeout_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._idle_timeout = idle_timeout_seconds
        self._clock = clock
        self._sessions: dict[str, CallSession] = {}
        self._callers: dict[str, tuple[float, int]] = {}  # ref -> (window start, messages)
        self._lookups: dict[str, tuple[float, int]] = {}  # ref -> (window start, searches)
        self._lock = threading.Lock()

    def open(self, practice_id: str, call_id: str) -> tuple[CallSession, bool]:
        """The call's session and whether it was just opened."""
        ref = call_ref(practice_id, call_id)
        now = self._clock()
        with self._lock:
            session = self._sessions.get(ref)
            is_new = session is None or now - session.last_seen > self._idle_timeout
            if is_new:
                if len(self._sessions) >= _MAX_SESSIONS:
                    stalest = min(self._sessions, key=lambda k: self._sessions[k].last_seen)
                    del self._sessions[stalest]
                session = CallSession(
                    ref=ref, last_seen=now, thread_id=f"{ref}-{secrets.token_hex(4)}"
                )
                self._sessions[ref] = session
            session.last_seen = now
            return session, is_new

    def admit_turn(self, session: CallSession, max_cost_usd: float, max_turns: int) -> str | None:
        """Checks the caps AND counts the turn in one step, under the
        lock. Checking first and counting after the turn (when its cost
        is known) let parallel turns of one call all pass the check
        before any of them was counted — 4 concurrent turns got through
        a 3-turn cap. Returns the cap hit (the turn is then NOT counted)
        or None (turn admitted)."""
        with self._lock:
            cap = budget_exceeded(session, max_cost_usd, max_turns)
            if cap is None:
                session.turns += 1
            return cap

    def record_cost(self, session: CallSession, cost_usd: float) -> None:
        """Adds an admitted turn's cost once it is known. The cost cap
        can therefore be overshot by the turns already in flight —
        bounded by the turn cap and the rate limits; the turn cap itself
        is exact."""
        with self._lock:
            session.spent_usd += max(0.0, cost_usd)

    def record_booking(self, session: CallSession, outcome: str | None) -> list[str]:
        """Milestones this turn reached for the first time in the call:
        "attempted" (first new-booking attempt) and/or "completed"
        (first confirmation). Each is reported once per call."""
        if outcome is None:
            return []
        reached = []
        with self._lock:
            if not session.booking_attempted:
                session.booking_attempted = True
                reached.append("attempted")
            if outcome == "completed" and not session.booking_completed:
                session.booking_completed = True
                reached.append("completed")
        return reached

    def count_caller_message(self, practice_id: str, phone_number: str) -> int:
        """Counts one message of this caller; returns the total in its
        24-hour window. Check and count are one step, like
        admit_turn."""
        return self._count(self._callers, practice_id, phone_number)

    def count_patient_lookup(self, practice_id: str, phone_number: str) -> int:
        """Counts one search for a patient from this phone, by code or
        by name; returns the total in its 24-hour window (ADR-062)."""
        return self._count(self._lookups, practice_id, phone_number)

    def _count(
        self, counters: dict[str, tuple[float, int]], practice_id: str, phone_number: str
    ) -> int:
        ref = caller_ref(practice_id, phone_number)
        now = self._clock()
        with self._lock:
            start, count = counters.get(ref, (now, 0))
            if now - start >= _CALLER_WINDOW_SECONDS:
                start, count = now, 0
            if ref not in counters and len(counters) >= _MAX_SESSIONS:
                del counters[min(counters, key=lambda k: counters[k][0])]
            counters[ref] = (start, count + 1)
            return count + 1
