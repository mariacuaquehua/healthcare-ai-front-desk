"""Twilio webhooks: signatures, SMS and the ConversationRelay
WebSocket, and voice one answer at a time."""

import io
import json
import logging
import re
import threading
import uuid
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.datastructures import QueryParams
from starlette.requests import HTTPConnection
from starlette.websockets import WebSocketDisconnect
from twilio.request_validator import RequestValidator

from src.app.config import Settings, get_settings
from src.app.main import app
from src.app.twilio_channels import (
    GATHER_WAIT_SECONDS,
    GOODBYE_TEXT,
    VOICE_ERROR_TEXT,
    WAIT_TEXT,
    build_twilio_router,
    is_signed_by_twilio,
    sms_call_id,
    voice_call_uuid,
)
from src.observability.logging_context import StructuredJsonFormatter

TOKEN = "fake-test-token"
BASE = "https://frontdesk.example.com"
CALLER = "+15550001234"
client = TestClient(app)


@pytest.fixture
def configured():
    """Configure Twilio with a test token for the duration of a test."""
    settings = Settings(
        _env_file=None, gcp_project_id="", twilio_auth_token=TOKEN, public_base_url=BASE
    )
    app.dependency_overrides[get_settings] = lambda: settings
    yield settings
    app.dependency_overrides.clear()


def _post(path, form, token=TOKEN, client=client):
    signature = RequestValidator(token).compute_signature(BASE + path, form)
    return client.post(path, data=form, headers={"X-Twilio-Signature": signature})


def test_twilios_documented_example_is_accepted():
    """The request in Twilio's documentation passes the check, and not
    if one field changes."""
    form = {
        "CallSid": "CA1234567890ABCDE",
        "Caller": "+14158675309",
        "Digits": "1234",
        "From": "+14158675309",
        "To": "+18005551212",
    }
    url = "https://mycompany.com/myapp.php?foo=1&bar=2"
    signature = b"RSOYDt4T1cUTdK1PDd93/VVr8B8="
    request = HTTPConnection({"type": "http", "headers": [(b"x-twilio-signature", signature)]})
    assert is_signed_by_twilio("12345", url, form, request)
    assert not is_signed_by_twilio("12345", url, form | {"Digits": "9"}, request)


def _signed(url, form, algorithm=None, announced=None):
    """Post an SMS signed for `url`; returns the status."""
    signature = RequestValidator(TOKEN).compute_signature(url, QueryParams(form), algorithm)
    headers = {
        "X-Twilio-Signature": signature,
        "Content-Type": "application/x-www-form-urlencoded",
    }
    if announced:
        headers["X-Twilio-Webhooks-Signature-Settings"] = f"key=k1,algorithm={announced}"
    return client.post("/twilio/sms", content=form, headers=headers).status_code


def test_every_form_of_twilios_signature_is_accepted(configured):
    """A port in the signed URL, empty and repeated fields, and the
    newer algorithm are all valid."""
    form = "From=%2B15550001234&Body=&MediaUrl=b&MediaUrl=a"
    url = BASE + "/twilio/sms"
    assert _signed(url, form) == 200
    assert _signed("https://frontdesk.example.com:443/twilio/sms", form) == 200
    assert _signed(url, form, "HMAC_SHA256", "HMAC_SHA256") == 200


def test_a_signature_of_another_kind_is_refused(configured):
    """Another URL, another algorithm than announced or an unknown one
    never passes, nor does a request without signature."""
    form, url = "From=%2B15550001234&Body=", BASE + "/twilio/sms"
    assert _signed(BASE + "/twilio/voice", form) == 403
    assert _signed(url, form, "HMAC_SHA256") == 403
    assert _signed(url, form, announced="HMAC_MD5") == 403
    assert client.post("/twilio/sms", data={"From": CALLER}).status_code == 403


