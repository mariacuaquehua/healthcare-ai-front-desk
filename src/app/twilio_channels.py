"""
Twilio channels: SMS/WhatsApp webhooks and real-time voice.

    POST /twilio/sms          message in, TwiML <Message> out
    POST /twilio/voice        call in, TwiML with ConversationRelay
    WS   /twilio/relay        ConversationRelay: caller speech as text,
                              reply text out (Twilio does speech)
    POST /twilio/voice/ended  after the relay: dial staff, or hang up
    POST /twilio/gather       TWILIO_VOICE_MODE=gather: one spoken
                              answer or the keypad's code in,
                              the reply as TwiML out
    POST /twilio/gather/wait  the reply of a turn that was still running
    GET  /twilio/audio/...    the sound of a reply said by Gemini Live
    GET  /twilio/health       startup check of the voice-only service

Every Twilio request must carry a valid X-Twilio-Signature, the
WebSocket handshake included. Without TWILIO_AUTH_TOKEN and
PUBLIC_BASE_URL the endpoints answer 404. Each turn goes through the
same `run_turn` as /agents/turn, so rate limits, budgets, telemetry and
the graph are identical on every channel. With TWILIO_ALLOWED_CALLERS,
any other phone is turned away before a turn runs (ADR-052). A trial
account sends no signature: only then, and only if it is switched on,
a secret key in the URL takes its place (ADR-053).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections import OrderedDict
from typing import Callable, Literal, Mapping
from urllib.parse import urlencode
from xml.sax.saxutils import escape, quoteattr

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import QueryParams
from starlette.requests import HTTPConnection
from twilio.request_validator import (
    SIGNATURE_HEADER,
    SIGNATURE_SETTINGS_HEADER,
    RequestValidator,
    get_signature_algorithm,
)

from front_desk_agent.utils.prompts import EMERGENCY_TEXT
from src.app.call_session import call_ref
from src.app.config import Settings, get_settings
from src.app.voice_speaker import VoiceSpeaker, get_voice_speaker
from src.booking.patient_code import CODE_LENGTH
from src.observability.logging_context import set_call_uuid

logger = logging.getLogger("healthcare_ai_front_desk.twilio")

DEFAULT_PRACTICE = "demo-practice"
BUSY_TEXT = "We're receiving a lot of messages right now. Please try again in a minute."
VOICE_ERROR_TEXT = "I'm sorry, something went wrong. Let me connect you with a member of our team."

# The only time a call says that it is an AI (ADR-058), a demo, and
# transcribed (ADR-065): keep it here.
VOICE_GREETING = (
    "Hi, this is an AI assistant in a demo, not a real clinic. This call is transcribed, "
    "so please don't share real personal or medical information. How can I help?"
)
WAIT_TEXT = "One moment, please."
SILENCE_TEXT = "Sorry, I didn't hear you. Could you say that again?"
CODE_SILENCE_TEXT = (
    "Sorry, I didn't get your patient ID. Please enter it on your phone's keypad, followed by "
    'the pound key, or say "I don\'t have it".'
)
GOODBYE_TEXT = "I still can't hear you, so I'll hang up now. Please call us again."
# A person should take over, and no staff number is set (ADR-065).
NO_STAFF_TEXT = (
    "No one can answer in this demo, so I'll hang up now. If this is a real emergency, "
    "call 911. Goodbye."
)
# Said in many calls, so Gemini Live reads them once, at startup. The
# emergency reply is here because it must never wait for a voice.
FIXED_PHRASES = (
    VOICE_GREETING,
    EMERGENCY_TEXT,
    SILENCE_TEXT,
    CODE_SILENCE_TEXT,
    WAIT_TEXT,
    GOODBYE_TEXT,
    VOICE_ERROR_TEXT,
    NO_STAFF_TEXT,
)
# Twilio waits 5 seconds for the greeting.
GREETING_WAIT_SECONDS = 2.5
# A trial account drops the call if TwiML takes 5 seconds; the rest is
# for the network.
GATHER_WAIT_SECONDS = 3.5
# Time to find the code, and between two keys.
KEYPAD_WAIT_SECONDS = 10
_MAX_KEYS = 20
_MAX_PENDING_TURNS = 100

# Makes the UUIDs of this app's calls different from anyone else's.
_CALL_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "healthcare-ai-front-desk/twilio-call")

# (practice_id, text, phone, call_id, channel, keypad digits) -> the
# turn's response
RunTurn = Callable[[str, str, str, str, str, str], object]
# What a voice call does after a reply. "keypad": the patient code was
# asked, so listen to the keys too. "identity": the name was asked, and
# the keys still work.
Ending = Literal["listen", "keypad", "identity", "hang_up", "staff"]
# Text -> the TwiML that says it.
Say = Callable[[str], str]


def _signature_algorithm(connection: HTTPConnection) -> str:
    """HMAC_SHA1 unless Twilio announces another one."""
    return get_signature_algorithm(connection.headers.get(SIGNATURE_SETTINGS_HEADER))


def is_signed_by_twilio(
    auth_token: str, url: str, params: Mapping[str, str], connection: HTTPConnection
) -> bool:
    """Check the signature with Twilio's own validator, which also
    tries the URL with and without the port."""
    return RequestValidator(auth_token).validate(
        url,
        params,
        connection.headers.get(SIGNATURE_HEADER, ""),
        _signature_algorithm(connection),
    )


def _uses_webhook_key(settings: Settings) -> bool:
    """Only in the voice-only service, which also has a list of
    allowed phones."""
    return settings.twilio_only and settings.twilio_webhook_key_enabled


def _webhook_key(settings: Settings) -> str:
    """Made from the auth token, which it does not reveal, so there is
    no second secret to keep. A new token gives a new key."""
    return hmac.new(
        settings.twilio_auth_token.encode(),
        f"twilio-webhook-key:{settings.public_base_url.rstrip('/')}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _has_webhook_key(settings: Settings, request: Request) -> bool:
    """True for an unsigned request with the right key. A signature
    that is present always decides."""
    if not _uses_webhook_key(settings) or SIGNATURE_HEADER in request.headers:
        return False
    return hmac.compare_digest(
        request.query_params.get("key", "").encode(), _webhook_key(settings).encode()
    )


def twilio_url(settings: Settings, path: str, **query: str) -> str:
    """The address Twilio must call, with the key when it is in use."""
    if _uses_webhook_key(settings):
        query["key"] = _webhook_key(settings)
    url = settings.public_base_url.rstrip("/") + path
    return f"{url}?{urlencode(query)}" if query else url


def voice_call_uuid(call_sid: str) -> str:
    """The UUID of a phone call, for the logs. Made from Twilio's call
    SID, which comes in every request of the call: the same call always
    has the same UUID, with nothing to store, and the SID stays out of
    the logs."""
    return str(uuid.uuid5(_CALL_NAMESPACE, call_sid))


def sms_call_id(practice_id: str, phone_number: str) -> str:
    """A text conversation has no call SID: one session per caller,
    which ends after the usual idle time."""
    return "sms-" + hashlib.sha256(f"{practice_id}:{phone_number}".encode()).hexdigest()[:32]


def _twiml(body: str) -> Response:
    return Response(
        f'<?xml version="1.0" encoding="UTF-8"?><Response>{body}</Response>',
        media_type="application/xml",
    )


def hands_off(result) -> bool:
    """True when the reply told the caller that a person takes over."""
    step = result.booking_step or ""
    return (
        result.route in ("emergency", "handoff")
        or step == "caller_exit"
        or step.startswith("handoff")
    )


def _ending(result) -> Ending:
    """How the call goes on after the reply. A person always wins over
    hanging up."""
    if hands_off(result):
        return "staff"
    if result.end_call:
        return "hang_up"
    if result.asks_identity:
        return "identity"
    return "keypad" if result.asks_patient_code else "listen"


def _twilio_says(text: str, voice: str = "") -> str:
    """Twilio makes the sound while it speaks, so nothing waits."""
    named = f" voice={quoteattr(voice)}" if voice else ""
    return f"<Say{named}>{escape(text)}</Say>"


def _voice(settings: Settings, speaker: VoiceSpeaker | None) -> Say:
    """Play the sound of a text if it is ready; if not, Twilio's own
    voice says it. The address needs no signature: nobody can guess it,
    and it stops working after ten minutes."""

    def say(text: str) -> str:
        token = speaker.token(text) if speaker is not None else None
        if token is None:
            return _twilio_says(text, settings.twilio_voice)
        base = settings.public_base_url.rstrip("/")
        return f"<Play>{escape(f'{base}/twilio/audio/{token}')}</Play>"

    return say


def _end_of_call(settings: Settings, person_takes_over: bool, say: Say) -> str:
    """TwiML that ends the agent's part: dial staff, or hang up."""
    if not person_takes_over:
        return "<Hangup/>"
    if settings.staff_phone_number:
        return f"<Dial>{escape(settings.staff_phone_number)}</Dial>"
    return say(NO_STAFF_TEXT) + "<Hangup/>"


