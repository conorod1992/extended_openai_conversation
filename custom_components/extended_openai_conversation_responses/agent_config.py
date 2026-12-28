"""Authoritative conversation-agent configuration contract."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import math
import re
from types import MappingProxyType
from typing import Any, cast

import yaml

from homeassistant.core import HomeAssistant, async_get_hass_or_none, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import template

from .action_timing import ACTION_TIMING_OPTION, model_timing_spec, uses_action_timing
from .const import (
    API_MODE_OPTIONS,
    ARCHIVE_RETENTION_OPTIONS,
    CONF_ADVANCED_OPTIONS,
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_CAMERA_INSPECTION,
    CONF_CHAT_MODEL,
    CONF_CONTEXT_THRESHOLD,
    CONF_CONTEXT_TRUNCATE_STRATEGY,
    CONF_CONTINUE_CONVERSATION,
    CONF_CONVERSATION_CONTINUITY,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_CURRENT_DATETIME_TEMPLATE,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_EXPOSED_ENTITY_ATTRIBUTES,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOL_ERROR_RECOVERY,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
    CONF_GUEST_CONTROLLABLE_AREAS,
    CONF_GUEST_CONTROLLABLE_DOMAINS,
    CONF_GUEST_CONTROLLABLE_ENTITIES,
    CONF_GUEST_CONTROLLABLE_LABELS,
    CONF_GUEST_EXCLUDED_AREAS,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_EXCLUDED_LABELS,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_KNOWLEDGE_ENABLED,
    CONF_GUEST_KNOWLEDGE_POLICY,
    CONF_GUEST_KNOWLEDGE_SOURCE_IDS,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_READABLE_AREAS,
    CONF_GUEST_READABLE_DOMAINS,
    CONF_GUEST_READABLE_ENTITIES,
    CONF_GUEST_READABLE_LABELS,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_GUEST_SHARED_MEMORY_POLICY,
    CONF_GUEST_SHARED_MEMORY_READ,
    CONF_GUEST_SHARED_MEMORY_WRITE,
    CONF_GUEST_WEB_SEARCH,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_MAX_TOKENS,
    CONF_MEMORY_AUTO_CREATE,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_EMBEDDING_MODEL,
    CONF_MEMORY_ENABLED,
    CONF_MEMORY_MODE,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_PROMPT,
    CONF_PROVIDER_TIMEOUT,
    CONF_READ_ONLY,
    CONF_REASONING_EFFORT,
    CONF_REPEAT_LAST_RESPONSE,
    CONF_RESPONSE_VERBOSITY,
    CONF_SATELLITE_PROVIDER_TIMEOUT,
    CONF_SERVICE_TIER,
    CONF_SHARED_ARCHIVE_ENABLED,
    CONF_SHARED_MEMORY_MODE,
    CONF_SHORTCUT_CREATION,
    CONF_SHORTCUT_CREATION_IN_GUEST_MODE,
    CONF_SHORTCUT_CREATION_MODE,
    CONF_SHORTCUT_CREATORS,
    CONF_SHORTEN_TOOL_CALL_ID,
    CONF_SKILLS,
    CONF_SPEECH_PROCESSING_ENABLED,
    CONF_SPEECH_REGEX_REPLACEMENTS,
    CONF_SPEECH_SKIP_STRUCK,
    CONF_SPEECH_STRIP_MARKDOWN,
    CONF_SPEECH_STRIP_URLS,
    CONF_TEMPERATURE,
    CONF_TEMPORARY_MEMORY,
    CONF_TOP_P,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    CONF_VOICE_DEFAULT_USER_ID,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    CONF_WEB_SEARCH,
    CONF_WEB_SEARCH_CONTEXT,
    CONTEXT_TRUNCATE_STRATEGIES,
    CONTINUE_CONVERSATION_OPTIONS,
    CONVERSATION_CONTINUITY_OPTIONS,
    CONVERSATION_TIMEOUT_OPTIONS,
    DEFAULT_ADVANCED_OPTIONS,
    DEFAULT_API_MODE,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DEFAULT_CONTEXT_THRESHOLD,
    DEFAULT_CONTEXT_TRUNCATE_STRATEGY,
    DEFAULT_CONTINUE_CONVERSATION,
    DEFAULT_CONVERSATION_CONTINUITY,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    DEFAULT_CURRENT_DATETIME_ENABLED,
    DEFAULT_CURRENT_DATETIME_TEMPLATE,
    DEFAULT_EXPOSED_ENTITIES_ENABLED,
    DEFAULT_EXPOSED_ENTITIES_TEMPLATE,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_FUNCTION_TOOL_ERROR_RECOVERY,
    DEFAULT_GUEST_ENTITY_SELECTORS,
    DEFAULT_GUEST_KNOWLEDGE_ENABLED,
    DEFAULT_GUEST_MODE_ENABLED,
    DEFAULT_GUEST_SHARED_MEMORY_READ,
    DEFAULT_GUEST_SHARED_MEMORY_WRITE,
    DEFAULT_KNOWLEDGE_ENABLED,
    DEFAULT_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
    DEFAULT_MEMORY_EMBEDDING_MODEL,
    DEFAULT_MEMORY_MODE,
    DEFAULT_MEMORY_RETRIEVAL_MODE,
    DEFAULT_PERSISTED_GUEST_MODE_ENABLED,
    DEFAULT_PROMPT,
    DEFAULT_PROVIDER_TIMEOUT,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_SATELLITE_PROVIDER_TIMEOUT,
    DEFAULT_SERVICE_TIER,
    DEFAULT_SHARED_ARCHIVE_ENABLED,
    DEFAULT_SHARED_MEMORY_MODE,
    DEFAULT_SHORTEN_TOOL_CALL_ID,
    DEFAULT_SPEECH_PROCESSING_ENABLED,
    DEFAULT_SPEECH_REGEX_REPLACEMENTS,
    DEFAULT_SPEECH_SKIP_STRUCK,
    DEFAULT_SPEECH_STRIP_MARKDOWN,
    DEFAULT_SPEECH_STRIP_URLS,
    DEFAULT_TEMPERATURE,
    DEFAULT_TEMPORARY_MEMORY,
    DEFAULT_TOP_P,
    DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
    DEFAULT_USAGE_RUN_RETENTION_DAYS,
    DEFAULT_VOICE_SCOPE_POLICY,
    DEFAULT_VOICE_UNMAPPED_POLICY,
    DEFAULT_WEB_SEARCH,
    DEFAULT_WEB_SEARCH_CONTEXT,
    DOMAIN,
    FUNCTION_GROUP_LOADER_TOOL_NAME,
    FUNCTION_GROUP_LOADING_MODES,
    FUNCTION_GROUP_LOADING_ON_DEMAND,
    GUEST_ACCESS_POLICIES,
    GUEST_POLICY_VERSION,
    GUEST_SHARED_MEMORY_POLICIES,
    LEGACY_DEFAULT_PROMPTS,
    MAX_MEMORY_AUTO_RETRIEVE_LIMIT,
    MAX_PROVIDER_TIMEOUT,
    MAX_SPEECH_REGEX_PATTERN_LENGTH,
    MAX_SPEECH_REGEX_REPLACEMENT_LENGTH,
    MAX_SPEECH_REGEX_RULES,
    MEMORY_MODES,
    MEMORY_RETRIEVAL_MODES,
    MIN_PROVIDER_TIMEOUT,
    REASONING_EFFORT_OPTIONS,
    RESPONSE_VERBOSITY_OPTIONS,
    SERVICE_TIER_OPTIONS,
    SHARED_MEMORY_MODES,
    SHORTCUT_CREATION_MODES,
    SHORTCUT_CREATION_POLICIES,
    TEMPORARY_MEMORY_OPTIONS,
    USAGE_RETENTION_FIELDS,
    USAGE_RETENTION_OPTIONS,
    VOICE_IDENTITY_FIELDS,
    VOICE_POLICIES,
    VOICE_POLICY_DEVICE_MAPPING,
    VOICE_UNMAPPED_POLICIES,
    WEB_SEARCH_CONTEXT_OPTIONS,
)
from .function_execution import (
    validate_function_schema,
    validate_provider_spec,
    validate_strict_function_schema,
)
from .function_tool_policy import (
    FUNCTION_TOOL_NAME_PATTERN,
    NATIVE_FUNCTION_IMPLEMENTATIONS,
    RESERVED_FUNCTION_TOOL_NAMES,
)
from .function_yaml import dump_authored_function_configuration
from .functions import FUNCTIONS, get_function
from .functions.base import copy_runtime_function_config
from .ha_llm_tools import is_ha_tool, reference_key, validate_reference
from .helpers import get_model_config, get_reasoning_effort_options
from .local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    CONF_LOCAL_INTENT_EXCLUSIONS,
    CONF_LOCAL_INTENTS_ENABLED,
    DEFAULT_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    DEFAULT_LOCAL_INTENT_EXCLUSIONS,
    DEFAULT_LOCAL_INTENTS_ENABLED,
)
from .memory import get_memory_mode
from .scope import (
    SHARED_HOUSEHOLD_SCOPE_ID,
    UNRETAINED_SCOPE_ID,
    normalized_voice_user_id,
    valid_voice_identifier,
    valid_voice_user_id,
    voice_mapping_user_id,
)
from .skill_availability import preserves_skill_loader_availability, skill_loader_status
from .yaml_serialization import (
    InvalidSerializedUnicode,
    cacheable_authored_config,
    dump_yaml,
    load_authored_config,
    load_unicode_yaml,
    validate_yaml_structure,
)

DEFAULT_GUEST_WEB_SEARCH = False


class AgentConfigError(HomeAssistantError):
    """A validation error tied to one agent configuration field."""

    def __init__(self, field: str, message: str) -> None:
        self.field = field
        super().__init__(f"{field}: {message}")


MAX_AGENT_TITLE_LENGTH = 255


def validate_agent_title(value: Any, *, default: str | None = None) -> str:
    """Return one canonical conversation-agent title for every persistence path."""
    if value is None and default is not None:
        value = default
    if not isinstance(value, str):
        raise AgentConfigError("title", "must be a string")
    title = value.strip()
    if not title:
        raise AgentConfigError("title", "must not be empty")
    if len(title) > MAX_AGENT_TITLE_LENGTH:
        raise AgentConfigError(
            "title", f"must be at most {MAX_AGENT_TITLE_LENGTH} characters"
        )
    return title


def _tools_yaml(value: Any) -> str:
    tools = validate_function_tools(value)
    return require_persistable_function_yaml(dump_yaml(tools, sort_keys=False))


def require_persistable_function_yaml(source: str) -> str:
    """Admit new Function YAML with the same limits that runtime reads use."""
    try:
        validate_yaml_structure(source)
    except yaml.YAMLError as err:
        raise AgentConfigError(CONF_FUNCTION_TOOLS, f"invalid YAML: {err}") from err
    return source


AGENT_CONFIG_DEFAULTS = MappingProxyType(
    {
        CONF_EXPOSED_ENTITY_ATTRIBUTES: {},
        CONF_PROMPT: DEFAULT_PROMPT,
        CONF_CURRENT_DATETIME_ENABLED: DEFAULT_CURRENT_DATETIME_ENABLED,
        CONF_CURRENT_DATETIME_TEMPLATE: DEFAULT_CURRENT_DATETIME_TEMPLATE,
        CONF_EXPOSED_ENTITIES_ENABLED: DEFAULT_EXPOSED_ENTITIES_ENABLED,
        CONF_EXPOSED_ENTITIES_TEMPLATE: DEFAULT_EXPOSED_ENTITIES_TEMPLATE,
        CONF_CHAT_MODEL: DEFAULT_CHAT_MODEL,
        "azure_model": "",
        CONF_API_MODE: DEFAULT_API_MODE,
        CONF_MAX_TOKENS: DEFAULT_MAX_TOKENS,
        CONF_PROVIDER_TIMEOUT: DEFAULT_PROVIDER_TIMEOUT,
        CONF_SATELLITE_PROVIDER_TIMEOUT: DEFAULT_SATELLITE_PROVIDER_TIMEOUT,
        CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: DEFAULT_MAX_FUNCTION_CALLS_PER_CONVERSATION,
        CONF_TOP_P: DEFAULT_TOP_P,
        CONF_TEMPERATURE: DEFAULT_TEMPERATURE,
        CONF_REASONING_EFFORT: DEFAULT_REASONING_EFFORT,
        CONF_RESPONSE_VERBOSITY: "default",
        CONF_SERVICE_TIER: DEFAULT_SERVICE_TIER,
        CONF_FUNCTION_TOOLS: dump_yaml(DEFAULT_CONF_FUNCTION_TOOLS, sort_keys=False),
        CONF_FUNCTION_GROUPS: list(DEFAULT_FUNCTION_GROUPS),
        CONF_FUNCTION_TOOL_ERROR_RECOVERY: DEFAULT_FUNCTION_TOOL_ERROR_RECOVERY,
        CONF_CONTEXT_THRESHOLD: DEFAULT_CONTEXT_THRESHOLD,
        CONF_CONTEXT_TRUNCATE_STRATEGY: DEFAULT_CONTEXT_TRUNCATE_STRATEGY,
        CONF_CONTINUE_CONVERSATION: DEFAULT_CONTINUE_CONVERSATION,
        CONF_CAMERA_INSPECTION: False,
        CONF_READ_ONLY: False,
        CONF_REPEAT_LAST_RESPONSE: True,
        CONF_SHORTCUT_CREATION_MODE: "disabled",
        CONF_SHORTCUT_CREATION: "off",
        CONF_SHORTCUT_CREATORS: [],
        CONF_SHORTCUT_CREATION_IN_GUEST_MODE: False,
        CONF_CONVERSATION_CONTINUITY: DEFAULT_CONVERSATION_CONTINUITY,
        CONF_CONVERSATION_TIMEOUT_MINUTES: DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
        CONF_LOCAL_INTENTS_ENABLED: DEFAULT_LOCAL_INTENTS_ENABLED,
        CONF_LOCAL_INTENT_EXCLUSIONS: list(DEFAULT_LOCAL_INTENT_EXCLUSIONS),
        CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI: DEFAULT_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
        CONF_WEB_SEARCH: DEFAULT_WEB_SEARCH,
        CONF_WEB_SEARCH_CONTEXT: DEFAULT_WEB_SEARCH_CONTEXT,
        CONF_MEMORY_MODE: DEFAULT_MEMORY_MODE,
        CONF_TEMPORARY_MEMORY: DEFAULT_TEMPORARY_MEMORY,
        CONF_MEMORY_ENABLED: False,
        CONF_MEMORY_AUTO_CREATE: False,
        CONF_MEMORY_AUTO_RETRIEVE_LIMIT: DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
        CONF_MEMORY_RETRIEVAL_MODE: DEFAULT_MEMORY_RETRIEVAL_MODE,
        CONF_MEMORY_EMBEDDING_MODEL: DEFAULT_MEMORY_EMBEDDING_MODEL,
        CONF_KNOWLEDGE_ENABLED: DEFAULT_KNOWLEDGE_ENABLED,
        CONF_GUEST_MODE_ENABLED: DEFAULT_GUEST_MODE_ENABLED,
        CONF_GUEST_WEB_SEARCH: DEFAULT_GUEST_WEB_SEARCH,
        CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        CONF_GUEST_EXCLUDED_ENTITIES: [],
        CONF_GUEST_EXCLUDED_DOMAINS: [],
        CONF_GUEST_EXCLUDED_AREAS: [],
        CONF_GUEST_EXCLUDED_LABELS: [],
        CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS: False,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES: [],
        CONF_GUEST_CONTROL_EXCLUDED_DOMAINS: [],
        CONF_GUEST_CONTROL_EXCLUDED_AREAS: [],
        CONF_GUEST_CONTROL_EXCLUDED_LABELS: [],
        CONF_GUEST_KNOWLEDGE_POLICY: "off",
        CONF_GUEST_KNOWLEDGE_SOURCE_IDS: [],
        CONF_GUEST_FUNCTION_POLICY: "off",
        CONF_GUEST_ALLOWED_FUNCTION_NAMES: [],
        CONF_GUEST_ALLOWED_GROUP_IDS: [],
        CONF_GUEST_SHARED_MEMORY_POLICY: "off",
        CONF_GUEST_READABLE_ENTITIES: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_CONTROLLABLE_ENTITIES: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_READABLE_DOMAINS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_CONTROLLABLE_DOMAINS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_READABLE_AREAS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_CONTROLLABLE_AREAS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_READABLE_LABELS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_CONTROLLABLE_LABELS: list(DEFAULT_GUEST_ENTITY_SELECTORS),
        CONF_GUEST_SHARED_MEMORY_READ: DEFAULT_GUEST_SHARED_MEMORY_READ,
        CONF_GUEST_SHARED_MEMORY_WRITE: DEFAULT_GUEST_SHARED_MEMORY_WRITE,
        CONF_GUEST_KNOWLEDGE_ENABLED: DEFAULT_GUEST_KNOWLEDGE_ENABLED,
        CONF_ARCHIVE_ENABLED: DEFAULT_ARCHIVE_ENABLED,
        CONF_ARCHIVE_RETENTION_DAYS: DEFAULT_ARCHIVE_RETENTION_DAYS,
        CONF_ARCHIVE_MODEL_SEARCH_ENABLED: DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
        CONF_SHARED_ARCHIVE_ENABLED: DEFAULT_SHARED_ARCHIVE_ENABLED,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
        CONF_VOICE_SCOPE_POLICY: DEFAULT_VOICE_SCOPE_POLICY,
        CONF_VOICE_UNMAPPED_POLICY: DEFAULT_VOICE_UNMAPPED_POLICY,
        CONF_VOICE_DEFAULT_USER_ID: "",
        CONF_VOICE_DEVICE_MAPPINGS: {},
        CONF_SHARED_MEMORY_MODE: DEFAULT_SHARED_MEMORY_MODE,
        CONF_USAGE_REQUEST_RETENTION_DAYS: DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
        CONF_USAGE_RUN_RETENTION_DAYS: DEFAULT_USAGE_RUN_RETENTION_DAYS,
        CONF_SHORTEN_TOOL_CALL_ID: DEFAULT_SHORTEN_TOOL_CALL_ID,
        CONF_ADVANCED_OPTIONS: DEFAULT_ADVANCED_OPTIONS,
        CONF_SKILLS: [],
        CONF_SPEECH_PROCESSING_ENABLED: DEFAULT_SPEECH_PROCESSING_ENABLED,
        CONF_SPEECH_SKIP_STRUCK: DEFAULT_SPEECH_SKIP_STRUCK,
        CONF_SPEECH_STRIP_MARKDOWN: DEFAULT_SPEECH_STRIP_MARKDOWN,
        CONF_SPEECH_STRIP_URLS: DEFAULT_SPEECH_STRIP_URLS,
        CONF_SPEECH_REGEX_REPLACEMENTS: DEFAULT_SPEECH_REGEX_REPLACEMENTS,
    }
)

AGENT_CONFIG_FIELDS = frozenset(
    {*AGENT_CONFIG_DEFAULTS, CONF_REASONING_EFFORT, CONF_SERVICE_TIER}
)
# Runtime deliberately treats these absent settings as disabled. Creation
# uses AGENT_CONFIG_DEFAULTS. Persisted reads and edits use this baseline.
PERSISTED_AGENT_DEFAULT_OVERRIDES = MappingProxyType(
    {
        CONF_CURRENT_DATETIME_ENABLED: False,
        CONF_EXPOSED_ENTITIES_ENABLED: False,
        CONF_GUEST_MODE_ENABLED: DEFAULT_PERSISTED_GUEST_MODE_ENABLED,
        CONF_TEMPERATURE: None,
        CONF_TOP_P: None,
    }
)
GUEST_V2_FIELDS = frozenset(
    {
        CONF_GUEST_POLICY_VERSION,
        CONF_GUEST_WEB_SEARCH,
        CONF_GUEST_EXCLUDED_ENTITIES,
        CONF_GUEST_EXCLUDED_DOMAINS,
        CONF_GUEST_EXCLUDED_AREAS,
        CONF_GUEST_EXCLUDED_LABELS,
        CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
        CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
        CONF_GUEST_CONTROL_EXCLUDED_AREAS,
        CONF_GUEST_CONTROL_EXCLUDED_LABELS,
        CONF_GUEST_KNOWLEDGE_POLICY,
        CONF_GUEST_KNOWLEDGE_SOURCE_IDS,
        CONF_GUEST_FUNCTION_POLICY,
        CONF_GUEST_ALLOWED_FUNCTION_NAMES,
        CONF_GUEST_ALLOWED_GROUP_IDS,
        CONF_GUEST_SHARED_MEMORY_POLICY,
    }
)
GUEST_EXCLUSION_FIELDS = (
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_EXCLUDED_AREAS,
    CONF_GUEST_EXCLUDED_LABELS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
)
_LEGACY_GUEST_SELECTOR_FIELDS = (
    CONF_GUEST_READABLE_ENTITIES,
    CONF_GUEST_CONTROLLABLE_ENTITIES,
    CONF_GUEST_READABLE_DOMAINS,
    CONF_GUEST_CONTROLLABLE_DOMAINS,
    CONF_GUEST_READABLE_AREAS,
    CONF_GUEST_CONTROLLABLE_AREAS,
    CONF_GUEST_READABLE_LABELS,
    CONF_GUEST_CONTROLLABLE_LABELS,
)
_LEGACY_GUEST_BOOLEAN_FIELDS = (
    CONF_GUEST_SHARED_MEMORY_READ,
    CONF_GUEST_SHARED_MEMORY_WRITE,
    CONF_GUEST_KNOWLEDGE_ENABLED,
)


def has_current_guest_policy(data: Mapping[str, Any]) -> bool:
    """Recognize only the persisted integer v2 marker."""
    version = data.get(CONF_GUEST_POLICY_VERSION)
    return type(version) is int and version == GUEST_POLICY_VERSION


def validate_guest_policy_migration(
    current: Mapping[str, Any], updates: Mapping[str, Any]
) -> None:
    """Require a complete and explicitly versioned replacement."""
    if not has_current_guest_policy(current) and not (
        has_current_guest_policy(updates) and updates.keys() >= GUEST_V2_FIELDS
    ):
        raise AgentConfigError(
            CONF_GUEST_POLICY_VERSION,
            "submit the complete version 2 Guest policy to replace existing restrictions",
        )


def valid_guest_exclusion(field: str, value: str) -> bool:
    """Validate selector syntax without requiring a current registry match."""
    if not value or value.strip() != value:
        return False
    if field.endswith("_entities"):
        return valid_entity_id(value)
    if field.endswith("_domains"):
        return valid_entity_id(f"{value}.entity")
    return True


def guest_policy_repair_fields(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Identify damaged v2 fields that make policy enforcement deny all."""
    if not has_current_guest_policy(data):
        return ()
    damaged = []
    for field in GUEST_EXCLUSION_FIELDS:
        values = data.get(field, [])
        if not isinstance(values, list) or not all(
            isinstance(value, str) and valid_guest_exclusion(field, value)
            for value in values
        ):
            damaged.append(field)
    if not isinstance(data.get(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS, False), bool):
        damaged.append(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS)
    return tuple(damaged)


