"""Unified authenticated management API and single Home Assistant panel."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
import logging
from time import perf_counter
from types import MappingProxyType
from typing import Any, Final, TypedDict, cast
from uuid import uuid4
from weakref import WeakValueDictionary

import voluptuous as vol
import yaml

from homeassistant.components import panel_custom, websocket_api
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, service as service_helper
from homeassistant.helpers.json import json_bytes

from .agent_config import (
    AGENT_CONFIG_FIELDS,
    GUEST_V2_FIELDS,
    MAX_AGENT_TITLE_LENGTH,
    MAX_FUNCTION_GROUPS,
    REPAIRABLE_CONFIGURATION_FIELDS,
    AgentConfigError,
    agent_config_defaults,
    agent_config_model_repair_snapshot,
    agent_config_options as agent_config_options,
    agent_config_snapshot,
    function_tool_editor_payload,
    function_tool_enabled,
    function_tool_yaml,
    guest_policy_repair_fields,
    has_current_guest_policy,
    merge_agent_config,
    model_capabilities,
    normalize_agent_config,
    normalize_persisted_agent_config,
    normalized_agent_integer,
    parse_configured_function_tools,
    preserve_agent_model_setting_omissions,
    preserve_legacy_guest_policy,
    preserve_unselected_archive_retention,
    project_agent_config_transfer,
    project_agent_config_updates,
    shortened_usage_retention,
    starter_function_tool_yaml,
    validate_agent_title,
    validate_function_tools,
    validate_guest_policy_migration,
    validate_single_function_tool,
    validate_voice_identity_config,
)
from .agent_configuration import optional_manager_ready
from .agent_maintenance import management_command_lease
from .backup import (
    async_backup_import_admission,
    async_create_backup,
    async_restore_backup,
)
from .built_in_functions import (
    built_in_function_catalog,
    can_upgrade_execute_services,
    timing_upgrade_tools,
)
from .const import (
    AGENT_CONFIG_EXPORT_VERSION,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_KNOWLEDGE_ENABLED,
    CONF_REASONING_EFFORT,
    CONF_SHARED_MEMORY_MODE,
    CONF_SPEECH_PROCESSING_ENABLED,
    CONF_SPEECH_REGEX_REPLACEMENTS,
    CONF_SPEECH_SKIP_STRUCK,
    CONF_SPEECH_STRIP_MARKDOWN,
    CONF_SPEECH_STRIP_URLS,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    CONF_VOICE_UNMAPPED_POLICY,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_SHARED_MEMORY_MODE,
    DOMAIN,
    LEGACY_SHARING_EXPORT_VERSION,
    MANAGEMENT_PANEL_TITLE,
    MANAGEMENT_PANEL_URL,
    SHARED_MEMORY_DISABLED,
    VOICE_IDENTITY_FIELDS,
)
from .continuity import async_get_continuity
from .conversation_archive import async_get_archive
from .exceptions import DuplicateMemoryEdit
from .exposed_attributes import exposed_attribute_catalog
from .frontend_assets import async_register_frontend_assets, frontend_entry_url
from .function_configuration_repair import (
    FunctionConfigurationRepairState,
    has_unavailable_native_tool,
)
from .function_dependency_integrity import (
    FunctionDeleteRules,
    async_finish_function_rename,
    async_require_unreferenced_function_delete,
    async_validate_request_rule_functions,
    function_delete_references,
    group_reference_updates,
)
from .function_groups import get_function_group_runtime
from .function_reference_inspection import (
    FunctionReference,
    inspect_function_references,
)
from .function_tool_quarantine import (
    _runtime_configured_function_tools,
    _runtime_validate_function_groups,
)
from .function_tool_resolution import require_enabled_function_group
from .functions import FUNCTIONS
from .functions.security import FunctionSecurity, classify_tool
from .guest_mode import (
    async_get_guest_mode,
    guest_policy_editor_snapshot,
    resolve_guest_policy,
    resolve_saved_guest_policy,
    unresolved_guest_exclusions,
)
from .ha_llm_tools import (
    ToolSnapshot,
    async_discover,
    is_ha_tool,
    new_reference_tool,
    preview_context,
    reference_key,
    validate_reference,
)
from .ha_permissions import verified_active
from .ha_schema import websocket_command as ha_websocket_command
from .helpers import (
    entry_api_provider,
    get_exposed_entities,
    is_native_openai_connection,
)
from .knowledge import (
    DeletedKnowledgeCreation,
    DuplicateKnowledgeSource,
    async_get_knowledge,
    get_loaded_knowledge,
    knowledge_source_as_dict,
    validate_source_id,
)
from .live_subentry_updates import (
    async_saved_configuration,
    async_verify_subentry_write,
    update_configuration_subentry,
    update_live_subentry,
)
from .local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    CONF_LOCAL_INTENT_EXCLUSIONS,
    CONF_LOCAL_INTENTS_ENABLED,
    _conversation_entity_id,
    inspect_assist_pipeline_conflicts,
    local_handling_snapshot,
)
from .management_browser import async_browse_memories
from .management_configuration_guidance import (
    _configuration_action,
    decorate_configuration_result,
)
from .management_function_quarantine import (
    _tolerant_agent_test as async_test_agent,
    _tolerant_persist_function_configuration,
    inspect_function_groups,
    inspect_function_tools,
    is_field_only_configuration_update,
    merge_unchanged_function_configuration,
    persist_prepared_quarantined_function_configuration,
)
from .management_function_repair import (
    adopt_saved_configuration_revision,
    agent_config_revision as _agent_config_revision,  # noqa: F401
    async_prepare_persisted_function_tools,
    group_collection_repair_metadata,
    normalized_persisted_config_snapshot,
    peek_function_tool_health,
    persist_valid_function_configuration,
    persisted_config_projection,
    repair_state_for_projection,
    require_agent_config_revision as _require_agent_config_revision,
    saved_agent_config_revision,
    seed_persisted_config_projection,
)
from .management_history_queries import (
    archive_get_before_page,
    archive_get_page,
    archive_list_page,
    archive_search_page,
    usage_breakdowns,
    usage_daily_page,
    usage_requests_page,
    usage_runs_page,
    usage_summary,
)
from .management_operations import is_configuration_timing_operation, is_tool_mutation
from .management_permissions import (
    async_quiet_hours_command,
    require_management_permission,
)
from .management_projections import (
    conversation_settings_projection,
    overview_projection,
    restricted_usage_summary,
    settings_snapshot,
)
from .management_request_preview import (
    async_preview_effective_request as _async_preview_effective_request,
    entry_and_agent as entry_and_agent,
)
from .memory import ANONYMOUS_USER_ID, async_get_memory
from .model_catalog import active_catalog_version, catalog_generation
from .model_catalog_manager import require_current_configuration_catalogue
from .mutation_outcomes import (
    after_confirmed_mutation,
    mutation_error_code,
    mutation_error_message,
    mutation_failure,
)
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure, log_recovery
from .persistence_hardening import StorageRepairRequired
from .read_only import read_only_enabled, require_read_only_preserved
from .regex_execution import async_process_speech_text
from .request import (
    async_capacity_ha_snapshot as _async_capacity_ha_snapshot,
    ha_tool_discovery_references,
    validate_runtime_readiness,
)
from .request_rule_match_preview import async_request_rule_match_preview
from .request_rules import (
    RequestRules,
    async_get_request_rules,
    get_request_rule_runtime,
    rule_has_sensitive_actions,
    validate_rule,
)
from .scope import SHARED_HOUSEHOLD_SCOPE_ID
from .script_payload import set_effective_service_field
from .secret_redaction import is_redacted_secret
from .shortcut_policy import (
    SHORTCUT_CONFIG_FIELDS,
    shortcut_creator_ids,
    shortcut_grant_summary,
)
from .strict_json import check_document_unicode
from .temporary_memory import async_get_temporary_memory, temporary_memory_as_dict
from .transfer import async_inspect_legacy_management_backup
from .usage import async_finish_usage_retention_write, async_get_usage
from .voice_identity_runtime import async_validate_voice_identity_changes
from .yaml_serialization import (
    InvalidSerializedUnicode,
    dump_yaml,
    load_authored_config,
)

_LOGGER = logging.getLogger(__name__)
_PERFORMANCE_LOGGER = logging.getLogger(f"{__name__}.performance")
_MANAGEMENT_SERVER_EPOCH = uuid4().hex

WS_COMMAND = f"{DOMAIN}/management"
_UI_SETUP = f"{DOMAIN}.management_ui_setup"
_LIVE_CONFIGURATION_METADATA = frozenset(
    {"local_handling", "exposed_attribute_catalog"}
)
# These are the persisted fields that can change the local handling projection.
_LOCAL_HANDLING_CONFIG_FIELDS = frozenset(
    {
        CONF_LOCAL_INTENTS_ENABLED,
        CONF_LOCAL_INTENT_EXCLUSIONS,
        CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    }
)


def _local_handling_config_changed(
    current: Mapping[str, Any], candidate: Mapping[str, Any], updates: Mapping[str, Any]
) -> bool:
    return any(
        key in updates and current.get(key) != candidate.get(key)
        for key in _LOCAL_HANDLING_CONFIG_FIELDS
    )


@lru_cache(maxsize=1)
def _cached_configuration_defaults(generation: int = 0) -> dict[str, Any]:
    """Build the immutable-source default configuration projection once."""
    return agent_config_snapshot(agent_config_defaults())


@lru_cache(maxsize=1)
def _cached_configuration_options() -> dict[str, list[dict[str, Any]]]:
    """Build static management choice metadata once."""
    return agent_config_options()


def _configuration_defaults() -> dict[str, Any]:
    return deepcopy(_cached_configuration_defaults(catalog_generation()))


def _configuration_options() -> dict[str, list[dict[str, Any]]]:
    return deepcopy(_cached_configuration_options())


@lru_cache(maxsize=64)
def _cached_model_capabilities(
    model: str, generation: int = 0, provider: str | None = None
) -> dict[str, Any]:
    """Cache exact model capabilities within one active catalogue generation."""
    return model_capabilities(model, provider=provider)


def _configuration_model_capabilities(
    model: str, *, provider: str | None = None
) -> dict[str, Any]:
    return deepcopy(_cached_model_capabilities(model, catalog_generation(), provider))


def _elapsed_ms(start: float) -> float:
    return round((perf_counter() - start) * 1000, 2)


def _reset_request_rule_runtime(
    hass: HomeAssistant, entry_id: str, subentry_id: str, continuity_key: str
) -> None:
    """Clear Request Rule routing state for one ended continuity session."""
    get_request_rule_runtime(hass, entry_id, subentry_id).reset_continuity(
        continuity_key
    )


def _require_admin(is_admin: bool) -> None:
    if not is_admin:
        raise HomeAssistantError("Administrator permission is required")


def _selected_scope(user_id: str, is_admin: bool, requested: Any) -> str:
    personal = f"user:{user_id}"
    if requested is None:
        return personal
    if not isinstance(requested, str):
        raise HomeAssistantError("scope_id must be a string")
    if not is_admin and requested != personal:
        raise HomeAssistantError("This scope is not available to the current user")
    if requested in {
        SHARED_HOUSEHOLD_SCOPE_ID,
        ANONYMOUS_USER_ID,
    } or requested.startswith("user:"):
        return requested
    raise HomeAssistantError("Unknown data scope")


def _memory_scope(scope_id: str) -> str:
    return scope_id.removeprefix("user:") if scope_id.startswith("user:") else scope_id


async def _require_existing_user_destination(
    hass: HomeAssistant, scope_id: str
) -> None:
    """Reject new ownership assignments to users no longer present in Home Assistant."""
    if not scope_id.startswith("user:"):
        return
    auth = getattr(hass, "auth", None)
    get_user = getattr(auth, "async_get_user", None)
    if not callable(get_user):
        return
    user_id = scope_id.removeprefix("user:")
    if not user_id or await get_user(user_id) is None:
        raise HomeAssistantError(
            "The selected Home Assistant user no longer exists. Choose a current "
            "user or the Shared household scope."
        )


def _validation_result(callback: Callable[[], object]) -> dict[str, Any]:
    """Run configuration validation and return frontend-friendly errors."""
    try:
        value = callback()
    except AgentConfigError as err:
        return {"valid": False, "errors": {err.field: str(err).split(": ", 1)[-1]}}
    return {"valid": True, "errors": {}, "config": value}


def _validated_model_request(
    config: dict[str, Any],
    entry_data: Mapping[str, Any],
    current: Mapping[str, Any] | None = None,
    *,
    ha_snapshot: ToolSnapshot | None = None,
) -> dict[str, Any]:
    """Use the live resolver only at a configuration mutation boundary."""
    # Validate the candidate itself, including generated capabilities. A manual
    # list of supposedly relevant fields can miss a new runtime constraint.
    from .request_rules import validate_routed_request_options

    try:
        validate_routed_request_options(config, entry_data, ha_snapshot=ha_snapshot)
    except HomeAssistantError as err:
        raise AgentConfigError("api_mode", str(err)) from err
    return config


def _inactive_reasoning_metadata(
    source: Mapping[str, Any], config: Mapping[str, Any]
) -> dict[str, str]:
    """Show a stale authored effort separately from the effective request setting."""
    effort = source.get(CONF_REASONING_EFFORT)
    if CONF_REASONING_EFFORT not in config and isinstance(effort, str):
        return {"inactive_reasoning_effort": effort}
    return {}


# Speech presentation and retained-data ownership do not change provider
# settings or the set of configured Request Rule routes.
_RULE_INDEPENDENT_CONFIGURATION_FIELDS = (
    frozenset(
        {
            CONF_SPEECH_PROCESSING_ENABLED,
            CONF_SPEECH_SKIP_STRUCK,
            CONF_SPEECH_STRIP_MARKDOWN,
            CONF_SPEECH_STRIP_URLS,
            CONF_SPEECH_REGEX_REPLACEMENTS,
        }
    )
    | VOICE_IDENTITY_FIELDS
)


async def _async_validate_configuration_request(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    config: dict[str, Any],
    user_id: str | None = None,
) -> dict[str, Any]:
    """Validate proposed defaults and every retained route at one shared boundary."""
    from .request_rules import REQUEST_RULES_UNAVAILABLE, validate_saved_model_routes

    ha_snapshot = await _async_capacity_ha_snapshot(hass, config, user_id)
    _validated_model_request(config, entry.data, subentry.data, ha_snapshot=ha_snapshot)
    rules = await async_get_request_rules(hass, entry.entry_id, subentry.subentry_id)
    if not getattr(rules, "routing_available", True):
        raise HomeAssistantError(REQUEST_RULES_UNAVAILABLE)
    validate_saved_model_routes(
        rules.snapshot().get("rules", []), config, entry.data, ha_snapshot=ha_snapshot
    )
    return config


def _require_guest_policy_repair(
    subentry: ConfigSubentry, updates: Mapping[str, Any], *, confirm: object
) -> None:
    damaged_fields = guest_policy_repair_fields(subentry.data)
    if damaged_fields and (
        confirm is not True or not updates.keys() >= set(damaged_fields)
    ):
        raise HomeAssistantError(
            "Review the Guest policy repair and confirm a replacement for every "
            "damaged field before saving"
        )


async def _async_validate_capability_activation(
    request: _ManagementRequest, config: dict[str, Any], field: str
) -> None:
    """Admit a newly enabled tool without blocking restrictive-only writes."""
    if config.get(field) is not True or request.subentry.data.get(field) is True:
        return
    revision = persisted_config_projection(request.subentry).revision
    model_generation = catalog_generation()
    await _async_validate_configuration_request(
        request.hass, request.entry, request.subentry, config, request.user_id
    )
    _require_agent_config_revision(request.subentry, revision)
    require_current_configuration_catalogue(request.hass, model_generation)


async def _persist_function_configuration(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    extra_updates: dict[str, Any] | None = None,
    expected_revision: str | None = None,
    renamed_function: tuple[str, str] | None = None,
    renamed_group: tuple[str, str] | None = None,
    deleted_group: str | None = None,
    repaired_group: str | None = None,
    rules_manager: Any = None,
    ha_snapshot: ToolSnapshot | None = None,
    user_id: str | None = None,
    deletion: FunctionDeleteRules | None = None,
) -> dict[str, Any]:
    """Persist one revision-checked tool edit without discarding quarantined siblings."""
    from .function_configuration_repair import (
        editable_function_tools,
        isolated_function_tools,
    )

    _require_agent_config_revision(subentry, expected_revision)
    # Legacy callers may omit a revision. Still bind this operation to the state
    # used to prepare its Tool/Group edit before dependency validation yields.
    projection = persisted_config_projection(subentry)
    operation_revision = projection.revision
    from .function_configuration_mutations import (
        prepare_quarantined_function_configuration,
        prepare_valid_function_configuration,
    )
    from .function_configuration_repair import function_configuration_repair_state

    phase = perf_counter()
    raw = dict(subentry.data)
    prepared = None
    if deletion is not None:
        state, _ = repair_state_for_projection(projection)
    else:
        state = function_configuration_repair_state(raw)
    if state is not None:
        prepared = prepare_quarantined_function_configuration(
            raw,
            tools,
            groups,
            state,
            extra_updates=extra_updates,
            renamed_function=renamed_function,
            renamed_group=renamed_group,
            deleted_group=deleted_group,
            repaired_group=repaired_group,
        )
    elif deletion is not None:
        prepared = prepare_valid_function_configuration(
            raw,
            tools,
            groups,
            validated_snapshot=projection.snapshot,
            provider=entry_api_provider(entry),
        )
    if prepared is not None:
        candidate = prepared.persisted
    else:
        _valid, invalid, _issue = isolated_function_tools(raw)
        editable = editable_function_tools(raw) if invalid else []
        candidate_tools = [*tools, *(editable[item["index"]] for item in invalid)]
        candidate = {
            **raw,
            CONF_FUNCTION_TOOLS: dump_yaml(deepcopy(candidate_tools), sort_keys=False),
            CONF_FUNCTION_GROUPS: groups,
        }
    preparation_ms = _elapsed_ms(phase)
    phase = perf_counter()
    if ha_snapshot is None:
        ha_snapshot = await _async_capacity_ha_snapshot(hass, candidate, user_id)
    if ha_snapshot is not None:
        validate_runtime_readiness(
            candidate,
            entry.data,
            client=getattr(entry, "runtime_data", None),
            ha_snapshot=ha_snapshot,
        )
    await _async_validate_configuration_dependencies(
        hass,
        entry,
        subentry,
        candidate,
        renamed_function=renamed_function,
        rules_manager=rules_manager,
        ha_snapshot=ha_snapshot,
        deletion=deletion,
        quarantine=(
            prepared.repair_state
            if deletion is not None and prepared is not None
            else None
        ),
    )
    if deletion is not None:
        assert prepared is not None
        deletion.require_current()
        dependency_validation_ms = _elapsed_ms(phase)
        _require_agent_config_revision(subentry, operation_revision)
        phase = perf_counter()
        if state is not None:
            result = persist_prepared_quarantined_function_configuration(
                hass, entry, subentry, prepared
            )
        else:
            result = persist_valid_function_configuration(
                hass,
                entry,
                subentry,
                tools,
                groups,
                expected_revision=operation_revision,
                prepared=prepared,
            )
        result.setdefault("_performance", {}).update(
            {
                "delete_preparation_ms": preparation_ms,
                "delete_dependency_validation_ms": dependency_validation_ms,
                "delete_commit_and_ack_ms": _elapsed_ms(phase),
            }
        )
        return result
    return _tolerant_persist_function_configuration(
        hass,
        entry,
        subentry,
        tools,
        groups,
        extra_updates=extra_updates,
        expected_revision=operation_revision,
        renamed_group=renamed_group,
        deleted_group=deleted_group,
        renamed_function=renamed_function,
        repaired_group=repaired_group,
    )


class _FunctionReferences(TypedDict):
    request_rules: list[dict[str, str]]
    guest_mode: bool


async def _function_reference_state(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    subentry_data: Mapping[str, Any],
    function_name: str,
) -> tuple[RequestRules, _FunctionReferences]:
    """Return exact durable references to one configured Function Tool."""
    rules = await async_get_request_rules(hass, entry_id, subentry_id)
    guest_names = subentry_data.get(CONF_GUEST_ALLOWED_FUNCTION_NAMES, [])
    return rules, {
        "request_rules": rules.function_references(function_name),
        "guest_mode": isinstance(guest_names, list) and function_name in guest_names,
    }


def _function_reference_error(name: str, references: dict[str, Any]) -> str:
    """Describe semantic references that must be resolved before deletion."""
    parts: list[str] = []
    rule_names = [
        item.get("name", item.get("id", "unnamed rule"))
        for item in references.get("request_rules", [])
    ]
    if rule_names:
        parts.append("Request Rules: " + ", ".join(rule_names))
    if references.get("guest_mode"):
        parts.append("Guest Mode custom function access")
    return (
        f"Function Tool `{name}` is still referenced by "
        + "; ".join(parts)
        + ". Update those references before deleting it."
    )


async def _function_delete_dependencies(
    hass: HomeAssistant, entry: Any, subentry: Any, name: str
) -> FunctionDeleteRules:
    """Check exact local calls, Guest Mode and local or cross-assistant controls."""
    rules = await async_get_request_rules(hass, entry.entry_id, subentry.subentry_id)
    guest_names = subentry.data.get(CONF_GUEST_ALLOWED_FUNCTION_NAMES, [])
    guest_mode = isinstance(guest_names, list) and name in guest_names
    revision = rules.revision()
    try:
        document = await rules.async_backup_data()
    except StorageRepairRequired:
        # Preserve the specific rejection when a known dependency coexists
        # with saved rule data requiring repair.
        calls = rules.function_references(name)
        if calls or guest_mode:
            raise HomeAssistantError(
                _function_reference_error(
                    name, {"request_rules": calls, "guest_mode": guest_mode}
                )
            ) from None
        raise
    calls, controls = function_delete_references(
        hass, document.get("rules", []), name, entry.entry_id, subentry.subentry_id
    )
    if calls or guest_mode:
        raise HomeAssistantError(
            _function_reference_error(
                name, {"request_rules": calls, "guest_mode": guest_mode}
            )
        )
    checked = FunctionDeleteRules(document, [(rules, revision)])
    await async_require_unreferenced_function_delete(
        hass,
        entry,
        subentry,
        name,
        get_rules=async_get_request_rules,
        local_consumers=controls,
        checked=checked,
    )
    return checked


def _parse_import_document(
    value: Any, *, destination: Any = None, provider: str | None = None
) -> dict[str, Any]:
    validate_unicode = True
    if isinstance(value, str):
        try:
            value = load_authored_config(value)
        except InvalidSerializedUnicode as err:
            raise AgentConfigError("document", str(err)) from None
        except yaml.YAMLError as err:
            raise AgentConfigError("document", f"invalid JSON/YAML: {err}") from err
        # The loader already checked every scalar, including aliases.
        validate_unicode = False
    if not isinstance(value, dict):
        raise AgentConfigError("document", "must be an object")
    if validate_unicode:
        try:
            check_document_unicode(value)
        except ValueError as err:
            raise AgentConfigError("document", str(err)) from None
    if value.get("schema") != "extended_openai_conversation.agent":
        raise AgentConfigError("schema", "unsupported or missing export schema")
    version = value.get("version")
    if type(version) is not int or version not in {
        AGENT_CONFIG_EXPORT_VERSION,
        LEGACY_SHARING_EXPORT_VERSION,
    }:
        raise AgentConfigError("version", "unsupported export version")
    unknown = set(value) - {"schema", "version", "title", "config", "security"}
    if unknown:
        raise AgentConfigError(
            "document", "unknown fields: " + ", ".join(sorted(unknown))
        )
    from .transfer import _restore_section_secrets

    raw_config = value.get("config")
    if isinstance(raw_config, dict):
        # Parent-entry credentials are outside the agent export contract.
        raw_config = {
            key: item
            for key, item in raw_config.items()
            if key != "api_key" or not is_redacted_secret(item)
        }
    config, _preserved, missing = _restore_section_secrets(raw_config, {})
    if missing and destination is not None:
        # Only local credential recovery needs the old data. It may contain
        # quarantined definitions being replaced, not a valid configuration.
        # Structural destination matching remains owned by the shared restorer.
        config, _preserved, missing = _restore_section_secrets(
            raw_config, dict(destination.data)
        )
    if missing:
        raise AgentConfigError(
            "config",
            "Cannot safely restore unavailable secrets: " + ", ".join(missing[:50]),
        )
    if not isinstance(config, dict):
        raise AgentConfigError("config", "must be an object")
    normalized = project_agent_config_transfer(
        config,
        normalize_agent_config(
            config,
            previous_voice_config={
                CONF_VOICE_UNMAPPED_POLICY: config.get(CONF_VOICE_UNMAPPED_POLICY)
            },
            provider=provider,
        ),
    )
    if destination is not None:
        require_read_only_preserved(destination.data, normalized)
    return {
        "title": validate_agent_title(
            value.get("title"), default="Imported conversation agent"
        ),
        "config": normalized,
    }


def _prepare_request_rule(value: Any) -> dict[str, Any]:
    """Assign the new rule's identity before dependency validation."""
    if not isinstance(value, Mapping):
        raise HomeAssistantError("rule must be an object")
    raw = dict(value)
    if not isinstance(raw.get("id"), str) or not str(raw["id"]).strip():
        raw["id"] = uuid4().hex
    return validate_rule(raw)