def _digits(keys: str) -> str:
    """Only the numbers pressed, without * or #."""
    return re.sub(r"[^0-9]", "", keys)[:_MAX_KEYS]


def _ask(settings: Settings, text: str, say: Say, ending: Ending = "listen") -> str:
    """TwiML that says `text` and listens; after one more try in
    silence, it says goodbye. All in one document: a trial account
    allows ten requests per call. Asking who is calling, it takes the
    patient code or speech, whichever comes first: an emergency can
    always be said. The pound key ends the code; without it, the wait
    does."""
    listens_to = 'input="speech"'
    if ending in ("keypad", "identity"):
        listens_to = f'input="dtmf speech" finishOnKey="#" timeout="{KEYPAD_WAIT_SECONDS}"'
    pause = settings.twilio_speech_timeout
    if ending == "identity":
        pause = settings.twilio_identity_speech_timeout

    def listen(prompt: str) -> str:
        action = twilio_url(settings, "/twilio/gather")
        hints = settings.twilio_speech_hints
        return (
            f'<Gather {listens_to} speechTimeout="{pause}"'
            f" action={quoteattr(action)}"
            + (f" hints={quoteattr(hints)}" if hints else "")
            + f">{say(prompt)}</Gather>"
        )

    silence = CODE_SILENCE_TEXT if ending == "keypad" else SILENCE_TEXT
    return listen(text) + listen(silence) + say(GOODBYE_TEXT) + "<Hangup/>"