def test_webhooks_do_not_exist_until_twilio_is_configured():
    """The Twilio webhooks are off until Twilio is configured."""
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, twilio_auth_token="", public_base_url=""
    )
    try:
        assert client.post("/twilio/sms", data={"Body": "hi"}).status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_an_unsigned_message_is_refused(configured):
    """A message without a valid Twilio signature is refused."""
    assert _post("/twilio/sms", {"From": CALLER, "Body": "hi"}, token="wrong").status_code == 403


def test_a_text_gets_a_twiml_reply(configured):
    """An SMS gets its answer as TwiML."""
    response = _post(
        "/twilio/sms",
        {"From": CALLER, "To": "+15559990000", "Body": "I'd like to book an appointment"},
    )
    assert response.status_code == 200 and "xml" in response.headers["content-type"]
    assert "<Message>" in response.text and "reason for your visit" in response.text


def test_the_sms_session_key_does_not_reveal_the_number():
    """The session key hides the number and differs per practice."""
    assert CALLER[1:] not in sms_call_id("p", CALLER)
    assert sms_call_id("p", CALLER) != sms_call_id("q", CALLER)


def _relay_headers(token=TOKEN):
    return {
        "X-Twilio-Signature": RequestValidator(token).compute_signature(
            "wss://frontdesk.example.com/twilio/relay", {}
        )
    }


def test_a_voice_call_books_step_by_step_and_an_emergency_goes_to_a_person(configured):
    """A voice call can book, and an emergency goes to a person."""
    with client.websocket_connect("/twilio/relay", headers=_relay_headers()) as relay:
        relay.send_json({
            "type": "setup",
            "callSid": "CA" + "0" * 32,
            "from": CALLER,
            "to": "+15559990000",
        })
        relay.send_json({"type": "prompt", "voicePrompt": "I'd like to ", "last": False})
        relay.send_json({"type": "prompt", "voicePrompt": "book a cleaning", "last": True})
        assert "patient ID" in relay.receive_json()["token"]
        relay.send_json({"type": "prompt", "voicePrompt": "my face is swelling", "last": True})
        assert "receptionist" in relay.receive_json()["token"]
        end = relay.receive_json()
        assert end["type"] == "end" and "staff" in end["handoffData"]


def test_a_relay_call_hangs_up_after_a_goodbye(configured):
    """A goodbye ends the relay without a handoff, so Twilio hangs up
    instead of dialing staff."""
    with client.websocket_connect("/twilio/relay", headers=_relay_headers()) as relay:
        relay.send_json({"type": "setup", "callSid": "CA" + "a" * 32, "from": CALLER})
        relay.send_json({"type": "prompt", "voicePrompt": "that's all, bye", "last": True})
        assert relay.receive_json()["token"].endswith("Goodbye.")
        assert relay.receive_json() == {"type": "end"}
    ended = _post("/twilio/voice/ended", {"CallSid": "CA" + "a" * 32}).text
    assert "<Hangup/>" in ended and "<Say>" not in ended and "<Dial>" not in ended


def test_an_unsigned_relay_is_refused(configured):
    """A voice connection without a valid signature is refused."""
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/twilio/relay", headers=_relay_headers("wrong")):
            pass


@pytest.fixture
def gather(configured):
    """Switch voice to one answer at a time."""
    configured.twilio_voice_mode = "gather"
    configured.twilio_speech_hints = "Ana Lopez"
    return configured


def _say(text, call="CA" + "1" * 32, **form):
    """One spoken answer; returns the TwiML of the reply."""
    form = {"CallSid": call, "From": CALLER, "To": "+15559990000", "SpeechResult": text} | form
    response = _post("/twilio/gather", form)
    assert response.status_code == 200
    return response.text


def _press(keys, call="CA" + "1" * 32):
    """The keys pressed; returns the TwiML of the reply."""
    form = {"CallSid": call, "From": CALLER, "To": "+15559990000", "Digits": keys}
    return _post("/twilio/gather", form).text


def _stub_client(settings, run_turn, wait=GATHER_WAIT_SECONDS):
    """A client of the Twilio endpoints over a stand-in turn."""
    stub = FastAPI()
    stub.include_router(build_twilio_router(run_turn, gather_wait_seconds=wait))
    stub.dependency_overrides[get_settings] = lambda: settings
    return TestClient(stub)


