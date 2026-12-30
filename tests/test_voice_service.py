"""ADR-052: the public voice service answers only Twilio, and only for
the phones on its list."""

import re
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from src.app import main
from src.app.config import Settings, get_settings
from src.app.twilio_channels import twilio_url

BASE = "https://voice.example.com"
OWNER = "+15550001234"
STRANGER = "+15550009876"
client = TestClient(main.app)


@pytest.fixture
def voice_only(monkeypatch):
    """Run the app the way voice.tf does, and record every turn."""
    settings = Settings(
        _env_file=None,
        gcp_project_id="",
        twilio_auth_token="token",
        public_base_url=BASE,
        twilio_voice_mode="gather",
        twilio_only=True,
        twilio_allowed_callers=[OWNER],
    )
    monkeypatch.setattr(main, "settings", settings)
    main.app.dependency_overrides[get_settings] = lambda: settings
    yield settings
    main.app.dependency_overrides.clear()


def _post(path, form):
    signature = RequestValidator("token").compute_signature(BASE + path, form)
    return client.post(path, data=form, headers={"X-Twilio-Signature": signature})


def _call(phone, path="/twilio/voice", **form):
    return _post(path, {"CallSid": "CA" + "7" * 32, "From": phone, "To": "+15559990000"} | form)


def test_nothing_outside_twilio_exists(voice_only):
    """Every other route of the app answers 404, whatever the method."""
    paths = [path for path in main.app.openapi()["paths"] if not path.startswith("/twilio/")]
    assert "/agents/turn" in paths and "/rag/ingest" in paths
    for path in [
        *paths,
        "/docs",
        "/openapi.json",
        "/mcp",
        "/mcp/",
        "/twilio",
        "/twilio/../agents/turn",
        "//agents/turn",
    ]:
        assert client.get(path).status_code == 404, path
        assert client.post(path, json={}).status_code == 404, path


def test_twilio_requests_still_need_the_signature(voice_only):
    """Being public does not relax the signature check."""
    assert client.post("/twilio/voice", data={"From": OWNER}).status_code == 403


def test_a_refused_signature_is_explained_without_private_data(voice_only, caplog):
    """The log says what was wrong, and shows names, never values."""
    form = {"From": OWNER, "SpeechResult": "Ana Lopez", "AccountSid": "AC" + "0" * 28 + "9876"}
    assert client.post("/twilio/gather", data=form).status_code == 403
    assert "signature=missing" in caplog.text and "account_ending=9876" in caplog.text
    assert "SpeechResult" in caplog.text

    signed = RequestValidator("token").compute_signature(BASE + "/twilio/gather/", form)
    refused = client.post("/twilio/gather", data=form, headers={"X-Twilio-Signature": signed})
    assert refused.status_code == 403
    assert "signature=present algorithm=HMAC_SHA1 matches=['url_with_final_slash']" in caplog.text
    for private in (OWNER, "Ana Lopez", form["AccountSid"], signed):
        assert private not in caplog.text


def test_a_listed_phone_is_answered(voice_only):
    """The owner's call reaches the agent."""
    assert "<Gather" in _call(OWNER).text
    assert "<Gather" in _call(OWNER, "/twilio/gather", SpeechResult="What are your hours?").text


def test_any_other_phone_is_rejected_before_a_turn_runs(voice_only, monkeypatch, caplog):
    """A stranger gets no greeting, no answer and no model call, and
    the log does not show the number."""

    def no_turn(*args, **kwargs):
        raise AssertionError("a turn ran for a phone that is not listed")

    monkeypatch.setattr(main, "_run_turn", no_turn)
    assert _call(STRANGER).text.endswith("<Response><Reject/></Response>")
    spoken = _call(STRANGER, "/twilio/gather", SpeechResult="hello").text
    assert spoken.endswith("<Response><Hangup/></Response>")
    assert _call(STRANGER, "/twilio/sms", Body="hello").text.endswith("<Response></Response>")
    assert "not in TWILIO_ALLOWED_CALLERS" in caplog.text and STRANGER not in caplog.text


def test_an_empty_list_answers_nobody_in_the_public_service(voice_only):
    """Forgetting the list closes the service instead of opening it."""
    voice_only.twilio_allowed_callers = []
    assert "<Reject/>" in _call(OWNER).text


def test_the_startup_check_exists_only_in_the_voice_service(voice_only):
    """An image or a deployment without TWILIO_ONLY fails the check."""
    assert client.get("/twilio/health").status_code == 200
    voice_only.twilio_only = False
    assert client.get("/twilio/health").status_code == 404


