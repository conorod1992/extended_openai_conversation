"""Cheap, side-effect-free setup facts for the management Overview."""

from __future__ import annotations

from contextlib import suppress
from typing import Any

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import helpers, request
from .const import (
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_CHAT_MODEL,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_PROMPT,
    DEFAULT_API_MODE,
    DEFAULT_API_PROVIDER,
    DEFAULT_CHAT_MODEL,
    DEFAULT_PROMPT,
    MEMORY_RETRIEVAL_HYBRID,
    SUBSYSTEM_STATUS_KEY,
)
from .knowledge import KnowledgeLibrary, get_loaded_knowledge
from .management_configuration_guidance import configuration_guidance_snapshot
from .management_function_repair import management_function_tool_health
from .memory import PersistentMemory, get_loaded_memory, get_memory_mode
from .model_lifecycle import configured_lifecycle, confirmed_retirement_failure
from .provider_errors import provider_authentication_rejected

# Management loads lazily. During a file update, 7.0.0 can still own the
# running WebSocket handler and request module. Its handler surfaces HA
# errors to the caller, while an ImportError escapes as a traceback.
if not hasattr(request, "web_search_enabled"):
    raise HomeAssistantError(
        "Restart Home Assistant to finish updating Extended OpenAI, then reopen Management."
    )


def _exposed_entity_count(hass: HomeAssistant) -> int:
    """Count entities globally exposed to Home Assistant Assist."""
    return sum(
        async_should_expose(hass, conversation.DOMAIN, state.entity_id)
        for state in hass.states.async_all()
    )


def _function_health(options: dict[str, Any]) -> dict[str, Any]:
    """Summarize Function Tool state through the metadata-only Management path."""
    return management_function_tool_health(options)


def memory_health_facts(
    options: dict[str, Any],
    memory: PersistentMemory | None,
    *,
    available: bool,
    failed: bool = False,
) -> dict[str, Any]:
    """Project Memory configuration and the observed storage state."""
    hybrid = (
        memory.hybrid_status()
        if options.get(CONF_MEMORY_RETRIEVAL_MODE) == MEMORY_RETRIEVAL_HYBRID and memory
        else {}
    )
    return {
        "mode": get_memory_mode(options),
        "available": available,
        "failed": failed,
        "repair_required": bool(memory and memory.needs_storage_repair),
        "keyword_fallback": hybrid.get("status") == "lexical_fallback",
        **({"hybrid_partial_coverage": True} if hybrid.get("partial_coverage") else {}),
        **({"hybrid_reason": hybrid["reason"]} if hybrid.get("reason") else {}),
        **({"hybrid_capacity_limited": True} if hybrid.get("capacity_limited") else {}),
        **(
            {"hybrid_cache_persistence_failed": True}
            if hybrid.get("cache_persistence_failed")
            else {}
        ),
    }


def knowledge_health_facts(
    options: dict[str, Any],
    library: KnowledgeLibrary | None,
    *,
    available: bool,
    source_count: int | None,
    total_source_count: int | None,
    failed: bool = False,
) -> dict[str, Any]:
    """Project Knowledge configuration and the observed storage state."""
    return {
        "enabled": bool(options.get(CONF_KNOWLEDGE_ENABLED, False)),
        "source_count": source_count,
        **(
            {"total_source_count": total_source_count}
            if total_source_count is not None
            else {}
        ),
        "available": available,
        "failed": failed,
        "repair_required": bool(library and library.needs_storage_repair),
    }


