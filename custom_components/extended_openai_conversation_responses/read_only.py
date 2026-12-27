"""An assistant's read-only policy applies independently of model instructions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .action_timing import uses_action_timing
from .const import CONF_READ_ONLY
from .function_execution import supports_function_tool_delay
from .function_tool_policy import is_integration_owned_read_only_tool

READ_ONLY_DENIAL = "This assistant is read-only. I can't carry out that action."


def read_only_enabled(options: Mapping[str, Any] | None) -> bool:
    """Older assistants remain unchanged. A malformed explicit flag grants nothing."""
    return (
        isinstance(options, Mapping) and options.get(CONF_READ_ONLY, False) is not False
    )


def read_only_tool(tool: Mapping[str, Any]) -> bool:
    """Trust only built-in reads, without either scheduling contract.

    Custom tool names and external read-only annotations confer no authority.
    Group loading is handled separately and only projects eligible members.
    """
    spec = tool.get("spec")
    return (
        isinstance(spec, Mapping)
        and is_integration_owned_read_only_tool(tool)
        and not uses_action_timing(tool)
        and not supports_function_tool_delay(spec)
    )


def require_read_only_preserved(
    current: Mapping[str, Any], replacement: Mapping[str, Any]
) -> None:
    """Require a deliberate change in General, even for an older backup."""
    if read_only_enabled(current) and not read_only_enabled(replacement):
        raise HomeAssistantError(
            "This would turn off Read-only assistant. Use a read-only configuration "
            "or turn off Read-only assistant in General first."
        )


def require_read_only_restore(
    hass: HomeAssistant, entry: Any, subentry: Any, replacement: Mapping[str, Any]
) -> None:
    """Check both restore previews and previously prepared documents at commit."""
    live = getattr(entry, "subentries", {}).get(subentry.subentry_id, subentry)
    require_read_only_preserved(live.data, replacement)
    if read_only_enabled(replacement) and not read_only_enabled(live.data):
        from .delayed_tools import require_empty_queue_for_read_only

        require_empty_queue_for_read_only(hass, entry.entry_id, subentry.subentry_id)