def _superseded_legacy_guest_fields(
    current: Mapping[str, Any], updates: Mapping[str, Any]
) -> set[str]:
    """Retire only inherited, malformed legacy fields on explicit replacement."""
    if not (
        not has_current_guest_policy(current)
        and has_current_guest_policy(updates)
        and updates.keys() >= GUEST_V2_FIELDS
    ):
        return set()
    damaged = {
        field
        for field in _LEGACY_GUEST_SELECTOR_FIELDS
        if field in current and not _is_list_of_nonblank_strings(current[field])
    }
    damaged.update(
        field
        for field in _LEGACY_GUEST_BOOLEAN_FIELDS
        if field in current and not isinstance(current[field], bool)
    )
    return damaged - updates.keys()


def _is_list_of_nonblank_strings(values: Any) -> bool:
    """Accept an empty list or a list of non-blank strings."""
    return isinstance(values, list) and all(
        isinstance(value, str) and value.strip() for value in values
    )


def preserve_legacy_guest_policy(
    source: dict[str, Any], normalized: dict[str, Any]
) -> dict[str, Any]:
    """Retain authored legacy fields without adopting absent v2 defaults."""
    if CONF_GUEST_POLICY_VERSION not in source:
        for key in GUEST_V2_FIELDS:
            if key in source:
                normalized[key] = deepcopy(source[key])
            else:
                normalized.pop(key, None)
    return normalized