def _reply(text="Hello", route="faq"):
    return SimpleNamespace(
        response_text=text,
        route=route,
        booking_step=None,
        end_call=False,
        asks_patient_code=False,
        asks_identity=False,
    )


def test_voice_uses_conversation_relay_unless_configured(configured):
    """ConversationRelay stays the default voice mode."""
    twiml = _post("/twilio/voice", {"From": CALLER}).text
    assert "<ConversationRelay" in twiml and "<Gather" not in twiml


def test_gather_greets_discloses_the_ai_and_ends_in_silence(gather):
    """The call opens with the AI notice; silence is asked once more."""
    root = ElementTree.fromstring(_post("/twilio/voice", {"From": CALLER}).text)
    assert [node.tag for node in root] == ["Gather", "Gather", "Say", "Hangup"]
    assert "AI assistant" in root[0][0].text and root[2].text == GOODBYE_TEXT
    assert root[0].get("action") == BASE + "/twilio/gather"
    assert root[0].get("hints") == "Ana Lopez"
    # The caller waits for it in every turn, so the least possible.
    assert root[0].get("speechTimeout") == "1"


def test_gather_books_a_visit_one_answer_at_a_time(gather):
    """A whole booking works through spoken answers, and the call ends
    once it is written."""
    assert "reason for your visit" in _say("I'd like to book an appointment")
    asked = ElementTree.fromstring(_say("a checkup"))
    assert "patient ID" in asked[0][0].text
    # Both prompts take the keys or the voice; the rest, only the voice.
    for gather_verb in asked.findall("Gather"):
        assert gather_verb.get("input") == "dtmf speech" and gather_verb.get("finishOnKey") == "#"
    offered = ElementTree.fromstring(_press("40718263"))
    assert "I have " in offered[0][0].text and offered[0].get("input") == "speech"
    assert "Shall I book it?" in _say("the first one")
    root = ElementTree.fromstring(_say("yes, please"))
    # The call stays open until the caller needs nothing else.
    assert "You're booked" in root[0][0].text and root[0].get("input") == "speech"
    assert "reservation number" in _say("could you repeat that?")
    last = ElementTree.fromstring(_say("no, thank you"))
    assert [node.tag for node in last] == ["Say", "Hangup"]
    assert last[0].text.endswith("Goodbye.")


def test_a_caller_without_the_code_is_identified_by_voice(gather):
    """The keypad still works while the name is asked, and silence does
    not ask for the code again."""
    call = "CA" + "e" * 32
    _say("I'd like to book a cleaning", call)
    asked = ElementTree.fromstring(_say("I don't have it", call))
    assert "full name and your date of birth" in asked[0][0].text
    assert asked[0].get("input") == "dtmf speech" and "patient ID" not in asked[1][0].text
    # A name with a birth date is said with pauses.
    assert [verb.get("speechTimeout") for verb in asked.findall("Gather")] == ["2", "2"]
    assert "I found your record" in _say("Ana Lopez, March 14, 1990", call)


def test_an_emergency_can_be_said_while_the_code_is_asked(gather):
    """The keypad never closes the microphone."""
    call = "CA" + "c" * 32
    assert 'input="dtmf speech"' in _say("I'd like to book a cleaning", call)
    assert "911" in _say("I can't breathe", call)


def test_a_key_that_is_not_a_digit_asks_for_the_code_again(gather):
    """Only # or * brings no code, and runs no turn."""
    calls = []
    stub = _stub_client(gather, lambda *args: calls.append(args))
    twiml = _post("/twilio/gather", {"CallSid": "CA4", "Digits": "*"}, client=stub).text
    assert "patient ID" in twiml and 'input="dtmf speech"' in twiml and calls == []


