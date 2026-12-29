"""Report saved references needing human review without changing their targets."""

from collections.abc import Callable, Mapping
import logging
import re
from typing import Any, TypedDict

import yaml

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import CONF_FUNCTION_TOOLS, DOMAIN
from .yaml_serialization import load_authored_config

_LOGGER = logging.getLogger(__name__)
_SOURCE = "homeassistant.components.mcp.coordinator.ModelContextProtocolTool"


def _label(value: Any) -> str:
    return re.sub(r"[^\w .:-]", " ", str(value))[:100]


def _references(node: Any, entry_id: str) -> bool:
    """Visit each container once, even with repeated or cyclic YAML aliases."""
    visited: set[int] = set()
    stack = [node]
    while stack:
        current = stack.pop()
        if not isinstance(current, (list, tuple, Mapping)) or id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, Mapping):
            if current.get("agent_id") == entry_id:
                return True
            stack.extend(current.values())
        else:
            stack.extend(current)
    return False


def alias_users(hass: HomeAssistant, entry_id: str) -> list[str]:
    """Inventory static references only. Never copy templates or action data."""
    found: list[str] = []
    if "assist_pipeline" in hass.config.components:
        from homeassistant.components.assist_pipeline import async_get_pipelines

        found.extend(
            _label(p.name)
            for p in async_get_pipelines(hass)
            if p.conversation_engine == entry_id
        )
    for entity in getattr(hass.data.get("automation"), "entities", ()):
        if _references(getattr(entity, "raw_config", None), entry_id):
            found.append(_label(entity.entity_id))
    return sorted(found)


def _decode_tools(documents: set[str]) -> dict[str, Any]:
    """Decode saved YAML outside the event loop, isolating damaged siblings."""
    decoded = {}
    for raw in documents:
        try:
            decoded[raw] = load_authored_config(raw)
        except yaml.YAMLError:
            continue
    return decoded


async def replaced_tools(hass: HomeAssistant, entry: ConfigEntry) -> list[str] | None:
    """A slug may now refer to another MCP installation. Do not query servers."""
    affected = []
    documents = {
        tools
        for child in entry.subentries.values()
        if isinstance(tools := child.data.get(CONF_FUNCTION_TOOLS), str) and tools
    }
    decoded = (
        await hass.async_add_executor_job(_decode_tools, documents) if documents else {}
    )
    for child in entry.subentries.values():
        tools = child.data.get(CONF_FUNCTION_TOOLS)
        if isinstance(tools, str) and tools:
            if tools not in documents:
                # A newer configuration has its own review in flight.
                return None
            tools = decoded.get(tools)
        if not isinstance(tools, list):
            continue
        for tool in tools:
            ref = tool.get("function") if isinstance(tool, Mapping) else None
            if not isinstance(ref, Mapping) or ref.get("type") != "ha_llm":
                continue
            source, api = ref.get("source_id"), ref.get("api_id")
            if not isinstance(api, str) or not api.startswith("mcp-"):
                continue
            if source == _SOURCE:
                expected = api[4:]
            elif isinstance(source, str) and source.startswith(_SOURCE + ":"):
                expected = source[len(_SOURCE) + 1 :]
            else:
                continue
            server = hass.config_entries.async_get_entry(expected)
            if (
                server is None
                or server.domain != "mcp"
                or server.data.get("slug", expected) != api[4:]
            ):
                affected.append(
                    f"{_label(child.title)} / {_label(ref.get('tool_name'))}"
                )
    return sorted(set(affected))


class _IssueOwner(TypedDict, total=False):
    config_entry_id: str


def issue_owner(entry: ConfigEntry) -> _IssueOwner:
    """Core 2026.11+ hides entry-scoped issues while the entry is disabled."""
    if hasattr(ir.IssueRegistry, "async_is_hidden"):
        return {"config_entry_id": entry.entry_id}
    return {}


def setup_legacy_issue_cleanup(hass: HomeAssistant) -> None:
    """Older Core has no entry-scoped issues. Observe disable even after failed setup."""
    if hasattr(ir.IssueRegistry, "async_is_hidden"):
        return
    from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    @callback
    def changed(change: Any, entry: ConfigEntry) -> None:
        if entry.domain == DOMAIN and entry.disabled_by is not None:
            from .provider_errors import forget_provider_authentication_rejection

            clear_reviews(hass, entry)
            forget_provider_authentication_rejection(hass, entry)

    async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed)


def clear_reviews(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for key in ("shared_assistant", "reselect_mcp"):
        ir.async_delete_issue(hass, DOMAIN, f"{key}_{entry.entry_id}")


async def async_review_references(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Optional compatibility inspection must never prevent an entry loading."""
    for key in ("shared_assistant", "reselect_mcp"):
        issue_id = f"{key}_{entry.entry_id}"
        try:
            if key == "shared_assistant":
                if (
                    sum(
                        c.subentry_type == "conversation"
                        for c in entry.subentries.values()
                    )
                    < 2
                ):
                    ir.async_delete_issue(hass, DOMAIN, issue_id)
                    continue
                names = alias_users(hass, entry.entry_id)
            else:
                replaced = await replaced_tools(hass, entry)
                if replaced is None:
                    return
                names = replaced
            if not names or getattr(entry, "disabled_by", None) is not None:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
                continue
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                **issue_owner(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=key,
                translation_placeholders={
                    "connection": _label(entry.title),
                    "items": ", ".join(names),
                },
            )
        except Exception:
            _LOGGER.warning(
                "Unable to check %s references. Review saved selections manually", key
            )


@callback
def review_references(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Tie outstanding review work to the entry's lifetime."""
    if isinstance(entry, ConfigEntry):
        _ = entry.async_create_background_task(
            hass, async_review_references(hass, entry), "EOAI reference review"
        )


def watch_references(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if not isinstance(entry, ConfigEntry):
        return

    @callback
    def refresh(event: Any) -> None:
        review_references(hass, entry)

    from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    @callback
    def changed(change: Any, other: ConfigEntry) -> None:
        if other.domain == "mcp":
            review_references(hass, entry)

    entry.async_on_unload(
        async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, changed)
    )
    if hass.is_running:
        review_references(hass, entry)
    else:
        cancel_start: Callable[[], None] | None = None

        @callback
        def started(event: Any) -> None:
            nonlocal cancel_start
            cancel_start = None  # Core already removed the one-shot listener.
            refresh(event)

        @callback
        def cancel_pending_start() -> None:
            nonlocal cancel_start
            if cancel_start is not None:
                cancel_start()
                cancel_start = None

        cancel_start = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, started)
        entry.async_on_unload(cancel_pending_start)
    entry.async_on_unload(hass.bus.async_listen("automation_reloaded", refresh))