def _log_speech(practice_id: str, call_id: str, text: str, confidence: str = "") -> None:
    """What Twilio's speech recognition returned, in numbers only: how
    many words, and how sure it is (0 to 1). Silence sends no request,
    so then there is no line."""
    try:
        sure = round(float(confidence), 2)
    except ValueError:
        sure = None
    logger.info(
        "speech received",
        extra={
            "fields": {
                "event": "speech_received",
                "call_ref": call_ref(practice_id, call_id),
                "words": len(text.split()),
                "confidence": sure,
            }
        },
    )


def _log_keys(practice_id: str, call_id: str, digits: str) -> None:
    """How many keys were pressed, never which ones."""
    logger.info(
        "keys received",
        extra={
            "fields": {
                "event": "keys_received",
                "call_ref": call_ref(practice_id, call_id),
                "digits": len(digits),
            }
        },
    )


def _log_reply(started: float, requests: int) -> None:
    """How long the caller waited for this reply, from the moment that
    Twilio sent the answer, and how many requests the call has used: a
    trial account allows ten."""
    logger.info(
        "reply sent",
        extra={
            "fields": {
                "event": "reply_sent",
                "reply_ms": round((time.perf_counter() - started) * 1000, 1),
                "requests": requests,
            }
        },
    )


def _voice_parties(form: dict[str, str]) -> tuple[str, str]:
    """(caller, practice number). In a call that Twilio places for us,
    the caller is the number dialed."""
    if form.get("Direction", "").startswith("outbound"):
        return form.get("To", ""), form.get("From", "")
    return form.get("From", ""), form.get("To", "")


