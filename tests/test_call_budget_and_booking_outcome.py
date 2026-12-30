"""ADR-036: one session per call (call_id). INC-4: per-call budget (a
hold loop is many cheap turns in ONE call). INC-3: per-call booking
completion (the incident's damage was a silent drop in completed
bookings)."""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from front_desk_agent.utils.nodes import TurnResult
from src.app import main
from src.app.call_session import (
    CALL_BUDGET_HANDOFF_TEXT,
    CallSessionStore,
    budget_exceeded,
    call_ref,
)
from tests.booking_helpers import DEMO_CODE, book_through_dialog, said

client = TestClient(main.app)


def _turn(
    text: str,
    phone: str | None = None,
    call_id: str | None = None,
    practice: str = "demo-practice",
):
    body = {"practice_id": practice, **said(text)}
    if phone:
        body["caller_phone_number"] = phone
    if call_id:
        body["call_id"] = call_id
    return client.post("/agents/turn", json=body)


def _events(caplog, event: str) -> list[dict]:
    return [r.fields for r in caplog.records if getattr(r, "fields", {}).get("event") == event]


# --- CallSessionStore -------------------------------------------------


def test_session_is_per_call_not_per_phone():
    """Each call gets its own session, even from the same phone."""
    store = CallSessionStore(idle_timeout_seconds=1800)
    first, is_new = store.open("p1", "CA-call-one")
    again, is_new_again = store.open("p1", "CA-call-one")
    other, _ = store.open("p1", "CA-call-two")
    assert is_new and not is_new_again and first is again
    assert other is not first


def test_call_ref_is_scoped_and_hides_the_id():
    """The logged reference depends on the practice and hides the id."""
    assert call_ref("p1", "CA-call-one") != call_ref("p2", "CA-call-one")
    assert "CA-call-one" not in call_ref("p1", "CA-call-one")


def test_session_expires_only_after_idle_time():
    """A session ends after idle time, not while the call is active."""
    now = [0.0]
    store = CallSessionStore(idle_timeout_seconds=60, clock=lambda: now[0])
    session, _ = store.open("p1", "CA-long-call")
    for minute in range(1, 120):  # a two-hour loop, a turn every minute
        now[0] = minute * 59.0
        same, is_new = store.open("p1", "CA-long-call")
        assert not is_new and same is session  # a loop never resets its budget
    now[0] += 61
    _, is_new = store.open("p1", "CA-long-call")
    assert is_new


def test_caps():
    """Cost and turn caps apply; a rejected turn is not counted."""
    store = CallSessionStore(idle_timeout_seconds=1800)
    session, _ = store.open("p1", "CA-caps-test")
    for _ in range(3):
        assert store.admit_turn(session, max_cost_usd=10, max_turns=10) is None
        store.record_cost(session, 0.004)
    assert budget_exceeded(session, max_cost_usd=0.01, max_turns=10) == "cost"
    assert store.admit_turn(session, max_cost_usd=10, max_turns=3) == "turns"
    assert session.turns == 3  # a rejected turn is not counted


