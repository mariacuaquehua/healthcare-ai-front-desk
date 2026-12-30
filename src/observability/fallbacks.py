"""
INC-3 — making model fallbacks visible.

Version pinning protects against a silent model UPGRADE, but creates a
new failure mode: the pinned model is retired. That is exactly what
happened in the first real deploy — Gemini 2.5 started returning 404,
the Guard silently dropped to its regex rules, and nothing but a log
line showed it.

Every degradation now goes through record_fallback(), which:
- writes one `model_fallback` structured log line (component, from, to,
  error type — never the prompt or the caller's text).
  infra/modules/gcp/monitoring.tf counts these with a log-based metric
  and alerts on them;
- adds the event to the current turn, so /agents/turn can report it to
  the MetricsSink (record_model_fallback) and in its turn_telemetry
  line.

`to_model` is either the next model in the chain or DETERMINISTIC (the
regex/static path), which is the degradation that matters most.
"""

from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass

logger = logging.getLogger("healthcare_ai_front_desk.fallbacks")

DETERMINISTIC = "deterministic_rules"


@dataclass(frozen=True)
class FallbackEvent:
    """One switch from a model to its fallback."""

    component: str
    from_model: str
    to_model: str
    error_type: str


_turn_fallbacks_var: contextvars.ContextVar[list[FallbackEvent] | None] = contextvars.ContextVar(
    "turn_fallbacks", default=None
)


def start_turn_fallbacks() -> list[FallbackEvent]:
    """Start collecting this turn's fallbacks."""
    events: list[FallbackEvent] = []
    _turn_fallbacks_var.set(events)
    return events


def record_fallback(
    *, component: str, from_model: str, to_model: str, error: BaseException | None
) -> None:
    """Log a fallback and add it to the current turn."""
    event = FallbackEvent(
        component=component,
        from_model=from_model,
        to_model=to_model,
        error_type=type(error).__name__ if error is not None else "unknown",
    )
    # No traceback and a truncated message: an exception can carry model
    # output, and logs must stay minimum-necessary. A Vertex 404 for a
    # retired model fits easily in the first 300 characters.
    logger.warning(
        "model fallback",
        extra={
            "fields": {
                "event": "model_fallback",
                "component": event.component,
                "from_model": event.from_model,
                "to_model": event.to_model,
                "error_type": event.error_type,
                "error_message": str(error)[:300] if error is not None else "",
            }
        },
    )
    events = _turn_fallbacks_var.get()
    if events is not None:
        events.append(event)