def _is_allowed(settings: Settings, form: dict[str, str]) -> bool:
    """Whether this phone may use the service. The voice-only service
    is public, so there an empty list allows nobody."""
    if not settings.twilio_allowed_callers:
        return not settings.twilio_only
    if _voice_parties(form)[0] in settings.twilio_allowed_callers:
        return True
    logger.warning("contact refused: the phone is not in TWILIO_ALLOWED_CALLERS")
    return False


def _log_refused_signature(
    connection: HTTPConnection, token: str, url: str, params: Mapping[str, str]
) -> None:
    """Say why a signature did not match, for the owner to fix the
    setup. Names only: no phone, speech, token or signature. Anyone can
    send these requests, so what is logged is cut short."""
    signed_instead = {
        "url_without_parameters": (url, {}),
        "url_with_final_slash": (url + "/", params),
        "http_url": (url.replace("https://", "http://", 1), params),
    }
    matches = [
        name
        for name, (other_url, other_params) in signed_instead.items()
        if is_signed_by_twilio(token, other_url, other_params, connection)
    ]
    logger.warning(
        "Twilio signature refused: signature=%s algorithm=%s matches=%s account_ending=%s "
        "fields=%s headers=%s",
        "present" if connection.headers.get(SIGNATURE_HEADER) else "missing",
        _signature_algorithm(connection)[:20],
        matches or "none",
        params.get("AccountSid", "")[-4:] or "none",
        [name[:40] for name in sorted(params)[:60]],
        [name[:40] for name in sorted(connection.headers.keys())[:40]],
    )


async def _signed_form(
    request: Request, settings: Settings = Depends(get_settings)
) -> dict[str, str]:
    if not (settings.twilio_auth_token and settings.public_base_url):
        raise HTTPException(status_code=404)
    # request.form() would need python-multipart. QueryParams reads the
    # same format and keeps empty and repeated fields, which are signed.
    form = QueryParams((await request.body()).decode())
    # Before the signature check, so a refused call can be found too.
    if form.get("CallSid"):
        set_call_uuid(voice_call_uuid(form["CallSid"]))
    url = settings.public_base_url.rstrip("/") + request.url.path
    if request.url.query:
        url += f"?{request.url.query}"
    signed = is_signed_by_twilio(settings.twilio_auth_token, url, form, request)
    if not signed and not _has_webhook_key(settings, request):
        _log_refused_signature(request, settings.twilio_auth_token, url, form)
        raise HTTPException(status_code=403, detail="invalid Twilio signature")
    return dict(form)


