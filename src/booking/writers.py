"""
Which booking writer the app uses: Open Dental or the demo PMS.
"""

from datetime import timedelta

from src.booking.idempotency import get_idempotency_ledger
from src.booking.opendental import OpenDentalBookingWriter
from src.booking.scheduling import BookingWriter, LedgeredBookingWriter, demo_booking_writer


def get_booking_writer(settings) -> BookingWriter:
    """Factory: real (Open Dental, Phase 8) only if all three
    credentials are configured — see
    Settings.is_configured_for_open_dental. Fake by default: a
    module-level singleton. Either way it is wrapped in
    LedgeredBookingWriter, so idempotency is backed by the ledger
    (Firestore on GCP, in memory locally) — INC-1."""
    if settings.is_configured_for_open_dental:
        inner: BookingWriter = OpenDentalBookingWriter(
            developer_key=settings.open_dental_developer_key,
            customer_key=settings.open_dental_customer_key,
            base_url=settings.open_dental_base_url,
        )
    else:
        inner = demo_booking_writer()
    return LedgeredBookingWriter(
        inner,
        get_idempotency_ledger(settings),
        stale_pending_after=timedelta(minutes=settings.booking_pending_stale_minutes),
    )
