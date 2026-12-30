"""
Graph assembly: the front desk as a LangGraph StateGraph.

`build_graph` wires the nodes once, for every cloud. `FrontDeskAgent`
runs one turn of a call against it.
"""

import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Literal, Protocol

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from front_desk_agent.utils import nodes
from front_desk_agent.utils.nodes import TurnResult
from front_desk_agent.utils.services import Services
from front_desk_agent.utils.state import FrontDeskState, TurnContext

ContextFor = Callable[[str, FrontDeskState, Runtime], TurnContext]

_NODES = (
    nodes.redact,
    nodes.screen,
    nodes.triage_router,
    nodes.urgency,
    nodes.human_handoff,
    nodes.classify_intent,
    nodes.privacy_refusal,
    nodes.receptionist,
    nodes.scheduler,
    nodes.post_guard,
)


def _turn_context(node_name: str, state: FrontDeskState, runtime: Runtime) -> TurnContext:
    return runtime.context


def _bind(node, services: Services, context_for: ContextFor):
    """LangGraph calls nodes with (state, runtime); ours also take
    services."""

    def run(state: FrontDeskState, runtime: Runtime[TurnContext]) -> dict[str, Any]:
        return node(state, context_for(node.__name__, state, runtime), services)

    run.__name__ = node.__name__
    run.__doc__ = node.__doc__
    return run


def build_graph(services: Services, checkpointer=None, context_for: ContextFor = _turn_context):
    """Compile the front desk graph around one cloud's services."""
    graph = StateGraph(FrontDeskState, context_schema=TurnContext)
    for node in _NODES:
        graph.add_node(node.__name__, _bind(node, services, context_for))

    graph.add_edge(START, "redact")
    graph.add_edge("redact", "screen")
    graph.add_edge("screen", "triage_router")
    graph.add_conditional_edges(
        "triage_router", nodes.route_after_triage, ["urgency", "human_handoff", "classify_intent"]
    )
    graph.add_conditional_edges(
        "classify_intent",
        nodes.route_after_intent,
        ["receptionist", "scheduler", "privacy_refusal"],
    )
    for last_step in ("urgency", "human_handoff", "privacy_refusal", "receptionist", "scheduler"):
        graph.add_edge(last_step, "post_guard")
    graph.add_edge("post_guard", END)
    return graph.compile(checkpointer=checkpointer)


class _CallerMemory:
    """The name and birth date a caller said, between that turn and the
    registry lookup. In this process only, for ten minutes: they are
    never stored. If the next turn reaches another instance, the dialog
    asks for them again."""

    _KEEP_SECONDS = 600
    _MAX_CALLS = 1_000

    def __init__(self) -> None:
        self._by_thread: OrderedDict[str, tuple[float, TurnContext]] = OrderedDict()
        self._lock = threading.Lock()

    def take(self, thread_id: str) -> TurnContext:
        """Return what the call said so far, and forget it."""
        with self._lock:
            self._drop_old()
            _, said = self._by_thread.pop(thread_id, (0.0, TurnContext()))
            return said

    def keep(self, thread_id: str, turn: TurnContext) -> None:
        """Remember what is still needed, if anything."""
        if turn.caller_name is None and turn.caller_birth_date is None:
            return
        said = TurnContext(caller_name=turn.caller_name, caller_birth_date=turn.caller_birth_date)
        with self._lock:
            self._by_thread[thread_id] = (time.monotonic(), said)
            self._drop_old()

    def _drop_old(self) -> None:
        oldest_allowed = time.monotonic() - self._KEEP_SECONDS
        while self._by_thread:
            said_at, _ = next(iter(self._by_thread.values()))
            if said_at >= oldest_allowed and len(self._by_thread) <= self._MAX_CALLS:
                return
            self._by_thread.popitem(last=False)


# Shared by the process: the app builds an agent per request.
_CALLERS = _CallerMemory()


class CallState(Protocol):
    """What the agent needs from the call session
    (src/app/call_session.py)."""

    # The checkpoint thread of this call.
    thread_id: str


class FrontDeskAgent:
    """Runs the turns of a call through the graph."""

    def __init__(self, services: Services, checkpointer) -> None:
        self._graph = build_graph(services, checkpointer)

    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
        call_state: CallState | None = None,
        keypad_digits: str | None = None,
    ) -> TurnResult:
        """One turn. Without a `call_state` the turn stands alone."""
        thread_id = getattr(call_state, "thread_id", None) or f"turn-{uuid.uuid4()}"
        said_before = _CALLERS.take(thread_id)
        turn = TurnContext(
            raw_text=caller_text,
            caller_phone_number=caller_phone_number,
            keypad_digits=keypad_digits,
            caller_name=said_before.caller_name,
            caller_birth_date=said_before.caller_birth_date,
        )
        final = self._graph.invoke(
            {"practice_id": practice_id, "channel": channel, "is_first_turn": is_first_turn},
            config={"configurable": {"thread_id": thread_id}},
            context=turn,
            durability="exit",  # one checkpoint per turn, not one per node
        )
        if call_state is not None:
            call_state.thread_id = thread_id
            _CALLERS.keep(thread_id, turn)
        return TurnResult(**final["result"])
