"""Local adapter: everything in this process, no network and no cost.
State is lost on restart."""

from __future__ import annotations

from functools import lru_cache

from langgraph.checkpoint.memory import InMemorySaver

from front_desk_agent.utils.services import ExtractiveComposer, RuleScreen
from src.app.call_session import CallSessionStore
from src.rag.practice_brain import InMemoryPracticeBrainWriter

_knowledge_base = InMemoryPracticeBrainWriter()


def get_knowledge_base(settings) -> InMemoryPracticeBrainWriter:
    """Shared by the process: ingested in one request, searched in the
    next."""
    return _knowledge_base


def get_composer(settings) -> ExtractiveComposer:
    """Return the composer that quotes approved text."""
    return ExtractiveComposer()


def get_screen(settings) -> RuleScreen:
    """Return the rule-based screen."""
    return RuleScreen()


@lru_cache(maxsize=1)
def _checkpointer() -> InMemorySaver:
    return InMemorySaver()


def get_checkpointer(settings) -> InMemorySaver:
    """Return the in-memory checkpointer."""
    return _checkpointer()


def get_session_store(settings) -> CallSessionStore:
    """Return the in-memory call session store."""
    return CallSessionStore(idle_timeout_seconds=settings.call_session_idle_minutes * 60)
