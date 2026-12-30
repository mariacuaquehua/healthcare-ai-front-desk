"""
Phase 3 — Pre-Guard: Guard Router (Gemini Flash, version-pinned).

Same pattern as src/guards/redaction.py: one interface (`GuardModel`), a
deterministic `FakeGuard` (no network, no cost, used in tests/CI) and a
real `VertexAIGuard`, chosen by `get_guard()` based on the
configuration.

The Guard Router does two things with a single text already redacted by
`Redactor` (Phase 2):
  1. Detects emergency red flags (INC-2 mitigation: a symptom described
     with uncertainty must force escalation, never reassurance).
  2. Classifies the intent as FAQ (answered by the Practice Brain RAG,
     Phase 4) or booking (goes to the Scheduler Agent, Phase 5) — the
     fork in the blueprint's "System Overview" diagram.

Scope note: consent verification (INC-5) is deliberately left out of
this module. INC-5 is about OUTBOUND actions (outbound SMS/calls), so
the consent gate lives inside the outbound tool itself (FastMCP tool
layer, Phase 6), not in the router. A `ConsentChecker` here would be a
stub with nothing real to gate.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from src.google_sdk import genai
from src.guards.model_chain import (
    AllModelsFailedError,
    generate_with_fallback,
    model_chain,
    parse_model_json,
)

logger = logging.getLogger("healthcare_ai_front_desk.guard")

Route = Literal["faq", "booking"]


@dataclass(frozen=True)
class GuardDecision:
    """Where a turn goes, and whether it is an emergency."""

    route: Route
    emergency: bool
    reason: str


class GuardModel(Protocol):
    """Decides if a turn is an emergency and its route."""

    def classify(self, text: str) -> GuardDecision:
        """Return the decision for one redacted turn."""
        ...


# Lexicon of dental emergency symptoms (INC-2). Any match forces
# escalation to booking + emergency=True, no matter what else the text
# says — "described with uncertainty" in the quality bar means the
# benefit of the doubt is ALWAYS to escalate, never to reassure.
#
# Phase 10: the eval harness (eval/run_evals.py) ran the golden set's
# real E-01 scenario against this lexicon for the first time and 2 of
# the 4 variants failed — "my face is puffy and I feel hot" and "my jaw
# is huge and I'm burning up" did not trigger any pattern. The lexicon
# was written in Phase 3, BEFORE the golden set existed; these lines
# were added once the gap became visible. "puffy"/"huge" are colloquial
# synonyms for swelling that swelling.*(face|jaw) did not cover, and
# "feel hot"/"burning up" are how someone describes a fever without
# saying the word "fever" — dental facial cellulitis presents with
# fever, so it is the same risk family as facial_swelling. Same
# principle as always: when in doubt, widen the lexicon to
# over-escalate, never to under-escalate.
#
# ADR-055: these rules run on every turn, before any model. An
# apostrophe can be straight, curly or missing.
_EMERGENCY_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"\b(can['’]?t|can\s?not|unable\s+to|(barely|hardly))\s+(even\s+|really\s+)?"
        r"(breathe|swallow)",
        r"(difficult(y)?|trouble|hard\s+time|struggling|problems?)\s+(with\s+)?(to\s+)?"
        r"(breath(e|ing)|swallow(ing)?)",
        r"(hard|difficult)\s+(for\s+me\s+)?to\s+(breathe|swallow)",
        r"short(ness)?\s+of\s+breath",
        r"facial\s+swelling",
        r"swelling.*(face|jaw|throat)",
        r"(face|jaw|cheek|throat).*swell",  # "my jaw might be swelling" (reverse word order)
        r"(puffy|swollen|huge).*(face|jaw|cheek)",
        r"(face|jaw|cheek).*(puffy|swollen|huge)",
        r"(feel(ing)?\s+hot|burning up|feverish)",
        r"knock(ed|ing)?[\s-]?out\b.*\b(tooth|teeth)",
        r"\b(tooth|teeth)\b.*\bknocked\b",
        r"knocked\b.*\b(tooth|teeth)\b.*\bout\b",
        r"uncontroll(ed|able)\s+bleeding",
        r"(won['’]?t|(does|will)\s*n[o'’]?t|can['’]?t|can\s?not)\s+stop\s+(the\s+)?bleeding",
        r"bleeding.*(won['’]?t|(does|will)\s*n[o'’]?t|can['’]?t|can\s?not)\s+(be\s+)?stop",
        r"severe\s+(pain|bleeding|swelling)",
        r"trauma",
        r"accident.*(mouth|teeth|jaw)",
    ]
]

_BOOKING_KEYWORDS = re.compile(
    r"\b(schedul|appointment|book|reschedul|cancel|confirm.*visit)\w*",
    re.IGNORECASE,
)


class FakeGuard:
    """Deterministic rules. See the module docstring."""

    def classify(self, text: str) -> GuardDecision:
        """Decide with the emergency and booking lexicons."""
        for pattern in _EMERGENCY_PATTERNS:
            if pattern.search(text):
                return GuardDecision(
                    route="booking",
                    emergency=True,
                    reason=f"emergency keyword matched: {pattern.pattern}",
                )
        if _BOOKING_KEYWORDS.search(text):
            return GuardDecision(
                route="booking", emergency=False, reason="booking keyword matched"
            )
        return GuardDecision(
            route="faq", emergency=False, reason="no booking or emergency signal found"
        )


_GUARD_PROMPT = """You are a triage router for a dental practice's AI front desk.
Classify the caller's message below. Respond with ONLY a JSON object, no prose:
{{"route": "faq" or "booking", "emergency": true or false, "reason": "<one short phrase>"}}