def build_setup_health_facts(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    subentry: ConfigSubentry,
    *,
    memory_available: bool,
    knowledge_source_count: int | None,
    knowledge_total_source_count: int | None = None,
    knowledge_available: bool,
    is_admin: bool,
    function_tools_health: dict[str, Any] | None = None,
    include_exposed_entities: bool = True,
    include_function_tools: bool = True,
) -> dict[str, Any]:
    """Return only runtime facts the frontend cannot safely derive itself."""
    options = dict(subentry.data)
    prompt = str(options.get(CONF_PROMPT, DEFAULT_PROMPT))
    # A running pre-update helpers module may predate the named starter.
    guided_prompt = getattr(helpers, "GUIDED_SETUP_PROMPT", DEFAULT_PROMPT)
    prompt_state = (
        "empty"
        if not prompt.strip()
        else "starter"
        if prompt.strip() in (DEFAULT_PROMPT.strip(), guided_prompt.strip())
        else "custom"
    )

    exposed_entity_count: int | None = None
    if include_exposed_entities:
        with suppress(Exception):
            exposed_entity_count = _exposed_entity_count(hass)

    guidance = configuration_guidance_snapshot(
        entry.data, options, client=getattr(entry, "runtime_data", None)
    )
    lifecycle = configured_lifecycle(
        subentry, entry_data=entry.data, client=getattr(entry, "runtime_data", None)
    )
    lifecycle["confirmed_unavailable"] = lifecycle[
        "shutdown_reached"
    ] and confirmed_retirement_failure(
        hass, entry.entry_id, subentry.subentry_id, lifecycle["model"]
    )
    key = (entry.entry_id, subentry.subentry_id)
    statuses = hass.data.get(SUBSYSTEM_STATUS_KEY, {}).get(key, {})
    memory = get_loaded_memory(hass, *key)
    knowledge = get_loaded_knowledge(hass, *key)
    return {
        "model_lifecycle": lifecycle,
        "provider_runtime": {
            "client_loaded": getattr(entry, "runtime_data", None) is not None,
            "authentication_rejected": provider_authentication_rejected(hass, entry),
            "provider": str(entry.data.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER)),
            "model": str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)).strip(),
            "configured_api_mode": str(
                options.get(CONF_API_MODE, DEFAULT_API_MODE)
            ).strip(),
        },
        "function_tools": (
            function_tools_health
            if function_tools_health is not None
            else _function_health(options)
            if include_function_tools
            else {"loading": True}
        ),
        "prompt_state": prompt_state,
        "exposed_entities_enabled": options.get(CONF_EXPOSED_ENTITIES_ENABLED) is True,
        "exposed_entity_count": exposed_entity_count,
        "memory": memory_health_facts(
            options,
            memory,
            available=memory_available,
            failed=bool(statuses.get("persistent_memory", {}).get("error_type")),
        ),
        "knowledge": knowledge_health_facts(
            options,
            knowledge,
            available=knowledge_available,
            source_count=knowledge_source_count,
            total_source_count=knowledge_total_source_count,
            failed=bool(statuses.get("knowledge", {}).get("error_type")),
        ),
        "web_search": {
            "enabled": request.web_search_enabled(options),
            "effective_api_mode": guidance.get("effective_api_mode"),
            **dict(guidance.get("web_search", {})),
        },
        "can_manage": is_admin,
        "live_provider_tested": False,
    }


def add_setup_health(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    subentry: ConfigSubentry,
    result: dict[str, Any],
    *,
    is_admin: bool,
    function_tools_health: dict[str, Any] | None = None,
    progressive: bool = False,
) -> dict[str, Any]:
    """Add setup facts without turning a partial Overview into a request failure."""
    try:
        agent = result.get("agent", {})
        failed_keys = {
            issue.get("key")
            for issue in result.get("load_errors", [])
            if isinstance(issue, dict)
        }
        facts = build_setup_health_facts(
            hass,
            entry,
            subentry,
            memory_available=not progressive and "memories" not in failed_keys,
            knowledge_source_count=(
                agent.get("knowledge_source_count")
                if progressive
                else int(agent.get("knowledge_source_count") or 0)
            ),
            **(
                {"knowledge_total_source_count": agent["knowledge_total_source_count"]}
                if "knowledge_total_source_count" in agent
                else {}
            ),
            knowledge_available=not progressive and "knowledge" not in failed_keys,
            is_admin=is_admin,
            function_tools_health=function_tools_health,
            **(
                {"include_exposed_entities": False, "include_function_tools": False}
                if progressive
                else {}
            ),
        )
    except Exception:
        facts = {
            "unavailable": True,
            "provider_runtime": {
                "client_loaded": getattr(entry, "runtime_data", None) is not None,
                "provider": str(
                    entry.data.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER)
                ),
                "model": str(
                    subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
                ).strip(),
            },
            "can_manage": is_admin,
            "live_provider_tested": False,
        }
    if progressive:
        for kind in ("memory", "knowledge"):
            if kind in facts:
                facts[kind]["loading"] = True
        facts["function_tools"] = (
            facts.get("function_tools") or function_tools_health or {"loading": True}
        )
        facts["exposed_entity_count_loading"] = True
    return {**result, "setup_health": facts}
