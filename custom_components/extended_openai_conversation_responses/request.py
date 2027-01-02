"""Pure production request assembly helpers shared with management previews."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .capabilities import resolve_effective_capabilities
from .const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_MODE_ENABLED,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MAX_TOKENS,
    CONF_MEMORY_ENABLED,
    CONF_REASONING_EFFORT,
    CONF_RESPONSE_VERBOSITY,
    CONF_SERVICE_TIER,
    CONF_SKILLS,
    CONF_TEMPERATURE,
    CONF_TEMPORARY_MEMORY,
    CONF_TOP_P,
    CONF_WEB_SEARCH,
    CONF_WEB_SEARCH_CONTEXT,
    DEFAULT_API_MODE,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    DEFAULT_CHAT_MODEL,
    DEFAULT_MAX_TOKENS,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_SERVICE_TIER,
    DEFAULT_TEMPERATURE,
    DEFAULT_TEMPORARY_MEMORY,
    DEFAULT_TOP_P,
    DEFAULT_WEB_SEARCH,
    DEFAULT_WEB_SEARCH_CONTEXT,
    RESPONSE_VERBOSITY_OPTIONS,
    TEMPORARY_MEMORY_OFF,
)
from .conversation_archive import archive_tools
from .conversation_lifecycle import conversation_lifecycle_active
from .function_tool_policy import (
    CONTINUE_CONVERSATION_TOOL_NAME,
    runtime_function_tool_name,
)
from .guest_mode import (
    GUEST_MODE_RESTRICT_TOOL_NAME,
    GuestCapabilityPolicy,
    guest_mode_restrict_tool,
)
from .ha_llm_tools import ToolSnapshot, is_ha_tool
from .helpers import (
    DEFAULT_OPENAI_SETUP_MODEL,
    api_provider_from_data,
    inherits_direct_openai_model,
    is_native_openai_connection,
    uses_compatible_replies,
)
from .knowledge import KNOWLEDGE_TOOL_NAMES, knowledge_tools
from .memory import MEMORY_TOOL_NAMES, memory_tools
from .model_capabilities import (
    APIPathError,
    ModelCapabilityError,
    OutputTokenLimitError,
    capability_allowed,
    get_model_capabilities,
    model_capability_snapshot,
    normalize_output_token_limit,
    parameter_is_allowed,
    reasoning_effort_context,
    recommended_reasoning_effort,
    sampling_value_is_configured,
    select_api_path,
    service_tiers_for_api,
    validate_reasoning_effort,
)
from .model_payload import count_model_function_tools, prepare_model_function_tools
from .read_only import read_only_enabled, read_only_tool
from .scheduled_action_tools import scheduled_action_tools
from .schema_references import local_pointer_parts, resolve_pointer
from .temporary_memory import TEMPORARY_MEMORY_TOOL_NAMES, temporary_memory_tools

_LOGGER = logging.getLogger(__name__)
_LEGACY_TOKEN_MIGRATION_LOGGED: set[str] = set()
# OpenAI models predating all-turn reasoning default to current-turn context.
# Keep this selection exact so a new model or compatible endpoint stays conservative.
_CURRENT_TURN_REASONING_MODELS = frozenset(
    {
        "gpt-5",
        "gpt-5-mini",
        "gpt-5-nano",
        "gpt-5-pro",
        "gpt-5.1",
        "gpt-5.2",
        "gpt-5.2-pro",
        "gpt-5.4",
        "gpt-5.4-mini",
        "gpt-5.4-nano",
        "gpt-5.4-pro",
        "gpt-5.5",
        "gpt-5.5-pro",
        "o3",
        "o3-pro",
        "o3-pro-2025-06-10",
    }
)

CONTINUE_CONVERSATION_TOOL = {
    "spec": {
        "name": CONTINUE_CONVERSATION_TOOL_NAME,
        "description": (
            "Return the final spoken answer and whether to listen for an immediate reply."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {
                "response": {
                    "type": "string",
                    "description": "Complete spoken answer.",
                },
                "continue_conversation": {
                    "type": "boolean",
                    "description": "Expect an immediate reply.",
                },
            },
            "required": ["response", "continue_conversation"],
            "additionalProperties": False,
        },
    }
}

START_FRESH_CONVERSATION_TOOL_NAME = runtime_function_tool_name(
    "conversation_lifecycle", "start_fresh"
)


CHAT_COMPLETIONS_TOOL_LIMIT = 128


def has_chat_completions_tool_limit(
    entry_data: Mapping[str, Any], *, client: Any = None
) -> bool:
    """Identify endpoints whose Chat Completions requests have a known cap."""
    return api_provider_from_data(entry_data) == "azure" or is_native_openai_connection(
        entry_data, client=client, allow_query=True
    )


def validate_provider_tool_count(count: int, limit: int | None) -> None:
    """Enforce the same provider constraint before saves and live dispatch."""
    if limit is not None and count > limit:
        raise HomeAssistantError(f"Provider request exceeds the {limit}-tool limit")


def request_function_tools(
    function_tools: list[dict[str, Any]], *, conditional_continue: bool
) -> list[dict[str, Any]]:
    """Add the finalizer at the shared provider boundary, after feature assembly."""
    if conditional_continue and any(
        tool["spec"]["name"] == CONTINUE_CONVERSATION_TOOL_NAME
        for tool in function_tools
    ):
        raise HomeAssistantError(
            f"Function tool name `{CONTINUE_CONVERSATION_TOOL_NAME}` is "
            "reserved for Conditional continue conversation mode"
        )
    return [
        *function_tools,
        *([CONTINUE_CONVERSATION_TOOL] if conditional_continue else []),
    ]


START_FRESH_CONVERSATION_TOOL = {
    "spec": {
        "name": START_FRESH_CONVERSATION_TOOL_NAME,
        "description": (
            "Start a fresh Assist conversation after this response when the user "
            "explicitly asks to start over or reset the current discussion. This "
            "clears only current conversation context and conversation-scoped "
            "routing/tool state. It does not delete persistent memory, temporary "
            "memory, Knowledge Library sources, or archived history."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
    "function": {
        "type": "conversation_lifecycle",
        "operation": "start_fresh",
    },
}


@dataclass(frozen=True, slots=True)
class ProviderRequestSnapshot:
    """Provider-controlled request pieces assembled before a live call."""

    api_mode: str
    api_kwargs: dict[str, Any]
    provider_tools: tuple[dict[str, Any], ...]
    structured_outputs: bool = False
    reasoning_items_supported: bool = False
    reasoning_current_turn_only: bool = False
    tool_limit: int | None = None
    model_capabilities: Mapping[str, Any] | None = field(
        default=None, repr=False, compare=False
    )


def canonical_json(value: Any) -> str:
    """Serialize structured preview content deterministically and compactly."""
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _has_optional_or_open_properties(schema: Any) -> bool:
    """Inspect reachable schema positions, following bounded local pointers.

    Responses' default normalization also changes optional nested properties.
    Do not interpret annotation/default data as schema or rewrite nullability.
    """
    pending = [schema]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        if len(seen) >= 512:
            return True  # Unproved scope keeps the conservative opt-out.
        seen.add(id(node))
        if node is not schema and any(
            isinstance(node.get(key), str) for key in ("$id", "id")
        ):
            return True  # Embedded resource resolution is deliberately unsupported.
        if "$dynamicRef" in node or "$recursiveRef" in node:
            return True
        if "$ref" in node:
            try:
                parts = local_pointer_parts(node["$ref"])
                if len(parts) > 32:
                    return True
                target = resolve_pointer(schema, parts)
                if not isinstance(target, (dict, bool)):
                    return True
                pending.append(target)
            except KeyError, IndexError, TypeError, ValueError:
                return True
        properties = node.get("properties")
        types = node.get("type")
        is_object = types == "object" or (isinstance(types, list) and "object" in types)
        additional = node.get("additionalProperties")
        if (
            additional is True
            or isinstance(additional, dict)
            or node.get("patternProperties")
            or (
                (is_object or isinstance(properties, dict))
                and "additionalProperties" not in node
            )
        ):
            return True
        if isinstance(properties, dict):
            required = node.get("required", [])
            if isinstance(required, list) and properties.keys() - {
                item for item in required if isinstance(item, str)
            }:
                return True
        for key in (
            "properties",
            "patternProperties",
            "dependentSchemas",
            "dependencies",
        ):
            children = node.get(key)
            if isinstance(children, dict):
                pending.extend(children.values())
        for key in (
            "items",
            "prefixItems",
            "additionalItems",
            "contains",
            "additionalProperties",
            "unevaluatedProperties",
            "unevaluatedItems",
            "propertyNames",
            "not",
            "if",
            "then",
            "else",
            "allOf",
            "anyOf",
            "oneOf",
            "contentSchema",
        ):
            child = node.get(key)
            pending.extend(child if isinstance(child, list) else [child])
    return False


def format_function_tools(
    function_tools: list[dict[str, Any]], api_mode: str
) -> list[dict[str, Any]]:
    """Format compact model-facing definitions exactly as the API expects."""
    model_tools = prepare_model_function_tools(function_tools)
    formatted = []
    for tool in model_tools:
        spec = tool["spec"]
        function = tool.get("function")
        # Responses may silently normalize omitted-strict schemas into required,
        # nullable fields. Our optional tool arguments must remain truly optional.
        # Apply this only at the Responses boundary, preserving explicit policy
        # and the original local/persisted schemas on every provider.
        if (
            api_mode == API_MODE_RESPONSES
            and "strict" not in spec
            and (
                _has_optional_or_open_properties(spec.get("parameters"))
                or (
                    isinstance(function, dict)
                    and function.get("type")
                    in {
                        "memory",
                        "temporary_memory",
                        "knowledge",
                        "archive",
                        "guest_mode",
                    }
                )
            )
        ):
            spec = {**spec, "strict": False}
        formatted.append(
            {"type": "function", **spec}
            if api_mode == API_MODE_RESPONSES
            else {"type": "function", "function": spec}
        )
    return formatted


class BasicProviderSettingError(HomeAssistantError):
    """A provider request needs a correction to its Basic settings."""


def web_search_enabled(options: Mapping[str, Any]) -> bool:
    """Keep API routing, testing and Web Search admission in agreement."""
    return not read_only_enabled(options) and bool(
        options.get(CONF_WEB_SEARCH, DEFAULT_WEB_SEARCH)
    )


def build_web_search_tool(
    options: Mapping[str, Any],
    api_mode: str,
    entry_data: Mapping[str, Any],
    capabilities: Mapping[str, Any] | None = None,
    *,
    client: Any = None,
) -> dict[str, Any] | None:
    """Build the native OpenAI Responses Web Search tool when enabled."""
    if not web_search_enabled(options):
        return None
    if api_mode != API_MODE_RESPONSES:
        raise BasicProviderSettingError(
            "Web Search requires the Responses API. Select Responses API mode or "
            "use a model for which Auto resolves to Responses."
        ) from ModelCapabilityError(setting="web_search")
    if not is_native_openai_connection(entry_data, client=client):
        raise BasicProviderSettingError(
            "Web Search is available only with the direct OpenAI Responses API; "
            "Azure and custom base URLs are not supported."
        ) from ModelCapabilityError(setting="web_search")
    model_capabilities = capabilities or get_model_capabilities(
        str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL))
    )
    effort = (
        options.get(CONF_REASONING_EFFORT)
        or model_capabilities["recommended_profile"]["reasoning_effort"]
    )
    model = str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL))
    with model_capability_snapshot(model, model_capabilities):
        allowed = capability_allowed(model, "web_search", api_mode, effort=effort)
    if not allowed:
        raise HomeAssistantError(
            f"{model} does not support Responses Web Search"
            f"{reasoning_effort_context(effort)}. Disable Web Search or choose a compatible model."
        ) from ModelCapabilityError(setting="web_search")
    return {
        "type": "web_search",
        "search_context_size": options.get(
            CONF_WEB_SEARCH_CONTEXT, DEFAULT_WEB_SEARCH_CONTEXT
        ),
    }


def function_call_budget_available(options: Mapping[str, Any]) -> bool:
    """Share the ordinary Function/Group-loader exposure rule with runtime."""
    from .agent_config import normalized_function_call_budget

    return normalized_function_call_budget(options, allow_unlimited=True) != 0


def ha_tool_discovery_references(
    tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    options: Mapping[str, Any],
) -> list[dict[str, str]]:
    """Select enabled HA references, including members of enabled on-demand groups."""
    from .agent_config import function_tool_enabled

    if read_only_enabled(options):
        return []
    disabled_members = {
        name
        for group in groups
        if group.get("enabled", True) is not True
        for name in group["functions"]
    }
    references = [
        tool["function"]
        for tool in tools
        if is_ha_tool(tool)
        and function_tool_enabled(tool)
        and tool["spec"]["name"] not in disabled_members
    ]
    return references if references and function_call_budget_available(options) else []


def conversation_tools_required(
    options: Mapping[str, Any], *, skip_function_tools: bool = False
) -> bool:
    """Bound saved Conversation validation to the tools its fresh requests expose."""
    from .const import CONF_CONTINUE_CONVERSATION, CONTINUE_CONVERSATION_CONDITIONAL

    # A nonzero budget exposes the lifecycle Function and ordinary/Group tools.
    # Conditional continuation independently requires its finalizer at zero.
    return (
        not skip_function_tools and function_call_budget_available(options)
    ) or options.get(CONF_CONTINUE_CONVERSATION) == CONTINUE_CONVERSATION_CONDITIONAL


def _configured_tools_required(options: Mapping[str, Any]) -> bool:
    """Conservatively identify requests that can expose integration/provider tools."""
    configured = options.get(CONF_FUNCTION_TOOLS)
    if isinstance(configured, str):
        if configured.strip() not in {"", "[]", "null", "~"}:
            return True
    elif configured:
        return True
    if options.get(CONF_FUNCTION_GROUPS):
        return True
    return options.get(CONF_GUEST_MODE_ENABLED) is True or any(
        bool(options.get(key))
        for key in (
            CONF_MEMORY_ENABLED,
            CONF_KNOWLEDGE_ENABLED,
            CONF_ARCHIVE_ENABLED,
        )
    )


def _sampling_value(
    options: Mapping[str, Any],
    model: str,
    parameter: str,
    effort: str | None,
) -> Any | None:
    """Return a valid explicitly configured sampling value, else omit it."""
    if parameter == CONF_TEMPERATURE:
        legacy_default = DEFAULT_TEMPERATURE
    else:
        legacy_default = DEFAULT_TOP_P
    value = options.get(parameter)
    if not sampling_value_is_configured(parameter, value, legacy_default):
        return None
    if parameter_is_allowed(model, parameter, effort):
        from .agent_config import validate_agent_sampling_values

        # Saved settings can predate validation. Check only values that would
        # reach the provider, preserving null/unsupported-parameter omission.
        validate_agent_sampling_values({parameter: value})
        return value
    _LOGGER.debug(
        "Omitting stale parameter=%s for model=%s because the "
        "active capability catalogue marks it invalid or undocumented",
        parameter,
        model,
    )
    return None


def capability_model_identity(
    options: Mapping[str, Any], entry_data: Mapping[str, Any]
) -> str:
    """Resolve model metadata independently of an Azure deployment name."""
    model = str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL))
    if api_provider_from_data(entry_data) == "azure":
        return str(options.get("azure_model") or model)
    return model


def request_model_capabilities(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    model_capabilities: Mapping[str, Any] | None = None,
    *,
    client: Any = None,
) -> Mapping[str, Any]:
    """Resolve provider-aware capabilities independently of request purpose."""
    capabilities = (
        model_capabilities
        if model_capabilities is not None
        else get_model_capabilities(
            capability_model_identity(options, entry_data),
            provider=api_provider_from_data(entry_data),
        )
    )
    if (
        capabilities.get("status") == "unknown"
        and api_provider_from_data(entry_data) != "azure"
        and not is_native_openai_connection(entry_data, client=client)
    ):
        # Unknown third-party Chat Completions models use the broadly
        # supported field; exact catalog entries retain their own mapping.
        capabilities = {
            **capabilities,
            "output_tokens": {
                **capabilities["output_tokens"],
                "chat_completions": "max_tokens",
                "legacy_max_tokens": "chat_completions_only",
            },
        }
    if uses_compatible_replies(entry_data, client=client):
        capabilities = {**capabilities, "streaming": False}
    return capabilities


def auxiliary_output_token_limit(
    model: str,
    api_mode: str,
    limit: int | str | None,
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    client: Any = None,
    model_capabilities: Mapping[str, Any] | None = None,
) -> tuple[str, int]:
    """Select a small auxiliary request's token field using live provider rules."""
    capabilities = (
        model_capabilities
        if model_capabilities is not None
        else request_model_capabilities(
            {**options, CONF_CHAT_MODEL: model}, entry_data, client=client
        )
    )
    with model_capability_snapshot(model, capabilities):
        try:
            result = normalize_output_token_limit(model, api_mode, limit)
        except ModelCapabilityError as err:
            raise HomeAssistantError(str(err)) from err
    if result is None:
        raise HomeAssistantError("Output token limit is required")
    return result


