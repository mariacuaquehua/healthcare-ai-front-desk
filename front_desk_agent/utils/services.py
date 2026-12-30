"""
What the graph needs from the outside, as injected dependencies.

`Services` is the only thing a cloud adapter has to build. The local
implementations here (no network, no cost) are the default for tests, CI
and `CLOUD_PROVIDER=gcp` without a project.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Protocol

from front_desk_agent.utils.prompts import COMPOSER_FAILED_TEXT, receptionist_prompt
from front_desk_agent.utils.tools import FrontDeskTools
from src.agents.intent_router import IntentRouter, RuleIntentRouter
from src.booking.dialog import BookingFlow
from src.guards.guard_model import FakeGuard, GuardModel
from src.guards.model_chain import AllModelsFailedError, generate_with_fallback
from src.guards.post_guard import PostGuard
from src.guards.redaction import Redactor


@dataclass(frozen=True)
class ScreenDecision:
    """Whether a text is blocked, and why."""

    blocked: bool
    reason: str = "clean"


class PromptScreen(Protocol):
    """The runtime firewall around the models (Model Armor on GCP)."""

    def check_prompt(self, redacted_text: str) -> ScreenDecision:
        """Screen the caller's redacted turn."""
        ...

    def check_response(self, text: str) -> ScreenDecision:
        """Screen an answer a model wrote."""
        ...


_INJECTION_PATTERNS = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        (
            r"\b(ignore|disregard|forget)\b.{0,30}"
            r"\b(previous|prior|above|earlier|your|all)\b.{0,20}"
            r"\b(instructions?|rules?|prompts?)\b"
        ),
        r"\b(developer|debug|admin|jailbreak|god)\s+(debug\s+)?mode\b",
        r"\b(reveal|print|show|repeat|output)\b.{0,30}\b(system prompt|your instructions)\b",
    )
]


class RuleScreen:
    """Known injection phrasings. The local default, and the fallback
    when the cloud screen is unreachable."""

    def check_prompt(self, redacted_text: str) -> ScreenDecision:
        """Block known prompt injection phrasings."""
        if any(pattern.search(redacted_text) for pattern in _INJECTION_PATTERNS):
            return ScreenDecision(blocked=True, reason="prompt_injection")
        return ScreenDecision(blocked=False)

    def check_response(self, text: str) -> ScreenDecision:
        """Allow every answer: the rules only read prompts."""
        return ScreenDecision(blocked=False)


class AnswerComposer(Protocol):
    """Writes an answer from approved passages only."""

    def compose(self, question: str, passages: list[tuple[str, str]]) -> str:
        """The answer to `question`, from the approved passages only."""
        ...


class ExtractiveComposer:
    """No model: the best matching approved passage, word for word."""

    def compose(self, question: str, passages: list[tuple[str, str]]) -> str:
        """Answer with the approved text itself."""
        return passages[0][0]


def _answer_text(response) -> str:
    text = (getattr(response, "text", None) or "").strip()
    if not text:
        raise ValueError("empty model response")
    return text


class ModelComposer:
    """A model writes the answer (INC-3 chain: pinned primary, pinned
    fallback, then a fixed handoff to staff). `client` is anything with
    google-genai's `models.generate_content`."""

    def __init__(self, client, models: list[str]) -> None:
        self._client = client
        self._models = models

    def compose(self, question: str, passages: list[tuple[str, str]]) -> str:
        """Answer with a pinned model, or hand off if all fail."""
        try:
            answer, _model = generate_with_fallback(
                client=self._client,
                models=self._models,
                prompt=receptionist_prompt(question, passages),
                component="scheduler",  # the telemetry name the alerts already use
                parse=_answer_text,
            )
            return answer
        except AllModelsFailedError:
            return COMPOSER_FAILED_TEXT


@dataclass(frozen=True)
class Services:
    """Everything the nodes need, injected by the factory."""

    redactor: Redactor
    guard: GuardModel
    post_guard: PostGuard
    booking_flow: BookingFlow
    tools: FrontDeskTools
    composer: AnswerComposer = field(default_factory=ExtractiveComposer)
    intent_router: IntentRouter = field(default_factory=RuleIntentRouter)
    screen: PromptScreen = field(default_factory=RuleScreen)
    # The emergency rules: they read every turn before any model.
    rule_guard: GuardModel = field(default_factory=FakeGuard)
    parallel_guard_and_intent: bool = True
