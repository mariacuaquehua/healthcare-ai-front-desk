"""
Shows how long each step of each turn took, as a table in seconds.

    python3 local_voice/turn_times.py          # calls, last hour
    python3 local_voice/turn_times.py 24h      # calls, last 24 hours
    python3 local_voice/turn_times.py 24h healthcare-ai-front-desk-dev

It reads the logs with your own gcloud session and project. The logs
hold step names and times, never what was said.
"""

import json
import subprocess
import sys

VOICE_SERVICE = "healthcare-ai-front-desk-voice-dev"
# Column title -> step name in turn_telemetry.timings_ms.
STEPS = {
    "REDACT": "redact",
    "SCREEN": "screen",
    "EMERGENCY": "guard",
    "INTENT": "intent",
    "BOOKING": "booking",
    "FAQ": "faq",
    "REVIEW": "post_guard",
}


def _seconds(milliseconds: float | None) -> str:
    return "-" if milliseconds is None else f"{milliseconds / 1000:.1f}"


def _in_order(entry: dict) -> tuple[str, bool]:
    """By time and, within one second, the turn before its reply: the
    logs have no fractions and gcloud lists the newest first."""
    event = (entry.get("jsonPayload") or {}).get("event")
    return entry.get("timestamp", ""), event == "reply_sent"


def table(entries: list[dict]) -> str:
    """One row per turn, in time order; "-" is a step that did not
    run. WAIT is what the caller waits after Twilio sends the answer;
    REQUEST counts the call's requests, ten at most in a trial."""
    rows = [["TIME", "CALL", "TURN", "TOTAL", *STEPS, "WAIT", "REQUEST"]]
    last_turn: dict[str, list[str]] = {}
    for entry in sorted(entries, key=_in_order):
        line = entry.get("jsonPayload") or {}
        call = line.get("call_uuid")
        if line.get("event") == "reply_sent" and call in last_turn:
            last_turn[call][-2:] = [_seconds(line.get("reply_ms")), str(line.get("requests"))]
        if line.get("event") != "turn_telemetry":
            continue
        times = line.get("timings_ms") or {}
        rows.append([
            entry.get("timestamp", "")[11:19],
            (line.get("call_uuid") or line.get("call_ref") or "-")[:8],
            line.get("booking_step") or line.get("route") or "-",
            _seconds(line.get("latency_ms")),
            *(_seconds(times.get(step)) for step in STEPS.values()),
            "-",
            "-",
        ])
        if call:
            last_turn[call] = rows[-1]
    if len(rows) == 1:
        return "No turns in that time."
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows
    )


def main(since: str = "1h", service: str = VOICE_SERVICE) -> None:
    """Read the logs and print the table."""
    log_filter = (
        f'resource.labels.service_name="{service}" '
        'AND jsonPayload.event=("turn_telemetry" OR "reply_sent")'
    )
    command = ["gcloud", "logging", "read", log_filter, f"--freshness={since}"]
    result = subprocess.run(
        [*command, "--limit=400", "--format=json"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        sys.exit(result.stderr.strip())
    print(table(json.loads(result.stdout or "[]")))


if __name__ == "__main__":
    main(*sys.argv[1:3])
