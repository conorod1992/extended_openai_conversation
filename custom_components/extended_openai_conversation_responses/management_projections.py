"""Reusable Management backend projections.

These helpers own frontend-facing data projections that are shared by the
Management command orchestrator and loading/catalog code. They intentionally
depend only on domain/configuration owners, never on management_ui.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from types import MappingProxyType
from typing import Any

from homeassistant.core import HomeAssistant

from .agent_config import agent_config_defaults, normalize_agent_numeric_values
from .const import (
    API_MODE_OPTIONS,
    API_PROVIDERS,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_FUNCTION_TOOLS,
    CONF_SHARED_ARCHIVE_ENABLED,
    CONF_SHARED_MEMORY_MODE,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    CONF_VOICE_DEFAULT_USER_ID,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    SHARED_MEMORY_MODES,
    TEMPORARY_MEMORY_OPTIONS,
)
from .memory import ANONYMOUS_USER_ID
from .scope import SHARED_HOUSEHOLD_SCOPE_ID, recipient_labels

_FUNCTION_HEALTH_MESSAGE = "Some Function Tools are unavailable. Ask an administrator to review the configuration."
_PROVIDER_KEYS = {provider["key"] for provider in API_PROVIDERS}
_API_MODE_KEYS = {mode["key"] for mode in API_MODE_OPTIONS}
_GUEST_STATUS_FIELDS = (
    "state",
    "active_from",
    "active_until",
    "indefinite",
    "currently_active",
    "scheduled",
    "source",
    "updated_at",
    "has_home_assistant_exclusions",
    "has_home_assistant_restrictions",
)
_FEATURE_STATUS_FIELDS = {
    "memory": (
        "state",
        "label",
        "summary",
        "detail",
        "enabled",
        "mode",
        "automatic_inclusion_limit",
        "automatic_inclusion_enabled",
        "shared_memory_enabled",
        "shared_memory_mode",
    ),
    "knowledge": (
        "state",
        "label",
        "summary",
        "detail",
        "enabled",
        "available",
        "source_count",
        "total_source_count",
    ),
}
_SETUP_HEALTH_FIELDS = {
    "model_lifecycle": (
        "model",
        "status",
        "deprecated_at",
        "shutdown_at",
        "lifecycle_note",
        "shutdown_reached",
        "confirmed_unavailable",
    ),
    "provider_runtime": (
        "client_loaded",
        "authentication_rejected",
        "provider",
        "model",
        "configured_api_mode",
    ),
    "function_tools": (
        "unavailable",
        "loading",
        "usable_count",
        "enabled_count",
        "invalid_count",
        "total_count",
        "isolatable",
        "effective_count",
        "invalid_group_count",
    ),
    "memory": (
        "mode",
        "available",
        "failed",
        "repair_required",
        "keyword_fallback",
        "hybrid_partial_coverage",
        "hybrid_reason",
        "hybrid_capacity_limited",
        "hybrid_cache_persistence_failed",
        "loading",
    ),
    "knowledge": (
        "enabled",
        "source_count",
        "total_source_count",
        "available",
        "failed",
        "repair_required",
        "loading",
    ),
    "web_search": (
        "enabled",
        "effective_api_mode",
        "available",
        "reason",
        "hosted_tools_supported",
    ),
}


def _public_scalars(source: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    """Select named wire scalars without passing nested configuration through."""
    return {
        key: source[key]
        for key in keys
        if key in source and type(source[key]) in (str, bool, int, float, type(None))
    }


def _public_sections(
    source: Mapping[str, Any], sections: Mapping[str, tuple[str, ...]]
) -> dict[str, Any]:
    return {
        name: _public_scalars(value, keys)
        for name, keys in sections.items()
        if isinstance(value := source.get(name), Mapping)
    }


def overview_agent_projection(
    agent: dict[str, Any], *, is_admin: bool
) -> dict[str, Any]:
    """Share the non-admin assistant row contract across catalogue and Overview."""
    if is_admin:
        return agent
    result = _public_scalars(
        agent,
        (
            "entry_id",
            "entry_title",
            "subentry_id",
            "title",
            "provider",
            "model",
            "memory_mode",
            "temporary_memory",
            "memory_count",
            "knowledge_enabled",
            "knowledge_source_count",
            "knowledge_total_source_count",
            "function_count",
            "effective_function_count",
            "function_group_count",
            "archive_enabled",
            "read_only",
            "tokens_today",
        ),
    )
    if isinstance(guest := agent.get("guest_mode"), Mapping):
        result["guest_mode"] = _public_scalars(guest, _GUEST_STATUS_FIELDS)
    if isinstance(features := agent.get("feature_status"), Mapping):
        statuses = _public_sections(features, _FEATURE_STATUS_FIELDS)
        if (memory := statuses.get("memory")) and memory.get(
            "shared_memory_mode"
        ) not in SHARED_MEMORY_MODES:
            memory.pop("shared_memory_mode", None)
        result["feature_status"] = statuses
    if "metadata_errors" in agent:
        result["metadata_errors"] = [
            _public_scalars(issue, ("key", "label"))
            for issue in agent["metadata_errors"]
            if isinstance(issue, Mapping)
        ]
    if "provider" in result and result["provider"] not in _PROVIDER_KEYS:
        result["provider"] = "unknown"
    temporary_memory = result.get("temporary_memory")
    if (
        not isinstance(temporary_memory, bool)
        and temporary_memory not in TEMPORARY_MEMORY_OPTIONS
    ):
        result.pop("temporary_memory", None)
    issue = agent.get("configuration_issue")
    if isinstance(issue, Mapping) and issue.get("field") == CONF_FUNCTION_TOOLS:
        result["configuration_issue"] = {
            "field": CONF_FUNCTION_TOOLS,
            "message": _FUNCTION_HEALTH_MESSAGE,
            "repairable": True,
        }
    return result


def _public_overview_health(facts: dict[str, Any]) -> dict[str, Any]:
    """Expose status and counts without authored values or administrator diagnostics."""
    result = _public_scalars(
        facts,
        (
            "unavailable",
            "prompt_state",
            "exposed_entity_count",
            "exposed_entity_count_loading",
            "can_manage",
            "live_provider_tested",
        ),
    )
    result.update(_public_sections(facts, _SETUP_HEALTH_FIELDS))
    if provider := result.get("provider_runtime"):
        if provider.get("provider") not in _PROVIDER_KEYS:
            provider.pop("provider", None)
        if provider.get("configured_api_mode") not in _API_MODE_KEYS:
            provider.pop("configured_api_mode", None)
    if (web_search := result.get("web_search")) and web_search.get(
        "effective_api_mode"
    ) not in _API_MODE_KEYS:
        web_search.pop("effective_api_mode", None)
    tools = facts.get("function_tools")
    if isinstance(tools, Mapping) and tools.get("validation_error"):
        result["function_tools"]["validation_error"] = _FUNCTION_HEALTH_MESSAGE
    return result


def conversation_settings_projection(
    settings: dict[str, Any], *, is_admin: bool
) -> dict[str, Any]:
    """Expose settings used by retained-data views according to the caller's role."""
    if is_admin:
        return settings
    result = {
        key: settings[key]
        for key, expected in (
            (CONF_ARCHIVE_ENABLED, bool),
            (CONF_ARCHIVE_RETENTION_DAYS, int),
            (CONF_ARCHIVE_MODEL_SEARCH_ENABLED, bool),
            (CONF_SHARED_ARCHIVE_ENABLED, bool),
            (CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES, int),
            (CONF_USAGE_REQUEST_RETENTION_DAYS, int),
            (CONF_USAGE_RUN_RETENTION_DAYS, int),
        )
        if key in settings
        and (settings[key] is None or type(settings[key]) is expected)
    }
    if settings.get(CONF_SHARED_MEMORY_MODE) in SHARED_MEMORY_MODES:
        result[CONF_SHARED_MEMORY_MODE] = settings[CONF_SHARED_MEMORY_MODE]
    return result


