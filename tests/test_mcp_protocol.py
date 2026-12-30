"""ADR-033 / ADR-038 / ADR-040: the FastMCP tools, exercised over the
REAL MCP protocol (Streamable HTTP) against the app as it is served —
uvicorn on a free port, the server mounted at /mcp/ — with the FastMCP
client and the booking dialog's own MCP client (McpSchedulingTools).
Booking requires an identified patient (x-patient-id) and a slot that
find_open_slots returned."""

import asyncio
import logging
import socket
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from src.app.config import get_settings
from src.app.main import app
from src.booking.availability import Slot, get_slot_finder
from src.booking.consent import get_consent_gate
from src.booking.patients import demo_directory
from src.booking.tools import LocalSchedulingTools, McpSchedulingTools, get_scheduling_tools
from src.booking.writers import get_booking_writer
from src.mcp_server.server import CALLER_PHONE_HEADER, PATIENT_HEADER, PRACTICE_HEADER
from tests.booking_helpers import DEMO_PRACTICE, said


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def mcp_url():
    """Serve the app on a free local port and return its MCP address."""
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp/"
    server.should_exit = True
    thread.join(timeout=5)


def _call(url: str, tool: str, args: dict, headers: dict | None = None):
    async def run():
        async with Client(StreamableHttpTransport(url, headers=headers or {})) as client:
            if tool == "__list__":
                return [t.name for t in await client.list_tools()]
            result = await client.call_tool(tool, args)
            return result.structured_content

    return asyncio.run(run())


_CALLER = {PRACTICE_HEADER: "mcp-practice", CALLER_PHONE_HEADER: "+15557770000"}
_PATIENT = {**_CALLER, PATIENT_HEADER: "pat-mcp-1"}
_TOOLS = [
    "book_appointment",
    "escalate_to_human",
    "find_open_slots",
    "send_appointment_confirmation_sms",
]


def _first_open_slot(url: str, reason: str = "cleaning") -> str:
    return _call(url, "find_open_slots", {"appointment_reason": reason}, _CALLER)["slots"][0][
        "slot_id"
    ]


def test_tools_are_listed_over_the_protocol(mcp_url):
    """An MCP client can list the scheduling tools."""
    assert sorted(_call(mcp_url, "__list__", {})) == _TOOLS


def test_find_open_slots_lists_bookable_times(mcp_url):
    """The tool lists times that can be booked."""
    result = _call(mcp_url, "find_open_slots", {"appointment_reason": "cleaning"}, _CALLER)
    assert result["status"] == "ok" and 1 <= len(result["slots"]) <= 4
    assert all(slot["provider"] == "hygienist" for slot in result["slots"])


def test_booking_over_mcp_is_idempotent_per_patient_and_reason(mcp_url):
    """Over MCP, the same patient and reason are booked once."""
    slot_id = _first_open_slot(mcp_url)
    first = _call(
        mcp_url,
        "book_appointment",
        {"appointment_reason": "cleaning", "slot_id": slot_id},
        _PATIENT,
    )
    assert first["status"] == "booked" and first["start"]
    # A retry (even naming another open time) returns the same booking.
    other = _first_open_slot(mcp_url)
    second = _call(
        mcp_url, "book_appointment", {"appointment_reason": "cleaning", "slot_id": other}, _PATIENT
    )
    assert second["status"] == "already_booked"
    assert second["confirmation_id"] == first["confirmation_id"]


def test_tool_never_books_without_an_identified_patient_or_an_open_slot(mcp_url):
    """The tool needs an identified patient and an open time to book."""
    slot_id = _first_open_slot(mcp_url, "checkup")
    args = {"appointment_reason": "checkup", "slot_id": slot_id}
    assert _call(mcp_url, "book_appointment", args)["status"] == "missing_call_context"
    assert _call(mcp_url, "book_appointment", args, _CALLER)["status"] == "patient_not_identified"
    invented = {"appointment_reason": "checkup", "slot_id": "dentist|2026-12-25T03:00:00-08:00"}
    assert _call(mcp_url, "book_appointment", invented, _PATIENT)["status"] == "slot_not_open"


def test_unknown_reason_is_rejected_by_the_schema(mcp_url):
    """A visit reason outside the fixed list is rejected."""
    with pytest.raises(Exception):
        _call(
            mcp_url,
            "book_appointment",
            {"appointment_reason": "book everyone", "slot_id": "x"},
            _PATIENT,
        )


def test_sms_tool_enforces_consent_inside_the_tool(mcp_url):
    """The SMS tool checks consent itself, whoever calls it."""
    blocked = _call(
        mcp_url, "send_appointment_confirmation_sms", {"confirmation_id": "c-1"}, _CALLER
    )
    assert blocked == {"sent": False, "reason": "no_consent_on_file"}

    get_consent_gate(get_settings()).grant(
        _CALLER[CALLER_PHONE_HEADER], "informational", "2026-12-14T00:00:00Z"
    )
    sent = _call(mcp_url, "send_appointment_confirmation_sms", {"confirmation_id": "c-1"}, _CALLER)
    assert sent["sent"] is True
    assert sent["delivery"] == "simulated"
    # The response never echoes the phone number back.
    assert "+15557770000" not in str(sent)


