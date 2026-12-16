import pytest

from src.app.call_session import reset_call_sessions
from src.app.rate_limit import reset_turn_rate_limiter
from src.booking import idempotency, scheduling


@pytest.fixture(autouse=True)
def _fresh_process_singletons():
    """The turn rate limiter, the call sessions, the in-memory idempotency
    ledger and the demo booking writer are process-wide singletons; without
    a reset, state from earlier tests (rate-limit tokens, call sessions,
    already-booked patients) would leak into later ones."""
    reset_turn_rate_limiter()
    reset_call_sessions()
    idempotency._demo_ledger = None
    scheduling._demo_booking_writer = scheduling.FakeBookingWriter()
    yield
    reset_turn_rate_limiter()
    reset_call_sessions()
    idempotency._demo_ledger = None
