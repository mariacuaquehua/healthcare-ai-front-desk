"""Shared helpers for tests that book through the multi-turn dialog (ADR-038)."""

from fastapi.testclient import TestClient

# The fictional demo patient seeded in src/booking/patients.py.
DEMO_PRACTICE = "demo-practice"
DEMO_NAME = "Ana Lopez"
DEMO_DOB = "March 14, 1990"


def book_through_dialog(
    client: TestClient,
    *,
    call_id: str,
    phone: str | None = "+15550001234",
    practice_id: str = DEMO_PRACTICE,
    request: str = "I'd like to book a cleaning",
    name: str = DEMO_NAME,
    dob: str = DEMO_DOB,
    choice: str = "the first one",
) -> list[dict]:
    """Runs the four turns of a booking call on /agents/turn and returns
    every response: request -> name -> date of birth -> time."""
    responses = []
    for text in (request, name, dob, choice):
        payload = {"practice_id": practice_id, "caller_text": text, "call_id": call_id}
        if phone:
            payload["caller_phone_number"] = phone
        response = client.post("/agents/turn", json=payload)
        assert response.status_code == 200, response.text
        responses.append(response.json())
    return responses