def test_parallel_turns_of_one_call_cannot_pass_the_turn_cap():
    """Regression: the cap used to be checked before the turn and
    counted after it, so 4 concurrent turns all passed a 3-turn cap."""
    store = CallSessionStore(idle_timeout_seconds=1800)
    session, _ = store.open("p1", "CA-parallel")
    barrier = threading.Barrier(20)
    results = []

    def turn():
        barrier.wait()  # all 20 hit the cap check at the same moment
        results.append(store.admit_turn(session, max_cost_usd=10, max_turns=3))

    threads = [threading.Thread(target=turn) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(None) == 3 and results.count("turns") == 17


def test_parallel_requests_of_one_call_get_the_handoff(monkeypatch):
    """Same regression through the endpoint: the orchestrator holds each
    admitted turn open until all concurrent requests have been
    checked."""

    class _SlowOrchestrator(_SpyOrchestrator):
        def handle_turn(self, *args, **kwargs):
            time.sleep(0.3)  # a model call in flight while the others arrive
            return super().handle_turn(*args, **kwargs)

    spy = _SlowOrchestrator()
    main.app.dependency_overrides[main._agent_dependency] = lambda: spy
    monkeypatch.setattr(main.settings, "call_max_turns", 3)
    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            routes = list(
                pool.map(
                    lambda _: _turn("hello?", call_id="CA-parallel-http").json()["route"], range(6)
                )
            )
    finally:
        main.app.dependency_overrides.clear()
    assert sorted(routes) == ["faq", "faq", "faq", "handoff", "handoff", "handoff"]
    assert spy.calls == 3


def test_booking_milestones_are_reported_once_per_call():
    """Each booking milestone is reported once per call."""
    store = CallSessionStore(idle_timeout_seconds=1800)
    session, _ = store.open("p1", "CA-milestones")
    assert store.record_booking(session, None) == []
    assert store.record_booking(session, "not_completed") == ["attempted"]
    assert store.record_booking(session, "not_completed") == []
    assert store.record_booking(session, "completed") == ["completed"]
    assert store.record_booking(session, "completed") == []

    one_shot, _ = store.open("p1", "CA-one-shot")
    assert store.record_booking(one_shot, "completed") == ["attempted", "completed"]


# --- /agents/turn -----------------------------------------------------


def test_server_opens_a_session_and_the_client_continues_it():
    """The server issues a call id that the client can continue with."""
    first = _turn("what are your hours?").json()
    call_id = first["call_id"]
    assert call_id.startswith("call-")
    second = _turn("and on saturday?", call_id=call_id).json()
    assert second["call_id"] == call_id
    assert _turn("hi").json()["call_id"] != call_id  # no call_id = a new call


def test_client_call_id_is_echoed_and_validated():
    """A client's call id is echoed; free text or a short id gets
    422."""
    assert _turn("hours?", call_id="CA0123456789abcdef").json()["call_id"] == "CA0123456789abcdef"
    assert _turn("hours?", call_id="my name is Ana").status_code == 422  # never free text
    assert _turn("hours?", call_id="short").status_code == 422


class _SpyOrchestrator:
    """Counts the turns that reached the (model-spending) pipeline."""

    def __init__(self):
        self.calls = 0
        self.first_turn_flags = []

    def handle_turn(
        self,
        practice_id,
        caller_text,
        caller_phone_number,
        *,
        channel,
        is_first_turn,
        call_state=None,
        keypad_digits=None,
    ):
        self.calls += 1
        self.first_turn_flags.append(is_first_turn)
        return TurnResult(
            redacted_text=caller_text,
            route="faq",
            reason="spy",
            response_text="Yes, I'm here.",
            sources=[],
            orchestrator_backend="Spy",
        )


def test_hold_loop_is_handed_to_a_human_without_more_model_calls(caplog, monkeypatch):
    """Past the turn cap, calls go to a person and use no model."""
    spy = _SpyOrchestrator()
    main.app.dependency_overrides[main._agent_dependency] = lambda: spy
    monkeypatch.setattr(main.settings, "call_max_turns", 2)
    try:
        with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk"):
            responses = [_turn("are you still there?", call_id="CA-hold-loop-1") for _ in range(4)]
    finally:
        main.app.dependency_overrides.clear()

    assert [r.status_code for r in responses] == [200, 200, 200, 200]
    assert [r.json()["route"] for r in responses] == ["faq", "faq", "handoff", "handoff"]
    assert responses[2].json()["response_text"] == CALL_BUDGET_HANDOFF_TEXT
    assert spy.calls == 2  # turns 3 and 4 never reached a model

    exceeded = _events(caplog, "call_budget_exceeded")
    assert len(exceeded) == 2 and exceeded[0]["cap"] == "turns"
    assert "CA-hold-loop-1" not in caplog.text

    telemetry = _events(caplog, "turn_telemetry")
    assert [t["call_turns"] for t in telemetry] == [1, 2, 2, 2]
    assert len({t["call_ref"] for t in telemetry}) == 1
    assert [t["call_budget_exceeded"] for t in telemetry] == [None, None, "turns", "turns"]


def test_separate_calls_from_the_same_phone_have_separate_budgets(monkeypatch):
    """One call reaching its cap does not limit another from that
    phone."""
    monkeypatch.setattr(main.settings, "call_max_turns", 1)
    first = _turn("hours?", phone="+15550202020", call_id="CA-first-call")
    second_call = _turn("hours?", phone="+15550202020", call_id="CA-second-call")
    again_first = _turn("hours?", phone="+15550202020", call_id="CA-first-call")
    assert first.json()["route"] != "handoff"
    assert second_call.json()["route"] != "handoff"
    assert again_first.json()["route"] == "handoff"


def test_only_the_first_turn_of_a_call_is_a_first_turn():
    """Only the opening turn of a call is treated as the first one."""
    spy = _SpyOrchestrator()
    main.app.dependency_overrides[main._agent_dependency] = lambda: spy
    try:
        _turn("hello", call_id="CA-first-turn")
        _turn("hello again", call_id="CA-first-turn")  # client still says is_first_turn=true
        _turn("hello", call_id="CA-another-call")
    finally:
        main.app.dependency_overrides.clear()
    assert spy.first_turn_flags == [True, False, True]


# --- booking completion per call (INC-3) ------------------------------


def test_booking_outcome_and_path_per_turn():
    """Booking turns report outcome and path; other turns, no
    outcome."""
    dialog = book_through_dialog(
        TestClient(main.app), call_id="CA-outcome-per-turn", phone="+15550303030"
    )
    cancel = _turn("I need to cancel my appointment", phone="+15550303030").json()
    faq = _turn("what are your hours?").json()
    assert [r["booking_outcome"] for r in dialog] == ["not_completed"] * 4 + ["completed"]
    assert {r["booking_path"] for r in dialog} == {"dialog"}
    assert cancel["booking_outcome"] is None and faq["booking_outcome"] is None


def test_a_call_that_needs_two_tries_counts_as_one_completed_call(caplog):
    """The goal is completed CALLS: a caller who first gives a code the
    registry does not know, retries and books is a success, not one
    failure plus one success. A caller who gives up counts once, as
    attempted."""
    with caplog.at_level(logging.INFO, logger="healthcare_ai_front_desk"):
        for text in (
            "I would like to book a cleaning",
            "40718264",
            DEMO_CODE,
            "the first one",
            "yes, please",
            "thanks, bye",
        ):
            _turn(text, phone="+15550606060", call_id="CA-two-tries")
        _turn("I would like to book a checkup", call_id="CA-gave-up")
        _turn("connect me with a person", call_id="CA-gave-up")

    milestones = [
        (m["call_ref"], m["milestone"]) for m in _events(caplog, "call_booking_milestone")
    ]
    two_tries, gave_up = (
        call_ref("demo-practice", "CA-two-tries"),
        call_ref("demo-practice", "CA-gave-up"),
    )
    assert milestones == [
        (two_tries, "attempted"),
        (two_tries, "completed"),
        (gave_up, "attempted"),
    ]
    assert "+15550606060" not in caplog.text


def test_repeat_booking_counts_as_completed():
    """already_booked returns the existing confirmation: the caller has
    an appointment, so it must not look like a completion failure."""
    client = TestClient(main.app)
    first = book_through_dialog(client, call_id="CA-repeat-1", reason="a checkup")[-1]
    repeat = book_through_dialog(client, call_id="CA-repeat-2", reason="a checkup")[-1]
    assert repeat["booking_step"] == "already_booked"
    assert first["booking_outcome"] == repeat["booking_outcome"] == "completed"
