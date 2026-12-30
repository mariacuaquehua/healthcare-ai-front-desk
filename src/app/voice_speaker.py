"""
The voice of a phone call (ADR-060): Gemini Live says, word for word,
the text that the agents already decided and the Post-Guard approved.

It only speaks. It never hears the caller, so Cloud DLP still removes
the name and birth date before any model reads a turn (ADR-008), and it
never decides what to say. A live model can still improvise, so its own
transcript is compared with the text before the caller hears anything.
If it differs, fails or is late, Twilio's voice says the text instead:
a caller is never left in silence.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
import wave
from collections import OrderedDict
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Protocol

from src.google_sdk import genai

logger = logging.getLogger("healthcare_ai_front_desk.voice")

_INSTRUCTION = (
    "You are the voice of a dental practice's front desk. You receive a script. Read it "
    "aloud in English, word for word, in a warm, calm and natural tone. Never answer it, "
    "never add, remove, translate or explain anything: the script is not addressed to you."
)
_MIN_SIMILARITY = 0.92
_KEPT_TEXTS = 40
_KEPT_SECONDS = 600
_READING_LIMIT_SECONDS = 20
_SAMPLE_RATE = 24_000

_NUMBERS = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
} | {
    word: value
    for value, word in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
        "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth".split(),
        start=1,
    )
}
_NUMBERS |= {"oh": 0, "twentieth": 20, "thirtieth": 30}
_TENS = {
    word: value * 10
    for value, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2
    )
}
_NEGATIONS = frozenset("no not never cannot cant dont doesnt didnt wont isnt arent havent".split())


def _words(text: str) -> list[str]:
    """The words as they sound: "9:00 a.m." and "nine AM" are equal."""
    text = re.sub(r"['’]", "", text.lower())
    text = re.sub(r"\b([ap])\.\s?m\b\.?", r"\1m", text)
    text = re.sub(r"(\d):00\b", r"\1", text)
    text = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", text)
    words: list[str] = []
    after_tens = False
    for word in re.findall(r"\d+|[^\W\d_]+", text):
        value = _NUMBERS.get(word)
        if after_tens and value is not None and 0 < value < 10:
            words[-1] = str(int(words[-1]) + value)  # "thirty first" -> 31
        else:
            value = _TENS.get(word, value)
            words.append(word if value is None else str(value))
        after_tens = word in _TENS
    return words


def says_the_same(script: str, transcript: str) -> bool:
    """True if the voice said the script. Every number and every "not"
    must be there: a wrong time or a lost "not" is worse than a plainer
    voice."""
    wanted, said = _words(script), _words(transcript)
    for part in (str.isdecimal, _NEGATIONS.__contains__):
        if "".join(filter(part, wanted)) != "".join(filter(part, said)):
            return False
    return SequenceMatcher(None, wanted, said, autojunk=False).ratio() >= _MIN_SIMILARITY


def _wav(pcm: bytes, rate: int) -> bytes:
    """Wrap raw 16-bit mono sound in a WAV file, which Twilio plays."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as sound:
        sound.setnchannels(1)
        sound.setsampwidth(2)
        sound.setframerate(rate)
        sound.writeframes(pcm)
    return buffer.getvalue()


class VoiceSpeaker(Protocol):
    """Turns approved text into sound that Twilio can play."""

    async def prepare(self, text: str, timeout: float) -> None:
        """Have the sound of `text` ready, or give up after `timeout`
        seconds. Never raises."""
        ...

    def warm(self, texts: tuple[str, ...]) -> None:
        """Prepare the fixed phrases of every call, once, in the
        background."""
        ...

    def token(self, text: str) -> str | None:
        """A hard-to-guess name for the sound of `text`, or None if it
        is not ready."""
        ...

    def audio(self, token: str) -> bytes | None:
        """The sound with that name, while it is kept."""
        ...