def build_twilio_router(
    run_turn: RunTurn,
    gather_wait_seconds: float = GATHER_WAIT_SECONDS,
    speaker_for: Callable[[Settings], VoiceSpeaker | None] = get_voice_speaker,
) -> APIRouter:
    """Return the Twilio endpoints, which run `run_turn`."""
    router = APIRouter(prefix="/twilio", tags=["twilio"])
    # Turns of "gather" calls that are still running, by (call, turn).
    # In this process only: ADR-047 allows one app instance.
    pending: OrderedDict[tuple[str, str], asyncio.Task] = OrderedDict()
    # When each of those turns started, and the requests of each call.
    started: OrderedDict[tuple[str, str], float] = OrderedDict()
    request_counts: OrderedDict[str, int] = OrderedDict()

    def count_request(call_id: str) -> None:
        request_counts[call_id] = request_counts.get(call_id, 0) + 1
        while len(request_counts) > _MAX_PENDING_TURNS:
            request_counts.popitem(last=False)

    async def voice_turn(
        practice_id: str, text: str, phone: str, call_id: str, digits: str
    ) -> tuple[str, Ending]:
        """Return the reply, and what the call does after it."""
        try:
            result = await run_in_threadpool(
                run_turn, practice_id, text, phone, call_id, "voice", digits
            )
            return result.response_text, _ending(result)
        except Exception as exc:  # noqa: BLE001 — a caller must never be left in silence
            logger.error("voice turn failed: %s", type(exc).__name__)
            return VOICE_ERROR_TEXT, "staff"

    async def spoken_turn(
        settings: Settings, practice_id: str, text: str, phone: str, call_id: str, digits: str
    ) -> tuple[str, Ending]:
        """The turn, and its voice. A call that goes to a person never
        waits for the voice."""
        reply, ending = await voice_turn(practice_id, text, phone, call_id, digits)
        speaker = speaker_for(settings)
        if speaker is not None and ending != "staff":
            await speaker.prepare(reply, settings.voice_speaker_timeout_seconds)
        return reply, ending

    async def gather_reply(settings: Settings, key: tuple[str, str]) -> Response:
        """The turn's reply or, while it runs, a short wait. The turn
        itself runs once, however often Twilio asks."""
        say = _voice(settings, speaker_for(settings))
        task = pending.get(key)
        if task is None:
            reply, ending = VOICE_ERROR_TEXT, "staff"
        else:
            done, _ = await asyncio.wait({task}, timeout=gather_wait_seconds)
            if not done:
                url = twilio_url(settings, "/twilio/gather/wait", turn=key[1])
                return _twiml(f"{say(WAIT_TEXT)}<Redirect>{escape(url)}</Redirect>")
            pending.pop(key, None)
            reply, ending = task.result()
            _log_reply(started.pop(key, time.perf_counter()), request_counts.get(key[0], 0))
        if ending not in ("hang_up", "staff"):
            return _twiml(_ask(settings, reply, say, ending))
        return _twiml(say(reply) + _end_of_call(settings, ending == "staff", say))

    @router.get("/health", include_in_schema=False)
    async def health(settings: Settings = Depends(get_settings)) -> dict:
        # Proves that this image applies TWILIO_ONLY (voice.tf).
        if not settings.twilio_only:
            raise HTTPException(status_code=404)
        # Cloud Run asks this before it sends calls: a good moment to
        # record the fixed phrases. It happens once.
        speaker = speaker_for(settings)
        if speaker is not None:
            speaker.warm(FIXED_PHRASES)
        return {"status": "ok"}

    @router.get("/audio/{token}", include_in_schema=False)
    def audio(token: str, settings: Settings = Depends(get_settings)) -> Response:
        speaker = speaker_for(settings)
        sound = speaker.audio(token) if speaker is not None else None
        if sound is None:
            raise HTTPException(status_code=404)
        return Response(sound, media_type="audio/wav", headers={"Cache-Control": "no-store"})

    @router.post("/sms")
    async def sms(
        form: dict = Depends(_signed_form), settings: Settings = Depends(get_settings)
    ) -> Response:
        phone, text = form.get("From", ""), form.get("Body", "").strip()
        if not text or not _is_allowed(settings, form):
            return _twiml("")
        practice_id = settings.twilio_practices.get(form.get("To", ""), DEFAULT_PRACTICE)
        try:
            result = await run_in_threadpool(
                run_turn, practice_id, text, phone, sms_call_id(practice_id, phone), "sms", ""
            )
            reply = result.response_text
        except HTTPException as exc:
            if exc.status_code != 429:
                raise
            reply = BUSY_TEXT
        return _twiml(f"<Message>{escape(reply)}</Message>")

    @router.post("/voice")
    async def voice(
        form: dict = Depends(_signed_form), settings: Settings = Depends(get_settings)
    ) -> Response:
        if not _is_allowed(settings, form):
            return _twiml("<Reject/>")
        logger.info(
            "call started",
            extra={"fields": {"event": "call_started", "mode": settings.twilio_voice_mode}},
        )
        if settings.twilio_voice_mode == "gather":
            count_request(form.get("CallSid", ""))
            speaker = speaker_for(settings)
            if speaker is not None:
                await speaker.prepare(VOICE_GREETING, GREETING_WAIT_SECONDS)
            return _twiml(_ask(settings, VOICE_GREETING, _voice(settings, speaker)))
        base = settings.public_base_url.rstrip("/")
        relay = "wss://" + base.split("://", 1)[1] + "/twilio/relay"
        return _twiml(
            f"<Connect action={quoteattr(base + '/twilio/voice/ended')}>"
            f"<ConversationRelay url={quoteattr(relay)} "
            f'welcomeGreeting={quoteattr(VOICE_GREETING)} dtmfDetection="true" '
            'reportInputDuringAgentSpeech="dtmf"/>'
            "</Connect>"
        )

    @router.post("/voice/ended")
    async def voice_ended(
        form: dict = Depends(_signed_form), settings: Settings = Depends(get_settings)
    ) -> Response:
        return _twiml(
            _end_of_call(settings, bool(form.get("HandoffData")), _voice(settings, None))
        )

    @router.post("/gather")
    async def gather(
        form: dict = Depends(_signed_form), settings: Settings = Depends(get_settings)
    ) -> Response:
        if not _is_allowed(settings, form):
            return _twiml("<Hangup/>")
        text, call_id = form.get("SpeechResult", "").strip(), form.get("CallSid", "")
        count_request(call_id)
        phone, called = _voice_parties(form)
        practice_id = settings.twilio_practices.get(called, DEFAULT_PRACTICE)
        digits = _digits(form.get("Digits", ""))
        if digits:
            _log_keys(practice_id, call_id, digits)
        if text or not digits:
            _log_speech(practice_id, call_id, text, form.get("Confidence", ""))
        if not ((text or digits) and call_id):
            keypad = "Digits" in form  # only * or #
            prompt = CODE_SILENCE_TEXT if keypad else SILENCE_TEXT
            say = _voice(settings, speaker_for(settings))
            return _twiml(_ask(settings, prompt, say, "keypad" if keypad else "listen"))
        key = (call_id, uuid.uuid4().hex)
        started[key] = time.perf_counter()
        pending[key] = asyncio.create_task(
            spoken_turn(settings, practice_id, text, phone, call_id, digits)
        )
        while len(pending) > _MAX_PENDING_TURNS:  # callers who hung up while waiting
            started.pop(pending.popitem(last=False)[0], None)
        return await gather_reply(settings, key)

    @router.post("/gather/wait")
    async def gather_wait(
        turn: str = "",
        form: dict = Depends(_signed_form),
        settings: Settings = Depends(get_settings),
    ) -> Response:
        count_request(form.get("CallSid", ""))
        return await gather_reply(settings, (form.get("CallSid", ""), turn))

    @router.websocket("/relay")
    async def relay(websocket: WebSocket, settings: Settings = Depends(get_settings)) -> None:
        url = (
            "wss://"
            + settings.public_base_url.rstrip("/").split("://", 1)[-1]
            + websocket.url.path
        )
        token = settings.twilio_auth_token
        if not token or not is_signed_by_twilio(token, url, {}, websocket):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        practice_id, phone, call_id = DEFAULT_PRACTICE, "", ""
        spoken, keys, ending = "", "", "listen"
        try:
            while True:
                message = json.loads(await websocket.receive_text())
                kind = message.get("type")
                text, digits = "", ""
                if kind == "setup":
                    call_id, phone = message["callSid"], message.get("from", "")
                    set_call_uuid(voice_call_uuid(call_id))
                    practice_id = settings.twilio_practices.get(
                        message.get("to", ""), DEFAULT_PRACTICE
                    )
                elif kind == "error":
                    logger.warning("ConversationRelay reported an error")
                elif kind == "prompt" and call_id:
                    spoken += message.get("voicePrompt", "")
                    if message.get("last", True):
                        text, spoken, keys = spoken.strip(), "", ""
                elif kind == "dtmf" and ending in ("keypad", "identity"):
                    # One key per message, and no wait to end the code:
                    # the pound key does, or its last digit.
                    pressed = message.get("digit", "")
                    keys += _digits(pressed)
                    if pressed == "#" or len(keys) >= CODE_LENGTH:
                        digits, keys = keys, ""
                if not (text or digits):
                    continue
                if digits:
                    _log_keys(practice_id, call_id, digits)
                else:
                    _log_speech(practice_id, call_id, text)
                reply, ending = await voice_turn(practice_id, text, phone, call_id, digits)
                await websocket.send_json({"type": "text", "token": reply, "last": True})
                if ending == "staff":
                    await websocket.send_json({"type": "end", "handoffData": '{"reason":"staff"}'})
                elif ending == "hang_up":  # /voice/ended then hangs up
                    await websocket.send_json({"type": "end"})
        except WebSocketDisconnect:
            return

    return router
