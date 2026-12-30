"""INC-3 gap closure: warm fallback between pinned models, and every
fallback made visible (log line, per-turn metric, turn_telemetry
field)."""

import json
import logging
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from front_desk_agent.utils.services import ModelComposer
from src.app import main
from src.guards.guard_model import FakeGuard, VertexAIGuard
from src.guards.model_chain import (
    AllModelsFailedError,
    generate_with_fallback,
    model_chain,
    parse_model_json,
)
from src.guards.post_guard import FakePostGuard, VertexAIPostGuard
from src.guards.redaction import FakeRedactor
from src.observability.fallbacks import DETERMINISTIC, record_fallback, start_turn_fallbacks


class _FakeModels:
    """Stands in for genai.Client().models: per-model canned answer or
    error."""

    def __init__(self, behaviour: dict):
        self._behaviour = behaviour
        self.calls: list[str] = []
        self.configs: list[object] = []

    def generate_content(self, *, model, contents, config=None):
        self.calls.append(model)
        self.configs.append(config)
        outcome = self._behaviour[model]
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome, usage_metadata=None)


def _client(behaviour):
    return SimpleNamespace(models=_FakeModels(behaviour))


_GUARD_JSON = '{"route": "faq", "emergency": false, "reason": "hours question"}'


# --- the chain --------------------------------------------------------


def test_model_chain_drops_empty_or_repeated_fallback():
    """An empty or repeated backup model is left out of the chain."""
    assert model_chain("a", "b") == ["a", "b"]
    assert model_chain("a", "") == ["a"]
    assert model_chain("a", "a") == ["a"]


def test_primary_ok_means_no_fallback():
    """When the main model answers, the backup is not used."""
    events = start_turn_fallbacks()
    client = _client({"primary": _GUARD_JSON})
    result, model = generate_with_fallback(
        client=client,
        models=["primary", "backup"],
        prompt="p",
        component="guard",
        parse=lambda r: r.text,
    )
    assert model == "primary" and events == []


def test_retired_primary_falls_back_to_pinned_backup():
    """If the main model is retired, the pinned backup answers."""
    events = start_turn_fallbacks()
    client = _client({
        "primary": RuntimeError("404 NOT_FOUND model retired"),
        "backup": _GUARD_JSON,
    })
    _, model = generate_with_fallback(
        client=client,
        models=["primary", "backup"],
        prompt="p",
        component="guard",
        parse=lambda r: r.text,
    )
    assert model == "backup"
    assert [(e.from_model, e.to_model) for e in events] == [("primary", "backup")]


def test_malformed_json_counts_as_failure():
    """An answer that is not valid JSON counts as a model failure."""
    events = start_turn_fallbacks()
    client = _client({"primary": "not json", "backup": _GUARD_JSON})
    parsed, model = generate_with_fallback(
        client=client,
        models=["primary", "backup"],
        prompt="p",
        component="guard",
        parse=lambda r: json.loads(r.text),
    )
    assert model == "backup" and parsed["route"] == "faq"
    assert events[0].error_type == "JSONDecodeError"


def test_all_models_failing_records_the_drop_to_rules():
    """When every model fails, the switch to the rules is recorded."""
    events = start_turn_fallbacks()
    client = _client({"primary": RuntimeError("x"), "backup": RuntimeError("y")})
    with pytest.raises(AllModelsFailedError):
        generate_with_fallback(
            client=client,
            models=["primary", "backup"],
            prompt="p",
            component="guard",
            parse=lambda r: r,
        )
    assert [e.to_model for e in events] == ["backup", DETERMINISTIC]


def test_fallback_log_line_has_no_prompt_text(caplog):
    """The fallback log line does not include the caller's text."""
    with caplog.at_level(logging.WARNING, logger="healthcare_ai_front_desk.fallbacks"):
        record_fallback(
            component="guard", from_model="m", to_model="n", error=RuntimeError("404 retired")
        )
    [record] = caplog.records
    assert record.fields["event"] == "model_fallback"
    assert record.fields["error_message"] == "404 retired"
    assert record.exc_info is None


# --- the guards -------------------------------------------------------


def _vertex_guard(behaviour):
    guard = VertexAIGuard.__new__(VertexAIGuard)  # skip genai.Client(): no network in tests
    guard._client = _client(behaviour)
    guard._models = ["primary", "backup"]
    guard._fallback = FakeGuard()
    return guard


