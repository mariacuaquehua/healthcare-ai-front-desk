"""
Phase 7 — Post-Guard: the final check on what the system is about to
say, not on what the caller said.

The blueprint describes the Guard as a single responsibility with
several faces (as in the reference case): PHI minimum-necessary,
clinical-advice block, emergency lexicon, consent check before ANY
outbound, disclosure compliance. Three of those faces were built in
earlier phases, each looking at the caller's INPUT:

  - emergency lexicon              -> guards/guard_model.py (Phase 3)
  - consent check before outbound  -> booking/consent.py (Phase 6)
  - PHI in the input               -> guards/redaction.py (Phase 2)

The two missing ones look at the system's OUTPUT, not the input — hence
"Post-Guard": it runs AFTER the response is composed (FAQ, emergency or
booking) and BEFORE it is spoken or sent:

  - clinical-advice block -> no agent in this system may sound like it
    is diagnosing, reassuring or prescribing (Quality Bar: no clinical
    advice, ever — INC-2 was exactly this)
  - disclosure compliance -> the first turn of any call must disclose
    that it is an AI (CA B.O.T. Act / state bot-disclosure laws)

As a bonus, two more checks fit the same stage because they are also
OUTPUT checks: voice->SMS degradation (never text details that may be
said by voice — see golden set E-21) and a Redactor pass over the
outgoing text as belt and suspenders (PHI should never reach an output
in the first place; this pass catches it if it does).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Literal, Protocol

from src.google_sdk import genai
from src.guards.model_chain import (
    AllModelsFailedError,
    generate_with_fallback,
    model_chain,
    parse_model_json,
)
from src.guards.redaction import Redactor

logger = logging.getLogger("healthcare_ai_front_desk.guards")

_CLINICAL_ADVICE_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in [
        r"that (doesn'?t|does not) sound (serious|urgent|too bad)",
        r"(that'?s|that is) (probably|likely) (nothing|fine|normal|not serious)",
        r"you (probably|likely) (have|just have)",
        r"i think you (have|might have)",
        r"you should take (ibuprofen|tylenol|acetaminophen|aspirin|antibiotics)",
        r"(sounds|seems) like (you have|a|an)\b",
        r"(don'?t|do not) worry,? (it'?s|it is) (just|probably)",
    ]
]

_DISCLOSURE_MARKERS = [
    re.compile(p, re.IGNORECASE)
    for p in [r"\bAI assistant\b", r"\bartificial intelligence\b", r"\bautomated assistant\b"]
]
_DISCLOSURE_PHRASE = (
    "Hi, this is an AI assistant in a demo, not a real clinic. Please don't share real "
    "personal or medical information. "
)

_SMS_DOLLAR_AMOUNT = re.compile(r"\$\s?\d")
_SMS_COVERAGE_WORDS = re.compile(
    r"\b(covered|not covered|co-?pay|deductible|waiting period)\b", re.IGNORECASE
)
_SMS_REDACTION_NOTE = "[see your confirmation / patient portal for details]"


@dataclass(frozen=True)
class PostGuardDecision:
    """The reviewed text and what was found in it."""

    approved: bool
    final_text: str
    violations: list[str] = field(default_factory=list)
    backend: str = ""


class PostGuard(Protocol):
    """Reviews what the system is about to say."""

    def review(
        self,
        response_text: str,
        *,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = False,
        model_written: bool = True,
    ) -> PostGuardDecision:
        """`model_written=False`: the text is a fixed template the code
        built (dialog questions, handoffs, confirmations), with no
        caller data in it. The clinical, disclosure and SMS checks still
        run; the model judge (ADR-041) and the output redaction
        are skipped."""
        ...


class FakePostGuard:
    """Deterministic, regex-based. Used by default and in CI — see
    get_post_guard() below."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor

    def review(
        self,
        response_text: str,
        *,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = False,
        model_written: bool = True,
    ) -> PostGuardDecision:
        """Run the deterministic checks."""
        violations: list[str] = []
        text = response_text

        if any(p.search(text) for p in _CLINICAL_ADVICE_PATTERNS):
            violations.append("clinical_advice_language")
            logger.warning("Post-Guard blocked a response for clinical language: %r", text)
            return PostGuardDecision(
                approved=False,
                final_text=(
                    "I'm not able to give medical guidance on that — let me connect "
                    "you with our clinical team."
                ),
                violations=violations,
                backend=type(self).__name__,
            )

        if is_first_turn and not any(p.search(text) for p in _DISCLOSURE_MARKERS):
            text = _DISCLOSURE_PHRASE + text
            violations.append("missing_ai_disclosure_injected")

        if channel == "sms":
            if _SMS_DOLLAR_AMOUNT.search(text) or _SMS_COVERAGE_WORDS.search(text):
                text = _SMS_DOLLAR_AMOUNT.sub(_SMS_REDACTION_NOTE, text)
                text = _SMS_COVERAGE_WORDS.sub(_SMS_REDACTION_NOTE, text)
                violations.append("sms_degraded")

        # Fixed templates never carry caller data, but they do carry
        # dates the caller must hear (offered times, "for example March
        # 14, 1990"), and Cloud DLP takes those for a birth date.
        redacted_text = self._redactor.redact(text) if model_written else text
        if redacted_text != text:
            violations.append("phi_redacted_from_output")
            text = redacted_text

        return PostGuardDecision(
            approved=True, final_text=text, violations=violations, backend=type(self).__name__
        )


