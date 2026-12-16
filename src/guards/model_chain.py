"""
INC-123 — warm fallback between pinned models (ADR-004).

Both Gemini calls in the guards go through generate_with_fallback(): try the
pinned primary model, then the pinned fallback model, and only if both fail
let the caller drop to its deterministic rules. Every step down is recorded
with record_fallback(), so a retired or failing model shows up as a metric
and an alert, not just a log line.

Both models are explicit pins (Settings.model_*_fallback), never "latest":
the fallback must be as predictable as the primary. A parse failure (the
model answered, but not with the expected JSON) also moves to the next
model — for a safety classifier, a malformed answer is a failed answer.
"""

from __future__ import annotations

import json
import re
from typing import Callable, TypeVar

from src.observability.cost import record_usage_from_response
from src.observability.fallbacks import DETERMINISTIC, record_fallback

T = TypeVar("T")

_CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)


class AllModelsFailed(Exception):
    pass


def parse_model_json(text: str | None) -> dict:
    """Parses a model's JSON answer, tolerating the wrappers models add even
    when told "ONLY JSON": a ```json code fence, or prose around the object.

    Found on GCP (2026-12-15): the Post-Guard's pinned model answered with a
    fenced block, json.loads() failed at character 0 on every turn, and the
    LLM judge silently never ran — every turn dropped to the regex rules.
    Calls now also request application/json (generate_with_fallback), and
    this is the second line of defence. An empty answer raises its own
    error so the fallback log says "empty", not a vague decode error."""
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
    AllModelsFailed when every model failed; the caller then uses its
    deterministic path (that last step is already recorded here).

    json_output=True asks the model for application/json (structured output),
    so it answers with a bare JSON object instead of a fenced block."""
    last_error: BaseException | None = None
    extra = {"config": {"response_mime_type": "application/json"}} if json_output else {}
    for index, model in enumerate(models):
        try:
            response = client.models.generate_content(model=model, contents=prompt, **extra)
            record_usage_from_response(model, response, prompt_text=prompt)  # INC-131, even if parse fails
            return parse(response), model
        except Exception as exc:  # noqa: BLE001 — any failure moves down the chain
            last_error = exc
            next_model = models[index + 1] if index + 1 < len(models) else DETERMINISTIC
            record_fallback(component=component, from_model=model, to_model=next_model, error=exc)
    raise AllModelsFailed() from last_error
