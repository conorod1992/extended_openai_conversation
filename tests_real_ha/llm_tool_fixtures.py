"""Construct results for synthetic tools registered with the real HA LLM API."""

from typing import Any

from homeassistant.helpers import llm


def native_tool_result(data: dict[str, Any]) -> Any:
    """Return HA's native result on releases with envelopes and raw data before that."""
    result_type = getattr(llm, "ToolResult", None)
    return result_type(data=data) if result_type is not None else data
