"""
INC-3 — warm fallback between pinned models (ADR-004).

Both Gemini calls in the guards go through generate_with_fallback(): try
the pinned primary model, then the pinned fallback model, and only if
both fail let the caller drop to its deterministic rules. Every step
down is recorded with record_fallback(), so a retired or failing model
shows up as a metric and an alert, not just a log line.

Both models are explicit pins (Settings.model_*_fallback), never
"latest": the fallback must be as predictable as the primary. A parse
failure (the model answered, but not with the expected JSON) also moves
to the next model — for a safety classifier, a malformed answer is a
failed answer.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Callable, TypeVar

from src.app.config import get_settings
from src.observability.cost import record_usage_from_response
from src.observability.fallbacks import DETERMINISTIC, record_fallback
from src.observability.timings import timed

logger = logging.getLogger("healthcare_ai_front_desk.model_chain")

T = TypeVar("T")

_CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


class AllModelsFailedError(Exception):
    """No model of the chain gave a usable answer."""

    pass


def parse_model_json(text: str | None) -> dict:
    """Parses a model's JSON answer, tolerating the wrappers models add
    even when told "ONLY JSON": a ```json code fence, or prose around
    the object.

    Found on GCP (2026-12-15): the Post-Guard's pinned model answered
    with a fenced block, json.loads() failed at character 0 on every
    turn, and the LLM judge silently never ran — every turn dropped to
    the regex rules. Calls now also request application/json
    (generate_with_fallback), and this is the second line of defence. An
    empty answer raises its own error so the fallback log says "empty",
    not a vague decode error."""
    if text is None or not text.strip():
        raise ValueError("empty model response")
    cleaned = text.strip()
    fenced = _CODE_FENCE.match(cleaned)
    if fenced:
        cleaned = fenced.group(1)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise
        data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object, got {type(data).__name__}")
    return data


def model_chain(primary: str, fallback: str | None) -> list[str]:
    """[primary, fallback], without an empty or repeated fallback."""
    return [primary] + ([fallback] if fallback and fallback != primary else [])


# Models that rejected the thinking setting once (an older model, or one
# that cannot lower it): later calls skip it instead of paying a failed
# request.
_NO_THINKING_CONFIG: set[str] = set()


def _thinking_config() -> dict | None:
    """ADR-041: these calls classify and return a small JSON
    object; the model's internal reasoning ("thinking", on by default in
    recent Gemini Flash models) only adds latency. GEMINI_THINKING_LEVEL
    ("minimal" by default; empty = the model's default)."""
    level = get_settings().gemini_thinking_level.strip()
    return {"thinking_level": level.upper()} if level else None


def _generate(client, model: str, prompt: str, base_config: dict, thinking: dict | None):
    if thinking is None or model in _NO_THINKING_CONFIG:
        config = base_config
    else:
        config = {**base_config, "thinking_config": thinking}
    try:
        return client.models.generate_content(
            model=model, contents=prompt, **({"config": config} if config else {})
        )
    except Exception as exc:  # noqa: BLE001
        if config is base_config or "thinking" not in str(exc).lower():
            raise
        # The model refused the thinking setting: same call without it,
        # and remember, so the fallback chain is not triggered by a
        # config issue.
        logger.warning("model %s rejected thinking_config; retrying without it", model)
        _NO_THINKING_CONFIG.add(model)
        return client.models.generate_content(
            model=model, contents=prompt, **({"config": base_config} if base_config else {})
        )


def generate_with_fallback(
    *,
    client,
    models: list[str],
    prompt: str,
    component: str,
    parse: Callable[[object], T],
    json_output: bool = False,
) -> tuple[T, str]:
    """Returns (parsed result, model that produced it). Raises
    AllModelsFailedError when every model failed; the caller then uses
    its deterministic path (that last step is already recorded here).

    json_output=True asks the model for application/json (structured
    output), so it answers with a bare JSON object instead of a fenced
    block."""
    last_error: BaseException | None = None
    base_config: dict = {"response_mime_type": "application/json"} if json_output else {}
    thinking = _thinking_config()
    for index, model in enumerate(models):
        try:
            with timed(f"model.{component}"):
                response = _generate(client, model, prompt, base_config, thinking)
            record_usage_from_response(
                model, response, prompt_text=prompt
            )  # INC-4, even if parse fails
            return parse(response), model
        except Exception as exc:  # noqa: BLE001 — any failure moves down the chain
            last_error = exc
            next_model = models[index + 1] if index + 1 < len(models) else DETERMINISTIC
            record_fallback(component=component, from_model=model, to_model=next_model, error=exc)
    raise AllModelsFailedError() from last_error