def _reasoning_model_id(config: Mapping[str, Any], provider: str | None) -> str:
    return str(
        (config.get("azure_model") if not provider or provider == "azure" else None)
        or config.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
    )


def _agent_reasoning_model_changed(
    current: Mapping[str, Any], updates: Mapping[str, Any], provider: str | None
) -> bool:
    """Whether an edit changes the model that determines reasoning options."""
    return _reasoning_model_id(current, provider) != _reasoning_model_id(
        {**current, **updates}, provider
    )


def legacy_processing_tier_was_omitted(model: Any) -> bool:
    """Identify the GPT-4o deployments affected by the 6.8.3 tier omission."""
    return isinstance(model, str) and model in {
        "gpt-4o",
        "gpt-4o-2024-05-13",
        "gpt-4o-2024-08-06",
        "gpt-4o-2024-11-20",
        "gpt-4o-mini",
        "gpt-4o-mini-2024-07-18",
    }


def preserve_agent_model_setting_omissions(
    source: Mapping[str, Any], normalized: dict[str, Any]
) -> dict[str, Any]:
    """Retain key absence for settings that inherit the routed model's profile.

    This is an operation contract, not a list inferred from default values.
    Sampling settings deliberately remain outside this policy.
    """
    if CONF_REASONING_EFFORT not in source:
        normalized.pop(CONF_REASONING_EFFORT, None)
    if CONF_SERVICE_TIER not in source and legacy_processing_tier_was_omitted(
        normalized.get(CONF_CHAT_MODEL)
    ):
        normalized.pop(CONF_SERVICE_TIER, None)
    return normalized


def project_agent_config_fields(
    current: Mapping[str, Any],
    fields: Iterable[str],
    normalized: Mapping[str, Any],
) -> dict[str, Any]:
    """Apply owned validated fields while retaining every untouched raw value."""
    result = deepcopy(dict(current))
    for key in fields:
        if key in normalized:
            result[key] = deepcopy(normalized[key])
        else:
            result.pop(key, None)
    return result


def project_agent_config_updates(
    current: Mapping[str, Any],
    updates: Mapping[str, Any],
    normalized: Mapping[str, Any],
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    """Persist submitted edits, including reasoning reset on a model transition."""
    changed = set(updates)
    if _agent_reasoning_model_changed(current, updates, provider):
        changed.add(CONF_REASONING_EFFORT)
    persisted = project_agent_config_fields(current, changed, normalized)
    for field in _superseded_legacy_guest_fields(current, updates):
        persisted.pop(field)
    return persisted


def project_agent_config_transfer(
    source: dict[str, Any],
    normalized: dict[str, Any],
    *,
    preserve_unknown: bool = False,
) -> dict[str, Any]:
    """Project a transfer without adopting defaults for meaningful omissions.

    Takes ownership of the fresh normalized dictionary, never the raw source.
    Omissions with persisted default overrides and legacy Guest policy omissions
    retain runtime semantics. Ordinary defaults, including sampling, remain
    materialized. Recovery transfers can retain opaque fields. Versioned portable
    documents keep their strict schema.
    """
    result = preserve_agent_model_setting_omissions(
        source, preserve_legacy_guest_policy(source, normalized)
    )
    for key in PERSISTED_AGENT_DEFAULT_OVERRIDES:
        if key not in source:
            result.pop(key, None)
    if preserve_unknown:
        result.update(
            (key, deepcopy(value))
            for key, value in source.items()
            if key not in AGENT_CONFIG_FIELDS
        )
    return result


def agent_config_defaults(*, new_assistant: bool = False) -> dict[str, Any]:
    """Return an isolated copy of authoritative defaults."""
    result = deepcopy(dict(AGENT_CONFIG_DEFAULTS))
    if new_assistant:
        from .built_in_functions import execute_services_preset

        preset = execute_services_preset()
        preset["spec"]["name"] = DEFAULT_CONF_FUNCTION_TOOLS[0]["spec"]["name"]
        result[CONF_FUNCTION_TOOLS] = dump_yaml(
            [preset, *deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[1:])], sort_keys=False
        )
    return result


def _choice(value: Any, label: str | None = None) -> dict[str, Any]:
    """Return one frontend-safe configuration choice."""
    return {
        "value": value,
        "label": label or str(value).replace("_", " ").replace("-", " ").title(),
    }


def agent_config_options() -> dict[str, list[dict[str, Any]]]:
    """Return authoritative option metadata for the management frontend."""
    return {
        CONF_RESPONSE_VERBOSITY: [
            _choice(value, "Provider default" if value == "default" else None)
            for value in RESPONSE_VERBOSITY_OPTIONS
        ],
        CONF_API_MODE: [
            _choice(item["key"], str(item["label"])) for item in API_MODE_OPTIONS
        ],
        CONF_CONTINUE_CONVERSATION: [
            _choice(value) for value in CONTINUE_CONVERSATION_OPTIONS
        ],
        CONF_CONVERSATION_CONTINUITY: [
            _choice(value) for value in CONVERSATION_CONTINUITY_OPTIONS
        ],
        CONF_CONVERSATION_TIMEOUT_MINUTES: [
            _choice(
                value,
                (f"{value // 60} hour" if value == 60 else f"{value // 60} hours")
                if value >= 60
                else f"{value} minutes",
            )
            for value in CONVERSATION_TIMEOUT_OPTIONS
        ],
        CONF_WEB_SEARCH_CONTEXT: [
            _choice(value) for value in WEB_SEARCH_CONTEXT_OPTIONS
        ],
        CONF_MEMORY_MODE: [_choice(value) for value in MEMORY_MODES],
        CONF_MEMORY_RETRIEVAL_MODE: [
            _choice(value) for value in MEMORY_RETRIEVAL_MODES
        ],
        CONF_TEMPORARY_MEMORY: [_choice(value) for value in TEMPORARY_MEMORY_OPTIONS],
        CONF_ARCHIVE_RETENTION_DAYS: [
            _choice(value, f"{value} days") for value in ARCHIVE_RETENTION_OPTIONS
        ],
        CONF_VOICE_SCOPE_POLICY: [_choice(value) for value in VOICE_POLICIES],
        CONF_VOICE_UNMAPPED_POLICY: [
            _choice(value) for value in VOICE_UNMAPPED_POLICIES
        ],
        CONF_SHARED_MEMORY_MODE: [_choice(value) for value in SHARED_MEMORY_MODES],
        CONF_USAGE_REQUEST_RETENTION_DAYS: [
            _choice(value, f"{value} days" if value else "Disabled")
            for value in USAGE_RETENTION_OPTIONS
        ],
        CONF_USAGE_RUN_RETENTION_DAYS: [
            _choice(value, f"{value} days" if value else "Disabled")
            for value in USAGE_RETENTION_OPTIONS
        ],
        CONF_CONTEXT_TRUNCATE_STRATEGY: [
            _choice(item["key"], str(item["label"]))
            for item in CONTEXT_TRUNCATE_STRATEGIES
        ],
        CONF_REASONING_EFFORT: [_choice(value) for value in REASONING_EFFORT_OPTIONS],
        CONF_SERVICE_TIER: [_choice(value) for value in SERVICE_TIER_OPTIONS],
        "function_group_loading_modes": [
            _choice(value) for value in FUNCTION_GROUP_LOADING_MODES
        ],
    }


