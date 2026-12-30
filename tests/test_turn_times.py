"""The script that shows how long each step of a turn took."""

from local_voice.turn_times import table


def test_each_turn_is_a_row_in_seconds():
    """Turns are in time order, and a step that did not run is a
    dash."""
    turn = {"event": "turn_telemetry", "call_uuid": "07de413b-3b1d", "booking_step": "offer"}
    rows = table([
        {
            "timestamp": "2026-12-30T10:00:05Z",
            "jsonPayload": turn | {"latency_ms": 2140, "timings_ms": {"redact": 310, "guard": 0}},
        },
        {
            "timestamp": "2026-12-30T10:00:01Z",
            "jsonPayload": {"event": "turn_telemetry", "route": "faq", "latency_ms": 900},
        },
        {"timestamp": "2026-12-30T10:00:03Z", "jsonPayload": {"event": "speech_received"}},
        {
            "timestamp": "2026-12-30T10:00:06Z",
            "jsonPayload": {
                "event": "reply_sent",
                "call_uuid": "07de413b-3b1d",
                "reply_ms": 2200,
                "requests": 4,
            },
        },
    ]).splitlines()
    assert rows[0].split()[:5] == ["TIME", "CALL", "TURN", "TOTAL", "REDACT"]
    assert rows[1].split()[:5] == ["10:00:01", "-", "faq", "0.9", "-"]
    assert rows[2].split()[:7] == ["10:00:05", "07de413b", "offer", "2.1", "0.3", "-", "0.0"]
    assert rows[0].split()[-2:] == ["WAIT", "REQUEST"]
    assert rows[1].split()[-2:] == ["-", "-"] and rows[2].split()[-2:] == ["2.2", "4"]
    assert len(rows) == 3


def test_a_reply_logged_in_the_same_second_stays_with_its_turn():
    """gcloud lists the newest first, and the times have no
    fractions."""
    entries = []
    for second, step, wait in (("01", "offer", 1500), ("09", "confirm", 1700)):
        moment, call = f"2026-12-30T10:00:{second}Z", {"call_uuid": "one"}
        turn = {"event": "turn_telemetry", "booking_step": step, "latency_ms": 1000}
        reply = {"event": "reply_sent", "reply_ms": wait, "requests": 4}
        entries += [{"timestamp": moment, "jsonPayload": call | line} for line in (turn, reply)]
    rows = [row.split() for row in table(entries[::-1]).splitlines()[1:]]
    assert [(row[2], row[-2]) for row in rows] == [("offer", "1.5"), ("confirm", "1.7")]


def test_no_turns_is_said_plainly():
    """An empty export is not an error."""
    assert table([]) == "No turns in that time."
