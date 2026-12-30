"""
INC-4 — per-turn cost estimate.

The original incident was a cost spike hidden by DAILY aggregates. The
fix in the PRD is per-turn telemetry: every individual turn carries its
own cost, so an alert can fire on one anomalous turn or a burst of turns
within minutes.

How it works: every real model call (VertexAIGuard, VertexAIPostGuard,
VertexAIEmbedder, ModelComposer) reports its token usage into a
per-turn accumulator held in a ContextVar. `/agents/turn` opens the
accumulator before the orchestrator runs and prices it afterwards. Fake
backends report nothing — they really cost $0.

Token counts come from the response's `usage_metadata` when the SDK
provides it. When it does not, they are ESTIMATED as characters / 4 and
the turn is marked `estimated=True`, so a dashboard can tell measured
from guessed.

Prices are NOT hard-coded: they change, and a wrong constant in code
would make every alert threshold silently wrong. They come from
Settings.model_prices_usd_per_mtok (env MODEL_PRICES_USD_PER_MTOK, a
JSON map of model -> [input_usd_per_million_tokens,
output_usd_per_million_tokens]), set from Terraform. A model with tokens
but no price is reported in `unpriced_models` instead of being counted
as free without saying so.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field

_CHARS_PER_TOKEN = 4


@dataclass
class ModelUsage:
    """One model call's tokens."""

    model: str
    input_tokens: int
    output_tokens: int
    estimated: bool


@dataclass
class TurnUsage:
    """Every model call of one turn."""

    calls: list[ModelUsage] = field(default_factory=list)


@dataclass
class TurnCost:
    """One turn's estimated cost."""

    est_cost_usd: float
    input_tokens: int
    output_tokens: int
    model_calls: int
    estimated: bool
    unpriced_models: list[str]


_turn_usage_var: contextvars.ContextVar[TurnUsage | None] = contextvars.ContextVar(
    "turn_usage", default=None
)


def start_turn_usage() -> TurnUsage:
    """Opens a fresh accumulator for the current turn and returns it."""
    usage = TurnUsage()
    _turn_usage_var.set(usage)
    return usage


def estimate_tokens(text: str | None) -> int:
    """Estimate a text's tokens when the SDK reports none."""
    if not text:
        return 0
    return max(1, len(text) // _CHARS_PER_TOKEN)


def record_model_usage(
    model: str, *, input_tokens: int, output_tokens: int, estimated: bool = False
) -> None:
    """Adds one model call to the current turn. A no-op outside a turn
    (e.g. /rag/ingest or a direct /guards/classify call), so callers
    never need to know whether a turn is open."""
    usage = _turn_usage_var.get()
    if usage is None:
        return
    usage.calls.append(
        ModelUsage(
            model=model,
            input_tokens=int(input_tokens),
            output_tokens=int(output_tokens),
            estimated=estimated,
        )
    )


def record_usage_from_response(
    model: str, response, *, prompt_text: str, output_text: str | None = None
) -> None:
    """Reads google-genai `usage_metadata` (prompt_token_count /
    candidates_token_count) when present; otherwise estimates from text
    length. Never raises: telemetry must not break a patient's turn."""
    try:
        meta = getattr(response, "usage_metadata", None)
        input_tokens = getattr(meta, "prompt_token_count", None) if meta is not None else None
        output_tokens = getattr(meta, "candidates_token_count", None) if meta is not None else None
        if input_tokens is not None:
            record_model_usage(model, input_tokens=input_tokens, output_tokens=output_tokens or 0)
            return
        if output_text is None:
            output_text = getattr(response, "text", None)
        record_model_usage(
            model,
            input_tokens=estimate_tokens(prompt_text),
            output_tokens=estimate_tokens(output_text),
            estimated=True,
        )
    except Exception:  # noqa: BLE001 — best-effort, same rule as the metrics sinks
        pass


def price_turn(usage: TurnUsage, prices_usd_per_mtok: dict[str, list[float]]) -> TurnCost:
    """Price a turn's tokens; unknown models are listed."""
    cost = 0.0
    unpriced: set[str] = set()
    for call in usage.calls:
        price = prices_usd_per_mtok.get(call.model)
        if not price:
            if call.input_tokens or call.output_tokens:
                unpriced.add(call.model)
            continue
        input_price, output_price = (list(price) + [0.0, 0.0])[:2]
        cost += (
            call.input_tokens / 1_000_000 * input_price
            + call.output_tokens / 1_000_000 * output_price
        )
    return TurnCost(
        est_cost_usd=round(cost, 8),
        input_tokens=sum(c.input_tokens for c in usage.calls),
        output_tokens=sum(c.output_tokens for c in usage.calls),
        model_calls=len(usage.calls),
        estimated=any(c.estimated for c in usage.calls),
        unpriced_models=sorted(unpriced),
    )
