"""Compatibility helpers for Home Assistant LLM tool results."""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from functools import lru_cache
from inspect import signature
from typing import Any, cast

import orjson

from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm


class ToolResultPayload(dict[str, Any]):
    """Result data with optional internal, already-prepared provider output."""

    model_wire: str | None = None
    model_result_characters: int | None = None
    history_entities: frozenset[str] = frozenset()


class ExecutionFailure(ToolResultPayload):
    """Failure provenance that preserves the existing JSON/local dictionary shape."""


class BackendExecutionFailure(ExecutionFailure):
    """Backend-owned diagnostic prose; retain locally, contain at the model boundary."""


class ScheduledExecution(ToolResultPayload):
    """Acknowledgement produced by the durable scheduler, separate from tool data."""


@lru_cache(maxsize=1)
def _uses_result_envelope(content_type: Any) -> bool:
    """Resolve the constructor contract once, also following HA class reloads."""
    return "result" in signature(content_type).parameters


def make_tool_result_content(
    *,
    agent_id: str,
    tool_call_id: str,
    tool_name: str,
    tool_result: dict[str, Any],
    error: bool = False,
) -> conversation.ToolResultContent:
    """Build ToolResultContent across old and new Home Assistant APIs."""
    kwargs: dict[str, Any] = {
        "agent_id": agent_id,
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
    }
    content_type = conversation.ToolResultContent
    uses_envelope = _uses_result_envelope(content_type)
    if error and not uses_envelope and not isinstance(tool_result, ExecutionFailure):
        # Older HA has no native error flag. Keep the producer's explicit
        # indication in memory without adding fields to returned business data.
        tool_result = ExecutionFailure(tool_result)
    if uses_envelope:
        tool_result_type = cast(Any, llm).ToolResult
        kwargs["result"] = tool_result_type(data=tool_result, error=error)
    else:
        kwargs["tool_result"] = tool_result
    return content_type(**kwargs)


class HAToolResultError(HomeAssistantError):
    """An upstream failure, with data retained for the tool's result boundary."""

    def __init__(self, data: Any) -> None:
        super().__init__("HA tool reported an execution failure")
        self.data = data

    def private_result(self, message: str) -> BackendExecutionFailure:
        """Retain upstream diagnostics locally with explicit private provenance."""
        data = self.data
        try:
            orjson.dumps(data)
        except TypeError, OverflowError:
            # Match Function result compatibility without stringifying away the
            # enclosing private marker, including strict retained-history repair.
            data = str(data)
        return BackendExecutionFailure(status="error", error=message, data=data)


def _is_ha_tool_result(value: Any) -> bool:
    """Recognize HA's envelope even across a module/class reload."""
    tool_result_type = getattr(llm, "ToolResult", None)
    if tool_result_type is not None and isinstance(value, tool_result_type):
        return True
    # A retained API instance can return the previous Core class after reload.
    # Match only HA's named dataclass contract, never arbitrary data/error keys.
    value_type = type(value)
    return (
        value_type.__module__ == "homeassistant.helpers.llm"
        and value_type.__qualname__ == "ToolResult"
        and is_dataclass(value)
        and {field.name for field in fields(value)} == {"data", "error"}
        and isinstance(getattr(value, "error", None), bool)
    )


def tool_result_has_execution_error(content: Any) -> bool:
    """Interpret Home Assistant and EOAI failure metadata without business keys."""
    envelope = getattr(content, "result", None)
    payload = tool_result_data(content)
    return (
        (_is_ha_tool_result(envelope) and getattr(envelope, "error", None) is True)
        or is_execution_failure(payload)
        or (isinstance(payload, dict) and is_execution_failure(payload.get("result")))
    )


def is_execution_failure(value: Any) -> bool:
    """Recognize producer-owned execution failures in single or batched results."""
    return isinstance(value, ExecutionFailure) or (
        isinstance(value, list)
        and any(isinstance(item, ExecutionFailure) for item in value)
    )


def execution_tool_result(value: Any) -> Any:
    """Translate failure metadata only at dispatch, before unwrapping data."""
    seen: set[int] = set()
    while _is_ha_tool_result(value):
        if id(value) in seen:
            raise HomeAssistantError("Cyclic Home Assistant tool result envelope")
        seen.add(id(value))
        if getattr(value, "error", False):
            raise HAToolResultError(value.data)
        value = value.data
    return value


def unwrap_tool_result(value: Any) -> Any:
    """Return legacy raw tool-result data when HA wraps it in llm.ToolResult."""
    if _is_ha_tool_result(value):
        return value.data
    return value


_MISSING_RESULT = object()


def is_tool_result_content(content: Any) -> bool:
    """Recognize tool-result content without relying on runtime class identity.

    Supported HA versions expose either ``result`` or legacy ``tool_result``.
    Test doubles use the same stable call-id/payload contract.
    """
    if not isinstance(getattr(content, "tool_call_id", None), str):
        return False
    return hasattr(content, "result") or hasattr(content, "tool_result")


def tool_result_data(content: Any, default: Any = None) -> Any:
    """Read a chat-log result without accessing HA's deprecated compatibility property.

    The fallback must be lazy: newer HA still exposes ``tool_result``, but reading
    it reports deprecated usage. Return the original data, not a copy, so existing
    result projections can continue to compact their owned payload in place.
    """
    result = getattr(content, "result", _MISSING_RESULT)
    if result is not _MISSING_RESULT:
        return unwrap_tool_result(result)
    return getattr(content, "tool_result", default)
