"""Resolve a native read's current caller scope at its execution boundary."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from homeassistant.components import conversation
from homeassistant.core import HomeAssistant

from .ha_tool_result_compat import (
    ToolResultPayload,
    is_tool_result_content,
    make_tool_result_content,
    tool_result_data,
)

EntityScope = list[dict[str, Any]]
_RESOLVER: ContextVar[Callable[[], EntityScope] | None] = ContextVar(
    "extended_openai_native_read_scope", default=None
)


@contextmanager
def native_read_scope(resolver: Callable[[], EntityScope]) -> Iterator[None]:
    """Carry the agent's live Guest/HA read policy through nested backends."""
    token = _RESOLVER.set(resolver)
    try:
        yield
    finally:
        _RESOLVER.reset(token)


def current_native_read_entities(
    hass: HomeAssistant, admitted: EntityScope
) -> EntityScope:
    """Narrow the admitted scope with current visibility; never widen a caller."""
    resolver = _RESOLVER.get()
    if resolver is not None:
        current = resolver()
    elif isinstance(hass, HomeAssistant):
        from .helpers import get_exposed_entities

        current = get_exposed_entities(hass)
    else:
        # Lightweight backend doubles have no real Assist exposure registry.
        return admitted
    allowed = {entity["entity_id"] for entity in current}
    return [entity for entity in admitted if entity["entity_id"] in allowed]


_HISTORY_READS: ContextVar[set[str] | None] = ContextVar(
    "extended_openai_history_reads", default=None
)


@contextmanager
def collect_history_reads() -> Iterator[set[str]]:
    """Associate released Recorder evidence with the enclosing tool result."""
    reads: set[str] = set()
    token = _HISTORY_READS.set(reads)
    try:
        yield reads
    finally:
        _HISTORY_READS.reset(token)


def record_history_read(entity_id: str) -> None:
    if (reads := _HISTORY_READS.get()) is not None:
        reads.add(entity_id)


def history_entities(content: object) -> frozenset[str]:
    """Only trust internal provenance, never an entity field in tool data."""
    if is_tool_result_content(content):
        payload = tool_result_data(content)
        if isinstance(payload, ToolResultPayload):
            return payload.history_entities
    return frozenset()


def withhold_hidden_history(
    chat_log: conversation.ChatLog, resolver: Callable[[], EntityScope]
) -> bool:
    """Replace stale evidence, retaining the tool-call/result protocol pair."""
    visible: set[str] | None = None
    changed = False
    for index, content in enumerate(chat_log.content):
        if not (entities := history_entities(content)):
            continue
        if visible is None:
            visible = {item["entity_id"] for item in resolver()}
        if not entities.issubset(visible):
            assert isinstance(content, conversation.ToolResultContent)
            chat_log.content[index] = make_tool_result_content(
                agent_id=content.agent_id,
                tool_call_id=content.tool_call_id,
                tool_name=content.tool_name,
                tool_result={"error": "History access changed. Result withheld."},
                error=True,
            )
            changed = True
    return changed