def test_the_relay_takes_the_code_key_by_key(configured):
    """ConversationRelay sends one message per key; keys pressed before
    the code is asked are ignored."""
    assert 'dtmfDetection="true"' in _post("/twilio/voice", {"From": CALLER}).text
    with client.websocket_connect("/twilio/relay", headers=_relay_headers()) as relay:
        relay.send_json({"type": "setup", "callSid": "CA" + "d" * 32, "from": CALLER})
        relay.send_json({"type": "dtmf", "digit": "9"})
        relay.send_json({"type": "prompt", "voicePrompt": "book a cleaning", "last": True})
        assert "patient ID" in relay.receive_json()["token"]
        for key in "407#":
            relay.send_json({"type": "dtmf", "digit": key})
        assert "doesn't have 8 digits" in relay.receive_json()["token"]
        for key in "40718263":
            relay.send_json({"type": "dtmf", "digit": key})
        assert "I found your record" in relay.receive_json()["token"]


def test_gather_passes_a_caller_who_asks_for_a_person_mid_booking(gather):
    """The agent said it would connect them, so it stops listening."""
    gather.staff_phone_number = "+15550007777"
    call = "CA" + "b" * 32
    _say("I'd like to book a cleaning", call)
    twiml = _say("can I talk to a real person?", call)
    assert "<Dial>+15550007777</Dial>" in twiml and "<Gather" not in twiml


def test_gather_emergency_is_spoken_in_full_and_ends_the_call(gather):
    """An emergency reply is not interruptible, then the call ends."""
    root = ElementTree.fromstring(_say("my face is swelling and I can't breathe", "CA" + "2" * 32))
    assert [node.tag for node in root] == ["Say", "Say", "Hangup"]
    assert "This is a demo" in root[0].text and "receptionist" in root[0].text
    # Nobody is promised, and a real emergency is told what to do.
    assert "No one can answer" in root[1].text and "911" in root[1].text
    assert "call you back" not in root[1].text and "stay on the line" not in root[0].text


def test_an_emergency_is_transferred_when_a_staff_number_is_set(gather):
    """The next step that the agent announces does happen."""
    gather.staff_phone_number = "+15550007777"
    root = ElementTree.fromstring(_say("I can't breathe", "CA" + "6" * 32))
    assert [node.tag for node in root] == ["Say", "Dial"]
    assert "receptionist" in root[0].text and root[1].text == "+15550007777"


def test_the_greeting_gives_every_notice_once(gather):
    """An AI, a demo, a transcript and no real data; no later reply
    repeats it."""
    call = "CA" + "7" * 32
    greeting = _post("/twilio/voice", {"From": CALLER, "CallSid": call}).text
    for notice in ("AI assistant", "demo", "transcribed", "real personal or medical"):
        assert greeting.count(notice) == 1
    assert "AI assistant" not in _say("what are your hours?", call)


def test_gather_dials_staff_when_a_number_is_set(gather):
    """With a staff number, a handoff dials it."""
    gather.staff_phone_number = "+15550007777"
    twiml = _say("I need to cancel my appointment", "CA" + "3" * 32)
    assert "<Dial>+15550007777</Dial>" in twiml


def test_gather_without_speech_asks_again_and_runs_no_turn(gather):
    """An empty answer runs no turn."""
    calls = []
    stub = _stub_client(gather, lambda *args: calls.append(args))
    twiml = _post("/twilio/gather", {"CallSid": "CA4", "SpeechResult": " "}, client=stub).text
    assert "<Gather" in twiml and calls == []


def test_the_voice_is_named_in_everything_twilio_says(gather):
    """One voice for the whole call. Without a name, the account's."""
    call = "CA" + "8" * 32
    assert "voice=" not in _say("what are your hours?", call)
    gather.twilio_voice = "Google.en-US-Chirp3-HD-Aoede"
    for twiml in (_say("I'd like to book a cleaning", call), _say("I can't breathe", call)):
        spoken = list(ElementTree.fromstring(twiml).iter("Say"))
        assert len(spoken) > 1
        assert {verb.get("voice") for verb in spoken} == {gather.twilio_voice}


def test_a_voice_name_cannot_break_the_answer_to_twilio():
    """Only letters, numbers, dots and dashes."""
    with pytest.raises(ValueError):
        Settings(_env_file=None, twilio_voice='x"><Dial>')