def query_image_request_settings(
    model: str,
    api_mode: str,
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
) -> dict[str, Any]:
    """Choose image-analysis defaults without overriding explicit token limits."""
    capabilities = request_model_capabilities(
        {**options, CONF_CHAT_MODEL: model}, entry_data
    )
    with model_capability_snapshot(model, capabilities):
        reasoning = capabilities["reasoning"]
        effort = recommended_reasoning_effort(model) if reasoning["supported"] else None
        # Some models/providers use reasoning tokens without exposing effort,
        # and an effort may be supported on only one API path.
        if effort not in reasoning["by_api"][api_mode]["efforts"]:
            effort = None
        reasons = capabilities.get("uses_reasoning_tokens", reasoning["supported"])
        limit = (
            options.get("max_tokens")
            if "max_tokens" in options
            else min(
                8192 if reasons else 300, capabilities["limits"]["max_output_tokens"]
            )
        )
        field, value = auxiliary_output_token_limit(
            model, api_mode, limit, options, entry_data
        )
    settings: dict[str, Any] = {field: value}
    if effort is not None:
        if api_mode == API_MODE_RESPONSES:
            settings["reasoning"] = {"effort": effort}
        else:
            settings["reasoning_effort"] = effort
    return settings


def context_summary_request_settings(
    model: str,
    api_mode: str,
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    retry: bool = False,
    model_capabilities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Bound auxiliary output deliberately, including the model's hidden reasoning."""
    capabilities = (
        model_capabilities
        if model_capabilities is not None
        else request_model_capabilities({**options, CONF_CHAT_MODEL: model}, entry_data)
    )
    with model_capability_snapshot(model, capabilities):
        effort = None
        if capabilities["reasoning"]["supported"]:
            raw_effort = options.get(CONF_REASONING_EFFORT)
            if raw_effort is None:
                raw_effort = recommended_reasoning_effort(model)
            effort = validate_reasoning_effort(model, raw_effort, api_mode)
        # The visible summary is prompted to stay short. Reasoning shares the
        # output allowance, so a reasoning request needs substantially more room.
        reasons = capabilities.get(
            "uses_reasoning_tokens", capabilities["reasoning"]["supported"]
        )
        limit = 8192 if reasons and effort != "none" else 512
        limit = min(
            limit * (2 if retry else 1), capabilities["limits"]["max_output_tokens"]
        )
        field, value = auxiliary_output_token_limit(
            model, api_mode, limit, options, entry_data, model_capabilities=capabilities
        )
    kwargs: dict[str, Any] = {field: value}
    if effort is not None:
        if api_mode == API_MODE_RESPONSES:
            kwargs["reasoning"] = {"effort": effort}
        else:
            kwargs["reasoning_effort"] = effort
    return kwargs


def build_provider_request_snapshot(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    tools_required: bool | None = None,
    model_capabilities: Mapping[str, Any] | None = None,
    responses_required: bool = False,
    client: Any = None,
    allow_response_verbosity: bool = True,
) -> ProviderRequestSnapshot:
    """Build validated/normalized settings used by the live OpenAI request."""
    from .agent_config import (
        legacy_processing_tier_was_omitted,
        normalize_agent_numeric_values,
        normalized_agent_integer,
        validate_provider_timeouts,
    )

    # Decode legacy scalar representations without materializing defaults or
    # changing the authoritative mapping. In particular, sampling must reach
    # the provider as numbers while omitted/unsupported settings stay omitted.
    options = dict(options)
    normalize_agent_numeric_values(options)
    validate_provider_timeouts(options)
    model = str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL))
    if not model.strip():
        raise BasicProviderSettingError("A model or deployment name is required")
    provider = api_provider_from_data(entry_data)
    if options.get("azure_model") and provider != "azure":
        raise BasicProviderSettingError(
            "Azure underlying model is only supported with Azure; clear the setting for this provider."
        )
    needs_tools = (
        _configured_tools_required(options)
        if tools_required is None
        else tools_required
    )
    configured_api = str(options.get(CONF_API_MODE, DEFAULT_API_MODE))
    if responses_required and configured_api == API_MODE_AUTO:
        configured_api = API_MODE_RESPONSES
    try:
        capabilities = request_model_capabilities(
            options, entry_data, model_capabilities, client=client
        )
        with model_capability_snapshot(model, capabilities):
            effort: str | None = None
            if capabilities["reasoning"]["supported"]:
                raw_effort = options.get(CONF_REASONING_EFFORT)
                if raw_effort is None:
                    raw_effort = recommended_reasoning_effort(model)
                effort = validate_reasoning_effort(
                    model, str(raw_effort) if raw_effort is not None else None
                )
            else:
                stale_effort = options.get(CONF_REASONING_EFFORT)
                if stale_effort not in {None, DEFAULT_REASONING_EFFORT}:
                    _LOGGER.debug(
                        "Ignoring stale reasoning_effort for non-reasoning model=%s",
                        model,
                    )
            api_mode = select_api_path(
                model,
                configured_api,
                needs_tools,
                effort,
                web_search_enabled(options),
            )
            api_kwargs: dict[str, Any] = {
                "model": model,
                "stream": capabilities["streaming"],
            }

            max_tokens = options.get(CONF_MAX_TOKENS, DEFAULT_MAX_TOKENS)
            if max_tokens not in (None, ""):
                max_tokens = normalized_agent_integer(
                    options, CONF_MAX_TOKENS, DEFAULT_MAX_TOKENS
                )
            normalized_limit = normalize_output_token_limit(model, api_mode, max_tokens)
            if normalized_limit is not None:
                field, value = normalized_limit
                api_kwargs[field] = value
                if (
                    CONF_MAX_TOKENS in options
                    and model not in _LEGACY_TOKEN_MIGRATION_LOGGED
                ):
                    _LOGGER.debug(
                        "Normalizing persisted output token limit for %s to API-specific %s",
                        model,
                        field,
                    )
                    _LEGACY_TOKEN_MIGRATION_LOGGED.add(model)

            if api_mode == API_MODE_RESPONSES:
                api_kwargs["store"] = False
                verbosity = options.get(CONF_RESPONSE_VERBOSITY)
                if (
                    allow_response_verbosity
                    and verbosity in RESPONSE_VERBOSITY_OPTIONS[1:]
                    and capabilities.get("supports_response_verbosity") is True
                    and is_native_openai_connection(entry_data, client=client)
                ):
                    api_kwargs["text"] = {"verbosity": verbosity}
            elif capabilities["streaming"]:
                api_kwargs["stream_options"] = {"include_usage": True}

            if effort is not None:
                if api_mode == API_MODE_RESPONSES:
                    api_kwargs["reasoning"] = {"effort": effort}
                else:
                    api_kwargs["reasoning_effort"] = effort

            if api_mode == API_MODE_RESPONSES and capabilities.get(
                "uses_reasoning_tokens", capabilities["reasoning"]["supported"]
            ):
                api_kwargs["include"] = ["reasoning.encrypted_content"]

            temperature = _sampling_value(options, model, CONF_TEMPERATURE, effort)
            if temperature is not None:
                api_kwargs[CONF_TEMPERATURE] = temperature
            top_p = _sampling_value(options, model, CONF_TOP_P, effort)
            if top_p is not None:
                api_kwargs[CONF_TOP_P] = top_p

            service_tier = options.get(CONF_SERVICE_TIER, DEFAULT_SERVICE_TIER)
            tiers = service_tiers_for_api(
                model,
                api_mode,
                capabilities,
                direct_openai=is_native_openai_connection(
                    entry_data, client=client, allow_query=True
                ),
            )
            if service_tier != DEFAULT_SERVICE_TIER and service_tier not in tiers:
                if (
                    service_tier == "ultrafast"
                    and api_mode == API_MODE_CHAT_COMPLETIONS
                ):
                    raise ModelCapabilityError(
                        f"{model} requires Responses for the Ultrafast processing tier. "
                        "Select a supported model or choose another tier.",
                        setting="service_tier",
                    )
                raise ModelCapabilityError(
                    f"{model} does not support processing tier {service_tier!r}.",
                    setting="service_tier",
                )
            if service_tier in tiers and (
                CONF_SERVICE_TIER in options
                or not legacy_processing_tier_was_omitted(model)
            ):
                api_kwargs["service_tier"] = service_tier
    except (APIPathError, OutputTokenLimitError) as err:
        raise BasicProviderSettingError(str(err)) from err
    except ModelCapabilityError as err:
        raise HomeAssistantError(str(err)) from err

    provider_tool = build_web_search_tool(
        options, api_mode, entry_data, capabilities, client=client
    )
    reasoning_items_supported = bool(
        capabilities.get(
            "uses_reasoning_tokens", capabilities["reasoning"]["supported"]
        )
    )
    # A validated catalogue snapshot can explicitly inherit a supported
    # model's contract. Similar-looking but unregistered IDs must stay unknown.
    reasoning_context_model = (
        capabilities.get("alias_of")
        if capabilities.get("kind") == "snapshot" and capabilities.get("alias_of")
        else capabilities.get("id", model)
    )
    return ProviderRequestSnapshot(
        api_mode,
        api_kwargs,
        (provider_tool,) if provider_tool is not None else (),
        capabilities["structured_outputs"],
        tool_limit=(
            CHAT_COMPLETIONS_TOOL_LIMIT
            if api_mode == API_MODE_CHAT_COMPLETIONS
            and has_chat_completions_tool_limit(entry_data, client=client)
            else None
        ),
        reasoning_items_supported=reasoning_items_supported,
        reasoning_current_turn_only=(
            api_mode == API_MODE_RESPONSES
            and capabilities.get("status", "unknown") != "unknown"
            and reasoning_items_supported
            and reasoning_context_model in _CURRENT_TURN_REASONING_MODELS
            and is_native_openai_connection(entry_data, client=client)
        ),
        model_capabilities=capabilities,
    )


