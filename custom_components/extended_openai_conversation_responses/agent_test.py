"""Safe, minimal conversation-agent configuration test."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import nullcontext, suppress
from dataclasses import asdict, dataclass
import time
from typing import Any, Literal, cast

from openai import OpenAIError

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import (
    AgentConfigError,
    configured_function_tools_from_data,
    normalized_function_call_budget,
    parse_configured_function_tools,
    validate_function_groups,
)
from .assistant_response import responses_answer_text
from .const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_FUNCTION_GROUPS,
    CONF_REASONING_EFFORT,
    CONF_SKILLS,
    CONF_WEB_SEARCH,
    DEFAULT_API_MODE,
    DEFAULT_CHAT_MODEL,
    DEFAULT_FUNCTION_GROUPS,
)
from .context_usage_hardening import RequestTokenMeasurements, _capture_provider_usage
from .debug import DebugProviderAttempt
from .function_groups import safe_function_groups
from .functions import get_function
from .guest_mode import (
    async_get_guest_mode,
    get_loaded_guest_mode,
    resolve_guest_policy,
)
from .ha_llm_tools import is_ha_tool, validate_reference
from .helpers import (
    api_provider_from_data,
    get_api_mode,
    get_exposed_entities,
    is_native_openai_connection,
)
from .memory import async_get_memory, memory_enabled
from .model_capabilities import (
    OutputTokenLimitError,
    capability_allowed,
    model_capability_snapshot,
    recommended_reasoning_effort,
    validate_reasoning_effort,
)
from .model_lifecycle import async_inherited_openai_model_notice
from .provider_content import answer_text
from .provider_credentials import require_provider_restore_complete
from .provider_errors import (
    classify_config_provider_error,
    clear_provider_authentication_rejection,
    current_authentication_rejection,
    ensure_successful_responses_result,
    normalize_provider_transport,
    provider_authentication_snapshot,
    provider_user_message,
    raise_for_provider_error,
    request_reauthentication,
)
from .provider_output_budget import (
    ProviderOutputBudget,
    provider_array,
    provider_record,
)
from .provider_setup import setup_observation
from .read_only import read_only_enabled
from .request import (
    async_capacity_ha_snapshot,
    auxiliary_output_token_limit,
    build_provider_request_snapshot,
    conversation_tools_required,
    request_model_capabilities,
    validate_runtime_readiness,
    web_search_enabled,
)
from .request_rules import REQUEST_RULES_UNAVAILABLE, async_get_request_rules
from .skill_availability import skill_loader_status
from .skills import SkillManager
from .usage import async_get_usage


@dataclass(slots=True)
class TestCheck:
    """One human-readable agent test check."""

    name: str
    status: str
    message: str
    recovery_setting: (
        Literal[
            "azure_model",
            "max_tokens",
            "provider_timeout",
            "satellite_provider_timeout",
        ]
        | None
    ) = None


@dataclass(slots=True)
class AgentTestResult:
    """Structured overall test result."""

    status: str
    checks: list[TestCheck]
    authentication_rejected: bool = False

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-safe response for flows and WebSocket clients."""
        return {
            "status": self.status,
            "checks": [
                {
                    key: value
                    for key, value in asdict(check).items()
                    if value is not None
                }
                for check in self.checks
            ],
            "authentication_rejected": self.authentication_rejected,
        }

    def as_text(self) -> str:
        """Return a concise result suitable for a native Home Assistant form."""
        return "\n".join(
            [f"Overall: {self.status}"]
            + [
                f"{check.name}: {check.status} — {check.message}"
                for check in self.checks
            ]
        )


def _check(name: str, status: str, message: str) -> TestCheck:
    return TestCheck(name=name, status=status, message=message)


def _overall(checks: list[TestCheck]) -> str:
    if any(check.status == "Failed" for check in checks):
        return "Failed"
    if any(check.status == "Warning" for check in checks):
        return "Warning"
    return "Passed"