def overview_projection(overview: dict[str, Any], *, is_admin: bool) -> dict[str, Any]:
    """Share the non-admin wire contract for primary, detail and combined reads."""
    if is_admin:
        return overview
    result = _public_scalars(overview, ("kind",))
    if "agent" in overview:
        result["agent"] = overview_agent_projection(overview["agent"], is_admin=False)
    if "setup_health" in overview:
        result["setup_health"] = _public_overview_health(overview["setup_health"])
    if "conversations" in overview:
        result["conversations"] = conversation_settings_projection(
            overview["conversations"], is_admin=False
        )
    if "usage" in overview:
        usage = overview["usage"]
        result["usage"] = {
            **{
                key: usage[key]
                for key in (
                    "lifetime",
                    "today",
                    "month",
                    "storage_warning",
                    "totals_available",
                )
                if key in usage
            },
            **({"latest": None} if "latest" in usage else {}),
        }
    if "loading" in overview:
        result["loading"] = _public_scalars(
            overview["loading"],
            ("usage", "memory", "knowledge", "guest_mode", "setup_health"),
        )
    if "load_errors" in overview:
        result["load_errors"] = [
            {
                **_public_scalars(issue, ("key", "label")),
                "message": "Status is unavailable.",
            }
            for issue in overview["load_errors"]
            if isinstance(issue, Mapping)
        ]
    return result


