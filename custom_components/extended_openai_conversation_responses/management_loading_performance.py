"""Management navigation catalogs, bounded Overview data and config snapshots."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import logging
from time import perf_counter
from typing import Any, TypeVar

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import (
    AGENT_CONFIG_FIELDS,
    PERSISTED_AGENT_DEFAULT_OVERRIDES,
    agent_config_value_snapshot,
    validate_function_groups,
    validate_function_tools,
)
from .const import (
    CONF_API_PROVIDER,
    CONF_ARCHIVE_ENABLED,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_KNOWLEDGE_ENABLED,
    CONF_TEMPORARY_MEMORY,
    DEFAULT_API_PROVIDER,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_CHAT_MODEL,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_TEMPORARY_MEMORY,
    DOMAIN,
    GUEST_POLICY_VERSION,
)
from .conversation_archive import async_get_archive
from .feature_status import management_feature_status
from .function_configuration_repair import resolved_function_tool_state
from .function_groups import effective_configured_function_names, safe_function_groups
from .guest_mode import async_get_guest_mode, get_loaded_guest_mode
from .knowledge import async_get_knowledge, get_loaded_knowledge
from .management_function_repair import (
    group_collection_is_addressable,
    management_function_tool_health,
    peek_function_tool_health,
    persisted_config_projection,
    repair_state_for_projection,
)
from .management_history_queries import usage_summary
from .management_projections import (
    async_scope_catalog_projection,
    overview_agent_projection,
    settings_snapshot,
)
from .management_setup_health import (
    add_setup_health,
    build_setup_health_facts,
    knowledge_health_facts,
    memory_health_facts,
)
from .memory import async_get_memory, get_memory_mode
from .operational_errors import log_handled_failure
from .temporary_memory import async_get_temporary_memory
from .usage import async_get_usage
from .yaml_serialization import load_authored_config

_T = TypeVar("_T")
_LOGGER = logging.getLogger(__name__)


def _agent_identity(
    entry: Any, subentry: Any, options: dict[str, Any]
) -> dict[str, Any]:
    """Catalogue membership is configuration identity, not subsystem health."""
    return {
        "entry_id": entry.entry_id,
        "entry_title": entry.title,
        "subentry_id": subentry.subentry_id,
        "title": subentry.title,
        "provider": entry.data.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER),
        "model": options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL),
    }


def _ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


def _guest_has_ha_exclusions(options: dict[str, Any]) -> bool:
    return any(
        options.get(key)
        for key in (
            "guest_excluded_labels",
            "guest_excluded_areas",
            "guest_excluded_domains",
            "guest_excluded_entities",
        )
    )


def _overview_guest_status(
    status: dict[str, Any], options: dict[str, Any]
) -> dict[str, Any]:
    """Keep primary, detail and cached Overview status projections complete."""
    visibility = _guest_has_ha_exclusions(options)
    control = options.get(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS) is True and any(
        options.get(key)
        for key in (
            CONF_GUEST_CONTROL_EXCLUDED_AREAS,
            CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
            CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
            CONF_GUEST_CONTROL_EXCLUDED_LABELS,
        )
    )
    return {
        **status,
        "has_home_assistant_exclusions": visibility,
        "has_home_assistant_restrictions": (
            visibility
            or control
            or options.get(CONF_GUEST_POLICY_VERSION) != GUEST_POLICY_VERSION
        ),
    }


def _agent_snapshot(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    config: dict[str, Any] | None = None,
    title: str | None = None,
    memory_count: int = 0,
    knowledge_source_count: int = 0,
    knowledge_total_source_count: int | None = None,
    tokens_today: int = 0,
    guest_status: dict[str, Any] | None = None,
    function_tools_health: dict[str, Any] | None = None,
    function_tools_ms: float | None = None,
    performance: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Build the cheap frontend metadata shared by bootstrap and overview."""
    started = perf_counter()
    options = config if config is not None else dict(subentry.data)
    metadata_errors: list[dict[str, str]] = []
    if function_tools_health is None:
        function_tools_health = peek_function_tool_health(options)
    if function_tools_health is None and config is not None:
        tools = config.get(CONF_FUNCTION_TOOLS)
        if isinstance(tools, list):
            function_tools_health = {
                "enabled_count": sum(
                    tool.get("enabled", True) is True
                    for tool in tools
                    if isinstance(tool, dict)
                ),
            }
    measured_function_tools_ms = function_tools_ms or 0.0
    if performance is not None:
        performance["function_tools_ms"] = measured_function_tools_ms
    function_issue = (function_tools_health or {}).get("validation_error")
    phase = perf_counter()
    if guest_status is None:
        loaded_guest = get_loaded_guest_mode(hass, entry.entry_id, subentry.subentry_id)
        try:
            if loaded_guest is not None and not loaded_guest.initialized:
                raise HomeAssistantError("Guest Mode status is not initialized")
            guest_status = (
                dict(loaded_guest.status())
                if loaded_guest is not None
                else {"state": "unloaded", "currently_active": False}
            )
        except HomeAssistantError, ValueError, OSError:
            guest_status = {"state": "unavailable", "currently_active": None}
            metadata_errors.append({"key": "guest_mode", "label": "Guest Mode"})
    else:
        guest_status = dict(guest_status)
    guest_status = _overview_guest_status(guest_status, options)
    if performance is not None:
        performance["guest_status_ms"] = _ms(phase)
    snapshot = {
        **_agent_identity(entry, subentry, options),
        "title": title if title is not None else subentry.title,
        "memory_mode": get_memory_mode(options),
        "temporary_memory": options.get(
            CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY
        ),
        "memory_count": memory_count,
        "knowledge_enabled": bool(options.get(CONF_KNOWLEDGE_ENABLED, False)),
        "knowledge_source_count": knowledge_source_count,
        "knowledge_total_source_count": knowledge_total_source_count,
        "function_count": (
            int(function_tools_health["enabled_count"])
            if function_tools_health is not None
            else None
        ),
        "function_group_count": (
            len(groups)
            if group_collection_is_addressable(
                groups := options.get(
                    CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)
                )
            )
            else None
        ),
        "archive_enabled": bool(
            options.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        ),
        "tokens_today": tokens_today,
        "guest_mode": guest_status,
    }
    if knowledge_total_source_count is None:
        loaded = get_loaded_knowledge(hass, entry.entry_id, subentry.subentry_id)
        if loaded is not None:
            try:
                if not loaded.initialized:
                    raise RuntimeError("Knowledge Library has not been initialized")
                knowledge_source_count = int(loaded.source_count)
                snapshot["knowledge_source_count"] = knowledge_source_count
                knowledge_total_source_count = int(loaded.total_source_count)
                snapshot["knowledge_total_source_count"] = knowledge_total_source_count
            except HomeAssistantError, RuntimeError, ValueError, OSError:
                snapshot["knowledge_source_count"] = None
                metadata_errors.append(
                    {"key": "knowledge", "label": "Knowledge Library"}
                )
    phase = perf_counter()
    snapshot["feature_status"] = management_feature_status(
        options,
        knowledge_source_count=snapshot["knowledge_source_count"],
        knowledge_total_source_count=knowledge_total_source_count,
    )
    if snapshot["knowledge_source_count"] is None:
        snapshot["feature_status"]["knowledge"].update(
            state="unavailable", label="Unavailable"
        )
    if snapshot["function_group_count"] is None:
        metadata_errors.append(
            {"key": "function_groups", "label": "Function Groups (repair required)"}
        )
    # Explicitly clear old warnings when frontend projections merge a recovered
    # snapshot into an existing catalogue row.
    snapshot["metadata_errors"] = metadata_errors
    if performance is not None:
        performance["feature_status_ms"] = _ms(phase)
    if function_issue is not None:
        snapshot["configuration_issue"] = {
            "field": CONF_FUNCTION_TOOLS,
            "message": function_issue,
            "repairable": True,
        }
    if performance is not None:
        performance["total_ms"] = _ms(started)
    return snapshot