def assemble_integration_function_tools(
    options: Mapping[str, Any],
    configured_names: set[str],
    *,
    memory_scope_available: bool,
    temporary_scope_available: bool,
    knowledge_available: bool,
    archive_available: bool = True,
    archive_session_available: bool = True,
    guest_policy: GuestCapabilityPolicy | None = None,
    lifecycle_active: bool | None = None,
    scheduled_action_owner_available: bool = False,
) -> list[dict[str, Any]]:
    """Assemble non-configured tools from the same feature/scope decisions."""
    result: list[dict[str, Any]] = []
    guest_policy = guest_policy or GuestCapabilityPolicy.unrestricted()
    capabilities = resolve_effective_capabilities(
        options,
        memory_scope_available=memory_scope_available,
        scheduled_action_owner_available=scheduled_action_owner_available,
        guest_policy=guest_policy,
    )
    if START_FRESH_CONVERSATION_TOOL_NAME in configured_names:
        raise HomeAssistantError(
            "Reserved conversation lifecycle tool name configured: "
            f"{START_FRESH_CONVERSATION_TOOL_NAME}"
        )
    if (
        conversation_lifecycle_active()
        if lifecycle_active is None
        else lifecycle_active
    ):
        result.append(START_FRESH_CONVERSATION_TOOL)
    if capabilities.scheduled_actions:
        result.extend(scheduled_action_tools())
    if capabilities.persistent_memory:
        conflicts = configured_names & MEMORY_TOOL_NAMES
        if conflicts:
            raise HomeAssistantError(
                "Reserved persistent-memory tool name configured: "
                + ", ".join(sorted(conflicts))
            )
        configured_memory_tools = memory_tools()
        if guest_policy.guest_active:
            readable = guest_policy.shared_memory_read
            writable = guest_policy.shared_memory_write
            configured_memory_tools = [
                tool
                for tool in configured_memory_tools
                if (
                    tool["spec"]["name"] in {"memory_search", "memory_list"}
                    and readable
                )
                or (
                    tool["spec"]["name"]
                    in {
                        "memory_add",
                        "memory_upsert",
                        "memory_update",
                        "memory_delete",
                    }
                    and writable
                )
            ]
        result.extend(configured_memory_tools)
    if temporary_scope_available and guest_policy.temporary_memory:
        conflicts = configured_names & TEMPORARY_MEMORY_TOOL_NAMES
        if conflicts:
            raise HomeAssistantError(
                "Reserved temporary-memory tool name configured: "
                + ", ".join(sorted(conflicts))
            )
        result.extend(temporary_memory_tools())
    if (
        archive_available
        and options.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        and guest_policy.archive_access
    ):
        search_available = options.get(
            CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
            DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
        )
        result.extend(
            tool
            for tool in archive_tools()
            if (
                search_available
                if tool["function"]["operation"] in {"search", "get"}
                else archive_session_available
            )
        )
    if knowledge_available and guest_policy.knowledge_access:
        conflicts = configured_names & KNOWLEDGE_TOOL_NAMES
        if conflicts:
            raise HomeAssistantError(
                "Reserved Knowledge Library tool name configured: "
                + ", ".join(sorted(conflicts))
            )
        result.extend(knowledge_tools())
    if options.get(CONF_GUEST_MODE_ENABLED) is True:
        if GUEST_MODE_RESTRICT_TOOL_NAME in configured_names:
            raise HomeAssistantError(
                f"Reserved Guest Mode tool name configured: {GUEST_MODE_RESTRICT_TOOL_NAME}"
            )
        result.append(guest_mode_restrict_tool())
    if read_only_enabled(options):
        return [tool for tool in result if read_only_tool(tool)]
    return result