def _validate_function_schema(subentry: ConfigSubentry) -> int:
    """Validate configured tool schemas without executing any tool."""
    tools = parse_configured_function_tools(subentry.data)
    for tool in tools or []:
        if not isinstance(tool, dict) or not isinstance(tool.get("function"), dict):
            raise ValueError("Each function tool must contain a function mapping")
        function_config = cast(dict[str, Any], tool["function"])
        if is_ha_tool(tool):
            validate_reference(function_config)
            continue
        get_function(function_config["type"]).validate_schema(function_config)
    return len(tools or [])


async def async_test_agent(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    saved_function_options: Mapping[str, Any] | None = None,
) -> AgentTestResult:
    """Test one agent with local checks and at most one minimal live request."""
    checks: list[TestCheck] = []
    authentication_rejected = False
    try:
        require_provider_restore_complete(hass, getattr(entry, "entry_id", ""))
    except HomeAssistantError as err:
        return AgentTestResult("Failed", [_check("Authentication", "Failed", str(err))])
    client = getattr(entry, "runtime_data", None)
    if client is None:
        checks.append(_check("Authentication", "Failed", "API client is unavailable"))
        return AgentTestResult(_overall(checks), checks)
    authentication = getattr(client, "_eoai_authentication_snapshot", None)
    if not isinstance(authentication, tuple):
        authentication = provider_authentication_snapshot(entry)
    checks.append(_check("Authentication", "Passed", "API client is available"))
    if observation := setup_observation(entry.data, subentry.data):
        checks.append(
            _check(
                "Setup history",
                "Passed",
                f"At setup this model passed {observation}. Live checks follow. "
                "A simulated exchange does not enable tools.",
            )
        )

    if CONF_CHAT_MODEL not in subentry.data:
        notice = await async_inherited_openai_model_notice(
            hass, entry, subentry, client=client
        )
        if notice is not None:
            checks.append(_check("Inherited model", "Warning", notice))

    model = subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
    configured_mode = subentry.data.get(CONF_API_MODE, DEFAULT_API_MODE)
    mode_valid = isinstance(configured_mode, str) and configured_mode in {
        API_MODE_AUTO,
        API_MODE_CHAT_COMPLETIONS,
        API_MODE_RESPONSES,
    }
    if not mode_valid:
        checks.append(
            _check(
                "API mode",
                "Failed",
                f"Unsupported mode: {configured_mode}"
                if isinstance(configured_mode, str)
                else "Unsupported saved API mode",
            )
        )
    usage_provider = api_provider_from_data(entry.data)
    if subentry.data.get("azure_model") and usage_provider != "azure":
        checks.append(
            TestCheck(
                "Configuration",
                "Failed",
                "Azure underlying model is only supported with Azure; clear the setting for this provider.",
                recovery_setting="azure_model",
            )
        )
        return AgentTestResult(_overall(checks), checks)
    is_conversation = (
        getattr(subentry, "subentry_type", "conversation") == "conversation"
    )
    read_only = read_only_enabled(subentry.data)
    if read_only:
        checks.append(
            _check(
                "Read-only assistant",
                "Passed",
                "Actions and external tools are blocked for requests that reach this assistant. "
                "Home Assistant can act first.",
            )
        )
    selected_skills = subentry.data.get(CONF_SKILLS)
    skills_valid = selected_skills is None or (
        isinstance(selected_skills, (list, tuple))
        and all(isinstance(skill, str) for skill in selected_skills)
    )
    function_tools_required = False
    budget = None
    try:
        budget = normalized_function_call_budget(subentry.data, allow_unlimited=True)
        function_tools_required = is_conversation and conversation_tools_required(
            subentry.data
        )
    except HomeAssistantError as err:
        checks.append(_check("Function call budget", "Failed", str(err)))
    configured_effort = subentry.data.get(CONF_REASONING_EFFORT)
    effort_valid = configured_effort is None or isinstance(configured_effort, str)
    if not effort_valid:
        checks.append(
            _check(
                "Saved request settings", "Failed", "Reasoning effort must be a string"
            )
        )
    can_validate_route = mode_valid and budget is not None and effort_valid
    try:
        if can_validate_route:
            build_provider_request_snapshot(
                subentry.data,
                entry.data,
                tools_required=function_tools_required,
                client=client,
            )
    except (HomeAssistantError, TypeError, ValueError) as err:
        checks.append(
            TestCheck(
                "Saved request settings",
                "Failed",
                str(err),
                recovery_setting="max_tokens"
                if isinstance(err.__cause__, OutputTokenLimitError)
                else "provider_timeout"
                if isinstance(err, AgentConfigError) and err.field == "provider_timeout"
                else "satellite_provider_timeout"
                if isinstance(err, AgentConfigError)
                and err.field == "satellite_provider_timeout"
                else None,
            )
        )
    else:
        if can_validate_route:
            checks.append(
                _check(
                    "Saved request settings",
                    "Passed",
                    "Valid for the configured provider",
                )
            )
    metadata: Mapping[str, Any] = {}
    api_mode = None
    web_search = web_search_enabled(subentry.data)
    try:
        if can_validate_route:
            metadata = request_model_capabilities(
                subentry.data, entry.data, client=client
            )
            with model_capability_snapshot(model, metadata):
                effort = (
                    (configured_effort or recommended_reasoning_effort(model))
                    if metadata["reasoning"]["supported"]
                    else None
                )
                api_mode = get_api_mode(
                    configured_mode,
                    model,
                    function_tools_required,
                    effort,
                    web_search,
                )
    except (HomeAssistantError, TypeError, ValueError) as err:
        checks.append(
            _check(
                "Web Search" if web_search else "API mode",
                "Failed",
                str(err),
            )
        )
    if api_mode is not None:
        checks.append(_check("API mode", "Passed", api_mode.replace("_", " ").title()))
    usage_model = str(model)
    usage_api_mode = str(api_mode)

    function_configuration_error: Exception | None = None
    try:
        function_count = _validate_function_schema(subentry)
        # The implementation check alone does not validate legacy JSON input
        # schemas. Keep complete configured-tool validation inside diagnostics.
        configured_tools = configured_function_tools_from_data(subentry.data)
    except Exception as err:
        configured_tools = []
        function_configuration_error = err
        checks.append(_check("Configuration", "Failed", str(err)))
    else:
        checks.append(
            _check("Configuration", "Passed", f"{function_count} tool schemas valid")
        )
    groups: list[dict[str, Any]] = []
    group_error = None
    if is_conversation and function_configuration_error is None:
        try:
            groups = (
                safe_function_groups(saved_function_options, configured_tools)
                if saved_function_options is not None
                else validate_function_groups(
                    subentry.data.get(CONF_FUNCTION_GROUPS, DEFAULT_FUNCTION_GROUPS),
                    configured_tools,
                )
            )
        except Exception as err:
            group_error = err
            checks.append(_check("Function Groups", "Failed", str(err)))
        else:
            if api_mode is not None and skills_valid:
                try:
                    validate_runtime_readiness(
                        subentry.data,
                        entry.data,
                        client=client,
                        ha_snapshot=(
                            await async_capacity_ha_snapshot(hass, subentry.data, None)
                            if any(is_ha_tool(tool) for tool in configured_tools)
                            else None
                        ),
                        validated_catalogue=(configured_tools, groups),
                    )
                except (HomeAssistantError, TypeError, ValueError) as err:
                    checks.append(
                        _check("Function Tool availability", "Failed", str(err))
                    )
    if is_conversation:
        try:
            rules = await async_get_request_rules(
                hass, entry.entry_id, subentry.subentry_id
            )
            if not rules.routing_available:
                raise HomeAssistantError(REQUEST_RULES_UNAVAILABLE)
        except Exception:
            checks.append(_check("Request Rules", "Failed", REQUEST_RULES_UNAVAILABLE))
        else:
            checks.append(_check("Request Rules", "Passed", "Routing is available"))
    try:
        guest_mode = get_loaded_guest_mode(hass, entry.entry_id, subentry.subentry_id)
        if guest_mode is None or not getattr(
            guest_mode, "authoritative_available", True
        ):
            guest_mode = await async_get_guest_mode(
                hass, entry.entry_id, subentry.subentry_id
            )
        guest_status = guest_mode.status()
        guest_policy = resolve_guest_policy(
            hass,
            saved_function_options
            if saved_function_options is not None
            else subentry.data,
            guest_mode,
            configured_tools,
        )
        policy = guest_policy.as_diagnostics()
        guest_message = str(guest_status["state"]).replace("_", " ").title()
        if guest_policy.guest_active:
            guest_message += (
                f"; {policy['readable_entity_count'] or 0} visible entities"
                f"; {policy['configured_tool_count'] or 0} custom tools"
            )
        elif guest_status["state"] == "scheduled" and guest_status.get("active_from"):
            guest_message += f" for {guest_status['active_from']}"
        checks.append(
            _check(
                "Guest Mode",
                "Passed",
                guest_message,
            )
        )
    except Exception:
        checks.append(
            _check("Guest Mode", "Failed", "Guest Mode policy is unavailable")
        )

    if not is_conversation or (
        budget == 0 and subentry.data.get(CONF_EXPOSED_ENTITIES_ENABLED) is False
    ):
        checks.append(
            _check(
                "Exposed entities", "Skipped", "No device list or model tools requested"
            )
        )
    else:
        try:
            entity_count = len(get_exposed_entities(hass))
        except Exception:
            checks.append(
                _check(
                    "Exposed entities",
                    "Warning",
                    "Could not read Assist exposure. Check Home Assistant logs and permissions.",
                )
            )
        else:
            checks.append(
                _check(
                    "Exposed entities",
                    "Passed" if entity_count else "Warning",
                    str(entity_count),
                )
            )

    if not skills_valid:
        checks.append(
            _check("Skills", "Failed", "Saved Skills must be a list of names")
        )
    elif not selected_skills:
        checks.append(_check("Skills", "Passed", "Disabled"))
    elif read_only:
        checks.append(_check("Skills", "Skipped", "Inactive while read-only"))
    elif function_configuration_error is not None:
        checks.append(
            _check("Skills", "Failed", "Function Tool configuration is invalid")
        )
    elif group_error is not None:
        checks.append(_check("Skills", "Failed", str(group_error)))
    elif budget is None:
        checks.append(_check("Skills", "Failed", "Function call budget is invalid"))
    else:
        try:
            loader_status = skill_loader_status(
                selected_skills,
                configured_tools,
                groups,
                max_function_calls=budget,
            )
            if not loader_status.available:
                checks.append(
                    _check(
                        "Skills",
                        "Failed",
                        loader_status.reason or "Selected Skills are not loadable",
                    )
                )
            else:
                skill_manager = await SkillManager.async_get_instance(hass)
                installed_names = {
                    skill.name for skill in skill_manager.get_all_skills()
                }
                missing = sorted(set(selected_skills) - installed_names)
                if missing:
                    checks.append(
                        _check(
                            "Skills",
                            "Failed",
                            "Selected but not installed: " + ", ".join(missing),
                        )
                    )
                else:
                    location = (
                        f" through on-demand group `{loader_status.group_id}`"
                        if loader_status.on_demand and loader_status.group_id
                        else ""
                    )
                    checks.append(
                        _check(
                            "Skills",
                            "Passed",
                            f"{len(selected_skills)} enabled and loadable{location}",
                        )
                    )
        except Exception as err:
            checks.append(_check("Skills", "Failed", str(err)))

    if memory_enabled(subentry.data):
        try:
            memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
            stats = memory.stats()
            stored_count = stats["memory_count"]
            needs_repair = stats.get("memory_storage_repair_required", False)
            checks.append(
                _check(
                    "Long-term memory",
                    "Warning" if needs_repair else "Passed",
                    f"Read-only pending storage repair ({stored_count} readable)"
                    if needs_repair
                    else f"Available ({stored_count} stored)",
                )
            )
        except Exception as err:
            checks.append(_check("Long-term memory", "Failed", type(err).__name__))
    else:
        checks.append(_check("Long-term memory", "Passed", "Disabled"))

    if api_mode is None or function_configuration_error is not None:
        return AgentTestResult(_overall(checks), checks)

    with model_capability_snapshot(model, metadata):
        web_search_compatible = (
            api_mode == API_MODE_RESPONSES
            and capability_allowed(
                model,
                "web_search",
                api_mode,
                effort=configured_effort
                or metadata.get("recommended_profile", {}).get("reasoning_effort"),
            )
            and is_native_openai_connection(entry.data, client=client)
        )
    if web_search and not web_search_compatible:
        checks.append(
            _check(
                "Web Search",
                "Failed",
                "Enabled, but this API mode or provider does not support hosted OpenAI Web Search",
            )
        )
    elif not web_search:
        checks.append(
            _check(
                "Web Search",
                "Passed",
                "Inactive while read-only"
                if subentry.data.get(CONF_WEB_SEARCH)
                else "Disabled",
            )
        )

    if not function_tools_required:
        checks.append(
            _check("Function calling", "Skipped", "Not required by this agent")
        )

    noop_tool: dict[str, Any] = {
        "type": "function",
        "name": "configuration_test_noop",
        "description": "Schema-only compatibility test; never execute this function.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    }
    if usage_provider == "azure" or is_native_openai_connection(
        entry.data, client=client
    ):
        noop_tool["strict"] = True
    usage_manager = await async_get_usage(hass, entry.entry_id, subentry.subentry_id)
    probe_budget_exhausted = False
    probe_usage = None
    measurements = RequestTokenMeasurements()
    request_started: float | None = None
    request_error: BaseException | None = None
    debug_attempt = DebugProviderAttempt(purpose="test_assistant")
    connection_changed = "Provider connection changed. Run Test Assistant again."
    if authentication != provider_authentication_snapshot(entry):
        return AgentTestResult(
            "Failed", [_check("Model access", "Failed", connection_changed)]
        )
    rejection = current_authentication_rejection(hass, entry)
    try:
        # Use the same reasoning default and validator as live requests without
        # imposing unrelated request settings on this minimal capability probe.
        with model_capability_snapshot(model, metadata):
            effort = None
            if metadata["reasoning"]["supported"]:
                if configured_effort is None:
                    configured_effort = recommended_reasoning_effort(model)
                effort = validate_reasoning_effort(model, configured_effort, api_mode)
        probe_reasoning: dict[str, str | dict[str, str]] = (
            (
                {"reasoning": {"effort": effort}}
                if api_mode == API_MODE_RESPONSES
                else {"reasoning_effort": effort}
            )
            if effort is not None
            else {}
        )
        if api_mode == API_MODE_RESPONSES:
            tools: list[dict[str, Any]] = [noop_tool] if function_tools_required else []
            if web_search and web_search_compatible:
                tools.insert(0, {"type": "web_search", "search_context_size": "low"})
            response_kwargs: dict[str, Any] = {
                "model": model,
                "input": [{"role": "user", "content": "Reply OK."}],
                "max_output_tokens": 16,
                "store": False,
                **probe_reasoning,
            }
            if tools:
                response_kwargs.update(tools=tools, tool_choice="none")
            endpoint = client.responses
        else:
            response_kwargs = {
                "model": model,
                "messages": [{"role": "user", "content": "Reply OK."}],
                "stream": False,
                **dict(
                    [
                        auxiliary_output_token_limit(
                            model,
                            api_mode,
                            16,
                            subentry.data,
                            entry.data,
                            client=client,
                        )
                    ]
                ),
                **probe_reasoning,
            }
            if function_tools_required:
                response_kwargs.update(
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                key: value
                                for key, value in noop_tool.items()
                                if key != "type"
                            },
                        }
                    ],
                    tool_choice="none",
                )
            endpoint = client.chat.completions

        request_started = time.monotonic()
        with normalize_provider_transport():
            response = await debug_attempt.create(endpoint, **response_kwargs)
        _capture_provider_usage(measurements, getattr(response, "usage", None))
        probe_usage = measurements.reported
        provider_record(response, "probe response")
        if api_mode == API_MODE_RESPONSES:
            probe_budget_exhausted = (
                getattr(response, "error", None) is None
                and getattr(response, "status", None) == "incomplete"
                and getattr(
                    getattr(response, "incomplete_details", None), "reason", None
                )
                == "max_output_tokens"
            )
            if not probe_budget_exhausted:
                ensure_successful_responses_result(response)
                content = responses_answer_text(getattr(response, "output", None) or ())
                if not any(character.isalnum() for character in content):
                    raise HomeAssistantError(
                        "Responses probe did not receive a completed text reply"
                    )
        else:
            raise_for_provider_error(response)
            choices = provider_array(getattr(response, "choices", ()), "Chat choices")
            if len(choices) != 1:
                raise HomeAssistantError("Chat Completions probe expected one reply")
            choice = provider_record(choices[0], "Chat choice")
            finish_reason = getattr(choice, "finish_reason", None)
            if finish_reason == "content_filter":
                raise HomeAssistantError(
                    "The provider content filter blocked the probe"
                )
            probe_budget_exhausted = finish_reason == "length"
            if not probe_budget_exhausted:
                message = provider_record(
                    getattr(choice, "message", None), "Chat message"
                )
                raw_content = getattr(message, "content", None)
                if raw_content is not None:
                    ProviderOutputBudget().inspect(raw_content)
                content = answer_text(raw_content)
                if (
                    finish_reason != "stop"
                    or getattr(message, "refusal", None)
                    or not any(character.isalnum() for character in content)
                ):
                    raise HomeAssistantError(
                        "Chat Completions probe did not receive a completed text reply"
                    )
    except OpenAIError as err:
        request_error = err
        is_authentication_failure = (
            classify_config_provider_error(err) == "invalid_auth"
        )
        if (
            is_authentication_failure
            and authentication == provider_authentication_snapshot(entry)
        ):
            # Authentication recovery is more important than diagnostics bookkeeping.
            # Request it first so a secondary usage-storage failure cannot suppress reauth.
            request_reauthentication(hass, entry, err)
            authentication_rejected = True
            authentication_check = next(
                check for check in checks if check.name == "Authentication"
            )
            authentication_check.status = "Failed"
            authentication_check.message = provider_user_message(err)
            checks.append(_check("Model access", "Failed", "Authentication rejected"))
            if function_tools_required:
                checks.append(
                    _check("Function calling", "Failed", "Probe was rejected")
                )
        else:
            message = provider_user_message(err)
            checks.append(_check("Model access", "Failed", message))
            if function_tools_required:
                checks.append(
                    _check("Function calling", "Failed", "Probe was rejected")
                )
            if web_search and web_search_compatible:
                checks.append(_check("Web Search", "Failed", message))
    except Exception as err:
        request_error = err
        checks.append(_check("Model access", "Failed", str(err)))
        if function_tools_required:
            checks.append(_check("Function calling", "Failed", "Probe was rejected"))
        if web_search and web_search_compatible:
            checks.append(_check("Web Search", "Failed", str(err)))
    except BaseException as err:
        request_error = err
        raise
    else:
        clear_provider_authentication_rejection(hass, entry, rejection)
        checks.append(
            _check(
                "Model access",
                "Warning" if probe_budget_exhausted else "Passed",
                (
                    "The provider accepted the model and test schemas, but the minimal "
                    "test reached its output limit before completing a reply."
                    if probe_budget_exhausted
                    else f"Minimal {model} request succeeded"
                ),
            )
        )
        if function_tools_required:
            checks.append(
                _check("Function calling", "Passed", "Function schema accepted")
            )
        if web_search and web_search_compatible:
            checks.append(_check("Web Search", "Passed", "Hosted tool schema accepted"))
    finally:
        if request_started is not None:
            duration_ms = int((time.monotonic() - request_started) * 1000)
            debug_attempt.finish(request_error, measurements=measurements)
            # Let Usage settle the write while preserving a pending cancellation.
            with (
                suppress(Exception)
                if isinstance(request_error, asyncio.CancelledError)
                else nullcontext()
            ):
                await usage_manager.async_record_request(
                    successful=request_error is None,
                    usage=probe_usage,
                    provider=usage_provider,
                    model=usage_model,
                    api_mode=usage_api_mode,
                    duration_ms=duration_ms,
                    request_stage="test_assistant",
                    error_type=type(request_error).__name__
                    if request_error is not None
                    else None,
                    affects_run_success=False,
                )

    if authentication != provider_authentication_snapshot(entry):
        return AgentTestResult(
            "Failed", [_check("Model access", "Failed", connection_changed)]
        )
    return AgentTestResult(
        _overall(checks), checks, authentication_rejected=authentication_rejected
    )