def validate_function_tools(value: Any) -> list[dict[str, Any]]:
    """Parse and validate function tools without executing them."""
    if isinstance(value, str):
        try:
            value = load_authored_config(value)
        except yaml.YAMLError as err:
            raise AgentConfigError(CONF_FUNCTION_TOOLS, f"invalid YAML: {err}") from err
    if value is None:
        return []
    if not isinstance(value, list):
        raise AgentConfigError(CONF_FUNCTION_TOOLS, "top-level value must be a list")
    result: list[dict[str, Any]] = []
    names: set[str] = set()
    ha_references: set[str] = set()
    for index, tool in enumerate(value):
        field = f"{CONF_FUNCTION_TOOLS}[{index}]"
        if not isinstance(tool, dict):
            raise AgentConfigError(field, "tool must be an object")
        if "enabled" in tool and not isinstance(tool["enabled"], bool):
            raise AgentConfigError(f"{field}.enabled", "must be a boolean")
        if "guest_allowed" in tool and not isinstance(tool["guest_allowed"], bool):
            raise AgentConfigError(f"{field}.guest_allowed", "must be a boolean")
        if "delay_catch_up" in tool and not isinstance(tool["delay_catch_up"], bool):
            raise AgentConfigError(f"{field}.delay_catch_up", "must be a boolean")
        if ACTION_TIMING_OPTION in tool and not isinstance(
            tool[ACTION_TIMING_OPTION], bool
        ):
            raise AgentConfigError(
                f"{field}.{ACTION_TIMING_OPTION}", "must be a boolean"
            )
        spec = tool.get("spec")
        function_config = tool.get("function")
        if not isinstance(spec, dict):
            raise AgentConfigError(f"{field}.spec", "must be an object")
        unknown_spec_fields = set(spec) - {
            "name",
            "description",
            "parameters",
            "strict",
        }
        if unknown_spec_fields:
            raise AgentConfigError(
                f"{field}.spec",
                "unknown fields: " + ", ".join(sorted(unknown_spec_fields)),
            )
        name = spec.get("name")
        if not isinstance(name, str) or not name:
            raise AgentConfigError(f"{field}.spec.name", "is required")
        if not FUNCTION_TOOL_NAME_PATTERN.fullmatch(name):
            raise AgentConfigError(
                f"{field}.spec.name",
                "must contain only letters, numbers, underscores, or hyphens "
                "and be at most 64 characters",
            )
        if name in RESERVED_FUNCTION_TOOL_NAMES:
            raise AgentConfigError(
                f"{field}.spec.name", f"reserved integration tool name: {name}"
            )
        if name in names:
            raise AgentConfigError(f"{field}.spec.name", f"duplicate tool name: {name}")
        names.add(name)
        if is_ha_tool(tool):
            if uses_action_timing(tool):
                raise AgentConfigError(
                    f"{field}.{ACTION_TIMING_OPTION}",
                    "requires an EOAI Function Tool, such as Execute services",
                )
            if set(tool) - {"spec", "function", "enabled"} or set(spec) != {"name"}:
                raise AgentConfigError(
                    field,
                    "HA tools store only a reference, local name and enabled state",
                )
            try:
                reference = validate_reference(function_config)
            except ValueError as err:
                raise AgentConfigError(field, str(err)) from err
            key = reference_key(reference)
            if key in ha_references:
                raise AgentConfigError(field, "HA tool reference already configured")
            ha_references.add(key)
            result.append(
                {
                    "spec": {"name": name},
                    "function": reference,
                    "enabled": tool.get("enabled", True),
                }
            )
            continue
        description = spec.get("description")
        if description is not None and not isinstance(description, str):
            raise AgentConfigError(f"{field}.spec.description", "must be a string")
        strict = spec.get("strict", False)
        if not isinstance(strict, bool):
            raise AgentConfigError(f"{field}.spec.strict", "must be a boolean")
        parameters = spec.get("parameters", {})
        if not isinstance(parameters, dict):
            raise AgentConfigError(f"{field}.spec.parameters", "must be an object")
        try:
            validate_provider_spec(spec, f"{field}.spec")
        except HomeAssistantError as err:
            message = str(err).removeprefix("Function input schema is invalid: ")
            raise AgentConfigError(f"{field}.spec", message) from err
        try:
            validate_function_schema(parameters)
            if strict:
                validate_strict_function_schema(parameters)
        except HomeAssistantError as err:
            message = str(err).removeprefix("Function input schema is invalid: ")
            raise AgentConfigError(f"{field}.spec.parameters", message) from err
        if uses_action_timing(tool):
            try:
                projected = model_timing_spec(spec)["parameters"]
                validate_function_schema(projected)
                if strict:
                    validate_strict_function_schema(projected)
            except HomeAssistantError as err:
                raise AgentConfigError(
                    f"{field}.{ACTION_TIMING_OPTION}", str(err)
                ) from err
        if not isinstance(function_config, dict):
            raise AgentConfigError(f"{field}.function", "must be an object")
        function_type = function_config.get("type")
        if not isinstance(function_type, str) or function_type not in FUNCTIONS:
            raise AgentConfigError(
                f"{field}.function.type", f"unrecognized function type: {function_type}"
            )
        try:
            from .composite_scheduling import validate_composite_scheduling

            validate_composite_scheduling(tool)
            get_function(function_type).validate_schema(deepcopy(function_config))
        except Exception as err:
            raise AgentConfigError(
                f"{field}.function.name"
                if function_type == "native"
                and (
                    not isinstance(implementation := function_config.get("name"), str)
                    or implementation not in NATIVE_FUNCTION_IMPLEMENTATIONS
                )
                else f"{field}.function",
                f"configuration is invalid for {function_type}: {err}",
            ) from err
        normalized = deepcopy(tool)
        normalized["spec"] = deepcopy(spec)
        normalized["function"] = deepcopy(function_config)
        result.append(normalized)
    return result


def function_tool_enabled(tool: dict[str, Any]) -> bool:
    """Return the single authoritative enabled state for a configured tool."""
    return tool.get("enabled", True) is True


@lru_cache(maxsize=64)
def _decoded_function_tools(raw_yaml: str) -> Any:
    """Cache pure decoding separately from HA-aware validation/hydration."""
    return load_authored_config(raw_yaml)


_last_large_function_document = lru_cache(maxsize=1)(load_authored_config)


def _decode_function_document(raw: str) -> Any:
    if cacheable_authored_config(raw):
        return _decoded_function_tools(raw)
    return _last_large_function_document(raw)


