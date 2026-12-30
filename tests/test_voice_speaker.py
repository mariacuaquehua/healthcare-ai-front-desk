"""ADR-060: Gemini Live says what the agents decided, and Twilio's voice
says it whenever Gemini Live does not."""

import asyncio
import io
import json
import logging
import wave
from contextlib import asynccontextmanager
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from twilio.request_validator import RequestValidator

from front_desk_agent.utils.prompts import EMERGENCY_TEXT
from src.app.config import Settings, get_settings
from src.app.twilio_channels import VOICE_GREETING, build_twilio_router
from src.app.voice_speaker import GeminiLiveSpeaker, get_voice_speaker, says_the_same

BASE = "https://frontdesk.example.com"
REPLY = "I have Tuesday, March 31 at 9:00 AM. Which one works for you?"
SECOND = b"\0\0" * 24_000


class _Live:
    """A stand-in for the Live API: says the script, or what it is
    told."""

    def __init__(self, says=None, delay=0.0, error=None):
        self.scripts, self.configs = [], []
        self._says, self._delay, self._error = says, delay, error
        self.aio = SimpleNamespace(live=SimpleNamespace(connect=self._connect))

    @asynccontextmanager
    async def _connect(self, *, model, config):
        if self._error:
            raise self._error
        self.configs.append((model, config))
        script = ""

        async def send(*, turns, turn_complete):
            nonlocal script
            script = turns["parts"][0]["text"].split("\n", 1)[1]
            self.scripts.append(script)

        yield SimpleNamespace(send_client_content=send, receive=lambda: self._read(script))

    async def _read(self, script):
        await asyncio.sleep(self._delay)
        blob = SimpleNamespace(data=SECOND, mime_type="audio/pcm;rate=24000")
        said = script if self._says is None else self._says
        for turn, words in ((SimpleNamespace(inline_data=blob), None), (None, said)):
            yield SimpleNamespace(
                usage_metadata=SimpleNamespace(total_token_count=70),
                server_content=SimpleNamespace(
                    model_turn=SimpleNamespace(parts=[turn]) if turn else None,
                    output_transcription=SimpleNamespace(text=words) if words else None,
                ),
            )


def _speaker(**live):
    return GeminiLiveSpeaker(_Live(**live), "live-model", "Aoede")


@pytest.mark.parametrize(
    ("transcript", "same"),
    [
        (REPLY, True),
        ("I have Tuesday March thirty first at nine a.m. Which one works for you", True),
        ("I have Tuesday, March 31 at 10:00 AM. Which one works for you?", False),
        ("I have Tuesday, March 30 at 9:00 AM. Which one works for you?", False),
        (REPLY + " Take an aspirin and rest until then.", False),
        ("Sure! Tuesday works for me.", False),
        ("", False),
    ],
)
def test_only_the_approved_words_are_accepted(transcript, same):
    """Another way to write a number is fine; another number, or
    anything added, is not."""
    assert says_the_same(REPLY, transcript) is same


def test_a_lost_not_is_never_accepted():
    """One missing word can turn the meaning around."""
    text = "I do not have permission on file to text you, so please keep your number close."
    assert not says_the_same(text, text.replace(" not", ""))


@pytest.mark.parametrize(
    ("live", "outcome"),
    [
        ({}, "ready"),
        ({"says": "Hello, I am Gemini!"}, "different_words"),
        ({"delay": 1}, "too_slow"),
        ({"error": RuntimeError("404 retired: Ana")}, "failed_RuntimeError"),
    ],
)
def test_a_sound_is_kept_only_if_it_is_faithful(live, outcome, caplog):
    """Anything else leaves the text to Twilio's voice, and the log says
    why without the text."""
    speaker = _speaker(**live)
    with caplog.at_level(logging.INFO):
        asyncio.run(speaker.prepare(REPLY, timeout=0.2))
    assert caplog.records[-1].fields["outcome"] == outcome
    assert "Tuesday" not in str(caplog.records[-1].__dict__) and "Ana" not in caplog.text
    token = speaker.token(REPLY)
    assert (token is not None) is (outcome == "ready")
    if token:
        with wave.open(io.BytesIO(speaker.audio(token))) as sound:
            assert (sound.getframerate(), sound.getnframes()) == (24_000, 24_000)
    assert speaker.audio("guess") is None