def test_the_list_is_read_from_the_environment(monkeypatch):
    """Terraform sends the list as JSON."""
    monkeypatch.setenv("TWILIO_ONLY", "true")
    monkeypatch.setenv("TWILIO_ALLOWED_CALLERS", f'["{OWNER}"]')
    settings = Settings(_env_file=None)
    assert settings.twilio_only and settings.twilio_allowed_callers == [OWNER]


def test_terraform_makes_only_the_voice_service_public():
    """One public grant in the whole module, off by default, on a
    service that is voice-only and checked at startup."""
    module = Path(__file__).parent.parent / "infra" / "modules" / "gcp"
    code = {
        path.name: re.sub(r"(?m)^\s*#.*$", "", path.read_text(encoding="utf-8"))
        for path in module.glob("*.tf")
    }
    assert [name for name, text in code.items() if '"allUsers"' in text] == ["voice.tf"]
    voice = code["voice.tf"]
    assert re.search(r'TWILIO_ONLY\s+= "true"', voice) and '"/twilio/health"' in voice
    assert re.search(r"max_instance_count = 1\b", voice)
    switch = code["variables.tf"].split('"enable_twilio_voice"')[1].split("}")[0]
    assert re.search(r"default\s+= false", switch)
    key = code["variables.tf"].split('"enable_twilio_webhook_key"')[1]
    assert re.search(r"default\s+= false", key)


@pytest.fixture
def with_key(voice_only):
    """Switch the webhook key on, as for a trial account."""
    voice_only.twilio_webhook_key_enabled = True
    return voice_only


def _unsigned(url, phone=OWNER, **form):
    form = {"CallSid": "CA" + "8" * 32, "From": phone, "To": "+15559990000"} | form
    return client.post(url.removeprefix(BASE), data=form)


def test_a_trial_call_works_with_the_key_and_no_signature(with_key):
    """The whole call carries the key: each address in the reply has
    it, so the next answer is accepted too."""
    root = ElementTree.fromstring(_unsigned(twilio_url(with_key, "/twilio/voice")).text)
    action = root[0].get("action")
    assert action == twilio_url(with_key, "/twilio/gather") and "?key=" in action
    assert "<Gather" in _unsigned(action, SpeechResult="What are your hours?").text


def test_a_wrong_or_missing_key_is_refused(with_key):
    """No key, another key and a key from another service or token."""
    other_token = with_key.model_copy(update={"twilio_auth_token": "other"})
    other_service = with_key.model_copy(update={"public_base_url": "https://b.example.com"})
    refused = [twilio_url(s, "/twilio/voice") for s in (other_token, other_service)]
    refused[1] = refused[1].replace("https://b.example.com", BASE)
    for url in [*refused, "/twilio/voice", "/twilio/voice?key=", "/twilio/voice?key=%C3%B1"]:
        assert _unsigned(url).status_code == 403, url


def test_a_bad_signature_is_never_saved_by_the_key(with_key):
    """If a signature comes, it decides."""
    url = twilio_url(with_key, "/twilio/voice").removeprefix(BASE)
    refused = client.post(url, data={"From": OWNER}, headers={"X-Twilio-Signature": "bad"})
    assert refused.status_code == 403
    assert _call(OWNER).status_code == 200


def test_the_key_does_not_open_the_list_of_phones(with_key):
    """A stranger's call is rejected with the right key too."""
    assert "<Reject/>" in _unsigned(twilio_url(with_key, "/twilio/voice"), STRANGER).text


def test_the_key_works_only_in_the_voice_service_and_when_switched_on(with_key):
    """Off by default, and never in the main service."""
    url = twilio_url(with_key, "/twilio/voice")
    with_key.twilio_webhook_key_enabled = False
    assert _unsigned(url).status_code == 403
    assert twilio_url(with_key, "/twilio/voice") == BASE + "/twilio/voice"
    with_key.twilio_webhook_key_enabled, with_key.twilio_only = True, False
    assert _unsigned(url).status_code == 403


def test_the_key_does_not_reveal_the_token_nor_reach_the_app_log(with_key, caplog):
    """The refusal log has no address, so no key."""
    url = twilio_url(with_key, "/twilio/voice")
    assert with_key.twilio_auth_token not in url.split("key=")[1]
    _unsigned(url[:-1])
    app_log = " ".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("healthcare_ai_front_desk")
    )
    assert "signature=missing" in app_log and url.split("key=")[1][:20] not in app_log