async def async_agent_catalog(
    hass: HomeAssistant, user_id: str, is_admin: bool
) -> dict[str, Any]:
    """Return startup navigation metadata without loading memory/archive scopes."""
    del user_id
    started = perf_counter()
    agents: list[dict[str, Any]] = []
    snapshot_timings: list[dict[str, float]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        for subentry in entry.subentries.values():
            if subentry.subentry_type != "conversation":
                continue
            timing: dict[str, float] = {}
            try:
                snapshot = _agent_snapshot(
                    hass,
                    entry,
                    subentry,
                    function_tools_health=peek_function_tool_health(
                        dict(subentry.data)
                    ),
                    performance=timing,
                )
            except Exception as err:
                # This read-only presentation boundary must preserve navigation
                # and repair access even for an unforeseen metadata failure.
                # Cancellation and other BaseExceptions still propagate.
                log_handled_failure(
                    _LOGGER, "Assistant catalogue metadata unavailable", err
                )
                snapshot = {
                    **_agent_identity(entry, subentry, dict(subentry.data)),
                    "metadata_errors": [
                        {"key": "metadata", "label": "Assistant status"}
                    ],
                    "guest_mode": {"state": "unavailable", "currently_active": None},
                    "knowledge_source_count": None,
                    "knowledge_total_source_count": None,
                    "function_group_count": None,
                    "function_count": None,
                    "feature_status": {},
                }
            agents.append(overview_agent_projection(snapshot, is_admin=is_admin))
            snapshot_timings.append(timing)
    timings: dict[str, Any] = {
        "total_ms": _ms(started),
        "agent_count": len(agents),
        "snapshots": snapshot_timings,
    }
    return {"agents": agents, "is_admin": is_admin, "_performance": timings}


async def async_scope_catalog(
    hass: HomeAssistant,
    user_id: str,
    is_admin: bool,
    entry_id: str,
    subentry_id: str,
    *,
    scope_kind: str = "all",
) -> dict[str, Any]:
    """Load only the count family needed by the current Management route."""
    if scope_kind not in {"all", "archive", "memory", "temporary"}:
        raise ValueError("scope_kind must be all, archive, memory, or temporary")

    memory_counts: dict[str, int] = {}
    conversation_counts: dict[str, int] = {}
    temporary_counts: dict[str, int] = {}

    if scope_kind == "all":
        memory, archive, temporary_memory = await asyncio.gather(
            async_get_memory(hass, entry_id, subentry_id),
            async_get_archive(hass, entry_id, subentry_id),
            async_get_temporary_memory(hass, entry_id, subentry_id),
        )
        memory_counts = memory.scope_counts()
        conversation_counts = archive.scope_counts()
        temporary_counts = temporary_memory.owner_counts()
    elif scope_kind == "archive":
        archive = await async_get_archive(hass, entry_id, subentry_id)
        conversation_counts = archive.scope_counts()
    elif scope_kind == "memory":
        memory = await async_get_memory(hass, entry_id, subentry_id)
        memory_counts = memory.scope_counts()
    else:
        temporary_memory = await async_get_temporary_memory(hass, entry_id, subentry_id)
        temporary_counts = temporary_memory.owner_counts()

    return {
        "scopes": await async_scope_catalog_projection(
            hass,
            user_id,
            is_admin,
            memory_counts,
            conversation_counts,
            temporary_counts,
        )
    }


async def async_overview_primary(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    is_admin: bool,
) -> dict[str, Any]:
    """Return the cheap authoritative Overview shell without Store initialization."""
    started = perf_counter()
    options = dict(subentry.data)
    function_tools_started = perf_counter()
    function_tools_health = peek_function_tool_health(options)
    function_tools_ms = _ms(function_tools_started)

    agent_timing: dict[str, float] = {}
    projection_started = perf_counter()
    agent = _agent_snapshot(
        hass,
        entry,
        subentry,
        function_tools_health=function_tools_health,
        function_tools_ms=function_tools_ms,
        performance=agent_timing,
    )
    result = {
        "agent": agent,
        "usage": {},
        "conversations": settings_snapshot(options),
        "load_errors": [],
        "loading": {
            "usage": True,
            "memory": True,
            "knowledge": True,
            "guest_mode": True,
            "setup_health": True,
        },
    }
    projection_ms = _ms(projection_started)

    health_started = perf_counter()
    try:
        facts = build_setup_health_facts(
            hass,
            entry,
            subentry,
            memory_available=False,
            knowledge_source_count=int(agent.get("knowledge_source_count") or 0),
            knowledge_available=False,
            is_admin=is_admin,
            function_tools_health=function_tools_health,
            include_exposed_entities=False,
            include_function_tools=False,
        )
        facts["memory"] = {**dict(facts.get("memory", {})), "loading": True}
        facts["knowledge"] = {**dict(facts.get("knowledge", {})), "loading": True}
        if function_tools_health is None:
            facts["function_tools"] = {"loading": True}
        facts["exposed_entity_count_loading"] = True
        result["setup_health"] = facts
    except Exception:
        result["setup_health"] = {
            "unavailable": True,
            "function_tools": (
                function_tools_health
                if function_tools_health is not None
                else {"loading": True}
            ),
            "exposed_entity_count_loading": True,
            "provider_runtime": {
                "client_loaded": getattr(entry, "runtime_data", None) is not None,
                "provider": str(
                    entry.data.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER)
                ),
                "model": str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)).strip(),
            },
            "can_manage": is_admin,
            "live_provider_tested": False,
        }

    result["_performance"] = {
        "projection_ms": projection_ms,
        "agent_snapshot": agent_timing,
        "setup_health_ms": _ms(health_started),
        "total_ms": _ms(started),
    }
    return result