def test_guard_uses_backup_model_when_primary_is_retired():
    """The guard still works on its backup model."""
    guard = _vertex_guard({"primary": RuntimeError("404"), "backup": _GUARD_JSON})
    decision = guard.classify("what are your hours?")
    assert decision.reason == "hours question"


def test_guard_still_escalates_emergencies_when_both_models_fail():
    """The worst case for INC-2: both models down. The regex rules must
    still catch the emergency — and the drop is now recorded."""
    events = start_turn_fallbacks()
    guard = _vertex_guard({"primary": RuntimeError("down"), "backup": RuntimeError("down")})
    decision = guard.classify("my face is puffy and I feel hot")
    assert decision.emergency is True
    assert events[-1].to_model == DETERMINISTIC and events[-1].component == "guard"


def test_post_guard_falls_back_to_deterministic_only():
    """Without a model, the Post-Guard still applies its fixed
    checks."""
    events = start_turn_fallbacks()
    redactor = FakeRedactor()
    post_guard = VertexAIPostGuard.__new__(VertexAIPostGuard)
    post_guard._client = _client({"primary": RuntimeError("down"), "backup": RuntimeError("down")})
    post_guard._models = ["primary", "backup"]
    post_guard._fallback = FakePostGuard(redactor)
    post_guard._redactor = redactor
    decision = post_guard.review("Hi, this is an AI assistant. We open at 9am.")
    assert decision.approved is True
    assert events[-1].component == "post_guard" and events[-1].to_model == DETERMINISTIC


# --- JSON answers (found on GCP: fenced JSON broke the Post-Guard on
# every turn) ---


@pytest.mark.parametrize(
    "raw",
    [
        '{"clinical_advice_detected": false, "reason": "hours"}',
        '```json\n{"clinical_advice_detected": false, "reason": "hours"}\n```',
        '```\n{"clinical_advice_detected": false, "reason": "hours"}\n```',
        'Here is the result:\n{"clinical_advice_detected": false, "reason": "hours"}',
    ],
)
def test_parse_model_json_tolerates_fences_and_prose(raw):
    """JSON is read even inside a code fence or other text."""
    assert parse_model_json(raw) == {"clinical_advice_detected": False, "reason": "hours"}


@pytest.mark.parametrize("raw", [None, "", "   ", "no json here", "[1, 2]"])
def test_parse_model_json_rejects_unusable_answers(raw):
    """An answer without a usable JSON object is rejected."""
    with pytest.raises(ValueError):  # JSONDecodeError is a ValueError too
        parse_model_json(raw)


def _vertex_post_guard(behaviour):
    redactor = FakeRedactor()
    post_guard = VertexAIPostGuard.__new__(VertexAIPostGuard)
    post_guard._client = _client(behaviour)
    post_guard._models = ["primary", "backup"]
    post_guard._fallback = FakePostGuard(redactor)
    post_guard._redactor = redactor
    return post_guard


def test_post_guard_accepts_a_fenced_answer_without_falling_back():
    """The exact GCP failure: the model wraps its JSON in a code
    fence."""
    events = start_turn_fallbacks()
    fenced = '```json\n{"clinical_advice_detected": true, "reason": "recommends ibuprofen"}\n```'
    post_guard = _vertex_post_guard({"primary": fenced, "backup": RuntimeError("unused")})

    decision = post_guard.review("Hi, this is an AI assistant. Take ibuprofen and rest.")

    assert events == []  # the LLM judge ran on the primary model
    assert decision.approved is False
    assert "clinical_advice_language_llm_judge" in decision.violations


def test_guards_request_json_output_from_the_model():
    """The guards ask the model for JSON output."""
    guard = _vertex_guard({"primary": _GUARD_JSON, "backup": _GUARD_JSON})
    guard.classify("what are your hours?")
    post_guard = _vertex_post_guard({
        "primary": '{"clinical_advice_detected": false, "reason": "x"}'
    })
    post_guard.review("Hi, this is an AI assistant. We open at 9am.")

    # ADR-041: minimal thinking for these classification calls.
    expected = {
        "response_mime_type": "application/json",
        "thinking_config": {"thinking_level": "MINIMAL"},
    }
    assert guard._client.models.configs == [expected]
    assert post_guard._client.models.configs == [expected]