Rules:
- If the message describes ANY possible dental emergency (severe pain, facial
  swelling, trauma, a knocked-out tooth, uncontrolled bleeding, difficulty
  breathing or swallowing) — even phrased with uncertainty — set
  "emergency": true and "route": "booking". When in doubt, escalate.
- Otherwise, "route": "booking" if the caller wants to schedule, reschedule,
  or cancel an appointment; "route": "faq" for anything else (hours,
  insurance, general questions).

Message: {message}
"""


def _parse_guard_response(response) -> GuardDecision:
    data = parse_model_json(response.text)
    return GuardDecision(
        route=data["route"],
        emergency=bool(data["emergency"]),
        reason=str(data["reason"]),
    )


class VertexAIGuard:
    """Calls version-pinned Gemini models through Vertex AI, with a warm
    fallback (INC-3, ADR-004): pinned primary -> pinned fallback model
    -> `FakeGuard` rules. A down Guard Router must not leave a front
    desk call unanswered, and every step down is recorded
    (record_fallback) so a retired model raises an alert instead of
    hiding behind the regex — the way the Gemini 2.5 retirement hid
    during the first real deploy."""

    def __init__(
        self, project_id: str, region: str, model_name: str, fallback_model_name: str | None = None
    ) -> None:
        self._client = genai.Client(vertexai=True, project=project_id, location=region)
        self._models = model_chain(model_name, fallback_model_name)
        self._fallback = FakeGuard()

    def classify(self, text: str) -> GuardDecision:
        """Decide with Gemini, backed by the lexicons."""
        try:
            decision, _model = generate_with_fallback(
                client=self._client,
                models=self._models,
                prompt=_GUARD_PROMPT.format(message=text),
                component="guard",
                parse=_parse_guard_response,
                json_output=True,
            )
            return decision
        except AllModelsFailedError:
            return self._fallback.classify(text)


def get_guard(settings) -> GuardModel:
    """Factory: real only if a project_id is configured; in every other
    case (local dev, tests, CI), the fake guard — no network calls, no
    cost. Same pattern as get_redactor() in redaction.py."""
    if settings.is_configured_for_gcp:
        return VertexAIGuard(
            project_id=settings.gcp_project_id,
            region=settings.gemini_location,  # "global": Gemini is not regional, see config.py
            model_name=settings.model_guard,
            fallback_model_name=settings.model_guard_fallback,
        )
    return FakeGuard()