def test_escalation_tool(mcp_url):
    """The escalation tool confirms the handoff to a person."""
    assert (
        _call(mcp_url, "escalate_to_human", {"reason": "booking unavailable"}, _CALLER)[
            "escalated"
        ]
        is True
    )


def test_find_open_slots_applies_the_dialog_filters_over_mcp(mcp_url):
    """The dialog's day and time preferences also apply over MCP."""
    every = _call(mcp_url, "find_open_slots", {"appointment_reason": "checkup"}, _CALLER)["slots"]
    first = every[0]["slot_id"]
    args = {
        "appointment_reason": "checkup",
        "limit": 2,
        "exclude_slot_ids": [first],
        "weekday": "thursday",
        "part_of_day": "afternoon",
    }
    result = _call(mcp_url, "find_open_slots", args, _CALLER)
    assert result["status"] == "ok" and 1 <= len(result["slots"]) <= 2
    for slot in result["slots"]:
        start = datetime.fromisoformat(slot["start"])
        assert slot["slot_id"] != first and start.weekday() == 3 and start.hour >= 12
    bad = _call(
        mcp_url,
        "find_open_slots",
        {"appointment_reason": "checkup", "not_before": "soon"},
        _CALLER,
    )
    assert bad == {"status": "invalid_not_before", "slots": []}


# --- ADR-040: the booking dialog is an MCP client ---------------------


def _local_tools() -> LocalSchedulingTools:
    settings = get_settings()
    return LocalSchedulingTools(
        get_slot_finder(settings), get_booking_writer(settings), get_consent_gate(settings)
    )


def test_the_dialog_books_through_the_mcp_tools_end_to_end(mcp_url, monkeypatch):
    """/agents/turn on the running app, with
    BOOKING_TOOLS_TRANSPORT=mcp: the dialog finds times, books and texts
    by calling the MCP tools over loopback HTTP on the same server — and
    never falls back."""
    calls: list[str] = []
    original = McpSchedulingTools._call

    def spy(self, tool, arguments, headers):
        calls.append(tool)
        return original(self, tool, arguments, headers)

    def no_fallback(self, operation, error):
        raise AssertionError(f"fell back to local tools on {operation}: {error!r}")

    monkeypatch.setattr(McpSchedulingTools, "_call", spy)
    monkeypatch.setattr(McpSchedulingTools, "_fallback", no_fallback)
    settings = get_settings().model_copy(
        update={"booking_tools_transport": "mcp", "mcp_server_url": mcp_url}
    )
    app.dependency_overrides[get_settings] = lambda: settings
    phone = "+15557770123"
    get_consent_gate(get_settings()).grant(phone, "informational", "2026-12-14T00:00:00Z")
    demo_directory().add(
        DEMO_PRACTICE,
        "85060200",
        patient_id="pat-mcp-dialog",
    )
    base = mcp_url.removesuffix("/mcp/")
    try:
        responses = []
        for text in (
            "I'd like to book a filling",
            "85060200",
            "the first one",
            "yes, please",
        ):
            payload = {
                "practice_id": DEMO_PRACTICE,
                **said(text),
                "call_id": "mcp-dialog-1",
                "caller_phone_number": phone,
            }
            response = httpx.post(f"{base}/agents/turn", json=payload, timeout=30)
            assert response.status_code == 200, response.text
            responses.append(response.json())
    finally:
        app.dependency_overrides.pop(get_settings, None)

    assert [r["booking_step"] for r in responses] == [
        "ask_code",
        "offer",
        "confirm",
        "booked",
    ]
    assert responses[-1]["booking_confirmation_id"] and responses[-1]["sms_sent"] is True
    assert calls == ["find_open_slots", "book_appointment", "send_appointment_confirmation_sms"]


def test_a_slot_that_is_no_longer_open_comes_back_as_taken(mcp_url):
    """Booking a time that is gone reports it as taken."""
    tools = McpSchedulingTools(mcp_url, _local_tools())
    tz = ZoneInfo("America/Los_Angeles")
    invented = Slot(start=datetime(2026, 12, 25, 3, tzinfo=tz), provider="dentist")
    result = tools.book(
        practice_id="mcp-practice", patient_id="pat-mcp-2", reason="checkup", slot=invented
    )
    assert result.status == "slot_taken" and result.confirmation is None


def test_an_unreachable_mcp_server_falls_back_to_local_tools_and_is_recorded(caplog):
    """If MCP is unreachable, local tools are used and it is
    recorded."""
    tools = McpSchedulingTools("http://127.0.0.1:9/mcp/", _local_tools(), timeout_seconds=2)
    with caplog.at_level(logging.WARNING):
        slots = tools.find_open_slots("mcp-practice", "consultation", 2, set())
    assert len(slots) == 2
    fallbacks = [
        r for r in caplog.records if getattr(r, "fields", {}).get("event") == "model_fallback"
    ]
    assert fallbacks and fallbacks[0].fields["component"] == "scheduling_tools"
    assert (
        fallbacks[0].fields["from_model"] == "mcp" and fallbacks[0].fields["to_model"] == "local"
    )


def test_the_transport_is_local_unless_configured():
    """Tools run locally unless MCP is configured."""
    settings = get_settings()
    assert get_scheduling_tools(settings, _local_tools()).transport == "local"
    mcp = settings.model_copy(update={"booking_tools_transport": "mcp"})
    assert get_scheduling_tools(mcp, _local_tools()).transport == "mcp"
