"""ADR-033 / ADR-038: the FastMCP tools, exercised over the REAL MCP
protocol (Streamable HTTP) against the app as it is served — uvicorn on a
free port, the server mounted at /mcp/ — with the FastMCP client and with
ADK's McpToolset. Booking requires an identified patient (x-patient-id) and
a slot that find_open_slots returned."""

import asyncio
import socket
import threading
import time

import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from src.app.main import app
from src.booking.consent import get_consent_gate
from src.app.config import get_settings
from src.mcp_server.server import CALLER_PHONE_HEADER, PATIENT_HEADER, PRACTICE_HEADER


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="module")
def mcp_url():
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
_TOOLS = ["book_appointment", "escalate_to_human", "find_open_slots", "send_appointment_confirmation_sms"]


def _first_open_slot(url: str, reason: str = "cleaning") -> str:
    return _call(url, "find_open_slots", {"appointment_reason": reason}, _CALLER)["slots"][0]["slot_id"]


def test_tools_are_listed_over_the_protocol(mcp_url):
    assert sorted(_call(mcp_url, "__list__", {})) == _TOOLS


def test_find_open_slots_lists_bookable_times(mcp_url):
    result = _call(mcp_url, "find_open_slots", {"appointment_reason": "cleaning"}, _CALLER)
    assert result["status"] == "ok" and 1 <= len(result["slots"]) <= 4
    assert all(slot["provider"] == "hygienist" for slot in result["slots"])


def test_booking_over_mcp_is_idempotent_per_patient_and_reason(mcp_url):
    slot_id = _first_open_slot(mcp_url)
    first = _call(mcp_url, "book_appointment", {"appointment_reason": "cleaning", "slot_id": slot_id}, _PATIENT)
    assert first["status"] == "booked" and first["start"]
    # A retry (even naming another open time) returns the same booking.
    other = _first_open_slot(mcp_url)
    second = _call(mcp_url, "book_appointment", {"appointment_reason": "cleaning", "slot_id": other}, _PATIENT)
    assert second["status"] == "already_booked"
    assert second["confirmation_id"] == first["confirmation_id"]


def test_tool_never_books_without_an_identified_patient_or_an_open_slot(mcp_url):
    slot_id = _first_open_slot(mcp_url, "checkup")
    args = {"appointment_reason": "checkup", "slot_id": slot_id}
    assert _call(mcp_url, "book_appointment", args)["status"] == "missing_call_context"
    assert _call(mcp_url, "book_appointment", args, _CALLER)["status"] == "patient_not_identified"
    invented = {"appointment_reason": "checkup", "slot_id": "dentist|2026-12-25T03:00:00-08:00"}
    assert _call(mcp_url, "book_appointment", invented, _PATIENT)["status"] == "slot_not_open"


def test_unknown_reason_is_rejected_by_the_schema(mcp_url):
    with pytest.raises(Exception):
        _call(mcp_url, "book_appointment", {"appointment_reason": "book everyone", "slot_id": "x"}, _PATIENT)


def test_sms_tool_enforces_consent_inside_the_tool(mcp_url):
    blocked = _call(mcp_url, "send_appointment_confirmation_sms", {"confirmation_id": "c-1"}, _CALLER)
    assert blocked == {"sent": False, "reason": "no_consent_on_file"}

    get_consent_gate(get_settings()).grant(_CALLER[CALLER_PHONE_HEADER], "informational", "2026-12-14T00:00:00Z")
    sent = _call(mcp_url, "send_appointment_confirmation_sms", {"confirmation_id": "c-1"}, _CALLER)
    assert sent["sent"] is True
    assert sent["delivery"] == "simulated"
    # The response never echoes the phone number back.
    assert "+15557770000" not in str(sent)


def test_escalation_tool(mcp_url):
    assert _call(mcp_url, "escalate_to_human", {"reason": "booking unavailable"}, _CALLER)["escalated"] is True


def test_adk_mcp_toolset_discovers_the_tools(mcp_url):
    """An ADK agent can still use the tools over MCP (the client ADR-033
    built): McpToolset connects to the FastMCP server and sees them all."""
    from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

    async def run():
        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=mcp_url, headers=_PATIENT, timeout=5.0),
            tool_filter=_TOOLS,
        )
        try:
            return sorted(tool.name for tool in await toolset.get_tools())
        finally:
            await toolset.close()

    assert asyncio.run(run()) == _TOOLS