def test_a_model_that_rejects_the_thinking_setting_is_retried_without_it():
    """A config problem must not trigger the fallback chain (and its
    alert): the same model is retried once without thinking_config, and
    remembered."""

    class _RejectsThinking(_FakeModels):
        def generate_content(self, *, model, contents, config=None):
            if config and "thinking_config" in config:
                self.configs.append(config)
                raise ValueError(
                    "400 INVALID_ARGUMENT: thinking_level is not supported for this model"
                )
            return super().generate_content(model=model, contents=contents, config=config)

    events = start_turn_fallbacks()
    client = SimpleNamespace(models=_RejectsThinking({"old-model": _GUARD_JSON}))
    for _ in range(2):
        _, model = generate_with_fallback(
            client=client,
            models=["old-model"],
            prompt="p",
            component="guard",
            parse=lambda r: r.text,
            json_output=True,
        )
        assert model == "old-model"
    assert events == []
    # First call: rejected + retried; second call: straight without
    # thinking.
    assert [("thinking_config" in c) for c in client.models.configs] == [True, False, False]


def test_template_text_skips_the_post_guard_judge_but_not_the_checks():
    """Fixed texts skip the model judge but not the fixed checks."""
    post_guard = _vertex_post_guard({
        "primary": '{"clinical_advice_detected": true, "reason": "x"}'
    })
    decision = post_guard.review(
        "Thank you. Please enter your 8-digit patient code.",
        is_first_turn=True,
        model_written=False,
    )
    assert post_guard._client.models.calls == []  # no judge call
    assert decision.approved is True
    assert (
        "missing_ai_disclosure_injected" in decision.violations
    )  # deterministic checks still ran
    blocked = post_guard.review(
        "That doesn't sound serious, it's probably just a canker sore.", model_written=False
    )
    assert blocked.approved is False  # the regex still blocks clinical advice


# --- the receptionist's answer ----------------------------------------


def test_composer_falls_back_then_hands_off_instead_of_500():
    """If no model can write the answer, a person takes the call."""
    events = start_turn_fallbacks()
    composer = ModelComposer(
        _client({"primary": RuntimeError("down"), "backup": ""}), ["primary", "backup"]
    )
    assert "human" in composer.compose("hours?", [("We open at 9am.", "gs://b/hours.md")])
    assert [(e.from_model, e.to_model) for e in events] == [
        ("primary", "backup"),
        ("backup", DETERMINISTIC),
    ]


def test_composer_uses_the_backup_answer():
    """The backup model's answer is used when the main one fails."""
    start_turn_fallbacks()
    composer = ModelComposer(
        _client({"primary": RuntimeError("404"), "backup": "We open at 9am."}),
        ["primary", "backup"],
    )
    assert (
        composer.compose("hours?", [("We open at 9am.", "gs://b/hours.md")]) == "We open at 9am."
    )


# --- the turn endpoint ------------------------------------------------


class _DegradedGuard(FakeGuard):
    """Behaves like a VertexAIGuard whose models are all down."""

    def classify(self, text):
        record_fallback(
            component="guard",
            from_model="primary",
            to_model=DETERMINISTIC,
            error=RuntimeError("404"),
        )
        return super().classify(text)


def test_turn_reports_fallbacks_to_metrics_and_telemetry(caplog):
    """A turn's fallbacks appear in both metrics and telemetry."""
    main.app.dependency_overrides[main._guard_dependency] = lambda: _DegradedGuard()
    try:
        with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk"):
            response = TestClient(main.app).post(
                "/agents/turn",
                json={"practice_id": "demo-practice", "caller_text": "what are your hours?"},
            )
        assert response.status_code == 200
    finally:
        main.app.dependency_overrides.clear()

    telemetry = next(
        r.fields
        for r in caplog.records
        if getattr(r, "fields", {}).get("event") == "turn_telemetry"
    )
    assert telemetry["model_fallbacks"] == 1
    assert telemetry["degraded_to_rules"] == ["guard"]
    debug = TestClient(main.app).get("/metrics/debug").json()
    assert {"from_model": "primary", "to_model": DETERMINISTIC} in debug["model_fallbacks"]
