"""
Phase 9 — Observability: custom metrics.

Same pattern as the rest of the project (Protocol + Fake + Real +
factory), with one deliberate difference from the other modules: the
activation gate is NOT is_configured_for_gcp but an explicit, separate
boolean (Settings.enable_cloud_monitoring_metrics, default False) — see
the comment in src/app/config.py and ADR-016 in the blueprint. While
that boolean is False, EVERY turn uses FakeMetricsSink no matter how
configured the rest of GCP is.

The chosen metrics are anchored to the incidents of the reference case,
not to generic observability "best practices":

- INC-4 (per-turn telemetry/cost, not daily): latency AND a cost
  estimate are recorded on EVERY individual turn — a daily aggregate
  would have hidden exactly the kind of spike that caused the incident.
- INC-2 (emergency escalation must always win): an escalation counter,
  so an alert can fire if it drops to zero during a period with traffic
  (a sign that the Guard Router stopped classifying emergencies).
- INC-3 (version pinning + warm fallback): a fallback-activation
  counter, to detect a silent model change that triggers fallbacks more
  often than expected.
- INC-5 (consent gate for outbound SMS): a counter of SMS attempts
  blocked for lack of consent — a high rate points to an upstream
  consent-capture problem, not a bug here.
- Post-Guard violations (Phase 7): a counter per violation type.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Protocol

from src.google_sdk import monitoring_v3


class MetricsSink(Protocol):
    """Output port for operational metrics. Every method is
    fire-and-forget: it must never raise an exception that takes down a
    real turn — see the error handling in CloudMonitoringMetricsSink."""

    def record_turn(
        self,
        *,
        route: str,
        latency_ms: float,
        backend: str,
        channel: str,
        est_cost_usd: float = 0.0,
    ) -> None:
        """Record one turn."""
        ...

    def record_emergency_escalation(self) -> None:
        """Count an escalated emergency."""
        ...

    def record_model_fallback(self, *, from_model: str, to_model: str) -> None:
        """Count a switch to a fallback model."""
        ...

    def record_consent_blocked(self) -> None:
        """Count a text blocked for lack of consent."""
        ...

    def record_post_guard_violation(self, violation_type: str) -> None:
        """Count a Post-Guard violation."""
        ...


@dataclass
class FakeMetricsSink:
    """In-memory backend, no network, no cost. It is the project default
    until Settings.enable_cloud_monitoring_metrics is explicitly turned
    on. Also useful in tests: every counter can be inspected directly,
    without mocking an external API."""

    turns: list[dict] = field(default_factory=list)
    emergency_escalations: int = 0
    model_fallbacks: list[dict] = field(default_factory=list)
    consent_blocked_count: int = 0
    post_guard_violations: list[str] = field(default_factory=list)

    def record_turn(
        self,
        *,
        route: str,
        latency_ms: float,
        backend: str,
        channel: str,
        est_cost_usd: float = 0.0,
    ) -> None:
        """Keep one turn in memory."""
        self.turns.append({
            "route": route,
            "latency_ms": latency_ms,
            "backend": backend,
            "channel": channel,
            "est_cost_usd": est_cost_usd,
        })

    def record_emergency_escalation(self) -> None:
        """Count it in memory."""
        self.emergency_escalations += 1

    def record_model_fallback(self, *, from_model: str, to_model: str) -> None:
        """Keep it in memory."""
        self.model_fallbacks.append({"from_model": from_model, "to_model": to_model})

    def record_consent_blocked(self) -> None:
        """Count it in memory."""
        self.consent_blocked_count += 1

    def record_post_guard_violation(self, violation_type: str) -> None:
        """Keep it in memory."""
        self.post_guard_violations.append(violation_type)


class CloudMonitoringMetricsSink:
    """
    Real backend. NOT instantiated unless
    Settings.enable_cloud_monitoring_metrics is explicitly True — having
    gcp_project_id configured is never enough (see ADR-016).

    API confirmed by research (docs.cloud.google.com/monitoring,
    December 2026): one client.create_time_series() per point, against a
    metric type under the custom.googleapis.com/ namespace. There is no
    convenient batch write for this volume (tens of turns/day in a
    portfolio demo), so every call is synchronous and best-effort: if it
    fails, it is logged and the turn continues — a lost metric must
    never take down a real patient call.
    """

    def __init__(self, project_id: str):
        self._monitoring_v3 = monitoring_v3
        self._client = monitoring_v3.MetricServiceClient()
        self._project_name = f"projects/{project_id}"

    def _write_point(self, metric_type: str, value: float, labels: dict[str, str]) -> None:
        try:
            series = self._monitoring_v3.TimeSeries()
            series.metric.type = f"custom.googleapis.com/healthcare_front_desk/{metric_type}"
            for key, val in labels.items():
                series.metric.labels[key] = val
            series.resource.type = "global"
            series.resource.labels["project_id"] = self._project_name.split("/")[-1]
            now = time.time()
            interval = self._monitoring_v3.TimeInterval({
                "end_time": {"seconds": int(now), "nanos": int((now - int(now)) * 10**9)}
            })
            point = self._monitoring_v3.Point({
                "interval": interval,
                "value": {"double_value": value},
            })
            series.points = [point]
            self._client.create_time_series(name=self._project_name, time_series=[series])
        except Exception:
            logging.getLogger("healthcare_ai_front_desk").warning(
                "Could not write metric %s to Cloud Monitoring (continuing "
                "without blocking the turn)",
                metric_type,
                exc_info=True,
            )

    def record_turn(
        self,
        *,
        route: str,
        latency_ms: float,
        backend: str,
        channel: str,
        est_cost_usd: float = 0.0,
    ) -> None:
        """Send one turn to Cloud Monitoring."""
        labels = {"route": route, "backend": backend, "channel": channel}
        self._write_point("turn_latency_ms", latency_ms, labels)
        self._write_point("turn_cost_usd", est_cost_usd, labels)

    def record_emergency_escalation(self) -> None:
        """Send it to Cloud Monitoring."""
        self._write_point("emergency_escalations", 1.0, {})

    def record_model_fallback(self, *, from_model: str, to_model: str) -> None:
        """Send it to Cloud Monitoring."""
        self._write_point("model_fallbacks", 1.0, {"from_model": from_model, "to_model": to_model})

    def record_consent_blocked(self) -> None:
        """Send it to Cloud Monitoring."""
        self._write_point("consent_blocked_sms", 1.0, {})

    def record_post_guard_violation(self, violation_type: str) -> None:
        """Send it to Cloud Monitoring."""
        self._write_point("post_guard_violations", 1.0, {"violation_type": violation_type})


_demo_metrics_sink = FakeMetricsSink()


def get_metrics_sink(settings) -> MetricsSink:
    """
    Factory. Unlike get_redactor()/get_embedder()/etc., the check is NOT
    is_configured_for_gcp — it is enable_cloud_monitoring_metrics,
    explicitly False by default (see ADR-016). This is intentional:
    every other factory in this project assumes "credentials exist"
    means "a budget alert is in place", because that was true for DLP
    and Vertex AI. For Monitoring that confirmation does not exist yet.
    """
    if settings.enable_cloud_monitoring_metrics and settings.is_configured_for_gcp:
        return CloudMonitoringMetricsSink(project_id=settings.gcp_project_id)
    return _demo_metrics_sink