def test_the_wait_and_the_requests_of_a_call_are_logged(gather, caplog):
    """An answer that is not slow uses one request."""
    call = "CA" + "9" * 32
    with caplog.at_level(logging.INFO):
        _post("/twilio/voice", {"From": CALLER, "CallSid": call})
        _say("I'd like to book a cleaning", call)
        _press("40718263", call)
    lines = [getattr(record, "fields", {}) for record in caplog.records]
    replies = [line for line in lines if line.get("event") == "reply_sent"]
    assert [line["requests"] for line in replies] == [2, 3]
    assert all(set(line) == {"event", "reply_ms", "requests"} for line in replies)


def test_a_slow_turn_runs_once_and_its_reply_is_collected_later(gather):
    """A slow turn makes the caller wait and is never run twice."""
    release, calls = threading.Event(), []

    def slow(*args):
        calls.append(args)
        release.wait(5)
        return _reply("We open at 8 & close at 5")

    form = {"CallSid": "CA5", "From": CALLER, "SpeechResult": "hours?"}
    with _stub_client(gather, slow, wait=0.05) as stub:
        first = _post("/twilio/gather", form, client=stub).text
        assert WAIT_TEXT in first
        url = re.search(r"<Redirect>(.*)</Redirect>", first).group(1).removeprefix(BASE)
        assert WAIT_TEXT in _post(url, form, client=stub).text
        # Another call cannot collect this turn's reply.
        assert VOICE_ERROR_TEXT in _post(url, form | {"CallSid": "CA6"}, client=stub).text.replace(
            "&apos;", "'"
        )
        release.set()
        for _ in range(100):
            last = _post(url, form, client=stub).text
            if WAIT_TEXT not in last:
                break
    assert "We open at 8 &amp; close at 5" in last and "<Gather" in last
    assert len(calls) == 1


def test_gather_hands_a_failed_turn_to_a_person(gather):
    """A failing turn is never silence: a person takes over."""

    def broken(*args):
        raise RuntimeError("model down")

    form = {"CallSid": "CA7", "SpeechResult": "hi"}
    twiml = _post("/twilio/gather", form, client=_stub_client(gather, broken)).text
    assert VOICE_ERROR_TEXT in twiml and twiml.endswith("<Hangup/></Response>")


@pytest.mark.parametrize("direction", ["inbound", "outbound-api"])
def test_gather_knows_who_the_caller_is_in_both_directions(gather, direction):
    """The caller is the person, even if Twilio placed the call."""
    practice, seen = "+15559990000", []
    gather.twilio_practices = {practice: "acme-dental"}
    ends = {"From": CALLER, "To": practice}
    if direction != "inbound":
        ends = {"From": practice, "To": CALLER}

    def turn(*args):
        seen.append(args)
        return _reply()

    form = {"CallSid": "CA8", "SpeechResult": "hi", "Direction": direction} | ends
    _post("/twilio/gather", form, client=_stub_client(gather, turn))
    assert seen == [("acme-dental", "hi", CALLER, "CA8", "voice", "")]


def test_gather_refuses_unsigned_requests(gather):
    """Both gather endpoints need a valid Twilio signature."""
    for path in ("/twilio/gather", "/twilio/gather/wait?turn=x"):
        assert _post(path, {"CallSid": "CA9"}, token="wrong").status_code == 403


def _lines(caplog):
    """The lines as they reach Cloud Logging."""
    return [json.loads(StructuredJsonFormatter().format(record)) for record in caplog.records]


@pytest.mark.parametrize(("sent", "logged"), [("0.8731", 0.87), ("", None), ("nan?", None)])
def test_speech_is_logged_in_numbers_only(gather, caplog, sent, logged):
    """The words are counted, not written."""
    stub = _stub_client(gather, lambda *args: _reply())
    form = {"CallSid": "CA8", "SpeechResult": "March fourteenth nineteen ninety"}
    with caplog.at_level(logging.INFO):
        _post("/twilio/gather", form | {"Confidence": sent}, client=stub)
    line = next(line for line in _lines(caplog) if line.get("event") == "speech_received")
    assert (line["words"], line["confidence"]) == (4, logged)
    assert "fourteenth" not in caplog.text and "CA8" not in json.dumps(line)


