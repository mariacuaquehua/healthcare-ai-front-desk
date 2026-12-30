"""
Shows phone calls as a story, one line per moment, from the exported
logs. It prints no names, dates, phones or words: the logs have none.

    gcloud logging read '<filter>' --order=asc --format=json \\
        | python3 local_voice/call_log.py
"""

import json
import sys


def _birth_date(line: dict) -> str:
    step = line.get("step")
    if step == "asked":
        return f"birth date asked ({line.get('why')}, try {line.get('retries', 0) + 1})"
    if step == "answered":
        return (
            f"birth date answer: {line.get('looks_like')} ({line.get('words')} words: "
            f"{line.get('months')} months, {line.get('numbers')} numbers, "
            f"{line.get('other_words')} other)"
        )
    return f"birth date understood: {'yes' if line.get('understood') else 'NO'}"


def describe(line: dict) -> str:
    """One log line in plain words."""
    event = line.get("event")
    if event == "privacy_request_refused":
        return f"refused: asked for others' data ({line.get('kind')}, {line.get('decided_by')})"
    if event == "reply_sent":
        return (
            f"reply sent {line.get('reply_ms', 0) / 1000:.1f} s after the answer "
            f"(request {line.get('requests')} of 10)"
        )
    if event == "keys_received":
        return f"keypad: {line.get('digits')} digits"
    if event == "birth_date_step":
        return _birth_date(line)
    if event == "name_step":
        return (
            f"name understood: {'yes' if line.get('understood') else 'NO'} ({line.get('read_by')})"
        )
    if event == "reason_step":
        return f"reason: {line.get('reason')} ({line.get('read_by')})"
    if event == "patient_lookup":
        return (
            f"patient records found by {line.get('by', 'code')}: {line.get('matches')} "
            f"(search {line.get('attempt')})"
        )
    if event == "voice_prepared" and "voice_ms" not in line:
        return "voice too slow: Twilio's voice was used"
    if event == "voice_prepared":
        return (
            f"voice {line.get('outcome')}: {line.get('voice_ms', 0) / 1000:.1f} s to make "
            f"{line.get('audio_seconds')} s of sound"
        )
    if event == "speech_received":
        sure = line.get("confidence")
        return f"Twilio heard {line.get('words')} words (confidence {sure if sure else 'unknown'})"
    if event == "turn_telemetry":
        step = line.get("booking_step") or line.get("route")
        return f"turn: {step}, {line.get('latency_ms', 0) / 1000:.1f} s"
    return str(line.get("message", event))


def story(entries: list[dict]) -> str:
    """Every call, headed by its UUID, with its lines in time order."""
    calls: dict[str, list[str]] = {}
    for entry in sorted(entries, key=lambda entry: entry.get("timestamp", "")):
        line = entry.get("jsonPayload") or {}
        if line.get("call_uuid"):
            moment = entry.get("timestamp", "")[11:19]
            calls.setdefault(line["call_uuid"], []).append(f"  {moment}  {describe(line)}")
    if not calls:
        return "No calls in these logs."
    return "\n\n".join("\n".join([f"Call {uuid}", *lines]) for uuid, lines in calls.items())


if __name__ == "__main__":
    print(story(json.load(sys.stdin)))