async def async_capacity_ha_snapshot(
    hass: HomeAssistant,
    config: Mapping[str, Any],
    user_id: str | None,
) -> ToolSnapshot | None:
    """Resolve eligible HA definitions when a management edit can hit a cap."""
    import yaml

    from .agent_config import parse_configured_function_tools
    from .ha_llm_tools import async_discover, preview_context
    from .management_function_quarantine import (
        inspect_function_groups,
        inspect_function_tools,
    )

    if config.get("api_mode") == API_MODE_RESPONSES:
        return None
    try:
        configured = parse_configured_function_tools(config)
    except yaml.YAMLError:
        # Unreadable definitions have no discoverable HA references.
        return None
    if not isinstance(configured, list) or not any(
        isinstance(tool, Mapping) and is_ha_tool(tool) for tool in configured
    ):
        return None
    tools = inspect_function_tools(config)
    groups = inspect_function_groups(config.get(CONF_FUNCTION_GROUPS, []), tools)
    references = ha_tool_discovery_references(tools, groups, config)
    if not references:
        return None

    discovered = await async_discover(
        hass,
        preview_context(hass, user_id),
        references,
    )
    return discovered.with_delayed_action_preference(config)


def validate_runtime_readiness(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    model_capabilities: Mapping[str, Any] | None = None,
    client: Any = None,
    ha_snapshot: ToolSnapshot | None = None,
    previous_model_capabilities: Mapping[str, Any] | None = None,
    reserve_ha_tools: bool = False,
    skip_function_tools: bool = False,
    responses_required: bool = False,
    validated_catalogue: tuple[list[dict[str, Any]], list[dict[str, Any]]]
    | None = None,
) -> ProviderRequestSnapshot:
    """Validate the initial Conversation catalogue for supported request scopes.

    Reserve enabled built-ins for a request with an eligible owner and data.
    Dynamically available HA tools are counted when a catalogue is supplied.
    When imposing a new cap across callers, reserve slots for eligible configured
    HA references since no one discovery context represents every caller.
    Loaded groups and later availability changes still need live validation.
    Existing damaged definitions use the established repair projection.
    """
    from .agent_config import (
        configured_function_tools_from_data,
        validate_function_groups,
    )
    from .const import CONF_CONTINUE_CONVERSATION, CONTINUE_CONVERSATION_CONDITIONAL
    from .function_configuration_repair import function_configuration_repair_state
    from .function_groups import (
        FunctionToolAdmission,
        ToolRuntimeAvailability,
        assemble_function_tools,
    )
    from .skill_availability import (
        effective_skill_loader_status,
        is_canonical_skill_loader,
    )
    from .skills import SkillManager

    tools_required = conversation_tools_required(
        options, skip_function_tools=skip_function_tools
    )
    snapshot = build_provider_request_snapshot(
        options,
        entry_data,
        tools_required=tools_required,
        responses_required=responses_required,
        model_capabilities=model_capabilities,
        client=client,
    )
    # Routes without a known tool limit need no catalogue traversal here.
    if snapshot.tool_limit is None:
        return snapshot
    if validated_catalogue is not None:
        configured, groups = validated_catalogue
    else:
        state = function_configuration_repair_state(dict(options))
        configured = (
            state.valid if state else configured_function_tools_from_data(options)
        )
        groups = (
            state.groups
            if state
            else validate_function_groups(
                options.get(CONF_FUNCTION_GROUPS, []), configured
            )
        )
    budget_available = not skip_function_tools and function_call_budget_available(
        options
    )
    reserve_configured_ha_tools = reserve_ha_tools
    if ha_snapshot is not None:
        configured = ha_snapshot.with_delayed_action_preference(options).project(
            configured
        )
    elif (
        previous_model_capabilities is not None
        and budget_available
        and any(is_ha_tool(tool) for tool in configured)
    ):
        try:
            previous = build_provider_request_snapshot(
                options,
                entry_data,
                tools_required=tools_required,
                model_capabilities=previous_model_capabilities,
                client=client,
                responses_required=responses_required,
            )
        except HomeAssistantError:
            pass
        else:
            if previous.tool_limit is None:
                reserve_configured_ha_tools = True
    if reserve_configured_ha_tools:
        configured = [
            {**tool, "ha_available": True} if is_ha_tool(tool) else tool
            for tool in configured
        ]

    selected_skills = options.get(CONF_SKILLS, []) or []
    manager = SkillManager.get_loaded_instance() if selected_skills else None
    skill_available = (
        manager is not None
        and effective_skill_loader_status(
            selected_skills,
            (skill.name for skill in manager.get_all_skills()),
            configured,
            groups,
            function_tools_supported=budget_available,
            group_loader_supported=budget_available,
        ).available
    )

    def guaranteed(tool: dict[str, Any]) -> bool:
        if read_only_enabled(options) and not read_only_tool(tool):
            return False
        if is_ha_tool(tool):
            return (
                ha_snapshot is not None or reserve_configured_ha_tools
            ) and tool.get("ha_available") is True
        return not is_canonical_skill_loader(tool) or skill_available

    assembly = assemble_function_tools(
        configured,
        groups,
        set(),
        runtime=ToolRuntimeAvailability(
            function_tools_supported=budget_available,
            group_loader_supported=budget_available,
            tool_available=guaranteed,
        ),
    )
    tools = list(assembly.tools)
    if budget_available:
        tools.extend(
            assemble_integration_function_tools(
                options,
                {tool["spec"]["name"] for tool in configured},
                memory_scope_available=True,
                temporary_scope_available=(
                    options.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
                    != TEMPORARY_MEMORY_OFF
                ),
                knowledge_available=bool(options.get(CONF_KNOWLEDGE_ENABLED)),
                lifecycle_active=True,
                scheduled_action_owner_available=True,
            )
        )
    conditional_continue = (
        options.get(CONF_CONTINUE_CONVERSATION) == CONTINUE_CONVERSATION_CONDITIONAL
    )
    tools = FunctionToolAdmission(
        max_tools=snapshot.tool_limit,
        extra_tool_count=int(conditional_continue) + len(snapshot.provider_tools),
    ).admit(tools)
    tools = request_function_tools(tools, conditional_continue=conditional_continue)
    validate_provider_tool_count(
        count_model_function_tools(tools) + len(snapshot.provider_tools),
        snapshot.tool_limit,
    )
    return snapshot


