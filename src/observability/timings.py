"""
Per-component latency of one turn (ADR-041).

The turn's total latency alone could not say where the time went (three
model calls? DLP? BigQuery?). Each step of the pipeline runs inside
`timed("<component>")`, and /agents/turn writes the totals into its
`turn_telemetry` line as `timings_ms` — names and milliseconds only,
never caller data.

Same per-turn ContextVar pattern as cost.py and fallbacks.py. A step
that runs in a worker thread (the intent agent, in parallel with the
Guard) records into the same dict as long as the thread runs in a copy
of the turn's context (contextvars.copy_context().run).
"""

from __future__ import annotations

import contextvars
import time
from contextlib import contextmanager
from typing import Iterator

_turn_timings_var: contextvars.ContextVar[dict[str, float] | None] = contextvars.ContextVar(
    "turn_timings", default=None
)


def start_turn_timings() -> dict[str, float]:
    """Start collecting this turn's step timings."""
    timings: dict[str, float] = {}
    _turn_timings_var.set(timings)
    return timings


@contextmanager
def timed(component: str) -> Iterator[None]:
    """Adds the block's wall time to `component` (summed if it runs more
    than once in a turn, e.g. two open-slot searches). No-op outside a
    turn."""
    start = time.perf_counter()
    try:
        yield
    finally:
        timings = _turn_timings_var.get()
        if timings is not None:
            timings[component] = round(
                timings.get(component, 0.0) + (time.perf_counter() - start) * 1000, 1
            )
