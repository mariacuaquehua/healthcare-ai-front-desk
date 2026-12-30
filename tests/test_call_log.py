"""The script that shows a phone call from the exported logs."""

from local_voice.call_log import story


def _entry(moment, call, **line):
    return {"timestamp": f"2026-12-30T10:00:{moment}Z", "jsonPayload": {"call_uuid": call} | line}


def test_calls_are_told_apart_and_in_order():
    """Each call has its own block; lines without a call are left
    out."""
    text = story([
        _entry("03", "one", event="keys_received", digits=7),
        _entry("01", "one", event="call_started", message="call started"),
        _entry("02", "two", event="speech_received", words=4, confidence=0.9),
        _entry("04", "one", event="turn_telemetry", booking_step="retry_code", latency_ms=2100),
        {"timestamp": "2026-12-30T10:00:05Z", "textPayload": "startup"},
    ])
    assert text.splitlines() == [
        "Call one",
        "  10:00:01  call started",
        "  10:00:03  keypad: 7 digits",
        "  10:00:04  turn: retry_code, 2.1 s",
        "",
        "Call two",
        "  10:00:02  Twilio heard 4 words (confidence 0.9)",
    ]


def test_no_calls_is_said_plainly():
    """An empty export is not an error."""
    assert story([]) == "No calls in these logs."


def test_the_identification_steps_are_told():
    """The reason, the keypad, the search, and the name and birth date,
    without any of their values."""
    text = story([
        _entry("01", "one", event="reason_step", reason="whitening", read_by="rules"),
        _entry("02", "one", event="keys_received", digits=8),
        _entry("03", "one", event="patient_lookup", by="code", matches=0, attempt=1),
        _entry("04", "one", event="birth_date_step", step="asked", why="missing", retries=0),
        _entry("05", "one", event="name_step", understood=True, read_by="dlp"),
        _entry("06", "one", event="birth_date_step", step="read", understood=False),
    ])
    assert [line.split("  ")[-1] for line in text.splitlines()[1:]] == [
        "reason: whitening (rules)",
        "keypad: 8 digits",
        "patient records found by code: 0 (search 1)",
        "birth date asked (missing, try 1)",
        "name understood: yes (dlp)",
        "birth date understood: NO",
    ]