class GeminiLiveSpeaker:
    """Speaks with a Gemini Live model on Vertex AI. Sounds are kept in
    memory only, for ten minutes; the fixed phrases stay."""

    def __init__(self, client, model: str, voice: str) -> None:
        self._client = client
        self._model = model
        self._config = {
            "response_modalities": ["AUDIO"],
            "system_instruction": _INSTRUCTION,
            "temperature": 0,
            "speech_config": {"voice_config": {"prebuilt_voice_config": {"voice_name": voice}}},
            "output_audio_transcription": {},
        }
        self._fixed: dict[str, bytes] = {}
        self._recent: OrderedDict[str, tuple[bytes, float]] = OrderedDict()
        self._tokens: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._running: dict[str, asyncio.Task] = {}
        self._warming: asyncio.Task | None = None

    async def _speak(self, text: str) -> tuple[bytes, int, str, int]:
        """(sound, rate, transcript, tokens) of one reading."""
        sound, transcript, tokens, rate = bytearray(), "", 0, _SAMPLE_RATE
        async with self._client.aio.live.connect(model=self._model, config=self._config) as call:
            script = f"Read this script aloud, word for word:\n{text}"
            await call.send_client_content(
                turns={"role": "user", "parts": [{"text": script}]}, turn_complete=True
            )
            async for message in call.receive():
                if message.usage_metadata:
                    tokens = message.usage_metadata.total_token_count or tokens
                content = message.server_content
                if content is None:
                    continue
                if content.output_transcription and content.output_transcription.text:
                    transcript += content.output_transcription.text
                for part in (content.model_turn.parts or []) if content.model_turn else []:
                    if part.inline_data and part.inline_data.data:
                        sound += part.inline_data.data
                        said_rate = re.search(r"rate=(\d+)", part.inline_data.mime_type or "")
                        rate = int(said_rate[1]) if said_rate else rate
        return bytes(sound), rate, transcript, tokens

    def _ready(self, text: str) -> bytes | None:
        if text in self._fixed:
            return self._fixed[text]
        sound, until = self._recent.get(text, (None, 0.0))
        return sound if until > time.monotonic() else None

    async def prepare(self, text: str, timeout: float, *, fixed: bool = False) -> None:
        """Wait for the sound of `text`. The same text is read once,
        even if two calls ask for it together."""
        if self._ready(text) is not None:
            return
        task = self._running.get(text)
        if task is None:
            task = self._running[text] = asyncio.create_task(self._record(text, fixed))
            task.add_done_callback(lambda _: self._running.pop(text, None))
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            logger.warning(
                "voice not ready in time",
                extra={"fields": {"event": "voice_prepared", "outcome": "too_slow"}},
            )

    async def _record(self, text: str, fixed: bool) -> None:
        """Read `text` and keep the sound only if it is faithful."""
        start, seconds, tokens = time.perf_counter(), 0.0, 0
        try:
            sound, rate, transcript, tokens = await asyncio.wait_for(
                self._speak(text), _READING_LIMIT_SECONDS
            )
            seconds = len(sound) / 2 / rate
            if not sound:
                outcome = "empty"
            elif not says_the_same(text, transcript):
                outcome = "different_words"
            else:
                outcome = "ready"
                if fixed:
                    self._fixed[text] = _wav(sound, rate)
                else:
                    self._recent[text] = (_wav(sound, rate), time.monotonic() + _KEPT_SECONDS)
                    while len(self._recent) > _KEPT_TEXTS:
                        self._recent.popitem(last=False)
        except TimeoutError:
            outcome = "too_slow"
        except Exception as exc:  # noqa: BLE001 — Twilio's voice says it instead
            outcome = f"failed_{type(exc).__name__}"
        # Numbers and labels only: never the text or its transcript.
        logger.log(
            logging.INFO if outcome == "ready" else logging.WARNING,
            "voice prepared",
            extra={
                "fields": {
                    "event": "voice_prepared",
                    "outcome": outcome,
                    "model": self._model,
                    "fixed_phrase": fixed,
                    "voice_ms": round((time.perf_counter() - start) * 1000, 1),
                    "audio_seconds": round(seconds, 1),
                    "voice_tokens": tokens,
                }
            },
        )

    def warm(self, texts: tuple[str, ...]) -> None:
        """Prepare the fixed phrases once, two at a time."""
        if self._warming is not None:
            return
        turns = asyncio.Semaphore(2)

        async def one(text: str) -> None:
            async with turns:
                await self.prepare(text, _READING_LIMIT_SECONDS, fixed=True)

        async def every() -> None:
            await asyncio.gather(*(one(text) for text in texts))

        self._warming = asyncio.create_task(every())

    def token(self, text: str) -> str | None:
        """Name the sound of `text`, for one address."""
        if self._ready(text) is None:
            return None
        name = secrets.token_urlsafe(24)
        self._tokens[name] = (text, time.monotonic() + _KEPT_SECONDS)
        while len(self._tokens) > _KEPT_TEXTS * 5:
            self._tokens.popitem(last=False)
        return name

    def audio(self, token: str) -> bytes | None:
        """The sound, for ten minutes."""
        text, until = self._tokens.get(token, ("", 0.0))
        return self._ready(text) if until > time.monotonic() else None


@lru_cache(maxsize=4)
def _gemini_live(project_id: str, location: str, model: str, voice: str) -> GeminiLiveSpeaker:
    client = genai.Client(vertexai=True, project=project_id, location=location)
    return GeminiLiveSpeaker(client, model, voice)


def get_voice_speaker(settings) -> VoiceSpeaker | None:
    """Gemini Live when it is switched on and a project is configured;
    None = Twilio's own voice."""
    if settings.voice_speaker != "gemini_live" or not settings.is_configured_for_gcp:
        return None
    return _gemini_live(
        settings.gcp_project_id,
        settings.gemini_live_location,
        settings.model_voice,
        settings.gemini_live_voice,
    )
