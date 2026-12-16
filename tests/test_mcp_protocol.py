"""ADR-033: the FastMCP tools, exercised over the REAL MCP protocol
(Streamable HTTP) against the app as it is served — uvicorn on a free port,
the server mounted at /mcp/ — with the FastMCP client. This is the same path
the ADK booking agent uses, minus the model."""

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
from src.mcp_server.server import CALLER_PHONE_HEADER, PRACTICE_HEADER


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


def test_tools_are_listed_over_the_protocol(mcp_url):
    assert set(_call(mcp_url, "__list__", {})) == {
        "book_appointment",
        "send_appointment_confirmation_sms",
        "escalate_to_human",
    }


def test_booking_over_mcp_is_idempotent_per_patient_and_reason(mcp_url):
    first = _call(mcp_url, "book_appointment", {"appointment_reason": "cleaning"}, _CALLER)
    second = _call(mcp_url, "book_appointment", {"appointment_reason": "cleaning"}, _CALLER)
    assert first["status"] == "booked"
    assert second["status"] == "already_booked"
    assert second["confirmation_id"] == first["confirmation_id"]


def test_tool_never_books_without_call_context(mcp_url):
    assert _call(mcp_url, "book_appointment", {"appointment_reason": "cleaning"})["status"] == "missing_call_context"
    no_phone = {PRACTICE_HEADER: "mcp-practice"}
    assert _call(mcp_url, "book_appointment", {"appointment_reason": "checkup"}, no_phone)["status"] == "need_callback"


def test_unknown_reason_is_rejected_by_the_schema(mcp_url):
    with pytest.raises(Exception):
        _call(mcp_url, "book_appointment", {"appointment_reason": "book everyone"}, _CALLER)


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
    """The ADK side of ADR-033, without a model: the same McpToolset config
    the booking agent uses connects to the FastMCP server and sees exactly
    the filtered tools."""
    from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

    async def run():
        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(url=mcp_url, headers=_CALLER, timeout=5.0),
            tool_filter=["book_appointment", "send_appointment_confirmation_sms", "escalate_to_human"],
        )
        try:
            return sorted(tool.name for tool in await toolset.get_tools())
        finally:
            await toolset.close()

    assert asyncio.run(run()) == ["book_appointment", "escalate_to_human", "send_appointment_confirmation_sms"]


# --- the ADK booking agent's fallback chain (no model needed) -------------------------


def _adk_orchestrator(run_agent):
    from src.agents.scheduler_agent import ADKSchedulerOrchestrator
    from src.booking.consent import InMemoryConsentGate
    from src.booking.idempotency import InMemoryIdempotencyLedger
    from src.booking.scheduling import FakeBookingWriter, LedgeredBookingWriter

    orchestrator = ADKSchedulerOrchestrator.__new__(ADKSchedulerOrchestrator)  # no genai/ADK clients
    orchestrator._models = ["primary", "backup"]
    orchestrator._mcp_server_url = "http://unused/mcp/"
    orchestrator._booking_writer = LedgeredBookingWriter(FakeBookingWriter(), InMemoryIdempotencyLedger())
    orchestrator._consent_gate = InMemoryConsentGate()
    orchestrator._run_booking_agent_async = run_agent
    return orchestrator


def test_agent_answer_is_built_from_tool_results():
    async def agent_books(model_name, practice_id, phone, text):
        return {"status": "booked", "reason": "cleaning", "confirmation_id": "conf-777"}, True

    text, confirmation_id, sms_sent, path = _adk_orchestrator(agent_books)._book_with_agent("p1", "+15550001", "a cleaning")
    assert confirmation_id == "conf-777" and sms_sent is True and path == "mcp_agent"
    assert "confirmation conf-777" in text and "you won't receive one" in text


def test_agent_failure_falls_back_to_deterministic_booking():
    from src.observability.fallbacks import DETERMINISTIC, start_turn_fallbacks

    events = start_turn_fallbacks()

    async def agent_down(model_name, practice_id, phone, text):
        raise RuntimeError(f"{model_name} unavailable")

    text, confirmation_id, _, path = _adk_orchestrator(agent_down)._book_with_agent("p1", "+15550001", "I need a cleaning")
    assert confirmation_id is not None and "booked" in text
    assert path == "deterministic"  # telemetry reports who really booked
    assert [(e.component, e.to_model) for e in events] == [("booking_agent", "backup"), ("booking_agent", DETERMINISTIC)]


def test_agent_that_skips_the_booking_tool_counts_as_failure():
    async def agent_rambles(model_name, practice_id, phone, text):
        return {"status": "missing_call_context"}, False

    text, confirmation_id, _, _ = _adk_orchestrator(agent_rambles)._book_with_agent("p1", "+15550001", "a checkup")
    # Fell through to the deterministic path, which booked under the same rules.
    assert confirmation_id is not None
