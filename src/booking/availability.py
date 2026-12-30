"""
Appointment availability (ADR-038): the open times the booking dialog
offers, two at a time.

There is no real PMS schedule on GCP (no Open Dental credentials), so
the default `DemoCalendar` generates a fixed weekly grid in the
practice's time zone and leaves out every slot the demo PMS
(FakeBookingWriter) already booked. Real availability (Open Dental's
appointment-slot search) is not built: with Open Dental configured,
`get_slot_finder` returns a finder with NO slots, so every caller is
handed to staff instead of being offered demo times that would be
written into a real schedule (ADR-038).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

from src.booking import scheduling

# Who sees which reason. Spoken to the caller as "with our hygienist".
_PROVIDER_FOR_REASON = {"cleaning": "hygienist", "whitening": "hygienist"}
_DEFAULT_PROVIDER = "dentist"
_SLOT_HOURS = (9, 10, 11, 13, 14, 15, 16)  # 12:00 is lunch
_SLOT_MINUTES = 60


def provider_for(reason: str) -> str:
    """Return who sees patients for this reason."""
    return _PROVIDER_FOR_REASON.get(reason, _DEFAULT_PROVIDER)


@dataclass(frozen=True)
class Slot:
    """One open time with one provider."""

    start: datetime  # timezone-aware, in the practice's time zone
    provider: str
    duration_minutes: int = _SLOT_MINUTES

    @property
    def slot_id(self) -> str:
        """Stable id: the same slot always has the same id, so a
        caller's choice and a PMS conflict check refer to the same
        thing."""
        return f"{self.provider}|{self.start.isoformat()}"

    def spoken(self) -> str:
        """ "Tuesday, March 3 at 9:00 AM" — built by hand: strftime's
        no-padding flags are not portable."""
        hour12 = self.start.hour % 12 or 12
        meridiem = "AM" if self.start.hour < 12 else "PM"
        return f"{self.start:%A, %B} {self.start.day} at {hour12}:{self.start:%M} {meridiem}"


def parse_slot_id(slot_id: str) -> tuple[str, datetime] | None:
    """Split a slot id into provider and start, if valid."""
    provider, _, start = slot_id.partition("|")
    try:
        parsed = datetime.fromisoformat(start)
    except ValueError:
        return None
    if not provider or parsed.tzinfo is None:
        return None
    return provider, parsed


class SlotFinder(Protocol):
    """Finds a practice's open times."""

    def find_open_slots(
        self,
        practice_id: str,
        reason: str,
        limit: int,
        exclude: set[str],
        preference=None,
        not_before=None,
    ) -> list[Slot]:
        """Up to `limit` open slots for this reason, soonest first,
        skipping the ids in `exclude` (times the caller already turned
        down) and, if given, keeping only slots
        `preference.matches(slot, not_before)`
        (src/booking/interpreter.py: weekday, morning/afternoon,
        later)."""
        ...

    def get_open_slot(self, practice_id: str, reason: str, slot_id: str) -> Slot | None:
        """The slot if `slot_id` is a currently open slot for this
        reason — so an MCP client cannot book an arbitrary time."""
        ...


class DemoCalendar:
    """Fixed grid: weekdays, 9:00-17:00 minus lunch, one-hour slots,
    from tomorrow for `horizon_days`, in the practice's time zone. A
    slot is open unless `is_taken(practice_id, provider, start_iso)`
    says the demo PMS already booked it."""

    def __init__(
        self,
        is_taken: Callable[[str, str, str], bool],
        timezone: str = "America/Los_Angeles",
        horizon_days: int = 14,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._is_taken = is_taken
        self._tz = ZoneInfo(timezone)
        self._horizon_days = horizon_days
        self._clock = clock or (lambda: datetime.now(self._tz))

    def _grid(self, reason: str):
        provider = provider_for(reason)
        today = self._clock().astimezone(self._tz).date()
        for offset in range(1, self._horizon_days + 1):
            day = today + timedelta(days=offset)
            if day.weekday() >= 5:  # Saturday, Sunday
                continue
            for hour in _SLOT_HOURS:
                yield Slot(
                    start=datetime.combine(day, time(hour), tzinfo=self._tz), provider=provider
                )

    def find_open_slots(
        self,
        practice_id: str,
        reason: str,
        limit: int,
        exclude: set[str],
        preference=None,
        not_before=None,
    ) -> list[Slot]:
        """Return the next open times that fit the request."""
        open_slots: list[Slot] = []
        for slot in self._grid(reason):
            if slot.slot_id in exclude or self._is_taken(
                practice_id, slot.provider, slot.start.isoformat()
            ):
                continue
            if preference is not None and not preference.matches(slot, not_before):
                continue
            open_slots.append(slot)
            if len(open_slots) >= limit:
                break
        return open_slots

    def get_open_slot(self, practice_id: str, reason: str, slot_id: str) -> Slot | None:
        """Return the slot if it is open right now."""
        for slot in self._grid(reason):
            if slot.slot_id == slot_id:
                return (
                    None
                    if self._is_taken(practice_id, slot.provider, slot.start.isoformat())
                    else slot
                )
        return None


class NoAvailability:
    """Used when a real PMS is configured but its slot search is not
    built: offering demo times would write invented appointments into a
    real schedule, so every caller goes to staff instead."""

    def find_open_slots(
        self,
        practice_id: str,
        reason: str,
        limit: int,
        exclude: set[str],
        preference=None,
        not_before=None,
    ) -> list[Slot]:
        """Return no times."""
        return []

    def get_open_slot(self, practice_id: str, reason: str, slot_id: str) -> Slot | None:
        """Return None: nothing is open."""
        return None


def taken_checker(booking_writer) -> Callable[[str, str, str], bool]:
    """The demo PMS's view of which slots are booked. Unwraps the ledger
    wrapper; a writer without `is_taken` reports nothing taken."""
    inner = getattr(booking_writer, "inner", booking_writer)
    return getattr(inner, "is_taken", lambda practice_id, provider, start_time: False)


def get_slot_finder(settings) -> SlotFinder:
    """Return the slot finder for these settings."""
    if settings.is_configured_for_open_dental:
        return NoAvailability()
    # Looked up on every call, not captured once: tests swap the demo
    # writer.
    return DemoCalendar(
        is_taken=lambda *args: scheduling.demo_booking_writer().is_taken(*args),
        timezone=settings.practice_timezone,
        horizon_days=settings.booking_horizon_days,
    )