def _request_rule_function_tools(
    rule: Mapping[str, Any], data: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Parse only the Function Tools referenced by this native action tree."""
    from .function_configuration_repair import editable_function_tools
    from .function_dependency_integrity import _rule_script_actions

    names = set()
    for reference in inspect_function_references(
        _rule_script_actions(rule, skip_disabled=True)
    ):
        if reference.operation != "call":
            continue
        call = reference.payload
        if not isinstance(call, Mapping) or not isinstance(call.get("function"), str):
            raise HomeAssistantError("Configured Function action is invalid")
        names.add(call["function"])
    if not names:
        return []
    raw = editable_function_tools(dict(data))
    if not isinstance(raw, list):
        if rule.get("enabled", True):
            raise HomeAssistantError("Referenced Function Tools need repair")
        return []
    selected = [
        tool
        for tool in raw
        if isinstance(tool, Mapping)
        and isinstance(tool.get("spec"), Mapping)
        and isinstance(tool["spec"].get("name"), str)
        and tool["spec"].get("name") in names
    ]
    if not rule.get("enabled", True):
        # Disabling must remain possible even when its dependency is quarantined.
        from .function_configuration_repair import isolated_function_tools

        return isolated_function_tools({CONF_FUNCTION_TOOLS: selected})[0]
    return validate_function_tools(selected)


def _validate_request_rule_group_dependencies(
    hass: HomeAssistant,
    rule: Mapping[str, Any],
    groups: list[dict[str, Any]],
    entry_id: str,
    subentry_id: str,
) -> None:
    """Credit only an earlier unconditional, local group enable."""
    groups = [group for group in groups if group.get("enabled", True) is not True]
    if not groups:
        return

    from .script_structure import iter_script_actions
    from .services import FUNCTION_GROUP_STATE_SCHEMA, resolve_memory_agent

    def local_groups(reference: FunctionReference) -> set[str] | None:
        # Only known service data can prove which assistant and groups are affected.
        if reference.payload is None:
            return None
        try:
            target = FUNCTION_GROUP_STATE_SCHEMA(reference.payload)
            owner = resolve_memory_agent(
                hass, target["config_entry"], target["agent_id"]
            )
        except vol.Invalid, HomeAssistantError:
            return None
        if owner != (entry_id, subentry_id):
            return set()
        return set(target["function_groups"])

    actions = rule["action"]["actions"]
    enabled_here: set[str] = set()
    for step in actions:
        references = tuple(
            inspect_function_references(iter_script_actions([step], skip_disabled=True))
        )
        for reference in references:
            if (
                reference.field == "function_groups"
                and reference.operation == "disable"
            ):
                # A nested disable can take effect in a branch or repeat. Forget
                # that group's credit for the whole step and for later steps.
                affected = local_groups(reference)
                if affected is None:
                    enabled_here.clear()
                else:
                    enabled_here.difference_update(affected)

        available_groups = (
            [group for group in groups if group["id"] not in enabled_here]
            if enabled_here
            else groups
        )
        for reference in references:
            if reference.operation == "call" and reference.payload is not None:
                require_enabled_function_group(
                    reference.payload["function"], available_groups
                )
            if (
                reference.action is step
                and reference.field == "function_groups"
                and reference.operation == "enable"
                and step.get("enabled", True) is True
                and step.get("continue_on_error", False) is False
            ):
                enabled_here.update(local_groups(reference) or ())


async def _validate_request_rule_conditions(
    hass: HomeAssistant,
    rule: Mapping[str, Any],
    *,
    require_available: bool | None = None,
    validate_dependencies: bool = True,
) -> list[str]:
    """Reject malformed conditions; report known missing dependencies when inactive."""
    from homeassistant.components.device_automation import (
        DeviceAutomationType,
        async_get_device_automation_platform,
    )
    from homeassistant.components.device_automation.exceptions import (
        InvalidDeviceAutomationConfig,
    )
    from homeassistant.helpers import condition as ha_condition, config_validation as cv

    if require_available is None:
        require_available = bool(rule.get("enabled", True))
    conditions = rule.get("conditions", [])
    # This validates every branch, even if an earlier live dependency is absent.
    try:
        conditions = cv.CONDITIONS_SCHEMA(deepcopy(conditions))
    except Exception as err:
        raise HomeAssistantError(f"Invalid Only when condition: {err}") from err

    if not validate_dependencies:
        return []

    def leaves(config: Any) -> Iterator[Any]:
        if isinstance(config, Mapping) and config.get("condition") in {
            "and",
            "or",
            "not",
        }:
            for child in config["conditions"]:
                yield from leaves(child)
        else:
            yield config

    issues = []
    configs = (
        conditions
        if require_available
        else [leaf for item in conditions for leaf in leaves(item)]
    )
    for config in configs:
        try:
            if (
                not require_available
                and isinstance(config, Mapping)
                and config.get("condition") == "device"
            ):
                platform = await async_get_device_automation_platform(
                    hass, config["domain"], DeviceAutomationType.CONDITION
                )
                # HA checks device existence before this platform schema. Check
                # it separately so a missing device cannot hide malformed input.
                if schema := getattr(platform, "CONDITION_SCHEMA", None):
                    schema(dict(config))
            await ha_condition.async_validate_condition_config(hass, config)
        except InvalidDeviceAutomationConfig as err:
            if require_available:
                raise HomeAssistantError(f"Invalid Only when condition: {err}") from err
            issues.append(f"Only when condition: {err}")
        except Exception as err:
            raise HomeAssistantError(f"Invalid Only when condition: {err}") from err
    return list(dict.fromkeys(issues))


@dataclass(frozen=True)
class _ManagementRequest:
    """One validated agent selection shared by explicit section handlers."""

    hass: HomeAssistant
    user_id: str
    is_admin: bool
    message: dict[str, Any]
    entry_id: str
    subentry_id: str
    entry: Any
    subentry: ConfigSubentry


def _unknown_management_action(request: _ManagementRequest) -> dict[str, Any]:
    # Preserve the existing scope boundary on legacy fall-through errors.
    _selected_scope(request.user_id, request.is_admin, request.message.get("scope_id"))
    raise HomeAssistantError(
        f"Unknown {request.message.get('section', 'overview')} management action: {request.message['action']}"
    )


def _request_rule_mutation_result(rules: Any, rule: dict[str, Any]) -> dict[str, Any]:
    """Keep the saved rule and revision independent of editor diagnostics."""
    with after_confirmed_mutation(
        "Request Rule was saved. Reload Request Rules before editing it again."
    ):
        result = {"rule": rule, "revision": rules.revision()}
    try:
        result["sensitive_matching_warning"] = rule_has_sensitive_actions(rule)
    except Exception:
        result["sensitive_matching_warning"] = True
        _LOGGER.warning("Saved Request Rule could not calculate its matching warning")
    try:
        result.update(rules.diagnostic_snapshot())
    except Exception:
        _LOGGER.warning("Saved Request Rule omitted optional diagnostics")
    return result


async def _async_validate_request_rule_mutation(
    request: _ManagementRequest,
    rule: Mapping[str, Any],
    *,
    retained_conditions: bool = False,
) -> Callable[[], None]:
    """Validate dependencies and retain their configuration owner for admission."""
    from .request_rules import request_rule_repair, validate_rule_model_request

    hass, subentry = request.hass, request.subentry
    source = subentry.data
    if not (rule.get("enabled") is False and request_rule_repair(rule)):
        await _validate_request_rule_conditions(
            hass, rule, validate_dependencies=not retained_conditions
        )
        referenced_tools = _request_rule_function_tools(rule, source)
        await async_validate_request_rule_functions(
            hass, rule, referenced_tools, skip_disabled_actions=True
        )
        if referenced_tools and rule.get("enabled", True):
            groups = _runtime_validate_function_groups(
                source.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)),
                _runtime_configured_function_tools(source),
                options=source,
            )
            _validate_request_rule_group_dependencies(
                hass, rule, groups, request.entry_id, request.subentry_id
            )

    def check_configuration() -> None:
        # HA replaces this immutable mapping on each configuration change. Check
        # both after awaited validation and after waiting for the Rule write lock.
        if subentry.data is not source:
            raise HomeAssistantError(
                "Configuration changed while validating the Request Rule. "
                "Reload the latest settings before saving."
            )

    action = rule.get("action", {})
    if (
        rule.get("enabled", True)
        and rule.get("action_type") == "model_routing"
        and not request_rule_repair(rule)
        and not action.get("reset")
        and (action.get("model") or action.get("azure_model"))
    ):
        ha_snapshot = await _async_capacity_ha_snapshot(hass, source, request.user_id)
        check_configuration()
        validate_rule_model_request(
            rule, source, getattr(request.entry, "data", {}), ha_snapshot=ha_snapshot
        )
    else:
        check_configuration()
    return check_configuration


async def async_request_rules_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the request rules Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    subentry = request.subentry
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    _require_admin(is_admin)
    if action in {"test", "test_match"}:
        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HomeAssistantError("Test request text is required")
        if action == "test":
            if message.get("confirm") is not True:
                raise HomeAssistantError("Confirm the live request before running it")
            entity_id = _conversation_entity_id(hass, entry_id, subentry_id)
            if entity_id is None:
                raise HomeAssistantError(
                    "The selected conversation agent is unavailable"
                )
            result = await hass.services.async_call(
                DOMAIN,
                "process",
                {"agent_id": entity_id, "text": text},
                blocking=True,
                return_response=True,
                context=Context(user_id=request.user_id),
            )
            return dict(result or {})
        rules = await async_get_request_rules(hass, entry_id, subentry_id)
        return await async_request_rule_match_preview(
            hass, rules, text, request_options=getattr(subentry, "data", None)
        )
    rules = await async_get_request_rules(hass, entry_id, subentry_id)
    if action == "list":
        snapshot = rules.snapshot()
        snapshot["rules"] = [
            {**rule, "sensitive_matching_warning": rule_has_sensitive_actions(rule)}
            for rule in snapshot["rules"]
        ]
        configured_tools = (
            inspect_function_tools(subentry.data) if hasattr(subentry, "data") else []
        )
        snapshot["function_catalog"] = [
            {
                "name": tool["spec"]["name"],
                "description": tool["spec"].get("description", ""),
                "parameters": tool["spec"].get(
                    "parameters", {"type": "object", "properties": {}}
                ),
            }
            for tool in configured_tools
            if function_tool_enabled(tool) and not is_ha_tool(tool)
        ]
        from .helpers import api_provider_from_data
        from .request import capability_model_identity

        entry_data = getattr(request.entry, "data", {})
        snapshot["api_provider"] = api_provider_from_data(entry_data)
        snapshot["configured_model"] = subentry.data.get(
            CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL
        )
        # An absent Azure binding means each routed deployment supplies its own
        # capability identity; the base effective model is not a binding.
        snapshot["azure_model"] = subentry.data.get("azure_model") or None
        snapshot["effective_model"] = capability_model_identity(
            subentry.data, entry_data
        )
        return snapshot
    if action == "settings":
        return await rules.async_set_settings(
            message.get("defaults"),
            message.get("wording_groups"),
            expected_revision=message.get("revision"),
        )
    if action == "defaults":
        defaults = await rules.async_set_defaults(
            message.get("defaults"), expected_revision=message.get("revision")
        )
        return {"defaults": defaults, "revision": rules.revision()}
    if action == "wording_groups":
        wording_groups = await rules.async_set_wording_groups(
            message.get("wording_groups"),
            expected_revision=message.get("revision"),
        )
        return {"wording_groups": wording_groups, "revision": rules.revision()}
    if action == "groups":
        group_result = await rules.async_set_groups(
            message.get("groups"), expected_revision=message.get("revision")
        )
        if "rules" in group_result:
            group_result["rules"] = [
                {**rule, "sensitive_matching_warning": rule_has_sensitive_actions(rule)}
                for rule in group_result["rules"]
            ]
        return group_result
    if action == "create":
        candidate = _prepare_request_rule(message.get("rule"))
        check_create_configuration = await _async_validate_request_rule_mutation(
            request, candidate
        )
        rule = await rules.async_create(
            candidate,
            expected_revision=message.get("revision"),
            check_configuration=check_create_configuration,
        )
        return _request_rule_mutation_result(rules, rule)
    rule_id = message.get("rule_id")
    if not isinstance(rule_id, str):
        raise HomeAssistantError("rule_id is required")
    if action == "update":
        update_revision = message.get("revision")
        if update_revision is None:
            # Validation awaits HA. Bind the server-owned snapshot to its revision
            # even for older callers that did not supply an optimistic revision.
            update_revision = rules.revision()
        confirm_function_response_change = message.get("confirm") is True
        raw = message.get("rule")
        if not isinstance(raw, Mapping):
            raise HomeAssistantError("rule must be an object")
        candidate = rules.prepare_update(
            rule_id,
            raw,
            confirm_function_response_change=confirm_function_response_change,
        )
        check_configuration: Callable[[], None] | None = None
        if not (set(raw) == {"enabled"} and raw["enabled"] is False):
            previous = rules.rule_snapshot(rule_id)
            check_configuration = await _async_validate_request_rule_mutation(
                request,
                candidate,
                retained_conditions=(
                    candidate.get("enabled") is False
                    and candidate.get("conditions", [])
                    == previous.get("conditions", [])
                ),
            )
        rule = await rules.async_update(
            rule_id,
            raw,
            expected_revision=update_revision,
            check_configuration=check_configuration,
            confirm_function_response_change=confirm_function_response_change,
        )
        return _request_rule_mutation_result(rules, rule)
    if action == "delete":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        deleted = await rules.async_delete(
            rule_id, expected_revision=message.get("revision")
        )
        return {
            "deleted": deleted,
            "revision": rules.revision(),
            **rules.diagnostic_snapshot(),
        }
    if action == "duplicate":
        from .request_rules import request_rule_repair

        duplicate_revision = message.get("revision")
        if duplicate_revision is None:
            duplicate_revision = rules.revision()
        source = rules.rule_snapshot(rule_id)
        check_configuration = None
        if source["enabled"] and not request_rule_repair(source):
            check_configuration = await _async_validate_request_rule_mutation(
                request, source
            )
        rule = await rules.async_duplicate(
            rule_id,
            expected_revision=duplicate_revision,
            check_configuration=check_configuration,
        )
        return _request_rule_mutation_result(rules, rule)
    if action == "move":
        direction = message.get("direction")
        if not isinstance(direction, str):
            raise HomeAssistantError("direction is required")
        rule = await rules.async_move(
            rule_id,
            direction,
            target_rule_id=message.get("target_rule_id"),
            expected_revision=message.get("revision"),
        )
        return _request_rule_mutation_result(rules, rule)
    raise HomeAssistantError(f"Unknown Request Rules action: {action}")


async def async_guest_mode_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the guest mode Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    entry = request.entry
    subentry = request.subentry
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    guest_manager = await async_get_guest_mode(hass, entry_id, subentry_id)

    if action == "get":
        legacy_policy = not has_current_guest_policy(subentry.data)
        configured_tools: list[dict[str, Any]] = []
        exposed_entities = None
        if legacy_policy and is_admin:
            # Migration translation is safety-sensitive: retain the existing
            # conservative legacy projection on the admin primary response.
            configured_tools = inspect_function_tools(subentry.data)
            exposed_entities = get_exposed_entities(hass)

        primary_result: dict[str, Any] = {
            "revision": persisted_config_projection(subentry).revision,
            "status": guest_manager.status(),
            "config": (
                guest_policy_editor_snapshot(
                    hass,
                    subentry.data,
                    configured_tools,
                    exposed_entities=exposed_entities,
                )
                if is_admin
                else {}
            ),
            "legacy_policy": legacy_policy,
            "migration_notice": (
                (
                    "The saved policy version is unsupported. Guest access is "
                    "blocked during active intervals until a replacement is saved."
                    if CONF_GUEST_POLICY_VERSION in subentry.data
                    else "The old allow-list grants access only to matching entities. "
                    "The new policy allows Assist-exposed entities unless excluded, "
                    "including entities exposed in the future. Review the converted "
                    "draft before saving."
                )
                if is_admin and legacy_policy
                else None
            ),
        }
        if is_admin:
            check = inspect_assist_pipeline_conflicts(hass, entry_id, subentry_id)
            primary_result["pipeline_conflicts"] = check.conflicts
            primary_result["pipeline_conflict_check"] = check.complete
            if damaged_fields := guest_policy_repair_fields(subentry.data):
                primary_result["policy_repair"] = list(damaged_fields)
        return primary_result

    if action in {"details", "policy"}:
        started = perf_counter()

        phase = perf_counter()
        configured_tools = inspect_function_tools(subentry.data)
        configured_tools_ms = _elapsed_ms(phase)

        phase = perf_counter()
        exposed_entities = get_exposed_entities(hass) if is_admin else None
        exposed_entities_ms = _elapsed_ms(phase)

        phase = perf_counter()
        policy = (
            resolve_saved_guest_policy(
                hass,
                subentry.data,
                configured_tools,
                exposed_entities=exposed_entities,
            )
            if is_admin
            else resolve_guest_policy(
                hass, subentry.data, guest_manager, configured_tools
            )
        )
        policy_ms = _elapsed_ms(phase)

        details_result: dict[str, Any] = {
            "policy": policy.as_diagnostics(),
        }
        if is_admin:
            active = guest_manager.is_active()
            details_result["policy"]["active"] = active
            details_result.update(
                policy_preview=not active,
                unresolved_exclusions=unresolved_guest_exclusions(hass, subentry.data),
            )
        timings = {
            "configured_tools_ms": configured_tools_ms,
            "exposed_entities_ms": exposed_entities_ms,
            "policy_ms": policy_ms,
        }

        if action == "policy":
            return {
                **details_result,
                "revision": persisted_config_projection(subentry).revision,
            }
        details_result["policy_revision"] = persisted_config_projection(
            subentry
        ).revision

        if is_admin:
            phase = perf_counter()
            library = None
            details_result.update(
                knowledge_catalogue_unavailable=False,
                knowledge_sources=[],
                function_repair=None,
            )
            try:
                library = await async_get_knowledge(hass, entry_id, subentry_id)
            except HomeAssistantError, OSError, ValueError:
                details_result["knowledge_catalogue_unavailable"] = True
            knowledge_manager_ms = _elapsed_ms(phase)

            phase = perf_counter()
            groups = inspect_function_groups(
                subentry.data.get(CONF_FUNCTION_GROUPS, []), configured_tools
            )
            groups_ms = _elapsed_ms(phase)
            repair_state, _ = repair_state_for_projection(
                persisted_config_projection(subentry)
            )
            if repair_state is not None:
                details_result["function_repair"] = {
                    "group_issues": deepcopy(repair_state.group_issues),
                    "invalid_count": len(repair_state.invalid),
                    **group_collection_repair_metadata(dict(subentry.data)),
                }

            phase = perf_counter()
            if library is not None:
                try:
                    details_result["knowledge_sources"] = await library.async_list()
                except HomeAssistantError, OSError, ValueError:
                    details_result["knowledge_catalogue_unavailable"] = True
            knowledge_list_ms = _elapsed_ms(phase)

            registry = hass.data.get(er.DATA_REGISTRY)
            registered_entities = (
                registry.entities.values() if registry is not None else ()
            )
            details_result.update(
                {
                    "functions": [
                        {
                            "name": tool["spec"]["name"],
                            "description": tool["spec"].get("description", ""),
                            "enabled": function_tool_enabled(tool),
                            "unsafe_in_guest_mode": classify_tool(tool)
                            > FunctionSecurity.CONTROL,
                        }
                        for tool in configured_tools
                    ],
                    "function_groups": [
                        {
                            "id": group["id"],
                            "name": group["name"],
                            "description": group["description"],
                            "functions": group["functions"],
                        }
                        for group in groups
                    ],
                    "domains": sorted(
                        {
                            item["entity_id"].partition(".")[0]
                            for item in exposed_entities or ()
                            if isinstance(item.get("entity_id"), str)
                        }
                        | {entity.domain for entity in registered_entities}
                        | {
                            domain
                            for key in (
                                CONF_GUEST_EXCLUDED_DOMAINS,
                                CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
                            )
                            if isinstance(values := subentry.data.get(key), list)
                            for domain in values
                            if isinstance(domain, str)
                        }
                    ),
                }
            )
            timings.update(
                {
                    "knowledge_manager_ms": knowledge_manager_ms,
                    "groups_ms": groups_ms,
                    "knowledge_list_ms": knowledge_list_ms,
                }
            )

        details_result["_performance"] = {
            **timings,
            "total_ms": _elapsed_ms(started),
        }
        return details_result

    _require_admin(is_admin)
    if action == "save_policy":
        _require_agent_config_revision(subentry, message.get("revision"))
        updates = message.get("config")
        if not isinstance(updates, dict):
            raise HomeAssistantError("config must be an object")
        guest_fields = GUEST_V2_FIELDS | {CONF_GUEST_MODE_ENABLED}
        if set(updates) - guest_fields:
            raise HomeAssistantError("Guest policy contains unknown fields")
        _require_guest_policy_repair(
            subentry, updates, confirm=request.message.get("confirm")
        )
        if (
            updates.keys() & GUEST_V2_FIELDS
            and CONF_GUEST_POLICY_VERSION not in updates
        ):
            validate_guest_policy_migration(subentry.data, updates)
        normalized, snapshot = merge_unchanged_function_configuration(
            subentry, updates, provider=entry_api_provider(entry)
        )
        from .management_loading_performance import _snapshot_normalized_configuration

        snapshot = _snapshot_normalized_configuration(
            snapshot, validated=True, provider=entry_api_provider(entry)
        )
        configured_tools = snapshot[CONF_FUNCTION_TOOLS]
        await _async_validate_capability_activation(
            request, normalized, CONF_GUEST_MODE_ENABLED
        )
        policy_config = guest_policy_editor_snapshot(hass, normalized, configured_tools)
        update_live_subentry(hass, entry, subentry, data=normalized)
        with after_confirmed_mutation(
            "Guest policy was saved. Reload the latest policy before editing again."
        ):
            revision = saved_agent_config_revision(subentry, normalized, subentry.title)
            try:
                seed_persisted_config_projection(entry, subentry, snapshot, revision)
            except Exception:
                _LOGGER.debug(
                    "Committed Guest policy could not seed its optional cache"
                )
            return {"revision": revision, "config": policy_config}
    if action == "update":
        return {
            "status": await guest_manager.async_update_trusted(
                active_from=message.get("active_from"),
                active_until=message.get("active_until"),
                indefinite=message.get("indefinite") is True,
            )
        }
    if action == "disable":
        return {"status": await guest_manager.async_disable_trusted()}

    return _unknown_management_action(request)


async def async_backup_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the backup Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    entry = request.entry
    subentry = request.subentry
    action = request.message["action"]
    _require_admin(is_admin)
    if action == "create":
        return await async_create_backup(hass, entry, subentry)
    if action == "inspect":
        from .restore_references import (
            async_restore_compatibility_warnings,
            async_restore_destination_references,
        )

        async with async_backup_import_admission(hass):
            prepared = await async_settle_owned_operation(
                async_inspect_legacy_management_backup(
                    message.get("document"), subentry.subentry_id
                )
            )
            references = await async_settle_owned_operation(
                async_restore_destination_references(hass, prepared.config or {})
            )
            compatibility = await async_settle_owned_operation(
                async_restore_compatibility_warnings(
                    hass,
                    prepared.config,
                    prepared.request_rules,
                    user_id=request.user_id,
                    subentry_id=subentry.subentry_id,
                )
            )
            return {
                "valid": True,
                "destination_validated": False,
                "title": prepared.title,
                "summary": prepared.summary(),
                "shortcut_creation": shortcut_grant_summary(prepared.config or {}),
                **({"destination_references": references} if references else {}),
                **({"compatibility_warnings": compatibility} if compatibility else {}),
            }
    if action == "restore":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        reference_confirmation = (
            {"confirm_destination_references": True}
            if message.get("confirm_references") is True
            else {}
        )
        async with async_backup_import_admission(hass):
            return await async_restore_backup(
                hass,
                entry,
                subentry,
                message.get("document"),
                require_existing_owners=True,
                **reference_confirmation,
            )

    return _unknown_management_action(request)


@dataclass(frozen=True)
class _PreparedConfigurationWrite:
    normalized: dict[str, Any]
    persisted: dict[str, Any]
    repair_state: FunctionConfigurationRepairState | None
    cached_tools: list[dict[str, Any]] | None
    repair_issues: dict[str, str]


async def _async_validate_shortcut_users(
    hass: HomeAssistant, config: Mapping[str, Any]
) -> None:
    """Validate selected creators against actual active HA users."""
    for user_id in shortcut_creator_ids(config):
        user = await hass.auth.async_get_user(user_id)
        if user is None or not verified_active(user) or user.system_generated:
            raise AgentConfigError(
                "shortcut_creators",
                "Choose active Home Assistant users. Use Backup & Restore to map users from another installation.",
            )


async def _async_validate_configuration_users(
    hass: HomeAssistant,
    subentry: ConfigSubentry,
    updates: Mapping[str, Any],
    normalized: Mapping[str, Any],
) -> None:
    """Apply the same account checks to ordinary and repair editor changes."""
    if updates.keys() & VOICE_IDENTITY_FIELDS:
        await async_validate_voice_identity_changes(
            hass, subentry.data, {**subentry.data, **updates}
        )
    if updates.keys() & SHORTCUT_CONFIG_FIELDS:
        await _async_validate_shortcut_users(hass, normalized)


async def _async_add_configured_assistant(
    hass: HomeAssistant, entry: Any, subentry: ConfigSubentry
) -> None:
    """Keep copied or imported grants behind the new assistant's write boundary."""
    from .agent_maintenance import get_agent_maintenance_gate
    from .restore_recovery import (
        async_persist_config_entries,
        persisted_subentry_matches,
    )

    if (
        not read_only_enabled(subentry.data)
        and shortcut_grant_summary(subentry.data)["policy"] == "off"
    ):
        hass.config_entries.async_add_subentry(entry, subentry)
        return
    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    async with gate.exclusive():

        async def add() -> None:
            hass.config_entries.async_add_subentry(entry, subentry)
            try:
                await async_persist_config_entries(
                    hass,
                    lambda stored: persisted_subentry_matches(
                        stored,
                        entry.entry_id,
                        subentry.subentry_id,
                        subentry.title,
                        subentry.data,
                    ),
                    "Imported assistant permissions could not be durably verified",
                )
            except Exception:
                hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
                await async_persist_config_entries(
                    hass,
                    lambda stored: (
                        not persisted_subentry_matches(
                            stored,
                            entry.entry_id,
                            subentry.subentry_id,
                            subentry.title,
                            subentry.data,
                        )
                    ),
                    "Could not verify removal of the imported assistant",
                )
                raise

        await async_settle_owned_operation(add())


async def _async_prepare_configuration_write(
    request: _ManagementRequest,
    updates: dict[str, Any],
    *,
    provider: str,
    editor_timings: dict[str, Any] | None = None,
) -> _PreparedConfigurationWrite | dict[str, Any]:
    """Validate the proposed request before projecting only the fields it owns.

    The editor uses its cached Function projection and reports field errors inline.
    The direct update route uses the strict merge and propagates validation errors.
    """
    hass, entry, subentry = request.hass, request.entry, request.subentry
    model_generation = catalog_generation()
    phase = perf_counter()
    revision = request.message.get("revision")
    if not isinstance(revision, str):
        raise HomeAssistantError(
            "Configuration revision is required; reload the latest saved settings before saving."
        )
    _require_agent_config_revision(subentry, revision)
    if editor_timings is not None:
        editor_timings["stale_revision_ms"] = _elapsed_ms(phase)

    phase = perf_counter()
    field_only = is_field_only_configuration_update(updates)
    projection = (
        persisted_config_projection(subentry) if editor_timings is not None else None
    )
    snapshot = projection.snapshot if projection is not None else None
    cached_tools = (
        snapshot[CONF_FUNCTION_TOOLS]
        if snapshot is not None and CONF_FUNCTION_TOOLS not in updates
        else None
    )
    if editor_timings is not None:
        editor_timings["function_state_lookup_ms"] = _elapsed_ms(phase)
    phase = perf_counter()
    repair_issues: dict[str, str] = {}
    try:
        if updates.keys() & (GUEST_V2_FIELDS | {CONF_GUEST_MODE_ENABLED}):
            _require_guest_policy_repair(
                subentry, updates, confirm=request.message.get("confirm")
            )
        if field_only:
            _, normalized = merge_unchanged_function_configuration(
                subentry, updates, provider=provider, repair_issues=repair_issues
            )
        else:
            normalized = merge_agent_config(
                subentry.data,
                updates,
                validated_functions=(cached_tools, None)
                if cached_tools is not None
                else None,
                provider=provider,
            )
        # The field-only merge can discover repair state as it validates.
        repair_state = (
            projection.repair_state if field_only and projection is not None else None
        )
        if editor_timings is not None:
            editor_timings["function_tools_reused"] = (
                repair_state is not None or cached_tools is not None
            )
            editor_timings["function_groups_reused"] = repair_state is not None or (
                field_only and snapshot is not None
            )
            editor_timings["merge_validation_ms"] = _elapsed_ms(phase)
        phase = perf_counter()
        if updates.keys() - _RULE_INDEPENDENT_CONFIGURATION_FIELDS:
            await _async_validate_configuration_request(
                hass, entry, subentry, normalized, request.user_id
            )
        await _async_validate_configuration_users(hass, subentry, updates, normalized)
    except AgentConfigError as err:
        if editor_timings is None:
            raise
        return {"valid": False, "errors": {err.field: str(err).split(": ", 1)[-1]}}
    if editor_timings is not None:
        editor_timings["model_request_validation_ms"] = _elapsed_ms(phase)

    phase = perf_counter()
    _require_agent_config_revision(subentry, revision)
    if not field_only:
        await _async_validate_configuration_dependencies(
            hass, entry, subentry, normalized
        )
        _require_agent_config_revision(subentry, revision)
    # Both callers persist synchronously after preparation returns.
    require_current_configuration_catalogue(hass, model_generation)
    persisted = project_agent_config_updates(
        subentry.data, updates, normalized, provider=provider
    )
    if editor_timings is not None:
        editor_timings["persistence_preparation_ms"] = _elapsed_ms(phase)
    return _PreparedConfigurationWrite(
        normalized, persisted, repair_state, cached_tools, repair_issues
    )


async def _finish_saved_usage_retention(
    request: _ManagementRequest, updated_fields: Mapping[str, Any] | None
) -> None:
    with after_confirmed_mutation(
        "Configuration was saved, but Usage retention could not finish. "
        "Reload the settings and save retention again to retry cleanup."
    ):
        await async_finish_usage_retention_write(
            request.hass,
            request.entry_id,
            request.subentry_id,
            updated_fields=updated_fields,
        )


async def _async_save_configuration(request: _ManagementRequest) -> dict[str, Any]:
    """Persist the editor's candidate and return its frontend snapshot."""
    from .management_loading_performance import (
        _agent_snapshot,
        _snapshot_normalized_configuration,
    )

    started = perf_counter()
    timings: dict[str, Any] = {}
    hass, is_admin, message = request.hass, request.is_admin, request.message
    entry, subentry = request.entry, request.subentry
    provider = entry_api_provider(entry)
    title = message.get("title")
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            return {"valid": False, "errors": {"title": "must not be empty"}}
        try:
            title = validate_agent_title(title)
        except HomeAssistantError as err:
            return {"valid": False, "errors": {"title": str(err)}}

    _require_admin(is_admin)
    updates = message.get("config", {})
    if not isinstance(updates, dict):
        raise HomeAssistantError("config must be an object")
    prepared = await _async_prepare_configuration_write(
        request, updates, provider=provider, editor_timings=timings
    )
    if isinstance(prepared, dict):
        return prepared
    normalized, persisted = prepared.normalized, prepared.persisted
    repair_state = prepared.repair_state
    saved_title = title.strip() if isinstance(title, str) else subentry.title
    refresh_local_handling = _local_handling_config_changed(
        subentry.data, persisted, updates
    )
    # merge_agent_config validated both fields before persistence. Decode the
    # normalized YAML for the editor without repeating schema validation.
    phase = perf_counter()
    response_data = normalized
    if repair_state is not None:
        response_data = dict(normalized)
        response_data[CONF_FUNCTION_TOOLS] = repair_state.valid
        response_data[CONF_FUNCTION_GROUPS] = repair_state.groups
    elif prepared.cached_tools is not None:
        response_data = dict(normalized)
        response_data[CONF_FUNCTION_TOOLS] = prepared.cached_tools
    snapshot = (
        response_data
        if prepared.repair_issues
        else _snapshot_normalized_configuration(
            response_data, validated=True, provider=provider
        )
    )
    timings["response_snapshot_ms"] = _elapsed_ms(phase)
    phase = perf_counter()
    capability_hits = _cached_model_capabilities.cache_info().hits
    capabilities = _configuration_model_capabilities(
        str(snapshot.get("azure_model") or snapshot[CONF_CHAT_MODEL]),
        provider=provider,
    )
    timings["model_capabilities_ms"] = _elapsed_ms(phase)
    timings["model_capabilities_cache_hit"] = (
        _cached_model_capabilities.cache_info().hits > capability_hits
    )
    saved = {
        "title": saved_title,
        "config": snapshot,
        "revision": None,
        "model_capabilities": capabilities,
        "configuration_repair": prepared.repair_issues,
        **_inactive_reasoning_metadata(persisted, snapshot),
    }
    if repair_state is not None:
        saved["function_repair"] = {
            "invalid_tools": deepcopy(repair_state.invalid),
            "invalid_count": len(repair_state.invalid),
            "group_issues": deepcopy(repair_state.group_issues),
            "persisted_groups": deepcopy(repair_state.raw_groups),
            "validation_error": repair_state.issue,
            "isolatable": bool(repair_state.invalid),
            "tools_valid": not repair_state.invalid
            and repair_state.field_updates_allowed,
            **group_collection_repair_metadata(persisted),
        }
    phase = perf_counter()
    if refresh_local_handling:
        saved["local_handling"] = local_handling_snapshot(
            hass,
            str(entry.entry_id),
            str(subentry.subentry_id),
            snapshot.get(CONF_LOCAL_INTENT_EXCLUSIONS, []),
        )
    timings["local_handling_ms"] = _elapsed_ms(phase)
    phase = perf_counter()
    agent = _agent_snapshot(hass, entry, subentry, config=snapshot, title=saved_title)
    timings["agent_snapshot_ms"] = _elapsed_ms(phase)
    phase = perf_counter()
    result = {
        "valid": True,
        "errors": {},
        **saved,
        "agent": agent,
        "_performance": timings,
    }
    timings["response_assembly_ms"] = _elapsed_ms(phase)
    phase = perf_counter()
    async with async_saved_configuration(
        hass,
        entry,
        subentry,
        data=persisted,
        updated_fields=updates,
        title=saved_title if isinstance(title, str) else None,
    ) as live_update:
        timings["subentry_update_ms"] = _elapsed_ms(phase)
        timings["live_runtime_update"] = live_update
        phase = perf_counter()
        with after_confirmed_mutation(
            "Configuration was saved. Reload the latest settings before editing again."
        ):
            revision = saved_agent_config_revision(subentry, persisted, saved_title)
            result["revision"] = revision
            timings["revision_calculation_ms"] = _elapsed_ms(phase)

        phase = perf_counter()
        try:
            if not prepared.repair_issues:
                seed_persisted_config_projection(entry, subentry, snapshot, revision)
        except Exception:
            _LOGGER.debug("Committed configuration could not seed its optional cache")
        timings["projection_seed_ms"] = _elapsed_ms(phase)
        timings["total_ms"] = _elapsed_ms(started)
    return result


_CONFIGURATION_SAVE_LOCKS: WeakValueDictionary[tuple[int, str, str], asyncio.Lock] = (
    WeakValueDictionary()
)


def _configuration_save_lock(request: _ManagementRequest) -> asyncio.Lock:
    key = (id(request.hass), request.entry_id, request.subentry_id)
    return _CONFIGURATION_SAVE_LOCKS.setdefault(key, asyncio.Lock())


async def async_configuration_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the configuration Management section."""
    hass = request.hass
    user_id = request.user_id
    is_admin = request.is_admin
    message = request.message
    entry = request.entry
    provider = entry_api_provider(entry)
    subentry = request.subentry
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    _require_admin(is_admin)
    if action in {"skills_catalogue", "skills_reload"}:
        from .management_configuration_guidance import configuration_skill_loader_status
        from .skills import SkillManager

        try:
            manager = await SkillManager.async_get_instance(hass)
            if action == "skills_reload":
                await manager.async_load_skills()
        except (HomeAssistantError, OSError, ValueError) as err:
            log_handled_failure(_LOGGER, "Unable to load the Skill catalogue", err)
            return {"available": False}
        return {
            "available": True,
            "installed": sorted(skill.name for skill in manager.get_all_skills()),
            "loader_available": configuration_skill_loader_status(
                subentry.data
            ).available,
        }
    if action == "save":
        async with _configuration_save_lock(request):
            return await _async_save_configuration(request)
    if action == "retention_get":
        started = perf_counter()
        projection_diagnostics: dict[str, Any] = {}
        projection = persisted_config_projection(subentry, projection_diagnostics)
        fields = (CONF_USAGE_REQUEST_RETENTION_DAYS, CONF_USAGE_RUN_RETENTION_DAYS)
        options = _cached_configuration_options()
        return {
            "title": subentry.title,
            "revision": projection.revision,
            "config": {key: deepcopy(projection.retention[key]) for key in fields},
            "options": {key: deepcopy(options[key]) for key in fields},
            "projection": "retention",
            "_performance": {
                **projection_diagnostics,
                "projection_ms": _elapsed_ms(started),
            },
        }
    if action == "get":
        # An authoritative recovery read must follow any admitted editor save.
        async with _configuration_save_lock(request):
            pass
        started = perf_counter()
        phase = perf_counter()
        projection_diagnostics = {}
        projection = persisted_config_projection(subentry, projection_diagnostics)
        projection_ms = _elapsed_ms(phase)
        phase = perf_counter()
        defaults_cache_hit = _cached_configuration_defaults.cache_info().currsize > 0
        defaults = _configuration_defaults()
        defaults_ms = _elapsed_ms(phase)
        from .management_function_repair import safe_configuration_payload

        def repair_response(
            *,
            strict_skipped: bool,
            attempt_ms: float,
            validation_ms: float,
            state_cache_hit: bool,
        ) -> dict[str, Any]:
            repair_started = perf_counter()
            safe = safe_configuration_payload(
                hass, entry, subentry, projection=projection
            )
            safe["server_epoch"] = _MANAGEMENT_SERVER_EPOCH
            safe["_performance"] = {
                **projection_diagnostics,
                "projection_ms": projection_ms,
                "defaults_snapshot_ms": defaults_ms,
                "snapshot_attempt_ms": attempt_ms,
                "strict_snapshot_skipped_for_repair": strict_skipped,
                "repair_state_cache_hit": state_cache_hit,
                "function_validation_ms": validation_ms,
                "function_issue_check_ms": validation_ms,
                "repair_projection_ms": _elapsed_ms(repair_started),
                "total_ms": _elapsed_ms(started),
            }
            return safe

        preflight_started = perf_counter()
        prepared_options = await async_prepare_persisted_function_tools(
            hass, projection
        )
        repair_hint = False
        if projection.snapshot is None:
            health = peek_function_tool_health(dict(projection.data))
            repair_hint = (
                projection.repair_state is not None
                or bool(health and health.get("validation_error"))
                or has_unavailable_native_tool(prepared_options)
            )
        if repair_hint:
            state, state_cache_hit = repair_state_for_projection(projection)
            if state is not None:
                return repair_response(
                    strict_skipped=True,
                    attempt_ms=0.0,
                    validation_ms=_elapsed_ms(preflight_started),
                    state_cache_hit=state_cache_hit,
                )
        repair_preflight_ms = _elapsed_ms(preflight_started)
        phase = perf_counter()
        configuration_repair: dict[str, str] = {}
        try:
            snapshot_diagnostics: dict[str, Any] = {}
            config, snapshot_cache_hit = normalized_persisted_config_snapshot(
                projection,
                snapshot_diagnostics,
                default_snapshot=defaults,
                provider=provider,
            )
        except AgentConfigError as err:
            # Retain the normal cached fast path for valid tools. A malformed
            # Function Tool snapshot can still be served through quarantine,
            # including on cold reads before the catalogue is available.
            snapshot_attempt_ms = _elapsed_ms(phase)
            validation_started = perf_counter()
            state, state_cache_hit = repair_state_for_projection(projection)
            if state is None:
                if err.field.split("[", 1)[0] not in REPAIRABLE_CONFIGURATION_FIELDS:
                    raise
                # This projection is for repairing saved values in the editor.
                config = agent_config_model_repair_snapshot(
                    dict(projection.data),
                    provider=provider,
                    issues=configuration_repair,
                )
                snapshot_cache_hit = False
            else:
                return repair_response(
                    strict_skipped=False,
                    attempt_ms=snapshot_attempt_ms,
                    validation_ms=_elapsed_ms(validation_started),
                    state_cache_hit=state_cache_hit,
                )
        config_ms = _elapsed_ms(phase)

        phase = perf_counter()
        revision = projection.revision
        revision_ms = _elapsed_ms(phase)

        phase = perf_counter()
        options_cache_hit = _cached_configuration_options.cache_info().currsize > 0
        options = _configuration_options()
        options_ms = _elapsed_ms(phase)

        phase = perf_counter()
        capabilities = _configuration_model_capabilities(
            str(config.get("azure_model") or config[CONF_CHAT_MODEL]),
            provider=provider,
        )
        model_capabilities_ms = _elapsed_ms(phase)

        assembly_started = perf_counter()
        timings = {
            **projection_diagnostics,
            "projection_ms": projection_ms,
            "repair_preflight_ms": repair_preflight_ms,
            "snapshot_cache_hit": snapshot_cache_hit,
            **snapshot_diagnostics,
            "config_snapshot_ms": config_ms,
            "revision_ms": revision_ms,
            "defaults_snapshot_ms": defaults_ms,
            "defaults_cache_hit": defaults_cache_hit,
            "options_ms": options_ms,
            "options_cache_hit": options_cache_hit,
            "model_capabilities_ms": model_capabilities_ms,
        }
        payload = {
            "title": subentry.title,
            "revision": revision,
            "server_epoch": _MANAGEMENT_SERVER_EPOCH,
            "config": config,
            "timing_upgrade_tools": timing_upgrade_tools(
                config.get(CONF_FUNCTION_TOOLS)
            ),
            "configuration_repair": configuration_repair,
            "defaults": defaults,
            "options": options,
            "model_capabilities": capabilities,
            **_inactive_reasoning_metadata(projection.data, config),
            "direct_openai": is_native_openai_connection(
                entry.data,
                client=getattr(entry, "runtime_data", None),
                allow_query=True,
            ),
            "hosted_web_search_provider_supported": provider != "azure"
            and is_native_openai_connection(
                entry.data, client=getattr(entry, "runtime_data", None)
            ),
            "function_types": sorted(FUNCTIONS),
            "_performance": timings,
        }
        timings["response_assembly_ms"] = _elapsed_ms(assembly_started)
        timings["total_ms"] = _elapsed_ms(started)
        return payload
    if action == "live_metadata":
        requested = message.get("metadata_keys", [])
        if not isinstance(requested, list) or any(
            not isinstance(item, str) for item in requested
        ):
            raise HomeAssistantError("metadata_keys must be a list of strings")
        unknown = set(requested) - _LIVE_CONFIGURATION_METADATA
        if unknown:
            raise HomeAssistantError(
                "Unknown configuration metadata: " + ", ".join(sorted(unknown))
            )
        metadata: dict[str, Any] = {}
        if "local_handling" in requested:
            metadata["local_handling"] = local_handling_snapshot(
                hass,
                entry_id,
                subentry_id,
                subentry.data.get(CONF_LOCAL_INTENT_EXCLUSIONS, []),
            )
        if "exposed_attribute_catalog" in requested:
            metadata["exposed_attribute_catalog"] = exposed_attribute_catalog(
                hass, subentry.data
            )
        return metadata
    if action == "validate":
        updates = message.get("config", {})
        if not isinstance(updates, dict):
            raise HomeAssistantError("config must be an object")
        field_only = is_field_only_configuration_update(updates)
        repair_issues: dict[str, str] = {}

        def validation_candidate() -> dict[str, Any]:
            if field_only:
                return merge_unchanged_function_configuration(
                    subentry, updates, provider=provider, repair_issues=repair_issues
                )[1]
            return merge_agent_config(subentry.data, updates, provider=provider)

        result = _validation_result(validation_candidate)
        if result["valid"]:
            try:
                await _async_validate_configuration_users(
                    hass, subentry, updates, result["config"]
                )
                if updates.keys() - _RULE_INDEPENDENT_CONFIGURATION_FIELDS:
                    await _async_validate_configuration_request(
                        hass, entry, subentry, result["config"], user_id
                    )
            except AgentConfigError as err:
                return {
                    "valid": False,
                    "errors": {err.field: str(err).split(": ", 1)[-1]},
                }
            except HomeAssistantError as err:
                return {"valid": False, "errors": {"api_mode": str(err)}}
            if not field_only:
                try:
                    await _async_validate_configuration_dependencies(
                        hass, entry, subentry, result["config"]
                    )
                except HomeAssistantError as err:
                    return {"valid": False, "errors": {CONF_FUNCTION_TOOLS: str(err)}}
            if not field_only:
                result["config"] = agent_config_snapshot(
                    result["config"], provider=provider
                )
            result["configuration_repair"] = repair_issues
            result["model_capabilities"] = model_capabilities(
                str(
                    result["config"].get("azure_model")
                    or result["config"][CONF_CHAT_MODEL]
                ),
                provider=provider,
            )
        return result
    if action == "update":
        _require_admin(is_admin)
        updates = message.get("config")
        if not isinstance(updates, dict):
            raise HomeAssistantError("config must be an object")
        prepared = await _async_prepare_configuration_write(
            request, updates, provider=provider
        )
        assert isinstance(prepared, _PreparedConfigurationWrite)
        persisted = prepared.persisted
        requested_title = message.get("title")
        saved_title = (
            validate_agent_title(requested_title)
            if requested_title is not None
            else validate_agent_title(subentry.title)
        )
        refresh_local_handling = _local_handling_config_changed(
            subentry.data, persisted, updates
        )
        from .management_loading_performance import _snapshot_normalized_configuration

        snapshot = (
            prepared.normalized
            if prepared.repair_issues
            else _snapshot_normalized_configuration(
                prepared.normalized, validated=True, provider=provider
            )
        )
        result = {
            "valid": True,
            "errors": {},
            "title": saved_title,
            "config": snapshot,
            "configuration_repair": prepared.repair_issues,
            "model_capabilities": model_capabilities(
                str(snapshot.get("azure_model") or snapshot[CONF_CHAT_MODEL]),
                provider=provider,
            ),
        }
        if refresh_local_handling:
            result["local_handling"] = local_handling_snapshot(
                hass,
                entry_id,
                subentry_id,
                snapshot.get(CONF_LOCAL_INTENT_EXCLUSIONS, []),
            )
        async with async_saved_configuration(
            hass,
            entry,
            subentry,
            data=persisted,
            title=saved_title,
            updated_fields=updates,
        ):
            try:
                adopt_saved_configuration_revision(subentry, persisted, result)
            except Exception:
                with after_confirmed_mutation(
                    "Configuration was saved. Reload the latest settings before editing again."
                ):
                    result["revision"] = saved_agent_config_revision(
                        subentry, persisted, saved_title
                    )
            try:
                if not prepared.repair_issues:
                    seed_persisted_config_projection(
                        entry, subentry, snapshot, result["revision"]
                    )
            except Exception:
                _LOGGER.debug(
                    "Committed configuration update could not seed its optional cache"
                )
        return result
    if action == "duplicate":
        _require_admin(is_admin)
        requested_title = message.get("title")
        if requested_title is None:
            suffix = " - Copy"
            source = validate_agent_title(subentry.title)
            base = source[: MAX_AGENT_TITLE_LENGTH - len(suffix)].rstrip()
            title = validate_agent_title(f"{base}{suffix}")
        else:
            title = validate_agent_title(requested_title)
        duplicate_source = {
            key: value
            for key, value in subentry.data.items()
            if key in AGENT_CONFIG_FIELDS
        }
        duplicate = ConfigSubentry(
            data=MappingProxyType(
                project_agent_config_transfer(
                    duplicate_source,
                    normalize_persisted_agent_config(
                        duplicate_source, provider=provider
                    ),
                )
            ),
            subentry_type="conversation",
            title=title,
            unique_id=None,
        )
        _validated_model_request(
            dict(duplicate.data),
            entry.data,
            ha_snapshot=await _async_capacity_ha_snapshot(
                hass, duplicate.data, request.user_id
            ),
        )
        await _async_add_configured_assistant(hass, entry, duplicate)
        return {
            "status": "created",
            "entry_id": entry.entry_id,
            "subentry_id": duplicate.subentry_id,
            "title": duplicate.title,
        }
    if action == "import_preview":
        mode = message.get("mode", "current")
        if mode not in {"current", "new"}:
            raise HomeAssistantError("mode must be current or new")
        parsed = _parse_import_document(
            message.get("document"),
            provider=provider,
            destination=subentry if mode == "current" else None,
        )
        await async_validate_voice_identity_changes(
            hass, subentry.data if mode == "current" else {}, parsed["config"]
        )
        await _async_validate_shortcut_users(hass, parsed["config"])
        ha_snapshot = await _async_capacity_ha_snapshot(
            hass, parsed["config"], request.user_id
        )
        _validated_model_request(parsed["config"], entry.data, ha_snapshot=ha_snapshot)
        if message.get("mode", "current") == "current":
            parsed["config"] = preserve_unselected_archive_retention(
                subentry.data, parsed["config"]
            )
            await _async_validate_configuration_dependencies(
                hass, entry, subentry, parsed["config"], ha_snapshot=ha_snapshot
            )
        preview_config = preserve_agent_model_setting_omissions(
            parsed["config"], agent_config_snapshot(parsed["config"], provider=provider)
        )
        shortened = (
            shortened_usage_retention(subentry.data, parsed["config"])
            if message.get("mode", "current") == "current"
            else {}
        )
        return {
            "valid": True,
            "title": parsed["title"],
            "config": preview_config,
            **({"shortened_usage_retention": shortened} if shortened else {}),
            "summary": {
                "model": parsed["config"][CONF_CHAT_MODEL],
                "tools": len(
                    validate_function_tools(parsed["config"].get("functions"))
                ),
                "function_groups": len(parsed["config"].get("function_groups", [])),
                "speech_rules": len(
                    parsed["config"].get("speech_regex_replacements", [])
                ),
                "shortcut_creation": shortcut_grant_summary(parsed["config"]),
            },
        }
    if action == "import":
        _require_admin(is_admin)
        mode = message.get("mode", "current")
        if mode not in {"current", "new"}:
            raise HomeAssistantError("mode must be current or new")
        model_generation = catalog_generation()
        parsed = _parse_import_document(
            message.get("document"),
            provider=provider,
            destination=subentry if mode == "current" else None,
        )
        await async_validate_voice_identity_changes(
            hass, subentry.data if mode == "current" else {}, parsed["config"]
        )
        await _async_validate_shortcut_users(hass, parsed["config"])
        ha_snapshot = await _async_capacity_ha_snapshot(
            hass, parsed["config"], request.user_id
        )
        _validated_model_request(parsed["config"], entry.data, ha_snapshot=ha_snapshot)
        if mode == "current":
            parsed["config"] = preserve_unselected_archive_retention(
                subentry.data, parsed["config"]
            )
            await _async_validate_configuration_dependencies(
                hass, entry, subentry, parsed["config"], ha_snapshot=ha_snapshot
            )
            if message.get("confirm") is not True:
                raise HomeAssistantError("Explicit confirmation is required")
            _require_agent_config_revision(subentry, message.get("revision"))
            if (
                shortened_usage_retention(subentry.data, parsed["config"])
                and message.get("confirm_retention") is not True
            ):
                raise HomeAssistantError(
                    "Confirm applying shorter Usage detail retention before overwriting configuration"
                )
            require_current_configuration_catalogue(hass, model_generation)
            async with async_saved_configuration(
                hass,
                entry,
                subentry,
                data=parsed["config"],
                title=parsed["title"],
                updated_fields=None,
            ):
                with after_confirmed_mutation(
                    "Configuration was imported. Reload the latest settings before editing again."
                ):
                    revision = saved_agent_config_revision(
                        subentry, parsed["config"], parsed["title"]
                    )
                try:
                    from .management_loading_performance import (
                        _snapshot_normalized_configuration,
                    )

                    snapshot = _snapshot_normalized_configuration(
                        parsed["config"], validated=True, provider=provider
                    )
                    seed_persisted_config_projection(
                        entry, subentry, snapshot, revision
                    )
                except Exception:
                    _LOGGER.debug(
                        "Committed configuration import could not seed its optional cache"
                    )
            return {
                "status": "updated",
                "subentry_id": subentry.subentry_id,
                "revision": revision,
            }
        require_current_configuration_catalogue(hass, model_generation)
        imported = ConfigSubentry(
            data=MappingProxyType(parsed["config"]),
            subentry_type="conversation",
            title=parsed["title"],
            unique_id=None,
        )
        await _async_add_configured_assistant(hass, entry, imported)
        return {"status": "created", "subentry_id": imported.subentry_id}
    if action == "speech_preview":
        sample = message.get("sample_text", "")
        updates = message.get("config", {})
        if not isinstance(sample, str) or not isinstance(updates, dict):
            raise HomeAssistantError("sample_text and config are invalid")
        normalized = merge_agent_config(subentry.data, updates, provider=provider)
        warnings: list[str] = []
        return {
            "speech_text": await async_process_speech_text(
                hass,
                sample,
                normalized,
                warnings=warnings,
                assistant=subentry.subentry_id,
            ),
            **({"warning": warnings[0]} if warnings else {}),
        }
    if action in {"prompt_preview", "request_preview"}:
        updates = message.get("config", {})
        if not isinstance(updates, dict):
            raise HomeAssistantError("config must be an object")
        normalized = merge_agent_config(subentry.data, updates, provider=provider)
        normalized = preserve_legacy_guest_policy(
            {**subentry.data, **updates}, normalized
        )
        return await _async_preview_effective_request(
            hass, entry, subentry, normalized, user_id
        )

    return _unknown_management_action(request)


async def _async_validate_configuration_dependencies(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    config: Mapping[str, Any],
    *,
    renamed_function: tuple[str, str] | None = None,
    rules_manager: Any = None,
    ha_snapshot: ToolSnapshot | None = None,
    deletion: FunctionDeleteRules | None = None,
    quarantine: FunctionConfigurationRepairState | None = None,
) -> None:
    """Validate retained rules against the exact replacement configuration."""
    from .transfer import _async_validate_request_rule_function_dependencies

    if deletion is None:
        rules = rules_manager or await async_get_request_rules(
            hass, entry.entry_id, subentry.subentry_id
        )
        rules_revision = rules.revision()
        document = await rules.async_backup_data()
        from .function_dependency_integrity import (
            async_validate_disappearing_identifiers,
        )

        await async_validate_disappearing_identifiers(
            hass,
            entry,
            subentry,
            subentry.data,
            config,
            get_rules=async_get_request_rules,
            retained_document=document,
        )
    else:
        document = deletion.document

    from .request_rules import validate_saved_model_routes

    validate_saved_model_routes(
        document.get("rules", []), config, entry.data, ha_snapshot=ha_snapshot
    )
    if renamed_function is not None:
        from .function_dependency_integrity import _rule_script_actions

        document = deepcopy(document)
        old_name, new_name = renamed_function
        for rule in document.get("rules", []):
            for reference in inspect_function_references(_rule_script_actions(rule)):
                if (
                    reference.operation == "call"
                    and reference.payload is not None
                    and reference.payload.get("function") == old_name
                ):
                    set_effective_service_field(
                        cast(dict[str, Any], reference.action), "function", new_name
                    )
    # Keep the persistence representation intact: serialized [] is an explicit
    # empty collection, while legacy raw [] retains its default-tool semantics.
    # The dependency validator already permits retained disabled definitions;
    # neither validation nor its temporary projection needs to enable them.
    candidate = deepcopy(dict(config))
    if document.get("rules"):
        await _async_validate_request_rule_function_dependencies(
            hass,
            document,
            candidate,
            **(
                {"quarantine": quarantine}
                if quarantine is not None and quarantine.invalid
                else {}
            ),
        )
    if deletion is None and rules.revision() != rules_revision:
        raise HomeAssistantError(
            "Request Rules changed while validating Function Tools; reload before retrying."
        )


async def async_tools_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the tools Management section."""
    hass = request.hass
    user_id = request.user_id
    is_admin = request.is_admin
    message = request.message
    entry = request.entry
    subentry = request.subentry
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    _require_admin(is_admin)
    if action in {"ha_catalog", "ha_add"}:
        from homeassistant.helpers import entity_registry as er

        preview_devices: dict[str, str] = {}
        satellites = hass.states.async_all("assist_satellite")
        if satellites:
            registry = er.async_get(hass)
            for satellite_state in satellites:
                satellite = registry.async_get(satellite_state.entity_id)
                if (
                    satellite is not None
                    and satellite.device_id
                    and not satellite.disabled_by
                ):
                    preview_devices.setdefault(
                        satellite.device_id, satellite_state.name
                    )
        device_id = message.get("preview_device_id")
        if device_id is not None and (
            not isinstance(device_id, str) or device_id not in preview_devices
        ):
            raise HomeAssistantError("The selected Assist satellite is unavailable")

        references = discovery_references = None
        if action == "ha_add":
            selected = message.get("tools")
            if not isinstance(selected, list) or len(selected) > 1000:
                raise HomeAssistantError("Select up to 1000 individual HA tools")
            if not selected:
                raise HomeAssistantError("Select at least one Home Assistant tool")
            try:
                references = [validate_reference(ref) for ref in selected]
            except ValueError as err:
                raise HomeAssistantError(str(err)) from err
            saved_tools = inspect_function_tools(subentry.data)
            saved_groups = inspect_function_groups(
                subentry.data.get(CONF_FUNCTION_GROUPS, []), saved_tools
            )
            discovery_references = [
                *references,
                *ha_tool_discovery_references(saved_tools, saved_groups, subentry.data),
            ]
        ha_catalog_snapshot = await async_discover(
            hass,
            preview_context(
                hass,
                user_id,
                device_id=device_id,
                subentry_id=subentry_id,
            ),
            discovery_references,
        )
        # Discovery awaits external sources. Re-read canonical state before any
        # synchronous mutation so concurrent saves cannot be overwritten.
        latest_entry = hass.config_entries.async_get_entry(entry_id)
        if latest_entry is None or subentry_id not in latest_entry.subentries:
            raise HomeAssistantError("Agent no longer exists")
        entry = latest_entry
        subentry = entry.subentries[subentry_id]
        discovered_count = len(ha_catalog_snapshot.tools)
        ha_catalog_snapshot = ha_catalog_snapshot.with_delayed_action_preference(
            subentry.data
        )
        tools = inspect_function_tools(subentry.data)
        ha_existing = {
            reference_key(tool["function"]): tool for tool in tools if is_ha_tool(tool)
        }
        if action == "ha_catalog":
            return {
                "discovery": {
                    "registered_apis": ha_catalog_snapshot.registered_apis,
                    "denied_sources": ha_catalog_snapshot.denied_sources,
                    "invalid_tools": ha_catalog_snapshot.invalid_tools,
                    "ambiguous_tools": ha_catalog_snapshot.ambiguous_tools,
                    "withheld_commands": discovered_count
                    - len(ha_catalog_snapshot.tools),
                    "disabled_mcp": sum(
                        entry.disabled_by is not None
                        for entry in hass.config_entries.async_entries("mcp")
                    ),
                    "read_only": read_only_enabled(subentry.data),
                },
                "preview_devices": [
                    {"device_id": device_id, "name": name}
                    for device_id, name in sorted(
                        preview_devices.items(),
                        key=lambda item: (item[1].casefold(), item[0]),
                    )
                ],
                "tools": [
                    {
                        "reference": live.reference,
                        "name": live.reference["tool_name"],
                        "description": live.spec.get("description", ""),
                        "source": live.source_label,
                        "already_added": key in ha_existing,
                    }
                    for key, live in ha_catalog_snapshot.tools.items()
                ],
                "saved": {
                    tool["spec"]["name"]: {
                        "available": key in ha_catalog_snapshot.tools,
                        "name": tool["function"]["tool_name"],
                        "source": ha_catalog_snapshot.tools[key].source_label
                        if key in ha_catalog_snapshot.tools
                        else tool["function"]["source_id"],
                        "description": ha_catalog_snapshot.tools[key].spec.get(
                            "description", ""
                        )
                        if key in ha_catalog_snapshot.tools
                        else "Unavailable in this preview context",
                    }
                    for key, tool in ha_existing.items()
                },
                "unavailable_sources": ha_catalog_snapshot.unavailable_sources,
            }
        assert references is not None
        if any(
            reference_key(ref) not in ha_catalog_snapshot.tools for ref in references
        ):
            raise HomeAssistantError(
                "A selected HA tool is no longer available; refresh the catalogue"
            )
        groups = inspect_function_groups(
            subentry.data.get(CONF_FUNCTION_GROUPS, []), tools
        )
        group_id = message.get("group_id")
        ha_target_group = next(
            (group for group in groups if group["id"] == group_id), None
        )
        if group_id and ha_target_group is None:
            raise HomeAssistantError("Function Group no longer exists")
        occupied = {tool["spec"]["name"] for tool in tools}
        for ref in references:
            key = reference_key(ref)
            if key in ha_existing:
                continue
            ha_added_tool = new_reference_tool(ref, occupied)
            tools.append(ha_added_tool)
            ha_existing[key] = ha_added_tool
            if ha_target_group is not None:
                ha_target_group["functions"].append(ha_added_tool["spec"]["name"])
        result = await _persist_function_configuration(
            hass,
            entry,
            subentry,
            tools,
            groups,
            expected_revision=message.get("revision"),
            ha_snapshot=ha_catalog_snapshot,
        )
        selected_keys = {reference_key(ref) for ref in references}
        result["ha_saved"] = {
            tool["spec"]["name"]: {
                "available": True,
                "name": tool["function"]["tool_name"],
                "source": ha_catalog_snapshot.tools[key].source_label,
                "description": ha_catalog_snapshot.tools[key].spec.get(
                    "description", ""
                ),
            }
            for key, tool in ha_existing.items()
            if key in selected_keys
        }
        return result
    if action == "validate":
        return _validation_result(lambda: validate_function_tools(message.get("tools")))
    if action == "serialize":
        editor_source = message.get("tool")
        if isinstance(name := message.get("name"), str):
            _require_agent_config_revision(subentry, message.get("revision"))
            configured = parse_configured_function_tools(subentry.data)
            matches = (
                [
                    saved_tool
                    for saved_tool in configured
                    if isinstance(saved_tool, dict)
                    and isinstance(saved_tool.get("spec"), dict)
                    and saved_tool["spec"].get("name") == name
                ]
                if isinstance(configured, list)
                else []
            )
            if len(matches) != 1:
                raise HomeAssistantError(
                    "Function Tool is missing or ambiguous; reload the latest saved tools"
                )
            editor_source = matches[0]
        yaml, config = function_tool_editor_payload(editor_source)
        return {"yaml": yaml, "config": config}
    if action == "starter":
        return {"yaml": starter_function_tool_yaml()}
    if action == "built_in_catalog":
        from .built_in_functions import editor_presets

        configured = validate_function_tools(message.get("tools", []))
        return {
            "functions": [
                {
                    "label": preset["label"],
                    "implementation": preset["implementation"],
                    "name": preset["tool"]["spec"]["name"],
                    "description": preset["tool"]["spec"]["description"],
                    "already_configured": preset["already_configured"],
                    "yaml": function_tool_yaml(preset["tool"]),
                }
                for preset in editor_presets(built_in_function_catalog(configured))
            ]
        }
    if action == "validate_yaml":
        from .composite_scheduling import composite_scheduling_preview

        result = _validation_result(
            lambda: validate_single_function_tool(message.get("yaml"))
        )
        if result["valid"]:
            tool = result["config"]
            result.update(
                {
                    "yaml": function_tool_yaml(tool),
                    "name": tool["spec"]["name"],
                    "type": tool["function"]["type"],
                    "description": tool["spec"].get("description", ""),
                }
            )
            if preview := composite_scheduling_preview(tool):
                result["scheduling_preview"] = preview
        return result
    if action == "validate_current":
        state, _ = repair_state_for_projection(persisted_config_projection(subentry))
        if state is None:
            return {"valid": True, "errors": {}}
        errors = {}
        if state.invalid or not state.field_updates_allowed:
            errors[CONF_FUNCTION_TOOLS] = state.issue
        if state.group_issues:
            errors[CONF_FUNCTION_GROUPS] = (
                "Saved Function Groups contain definitions or members needing repair"
            )
        return {
            "valid": False,
            "errors": errors,
            "function_repair": {
                "invalid_count": len(state.invalid),
                "group_issues": deepcopy(state.group_issues),
                **group_collection_repair_metadata(dict(subentry.data)),
            },
        }
    state = (
        persisted_config_projection(subentry).repair_state
        if action == "delete"
        else None
    )
    if state is not None and state.invalid:
        tools, groups = state.valid, state.groups
    else:
        tools = inspect_function_tools(subentry.data)
        groups = inspect_function_groups(
            subentry.data.get(CONF_FUNCTION_GROUPS, []), tools
        )
    if action == "upgrade_timing":
        revision = message.get("revision")
        name = message.get("name")
        if not isinstance(revision, str) or not revision or not isinstance(name, str):
            raise HomeAssistantError("Reload the saved Function Tools before upgrading")
        _require_agent_config_revision(subentry, revision)
        tool = next((item for item in tools if item["spec"]["name"] == name), None)
        if tool is None or not can_upgrade_execute_services(tool):
            raise HomeAssistantError(
                "Only a stock Execute services card without Action Timing can be upgraded"
            )
        # Keep the authored schema and implementation byte-for-byte equivalent.
        # Saved Request Rules use that schema; pending jobs fingerprint it.
        tool["action_timing"] = True

        async def persist() -> dict[str, Any]:
            return await _persist_function_configuration(
                hass,
                entry,
                subentry,
                tools,
                groups,
                user_id=user_id,
                expected_revision=revision,
            )

        return await async_verify_subentry_write(hass, entry, subentry, persist)
    if action == "save":
        if "yaml" in message:
            if "tool" in message:
                raise HomeAssistantError("Provide either yaml or tool, not both")
            validation = _validation_result(
                lambda: validate_single_function_tool(message.get("yaml"))
            )
            if not validation["valid"]:
                return validation
            saved_tool = validation["config"]
        else:
            tool_candidate = message.get("tool")
            if not isinstance(tool_candidate, dict):
                raise HomeAssistantError("tool must be an object")
            saved_tool = validate_function_tools([tool_candidate])[0]
        original_name = message.get("original_name")
        if original_name is not None and not isinstance(original_name, str):
            raise HomeAssistantError("original_name must be a string")
        saved_name = saved_tool["spec"]["name"]
        existing_index = next(
            (
                index
                for index, tool in enumerate(tools)
                if tool["spec"]["name"] == original_name
            ),
            None,
        )
        if original_name is not None and existing_index is None:
            raise HomeAssistantError("The Function Tool no longer exists")
        if any(
            tool["spec"]["name"] == saved_name and index != existing_index
            for index, tool in enumerate(tools)
        ):
            raise HomeAssistantError(f"Function Tool {saved_name} already exists")
        if existing_index is None:
            tools.append(saved_tool)
            return await _persist_function_configuration(
                hass,
                entry,
                subentry,
                tools,
                groups,
                user_id=user_id,
                expected_revision=message.get("revision"),
            )

        tools[existing_index] = saved_tool
        if original_name == saved_name:
            return await _persist_function_configuration(
                hass,
                entry,
                subentry,
                tools,
                groups,
                user_id=user_id,
                expected_revision=message.get("revision"),
            )

        assert original_name is not None
        operation_revision = persisted_config_projection(subentry).revision
        original_data = deepcopy(dict(subentry.data))
        groups = [
            {
                **group,
                "functions": [
                    saved_name if name == original_name else name
                    for name in group["functions"]
                ],
            }
            for group in groups
        ]
        rules, rename_references = await _function_reference_state(
            hass, entry_id, subentry_id, subentry.data, original_name
        )
        rules_revision = rules.revision()
        guest_names = list(subentry.data.get(CONF_GUEST_ALLOWED_FUNCTION_NAMES, []))
        renamed_guest_names = [
            saved_name if name == original_name else name for name in guest_names
        ]
        result = await _persist_function_configuration(
            hass,
            entry,
            subentry,
            tools,
            groups,
            extra_updates={CONF_GUEST_ALLOWED_FUNCTION_NAMES: renamed_guest_names},
            renamed_function=(original_name, saved_name),
            rules_manager=rules,
            user_id=user_id,
            expected_revision=operation_revision,
        )

        def rollback_configuration() -> None:
            _require_agent_config_revision(subentry, result["revision"])
            # Restore the raw snapshot, including quarantined references.
            update_live_subentry(hass, entry, subentry, data=original_data)

        renamed_rule_references = await async_finish_function_rename(
            rules,
            original_name,
            saved_name,
            expected_rules_revision=rules_revision,
            original_references=rename_references.get("request_rules", []),
            rollback_configuration=rollback_configuration,
        )
        result["renamed_references"] = {
            "request_rules": renamed_rule_references,
            "guest_mode": rename_references["guest_mode"],
        }
        return result
    if action == "set_enabled":
        name = message.get("name")
        enabled = message.get("enabled")
        if not isinstance(name, str) or not isinstance(enabled, bool):
            raise HomeAssistantError("name and enabled are required")
        tool = next((item for item in tools if item["spec"]["name"] == name), None)
        if tool is None:
            raise HomeAssistantError("The Function Tool no longer exists")
        operation_revision = persisted_config_projection(subentry).revision
        # Reference projection can fail independently of the write. Prepare it
        # before persistence so a rejected response never hides a saved toggle.
        disabled_references = None
        if not enabled:
            _rules, disabled_references = await _function_reference_state(
                hass, entry_id, subentry_id, subentry.data, name
            )
        tool["enabled"] = enabled
        result = await _persist_function_configuration(
            hass,
            entry,
            subentry,
            tools,
            groups,
            user_id=user_id,
            expected_revision=operation_revision,
        )
        if not enabled:
            result["references"] = disabled_references
        return result
    if action == "delete":
        delete_started = perf_counter()
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        name = message.get("name")
        if not isinstance(name, str):
            raise HomeAssistantError("name is required")
        remaining = [tool for tool in tools if tool["spec"]["name"] != name]
        if len(remaining) == len(tools):
            raise HomeAssistantError("The Function Tool no longer exists")
        phase = perf_counter()
        operation_revision = persisted_config_projection(subentry).revision
        projection_lookup_ms = _elapsed_ms(phase)
        phase = perf_counter()
        deletion = await _function_delete_dependencies(hass, entry, subentry, name)
        reference_lookup_ms = _elapsed_ms(phase)
        groups = [
            {
                **group,
                "functions": [item for item in group["functions"] if item != name],
            }
            for group in groups
        ]
        phase = perf_counter()
        result = await _persist_function_configuration(
            hass,
            entry,
            subentry,
            remaining,
            groups,
            user_id=user_id,
            expected_revision=operation_revision,
            deletion=deletion,
        )
        performance = result.setdefault("_performance", {})
        performance.update(
            {
                "delete_projection_lookup_ms": projection_lookup_ms,
                "dependency_reference_lookup_ms": reference_lookup_ms,
                "delete_persist_call_ms": _elapsed_ms(phase),
                "delete_handler_total_ms": _elapsed_ms(delete_started),
            }
        )
        return result
    if action == "save_group":
        group_candidate = message.get("group")
        if not isinstance(group_candidate, dict):
            raise HomeAssistantError("group must be an object")
        candidate = group_candidate
        candidate_functions = candidate.get("functions", [])
        if not isinstance(candidate_functions, list) or not all(
            isinstance(name, str) for name in candidate_functions
        ):
            raise HomeAssistantError("group functions must be a list of names")
        original_id = message.get("original_id")
        if "repair" in message and not isinstance(message["repair"], bool):
            raise HomeAssistantError("repair must be a boolean")
        if message.get("repair") is True and not isinstance(original_id, str):
            raise HomeAssistantError("Group repair requires an existing original_id")
        if original_id is not None and not isinstance(original_id, str):
            raise HomeAssistantError("original_id must be a string")
        raw_groups = subentry.data.get(CONF_FUNCTION_GROUPS, [])
        if not isinstance(raw_groups, list):
            raise HomeAssistantError(
                "Repair the malformed Function Group collection before adding a Group"
            )
        if original_id is None and len(raw_groups) >= MAX_FUNCTION_GROUPS:
            raise HomeAssistantError(
                f"Function Groups support at most {MAX_FUNCTION_GROUPS} saved groups; "
                "delete a Group before adding another"
            )
        if candidate.get("id") != original_id and any(
            isinstance(group, dict) and group.get("id") == candidate.get("id")
            for group in raw_groups
        ):
            raise HomeAssistantError(
                "Function Group already exists; reload it before replacing it"
            )
        matching = [
            group
            for group in raw_groups
            if isinstance(group, dict) and group.get("id") == original_id
        ]
        if original_id is not None and len(matching) > 1:
            raise HomeAssistantError(
                "Function Group identifier is ambiguous; repair the saved collection first"
            )
        existing = matching[0] if original_id is not None and matching else None
        if original_id is not None and existing is None:
            raise HomeAssistantError("The Function Group no longer exists")
        candidate_name = candidate.get("name")
        previous_name = existing.get("name") if existing is not None else None
        if (
            isinstance(candidate_name, str)
            and (
                not isinstance(previous_name, str)
                or candidate_name.strip().casefold() != previous_name.strip().casefold()
            )
            and any(
                isinstance(group, dict)
                and group is not existing
                and isinstance(group.get("name"), str)
                and group["name"].strip().casefold()
                == candidate_name.strip().casefold()
                for group in raw_groups
            )
        ):
            raise HomeAssistantError(f"duplicate group name: {candidate_name.strip()}")
        selected = set(candidate_functions)
        remaining_groups = [
            {
                **group,
                "functions": [
                    name for name in group["functions"] if name not in selected
                ],
            }
            for group in groups
            if group["id"] != original_id
        ]
        from .agent_config import validate_function_groups as validate_edited_groups

        validated_groups = validate_edited_groups([*remaining_groups, candidate], tools)
        repair_options: dict[str, Any] = {}
        if message.get("repair") is True:
            repair_options["repaired_group"] = original_id
        return await _persist_function_configuration(
            hass,
            entry,
            subentry,
            tools,
            validated_groups,
            user_id=user_id,
            expected_revision=message.get("revision"),
            **repair_options,
            renamed_group=(original_id, candidate["id"])
            if isinstance(original_id, str) and isinstance(candidate.get("id"), str)
            else None,
            extra_updates=group_reference_updates(
                subentry.data, original_id, candidate["id"]
            )
            if isinstance(original_id, str)
            and isinstance(candidate.get("id"), str)
            and original_id != candidate["id"]
            else None,
        )
    if action == "delete_group":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        group_id = message.get("group_id")
        if not isinstance(group_id, str):
            raise HomeAssistantError("group_id is required")
        raw_groups = subentry.data.get(CONF_FUNCTION_GROUPS, [])
        remaining = [group for group in groups if group["id"] != group_id]
        matching = (
            [
                group
                for group in raw_groups
                if isinstance(group, dict) and group.get("id") == group_id
            ]
            if isinstance(raw_groups, list)
            else []
        )
        if not matching:
            raise HomeAssistantError("The Function Group no longer exists")
        if len(matching) > 1:
            raise HomeAssistantError(
                "Function Group identifier is ambiguous; repair the saved collection first"
            )
        return await _persist_function_configuration(
            hass,
            entry,
            subentry,
            tools,
            remaining,
            user_id=user_id,
            expected_revision=message.get("revision"),
            extra_updates=group_reference_updates(subentry.data, group_id, None),
            deleted_group=group_id,
        )

    return _unknown_management_action(request)


async def async_scopes_command(request: _ManagementRequest) -> dict[str, Any]:
    """Load scopes concurrently, only when the Management browser requests them."""
    from .management_loading_performance import async_scope_catalog

    if request.message["action"] == "catalog":
        args = (
            request.hass,
            request.user_id,
            request.is_admin,
            request.entry_id,
            request.subentry_id,
        )
        if "scope_kind" not in request.message:
            return await async_scope_catalog(*args)
        return await async_scope_catalog(
            *args,
            scope_kind=str(request.message["scope_kind"]),
        )
    return _unknown_management_action(request)


async def async_service_catalog_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the service catalog Management section."""
    hass = request.hass
    is_admin = request.is_admin
    action = request.message["action"]
    if action == "get":
        _require_admin(is_admin)
        return {"services": await service_helper.async_get_all_descriptions(hass)}

    return _unknown_management_action(request)


async def async_diagnostics_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the diagnostics Management section."""
    hass = request.hass
    entry = request.entry
    subentry = request.subentry
    action = request.message["action"]
    if action == "support_preview":
        from .support_report import async_support_preview

        _require_admin(request.is_admin)
        return await async_support_preview(
            hass, entry, subentry, request.message.get("settings", {})
        )
    if action in {"bench_models", "bench_trial"}:
        from .model_bench import async_bench_trial, bench_models

        _require_admin(request.is_admin)
        if action == "bench_models":
            tiers = bench_models(entry)
            return {
                "models": list(tiers),
                "presets": ["simple", "large"],
                "tiers": {model: list(choices) for model, choices in tiers.items()},
            }
        return await async_bench_trial(
            hass,
            entry,
            subentry,
            request.message.get("name", ""),
            request.message.get("settings", {}).get("service_tier"),
            request.message.get("settings", {}).get("preset", "simple"),
        )
    if action == "test_agent":
        return (await async_test_agent(hass, entry, subentry)).as_dict()

    return _unknown_management_action(request)


async def async_usage_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the usage Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    if action == "summary" and not is_admin:
        return restricted_usage_summary()
    usage = await async_get_usage(hass, entry_id, subentry_id)
    if action == "summary":
        return usage_summary(usage)
    if action == "daily":
        return await usage_daily_page(
            usage,
            start_date=str(message.get("start_date", "0000-01-01")),
            end_date=str(message.get("end_date", "9999-12-31")),
            limit=int(message.get("limit", 366)),
            offset=int(message.get("offset", 0)),
        )
    if action == "runs":
        return usage_runs_page(
            usage,
            limit=int(message.get("limit", 50)),
            offset=int(message.get("offset", 0)),
            successful=message.get("successful"),
        )
    if action == "requests":
        run_id = message.get("run_id")
        if not isinstance(run_id, str) and not (
            run_id is None and message.get("all_requests") is True
        ):
            raise HomeAssistantError("run_id is required")
        return usage_requests_page(
            usage,
            run_id,
            limit=int(message.get("limit", 100)),
            offset=int(message.get("offset", 0)),
            request_anchor=message.get("request_anchor"),
        )
    if action == "breakdowns":
        return usage_breakdowns(
            usage,
            start_date=message.get("start_date"),
            end_date=message.get("end_date"),
        )
    if action == "retention":
        return {
            "request_days": usage.request_retention_days,
            "run_days": usage.run_retention_days,
        }
    if action == "clear_details":
        _require_admin(is_admin)
        cleared = await usage.async_clear_details(
            confirm=message.get("confirm") is True
        )
        return {**cleared, "storage_warning": usage.dashboard_storage_warning}

    return _unknown_management_action(request)


async def async_conversations_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the conversations Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    subentry = request.subentry
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    scope_id = _selected_scope(
        request.user_id, request.is_admin, request.message.get("scope_id")
    )
    if action in {"active", "end_active"}:
        continuity = async_get_continuity(hass, entry_id, subentry_id)
    if action == "active":
        _require_admin(is_admin)
        return {
            "active": await continuity.async_list(
                normalized_agent_integer(
                    subentry.data,
                    CONF_CONVERSATION_TIMEOUT_MINUTES,
                    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
                )
            )
        }
    if action == "end_active":
        _require_admin(is_admin)
        continuity_key = message.get("continuity_key")
        if not isinstance(continuity_key, str):
            raise HomeAssistantError("continuity_key is required")
        ended = await continuity.async_end(continuity_key)
        if ended:
            function_groups = get_function_group_runtime(hass, entry_id, subentry_id)
            if function_groups is not None:
                function_groups.end_continuity(continuity_key)
            _reset_request_rule_runtime(hass, entry_id, subentry_id, continuity_key)
        return {"ended": int(ended)}
    archive = await async_get_archive(hass, entry_id, subentry_id)
    if action == "list":
        return await archive_list_page(
            archive,
            scope_id,
            limit=int(message.get("limit", 50)),
            offset=int(message.get("offset", 0)),
        )
    if action == "search":
        return await archive_search_page(
            archive,
            scope_id,
            str(message.get("query", "")),
            start_date=message.get("start_date"),
            end_date=message.get("end_date"),
            limit=int(message.get("limit", 20)),
            offset=int(message.get("offset", 0)),
        )
    if action == "get":
        return await archive_get_page(
            archive,
            scope_id,
            str(message.get("session_id", "")),
            start_turn=int(message.get("start_turn", 0)),
            text_offset=int(message.get("text_offset", 0)),
            limit=int(message.get("limit", 20)),
        )
    if action == "get_before":
        return await archive_get_before_page(
            archive,
            scope_id,
            str(message.get("session_id", "")),
            before_turn=int(message.get("before_turn", 0)),
            before_text_offset=int(message.get("before_text_offset", 0)),
            limit=int(message.get("limit", 20)),
        )
    if action == "delete":
        return await archive.async_delete_session(
            scope_id, str(message.get("session_id", ""))
        )
    if action == "clear":
        return await archive.async_clear_scope(
            scope_id, confirm=message.get("confirm") is True
        )
    if action == "delete_range":
        return await archive.async_delete_date_range(
            scope_id,
            str(message.get("start_date", "")),
            str(message.get("end_date", "")),
            confirm=message.get("confirm") is True,
        )
    if action == "settings":
        return conversation_settings_projection(
            settings_snapshot(subentry.data), is_admin=is_admin
        )

    return _unknown_management_action(request)


def _temporary_memory_mutation_result(
    manager: Any, owner: str, result: dict[str, Any]
) -> dict[str, Any]:
    try:
        result["memory_order"] = manager.management_memory_order(owner)
    except Exception:
        _LOGGER.debug("Committed Temporary Memory mutation omitted optional ordering")
    return result


async def _async_temporary_memories_command(
    request: _ManagementRequest,
) -> dict[str, Any]:
    """Manage complete Personal/Shared Temporary Memory without changing runtime retrieval."""
    from .temporary_memory import _valid_owner_scope_id

    hass, user_id, is_admin, message = (
        request.hass,
        request.user_id,
        request.is_admin,
        request.message,
    )
    action = message["action"]
    entry, subentry = request.entry, request.subentry
    # Creating a record acts on the selected destination, even when the editor
    # was opened from a legacy view. Existing-record operations still authorize
    # their source owner and cannot be redirected using target_scope_id.
    scope_id = message.get("scope_id")
    if action == "temporary_add":
        scope_id = message.get("target_scope_id", scope_id)
    selected_scope_id = _selected_scope(user_id, is_admin, scope_id)
    owner = _valid_owner_scope_id(selected_scope_id)
    if owner is None:
        raise HomeAssistantError(
            "Short-term memories require a Personal or Shared owner"
            if action == "temporary_add"
            else "Temporary Memory can only be managed in Personal or Shared scopes"
        )
    manager = await async_get_temporary_memory(
        hass, entry.entry_id, subentry.subentry_id
    )
    manager_any: Any = manager
    if action == "temporary_list":
        records = await manager_any.async_list_owned(owner)
        return {
            "memories": [
                temporary_memory_as_dict(record, include_scope=True)
                | {"owner_scope_id": record.owner_scope_id}
                for record in records
            ],
            "scope_id": owner,
            "stats": (
                manager.stats()
                if is_admin
                else {"active_temporary_memory_count": len(records)}
            ),
        }
    if action == "temporary_add":
        target = owner
        await _require_existing_user_destination(hass, target)
        content = message.get("content")
        category = message.get("category", "general")
        expires_at = message.get("expires_at")
        if not all(isinstance(value, str) for value in (content, category, expires_at)):
            raise HomeAssistantError("Memory, category, and expiry are required")
        try:
            result = await manager_any.async_add_owned(
                target, content, expires_at, category
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        return _temporary_memory_mutation_result(
            manager,
            target,
            {
                "status": result["status"],
                "scope_id": target,
                "memory": result["memory"]
                | {"scope_id": target, "owner_scope_id": target},
            },
        )
    if action == "temporary_clear":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        return {"deleted": await manager.async_clear_owned(owner)}
    memory_id = message.get("memory_id")
    if not isinstance(memory_id, str) or not memory_id:
        raise HomeAssistantError("memory_id is required")
    if action == "temporary_delete":
        deleted = await manager_any.async_delete_owned(owner, [memory_id])
        return {"deleted": deleted}
    content = message.get("content")
    category = message.get("category")
    expires_at = message.get("expires_at")
    if (
        (content is not None and not isinstance(content, str))
        or (category is not None and not isinstance(category, str))
        or (expires_at is not None and not isinstance(expires_at, str))
    ):
        raise HomeAssistantError(
            "content, category, and expires_at must be strings when supplied"
        )
    if content is None and category is None and expires_at is None:
        raise HomeAssistantError("at least one Temporary Memory field is required")
    try:
        record = await manager_any.async_update_owned(
            owner,
            memory_id,
            content,
            expires_at,
            category,
            **{
                key: message[key]
                for key in ("expected_revision", "confirm_duplicate")
                if key in message
            },
        )
    except DuplicateMemoryEdit:
        return {"status": "duplicate"}
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    return _temporary_memory_mutation_result(
        manager,
        owner,
        {
            "memory": temporary_memory_as_dict(record, include_scope=True)
            | {"owner_scope_id": record.owner_scope_id}
        },
    )


async def _async_memory_explanation(
    request: _ManagementRequest, scope_id: str
) -> dict[str, Any]:
    """Explain one current item in an already authorized Memory view."""
    from .const import (
        CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
        CONF_REPEAT_LAST_RESPONSE,
        CONF_TEMPORARY_MEMORY,
        DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
        DEFAULT_TEMPORARY_MEMORY,
        TEMPORARY_MEMORY_OFF,
    )
    from .conversation_archive import live_session_is_private
    from .conversation_id_ownership import latest_default_memory_use
    from .memory import MemoryRecord, memory_enabled
    from .temporary_memory import TemporaryMemoryRecord, _valid_owner_scope_id

    kind = request.message.get("scope_kind")
    memory_id = request.message.get("memory_id")
    if (
        kind not in ("memory", "temporary")
        or not isinstance(memory_id, str)
        or not memory_id
    ):
        raise HomeAssistantError("Choose a saved memory to explain")
    hass, entry, agent = request.hass, request.entry_id, request.subentry_id
    data = request.subentry.data
    item: MemoryRecord | TemporaryMemoryRecord | None
    if kind == "temporary":
        if not _valid_owner_scope_id(scope_id):
            raise HomeAssistantError("Choose a personal or shared short-term memory")
        temporary = await async_get_temporary_memory(hass, entry, agent)
        item = await temporary.async_owned_snapshot(scope_id, memory_id)
        automatic = (
            data.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
            != TEMPORARY_MEMORY_OFF
        )
    else:
        owner = _memory_scope(scope_id)
        manager = await async_get_memory(hass, entry, agent)
        records = await manager.async_get_many([(owner, memory_id)], [owner])
        item = records[0] if records else None
        automatic = (
            memory_enabled(data)
            and owner != ANONYMOUS_USER_ID
            and (
                owner != SHARED_HOUSEHOLD_SCOPE_ID
                or data.get(CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE)
                != SHARED_MEMORY_DISABLED
            )
            and normalized_agent_integer(
                data,
                CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
                DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
            )
            > 0
        )
    if item is None:
        return {"available": False}
    # The Memory read has already authorized this owner. An ID in another
    # owner's selection (including a shared fact on a personal turn) is private.
    continuity = async_get_continuity(hass, entry, agent)
    managed = await continuity.async_latest_memory_use(
        entry,
        scope_id,
        normalized_agent_integer(
            data,
            CONF_CONVERSATION_TIMEOUT_MINUTES,
            DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
        ),
    )
    native = latest_default_memory_use(hass, entry, agent, scope_id)
    latest = max(
        (use for use in (managed, native) if use is not None),
        key=lambda pair: pair[0].at,
        default=None,
    )
    if latest and live_session_is_private(hass, entry, agent, latest[2]):
        latest = None
    return {
        "available": True,
        "updated_at": item.updated_at,
        "automatic_enabled": automatic,
        "repeat_enabled": data.get(CONF_REPEAT_LAST_RESPONSE, True) is True,
        "session": latest[0].explain(
            temporary=kind == "temporary",
            memory_id=memory_id,
            updated_at=item.updated_at,
            expires_at=latest[1],
        )
        if latest
        else None,
    }


async def async_memories_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the memories Management section."""
    hass = request.hass
    user_id = request.user_id
    is_admin = request.is_admin
    message = request.message
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    if action in {
        "temporary_list",
        "temporary_add",
        "temporary_update",
        "temporary_delete",
        "temporary_clear",
    }:
        return await _async_temporary_memories_command(request)
    scope_id = _selected_scope(
        request.user_id, request.is_admin, request.message.get("scope_id")
    )
    if action == "explain":
        return await _async_memory_explanation(request, scope_id)
    if action.startswith("temporary_"):
        # Preserve initialization on unrecognized legacy temporary actions.
        await async_get_temporary_memory(hass, entry_id, subentry_id)
    memory = await async_get_memory(hass, entry_id, subentry_id)
    owner = _memory_scope(scope_id)
    if action in {"list", "search"}:
        return await async_browse_memories(
            memory, owner, scope_id, message, include_scope=is_admin
        )
    if action in {"add", "update"}:
        from .management_browser import memory_mutation_result

        metadata = {
            field: message[field]
            for field in ("subject", "key", "valid_from")
            if field in message
        }
        target = scope_id
        if "target_scope_id" in message:
            target = _selected_scope(user_id, is_admin, message["target_scope_id"])
            if action == "update" and target != scope_id:
                await _require_existing_user_destination(hass, target)
                if not (
                    (
                        scope_id.startswith("user:")
                        and target == SHARED_HOUSEHOLD_SCOPE_ID
                    )
                    or (
                        scope_id == SHARED_HOUSEHOLD_SCOPE_ID
                        and target.startswith("user:")
                    )
                ):
                    raise HomeAssistantError(
                        "Memory moves require Personal and Shared scopes"
                    )
                if (
                    target == SHARED_HOUSEHOLD_SCOPE_ID
                    and request.subentry.data.get(
                        CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE
                    )
                    == SHARED_MEMORY_DISABLED
                ):
                    raise HomeAssistantError("Shared household memory is disabled")
        if action == "add":
            await _require_existing_user_destination(hass, target)
            status, record = await memory.async_add_record(
                _memory_scope(target),
                str(message.get("content", "")),
                str(message.get("category", "general")),
                "explicit",
                **metadata,
            )
            completion = (
                nullcontext()
                if status == "duplicate"
                else after_confirmed_mutation(
                    "Memory was saved. Reload Memories before editing it again."
                )
            )
            with completion:
                return {
                    "status": status,
                    "scope_id": target,
                    "memory": memory_mutation_result(record, include_scope=is_admin),
                }
        try:
            record = await memory.async_update(
                owner,
                str(message.get("memory_id", "")),
                message.get("content"),
                message.get("category"),
                **metadata,
                target_user_id=_memory_scope(target),
                expected_revision=message.get("expected_revision"),
                clear_fields=message.get("clear_fields"),
                source="explicit",
                confirm_duplicate=message.get("confirm_duplicate", True),
            )
        except DuplicateMemoryEdit:
            return {"status": "duplicate"}
        with after_confirmed_mutation(
            "Memory was saved. Reload Memories before editing it again."
        ):
            return {
                "status": "updated",
                "scope_id": target,
                "memory": memory_mutation_result(record, include_scope=is_admin),
            }
    if action == "delete":
        return {
            "deleted": await memory.async_delete(
                owner, [str(message.get("memory_id", ""))]
            )
        }
    if action == "clear":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        return {"deleted": await memory.async_clear(owner, message.get("category"))}
    if action == "reassign_legacy":
        _require_admin(is_admin)
        target = _selected_scope(user_id, True, message.get("target_scope_id"))
        await _require_existing_user_destination(hass, target)
        memory_ids = message.get("memory_ids")
        if not isinstance(memory_ids, list) or not all(
            isinstance(value, str) for value in memory_ids
        ):
            raise HomeAssistantError("memory_ids must be a list of strings")
        return await memory.async_reassign(
            ANONYMOUS_USER_ID, _memory_scope(target), memory_ids
        )

    return _unknown_management_action(request)


def _knowledge_availability(
    options: Mapping[str, Any], enabled_count: int | None, total_count: int | None
) -> dict[str, Any]:
    from .feature_status import management_feature_status

    return management_feature_status(
        options,
        knowledge_source_count=enabled_count,
        knowledge_total_source_count=total_count,
    )["knowledge"]


def _knowledge_mutation_result(
    request: _ManagementRequest,
    library: Any,
    result: dict[str, Any],
    source: Any = None,
) -> dict[str, Any]:
    from .knowledge import source_summary

    if source is not None:
        result["source"] = {
            "source_id": source.source_id,
            "updated_at": source.updated_at,
        }
    enrichments = {
        "stats": library.stats,
        "feature_status": lambda: _knowledge_availability(
            request.subentry.data, library.source_count, library.total_source_count
        ),
    }
    if source is not None:
        enrichments["source"] = lambda: knowledge_source_as_dict(source)
        enrichments["summary"] = lambda: source_summary(source)
        enrichments["source_order"] = lambda: library.management_source_order()
    for name, build in enrichments.items():
        try:
            result[name] = build()
        except Exception:
            _LOGGER.debug("Committed Knowledge mutation omitted optional %s", name)
    return result


async def async_knowledge_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the knowledge Management section."""
    hass = request.hass
    message = request.message
    entry_id = request.entry_id
    subentry_id = request.subentry_id
    action = request.message["action"]
    _selected_scope(request.user_id, request.is_admin, request.message.get("scope_id"))
    if action == "list":
        try:
            library = await async_get_knowledge(hass, entry_id, subentry_id)
            sources = await library.async_list()
            stats = library.stats()
        except HomeAssistantError, OSError, ValueError:
            return {"sources_unavailable": True}
        # The list includes disabled sources even when diagnostics are malformed.
        listed = sources if isinstance(sources, list) else []
        enabled_count = sum(
            isinstance(source, Mapping) and source.get("enabled") is not False
            for source in listed
        )
        return {
            "sources": sources,
            "sources_read_only": getattr(library, "needs_storage_repair", False)
            is True,
            "stats": stats,
            "feature_status": _knowledge_availability(
                request.subentry.data, enabled_count, len(listed)
            ),
        }
    if action == "set_enabled":
        _require_admin(request.is_admin)
        enabled = message.get("enabled")
        if not isinstance(enabled, bool):
            raise HomeAssistantError("enabled must be a boolean")
        loaded_library = (
            await async_get_knowledge(hass, entry_id, subentry_id)
            if enabled
            else get_loaded_knowledge(hass, entry_id, subentry_id)
        )
        if enabled and getattr(loaded_library, "needs_storage_repair", False) is True:
            raise StorageRepairRequired("Knowledge Library")
        normalized, snapshot = merge_unchanged_function_configuration(
            request.subentry,
            {CONF_KNOWLEDGE_ENABLED: enabled},
            provider=entry_api_provider(request.entry),
        )
        persisted = normalized
        from .management_loading_performance import _snapshot_normalized_configuration

        response_data = dict(persisted)
        response_data[CONF_FUNCTION_TOOLS] = snapshot[CONF_FUNCTION_TOOLS]
        response_data[CONF_FUNCTION_GROUPS] = snapshot[CONF_FUNCTION_GROUPS]
        snapshot = _snapshot_normalized_configuration(
            response_data, validated=True, provider=entry_api_provider(request.entry)
        )
        await _async_validate_capability_activation(
            request, persisted, CONF_KNOWLEDGE_ENABLED
        )
        update_live_subentry(
            request.hass, request.entry, request.subentry, data=persisted
        )
        source_count = total_source_count = None
        try:
            if optional_manager_ready(loaded_library):
                total_source_count = int(loaded_library.total_source_count)
                source_count = int(loaded_library.source_count)
        except HomeAssistantError, OSError, RuntimeError, TypeError, ValueError:
            total_source_count = source_count = None
            _LOGGER.debug("Knowledge setting saved without stored source counts")
        result: dict[str, Any] = {
            "revision": None,
            "knowledge_enabled": bool(persisted.get(CONF_KNOWLEDGE_ENABLED, False)),
            "feature_status": _knowledge_availability(
                persisted, source_count, total_source_count
            ),
        }
        revision = saved_agent_config_revision(
            request.subentry, persisted, request.subentry.title
        )
        result["revision"] = revision
        try:
            seed_persisted_config_projection(
                request.entry, request.subentry, snapshot, revision
            )
        except Exception:
            _LOGGER.debug(
                "Committed Knowledge setting could not seed its optional cache"
            )
        return result
    source_id = (
        validate_source_id(message.get("source_id"))
        if action in {"get", "update", "delete"}
        else ""
    )
    if (
        action in {"create", "update"}
        and "confirm_duplicate" in message
        and not isinstance(message["confirm_duplicate"], bool)
    ):
        raise ValueError("confirm_duplicate must be a boolean")
    library = await async_get_knowledge(hass, entry_id, subentry_id)
    if action == "get":
        source = await library.async_get(source_id)
        source_result: dict[str, Any] = {"source": knowledge_source_as_dict(source)}
        if getattr(library, "needs_storage_repair", False) is True:
            source_result["sources_read_only"] = True
        return source_result
    if action == "create":
        create_options = {
            key: message[key]
            for key in ("create_token", "confirm_duplicate")
            if key in message
        }
        try:
            knowledge_source = await library.async_create(
                message.get("title", ""),
                message.get("description", ""),
                message.get("content", ""),
                message.get("enabled", True),
                **create_options,
            )
        except DuplicateKnowledgeSource:
            return {"status": "duplicate"}
        if isinstance(knowledge_source, DeletedKnowledgeCreation):
            return {
                "status": "deleted_after_create",
                "creation_receipt": {
                    "source_id": knowledge_source.source_id,
                    "created_at": knowledge_source.created_at,
                },
            }
        with after_confirmed_mutation(
            "Knowledge source was saved. Reload Knowledge to read it."
        ):
            return _knowledge_mutation_result(
                request, library, {"status": "created"}, knowledge_source
            )
    if action == "update":
        try:
            knowledge_source = await library.async_update(
                source_id,
                message.get("title"),
                message.get("description"),
                message.get("content"),
                message.get("enabled"),
                expected_revision=message.get("expected_revision"),
                # Editors that predate edit confirmation expect a saved source.
                confirm_duplicate=message.get("confirm_duplicate", True),
            )
        except DuplicateKnowledgeSource:
            return {"status": "duplicate"}
        with after_confirmed_mutation(
            "Knowledge source was saved. Reload Knowledge to read it."
        ):
            return _knowledge_mutation_result(
                request, library, {"status": "updated"}, knowledge_source
            )
    if action == "delete":
        if message.get("confirm") is not True:
            raise HomeAssistantError("Explicit confirmation is required")
        deleted = int(await library.async_delete(source_id))
        return _knowledge_mutation_result(request, library, {"deleted": deleted})

    return _unknown_management_action(request)


async def async_settings_command(request: _ManagementRequest) -> dict[str, Any]:
    """Handle the settings Management section."""
    hass = request.hass
    is_admin = request.is_admin
    message = request.message
    entry = request.entry
    subentry = request.subentry
    action = request.message["action"]
    _selected_scope(request.user_id, request.is_admin, request.message.get("scope_id"))
    if action == "update":
        _require_admin(is_admin)
        updates = message.get("settings")
        if not isinstance(updates, dict):
            raise HomeAssistantError("settings must be an object")
        normalized = _validate_settings(updates, subentry.data)
        if not isinstance(message.get("revision"), str):
            raise HomeAssistantError(
                "Configuration revision is required; reload the latest saved settings"
            )
        _require_agent_config_revision(subentry, message["revision"])
        candidate, _snapshot = merge_unchanged_function_configuration(
            subentry, normalized, provider=entry_api_provider(entry), repair_issues={}
        )
        if updates.keys() - _RULE_INDEPENDENT_CONFIGURATION_FIELDS:
            await _async_validate_configuration_request(
                hass, entry, subentry, candidate, request.user_id
            )
        if updates.keys() & VOICE_IDENTITY_FIELDS:
            await async_validate_voice_identity_changes(hass, subentry.data, candidate)
        _require_agent_config_revision(subentry, message["revision"])
        snapshot = settings_snapshot(candidate)
        update_configuration_subentry(hass, entry, subentry, data=candidate)
        try:
            with after_confirmed_mutation(
                "Settings were saved. Reload the latest settings before editing again."
            ):
                return {
                    "settings": snapshot,
                    "revision": saved_agent_config_revision(
                        subentry, candidate, subentry.title
                    ),
                }
        finally:
            await _finish_saved_usage_retention(request, normalized)

    return _unknown_management_action(request)


async def async_overview_command(request: _ManagementRequest) -> dict[str, Any]:
    """Load and project the selected agent's bounded Overview."""
    from .management_loading_performance import (
        async_overview_detail,
        async_overview_primary,
        async_overview_summary,
    )

    action = request.message["action"]
    if action not in {"summary", "primary", "detail"}:
        return _unknown_management_action(request)
    kind = ""
    if action == "detail":
        detail_kind = request.message.get("kind")
        if not isinstance(detail_kind, str):
            raise HomeAssistantError("kind is required")
        kind = detail_kind
        if kind not in {"usage", "memory", "knowledge", "guest_mode", "setup_health"}:
            raise ValueError(
                "kind must be usage, memory, knowledge, guest_mode, or setup_health"
            )
    try:
        if action == "summary":
            result = await async_overview_summary(
                request.hass,
                request.entry,
                request.subentry,
                is_admin=request.is_admin,
                user_id=request.user_id,
            )
        elif action == "primary":
            result = await async_overview_primary(
                request.hass, request.entry, request.subentry, is_admin=request.is_admin
            )
        else:
            result = await async_overview_detail(
                request.hass,
                request.entry,
                request.subentry,
                is_admin=request.is_admin,
                kind=kind,
                user_id=request.user_id,
            )
        return overview_projection(result, is_admin=request.is_admin)
    except (HomeAssistantError, RuntimeError, ValueError, OSError) as err:
        # Only translate reads here. Mutation acknowledgement has its own contract.
        if isinstance(err, OSError) and kind in {"knowledge", "memory", "guest_mode"}:
            label = {
                "knowledge": "Knowledge Library",
                "memory": "Memory",
                "guest_mode": "Guest Mode",
            }[kind]
            log_recovery(
                _LOGGER,
                f"Home Assistant could not read {label} status for Overview",
                err,
                advice="Check Home Assistant storage and refresh Overview.",
            )
            if request.is_admin:
                raise HomeAssistantError(
                    f"{label} status is unavailable. Check Home Assistant storage, then refresh Overview."
                ) from None
        elif request.is_admin:
            raise
        else:
            log_handled_failure(
                _LOGGER, f"Overview status unavailable ({kind or action})", err
            )
    raise HomeAssistantError(
        "Overview status is unavailable. Try again later."
    ) from None


async def async_function_repair_command(request: _ManagementRequest) -> dict[str, Any]:
    """Keep invalid Function Tool recovery at its existing dedicated boundary."""
    from .management_function_repair import async_function_repair

    # The editor may switch routes between a save and its recovery read.
    action = request.message["action"]
    async with (
        _configuration_save_lock(request)
        if action in {"configuration_save", "configuration_get"}
        else nullcontext()
    ):
        return await async_function_repair(
            request.hass, request.user_id, request.is_admin, request.message
        )


async def async_scheduled_actions_command(
    request: _ManagementRequest,
) -> dict[str, Any]:
    """Manage the selected assistant's queue without resolving its entity."""
    from .delayed_tools import ScheduledActionOwner, delayed_tool_manager

    _require_admin(request.is_admin)
    action = request.message["action"]
    if action not in {"list", "cancel", "cleanup"}:
        return _unknown_management_action(request)
    manager = delayed_tool_manager(request.hass)
    if manager is None:
        return {"status": "unavailable"}
    owner = ScheduledActionOwner(
        request.entry_id, request.subentry_id, administrator=True
    )

    async def authorized() -> bool:
        user = await request.hass.auth.async_get_user(request.user_id)
        _require_admin(
            bool(user is not None and verified_active(user) and user.is_admin)
        )
        return True

    if action == "list":
        return await manager.async_list_scheduled_actions(owner, authorized=authorized)
    if action == "cleanup":
        return await manager.async_cleanup_scheduled_actions(
            owner, authorized=authorized
        )
    action_id = request.message.get("action_id")
    if not isinstance(action_id, str):
        raise HomeAssistantError("A complete scheduled action ID is required")
    return await manager.async_cancel_scheduled_action(
        owner, action_id, authorized=authorized
    )


_MANAGEMENT_SECTION_HANDLERS: Final = MappingProxyType(
    {
        "overview": async_overview_command,
        "function_repair": async_function_repair_command,
        "request_rules": async_request_rules_command,
        "guest_mode": async_guest_mode_command,
        "backup": async_backup_command,
        "configuration": async_configuration_command,
        "tools": async_tools_command,
        "scopes": async_scopes_command,
        "service_catalog": async_service_catalog_command,
        "diagnostics": async_diagnostics_command,
        "usage": async_usage_command,
        "conversations": async_conversations_command,
        "memories": async_memories_command,
        "knowledge": async_knowledge_command,
        "scheduled_actions": async_scheduled_actions_command,
        "settings": async_settings_command,
    }
)


async def async_management_command(
    hass: HomeAssistant,
    user_id: str,
    is_admin: bool,
    message: dict[str, Any],
) -> dict[str, Any]:
    """Execute one Management request through a stable, explicitly owned pipeline.

    Keep maintenance outermost, including result projection. Integration-global
    authorization precedes agent lookup; section-specific authorization stays with
    its handler. No setup/feature installer replaces this function.
    """
    from .function_yaml import decode_management_function_request

    try:
        message = decode_management_function_request(message)
    except yaml.YAMLError as err:
        log_handled_failure(
            _LOGGER,
            "Invalid typed YAML in Management request",
            err,
            level=logging.DEBUG,
        )
        invalid_yaml = True
    else:
        invalid_yaml = False
    if invalid_yaml:
        raise HomeAssistantError("Invalid typed YAML in Management request") from None
    if message.get("section") == "scheduled_actions":
        _require_admin(is_admin)
    action = message.get("action")
    trace_configuration = is_configuration_timing_operation(
        message.get("section"), action
    )
    trace_tool_mutation = is_tool_mutation(message.get("section"), action)
    started = perf_counter() if trace_configuration or trace_tool_mutation else None
    async with management_command_lease(hass, message):
        lease_ms = _elapsed_ms(started) if started is not None else None
        result = await _async_management_request(hass, user_id, is_admin, message)
    if (
        message.get("section") == "tools"
        and isinstance(result.get("functions"), list)
        and "revision" in result
    ):
        result["timing_upgrade_tools"] = timing_upgrade_tools(result["functions"])
    if started is not None:
        performance = result.get("_performance")
        if isinstance(performance, dict):
            try:
                performance["maintenance_lease_ms"] = lease_ms
                performance["command_total_ms"] = _elapsed_ms(started)
            except Exception:
                _PERFORMANCE_LOGGER.warning(
                    "Could not record Management command timings"
                )
    return result


def _acknowledged_management_write(
    section: str, action: str, result: dict[str, Any]
) -> bool:
    """Identify confirmed writes by the result of their specific command."""
    match section, action:
        case "configuration", "save" | "update":
            return result.get("valid") is True
        case "function_repair", "configuration_save" | "save" | "save_groups":
            return result.get("valid") is True
        case "function_repair", "save_one" | "delete_one":
            return isinstance(result.get("revision"), str)
        case "configuration", "import":
            return result.get("status") in ("created", "updated")
        case "scheduled_actions", "cancel":
            return result.get("status") == "cancelled"
        case "scheduled_actions", "cleanup":
            return result.get("status") == "cleaned" and bool(result.get("count"))
        case "settings", "update":
            return isinstance(result.get("revision"), str)
        case "request_rules", "create" | "update" | "duplicate" | "move":
            return isinstance(result.get("rule"), dict)
        case "knowledge", "create":
            return result.get("status") in ("created", "deleted_after_create")
        case "knowledge", "update":
            return result.get("status") == "updated"
        case "memories", "add" | "update" | "temporary_add" | "temporary_update":
            return result.get("status") in ("created", "updated")
        case "guest_mode", "update" | "disable":
            return isinstance(result.get("status"), dict)
        case "guest_mode", "save_policy":
            return isinstance(result.get("revision"), str)
        case _:
            return False


async def _async_management_request(
    hass: HomeAssistant,
    user_id: str,
    is_admin: bool,
    message: dict[str, Any],
) -> dict[str, Any]:
    """Validate, select one agent, route, then apply the shared result contract."""
    dispatch_started = perf_counter()
    section = message.get("section", "overview")
    action = message.get("action")
    if not isinstance(section, str) or not isinstance(action, str):
        raise HomeAssistantError("section and action must be strings")
    require_management_permission(is_admin, message)
    if section == "quiet_hours":
        return await async_quiet_hours_command(hass, is_admin, message)
    if action == "agents":
        from .management_loading_performance import async_agent_catalog

        result = await async_agent_catalog(hass, user_id, is_admin)
        if "revision" in message:
            # Always project live membership and permissions. Only the transfer
            # is conditional, and volatile measurement data is not identity.
            revision = sha256(
                json_bytes([user_id, is_admin, result["agents"]])
            ).hexdigest()
            if message["revision"] == revision:
                return {
                    "unchanged": True,
                    "catalog_revision": revision,
                    "is_admin": is_admin,
                }
            result["catalog_revision"] = revision
        return result

    entry_id, subentry_id = message.get("entry_id"), message.get("subentry_id")
    if section == "memories" and action in {
        "temporary_list",
        "temporary_add",
        "temporary_update",
        "temporary_delete",
        "temporary_clear",
    }:
        # Keep the Temporary Memory API's existing per-field validation errors.
        for key in ("entry_id", "subentry_id"):
            value = message.get(key)
            if not isinstance(value, str) or not value:
                raise HomeAssistantError(f"{key} is required")
    if not isinstance(entry_id, str) or not isinstance(subentry_id, str):
        raise HomeAssistantError("entry_id and subentry_id are required")
    resolution_started = perf_counter()
    entry, subentry = entry_and_agent(hass, entry_id, subentry_id)
    resolution_ms = _elapsed_ms(resolution_started)
    from .management_datetime import resolve_management_dates

    message = resolve_management_dates(hass, message)
    request = _ManagementRequest(
        hass, user_id, is_admin, message, entry_id, subentry_id, entry, subentry
    )
    handler = _MANAGEMENT_SECTION_HANDLERS.get(section)
    if handler is None:
        return _unknown_management_action(request)
    if is_admin and is_tool_mutation(section, action):
        _require_agent_config_revision(subentry, message.get("revision"))

    configuration_action = _configuration_action(message)
    trace_tool_mutation = is_tool_mutation(section, action)
    handler_started = (
        perf_counter()
        if configuration_action is not None or trace_tool_mutation
        else None
    )
    dispatch_ms = _elapsed_ms(dispatch_started)
    result = await handler(request)
    committed_result = result
    try:
        from .management_datetime import project_management_dates

        handler_ms = (
            _elapsed_ms(handler_started) if handler_started is not None else None
        )
        result = project_management_dates(hass, section, dict(result))
        if isinstance(result.get("config"), dict):
            # Effective defaults and capabilities depend on installation-wide data,
            # independently of the persisted assistant's configuration revision.
            result["catalog_generation"] = catalog_generation()
            result["catalog_version"] = active_catalog_version()

        if configuration_action is not None:
            decoration_started = perf_counter()
            result = decorate_configuration_result(
                hass,
                getattr(entry, "data", {}),
                result,
                action=configuration_action,
                client=getattr(entry, "runtime_data", None),
                saved_options=subentry.data,
            )
            decoration_ms = _elapsed_ms(decoration_started)
            assert handler_started is not None
            request_total_ms = _elapsed_ms(handler_started)
            performance = result.get("_performance")
            if isinstance(performance, dict):
                performance["decoration_ms"] = decoration_ms
                performance["request_total_ms"] = request_total_ms
                if is_configuration_timing_operation(section, action):
                    performance["dispatch_ms"] = dispatch_ms
                    performance["agent_resolution_ms"] = resolution_ms
                    performance["handler_ms"] = handler_ms
        elif trace_tool_mutation:
            performance = result.get("_performance")
            if isinstance(performance, dict):
                performance["dispatch_ms"] = dispatch_ms
                performance["agent_resolution_ms"] = resolution_ms
                performance["handler_ms"] = handler_ms
    except Exception:
        if not _acknowledged_management_write(
            section, action, committed_result
        ) and not (
            configuration_action in {"save", "update"}
            and committed_result.get("valid") is True
        ):
            raise
        _LOGGER.warning(
            "Saved Management mutation omitted optional response decoration (%s/%s)",
            section,
            action,
        )
        result = committed_result
    return result


def _validate_settings(
    settings: dict[str, Any], previous: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """Accept only fields in the public Settings projection."""
    unknown = settings.keys() - settings_snapshot({}).keys()
    if unknown:
        raise HomeAssistantError("Unknown settings: " + ", ".join(sorted(unknown)))
    voice = {
        key: value for key, value in settings.items() if key in VOICE_IDENTITY_FIELDS
    }
    validate_voice_identity_config(voice, previous)
    try:
        normalized = merge_agent_config(
            {}, {key: value for key, value in settings.items() if key not in voice}
        )
    except AgentConfigError as err:
        if err.field == "config":
            raise HomeAssistantError(
                str(err).replace("config: unknown fields", "Unknown settings")
            ) from err
        raise
    return {key: voice[key] if key in voice else normalized[key] for key in settings}


@ha_websocket_command(
    {
        vol.Required("type"): WS_COMMAND,
        vol.Required("action"): str,
        vol.Optional("section"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("subentry_id"): str,
        vol.Optional("scope_id"): str,
        vol.Optional("scope_kind"): vol.In(["all", "archive", "memory", "temporary"]),
        vol.Optional("target_scope_id"): str,
        vol.Optional("temporary_scope_id"): str,
        vol.Optional("continuity_key"): str,
        vol.Optional("settings"): dict,
        vol.Optional("config"): dict,
        vol.Optional("tools"): vol.Any(str, list),
        vol.Optional("tool"): dict,
        vol.Optional("index"): vol.All(int, vol.Range(min=0)),
        vol.Optional("group"): dict,
        vol.Optional("name"): str,
        vol.Optional("original_name"): str,
        vol.Optional("original_id"): str,
        vol.Optional("repair"): bool,
        vol.Optional("group_id"): vol.Any(None, str),
        vol.Optional("preview_device_id"): str,
        vol.Optional("rule_id"): str,
        vol.Optional("action_id"): str,
        vol.Optional("rule"): dict,
        vol.Optional("revision"): str,
        vol.Optional("selection"): str,
        vol.Optional("review_token"): str,
        vol.Optional("direction"): str,
        vol.Optional("pin"): str,
        vol.Optional("pin_repeat"): str,
        vol.Optional("text"): str,
        vol.Optional("defaults"): dict,
        vol.Optional("wording_groups"): list,
        vol.Optional("groups"): vol.Any(str, list),
        vol.Optional(CONF_GUEST_ALLOWED_GROUP_IDS): list,
        vol.Optional("enabled"): bool,
        vol.Optional("yaml"): str,
        vol.Optional("document"): vol.Any(str, dict),
        vol.Optional("sample_text"): str,
        vol.Optional("mode"): str,
        vol.Optional("subject"): str,
        vol.Optional("key"): str,
        vol.Optional("valid_from"): str,
        vol.Optional("expires_at"): str,
        vol.Optional("clear_fields"): [vol.In(["subject", "key", "valid_from"])],
        vol.Optional("expected_revision"): str,
        vol.Optional("memory_ids"): list,
        vol.Optional("metadata_keys"): list,
        vol.Optional("memory_id"): str,
        vol.Optional("session_id"): str,
        vol.Optional("target_rule_id"): str,
        vol.Optional("source_id"): str,
        vol.Optional("create_token"): str,
        vol.Optional("confirm_duplicate"): bool,
        vol.Optional("run_id"): str,
        vol.Optional("all_requests"): bool,
        vol.Optional("request_anchor"): vol.All(str, vol.Length(min=1)),
        vol.Optional("query"): str,
        vol.Optional("content"): str,
        vol.Optional("title"): str,
        vol.Optional("description"): str,
        vol.Optional("category"): str,
        vol.Optional("kind"): str,
        vol.Optional("start_date"): str,
        vol.Optional("end_date"): str,
        vol.Optional("local_times"): dict,
        vol.Optional("active_from"): str,
        vol.Optional("active_until"): str,
        vol.Optional("indefinite"): bool,
        vol.Optional("limit"): int,
        vol.Optional("offset"): int,
        vol.Optional("start_turn"): int,
        vol.Optional("text_offset"): int,
        vol.Optional("before_turn"): int,
        vol.Optional("before_text_offset"): int,
        vol.Optional("successful"): bool,
        vol.Optional("confirm"): bool,
        vol.Optional("confirm_references"): bool,
        vol.Optional("confirm_retention"): bool,
    }
)
@websocket_api.async_response
async def websocket_management(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    started = perf_counter()
    try:
        result = await async_management_command(
            hass, connection.user.id, connection.user.is_admin, msg
        )
    except (HomeAssistantError, RuntimeError, ValueError, OSError) as err:
        if isinstance(err, OSError) and mutation_failure(err) is None:
            raise
        connection.send_error(
            msg["id"], mutation_error_code(err), mutation_error_message(err)
        )
        return
    from .function_yaml import management_function_response

    section, action = msg.get("section", "overview"), msg.get("action", "")
    try:
        trace_request = is_configuration_timing_operation(
            section, action
        ) or is_tool_mutation(section, action)
        if trace_request:
            performance = result.get("_performance")
            if isinstance(performance, dict):
                performance["websocket_pre_send_ms"] = _elapsed_ms(started)
        send_started = perf_counter() if trace_request else None
        connection.send_result(
            msg["id"], management_function_response(result, section=section)
        )
    except Exception as err:
        if not _acknowledged_management_write(section, action, result):
            raise
        _LOGGER.warning(
            "Saved Management mutation could not send its result (%s/%s, %s)",
            section,
            action,
            type(err).__name__,
        )
        connection.send_error(
            msg["id"],
            "eoai_mutation_committed",
            "The change was saved, but the reply could not be built. Refresh to see the saved result.",
        )
        return
    # Home Assistant serializes inside send_result. Its duration cannot be
    # inserted into a payload that has already been serialized.
    if send_started is not None and _PERFORMANCE_LOGGER.isEnabledFor(logging.DEBUG):
        _PERFORMANCE_LOGGER.debug(
            "%s/%s send_result_ms=%.2f websocket_total_ms=%.2f phases=%s",
            msg.get("section"),
            msg["action"],
            _elapsed_ms(send_started),
            _elapsed_ms(started),
            performance if isinstance(performance, dict) else {},
        )


async def async_setup_management_ui(hass: HomeAssistant) -> None:
    """Register the bundled Management panel through the shared production assets."""
    setup_key = _UI_SETUP
    if hass.data.get(setup_key):
        return

    static_key = f"{setup_key}.static_paths"
    websocket_key = f"{setup_key}.websocket"
    panel_key = f"{setup_key}.panel"

    if not hass.data.get(websocket_key):
        websocket_api.async_register_command(hass, websocket_management)
        hass.data[websocket_key] = True
    async with hass.data.setdefault(f"{setup_key}.lock", asyncio.Lock()):
        if not hass.data.get(static_key):
            await async_register_frontend_assets(hass)
            hass.data[static_key] = True
        if not hass.data.get(panel_key):
            await panel_custom.async_register_panel(
                hass,
                webcomponent_name="extended-openai-management-panel",
                frontend_url_path=MANAGEMENT_PANEL_URL,
                module_url=frontend_entry_url(hass, "management"),
                sidebar_title=MANAGEMENT_PANEL_TITLE,
                sidebar_icon="mdi:robot-outline",
                require_admin=False,
            )
            hass.data[panel_key] = True
        hass.data[setup_key] = True
