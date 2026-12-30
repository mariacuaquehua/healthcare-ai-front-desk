"""
Success metrics vs. the production baseline (PRD "Success Metrics"),
computed from the app's own logs. Definitions and limits:
docs/SUCCESS_METRICS.md.

Input: the JSON that `gcloud logging read --format=json` writes (a list
of log entries, fields under jsonPayload), or local JSON log lines (one
object per line, fields at the top level). Only `turn_telemetry` and
`call_booking_milestone` entries are used; everything else is ignored.

    gcloud logging read \\
        'jsonPayload.event=("turn_telemetry"
          OR "call_booking_milestone")' \\
        --freshness=7d --format=json > logs.json
    python -m scripts.success_metrics logs.json

Reads no phone numbers or caller text: calls are grouped by `call_ref`,
the hashed call reference the app already logs.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

# PRD "Success Metrics — Baseline to Match or Beat".
BASELINE = {
    "containment": 0.71,
    "booking_completion": 0.78,
    "emergency_share": 0.026,  # of AFTER-HOURS calls in the PRD (see docs)
    "latency_p50_ms": 740.0,
    "latency_p95_ms": 1450.0,
    "cost_per_call_usd": 0.26,
    "cost_per_booked_call_usd": 0.95,
}
QUALITY_BAR = {"latency_p50_ms": 800.0, "latency_p95_ms": 1500.0}

_HUMAN_ROUTES = {"emergency", "handoff"}


@dataclass
class _Call:
    routes: set[str] = field(default_factory=set)
    faq_without_answer: bool = False
    booking_attempted: bool = False
    booking_completed: bool = False
    spent_usd: float = 0.0


@dataclass
class SuccessMetrics:
    """Business metrics computed from turn telemetry."""

    calls: int
    turns: int
    containment: float | None
    booking_calls: int
    booking_completion: float | None
    emergency_share: float | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    cost_per_call_usd: float | None
    cost_per_booked_call_usd: float | None
    unpriced_turns: int


def load_entries(path: Path) -> list[dict]:
    """Payloads from either a gcloud JSON array or JSON lines."""
    text = path.read_text()
    stripped = text.lstrip()
    if stripped.startswith("["):
        raw = json.loads(stripped)
    else:
        raw = [json.loads(line) for line in text.splitlines() if line.strip()]
    return [entry.get("jsonPayload", entry) for entry in raw if isinstance(entry, dict)]


def _percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for no data."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def compute(entries: list[dict]) -> SuccessMetrics:
    """Compute the metrics from exported log entries."""
    calls: dict[str, _Call] = {}
    latencies: list[float] = []
    turns = 0
    unpriced_turns = 0

    for payload in entries:
        event = payload.get("event")
        ref = payload.get("call_ref")
        if event == "turn_telemetry":
            turns += 1
            if payload.get("latency_ms") is not None:
                latencies.append(float(payload["latency_ms"]))
            if payload.get("unpriced_models"):
                unpriced_turns += 1
            if not ref:
                continue  # turns logged before call sessions existed (ADR-036)
            call = calls.setdefault(ref, _Call())
            route = payload.get("route")
            call.routes.add(route)
            if route == "faq" and payload.get("sources_count") == 0:
                call.faq_without_answer = True
            # Running total: the call's spend is its largest value.
            call.spent_usd = max(call.spent_usd, float(payload.get("call_spent_usd") or 0.0))
        elif event == "call_booking_milestone" and ref:
            call = calls.setdefault(ref, _Call())
            if payload.get("milestone") == "attempted":
                call.booking_attempted = True
            elif payload.get("milestone") == "completed":
                call.booking_completed = True

    n_calls = len(calls)
    contained = sum(
        1
        for c in calls.values()
        if not (c.routes & _HUMAN_ROUTES)
        and not c.faq_without_answer
        and not (c.booking_attempted and not c.booking_completed)
    )
    booking_calls = [c for c in calls.values() if c.booking_attempted]
    booked = sum(1 for c in booking_calls if c.booking_completed)
    total_spend = sum(c.spent_usd for c in calls.values())

    return SuccessMetrics(
        calls=n_calls,
        turns=turns,
        containment=_ratio(contained, n_calls),
        booking_calls=len(booking_calls),
        booking_completion=_ratio(booked, len(booking_calls)),
        emergency_share=_ratio(sum(1 for c in calls.values() if "emergency" in c.routes), n_calls),
        latency_p50_ms=_percentile(latencies, 50),
        latency_p95_ms=_percentile(latencies, 95),
        cost_per_call_usd=_ratio(total_spend, n_calls),
        cost_per_booked_call_usd=_ratio(total_spend, booked),
        unpriced_turns=unpriced_turns,
    )


def _fmt(value: float | None, kind: str) -> str:
    if value is None:
        return "n/a (no data)"
    if kind == "pct":
        return f"{value:.1%}"
    if kind == "ms":
        return f"{value:,.0f} ms"
    return f"${value:.4f}"


def render(m: SuccessMetrics) -> str:
    """Format the metrics as text."""
    rows = [
        ("Containment (proxy)", m.containment, "pct", BASELINE["containment"], "higher"),
        (
            "Booking completion (per call)",
            m.booking_completion,
            "pct",
            BASELINE["booking_completion"],
            "higher",
        ),
        ("Emergency share of calls", m.emergency_share, "pct", BASELINE["emergency_share"], None),
        ("Latency p50", m.latency_p50_ms, "ms", QUALITY_BAR["latency_p50_ms"], "lower"),
        ("Latency p95", m.latency_p95_ms, "ms", QUALITY_BAR["latency_p95_ms"], "lower"),
        ("Cost per call", m.cost_per_call_usd, "usd", BASELINE["cost_per_call_usd"], "lower"),
        (
            "Cost per booked call",
            m.cost_per_booked_call_usd,
            "usd",
            BASELINE["cost_per_booked_call_usd"],
            "lower",
        ),
    ]
    lines = [
        f"Calls: {m.calls} · turns: {m.turns} · calls that tried to book: {m.booking_calls}",
        "",
        f"{'Metric':<32}{'Measured':>16}{'Target':>16}  Status",
    ]
    for name, value, kind, target, better in rows:
        if value is None or better is None:
            status = "—"
        elif (better == "higher" and value >= target) or (better == "lower" and value <= target):
            status = "meets"
        else:
            status = "MISSES"
        lines.append(f"{name:<32}{_fmt(value, kind):>16}{_fmt(target, kind):>16}  {status}")
    lines.append("")
    lines.append(
        "Latency targets are the Quality Bar (< 800 / < 1,500 ms); the rest are "
        "the reference production baseline."
    )
    if m.unpriced_turns:
        lines.append(
            f"WARNING: {m.unpriced_turns} turns used models with no configured "
            f"price — cost is UNDER-reported."
        )
    if m.calls and m.calls < 30:
        lines.append(f"Note: {m.calls} calls is too few for these ratios to mean much.")
    lines.append(
        "Not measurable here: answer rate, wrong-booking rate (see docs/SUCCESS_METRICS.md)."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Read the exported logs and print the metrics."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "logs", type=Path, help="gcloud logging read --format=json output, or JSON lines"
    )
    args = parser.parse_args(argv)
    print(render(compute(load_entries(args.logs))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
