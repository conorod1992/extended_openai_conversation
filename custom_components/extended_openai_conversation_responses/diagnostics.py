"""Diagnostics for Extended OpenAI Conversation (Responses)."""

from __future__ import annotations

from contextlib import suppress
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import yaml

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import (
    configured_function_tools_from_data as _configured_function_tools,
    validate_function_groups,
)
from .agent_maintenance import get_agent_maintenance_gate
from .const import (
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_ARCHIVE_ENABLED,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_CONTINUITY,
    CONF_FUNCTION_GROUPS,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_AUTO_CREATE,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_ENABLED,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_TEMPORARY_MEMORY,
    DEFAULT_API_MODE,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONVERSATION_CONTINUITY,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_KNOWLEDGE_ENABLED,
    DEFAULT_MEMORY_AUTO_CREATE,
    DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
    DEFAULT_MEMORY_ENABLED,
    DEFAULT_MEMORY_RETRIEVAL_MODE,
    DEFAULT_TEMPORARY_MEMORY,
    SUBSYSTEM_STATUS_KEY,
)
from .continuity import async_get_continuity
from .conversation_archive import async_get_archive
from .function_configuration_repair import function_tools_issue
from .function_groups import get_function_group_runtime, safe_function_groups
from .guest_mode import async_get_guest_mode, resolve_guest_policy
from .helpers import effective_api_provider, is_native_openai_connection
from .knowledge import async_get_knowledge
from .memory import async_get_memory, get_memory_mode
from .model_catalog import BUNDLED_CATALOG
from .model_catalog_manager import DATA_MANAGER
from .operational_errors import failure_diagnostic
from .persistence_hardening import StorageRepairRequired
from .request import (
    build_provider_request_snapshot,
    conversation_tools_required,
    inherited_openai_model_notice,
)
from .storage_recovery_diagnostics import storage_recovery_snapshot
from .temporary_memory import async_get_temporary_memory
from .usage import async_get_usage


def _require_readable_store(
    category: str, recovery: dict[str, Any] | None, pending: bool
) -> None:
    """Do not initialize a rejected store merely to download diagnostics."""
    if pending or (recovery and recovery["stores"][category]["unavailable_stores"]):
        raise StorageRepairRequired(category)


