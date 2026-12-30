"""Fixtures shared by every test."""

import pytest

from front_desk_agent.config import reset_call_sessions
from src.app.rate_limit import reset_turn_rate_limiter
from src.booking import idempotency, scheduling
from src.booking.patients import reset_demo_directory


@pytest.fixture(autouse=True)
def _fresh_process_singletons():
    """The turn rate limiter, the call sessions, the in-memory
    idempotency ledger, the demo booking writer and the demo patient
    directory are process-wide singletons; without a reset, state from
    earlier tests (rate-limit tokens, call sessions, already-booked
    patients or slots) would leak into later ones."""
    reset_turn_rate_limiter()
    reset_call_sessions()
    reset_demo_directory()
    idempotency._demo_ledger = None
    scheduling._demo_booking_writer = scheduling.FakeBookingWriter()
    yield
    reset_turn_rate_limiter()
    reset_call_sessions()
    idempotency._demo_ledger = None
