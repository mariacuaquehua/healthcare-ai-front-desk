"""INC-4 gap closure: per-turn cost estimate, the turn_telemetry log
line, and app-level rate limiting on /agents/turn."""

import contextvars
import json
import logging
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.app.rate_limit import TokenBucketLimiter, TurnRateLimiter
from src.observability.cost import (
    estimate_tokens,
    price_turn,
    record_model_usage,
    record_usage_from_response,
    start_turn_usage,
)
from src.observability.logging_context import StructuredJsonFormatter

client = TestClient(app)


# --- cost -------------------------------------------------------------


def test_usage_metadata_is_preferred_over_estimate():
    """Token counts reported by the model win over the estimate."""
    usage = start_turn_usage()
    response = SimpleNamespace(
        usage_metadata=SimpleNamespace(prompt_token_count=1000, candidates_token_count=200),
        text="x",
    )
    record_usage_from_response("model-a", response, prompt_text="ignored")
    [call] = usage.calls
    assert (call.input_tokens, call.output_tokens, call.estimated) == (1000, 200, False)


def test_missing_usage_metadata_falls_back_to_char_estimate():
    """Without reported counts, tokens are estimated from the text."""
    usage = start_turn_usage()
    record_usage_from_response("model-a", SimpleNamespace(text="a" * 40), prompt_text="b" * 400)
    [call] = usage.calls
    assert (call.input_tokens, call.output_tokens, call.estimated) == (100, 10, True)


def test_recording_outside_a_turn_is_a_no_op():
    """Recording usage outside a turn does nothing."""
    # A fresh context var default is None; record_model_usage must not
    # raise.
    ctx = contextvars.Context()
    ctx.run(record_model_usage, "model-a", input_tokens=1, output_tokens=1)


def test_price_turn_sums_calls_and_flags_unpriced_models():
    """A turn's cost adds its calls and names models without a price."""
    usage = start_turn_usage()
    record_model_usage("priced", input_tokens=1_000_000, output_tokens=500_000)
    record_model_usage("unpriced", input_tokens=10, output_tokens=0, estimated=True)
    cost = price_turn(usage, {"priced": [0.5, 2.0]})
    assert cost.est_cost_usd == 1.5  # 1M * 0.5/M + 0.5M * 2.0/M
    assert cost.model_calls == 2
    assert cost.estimated is True
    assert cost.unpriced_models == ["unpriced"]


def test_estimate_tokens_edge_cases():
    """Empty or missing text is 0 tokens; a short text is at least 1."""
    assert estimate_tokens("") == 0
    assert estimate_tokens(None) == 0
    assert estimate_tokens("abc") == 1


def test_price_map_parses_from_terraform_jsonencode(monkeypatch):
    """The price map loads from the JSON that Terraform produces."""
    # infra/modules/gcp/cloud_run.tf passes
    # jsonencode(var.model_prices_usd_per_mtok).
    monkeypatch.setenv("MODEL_PRICES_USD_PER_MTOK", '{"gemini-3.8-flash":[0.3,2.5]}')
    get_settings.cache_clear()
    assert get_settings().model_prices_usd_per_mtok == {"gemini-3.8-flash": [0.3, 2.5]}
    monkeypatch.setenv("MODEL_PRICES_USD_PER_MTOK", "{}")  # the Terraform default
    get_settings.cache_clear()
    assert get_settings().model_prices_usd_per_mtok == {}
    monkeypatch.delenv("MODEL_PRICES_USD_PER_MTOK")
    get_settings.cache_clear()


# --- structured log ---------------------------------------------------


def test_formatter_merges_fields_without_overwriting_reserved_keys():
    """Extra log fields are merged but never replace the standard
    ones."""
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "turn_telemetry", (), None)
    record.fields = {"event": "turn_telemetry", "latency_ms": 12.5, "severity": "HACKED"}
    parsed = json.loads(StructuredJsonFormatter().format(record))
    assert parsed["event"] == "turn_telemetry"
    assert parsed["latency_ms"] == 12.5
    assert parsed["severity"] == "INFO"


def test_turn_emits_turn_telemetry_log_line(caplog):
    """Every turn writes a turn_telemetry log line."""
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk"):
        response = client.post(
            "/agents/turn",
            json={"practice_id": "demo-practice", "caller_text": "what are your hours?"},
        )
    assert response.status_code == 200
    lines = [
        r for r in caplog.records if getattr(r, "fields", {}).get("event") == "turn_telemetry"
    ]
    assert len(lines) == 1
    fields = lines[0].fields
    for key in ("latency_ms", "est_cost_usd", "route", "input_tokens", "unpriced_models"):
        assert key in fields
    # Fake backends make no model calls: cost is genuinely zero.
    assert fields["est_cost_usd"] == 0.0
    # Minimum necessary: no caller text or phone number in telemetry.
    assert "caller_text" not in fields and "caller_phone_number" not in fields


def test_fake_metrics_sink_records_cost():
    """The in-memory metrics sink records the cost."""
    client.post(
        "/agents/turn",
        json={"practice_id": "demo-practice", "caller_text": "what are your hours?"},
    )
    last_turn = client.get("/metrics/debug").json()["turns"][-1]
    assert "est_cost_usd" in last_turn


# --- rate limiting ----------------------------------------------------


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_token_bucket_blocks_after_burst_and_refills():
    """The rate limit blocks after a burst and recovers with time."""
    clock = _Clock()
    limiter = TokenBucketLimiter(per_minute=2, clock=clock)
    assert limiter.try_acquire("k")[0]
    assert limiter.try_acquire("k")[0]
    allowed, retry_after = limiter.try_acquire("k")
    assert not allowed and retry_after > 0
    clock.now += 30  # 2/min -> one token back after 30s
    assert limiter.try_acquire("k")[0]


def test_zero_limit_means_disabled():
    """A limit of zero turns that limit off."""
    limiter = TokenBucketLimiter(per_minute=0)
    assert all(limiter.try_acquire("k")[0] for _ in range(100))


def test_global_bucket_caps_rotating_ips_and_phones():
    """Changing IP and phone on each request still hits the global
    cap."""
    limiter = TurnRateLimiter(per_phone=100, per_ip=100, global_per_minute=3, clock=_Clock())
    results = [
        limiter.check(client_ip=f"10.0.0.{i}", phone_number=f"+1555000{i}") for i in range(5)
    ]
    assert [r[0] for r in results] == [True, True, True, False, False]
    assert results[3][1] == "global"


def test_turn_endpoint_returns_429_with_retry_after(monkeypatch):
    """Over the limit, the endpoint answers 429 with Retry-After."""
    monkeypatch.setenv("RATE_LIMIT_PER_PHONE_PER_MINUTE", "2")
    get_settings.cache_clear()
    try:
        payload = {
            "practice_id": "demo-practice",
            "caller_text": "what are your hours?",
            "caller_phone_number": "+15550001234",
        }
        codes = [client.post("/agents/turn", json=payload).status_code for _ in range(3)]
        assert codes == [200, 200, 429]
        blocked = client.post("/agents/turn", json=payload)
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1
        # A different caller is not affected by the first caller's
        # limit.
        other = dict(payload, caller_phone_number="+15550009999")
        assert client.post("/agents/turn", json=other).status_code == 200
    finally:
        monkeypatch.delenv("RATE_LIMIT_PER_PHONE_PER_MINUTE", raising=False)
        get_settings.cache_clear()