async def async_prepare_runtime_function_tools(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> None:
    """Warm persisted YAML decoding before synchronous request policy lookups."""
    raw = data.get(CONF_FUNCTION_TOOLS)
    if isinstance(raw, str) and raw:
        # Keep malformed saved YAML on the existing quarantine/error path.
        with suppress(yaml.YAMLError):
            await hass.async_add_executor_job(_decode_function_document, raw)


def parse_configured_function_tools(data: Mapping[str, Any]) -> Any:
    """Decode supported persisted representations, retaining legacy default semantics."""
    configured = data.get(CONF_FUNCTION_TOOLS)
    if not configured:
        return deepcopy(DEFAULT_CONF_FUNCTION_TOOLS)
    return (
        deepcopy(_decode_function_document(configured))
        if isinstance(configured, str)
        else deepcopy(configured)
    )


def validate_serialized_configuration_unicode(config: Any) -> None:
    """Check embedded legacy Function YAML before any quarantine fallback."""
    if not isinstance(config, Mapping):
        return
    for field in (CONF_FUNCTION_TOOLS, CONF_FUNCTION_GROUPS):
        raw = config.get(field)
        if not isinstance(raw, str) or ("\\u" not in raw and "\\U" not in raw):
            continue
        try:
            load_authored_config(raw)
        except InvalidSerializedUnicode:
            raise
        except yaml.YAMLError, ValueError:
            # Retain the usual repair path for other malformed Function YAML.
            continue


def _configured_function_tools_from_data(data: Any) -> list[dict[str, Any]]:
    """Parse fully validated production Function Tools from agent data."""
    tools = validate_function_tools(parse_configured_function_tools(data))
    from .skill_loader_contract import upgrade_skill_loader_paging

    tools = [upgrade_skill_loader_paging(tool) for tool in tools]
    for tool in tools:
        if is_ha_tool(tool):
            continue
        function_config = tool["function"]
        tool["function"] = get_function(function_config["type"]).validate_schema(
            function_config
        )
    return tools


MAX_FUNCTION_GROUPS = 50
_FUNCTION_GROUP_ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def _validate_function_groups(
    value: Any, function_tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validate compact group metadata and references to configured functions."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise AgentConfigError(CONF_FUNCTION_GROUPS, "must be a list")
    if len(value) > MAX_FUNCTION_GROUPS:
        raise AgentConfigError(
            CONF_FUNCTION_GROUPS, f"supports at most {MAX_FUNCTION_GROUPS} groups"
        )

    tool_names = {tool["spec"]["name"] for tool in function_tools}
    group_ids: set[str] = set()
    group_names: set[str] = set()
    assigned_functions: dict[str, str] = {}
    result: list[dict[str, Any]] = []
    allowed = {
        "id",
        "name",
        "description",
        "loading_mode",
        "functions",
        "guest_allowed",
        "enabled",
    }
    for index, group in enumerate(value):
        field = f"{CONF_FUNCTION_GROUPS}[{index}]"
        if not isinstance(group, dict):
            raise AgentConfigError(field, "group must be an object")
        unknown_fields = set(group) - allowed
        if unknown_fields:
            raise AgentConfigError(
                field, "unknown fields: " + ", ".join(sorted(unknown_fields))
            )
        group_id = group.get("id")
        if not isinstance(group_id, str) or not _FUNCTION_GROUP_ID.fullmatch(group_id):
            raise AgentConfigError(
                f"{field}.id",
                "must start with a lowercase letter and contain only lowercase "
                "letters, numbers, underscores, or hyphens (maximum 64 characters)",
            )
        if group_id in group_ids:
            raise AgentConfigError(f"{field}.id", f"duplicate group ID: {group_id}")
        group_ids.add(group_id)

        name = group.get("name")
        if not isinstance(name, str) or not name.strip():
            raise AgentConfigError(f"{field}.name", "is required")
        name = name.strip()
        if len(name) > 100:
            raise AgentConfigError(f"{field}.name", "must be at most 100 characters")
        normalized_name = name.casefold()
        if normalized_name in group_names:
            raise AgentConfigError(f"{field}.name", f"duplicate group name: {name}")
        group_names.add(normalized_name)

        description = group.get("description")
        if not isinstance(description, str) or not description.strip():
            raise AgentConfigError(f"{field}.description", "is required")
        description = description.strip()
        if len(description) > 500:
            raise AgentConfigError(
                f"{field}.description", "must be at most 500 characters"
            )

        loading_mode = group.get("loading_mode")
        if loading_mode not in FUNCTION_GROUP_LOADING_MODES:
            raise AgentConfigError(f"{field}.loading_mode", "unsupported value")
        enabled = group.get("enabled", True)
        if not isinstance(enabled, bool):
            raise AgentConfigError(f"{field}.enabled", "must be a boolean")
        guest_allowed = group.get("guest_allowed", False)
        if not isinstance(guest_allowed, bool):
            raise AgentConfigError(f"{field}.guest_allowed", "must be a boolean")
        functions = group.get("functions", [])
        if not isinstance(functions, list) or not all(
            isinstance(name, str) for name in functions
        ):
            raise AgentConfigError(f"{field}.functions", "must be a list of names")
        if len(functions) != len(set(functions)):
            raise AgentConfigError(f"{field}.functions", "contains duplicate names")
        for function_name in functions:
            if function_name not in tool_names:
                raise AgentConfigError(
                    f"{field}.functions", f"unknown function: {function_name}"
                )
            if function_name in assigned_functions:
                raise AgentConfigError(
                    f"{field}.functions",
                    f"function {function_name} is already assigned to group "
                    f"{assigned_functions[function_name]}",
                )
            assigned_functions[function_name] = group_id
        normalized_group = {
            "id": group_id,
            "name": name,
            "description": description,
            "loading_mode": loading_mode,
            "functions": list(functions),
            "enabled": enabled,
        }
        if guest_allowed:
            normalized_group["guest_allowed"] = True
        result.append(normalized_group)

    if (
        any(
            group["loading_mode"] == FUNCTION_GROUP_LOADING_ON_DEMAND
            for group in result
        )
        and FUNCTION_GROUP_LOADER_TOOL_NAME in tool_names
    ):
        raise AgentConfigError(
            CONF_FUNCTION_TOOLS,
            f"tool name `{FUNCTION_GROUP_LOADER_TOOL_NAME}` is reserved when an "
            "on-demand function group is configured",
        )
    return result


def validate_single_function_tool(value: Any) -> dict[str, Any]:
    """Parse and validate one function tool from a clean editor document."""
    if isinstance(value, str):
        try:
            value = load_authored_config(value)
        except yaml.YAMLError as err:
            raise AgentConfigError(CONF_FUNCTION_TOOLS, f"invalid YAML: {err}") from err
    if isinstance(value, list):
        raise AgentConfigError(
            CONF_FUNCTION_TOOLS,
            "single-tool YAML must contain an object, not a list",
        )
    return validate_function_tools([value])[0]


def function_tool_yaml(value: Any) -> str:
    """Serialize one validated function tool as readable YAML."""
    yaml, _ = function_tool_editor_payload(value)
    return yaml


def function_tool_editor_payload(value: Any) -> tuple[str, dict[str, Any]]:
    """Return authoring YAML and the same validated tool for editor hydration."""
    tool = validate_single_function_tool(value)
    return dump_yaml(tool, sort_keys=False), tool


def starter_function_tool_yaml() -> str:
    """Return the generic YAML-first editor template for a new function tool."""
    return dump_yaml(
        {
            "spec": {
                "name": "my_tool",
                "description": "Describe what this tool does.",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": ""},
        },
        sort_keys=False,
    )


def validate_speech_regex_replacements(value: Any) -> list[dict[str, str]]:
    """Validate ordered spoken-text regex replacements."""
    if not isinstance(value, list):
        raise AgentConfigError(CONF_SPEECH_REGEX_REPLACEMENTS, "must be a list")
    if len(value) > MAX_SPEECH_REGEX_RULES:
        raise AgentConfigError(
            CONF_SPEECH_REGEX_REPLACEMENTS,
            f"supports at most {MAX_SPEECH_REGEX_RULES} rules",
        )
    result = []
    for index, rule in enumerate(value):
        field = f"{CONF_SPEECH_REGEX_REPLACEMENTS}[{index}]"
        if not isinstance(rule, dict):
            raise AgentConfigError(field, "must be an object")
        unknown = set(rule) - {"pattern", "replacement"}
        if unknown:
            raise AgentConfigError(
                field, "unknown fields: " + ", ".join(sorted(unknown))
            )
        pattern = rule.get("pattern")
        replacement = rule.get("replacement")
        if not isinstance(pattern, str) or not pattern:
            raise AgentConfigError(f"{field}.pattern", "is required")
        if not isinstance(replacement, str):
            raise AgentConfigError(f"{field}.replacement", "must be a string")
        if len(pattern) > MAX_SPEECH_REGEX_PATTERN_LENGTH:
            raise AgentConfigError(f"{field}.pattern", "is too long")
        if len(replacement) > MAX_SPEECH_REGEX_REPLACEMENT_LENGTH:
            raise AgentConfigError(f"{field}.replacement", "is too long")
        try:
            compiled = re.compile(pattern)
        except (re.error, OverflowError, RecursionError) as err:
            raise AgentConfigError(
                f"{field}.pattern", f"invalid regular expression: {err}"
            ) from err
        try:
            # A negative count validates replacement references without matching.
            # Even an empty input can be expensive for a configured pattern.
            compiled.sub(replacement, "", count=-1)
        except (re.error, IndexError) as err:
            raise AgentConfigError(
                f"{field}.replacement", f"invalid replacement expression: {err}"
            ) from err
        result.append({"pattern": pattern, "replacement": replacement})
    return result


def _require_type(
    config: Mapping[str, Any], keys: tuple[str, ...], expected: type | tuple[type, ...]
) -> None:
    types = (expected,) if isinstance(expected, type) else expected
    label = " or ".join(item.__name__ for item in types)
    for key in keys:
        if key in config and (
            not isinstance(config[key], expected)
            or (int in types and bool not in types and isinstance(config[key], bool))
        ):
            raise AgentConfigError(key, f"must be a {label}")


def validate_agent_sampling_values(config: Mapping[str, Any]) -> None:
    """Validate sampling values shared by the editor and provider requests."""
    for key, maximum in ((CONF_TOP_P, 1), (CONF_TEMPERATURE, 2)):
        if (sampling := config.get(key)) is not None:
            _require_type(config, (key,), (int, float))
            if not 0 <= sampling <= maximum:
                raise AgentConfigError(key, f"must be 0 to {maximum}")


# Settings round-trip through JavaScript numbers in Management and portable JSON.
_MAX_EXACT_CONFIG_INTEGER = 2**53 - 1


def _validate_exact_config_integers(
    config: Mapping[str, Any], keys: tuple[str, ...]
) -> None:
    _require_type(config, keys, int)
    for key in keys:
        if key in config and abs(config[key]) > _MAX_EXACT_CONFIG_INTEGER:
            raise AgentConfigError(
                key, "integer is outside the exact JSON number range"
            )


def _coerce_legacy_numbers(config: dict[str, Any]) -> None:
    """Normalize numeric values stored as strings by older selector flows."""
    integer_keys = (
        CONF_CONVERSATION_TIMEOUT_MINUTES,
        CONF_MAX_TOKENS,
        CONF_PROVIDER_TIMEOUT,
        CONF_SATELLITE_PROVIDER_TIMEOUT,
        CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
        CONF_CONTEXT_THRESHOLD,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
        CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
        CONF_ARCHIVE_RETENTION_DAYS,
        CONF_USAGE_REQUEST_RETENTION_DAYS,
        CONF_USAGE_RUN_RETENTION_DAYS,
    )
    for key in integer_keys:
        value = config.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            if not re.fullmatch(r"[+-]?\d+(?:\.0+)?", stripped):
                continue
            try:
                integer = int(stripped.split(".", maxsplit=1)[0])
            except ValueError:
                # Leave the raw value for field validation or a repair projection.
                continue
        elif (
            isinstance(value, float)
            and abs(value) <= _MAX_EXACT_CONFIG_INTEGER
            and value.is_integer()
        ):
            integer = int(value)
        else:
            continue
        if key not in USAGE_RETENTION_FIELDS or integer in USAGE_RETENTION_OPTIONS:
            config[key] = integer

    for key, maximum in ((CONF_TOP_P, 1), (CONF_TEMPERATURE, 2)):
        value = config.get(key)
        if isinstance(value, str):
            try:
                exact = Decimal(value.strip())
                if not exact.is_finite() or not 0 <= exact <= maximum:
                    continue
                converted = float(exact)
                if converted != 0 or exact == 0:
                    config[key] = converted
            except InvalidOperation, OverflowError, ValueError:
                continue


def normalize_agent_numeric_values(candidate: dict[str, Any]) -> None:
    """Canonicalize numbers in an owned full or subset projection, never raw data."""
    _coerce_legacy_numbers(candidate)


def normalized_agent_integer(data: Mapping[str, Any], key: str, default: int) -> int:
    """Read one historical integer without validating unrelated settings."""
    scalar = {key: data.get(key, default)}
    normalize_agent_numeric_values(scalar)
    _validate_exact_config_integers(scalar, (key,))
    return cast(int, scalar[key])


def normalized_provider_timeout(data: Mapping[str, Any], key: str, default: int) -> int:
    """Use one range for persisted, edited and live provider time limits."""
    seconds = normalized_agent_integer(data, key, default)
    if not MIN_PROVIDER_TIMEOUT <= seconds <= MAX_PROVIDER_TIMEOUT:
        raise AgentConfigError(
            key, f"must be {MIN_PROVIDER_TIMEOUT} to {MAX_PROVIDER_TIMEOUT} seconds"
        )
    return seconds


def validate_provider_timeouts(data: Mapping[str, Any]) -> None:
    """Validate only supplied limits so AI Task can keep its own default."""
    for key in (CONF_PROVIDER_TIMEOUT, CONF_SATELLITE_PROVIDER_TIMEOUT):
        if key in data:
            normalized_provider_timeout(data, key, MIN_PROVIDER_TIMEOUT)


def normalized_context_threshold(data: Mapping[str, Any]) -> int:
    """Read the same positive history limit in every request and summary path."""
    threshold = normalized_agent_integer(
        data, CONF_CONTEXT_THRESHOLD, DEFAULT_CONTEXT_THRESHOLD
    )
    if threshold < 1:
        raise AgentConfigError(CONF_CONTEXT_THRESHOLD, "must be at least 1")
    return threshold


def validate_voice_identity_config(
    config: Mapping[str, Any], previous: Mapping[str, Any] | None = None
) -> None:
    """Validate shapes, with lexical checks on newly authored owners and sources."""
    previous = {} if previous is None else previous
    for field, policies in (
        (CONF_VOICE_SCOPE_POLICY, VOICE_POLICIES),
        (CONF_VOICE_UNMAPPED_POLICY, VOICE_UNMAPPED_POLICIES),
    ):
        _require_type(config, (field,), str)
        if (
            field in config
            and config[field] not in policies
            and not (
                field == CONF_VOICE_UNMAPPED_POLICY
                and config[field] == previous.get(field) == VOICE_POLICY_DEVICE_MAPPING
            )
        ):
            raise AgentConfigError(field, "unsupported value")

    field = CONF_VOICE_DEFAULT_USER_ID
    default_owner = config.get(field)
    if default_owner is not None and not isinstance(default_owner, str):
        raise AgentConfigError(field, "must be a user ID or empty")
    if default_owner and default_owner != previous.get(field):
        owner_id = normalized_voice_user_id(default_owner)
        if owner_id is None or not valid_voice_user_id(owner_id):
            raise AgentConfigError(field, "must be a valid Home Assistant user ID")

    field = CONF_VOICE_DEVICE_MAPPINGS
    mappings = config.get(field, {})
    if not isinstance(mappings, dict) or not all(
        isinstance(device, str) and isinstance(owner, str)
        for device, owner in mappings.items()
    ):
        raise AgentConfigError(field, "must map device IDs to scope owners")
    old_mappings = previous.get(field)
    for device, owner in mappings.items():
        if isinstance(old_mappings, Mapping) and old_mappings.get(device) == owner:
            continue
        if not valid_voice_identifier(device):
            raise AgentConfigError(
                field, "device assignments must have a valid source ID"
            )
        if owner in ("shared", SHARED_HOUSEHOLD_SCOPE_ID, UNRETAINED_SCOPE_ID):
            continue
        owner_id = voice_mapping_user_id(owner)
        if owner_id is None or not valid_voice_user_id(owner_id):
            raise AgentConfigError(field, "device assignments must have a valid owner")


def normalized_function_call_budget(
    data: Mapping[str, Any], *, allow_unlimited: bool = False
) -> int:
    """Read and validate the historical Function Tool budget."""
    key = CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION
    budget = normalized_agent_integer(
        data, key, DEFAULT_MAX_FUNCTION_CALLS_PER_CONVERSATION
    )
    if budget < 0 and not allow_unlimited:
        raise AgentConfigError(key, "must be at least 0")
    return budget


def _configuration_reasoning_context(
    config: Mapping[str, Any], provider: str | None
) -> tuple[str, str | None, list[str]]:
    """Separate a connection's provider from its optional deployment binding.

    Portable validation has no parent connection. Preserve explicit effort values
    supported by either installed provider contract until a destination is known.
    """
    provider = provider or ("azure" if config.get("azure_model") else None)
    model = _reasoning_model_id(config, provider)
    options = get_reasoning_effort_options(model, provider=provider)
    if provider is None:
        options = list(
            dict.fromkeys(
                [*options, *get_reasoning_effort_options(model, provider="azure")]
            )
        )
    return model, provider, options


def normalize_reasoning_defaults(
    config: dict[str, Any], *, explicit: bool, provider: str | None = None
) -> None:
    """Apply the same model-aware omitted-value contract to reads and saves."""
    selected_model, provider, options = _configuration_reasoning_context(
        config, provider
    )
    if not options:
        config.pop(CONF_REASONING_EFFORT, None)
    elif not explicit:
        recommended = (
            get_model_config(selected_model, provider=provider)
            .get("recommended_profile", {})
            .get("reasoning_effort")
        )
        if recommended is None:
            config.pop(CONF_REASONING_EFFORT, None)
        else:
            config[CONF_REASONING_EFFORT] = recommended


def _agent_config_value_base(
    data: Mapping[str, Any], *, apply_defaults: bool, provider: str | None = None
) -> dict[str, Any]:
    """Interpret stored scalar values before either validation or projection."""
    result = agent_config_defaults() if apply_defaults else {}
    result.update(deepcopy(data))
    if apply_defaults and CONF_SHORTCUT_CREATION_MODE not in data:
        # Legacy configurations combined permission and enablement in one field.
        from .shortcut_policy import creation_mode

        result[CONF_SHORTCUT_CREATION_MODE] = creation_mode(data)
    prompt = result.get(CONF_PROMPT)
    if isinstance(prompt, str) and prompt in LEGACY_DEFAULT_PROMPTS:
        result[CONF_PROMPT] = DEFAULT_PROMPT
    normalize_agent_numeric_values(result)
    normalize_reasoning_defaults(
        result, explicit=CONF_REASONING_EFFORT in data, provider=provider
    )
    return result


def agent_config_value_snapshot(
    data: Mapping[str, Any],
    *,
    prepared: dict[str, Any] | None = None,
    apply_defaults: bool = True,
    provider: str | None = None,
) -> dict[str, Any]:
    """Project effective values without Function schemas or template compilation.

    Strict normalization and fast Management reads share these derivations. An
    owned prepared candidate avoids copying/validating Functions a second time.
    Source presence remains authoritative for legacy aliases; display defaults
    must never decide what is persisted by a scoped writer.
    """
    result = (
        prepared
        if prepared is not None
        else _agent_config_value_base(
            data, apply_defaults=apply_defaults, provider=provider
        )
    )
    for key in (
        CONF_LOCAL_INTENT_EXCLUSIONS,
        *_LEGACY_GUEST_SELECTOR_FIELDS,
        CONF_GUEST_EXCLUDED_ENTITIES,
        CONF_GUEST_EXCLUDED_DOMAINS,
        CONF_GUEST_EXCLUDED_AREAS,
        CONF_GUEST_EXCLUDED_LABELS,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
        CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
        CONF_GUEST_CONTROL_EXCLUDED_AREAS,
        CONF_GUEST_CONTROL_EXCLUDED_LABELS,
        CONF_GUEST_ALLOWED_FUNCTION_NAMES,
        CONF_GUEST_ALLOWED_GROUP_IDS,
    ):
        values = result.get(key, [])
        if not _is_list_of_nonblank_strings(values):
            raise AgentConfigError(key, "must be a list of non-empty strings")
        result[key] = list(dict.fromkeys(value.strip() for value in values))
        if key in GUEST_EXCLUSION_FIELDS and not all(
            valid_guest_exclusion(key, value) for value in result[key]
        ):
            raise AgentConfigError(key, "contains an invalid Guest exclusion selector")

    # Source identifiers are opaque. Legacy stores and backups can already
    # contain two IDs that differ only by leading or trailing whitespace.
    source_ids = result.get(CONF_GUEST_KNOWLEDGE_SOURCE_IDS, [])
    if not isinstance(source_ids, list) or not all(
        isinstance(value, str) and value for value in source_ids
    ):
        raise AgentConfigError(
            CONF_GUEST_KNOWLEDGE_SOURCE_IDS, "must be a list of non-empty strings"
        )
    result[CONF_GUEST_KNOWLEDGE_SOURCE_IDS] = list(dict.fromkeys(source_ids))

    mode = get_memory_mode(data)
    result[CONF_MEMORY_MODE] = mode
    result[CONF_MEMORY_ENABLED] = mode != "off"
    result[CONF_MEMORY_AUTO_CREATE] = mode == "automatic"
    if apply_defaults or CONF_EXPOSED_ENTITY_ATTRIBUTES in data:
        from .exposed_attributes import _validate_preferences

        result[CONF_EXPOSED_ENTITY_ATTRIBUTES] = _validate_preferences(
            data.get(CONF_EXPOSED_ENTITY_ATTRIBUTES)
        )
    return result


def _usage_retention_values(data: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        key: data.get(key, AGENT_CONFIG_DEFAULTS[key]) for key in USAGE_RETENTION_FIELDS
    }
    normalize_agent_numeric_values(result)
    return result


def agent_retention_snapshot(data: Mapping[str, Any]) -> dict[str, Any]:
    """Project the lightweight retention view without sharing invalid raw values."""
    return deepcopy(_usage_retention_values(data))


def effective_usage_retention(data: Mapping[str, Any]) -> dict[str, int | None]:
    """Interpret saved Usage windows. Invalid values suspend expiry and recording."""
    result: dict[str, int | None] = {}
    for key, days in _usage_retention_values(data).items():
        result[key] = (
            days if type(days) is int and days in USAGE_RETENTION_OPTIONS else None
        )
    return result


def _validate_usage_retention(data: Mapping[str, Any]) -> None:
    _require_type(data, USAGE_RETENTION_FIELDS, int)
    for key in USAGE_RETENTION_FIELDS:
        if key in data and data[key] not in USAGE_RETENTION_OPTIONS:
            raise AgentConfigError(key, "unsupported value")


def shortened_usage_retention(
    current: Mapping[str, Any], target: Mapping[str, Any]
) -> dict[str, int]:
    """Return destination detail windows that can delete existing records."""
    previous = effective_usage_retention(current)
    result = {}
    for key, days in effective_usage_retention(target).items():
        old = previous[key]
        if days is not None and (old is None or days < old):
            result[key] = days
    return result


def preserve_unselected_archive_retention(
    current: Mapping[str, Any], target: dict[str, Any]
) -> dict[str, Any]:
    """Keep the destination's retention floor when replacing configuration alone."""
    retention = normalized_agent_integer(
        current, CONF_ARCHIVE_RETENTION_DAYS, DEFAULT_ARCHIVE_RETENTION_DAYS
    )
    if (
        normalized_agent_integer(
            target, CONF_ARCHIVE_RETENTION_DAYS, DEFAULT_ARCHIVE_RETENTION_DAYS
        )
        < retention
    ):
        return {**target, CONF_ARCHIVE_RETENTION_DAYS: retention}
    return target


def normalize_agent_config(
    data: dict[str, Any],
    *,
    apply_defaults: bool = True,
    reject_unknown: bool = True,
    validated_functions: tuple[list[dict[str, Any]], list[dict[str, Any]] | None]
    | None = None,
    function_tools_as_list: bool = False,
    allow_unavailable_skills: bool = False,
    allow_legacy_usage_retention: bool = False,
    previous_voice_config: Mapping[str, Any] | None = None,
    provider: str | None = None,
) -> dict[str, Any]:
    """Validate config; reuse Function results only for identical Function inputs.

    ``validated_functions`` is an internal persisted-projection result for the
    exact Function inputs in ``data``. Quarantined inputs use the validated
    effective subset. When groups is None, groups are validated here.

    ``allow_unavailable_skills`` is an internal persisted/recovery policy, not an
    edit permission. Updates use merge_agent_config's blocker-transition check.
    Legacy Usage retention can remain visible until the administrator repairs it.
    """
    if not isinstance(data, dict):
        raise AgentConfigError("config", "must be an object")
    unknown = set(data) - AGENT_CONFIG_FIELDS
    if reject_unknown and unknown:
        raise AgentConfigError(
            "config", "unknown fields: " + ", ".join(sorted(unknown))
        )
    result = _agent_config_value_base(
        data, apply_defaults=apply_defaults, provider=provider
    )
    validate_voice_identity_config(result, previous_voice_config)
    selected_model, provider, reasoning_options = _configuration_reasoning_context(
        result, provider
    )

    _require_type(
        result,
        (
            CONF_ARCHIVE_ENABLED,
            CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
            CONF_SHARED_ARCHIVE_ENABLED,
            CONF_WEB_SEARCH,
            CONF_KNOWLEDGE_ENABLED,
            CONF_SHORTEN_TOOL_CALL_ID,
            CONF_ADVANCED_OPTIONS,
            CONF_CURRENT_DATETIME_ENABLED,
            CONF_EXPOSED_ENTITIES_ENABLED,
            CONF_FUNCTION_TOOL_ERROR_RECOVERY,
            CONF_GUEST_MODE_ENABLED,
            CONF_GUEST_WEB_SEARCH,
            *_LEGACY_GUEST_BOOLEAN_FIELDS,
            CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
            CONF_SPEECH_PROCESSING_ENABLED,
            CONF_SPEECH_SKIP_STRUCK,
            CONF_SPEECH_STRIP_MARKDOWN,
            CONF_SPEECH_STRIP_URLS,
            CONF_LOCAL_INTENTS_ENABLED,
            CONF_CAMERA_INSPECTION,
            CONF_READ_ONLY,
            CONF_REPEAT_LAST_RESPONSE,
            CONF_SHORTCUT_CREATION_IN_GUEST_MODE,
            CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
        ),
        bool,
    )
    _require_type(
        result,
        (
            CONF_PROMPT,
            CONF_CURRENT_DATETIME_TEMPLATE,
            CONF_EXPOSED_ENTITIES_TEMPLATE,
            CONF_CHAT_MODEL,
            "azure_model",
            CONF_API_MODE,
            CONF_CONTEXT_TRUNCATE_STRATEGY,
            CONF_CONTINUE_CONVERSATION,
            CONF_CONVERSATION_CONTINUITY,
            CONF_MEMORY_MODE,
            CONF_MEMORY_RETRIEVAL_MODE,
            CONF_MEMORY_EMBEDDING_MODEL,
            CONF_TEMPORARY_MEMORY,
            CONF_SHARED_MEMORY_MODE,
            CONF_GUEST_KNOWLEDGE_POLICY,
            CONF_GUEST_FUNCTION_POLICY,
            CONF_GUEST_SHARED_MEMORY_POLICY,
        ),
        str,
    )
    if CONF_CHAT_MODEL in result and not result[CONF_CHAT_MODEL].strip():
        raise AgentConfigError(
            CONF_CHAT_MODEL, "must be a nonempty model or deployment name"
        )
    _validate_exact_config_integers(
        result,
        (
            CONF_MAX_TOKENS,
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
            CONF_CONTEXT_THRESHOLD,
            CONF_CONVERSATION_TIMEOUT_MINUTES,
            CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
            CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
            CONF_GUEST_POLICY_VERSION,
        ),
    )
    validate_provider_timeouts(result)
    validate_agent_sampling_values(result)

    choices: dict[str, list[Any]] = {
        CONF_RESPONSE_VERBOSITY: list(RESPONSE_VERBOSITY_OPTIONS),
        CONF_SHORTCUT_CREATION_MODE: list(SHORTCUT_CREATION_MODES),
        CONF_SHORTCUT_CREATION: list(SHORTCUT_CREATION_POLICIES),
        CONF_API_MODE: [item["key"] for item in API_MODE_OPTIONS],
        CONF_CONTINUE_CONVERSATION: CONTINUE_CONVERSATION_OPTIONS,
        CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_OPTIONS,
        CONF_WEB_SEARCH_CONTEXT: WEB_SEARCH_CONTEXT_OPTIONS,
        CONF_MEMORY_MODE: MEMORY_MODES,
        CONF_MEMORY_RETRIEVAL_MODE: MEMORY_RETRIEVAL_MODES,
        CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_OPTIONS,
        CONF_ARCHIVE_RETENTION_DAYS: ARCHIVE_RETENTION_OPTIONS,
        CONF_SHARED_MEMORY_MODE: SHARED_MEMORY_MODES,
        CONF_CONTEXT_TRUNCATE_STRATEGY: [
            item["key"] for item in CONTEXT_TRUNCATE_STRATEGIES
        ],
        CONF_REASONING_EFFORT: reasoning_options,
        CONF_SERVICE_TIER: list(
            dict.fromkeys(
                [
                    DEFAULT_SERVICE_TIER,
                    *get_model_config(selected_model, provider=provider).get(
                        "service_tier_options", []
                    ),
                ]
            )
        ),
        CONF_GUEST_KNOWLEDGE_POLICY: GUEST_ACCESS_POLICIES,
        CONF_GUEST_FUNCTION_POLICY: GUEST_ACCESS_POLICIES,
        CONF_GUEST_SHARED_MEMORY_POLICY: GUEST_SHARED_MEMORY_POLICIES,
        CONF_GUEST_POLICY_VERSION: [GUEST_POLICY_VERSION],
    }
    if CONF_SHORTCUT_CREATORS in result:
        users = result[CONF_SHORTCUT_CREATORS]
        if not isinstance(users, list) or not all(
            isinstance(user_id, str) and valid_voice_user_id(user_id)
            for user_id in users
        ):
            raise AgentConfigError(
                CONF_SHORTCUT_CREATORS, "must contain Home Assistant user IDs"
            )
        result[CONF_SHORTCUT_CREATORS] = list(dict.fromkeys(users))
    timeout = result.get(CONF_CONVERSATION_TIMEOUT_MINUTES)
    if CONF_CONVERSATION_TIMEOUT_MINUTES in result and (
        not isinstance(timeout, int)
        or isinstance(timeout, bool)
        or not 1 <= timeout <= 1440
    ):
        raise AgentConfigError(CONF_CONVERSATION_TIMEOUT_MINUTES, "unsupported value")
    if not allow_legacy_usage_retention:
        _validate_usage_retention(result)
    for key, options in choices.items():
        if key in result and result[key] not in options:
            message = (
                "unsupported archive retention"
                if key == CONF_ARCHIVE_RETENTION_DAYS
                else "unsupported value"
            )
            raise AgentConfigError(key, message)
    if result[CONF_MAX_TOKENS] < 1:
        raise AgentConfigError(CONF_MAX_TOKENS, "must be at least 1")
    if result[CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION] < 0:
        raise AgentConfigError(
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION, "must be at least 0"
        )
    if result[CONF_CONTEXT_THRESHOLD] < 1:
        raise AgentConfigError(CONF_CONTEXT_THRESHOLD, "must be at least 1")
    if not 1 <= result[CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] <= 1440:
        raise AgentConfigError(
            CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES, "must be 1 to 1440"
        )
    if (
        not 0
        <= result[CONF_MEMORY_AUTO_RETRIEVE_LIMIT]
        <= MAX_MEMORY_AUTO_RETRIEVE_LIMIT
    ):
        raise AgentConfigError(
            CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
            f"must be 0 to {MAX_MEMORY_AUTO_RETRIEVE_LIMIT}",
        )
    for key in (
        CONF_PROMPT,
        CONF_CURRENT_DATETIME_TEMPLATE,
        CONF_EXPOSED_ENTITIES_TEMPLATE,
    ):
        value = result[key]
        if not value.strip():
            continue
        try:
            # Normalization is used outside a running HA instance (including
            # backup import). Template.ensure_valid() dereferences hass.data
            # for a dynamic template, so compile with HA's filter environment
            # directly without binding an unavailable HomeAssistant object.
            template.TemplateEnvironment(None).compile(value)
        except Exception as err:
            concise = " ".join(str(err).split())[:300] or type(err).__name__
            raise AgentConfigError(key, f"invalid template: {concise}") from err
    skills = result.get(CONF_SKILLS, [])
    if not isinstance(skills, list) or not all(
        isinstance(skill, str) for skill in skills
    ):
        raise AgentConfigError(CONF_SKILLS, "must be a list of names")

    if validated_functions is None:
        configured = result.get(CONF_FUNCTION_TOOLS)
        function_tools = validate_function_tools(configured)
        function_groups = validate_function_groups(
            result.get(CONF_FUNCTION_GROUPS, []), function_tools
        )
    else:
        # The caller may only supply a result validated for these exact persisted
        # fields. Copy it so normalization never mutates the projection cache.
        function_tools, cached_groups = deepcopy(validated_functions)
        function_groups = (
            validate_function_groups(
                result.get(CONF_FUNCTION_GROUPS, []), function_tools
            )
            if cached_groups is None
            else cached_groups
        )
    result[CONF_FUNCTION_GROUPS] = function_groups
    loader_status = skill_loader_status(
        skills,
        function_tools,
        function_groups,
        max_function_calls=result[CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION],
    )
    if not loader_status.available and not allow_unavailable_skills:
        raise AgentConfigError(
            CONF_SKILLS,
            loader_status.reason or "selected Skills are not loadable",
        )
    if function_tools_as_list:
        result[CONF_FUNCTION_TOOLS] = function_tools
    elif CONF_FUNCTION_TOOLS in data and (
        validated_functions is None or not isinstance(data[CONF_FUNCTION_TOOLS], str)
    ):
        result[CONF_FUNCTION_TOOLS] = require_persistable_function_yaml(
            dump_yaml(function_tools, sort_keys=False)
        )
    result[CONF_SPEECH_REGEX_REPLACEMENTS] = validate_speech_regex_replacements(
        result.get(CONF_SPEECH_REGEX_REPLACEMENTS, [])
    )
    return agent_config_value_snapshot(
        data, prepared=result, apply_defaults=apply_defaults, provider=provider
    )


def merge_agent_config(
    current: Mapping[str, Any],
    updates: dict[str, Any],
    *,
    validated_functions: tuple[list[dict[str, Any]], list[dict[str, Any]] | None]
    | None = None,
    function_tools_as_list: bool = False,
    provider: str | None = None,
) -> dict[str, Any]:
    """Validate updates against the final merged configuration.

    This returns a normalized validation/display candidate, not a partial-save
    payload. Writers must project_agent_config_updates() (or owned fields) before
    persisting it. Creation and explicit replacement use their transfer policy.

    Callers may pass ``validated_functions`` only when its corresponding Function
    inputs in ``updates`` are unchanged from the authoritative source.
    """
    unknown = set(updates) - AGENT_CONFIG_FIELDS
    if unknown:
        raise AgentConfigError(
            "config", "unknown fields: " + ", ".join(sorted(unknown))
        )
    if CONF_GUEST_POLICY_VERSION in updates:
        validate_guest_policy_migration(current, updates)
    known = {key: value for key, value in current.items() if key in AGENT_CONFIG_FIELDS}
    for field in _superseded_legacy_guest_fields(current, updates):
        known.pop(field)
    known = {**PERSISTED_AGENT_DEFAULT_OVERRIDES, **known}
    if CONF_FUNCTION_TOOLS not in updates and validated_functions is None:
        # Untouched fields belong to an existing agent, not a new collection edit.
        # Decode before merging so legacy falsy values and YAML null stay distinct.
        known[CONF_FUNCTION_TOOLS] = parse_configured_function_tools(current) or []
    model_changed = _agent_reasoning_model_changed(current, updates, provider)
    if CONF_REASONING_EFFORT not in updates and (
        model_changed or known.get(CONF_REASONING_EFFORT) is None
    ):
        # A model change with no explicit effort should use the new model's
        # recommended profile. Retaining the prior model's effort can make a
        # perfectly valid switch to a non-reasoning model unsavable. Legacy
        # saved null inherits the runtime recommendation on unrelated edits.
        known.pop(CONF_REASONING_EFFORT, None)
    _validate_usage_retention(agent_retention_snapshot(updates))
    normalized = normalize_agent_config(
        {**known, **updates},
        validated_functions=validated_functions,
        function_tools_as_list=function_tools_as_list,
        allow_unavailable_skills=True,
        allow_legacy_usage_retention=True,
        previous_voice_config=current,
        provider=provider,
    )
    if normalized.get(CONF_SKILLS):
        # The candidate is already validated. Decode without applying persisted
        # falsy/default semantics to an explicitly empty submitted collection.
        candidate_tools = normalized[CONF_FUNCTION_TOOLS]
        if isinstance(candidate_tools, str):
            candidate_tools = _decode_function_document(candidate_tools)
        after = skill_loader_status(
            normalized[CONF_SKILLS],
            candidate_tools or [],
            normalized[CONF_FUNCTION_GROUPS],
            max_function_calls=normalized[CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION],
        )
        if not after.available:
            # A field-only recovery save may carry an authoritative, quarantined
            # projection. Compare that same usable baseline instead of strictly
            # revalidating untouched damaged siblings.
            previous_tools = (
                validated_functions[0]
                if validated_functions is not None
                else configured_function_tools_from_data(current)
            )
            previous_groups = (
                validated_functions[1]
                if validated_functions is not None
                and validated_functions[1] is not None
                else validate_function_groups(
                    current.get(CONF_FUNCTION_GROUPS, []), previous_tools
                )
            )
            before = skill_loader_status(
                current.get(CONF_SKILLS, []) or [],
                previous_tools,
                previous_groups,
                max_function_calls=normalized_function_call_budget(current),
            )
            if not preserves_skill_loader_availability(
                before,
                after,
                current.get(CONF_SKILLS, []) or [],
                normalized[CONF_SKILLS],
            ):
                raise AgentConfigError(
                    CONF_SKILLS, after.reason or "selected Skills are not loadable"
                )
    # Recommended values are for creation/model changes, not unrelated
    # edits to older/restored configurations whose omission is meaningful.
    if not model_changed:
        preserve_agent_model_setting_omissions({**current, **updates}, normalized)
    return {
        **{
            key: deepcopy(value)
            for key, value in current.items()
            if key not in AGENT_CONFIG_FIELDS
        },
        **normalized,
    }


def normalize_persisted_agent_config(
    data: dict[str, Any],
    *,
    preparsed_function_tools: bool = False,
    function_tools_as_list: bool = False,
    provider: str | None = None,
) -> dict[str, Any]:
    """Interpret an existing configuration, distinct from a newly submitted edit.

    Historical falsy persisted Functions use defaults, including a raw empty
    list. Truthy YAML that decodes to null/[] means an empty collection. Once
    decoded, never apply the persisted fallback to that decoded value again.
    """
    source = {**PERSISTED_AGENT_DEFAULT_OVERRIDES, **data}
    source[CONF_FUNCTION_TOOLS] = (
        data.get(CONF_FUNCTION_TOOLS)
        if preparsed_function_tools
        else parse_configured_function_tools(data)
    )
    if source[CONF_FUNCTION_TOOLS] is None:
        source[CONF_FUNCTION_TOOLS] = []
    # This recognized dependency problem leaves Skills inactive at runtime. Reads
    # and recovery must preserve the administrator's settings, not enable a loader.
    return normalize_agent_config(
        source,
        function_tools_as_list=function_tools_as_list,
        allow_unavailable_skills=True,
        allow_legacy_usage_retention=True,
        previous_voice_config=data,
        provider=provider,
    )


def agent_config_snapshot(
    data: dict[str, Any],
    *,
    preparsed_function_tools: bool = False,
    provider: str | None = None,
) -> dict[str, Any]:
    """Return effective display values, never a scoped persistence payload."""
    return normalize_persisted_agent_config(
        {key: value for key, value in data.items() if key in AGENT_CONFIG_FIELDS},
        preparsed_function_tools=preparsed_function_tools,
        function_tools_as_list=True,
        provider=provider,
    )


def model_capabilities(model: str, *, provider: str | None = None) -> dict[str, Any]:
    """Return model-specific fields and choices supported by the backend."""
    from .model_capabilities import frontend_capabilities
    from .model_catalog import model_metadata

    capabilities: dict[str, Any] = frontend_capabilities(
        model, metadata=model_metadata(model, provider=provider)
    )
    return capabilities


REPAIRABLE_GENERAL_CONFIGURATION_FIELDS = (
    frozenset(
        {
            CONF_CONTEXT_THRESHOLD,
            CONF_CONTEXT_TRUNCATE_STRATEGY,
            CONF_CONTINUE_CONVERSATION,
            CONF_CONVERSATION_CONTINUITY,
            CONF_CONVERSATION_TIMEOUT_MINUTES,
            CONF_CURRENT_DATETIME_ENABLED,
            CONF_CURRENT_DATETIME_TEMPLATE,
            CONF_EXPOSED_ENTITIES_ENABLED,
            CONF_EXPOSED_ENTITIES_TEMPLATE,
            CONF_PROMPT,
        }
    )
    | VOICE_IDENTITY_FIELDS
)
_RECOVERABLE_MODEL_SETTINGS = frozenset(
    {
        CONF_CHAT_MODEL,
        CONF_MAX_TOKENS,
        CONF_PROVIDER_TIMEOUT,
        CONF_SATELLITE_PROVIDER_TIMEOUT,
        CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
        CONF_TEMPERATURE,
        CONF_TOP_P,
        CONF_SERVICE_TIER,
        CONF_REASONING_EFFORT,
        CONF_SPEECH_REGEX_REPLACEMENTS,
    }
)
REPAIRABLE_CONFIGURATION_FIELDS = (
    REPAIRABLE_GENERAL_CONFIGURATION_FIELDS | _RECOVERABLE_MODEL_SETTINGS
)


def agent_config_model_repair_snapshot(
    data: dict[str, Any],
    *,
    provider: str | None = None,
    preparsed_function_tools: bool = False,
    issues: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Display damaged saved fields without certifying a save or run.

    Validate every other setting using private stand-ins, then restore
    the exact damaged values for the editor. Never cache this as validated data.
    """
    from .strict_json import replace_surrogates

    def editable_number(value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            return replace_surrogates(value)
        if isinstance(value, int) and abs(value) <= 2**53 - 1:
            return value
        if isinstance(value, float) and math.isfinite(value):
            return value
        # Keep invalid values visible without breaking WebSocket serialization.
        if isinstance(value, int) and value.bit_length() > 1024:
            return "Saved integer is outside the supported range"
        return replace_surrogates(str(value)) if isinstance(value, (int, float)) else ""

    damaged: dict[str, Any] = {}
    for key in (CONF_PROVIDER_TIMEOUT, CONF_SATELLITE_PROVIDER_TIMEOUT):
        if key in data:
            try:
                normalized_provider_timeout(data, key, MIN_PROVIDER_TIMEOUT)
            except AgentConfigError:
                damaged[key] = editable_number(data[key])
    for key, minimum in (
        (CONF_MAX_TOKENS, 1),
        (CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION, 0),
    ):
        if key not in data:
            continue
        try:
            if normalized_agent_integer(data, key, minimum) < minimum:
                raise AgentConfigError(key, f"must be at least {minimum}")
        except AgentConfigError, ValueError, OverflowError:
            damaged[key] = editable_number(data[key])
    for key in (CONF_TEMPERATURE, CONF_TOP_P):
        if key not in data:
            continue
        scalar = {key: data[key]}
        normalize_agent_numeric_values(scalar)
        try:
            validate_agent_sampling_values(scalar)
        except AgentConfigError:
            damaged[key] = editable_number(data[key])
    if CONF_SPEECH_REGEX_REPLACEMENTS in data:
        rules = data[CONF_SPEECH_REGEX_REPLACEMENTS]
        try:
            validate_speech_regex_replacements(rules)
        except AgentConfigError:
            damaged[CONF_SPEECH_REGEX_REPLACEMENTS] = [
                {
                    key: replace_surrogates(rule[key])
                    if isinstance(rule, dict) and isinstance(rule.get(key), str)
                    else ""
                    for key in ("pattern", "replacement")
                }
                for rule in (rules if isinstance(rules, list) else [None])
            ]
    model_data = data
    saved_model = data.get(CONF_CHAT_MODEL)
    if CONF_CHAT_MODEL in data and (
        not isinstance(saved_model, str) or not saved_model.strip()
    ):
        damaged[CONF_CHAT_MODEL] = editable_number(saved_model)
        model_data = {**data, CONF_CHAT_MODEL: DEFAULT_CHAT_MODEL}
    model, effective_provider, efforts = _configuration_reasoning_context(
        model_data, provider
    )
    effort = data.get(CONF_REASONING_EFFORT)
    if effort is not None and (
        not isinstance(effort, str) or (efforts and effort not in efforts)
    ):
        damaged[CONF_REASONING_EFFORT] = editable_number(effort)
    tier = data.get(CONF_SERVICE_TIER)
    if isinstance(tier, str):
        tiers = get_model_config(model, provider=effective_provider).get(
            "service_tier_options", []
        )
        if tier != DEFAULT_SERVICE_TIER and tier not in tiers:
            damaged[CONF_SERVICE_TIER] = tier
    elif tier is not None:
        damaged[CONF_SERVICE_TIER] = editable_number(tier)
    defaults = agent_config_defaults()
    source = {**data, **{key: defaults[key] for key in damaged if key in defaults}}
    if CONF_REASONING_EFFORT in damaged or source.get(CONF_REASONING_EFFORT) is None:
        source.pop(CONF_REASONING_EFFORT, None)
    if issues is not None:
        issues.update(
            {
                field: "The saved value is invalid. Replace it to repair this setting."
                for field in damaged
            }
        )
    while True:
        try:
            snapshot = agent_config_snapshot(
                source,
                preparsed_function_tools=preparsed_function_tools,
                provider=provider,
            )
            break
        except AgentConfigError as err:
            field = err.field
            if field not in REPAIRABLE_GENERAL_CONFIGURATION_FIELDS or field in damaged:
                raise
            if issues is not None:
                issues[field] = str(err).split(": ", 1)[-1]
            value = data.get(field)
            if field == CONF_VOICE_DEVICE_MAPPINGS and isinstance(value, dict):
                damaged[field] = {
                    replace_surrogates(device): replace_surrogates(owner)
                    if isinstance(owner, str)
                    else ""
                    for device, owner in value.items()
                    if isinstance(device, str)
                }
            elif field in (CONF_CONTEXT_THRESHOLD, CONF_CONVERSATION_TIMEOUT_MINUTES):
                damaged[field] = editable_number(value)
            else:
                damaged[field] = (
                    replace_surrogates(value) if isinstance(value, str) else None
                )
            source[field] = defaults[field]
    return {**snapshot, **damaged}


def _configured_tools_yaml(data: Mapping[str, Any]) -> str | None:
    """Return a deterministic cache key preserving legacy empty/default semantics."""
    configured = data.get(CONF_FUNCTION_TOOLS)
    if not configured:
        return None
    if isinstance(configured, str):
        return configured
    return dump_authored_function_configuration(configured)


def tool_validation_state() -> dict[str, Any] | None:
    """Keep templates and derived validation results with their owning Core."""
    hass = async_get_hass_or_none()
    if hass is None:
        # A worker may have a private validation context or none at all. Never
        # let either its templates or its failures determine live tool health.
        return None
    return cast(dict[str, Any], hass.data.setdefault(f"{DOMAIN}.tool_validation", {}))


def tool_validation_cache[**P, T](
    validate: Callable[P, T], maxsize: int
) -> Callable[P, T]:
    """Reuse a bounded validator only on its owner's event loop."""
    state = tool_validation_state()
    if state is None:
        return validate
    key = f"{validate.__module__}.{validate.__qualname__}.{maxsize}"
    if key not in state:
        state[key] = lru_cache(maxsize=maxsize)(validate)
    return cast(Callable[P, T], state[key])


def _validate_configured_tools(raw_yaml: str | None) -> tuple[dict[str, Any], ...]:
    """Parse and validate one distinct persisted Function Tool revision once."""
    data: dict[str, Any] = {}
    if raw_yaml is not None:
        data[CONF_FUNCTION_TOOLS] = raw_yaml
    return tuple(_configured_function_tools_from_data(data))


def _configured_tools_cache(
    *,
    large: bool = False,
) -> Callable[[str | None], tuple[dict[str, Any], ...]]:
    return tool_validation_cache(_validate_configured_tools, 1 if large else 64)


def _validated_tools_for_data(data: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    raw = _configured_tools_yaml(data)
    cache = _configured_tools_cache(large=not cacheable_authored_config(raw))
    return cache(raw)


def configured_function_tool_metadata_from_data(
    data: Mapping[str, Any],
) -> dict[str, int]:
    """Return immutable-style metadata without copying hydrated runtime configs."""
    tools = _validated_tools_for_data(data)
    return {
        "usable_count": len(tools),
        "enabled_count": sum(function_tool_enabled(tool) for tool in tools),
        "total_count": len(tools),
    }


def configured_function_tools_from_data(
    data: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Return isolated tools from the validated configuration-revision cache."""
    # Callers historically received fresh mutable dictionaries. Keep that contract
    # while moving the much more expensive YAML/schema validation behind the cache.
    # Runtime Function configs require a container copy that keeps HA-bound Template
    # objects hydrated; their normal deepcopy is intentionally the persistence form.
    return cast(
        list[dict[str, Any]],
        copy_runtime_function_config(list(_validated_tools_for_data(data))),
    )


def _groups_cache_key(value: Any) -> str:
    return dump_yaml(value, sort_keys=True)


@lru_cache(maxsize=128)
def _cached_function_groups(
    groups_yaml: str,
    tool_names: tuple[str, ...],
) -> tuple[dict[str, Any], ...]:
    try:
        groups = load_unicode_yaml(groups_yaml)
    except yaml.YAMLError as err:
        raise AgentConfigError(CONF_FUNCTION_GROUPS, f"invalid YAML: {err}") from err
    synthetic_tools = [{"spec": {"name": name}} for name in tool_names]
    return tuple(_validate_function_groups(groups, synthetic_tools))


def validate_function_groups(
    value: Any, function_tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validate each distinct group/tool-name configuration only once."""
    try:
        tool_names = tuple(
            str(tool["spec"]["name"])
            for tool in function_tools
            if isinstance(tool, dict)
            and isinstance(tool.get("spec"), dict)
            and isinstance(tool["spec"].get("name"), str)
        )
        groups_yaml = _groups_cache_key(value)
    except Exception:
        # Preserve the existing validation/error path for malformed unexpected data.
        return _validate_function_groups(value, function_tools)
    if len(tool_names) <= 256 and cacheable_authored_config(groups_yaml):
        return deepcopy(list(_cached_function_groups(groups_yaml, tool_names)))
    return list(_cached_function_groups.__wrapped__(groups_yaml, tool_names))
