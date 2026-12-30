"""
LangGraph Studio entry point (langgraph.json).
"""

from collections import OrderedDict

from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime

from front_desk_agent.agent import build_graph
from front_desk_agent.config import build_services
from front_desk_agent.utils.state import FrontDeskState, TurnContext
from src.app.config import get_settings


class _StudioContexts:
    """Studio sends only `messages`, no TurnContext: keep one per thread
    in this process, so a booking works there too. Fictional data
    only."""

    _MAX_THREADS = 100

    def __init__(self) -> None:
        self._by_thread: OrderedDict[str, TurnContext] = OrderedDict()

    def __call__(self, node_name: str, state: FrontDeskState, runtime: Runtime) -> TurnContext:
        thread_id = str(runtime.execution_info.thread_id)
        turn = self._by_thread.setdefault(thread_id, TurnContext())
        if node_name == "redact":
            self._by_thread.move_to_end(thread_id)
            while len(self._by_thread) > self._MAX_THREADS:
                self._by_thread.popitem(last=False)
            typed = [m.content for m in state.get("messages") or [] if isinstance(m, HumanMessage)]
            turn.raw_text = typed[-1] if typed and isinstance(typed[-1], str) else ""
            # Studio has no keypad: a turn of digits stands for it.
            turn.keypad_digits = turn.raw_text if turn.raw_text.isdecimal() else None
            turn.early_intent = None
        return turn


def make_graph():
    """LangGraph Studio entry point: the same graph and the services
    that CLOUD_PROVIDER selects. Studio brings its own checkpointer."""
    return build_graph(build_services(get_settings()), context_for=_StudioContexts())
