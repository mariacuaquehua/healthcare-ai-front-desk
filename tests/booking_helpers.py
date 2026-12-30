"""Shared helpers for tests that book through the multi-turn dialog
(ADR-038, ADR-062)."""

import re

from fastapi.testclient import TestClient

from front_desk_agent.utils.state import dialog_from_state

# The fictional demo patient seeded in src/booking/patients.py.
DEMO_PRACTICE = "demo-practice"
DEMO_CODE = "40718263"

# A UUID, or a hash of 16 or more hexadecimal digits.
_RANDOM_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{16,}")


def said(text: str) -> dict[str, str]:
    """The request fields of one turn: digits alone are the keypad."""
    if text.isdecimal():
        return {"caller_text": "", "keypad_digits": text}
    return {"caller_text": text}


def run_turn(agent, text: str, **options):
    """One turn of the agent itself, with the same rule as `said`."""
    options.setdefault("practice_id", DEMO_PRACTICE)
    return agent.handle_turn(**said(text), **options)


def dialog_of(agent, call_state):
    """The booking in progress, as the checkpoint keeps it."""
    config = {"configurable": {"thread_id": call_state.thread_id}}
    return dialog_from_state(agent._graph.get_state(config).values.get("booking"))


def without_random_ids(text: str) -> str:
    """The text without random ids, which can contain any digits by
    chance and look like a leak."""
    return _RANDOM_ID.sub("[ID]", text)


def book_through_dialog(
    client: TestClient,
    *,
    call_id: str,
    phone: str | None = "+15550001234",
    practice_id: str = DEMO_PRACTICE,
    request: str = "I'd like to book an appointment",
    reason: str = "a cleaning",
    code: str = DEMO_CODE,
    choice: str = "the first one",
    confirm: str = "yes, please",
) -> list[dict]:
    """Runs the five turns of a booking call on /agents/turn and returns
    every response: request -> reason -> code (keypad) -> time -> yes.
    The request must not name a reason, or it is not asked."""
    responses = []
    for text in (request, reason, code, choice, confirm):
        payload = {"practice_id": practice_id, "call_id": call_id, **said(text)}
        if phone:
            payload["caller_phone_number"] = phone
        response = client.post("/agents/turn", json=payload)
        assert response.status_code == 200, response.text
        responses.append(response.json())
    return responses
