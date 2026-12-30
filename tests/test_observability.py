"""Phase 9 (observability) tests: metrics sink, structured logging, and
that the full /agents/turn pipeline actually reports to the right
metrics for each kind of turn."""

import json
import logging

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.observability.logging_context import (
    StructuredJsonFormatter,
    new_request_id,
    set_request_id,
)
from src.observability.metrics import FakeMetricsSink, get_metrics_sink

client = TestClient(app)


def test_get_metrics_sink_defaults_to_fake_even_with_gcp_configured(monkeypatch):
    """Configuring GCP is not enough to send paid metrics."""
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-project")
    monkeypatch.delenv("ENABLE_CLOUD_MONITORING_METRICS", raising=False)
    get_settings.cache_clear()

    sink = get_metrics_sink(get_settings())
    assert isinstance(sink, FakeMetricsSink)

    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()


def test_get_metrics_sink_requires_explicit_opt_in_flag(monkeypatch):
    """Cloud Monitoring is used only when its own flag is on."""
    # Only gcp_project_id, without the explicit flag -> still Fake.
    monkeypatch.setenv("GCP_PROJECT_ID", "demo-project")
    monkeypatch.setenv("ENABLE_CLOUD_MONITORING_METRICS", "false")
    get_settings.cache_clear()

    sink = get_metrics_sink(get_settings())
    assert isinstance(sink, FakeMetricsSink)

    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("ENABLE_CLOUD_MONITORING_METRICS", raising=False)
    get_settings.cache_clear()


def test_fake_metrics_sink_records_each_counter():
    """The in-memory metrics sink records every counter."""
    sink = FakeMetricsSink()
    sink.record_turn(route="faq", latency_ms=12.3, backend="LangGraph", channel="voice")
    sink.record_emergency_escalation()
    sink.record_model_fallback(from_model="gemini-3.8-flash", to_model="gemini-3.5-flash-lite")
    sink.record_consent_blocked()
    sink.record_post_guard_violation("clinical_advice")

    assert len(sink.turns) == 1
    assert sink.emergency_escalations == 1
    assert len(sink.model_fallbacks) == 1
    assert sink.consent_blocked_count == 1
    assert sink.post_guard_violations == ["clinical_advice"]


def test_structured_json_formatter_produces_valid_json_with_request_id():
    """Log lines are valid JSON and include the request id."""
    set_request_id("abc123")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello world",
        args=(),
        exc_info=None,
    )
    line = StructuredJsonFormatter().format(record)
    parsed = json.loads(line)

    assert parsed["severity"] == "INFO"
    assert parsed["message"] == "hello world"
    assert parsed["request_id"] == "abc123"


def test_new_request_id_is_short_and_unique():
    """Request ids are short and do not repeat."""
    a, b = new_request_id(), new_request_id()
    assert a != b
    assert len(a) == 16


def test_turn_endpoint_returns_request_id_header():
    """The turn endpoint returns the request id in a header."""
    response = client.post(
        "/agents/turn",
        json={"practice_id": "demo-practice", "caller_text": "what are your hours?"},
    )
    assert response.status_code == 200
    assert "x-request-id" in response.headers


def test_emergency_turn_increments_emergency_metric():
    """An emergency turn adds one to the emergency counter."""
    client.post(
        "/agents/turn",
        json={
            "practice_id": "demo-practice",
            "caller_text": "I have severe pain and swelling in my jaw",
        },
    )
    debug = client.get("/metrics/debug").json()
    assert debug["emergency_escalations"] >= 1


def test_metrics_debug_endpoint_shape():
    """The debug endpoint reports the metrics backend and the turns."""
    response = client.get("/metrics/debug")
    assert response.status_code == 200
    body = response.json()
    assert "backend" in body
    assert "turns" in body