def select_inherited_openai_replacement(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    subentry_type: str,
) -> str | None:
    """Find a current model that can serve the assistant's saved request settings."""
    mode = options.get(CONF_API_MODE, DEFAULT_API_MODE)
    # GPT-5.2 supports Chat function tools at reasoning efforts other than none.
    models = (
        (DEFAULT_OPENAI_SETUP_MODEL, "gpt-5.2")
        if mode == API_MODE_CHAT_COMPLETIONS
        else (DEFAULT_OPENAI_SETUP_MODEL,)
    )
    for model in models:
        candidate = {**options, CONF_CHAT_MODEL: model}
        snapshots: tuple[ProviderRequestSnapshot, ...]
        try:
            if subentry_type == "conversation":
                snapshots = (
                    validate_runtime_readiness(
                        candidate, entry_data, reserve_ha_tools=True
                    ),
                )
            else:
                # AI Task callers can supply tools and a structure on any call.
                snapshots = tuple(
                    build_provider_request_snapshot(
                        candidate, entry_data, tools_required=tools
                    )
                    for tools in (False, True)
                )
        except HomeAssistantError:
            continue
        if all(
            (snapshot.model_capabilities or {}).get("status") == "current"
            and (mode == API_MODE_AUTO or snapshot.api_mode == mode)
            and (subentry_type == "conversation" or snapshot.structured_outputs)
            for snapshot in snapshots
        ):
            return model
    return None


def _inherited_model_settings_notice(subentry_type: str) -> str:
    destination = (
        "Assistant → Model & provider"
        if subentry_type == "conversation"
        else "the AI Task's Reconfigure flow in Settings → Devices & services"
    )
    return (
        f"This assistant still inherits {DEFAULT_CHAT_MODEL}. The supported upgrade "
        "models could not preserve its saved request settings. "
        f"Select a current model that supports those settings in {destination}."
    )


def inherited_openai_model_notice(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    subentry_type: str,
    *,
    client: Any = None,
) -> str | None:
    """Explain a base-setting conflict without loading persisted Request Rules."""
    if not inherits_direct_openai_model(options, entry_data, client=client):
        return None
    if select_inherited_openai_replacement(options, entry_data, subentry_type):
        return None
    return _inherited_model_settings_notice(subentry_type)
