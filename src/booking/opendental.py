"""
Phase 8 — Real PMS integration (Open Dental).

In the reference case, Open Dental runs 44% of the locations and is the
first integration because of its open, documented API (full read/write).
It is the only PMS in the case with a public API, so it is the obvious
candidate for a real integration in a portfolio without access to
Dentrix/Eaglesoft credentials (both are closed partner programs).

Authentication confirmed against Open Dental's official documentation: a
single header `Authorization: ODFHIR {DeveloperKey}/{CustomerKey}` —
Open Dental issues the Developer Key to the developer, and each practice
generates the Customer Key to authorize the integration (Setup >
Advanced Setup > API). POST to /appointments with PatNum, ProvNum,
AptDateTime and Op (operatory) as the minimum fields.

Idempotency (INC-1): the Open Dental API does NOT document a native
idempotency-key concept — this was verified, not assumed. Idempotency
here is client-side: a local dictionary of already-sent keys prevents a
duplicate POST on a retry WITHIN THE SAME PROCESS. Persistence across
restarts and instances comes from LedgeredBookingWriter
(src/booking/scheduling.py), which get_booking_writer() wraps around
this class — the booking ledger.

It has never run against a real Open Dental account (no test credentials
are connected) — it is verified only by building the request (headers,
payload, URL) against a mocked httpx transport in
tests/test_opendental.py, never against the real network.
"""

from __future__ import annotations

import logging

import httpx

from src.booking.scheduling import AppointmentConfirmation

logger = logging.getLogger("healthcare_ai_front_desk.booking")


class OpenDentalBookingWriter:
    """Real: the only BookingWriter implementation that talks to an
    actual PMS. See the module docstring for the known gaps
    (in-memory-only idempotency, no persistence across restarts)."""

    def __init__(self, developer_key: str, customer_key: str, base_url: str) -> None:
        self._developer_key = developer_key
        self._customer_key = customer_key
        self._base_url = base_url.rstrip("/")
        self._seen_idempotency_keys: dict[str, AppointmentConfirmation] = {}

    def _auth_header(self) -> dict[str, str]:
        return {"Authorization": f"ODFHIR {self._developer_key}/{self._customer_key}"}

    def book_appointment(
        self,
        *,
        practice_id: str,
        patient_id: str,
        patient_name: str,
        provider: str,
        start_time: str,
        duration_minutes: int,
        idempotency_key: str,
    ) -> AppointmentConfirmation:
        """Create the appointment in Open Dental. `patient_id` is not
        sent: Open Dental has its own patient numbers."""
        existing = self._seen_idempotency_keys.get(idempotency_key)
        if existing is not None:
            logger.info(
                "Idempotency key %s already processed in this process — NOT "
                "resending to Open Dental",
                idempotency_key,
            )
            return AppointmentConfirmation(**{**existing.__dict__, "was_duplicate_request": True})

        payload = {
            # PatNum would require resolving the patient first (search
            # by phone/name) — out of scope for this phase, which tests
            # the integration, not a real patient-matching flow.
            "ProvNum": provider,
            "AptDateTime": start_time,
            "Pattern": "X"
            * (duration_minutes // 5),  # Open Dental encodes duration in 5-minute blocks
            "Op": practice_id,
        }
        with httpx.Client(
            base_url=self._base_url, headers=self._auth_header(), timeout=10.0
        ) as client:
            response = client.post("/appointments", json=payload)
            response.raise_for_status()
            body = response.json()

        confirmation = AppointmentConfirmation(
            confirmation_id=str(body.get("AptNum", "unknown")),
            practice_id=practice_id,
            patient_name=patient_name,
            provider=provider,
            start_time=start_time,
            duration_minutes=duration_minutes,
            idempotency_key=idempotency_key,
            was_duplicate_request=False,
        )
        self._seen_idempotency_keys[idempotency_key] = confirmation
        return confirmation
