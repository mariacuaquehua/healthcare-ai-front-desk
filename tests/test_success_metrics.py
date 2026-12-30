"""The PRD's success metrics (docs/SUCCESS_METRICS.md), from logs."""

import json
import logging

from fastapi.testclient import TestClient

from scripts.success_metrics import compute, load_entries, main, render
from src.app import main as app_main
from tests.booking_helpers import book_through_dialog


def _turn(ref, route, latency=500.0, spent=0.01, sources=1):
    return {
        "event": "turn_telemetry",
        "call_ref": ref,
        "route": route,
        "latency_ms": latency,
        "call_spent_usd": spent,
        "sources_count": sources,
        "unpriced_models": [],
    }


def _milestone(ref, milestone):
    return {"event": "call_booking_milestone", "call_ref": ref, "milestone": milestone}


def test_metrics_per_call():
    """Success metrics are computed per call, not per turn."""
    entries = [
        # c1: FAQ answered from content -> contained
        _turn("c1", "faq", latency=400, spent=0.01),
        _turn("c1", "faq", latency=600, spent=0.02),
        # c2: two tries, then booked -> contained, one completed booking
        # call
        _turn("c2", "booking", latency=2000, spent=0.03),
        _milestone("c2", "attempted"),
        _turn("c2", "booking", latency=2500, spent=0.05),
        _milestone("c2", "completed"),
        # c3: tried to book, never completed -> not contained
        _turn("c3", "booking", latency=1800, spent=0.02),
        _milestone("c3", "attempted"),
        # c4: emergency -> not contained
        _turn("c4", "emergency", latency=300, spent=0.0),
        # c5: FAQ with no approved answer -> handed to a human
        _turn("c5", "faq", latency=450, spent=0.01, sources=0),
    ]
    m = compute(entries)
    assert (m.calls, m.turns, m.booking_calls) == (5, 7, 2)
    assert m.containment == 2 / 5
    assert m.booking_completion == 1 / 2
    assert m.emergency_share == 1 / 5
    assert m.latency_p50_ms == 600 and m.latency_p95_ms == 2500
    total = 0.02 + 0.05 + 0.02 + 0.0 + 0.01  # largest running total per call
    assert abs(m.cost_per_call_usd - total / 5) < 1e-9
    assert abs(m.cost_per_booked_call_usd - total / 1) < 1e-9


def test_no_data_is_reported_as_no_data():
    """Without data the report says so instead of showing zeros."""
    m = compute([])
    assert m.calls == 0 and m.containment is None and m.latency_p95_ms is None
    assert "n/a (no data)" in render(m)


def test_reads_gcloud_json_and_json_lines(tmp_path):
    """Both the gcloud export and local JSON lines can be read."""
    entries = [_turn("c1", "faq"), _milestone("c1", "attempted"), {"event": "something_else"}]
    gcloud = tmp_path / "gcloud.json"
    gcloud.write_text(json.dumps([{"jsonPayload": e, "severity": "INFO"} for e in entries]))
    lines = tmp_path / "local.jsonl"
    lines.write_text("\n".join(json.dumps(e) for e in entries))
    assert compute(load_entries(gcloud)) == compute(load_entries(lines))


def test_render_flags_misses_and_unpriced(capsys, tmp_path):
    """The report warns of missed targets, no prices and few calls."""
    slow = dict(_turn("c1", "booking", latency=3000), unpriced_models=["gemini-x"])
    path = tmp_path / "logs.jsonl"
    path.write_text(json.dumps(slow))
    assert main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "MISSES" in out and "UNDER-reported" in out and "too few" in out


def test_app_telemetry_feeds_the_script(caplog):
    """End to end: the fields the script reads are the ones the app
    logs."""
    client = TestClient(app_main.app)
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk"):
        book_through_dialog(client, call_id="CA-metrics-e2e", phone="+15550707070")
    entries = [r.fields for r in caplog.records if hasattr(r, "fields")]
    m = compute(entries)
    assert m.calls == 1 and m.booking_calls == 1 and m.booking_completion == 1.0
    assert m.containment == 1.0
    assert all("sources_count" in e for e in entries if e.get("event") == "turn_telemetry")