@pytest.fixture
def log_lines():
    """Every line the app writes, formatted while the request runs, as
    Cloud Logging receives it."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(StructuredJsonFormatter())
    app_logger = logging.getLogger("healthcare_ai_front_desk")
    app_logger.addHandler(handler)
    yield lambda: [json.loads(line) for line in stream.getvalue().splitlines()]
    app_logger.removeHandler(handler)


def test_one_uuid_follows_a_call_from_its_first_request(gather, log_lines):
    """Start, speech, keypad and telemetry can be read as one story,
    and another call has another UUID. The code is not in it."""
    first, second = "CA" + "8" * 32, "CA" + "9" * 32
    _post("/twilio/voice", {"CallSid": first, "From": CALLER})
    _say("I'd like to book a cleaning", call=first)
    _press("40718263", call=first)
    lines = log_lines()
    events = [line.get("event") for line in lines]
    assert events[0] == "call_started" and events.count("speech_received") == 1
    assert {"keys_received", "patient_lookup", "turn_telemetry"} <= set(events)
    assert {line.get("call_uuid") for line in lines} == {voice_call_uuid(first)}
    assert uuid.UUID(voice_call_uuid(first)) != uuid.UUID(voice_call_uuid(second))
    assert first not in json.dumps(lines) and "40718263" not in json.dumps(lines)


def test_a_refused_call_has_its_uuid_too(gather, log_lines):
    """A bad signature can be matched to the call that sent it."""
    assert _post("/twilio/voice", {"CallSid": "CA7"}, token="wrong").status_code == 403
    assert [line["call_uuid"] for line in log_lines()] == [voice_call_uuid("CA7")]


def test_the_relay_and_the_web_chat(configured, log_lines):
    """A ConversationRelay call has a UUID; the chat, which is not a
    call, does not."""
    with client.websocket_connect("/twilio/relay", headers=_relay_headers()) as relay:
        relay.send_json({"type": "setup", "callSid": "CA6", "from": CALLER})
        relay.send_json({"type": "prompt", "voicePrompt": "What are your hours?", "last": True})
        relay.receive_json()
    lines = log_lines()
    assert lines and {line.get("call_uuid") for line in lines} == {voice_call_uuid("CA6")}
    client.post("/agents/turn", json={"caller_text": "hours?", "practice_id": "demo-practice"})
    assert "call_uuid" not in log_lines()[-1]


def test_a_call_says_it_is_an_ai_only_in_the_greeting(gather):
    """The greeting says it once; no reply of the call repeats it."""
    greeting = _post("/twilio/voice", {"CallSid": "CA" + "3" * 32, "From": CALLER}).text
    assert greeting.count("AI assistant") == 1
    for text in ("What are your hours?", "I'd like to book a cleaning", "hmm"):
        assert "AI assistant" not in _say(text, call="CA" + "3" * 32)


def test_the_relay_says_it_is_an_ai_only_in_the_greeting(configured):
    """ConversationRelay has the same greeting, so the same rule."""
    form = {"CallSid": "CA31", "From": CALLER}
    assert _post("/twilio/voice", form).text.count("AI assistant") == 1
    with client.websocket_connect("/twilio/relay", headers=_relay_headers()) as relay:
        relay.send_json({"type": "setup", "callSid": "CA31", "from": CALLER})
        relay.send_json({"type": "prompt", "voicePrompt": "What are your hours?", "last": True})
        assert "AI assistant" not in relay.receive_json()["token"]


def test_a_text_conversation_says_it_is_an_ai_in_its_first_reply_only(configured):
    """Texts have no greeting, so the first reply says it."""
    form = {"From": "+15550007788", "To": "+15559990000", "Body": "What are your hours?"}
    assert "AI assistant" in _post("/twilio/sms", form).text
    assert "AI assistant" not in _post("/twilio/sms", form).text