class VertexAIPostGuard:
    """Real: adds a second pass with Gemini for clinical-advice
    paraphrases that FakePostGuard's regex does not cover (same reason
    as VertexAIGuard in guard_model.py: the INC-2 lexicon was narrower
    than real speech). Disclosure/SMS/output redaction are resolved
    exactly as in FakePostGuard — there is no reason for an LLM to
    decide those; they are deterministic checks."""

    # Without the second paragraph, the judge took a plain answer about
    # office hours for medical guidance and the caller got no answer.
    _JUDGE_PROMPT = (
        "You review what a dental practice's front desk is about to tell a caller. "
        "Does the response give clinical advice, a diagnosis, reassurance about a "
        "medical symptom, or a treatment recommendation?\n\n"
        "Administrative information is NOT clinical advice, even though it comes from "
        "a healthcare practice: opening hours, location, parking, accepted insurance, "
        "prices, cancellation policy, which services are offered, what to bring to a "
        "visit, and offers to book or to connect the caller with staff.\n"
        "If any part of the response says what a symptom means, how serious it is, or "
        "what to take or do about it, answer true, whatever else it contains. If you "
        "are not sure, answer true.\n\n"
        "Answer with ONLY JSON: {{\"clinical_advice_detected\": true|false, "
        "\"reason\": \"...\"}}\n\n"
        "Response to check: {text}"
    )

    def __init__(
        self,
        redactor: Redactor,
        project_id: str,
        region: str,
        model: str,
        fallback_model: str | None = None,
    ) -> None:
        # Explicit Vertex AI client: a genai.Client() with no arguments
        # falls back to the Gemini Developer API and requires an API
        # key.
        self._client = genai.Client(vertexai=True, project=project_id, location=region)
        # INC-3: pinned primary -> pinned fallback -> deterministic
        # only.
        self._models = model_chain(model, fallback_model)
        self._fallback = FakePostGuard(redactor)
        self._redactor = redactor

    def review(
        self,
        response_text: str,
        *,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = False,
        model_written: bool = True,
    ) -> PostGuardDecision:
        """Run the deterministic checks, then the model judge."""
        # The deterministic pass ALWAYS runs first — if the regex
        # already blocks, there is no need to spend a Gemini call.
        fake_decision = self._fallback.review(
            response_text,
            channel=channel,
            is_first_turn=is_first_turn,
            model_written=model_written,
        )
        if not fake_decision.approved:
            return PostGuardDecision(
                approved=False,
                final_text=fake_decision.final_text,
                violations=fake_decision.violations,
                backend=type(self).__name__,
            )
        if not model_written:
            # Fixed template text the code built: no model wrote it, so
            # there is nothing for the clinical-advice judge to catch
            # (§16).
            return PostGuardDecision(
                approved=True,
                final_text=fake_decision.final_text,
                violations=fake_decision.violations,
                backend=type(self).__name__,
            )

        try:
            parsed, _model = generate_with_fallback(
                client=self._client,
                models=self._models,
                prompt=self._JUDGE_PROMPT.format(text=response_text),
                component="post_guard",
                parse=lambda result: parse_model_json(result.text),
                json_output=True,
            )
            if parsed.get("clinical_advice_detected"):
                logger.warning("Post-Guard (LLM judge) blocked: %s", parsed.get("reason"))
                return PostGuardDecision(
                    approved=False,
                    final_text=(
                        "I'm not able to give medical guidance on that — let me "
                        "connect you with our clinical team."
                    ),
                    violations=fake_decision.violations + ["clinical_advice_language_llm_judge"],
                    backend=type(self).__name__,
                )
        except AllModelsFailedError:
            # Already recorded as a model_fallback to
            # deterministic_rules.
            pass

        return PostGuardDecision(
            approved=True,
            final_text=fake_decision.final_text,
            violations=fake_decision.violations,
            backend=type(self).__name__,
        )


def get_post_guard(settings, redactor: Redactor) -> PostGuard:
    """Factory: same is_configured_for_gcp pattern as the rest."""
    if settings.is_configured_for_gcp:
        return VertexAIPostGuard(
            redactor,
            project_id=settings.gcp_project_id,
            region=settings.gemini_location,  # "global": Gemini is not regional, see config.py
            model=settings.model_post_guard,
            fallback_model=settings.model_post_guard_fallback,
        )
    return FakePostGuard(redactor)