def test_the_same_text_is_read_once():
    """A repeated question costs nothing."""
    speaker = _speaker()

    async def twice():
        await speaker.prepare(REPLY, 1)
        await speaker.prepare(REPLY, 1)

    asyncio.run(twice())
    assert len(speaker._client.scripts) == 1


@pytest.fixture
def call():
    """A phone call over a stand-in turn and a stand-in Live model."""

    def start(speaker, reply=REPLY, route="booking"):
        settings = Settings(
            _env_file=None,
            gcp_project_id="",
            twilio_auth_token="t",
            public_base_url=BASE,
            twilio_voice_mode="gather",
            twilio_only=True,
            twilio_allowed_callers=["+15550001234"],
        )
        app = FastAPI()
        result = SimpleNamespace(
            response_text=reply,
            route=route,
            booking_step=None,
            end_call=False,
            asks_patient_code=False,
            asks_identity=False,
        )
        app.include_router(
            build_twilio_router(lambda *args: result, speaker_for=lambda settings: speaker)
        )
        app.dependency_overrides[get_settings] = lambda: settings
        client = TestClient(app)

        def post(path, **form):
            form = {"CallSid": "CA1", "From": "+15550001234"} | form
            signature = RequestValidator("t").compute_signature(BASE + path, form)
            answer = client.post(path, data=form, headers={"X-Twilio-Signature": signature})
            return ElementTree.fromstring(answer.text)

        return client, post

    return start


def test_a_reply_is_played_with_the_voice_of_gemini_live(call):
    """Twilio gets the address of the sound, which needs no signature
    and cannot be guessed. The model gets the approved text only, never
    the caller's words."""
    speaker = _speaker()
    client, post = call(speaker)
    root = post("/twilio/gather", SpeechResult="I'm Ana Lopez, born March 14, 1990")
    address = root[0][0]
    assert address.tag == "Play" and "key=" not in address.text
    sound = client.get(address.text.removeprefix(BASE))
    assert sound.status_code == 200 and sound.headers["content-type"] == "audio/wav"
    assert sound.content[:4] == b"RIFF"
    assert client.get("/twilio/audio/guess").status_code == 404
    assert speaker._client.scripts == [REPLY]
    assert "Lopez" not in json.dumps(speaker._client.configs) and "1990" not in REPLY


@pytest.mark.parametrize("live", [{"says": "Hi!"}, {"error": RuntimeError("down")}])
def test_twilio_says_the_reply_when_gemini_live_does_not(call, live):
    """The caller always hears the approved text."""
    _, post = call(_speaker(**live))
    root = post("/twilio/gather", SpeechResult="hello")
    assert (root[0][0].tag, root[0][0].text) == ("Say", REPLY)


def test_an_emergency_never_waits_for_the_voice(call):
    """Without a recording ready, Twilio says it at once."""
    speaker = _speaker()
    _, post = call(speaker, EMERGENCY_TEXT, "emergency")
    root = post("/twilio/gather", SpeechResult="I can't breathe")
    assert (root[0].tag, root[0].text) == ("Say", EMERGENCY_TEXT)
    assert speaker._client.scripts == []


def test_the_startup_check_records_the_fixed_phrases_once(call):
    """The greeting and the emergency reply are ready before a call."""
    speaker = _speaker()
    client, post = call(speaker, EMERGENCY_TEXT, "emergency")
    with client:
        for _ in range(3):
            assert client.get("/twilio/health").status_code == 200
        assert post("/twilio/voice")[0][0].tag == "Play"
        assert post("/twilio/gather", SpeechResult="I can't breathe")[0].tag == "Play"
    assert speaker._client.scripts.count(VOICE_GREETING) == 1


def test_gemini_live_is_off_by_default_and_without_a_project():
    """Local runs and CI never call it."""
    assert get_voice_speaker(Settings(_env_file=None, gcp_project_id="p")) is None
    on = Settings(_env_file=None, gcp_project_id="", voice_speaker="gemini_live")
    assert get_voice_speaker(on) is None
