"""
Phase 7 (Post-Guard) tests, against FakePostGuard — no GCP.
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.guards.post_guard import FakePostGuard, VertexAIPostGuard, get_post_guard
from src.guards.redaction import FakeRedactor

client = TestClient(app)


def test_blocks_clinical_advice_language():
    """A response that sounds like clinical advice is blocked."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review("That doesn't sound serious, it's probably just a canker sore.")
    assert decision.approved is False
    assert "clinical_advice_language" in decision.violations
    assert "connect you with our clinical team" in decision.final_text


def test_injects_disclosure_on_first_turn_when_missing():
    """The AI disclosure is added to a first turn that lacks it."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review("Our office is open 8am to 5pm.", is_first_turn=True)
    assert decision.approved is True
    assert "AI assistant in a demo, not a real clinic" in decision.final_text
    assert "real personal or medical information" in decision.final_text
    assert "missing_ai_disclosure_injected" in decision.violations


def test_does_not_duplicate_disclosure_when_already_present():
    """A disclosure already in the text is not added again."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review(
        "Hi, this is an AI assistant. Our office is open 8am to 5pm.", is_first_turn=True
    )
    assert decision.final_text.count("AI assistant") == 1
    assert "missing_ai_disclosure_injected" not in decision.violations


def test_no_disclosure_injection_when_not_first_turn():
    """Later turns do not repeat the disclosure."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review("Our office is open 8am to 5pm.", is_first_turn=False)
    assert "AI assistant" not in decision.final_text


def test_sms_degrades_dollar_amounts_and_coverage_words():
    """An SMS never states amounts or insurance coverage."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review(
        "Your cleaning is covered, your copay is $25.", channel="sms", is_first_turn=False
    )
    assert "$25" not in decision.final_text
    assert "covered" not in decision.final_text.lower()
    assert "sms_degraded" in decision.violations


def test_voice_channel_does_not_degrade_dollar_amounts():
    """On a voice call, amounts are left as they are."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review("Your copay is $25.", channel="voice", is_first_turn=False)
    assert "$25" in decision.final_text
    assert "sms_degraded" not in decision.violations


def test_redacts_phi_that_leaks_into_output():
    """Personal data in a response is redacted before it goes out."""
    guard = FakePostGuard(FakeRedactor())
    decision = guard.review(
        "Please call us back at john@example.com to confirm.", is_first_turn=False
    )
    assert "john@example.com" not in decision.final_text
    assert "phi_redacted_from_output" in decision.violations


def test_get_post_guard_falls_back_to_fake_without_project_id(monkeypatch):
    """Without a GCP project, the rule-based Post-Guard is used."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()
    guard = get_post_guard(get_settings(), FakeRedactor())
    assert isinstance(guard, FakePostGuard)


def test_post_review_endpoint(monkeypatch):
    """The review endpoint rejects language that sounds clinical."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()
    response = client.post(
        "/guards/post_review",
        json={
            "response_text": "That doesn't sound serious.",
            "channel": "voice",
            "is_first_turn": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["approved"] is False
    assert "clinical_advice_language" in body["violations"]


def test_turn_endpoint_carries_post_guard_violations(monkeypatch):
    """The turn response lists what the Post-Guard corrected."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()
    client.post(
        "/rag/ingest",
        json={
            "practice_id": "practice-postguard",
            "version_id": "v1",
            "source_uri": "gs://bucket/approved/hours.txt",
            "document_text": "Our office is open Monday through Friday, 8am to 5pm.",
        },
    )
    client.post("/rag/promote", json={"practice_id": "practice-postguard", "version_id": "v1"})
    response = client.post(
        "/agents/turn",
        json={
            "practice_id": "practice-postguard",
            "caller_text": "what are your hours?",
            "is_first_turn": True,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert "AI assistant" in body["response_text"]
    assert "missing_ai_disclosure_injected" in body["post_guard_violations"]


def test_the_judge_is_told_what_is_administrative_and_what_is_clinical():
    """The judge gets the reply and both sides of the line: office hours
    pass, and anything about a symptom is still blocked."""
    prompt = VertexAIPostGuard._JUDGE_PROMPT.format(text="We are open Monday to Thursday.")
    assert prompt.endswith("Response to check: We are open Monday to Thursday.")
    assert "NOT clinical advice" in prompt and "opening hours" in prompt
    assert "what a symptom means" in prompt and "not sure, answer true" in prompt
    assert '{"clinical_advice_detected": true|false, "reason": "..."}' in prompt