def _record_failure(payload: dict[str, Any], key: str, error: BaseException) -> None:
    payload[key] = type(error).__name__
    detail = failure_diagnostic(error)
    if detail.category != "backend" or detail.explanation:
        payload.setdefault("failure_details", {})[key] = detail.context()


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return non-sensitive persistent-memory diagnostics."""
    agents: list[dict[str, Any]] = []
    model_selection_notices: list[dict[str, Any]] = []
    parent_data = getattr(entry, "data", {})
    for subentry in entry.subentries.values():
        if (
            subentry.subentry_type in {"conversation", "ai_task_data"}
            and CONF_CHAT_MODEL not in subentry.data
        ):
            notice = await hass.async_add_executor_job(
                inherited_openai_model_notice,
                subentry.data,
                parent_data,
                subentry.subentry_type,
            )
            if notice is not None:
                model_selection_notices.append(
                    {
                        "subentry_id": subentry.subentry_id,
                        "subentry_type": subentry.subentry_type,
                        "message": notice,
                    }
                )
        if subentry.subentry_type != "conversation":
            continue
        diagnostics: dict[str, Any] = {
            "subentry_id": subentry.subentry_id,
            "selected_model": subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL),
            "configured_api_mode": subentry.data.get(CONF_API_MODE, DEFAULT_API_MODE),
            "memory_mode": get_memory_mode(subentry.data),
            "memory_enabled": subentry.data.get(
                CONF_MEMORY_ENABLED, DEFAULT_MEMORY_ENABLED
            ),
            "automatic_memory_creation": subentry.data.get(
                CONF_MEMORY_AUTO_CREATE, DEFAULT_MEMORY_AUTO_CREATE
            ),
            "automatic_retrieval_limit": subentry.data.get(
                CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
                DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
            ),
            "memory_retrieval_mode": subentry.data.get(
                CONF_MEMORY_RETRIEVAL_MODE, DEFAULT_MEMORY_RETRIEVAL_MODE
            ),
            "knowledge_enabled": subentry.data.get(
                CONF_KNOWLEDGE_ENABLED, DEFAULT_KNOWLEDGE_ENABLED
            ),
            "archive_enabled": subentry.data.get(
                CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED
            ),
            "continuity_mode": subentry.data.get(
                CONF_CONVERSATION_CONTINUITY, DEFAULT_CONVERSATION_CONTINUITY
            ),
            "temporary_memory_mode": subentry.data.get(
                CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY
            ),
        }
        try:
            snapshot = build_provider_request_snapshot(
                subentry.data,
                parent_data,
                tools_required=conversation_tools_required(subentry.data),
            )
            diagnostics["effective_api_mode"] = snapshot.api_mode
            diagnostics["provider_request_flags"] = {
                "streaming": bool(snapshot.api_kwargs.get("stream")),
                "structured_outputs": snapshot.structured_outputs,
                "effective_response_limit": snapshot.api_kwargs.get(
                    "max_output_tokens",
                    snapshot.api_kwargs.get(
                        "max_completion_tokens", snapshot.api_kwargs.get("max_tokens")
                    ),
                ),
            }
        except Exception as err:
            _record_failure(diagnostics, "provider_configuration_error", err)
        subsystem_status = hass.data.get(SUBSYSTEM_STATUS_KEY, {}).get(
            (entry.entry_id, subentry.subentry_id), {}
        )
        diagnostics["optional_subsystems"] = {
            key: dict(value) for key, value in subsystem_status.items()
        }
        recovery = None
        try:
            recovery = await hass.async_add_executor_job(
                storage_recovery_snapshot,
                hass.config.path(".storage"),
                entry.entry_id,
                subentry.subentry_id,
            )
            diagnostics["storage_recovery"] = recovery
        except OSError as err:
            _record_failure(diagnostics, "storage_recovery_error", err)
        recovery_pending = get_agent_maintenance_gate(
            hass, entry.entry_id, subentry.subentry_id
        ).recovery_required
        diagnostics["restore_recovery_pending"] = recovery_pending

        try:
            diagnostics.update(
                async_get_continuity(hass, entry.entry_id, subentry.subentry_id).stats()
            )
        except Exception as err:
            _record_failure(diagnostics, "continuity_error", err)
        function_tools = None
        try:
            function_tools = _configured_function_tools(subentry.data)
        except Exception as err:
            _record_failure(diagnostics, "function_tool_configuration_error", err)
            with suppress(HomeAssistantError, yaml.YAMLError, TypeError, ValueError):
                valid, issue = function_tools_issue(dict(subentry.data))
                if issue is not None:
                    function_tools = valid
        if function_tools is not None:
            diagnostics["configured_function_tools"] = len(function_tools)
            function_groups = None
            try:
                function_groups = validate_function_groups(
                    subentry.data.get(
                        CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)
                    ),
                    function_tools,
                )
            except Exception as err:
                _record_failure(diagnostics, "function_group_configuration_error", err)
                with suppress(
                    HomeAssistantError, yaml.YAMLError, TypeError, ValueError
                ):
                    function_groups = [
                        group
                        for group in safe_function_groups(subentry.data, function_tools)
                        if group["id"]
                    ]
            if function_groups is not None:
                diagnostics.update(
                    {
                        "configured_function_groups": len(function_groups),
                        "configured_on_demand_function_groups": sum(
                            group["loading_mode"] == "on_demand"
                            for group in function_groups
                        ),
                    }
                )
        try:
            runtime = get_function_group_runtime(
                hass, entry.entry_id, subentry.subentry_id
            )
            if runtime is not None:
                diagnostics.update(runtime.stats())
        except Exception as err:
            _record_failure(diagnostics, "function_group_runtime_error", err)
        try:
            _require_readable_store("guest_mode", recovery, recovery_pending)
            guest_mode = await async_get_guest_mode(
                hass, entry.entry_id, subentry.subentry_id
            )
            diagnostics["guest_mode"] = {"status": guest_mode.status()}
        except Exception as err:
            _record_failure(diagnostics, "guest_mode_storage_error", err)
        else:
            try:
                if function_tools is None:
                    raise ValueError("Function Tool configuration is unavailable")
                diagnostics["guest_mode"]["policy"] = resolve_guest_policy(
                    hass, subentry.data, guest_mode, function_tools
                ).as_diagnostics()
            except Exception as err:
                diagnostics["guest_mode"]["policy_error"] = type(err).__name__
        try:
            _require_readable_store("temporary_memory", recovery, recovery_pending)
            if subsystem_status.get("temporary_memory", {}).get("status") == "failed":
                raise RuntimeError("disabled after initialization failure")
            temporary = await async_get_temporary_memory(
                hass, entry.entry_id, subentry.subentry_id
            )
            diagnostics.update(temporary.stats())
        except Exception as err:
            _record_failure(diagnostics, "temporary_memory_storage_error", err)
        try:
            _require_readable_store("persistent_memory", recovery, recovery_pending)
            if subsystem_status.get("persistent_memory", {}).get("status") == "failed":
                raise RuntimeError("disabled after initialization failure")
            memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
            diagnostics.update(memory.stats())
        except Exception as err:
            _record_failure(diagnostics, "storage_error", err)
        try:
            _require_readable_store("knowledge", recovery, recovery_pending)
            if subsystem_status.get("knowledge", {}).get("status") == "failed":
                raise RuntimeError("disabled after initialization failure")
            knowledge = await async_get_knowledge(
                hass, entry.entry_id, subentry.subentry_id
            )
            diagnostics.update(knowledge.stats())
        except Exception as err:
            _record_failure(diagnostics, "knowledge_storage_error", err)
        try:
            _require_readable_store("archive", recovery, recovery_pending)
            archive_status = subsystem_status.get("archive", {})
            if (
                archive_status.get("status") == "failed"
                and archive_status.get("read_available") is not True
            ):
                raise RuntimeError("disabled after initialization failure")
            archive = await async_get_archive(
                hass, entry.entry_id, subentry.subentry_id
            )
            diagnostics["archive"] = archive.stats()
        except Exception as err:
            _record_failure(diagnostics, "archive_storage_error", err)
        try:
            _require_readable_store("usage", recovery, recovery_pending)
            usage = await async_get_usage(hass, entry.entry_id, subentry.subentry_id)
            diagnostics["usage"] = usage.as_dict()
            diagnostics["usage_persistence"] = usage.persistence_status()
        except Exception as err:
            _record_failure(diagnostics, "usage_storage_error", err)
        agents.append(diagnostics)
    manager = hass.data.get(DATA_MANAGER)
    catalog_status = manager.status() if manager is not None else BUNDLED_CATALOG
    try:
        sdk_version = await hass.async_add_executor_job(version, "openai")
    except PackageNotFoundError:
        sdk_version = None
    # Allowlist only: never serialize entry.data, catalogue models, prompts,
    # provider URLs, tool definitions or retained request-debug captures.
    provider = parent_data.get(CONF_API_PROVIDER)
    base_url = parent_data.get(CONF_BASE_URL)
    if effective_api_provider(provider, base_url) == "azure":
        provider_category = "azure"
    elif is_native_openai_connection(
        parent_data, client=getattr(entry, "runtime_data", None)
    ):
        provider_category = "openai"
    else:
        provider_category = "compatible"
    return {
        "conversation_agents": agents,
        **(
            {"model_selection_notices": model_selection_notices}
            if model_selection_notices
            else {}
        ),
        "provider_category": provider_category,
        "openai_sdk_version": sdk_version,
        "model_catalogue": {
            key: catalog_status.get(key)
            for key in ("catalog_version", "schema_version")
        },
    }