async def async_overview_detail(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    is_admin: bool,
    kind: str,
) -> dict[str, Any]:
    """Load one independent storage-backed Overview detail."""
    entry_id = str(entry.entry_id)
    subentry_id = str(subentry.subentry_id)
    started = perf_counter()

    if kind == "usage":
        usage = usage_summary(await async_get_usage(hass, entry_id, subentry_id))
        if not is_admin:
            usage["latest"] = None
        tokens_today = int(usage["today"].get("total_tokens", 0))
        return {
            "kind": kind,
            "usage": usage,
            "agent": {"tokens_today": tokens_today},
            "_performance": {"total_ms": _ms(started)},
        }

    if kind == "memory":
        memory = await async_get_memory(hass, entry_id, subentry_id)
        return {
            "kind": kind,
            "agent": {"memory_count": int(memory.memory_count)},
            "setup_health": {
                "memory": {
                    **memory_health_facts(dict(subentry.data), memory, available=True),
                    "loading": False,
                },
                "can_manage": is_admin,
            },
            "_performance": {"total_ms": _ms(started)},
        }

    if kind == "knowledge":
        knowledge = await async_get_knowledge(hass, entry_id, subentry_id)
        source_count = int(knowledge.source_count)
        total_source_count = int(knowledge.total_source_count)
        return {
            "kind": kind,
            "agent": {
                "knowledge_source_count": source_count,
                "knowledge_total_source_count": total_source_count,
                "feature_status": management_feature_status(
                    dict(subentry.data),
                    knowledge_source_count=source_count,
                    knowledge_total_source_count=total_source_count,
                ),
            },
            "setup_health": {
                "knowledge": {
                    **knowledge_health_facts(
                        dict(subentry.data),
                        knowledge,
                        available=True,
                        source_count=source_count,
                        total_source_count=total_source_count,
                    ),
                    "loading": False,
                },
                "can_manage": is_admin,
            },
            "_performance": {"total_ms": _ms(started)},
        }

    if kind == "guest_mode":
        guest = await async_get_guest_mode(hass, entry_id, subentry_id)
        return {
            "kind": kind,
            "agent": {
                "guest_mode": _overview_guest_status(
                    guest.status(), dict(subentry.data)
                )
            },
            "_performance": {"total_ms": _ms(started)},
        }

    if kind == "setup_health":
        phase = perf_counter()
        options = dict(subentry.data)
        health = dict(management_function_tool_health(options))
        tools, _, _, _ = resolved_function_tool_state(options)
        groups = safe_function_groups(options, tools)
        effective_count = len(
            effective_configured_function_names(
                options, tools, groups, assume_ha_available=True
            )
        )
        health["effective_count"] = effective_count
        group_repair, _ = repair_state_for_projection(
            persisted_config_projection(subentry)
        )
        if group_repair is not None:
            health["invalid_group_count"] = len(group_repair.group_issues)
        function_tools_ms = _ms(phase)
        try:
            from .management_setup_health import _exposed_entity_count

            exposure = _exposed_entity_count(hass)
        except Exception:
            exposure = None
        return {
            "kind": kind,
            "agent": {
                "function_count": int(health.get("enabled_count", 0)),
                "effective_function_count": effective_count,
                **(
                    {
                        "configuration_issue": {
                            "field": CONF_FUNCTION_TOOLS,
                            "message": health["validation_error"],
                            "repairable": True,
                        }
                    }
                    if health.get("validation_error")
                    else {}
                ),
            },
            "setup_health": {
                "function_tools": health,
                "exposed_entity_count": exposure,
                "exposed_entity_count_loading": False,
                "can_manage": is_admin,
            },
            "_performance": {
                "function_tools_ms": function_tools_ms,
                "total_ms": _ms(started),
            },
        }

    raise ValueError(
        "kind must be usage, memory, knowledge, guest_mode, or setup_health"
    )