def _memory_scope(scope_id: str) -> str:
    """Return the persistent-memory owner key represented by a Management scope."""
    return scope_id.removeprefix("user:") if scope_id.startswith("user:") else scope_id


async def async_scope_catalog_projection(
    hass: HomeAssistant,
    user_id: str,
    is_admin: bool,
    memory_counts: dict[str, int] | None = None,
    conversation_counts: dict[str, int] | None = None,
    temporary_memory_counts: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Project visible Management scopes and their aggregate counts."""
    memory_counts = memory_counts or {}
    conversation_counts = conversation_counts or {}
    temporary_memory_counts = temporary_memory_counts or {}

    def scope_item(
        scope_id: str,
        scope_type: str,
        display_name: str,
        *,
        orphaned: bool = False,
    ) -> dict[str, Any]:
        owner = _memory_scope(scope_id)
        return {
            "scope_id": scope_id,
            "scope_type": scope_type,
            "display_name": display_name,
            "is_current_user": scope_id == f"user:{user_id}",
            "orphaned": orphaned,
            "memory_count": memory_counts.get(owner, 0),
            "conversation_count": conversation_counts.get(scope_id, 0),
            "temporary_memory_count": temporary_memory_counts.get(scope_id, 0),
        }

    if not is_admin:
        user = await hass.auth.async_get_user(user_id)
        return [
            scope_item(
                f"user:{user_id}", "user", (user.name or user_id) if user else user_id
            )
        ]

    users = await hass.auth.async_get_users()
    labels = recipient_labels({str(user.id): user.name or user.id for user in users})
    scopes = [
        scope_item(f"user:{owner}", "user", label) for owner, label in labels.items()
    ]

    retained_user_ids: set[str] = set()
    for owner in memory_counts:
        if owner in {ANONYMOUS_USER_ID, SHARED_HOUSEHOLD_SCOPE_ID}:
            continue
        retained_user_ids.add(owner.removeprefix("user:"))
    for scope_id in (*conversation_counts, *temporary_memory_counts):
        if scope_id.startswith("user:") and len(scope_id) > len("user:"):
            retained_user_ids.add(scope_id.removeprefix("user:"))

    for orphaned_user_id in sorted(retained_user_ids - labels.keys()):
        scopes.append(
            scope_item(
                f"user:{orphaned_user_id}",
                "user",
                f"Deleted or unavailable user ({orphaned_user_id})",
                orphaned=True,
            )
        )

    scopes.append(scope_item(SHARED_HOUSEHOLD_SCOPE_ID, "shared", "Shared household"))
    legacy = scope_item(ANONYMOUS_USER_ID, "anonymous_legacy", "Legacy anonymous")
    if legacy["memory_count"] or legacy["conversation_count"]:
        scopes.append(legacy)
    return scopes


@lru_cache(maxsize=1)
def _settings_defaults() -> Mapping[str, Any]:
    """Build invariant Management settings defaults once."""
    defaults = agent_config_defaults()
    # Management historically presents an unconfigured voice owner as null even
    # though the broader agent configuration normalization has its own defaults.
    defaults[CONF_VOICE_DEFAULT_USER_ID] = None
    return MappingProxyType(defaults)


def settings_snapshot(options: Mapping[str, Any]) -> dict[str, Any]:
    """Project the Management conversation/archive settings shape."""
    defaults = _settings_defaults()
    keys = (
        CONF_ARCHIVE_ENABLED,
        CONF_ARCHIVE_RETENTION_DAYS,
        CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
        CONF_SHARED_ARCHIVE_ENABLED,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
        CONF_VOICE_SCOPE_POLICY,
        CONF_VOICE_DEFAULT_USER_ID,
        CONF_VOICE_DEVICE_MAPPINGS,
        CONF_VOICE_UNMAPPED_POLICY,
        CONF_SHARED_MEMORY_MODE,
        CONF_USAGE_REQUEST_RETENTION_DAYS,
        CONF_USAGE_RUN_RETENTION_DAYS,
    )
    result = {
        key: options[key] if key in options else deepcopy(defaults[key]) for key in keys
    }
    normalize_agent_numeric_values(result)
    return result
