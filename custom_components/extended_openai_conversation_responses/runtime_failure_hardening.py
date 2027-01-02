"""Contain optional runtime failures without changing successful request behavior."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from openai import OpenAIError

from homeassistant.components.conversation import AssistantContent, ConversationResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent

from .action_timing import TimingClarificationRequired
from .agent_config import AgentConfigError
from .debug import record_current_provider_failure, record_current_run_failure
from .exceptions import (
    EffectOutcomeUnknown,
    EffectReplayBlocked,
    EffectResultUnavailable,
    FunctionNotFound,
    FunctionResponseParseError,
    FunctionValidationInfrastructureError,
    ParseArgumentsFailed,
    ReadOnlyDenied,
    RepeatedRuleCommand,
    TokenLengthExceededError,
)
from .function_call_budget import FunctionCallLimitReached
from .intercom_permissions import NO_BROADCAST_TARGETS
from .model_capabilities import ModelCapabilityError
from .model_lifecycle import record_entity_retirement_failure
from .operational_errors import log_handled_failure, log_recovery
from .provider_errors import (
    FILTER_UNAVAILABLE,
    FILTERED_REPLY,
    PREVIOUS_CONNECTION_FAILURE,
    IncompleteProviderStream,
    ProviderTransportError,
    log_provider_failure,
    provider_assist_message,
    provider_failure_is_current,
    request_reauthentication,
)
from .public_errors import (
    _LOOKUP_TIMING,
    RepeatRefusal,
    SanitizedBackendError,
    SanitizedTemplateError,
    action_failure_reason,
    sanitize_template_error,
)
from .request import BasicProviderSettingError
from .request_context import current_rule_handoff

_LOGGER = logging.getLogger(__name__)
_USE_INPUT_CONVERSATION_ID = object()


class _Clarification(str):
    """Pair a question with a statement for turns blocked by replay safeguards."""

    closed: str

    def __new__(cls, question: str, closed: str) -> _Clarification:
        message = super().__new__(cls, question)
        message.closed = closed
        return message


def _resident_guidance(error: HomeAssistantError) -> tuple[str, str] | None:
    """Map known failures to fixed speech and an operator action, never model input."""
    if isinstance(error, TimingClarificationRequired):
        return (
            _Clarification(
                "Please confirm which action should run and when.",
                "I couldn't confirm which action should run and when.",
            ),
            "Confirm the action and its timing before scheduling it.",
        )
    if isinstance(error, IncompleteProviderStream):
        return (
            "I didn't receive a reply from the AI service."
            if error.empty
            else "The reply was interrupted before I could finish.",
            "Check provider availability and proxy streaming support.",
        )
    if isinstance(error, SanitizedBackendError):
        if error.native_action_refused:
            return (
                "I couldn't use one of the requested devices or actions. "
                "Check availability and access in Home Assistant.",
                "Check service availability, entity exposure and permissions.",
            )
        return (
            "I couldn't complete that action. Check the result in Home Assistant.",
            "Check the Function Tool configuration, target availability and permissions.",
        )
    if isinstance(error, SanitizedTemplateError):
        return (
            "I couldn't prepare that request. Ask an administrator to check the assistant settings.",
            "Check the template and its inputs in the assistant settings.",
        )
    if isinstance(error, AgentConfigError):
        # Field names can include arbitrary paths, so only use known UI labels.
        setting = {
            "temperature": "Response creativity",
            "top_p": "Response diversity",
            "max_tokens": "Maximum response length",
        }.get(error.field, "the assistant settings")
        return (
            f"Ask an administrator to check {setting} in Home Assistant.",
            f"Check {setting} in Extended OpenAI Management and save a valid value.",
        )
    cause = error.__cause__
    model_setting = cause.setting if isinstance(cause, ModelCapabilityError) else None
    if model_setting == "web_search":
        return (
            "Ask an administrator to check the assistant's model settings.",
            "Disable Web Search in Management or use the direct OpenAI Responses API "
            "with a compatible model and reasoning effort.",
        )
    if model_setting == "actions":
        return (
            "This model can't use actions with the current settings.",
            "Check the model's tool support and the selected API format.",
        )
    if model_setting == "reasoning_effort":
        return (
            "Ask an administrator to check the assistant's model settings.",
            "Choose a reasoning effort supported by the selected model and API in Management.",
        )
    if model_setting == "service_tier":
        return (
            "Ask an administrator to check the assistant's model settings.",
            "Choose a processing tier supported by the selected model and API in Management.",
        )
    if isinstance(error, BasicProviderSettingError) or isinstance(
        cause, ModelCapabilityError
    ):
        return (
            "Ask an administrator to check the assistant's model settings.",
            "Check the selected model, API format and response length in Management.",
        )
    if isinstance(error, RepeatRefusal):
        return (
            error.problem.value,
            "Review repeat protection before retrying the action.",
        )
    if reason := action_failure_reason(error):
        if error.args[0] == _LOOKUP_TIMING:
            return (
                "I can only do that lookup separately and immediately. I can't schedule it.",
                reason,
            )
        return (
            "I couldn't finish that request. Check the Home Assistant logs for details.",
            reason,
        )
    text = str(error)
    if text == "Provider repeated a completed tool call id":
        return (
            "I stopped a repeated request from the AI service to avoid running it twice.",
            "The provider reused a completed tool call ID. Check the provider or proxy for repeated responses.",
        )
    if text.startswith(
        (
            "Provider returned duplicate tool call id",
            "Provider returned an invalid tool call id",
        )
    ):
        return (
            "I couldn't safely match the AI service's requests, so I stopped.",
            "The provider sent invalid or duplicate tool call IDs. Check the provider or proxy.",
        )
    if text.startswith("Provider tool loop exceeded the safety limit"):
        return (
            "I reached the safety limit for this request. Try asking for one thing at a time.",
            "The provider reached the request limit with unresolved tool results. Check for repeated tool calls.",
        )
    if isinstance(error, FunctionCallLimitReached):
        return (
            "I reached the action limit for this request.",
            "Check the assistant's maximum function calls setting.",
        )
    if text.startswith("Tool `") and text.endswith(
        ("` was not advertised", "` was not advertised for finalization")
    ):
        return (
            "The AI service requested an action that isn't available.",
            "The provider requested a tool outside the offered set. Check the model and enabled tools.",
        )
    if text.startswith(
        ("Agent configuration changed", "Provider connection is changing")
    ):
        return (
            "The assistant's settings changed, so I stopped this request.",
            "Check the current assistant and provider settings.",
        )
    if text.startswith(
        (
            "History access changed",
            "Guest access changed",
            "Guest Mode permissions changed",
            "Home Assistant action context changed",
            "HA tool caller is no longer active",
        )
    ):
        return (
            "Access changed while I was handling your request, so I stopped.",
            "Check the current user, Guest Mode and assistant permissions.",
        )
    if text == "Scheduled Action could not be saved":
        return (
            "I couldn't save the scheduled action. Check the schedule in Home Assistant.",
            "Check Scheduled Actions and Home Assistant storage.",
        )
    if text.startswith(
        (
            "OpenAI could not complete the camera",
            "OpenAI returned an action during a camera",
        )
    ):
        return (
            "I couldn't finish checking the camera.",
            "Check camera access and provider support for images.",
        )
    if text == NO_BROADCAST_TARGETS:
        return (
            "I couldn't find an available speaker you can use for that announcement.",
            "Check Broadcast destinations and read and control permissions.",
        )
    if text == "Home Assistant tool arguments do not match the requested schema":
        return (
            "I couldn't use those details for that Home Assistant action.",
            "Check the input the provider supplied for the Home Assistant tool.",
        )
    if " does not support function/tool calling through the " in text:
        return (
            "This model can't use actions with the current settings.",
            "Check the model's tool support and the selected API format.",
        )
    if isinstance(error, EffectOutcomeUnknown):
        # Keep the repeat warning without speaking HTTP or shell diagnostics.
        warning = str(EffectOutcomeUnknown(lookup_failed=error.lookup_failed))
        return warning, warning
    if isinstance(error, EffectResultUnavailable):
        return (
            "The system acknowledged the request, but I couldn't read the result.",
            "The action was acknowledged but its result was unavailable.",
        )
    if isinstance(error, FunctionResponseParseError):
        return (
            "I couldn't read the result from that service.",
            "Check the response format and configuration of the Function Tool.",
        )
    if text in {
        "OpenAI response incomplete: content_filter",
        "OpenAI response was blocked by the provider content filter",
    }:
        return (
            FILTERED_REPLY,
            "The provider content filter blocked the reply. Check the provider's safety policy.",
        )
    if text == "Provider content filtering failed; response cannot be trusted":
        return (
            FILTER_UNAVAILABLE,
            "Check the provider's content filtering service.",
        )
    if text.startswith("OpenAI response incomplete:"):
        return (
            "The AI service stopped before finishing its reply.",
            "Check the provider's incomplete response status.",
        )
    if text.startswith(
        "Function Tool configuration changed during the provider request"
    ):
        return (
            "The assistant's settings changed, so I stopped the pending action.",
            "Check the current Function Tool configuration before requesting the action again.",
        )
    if text.startswith("OpenAI Responses completed without assistant output"):
        return (
            "I didn't receive a usable answer from the AI service.",
            "The provider returned no assistant output. Check the model and response format.",
        )
    tool_advice = (
        "Check the Function Tool definition and the model's support for tool calls."
    )
    if isinstance(error, FunctionValidationInfrastructureError):
        return (
            "I couldn't finish checking that action. Ask an administrator to check the assistant settings.",
            "Check the Function Tool definition and Home Assistant system load.",
        )
    if isinstance(error, FunctionNotFound):
        return "That action isn't available to this assistant.", tool_advice
    if isinstance(error, ParseArgumentsFailed):
        return "I couldn't understand the details of that request.", tool_advice
    if text in {
        "query must not be blank",
        "query is required",
        "Missing required function input: query",
        "Function input `query` must contain at least 1 characters",
    }:
        return (
            _Clarification(
                "What would you like me to search for?",
                "I didn't have enough information to search for that.",
            ),
            "The assistant needs a search term.",
        )
    if text in {
        "Missing required function input: list",
        "Function input `list` must contain at least 1 items",
    }:
        return _Clarification(
            "Which actions should I perform?",
            "I couldn't determine which other actions to perform.",
        ), tool_advice
    if text == "Function input `limit` must be at most 100":
        return "Please ask for no more than 100 results at a time.", tool_advice
    if text == "Function input `limit` must be integer or null":
        return (
            _Clarification(
                "How many results should I return? Please use a whole number.",
                "I couldn't use that number of results. It must be a whole number.",
            ),
            tool_advice,
        )
    if text == "Function input `offset` must be at least 0":
        return "Please choose a starting position of zero or higher.", tool_advice
    if text == "Missing required function input: action_id" or text.startswith(
        "Use an exact scheduled action ID for cancellation"
    ):
        return _Clarification(
            "Which scheduled action would you like to cancel?",
            "I couldn't identify the scheduled action to cancel.",
        ), tool_advice
    if text.startswith(
        (
            "Function input ",
            "Missing required function input:",
            "Unknown function input:",
        )
    ):
        if ".service_data.entity_id" in text:
            return _Clarification(
                "Which device should I use for that action?",
                "I couldn't identify the device for that action.",
            ), tool_advice
        return (
            _Clarification(
                "I couldn't use those details. Please clarify your request.",
                "I couldn't use those details for the remaining request.",
            ),
            tool_advice,
        )
    return None


def _conversation_error_result(
    entity: Any,
    user_input: Any,
    chat_log: Any,
    err: OpenAIError | HomeAssistantError | httpx.RequestError,
    *,
    logger: logging.Logger | None = None,
    provider_log_message: str = "OpenAI request preparation failed",
    conversation_id: Any = _USE_INPUT_CONVERSATION_ID,
    handled_locally: bool = False,
    action_receipt: str = "",
    clarification_continues: bool | None = None,
) -> ConversationResult:
    """Build the same Assist error result for failures before or during provider prep."""
    if isinstance(err, httpx.RequestError):
        stream_error = ProviderTransportError("Provider stream interrupted")
        stream_error.__cause__ = err
        err = stream_error
    public_template_error = sanitize_template_error(err)
    if isinstance(public_template_error, SanitizedTemplateError):
        err = public_template_error
    active_logger = logger or _LOGGER
    usage = getattr(entity, "_usage", None)
    record_current_run_failure(type(err).__name__)
    if usage is not None:
        usage.mark_current_run_failed(type(err).__name__)

    clarification = False
    if isinstance(err, OpenAIError):
        entry = getattr(entity, "entry", None)
        request_reauthentication(entity.hass, entry, err)
        record_current_provider_failure(err)
        guidance = (
            record_entity_retirement_failure(entity, err, logger=active_logger)
            if provider_failure_is_current(entry, err)
            else PREVIOUS_CONNECTION_FAILURE
        )
        if guidance is not None:
            message = f"Sorry, {guidance}"
        else:
            log_provider_failure(active_logger, provider_log_message, err, owner=entity)
            message = provider_assist_message(err)
    elif resident := _resident_guidance(err):
        message, advice = resident
        # Only fixed, locally authored questions about missing inputs qualify.
        # Never infer continuation from a provider or exception's punctuation.
        clarification = (
            clarification_continues is not None
            and not action_receipt
            and not current_rule_handoff(entity)
            and isinstance(message, _Clarification)
        )
        if isinstance(message, _Clarification) and not clarification:
            message = message.closed
        message = str(message)
        impact = "The assistant could not complete the request"
        if isinstance(err, IncompleteProviderStream):
            impact = (
                "The provider returned an empty reply"
                if err.empty
                else "The provider reply was interrupted"
            )
        if not (
            isinstance(err, (SanitizedBackendError, EffectOutcomeUnknown))
            and err.reported
        ):
            log_recovery(active_logger, impact, err, advice=advice)
    else:
        if isinstance(err, TokenLengthExceededError):
            active_logger.warning("Conversation failed: %s", err)
        else:
            log_handled_failure(
                active_logger,
                "Conversation failed. If this continues, enable debug logging for Extended OpenAI and check the failing component",
                err,
            )
        if isinstance(err, (EffectReplayBlocked, ReadOnlyDenied)):
            message = str(err)
        else:
            message = "I couldn't complete that request. Check the Home Assistant logs for details."

    if isinstance(err, EffectResultUnavailable) and not action_receipt:
        message += " Check the result before repeating the request."
    if action_receipt:
        # A caller may hear only the beginning of a long diagnostic. Put the
        # result before the provider failure or its remediation.
        message = f"{action_receipt} {message}"
    if handoff := current_rule_handoff(entity):
        # A completed sequence may have skipped some steps or used
        # continue_on_error. Only a returned service can confirm acceptance.
        local = (
            "Home Assistant accepted the command in the local rule."
            if handoff.power_key
            else "The local rule ran before the AI request."
        )
        if not action_receipt and not isinstance(err, RepeatedRuleCommand):
            local += " Check the result before repeating the command."
        message = f"{local} {message}"

    response = intent.IntentResponse(language=user_input.language)
    if clarification:
        response.async_set_speech(message)
        conversation_id = chat_log.conversation_id
    else:
        response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, message)
    if handled_locally or clarification:
        chat_log.content.append(
            AssistantContent(agent_id=entity.entity_id, content=message)
        )
    entity._fire_conversation_finished(
        user_input,
        chat_log,
        status="error",
        error_type=type(err).__name__,
        **({"handled_locally": True} if handled_locally else {}),
    )
    return ConversationResult(
        response=response,
        continue_conversation=clarification and bool(clarification_continues),
        conversation_id=(
            user_input.conversation_id
            if conversation_id is _USE_INPUT_CONVERSATION_ID
            else conversation_id
        ),
    )