async def async_overview_summary(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    *,
    is_admin: bool,
) -> dict[str, Any]:
    """Load and bound the already-selected agent's Overview in one request."""
    entry_id = str(entry.entry_id)
    subentry_id = str(subentry.subentry_id)

    started = perf_counter()
    loader_timings: dict[str, float] = {}

    async def timed(name: str, awaitable: Awaitable[_T]) -> _T:
        phase = perf_counter()
        try:
            return await awaitable
        finally:
            loader_timings[name] = _ms(phase)

    usage_result, memory_result, knowledge_result, guest_result = await asyncio.gather(
        timed("usage_load_ms", async_get_usage(hass, entry_id, subentry_id)),
        timed("memory_load_ms", async_get_memory(hass, entry_id, subentry_id)),
        timed("knowledge_load_ms", async_get_knowledge(hass, entry_id, subentry_id)),
        timed("guest_load_ms", async_get_guest_mode(hass, entry_id, subentry_id)),
        return_exceptions=True,
    )

    load_errors: list[dict[str, str]] = []

    def record_failure(key: str, label: str, error: BaseException) -> None:
        load_errors.append(
            {
                "key": key,
                "label": label,
                "message": str(error) or type(error).__name__,
            }
        )

    usage: dict[str, Any] = {}
    tokens_today = 0
    if isinstance(usage_result, BaseException):
        record_failure("usage", "Usage", usage_result)
    else:
        usage = usage_summary(usage_result)
        if not is_admin:
            usage["latest"] = None
        tokens_today = int(usage["today"].get("total_tokens", 0))

    memory_count = 0
    if isinstance(memory_result, BaseException):
        record_failure("memories", "Memory", memory_result)
    else:
        memory_count = int(memory_result.memory_count)

    knowledge_source_count = 0
    knowledge_total_source_count = None
    if isinstance(knowledge_result, BaseException):
        record_failure("knowledge", "Knowledge", knowledge_result)
    else:
        knowledge_source_count = int(knowledge_result.source_count)
        knowledge_total_source_count = int(knowledge_result.total_source_count)

    guest_status: dict[str, Any] | None = None
    if isinstance(guest_result, BaseException):
        record_failure("guest_mode", "Guest Mode", guest_result)
    else:
        guest_status = guest_result.status()

    function_tools_started = perf_counter()
    function_tools_health = management_function_tool_health(dict(subentry.data))
    function_tools_ms = _ms(function_tools_started)

    projection_started = perf_counter()
    agent_timing: dict[str, float] = {}
    result = {
        "agent": _agent_snapshot(
            hass,
            entry,
            subentry,
            memory_count=memory_count,
            knowledge_source_count=knowledge_source_count,
            knowledge_total_source_count=knowledge_total_source_count,
            tokens_today=tokens_today,
            guest_status=guest_status,
            function_tools_health=function_tools_health,
            function_tools_ms=function_tools_ms,
            performance=agent_timing,
        ),
        "usage": usage,
        "conversations": settings_snapshot(dict(subentry.data)),
        "load_errors": load_errors,
    }
    projection_ms = _ms(projection_started)
    health_started = perf_counter()
    result = add_setup_health(
        hass,
        entry,
        subentry,
        result,
        is_admin=is_admin,
        function_tools_health=function_tools_health,
    )
    timings: dict[str, Any] = {
        **loader_timings,
        "projection_ms": projection_ms,
        "agent_snapshot": agent_timing,
        "setup_health_ms": _ms(health_started),
        "total_ms": _ms(started),
    }
    result["_performance"] = timings
    return result


def _snapshot_normalized_configuration(
    config: dict[str, Any], *, validated: bool = False, provider: str | None = None
) -> dict[str, Any]:
    """Project decoded Functions; raw persisted sources use agent_config_snapshot."""
    snapshot = agent_config_value_snapshot(
        {
            **PERSISTED_AGENT_DEFAULT_OVERRIDES,
            **{
                key: value
                for key, value in config.items()
                if key in AGENT_CONFIG_FIELDS
            },
        },
        provider=provider,
    )
    configured = snapshot[CONF_FUNCTION_TOOLS]
    if validated:
        function_tools = [] if configured is None else configured
        if isinstance(function_tools, str):
            function_tools = load_authored_config(function_tools) or []
    else:
        function_tools = validate_function_tools(configured)
    snapshot[CONF_FUNCTION_TOOLS] = function_tools
    if not validated:
        snapshot[CONF_FUNCTION_GROUPS] = validate_function_groups(
            snapshot[CONF_FUNCTION_GROUPS], function_tools
        )
    return snapshot
