"""Recognise only Home Assistant's single-server MCP API and its own wrappers.

No MCP imports or network lookups. A registered integration has already loaded
its own classes. Never infer a remote identity from a display prefix or digest.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from homeassistant import components
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

_MCP = "homeassistant.components.mcp"
_COORDINATOR = f"{_MCP}.coordinator"


@dataclass(slots=True)
class MCPSource:
    """One current config entry and its unambiguous original tools."""

    source_id: str
    entry: ConfigEntry
    originals: dict[str, llm.Tool]

    def original(self, tool: llm.Tool) -> llm.Tool | None:
        """Accept Core's exact wrapper or the original used on older HA."""
        native = (
            getattr(tool, "tool", None) if type(tool) is llm.NamespacedTool else tool
        )
        if (
            native is None
            or type(native)
            is not getattr(
                getattr(vars(components).get("mcp"), "coordinator", None),
                "ModelContextProtocolTool",
                None,
            )
            or getattr(native, "config_entry", self.entry) is not self.entry
            or not self.entry.data.get("url")
            or getattr(native, "server_url", None) != self.entry.data.get("url")
            or not isinstance(getattr(native, "name", None), str)
            or self.originals.get(native.name) is not native
        ):
            return None
        return native


def core_mcp_source(api: llm.API) -> MCPSource | None:
    """Bind the API to the active entry, including IDs based on an app slug."""
    if type(api) is not getattr(
        vars(components).get("mcp"), "ModelContextProtocolAPI", None
    ):
        return None
    coordinator = getattr(api, "coordinator", None)
    entry: ConfigEntry | None = getattr(coordinator, "config_entry", None)
    if (
        coordinator is None
        or entry is None
        or entry.domain != "mcp"
        or entry.disabled_by is not None
        or api.hass.config_entries.async_get_entry(entry.entry_id) is not entry
        or api.id != f"mcp-{entry.data.get('slug', entry.entry_id)}"
    ):
        raise HomeAssistantError("MCP source is no longer available")
    # Keep pre-namespace references where the API ID already pins the entry.
    # A reusable app slug alone cannot identify a previous installation.
    source_id = f"{_COORDINATOR}.ModelContextProtocolTool"
    if api.id != f"mcp-{entry.entry_id}":
        source_id = f"{source_id}:{entry.entry_id}"
    named = [
        (tool.name, tool)
        for tool in coordinator.data
        if isinstance(getattr(tool, "name", None), str)
    ]
    counts = Counter(name for name, _ in named)
    return MCPSource(
        source_id, entry, {name: tool for name, tool in named if counts[name] == 1}
    )


def still_bound(
    instance: llm.APIInstance,
    wrapper: llm.Tool,
    original: llm.Tool,
    reference: dict[str, str],
) -> bool:
    """Reject an unload, refresh, retarget or replacement during a provider turn."""
    api = instance.api
    if not any(current is api for current in llm.async_get_apis(api.hass)):
        return False
    source = core_mcp_source(api)
    return (
        source is not None
        and api.id == reference["api_id"]
        and source.source_id == reference["source_id"]
        and original.name == reference["tool_name"]
        and source.original(wrapper) is original
        and sum(source.original(tool) is original for tool in instance.tools) == 1
    )
