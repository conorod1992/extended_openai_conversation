"""Protocol-safe retained Function Tool exchange helpers."""

from __future__ import annotations

from asyncio import CancelledError
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any, cast

from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util

from .action_timing import (
    ActionTiming,
    ActionTimingError,
    TimingClarificationRequired,
    TimingIntent,
    check_exact_admission,
    parse_action_timing,
    timing_intent,
    uses_action_timing,
    without_timing_arguments,
)
from .assistant_response import classify_provider_output
from .composite_scheduling import (
    PREPARED,
    async_prepare_composite_plan,
    composite_scheduling_mode,
)
from .context import replace_chat_log_content
from .delayed_tools import _delay_as_timedelta
from .exceptions import (
    EffectOutcomeUnknown,
    EffectReplayBlocked,
    FunctionNotFound,
    FunctionValidationInfrastructureError,
)
from .execution_arguments import prepare_service_arguments
from .function_call_budget import FunctionCallBudget, FunctionCallLimitReached
from .function_execution import (
    async_validate_function_arguments,
    split_legacy_execution_delay,
    supports_function_tool_delay,
    validated_function_call,
)
from .function_tool_policy import runtime_function_tool_name
from .function_tool_recovery import (
    CorrectableToolFailure,
    MalformedToolArguments,
    ToolRecoveryState,
    bind_tool_recovery_state,
    correctable_validation_failure,
    recovery_tool_result,
)
from .function_tool_resolution import (
    current_configuration_data,
    latest_function_tool_for_execution,
)
from .ha_llm_tools import current_snapshot, is_ha_tool
from .ha_permissions import get_active_ha_context
from .ha_service_compat import ScheduledServiceSchemaError
from .ha_tool_result_compat import (
    HAToolResultError,
    is_tool_result_content,
    make_tool_result_content,
)
from .model_search_hardening import (
    MAX_MEMORY_SEARCH_QUERY_CHARACTERS,
    _require_nonblank_query,
)
from .native_action_plan import (
    NativeActionInputError,
    NativePreparation,
    NativePreparationRefusal,
    PreparedNativePlan,
    adapt_native_aliases,
    async_prepare_native_plan,
    native_batch_has_row_timing,
    stock_native_implementation,
)
from .public_errors import sanitize_backend_error
from .request_context import _ACTIVE_TURN
from .request_diagnostics import record_tool_decision
from .safety_hardening import (
    _normalized_statistics_arguments,
    _validate_execute_service_request,
)
from .statistics_report import statistics_request
from .timing_dispatch import (
    FUTURE_TIMING,
    TimingAccess,
    TimingEffects,
    TimingEffectScope,
    TimingRestriction,
    action_timing_access,
    async_classify_model_timing,
    supports_legacy_action_delay,
    unavailable_action_timing,
)
from .tool_replay_guard import (
    async_was_unacknowledged_equivalent,
    with_effect_replay_scope,
)

_MAX_ERROR_TEXT = 512
FUNCTION_TOOL_LIMIT_REASON = "not executed: request Function Tool limit reached"


def _budget_refusal(
    agent_id: str, tool_input: llm.ToolInput
) -> conversation.ToolResultContent:
    """Emit source-free protocol feedback without dispatch or effect receipts."""
    return make_tool_result_content(
        agent_id=agent_id,
        tool_call_id=tool_input.id,
        tool_name=tool_input.tool_name,
        tool_result={
            "result": {"status": "not_executed", "reason": FUNCTION_TOOL_LIMIT_REASON}
        },
        error=True,
    )


def _error_text(error: BaseException | None) -> str:
    """Return a bounded model-visible description for a failed exchange."""
    if isinstance(error, CancelledError):
        return "CancelledError: Tool execution was interrupted before completion"
    if error is None or not isinstance(error, Exception):
        return "Tool execution was interrupted before completion"
    # History repair is a last public boundary, including non-HA dependency
    # failures and errors escaping callers outside the backend adapter.
    error = sanitize_backend_error(error)
    name = type(error).__name__
    detail = str(error).strip()
    text = f"{name}: {detail}" if detail else name
    if len(text) <= _MAX_ERROR_TEXT:
        return text
    return f"{text[: _MAX_ERROR_TEXT - 1]}…"


def retained_tool_calls_since(
    chat_log: conversation.ChatLog, existing_content_ids: set[int]
) -> list[llm.ToolInput]:
    """Return external tool calls actually retained during one provider round."""
    calls: list[llm.ToolInput] = []
    for content in chat_log.content:
        if id(content) in existing_content_ids:
            continue
        if isinstance(content, conversation.AssistantContent) and content.tool_calls:
            calls.extend(content.tool_calls)
    return calls


def validate_tool_call_ids(tool_calls: Iterable[llm.ToolInput]) -> None:
    """Reject one provider round whose call IDs cannot be paired unambiguously."""
    seen: set[str] = set()
    for tool_call in tool_calls:
        if (
            not isinstance(tool_call.id, str)
            or not 1 <= len(tool_call.id) <= 1024
            or not tool_call.id.isprintable()
        ):
            raise HomeAssistantError("Provider returned an invalid tool call id")
        if tool_call.id in seen:
            raise HomeAssistantError(
                f"Provider returned duplicate tool call id `{tool_call.id}`"
            )
        seen.add(tool_call.id)


def downgrade_native_response_output(
    chat_log: conversation.ChatLog, existing_content_ids: set[int]
) -> None:
    """Keep text/calls while discarding one incomplete native output graph."""
    retained: list[conversation.Content] = []
    for content in chat_log.content:
        if (
            id(content) not in existing_content_ids
            and isinstance(content, conversation.AssistantContent)
            and content.native is not None
        ):
            if content.tool_calls or content.content:
                # Keep the local presentation phase, without replaying a native
                # item ID from a provider response that never completed.
                native = (
                    {"type": "message", "phase": "commentary"}
                    if classify_provider_output(content.native) == "commentary"
                    else None
                )
                retained.append(replace(content, native=native))
        else:
            retained.append(content)
    replace_chat_log_content(chat_log, retained)


def _prune_repeated_completed_calls(
    chat_log: conversation.ChatLog,
    calls: list[llm.ToolInput],
    existing_content_ids: set[int] | None = None,
) -> bool:
    """Remove only requested occurrences that follow an earlier answered ID.

    Parser failures can retain a duplicate before dispatch validation runs. Share
    its cleanup with that validation, preserving the original call and result.
    A completed native response needs its explicit round boundary when pruning
    would otherwise leave dependent reasoning or hosted-tool items behind.
    """
    requested = {id(call) for call in calls}
    answered: set[str] = set()
    retained = []
    changed = False
    for content in chat_log.content:
        if isinstance(content, conversation.AssistantContent) and content.tool_calls:
            remaining = [
                call
                for call in content.tool_calls
                if not (id(call) in requested and call.id in answered)
            ]
            if len(remaining) != len(content.tool_calls):
                content.tool_calls[:] = remaining
                changed = True
                if not remaining and not getattr(content, "content", None):
                    continue
        elif is_tool_result_content(content):
            call_id = getattr(content, "tool_call_id", None)
            if isinstance(call_id, str):
                answered.add(call_id)
        retained.append(content)
    if changed:
        replace_chat_log_content(chat_log, retained)
        if existing_content_ids is not None:
            downgrade_native_response_output(chat_log, existing_content_ids)
    return changed


def append_unresolved_tool_results(
    chat_log: conversation.ChatLog,
    agent_id: str,
    tool_calls: Iterable[llm.ToolInput],
    *,
    failed_call_id: str | None = None,
    error: BaseException | None = None,
    existing_content_ids: set[int] | None = None,
    known_effects: dict[str, Any] | None = None,
) -> None:
    """Close every still-retained call exactly once before an error escapes.

    Results already recorded by successful calls are preserved. The call that caused
    the abort is represented as an error; other calls that never reached a completed
    result are explicitly marked skipped. If the failure is at provider/round level
    rather than attributable to one call, the first unresolved call carries the error
    and the remaining calls are skipped.
    """
    calls = list(tool_calls)
    if not calls:
        return

    _prune_repeated_completed_calls(chat_log, calls, existing_content_ids)
    # A malformed later response can retain a new occurrence of an earlier ID
    # before the dispatch-time duplicate guard runs. Pair each result only with
    # an earlier unanswered occurrence, never with every call sharing that ID.
    pending: dict[str, deque[llm.ToolInput]] = {}
    for content in chat_log.content:
        if isinstance(content, conversation.AssistantContent) and content.tool_calls:
            for tool_call in content.tool_calls:
                pending.setdefault(tool_call.id, deque()).append(tool_call)
        elif is_tool_result_content(content):
            tool_call_id = getattr(content, "tool_call_id", None)
            if isinstance(tool_call_id, str) and (
                matching := pending.get(tool_call_id)
            ):
                matching.popleft()
    unresolved_objects = {
        id(tool_call) for matching in pending.values() for tool_call in matching
    }
    unresolved = [
        tool_call for tool_call in calls if id(tool_call) in unresolved_objects
    ]
    if not unresolved:
        return

    actual_failed_id = (
        failed_call_id
        if failed_call_id is not None
        and any(call.id == failed_call_id for call in unresolved)
        else unresolved[0].id
    )
    failure_text = _error_text(error)
    failed_name = next(
        (call.tool_name for call in unresolved if call.id == actual_failed_id),
        "another tool call",
    )

    for tool_call in unresolved:
        result: dict[str, Any]
        if tool_call.id == actual_failed_id:
            record_tool_decision(tool_call, "exchange_aborted")
            result = {"status": "error", "error": failure_text}
            if isinstance(error, EffectOutcomeUnknown):
                result["effect_outcome"] = "uncertain"
            elif isinstance(error, HAToolResultError):
                result = error.private_result(failure_text)
            if known_effects:
                result.update(known_effects)
        else:
            record_tool_decision(tool_call, "skipped")
            result = {
                "status": "skipped",
                "error": (
                    f"Skipped because tool call `{failed_name}` failed before this "
                    "exchange completed"
                ),
            }
        chat_log.async_add_assistant_content_without_tools(
            make_tool_result_content(
                agent_id=agent_id,
                tool_call_id=tool_call.id,
                tool_name=tool_call.tool_name,
                tool_result={"result": result},
                error=True,
            )
        )


def validate_retained_tool_calls(
    entity: Any,
    chat_log: conversation.ChatLog,
    calls: list[llm.ToolInput],
    *,
    request_config_data: Any | None = None,
    existing_content_ids: set[int] | None = None,
    consumed_calls: Iterable[llm.ToolInput] = (),
) -> None:
    """Validate the whole provider round before ordinary or control dispatch."""
    if not calls:
        return
    if (
        request_config_data is not None
        and current_configuration_data(entity) is not request_config_data
    ):
        error = HomeAssistantError(
            "Function Tool configuration changed during the provider request; the pending tool call was stopped"
        )
        append_unresolved_tool_results(
            chat_log,
            entity.entity_id,
            calls,
            error=error,
            existing_content_ids=existing_content_ids,
        )
        raise error
    validate_tool_call_ids(calls)
    # Some API adapters consume control occurrences into ordinary text instead
    # of retaining a call/result pair. Only those exact objects may reuse an
    # earlier ID; configuration and within-round validation still cover them.
    consumed_objects = {id(call) for call in consumed_calls}
    prior_results = {
        call_id
        for content in getattr(chat_log, "content", ())
        if is_tool_result_content(content)
        and isinstance((call_id := getattr(content, "tool_call_id", None)), str)
    }
    if any(
        id(call) not in consumed_objects and call.id in prior_results for call in calls
    ):
        _prune_repeated_completed_calls(chat_log, calls, existing_content_ids)
        error = HomeAssistantError("Provider repeated a completed tool call id")
        append_unresolved_tool_results(
            chat_log,
            entity.entity_id,
            calls,
            error=error,
            existing_content_ids=existing_content_ids,
        )
        raise error


def _index_tools(function_tools: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Index effective Function Tools without changing first-definition precedence."""
    indexed: dict[str, dict[str, Any]] = {}
    for function_tool in function_tools:
        name = function_tool.get("spec", {}).get("name")
        if isinstance(name, str):
            indexed.setdefault(name, function_tool)
    return indexed


def _resolve_current_tool(
    entity: Any,
    tool_input: llm.ToolInput,
    request_tools_by_name: dict[str, dict[str, Any]],
    function_tools_factory: Callable[[], list[dict[str, Any]]] | None,
) -> dict[str, Any]:
    """Resolve one request-round call against current effective availability."""
    check_aba = getattr(entity, "_assert_no_aba_configuration", None)
    if callable(check_aba):
        check_aba()
    request_tool = request_tools_by_name.get(tool_input.tool_name)
    if request_tool is None:
        raise FunctionNotFound(tool_input.tool_name)

    candidate = request_tool
    if function_tools_factory is not None:
        current_effective = _index_tools(function_tools_factory())
        current_candidate = current_effective.get(tool_input.tool_name)
        if current_candidate is None:
            raise FunctionNotFound(tool_input.tool_name)
        same_ha_reference = request_tool.get("function", {}).get(
            "type"
        ) == "ha_llm" and current_candidate.get("function") == request_tool.get(
            "function"
        )
        if current_candidate != request_tool and not same_ha_reference:
            raise FunctionNotFound(tool_input.tool_name)

    return latest_function_tool_for_execution(entity, candidate)


def _append_recovery(
    chat_log: conversation.ChatLog,
    entity: Any,
    tool_input: llm.ToolInput,
    failure: CorrectableToolFailure,
    recovery_state: ToolRecoveryState,
) -> bool:
    """Append one correctable result only while the independent cap permits it."""
    if not recovery_state.consume():
        return False
    chat_log.async_add_assistant_content_without_tools(
        recovery_tool_result(entity.entity_id, tool_input, failure)
    )
    return True


def _validated_tool_input(
    tool_input: llm.ToolInput, arguments: dict[str, Any]
) -> llm.ToolInput:
    """Preserve call identity while dispatching locally validated/coerced arguments."""
    return llm.ToolInput(
        id=tool_input.id,
        tool_name=tool_input.tool_name,
        tool_args=arguments,
        external=tool_input.external,
    )


def _forget_unusable_timing_arguments(
    chat_log: conversation.ChatLog, call: llm.ToolInput
) -> None:
    """Keep the refusal and its call ID without replaying unusable arguments."""
    arguments = call.tool_args
    if isinstance(arguments, Mapping) and not isinstance(
        arguments, MalformedToolArguments
    ):
        return
    for index, content in enumerate(chat_log.content):
        if (
            not isinstance(content, conversation.AssistantContent)
            or not content.tool_calls
        ):
            continue
        for offset, retained_call in enumerate(content.tool_calls):
            if retained_call is not call:
                continue
            content.tool_calls[offset] = _validated_tool_input(call, {})
            if getattr(content.native, "call_id", None) == call.id:
                retained = list(chat_log.content)
                retained[index] = replace(content, native=None)
                replace_chat_log_content(chat_log, retained)
            return


class _UnmatchedTimingAction(ActionTimingError):
    """Timing evidence without enough action arguments to permit correction."""

    def __init__(self) -> None:
        super().__init__(
            "One timed action could not be identified. Confirm that action and "
            "its timing in a new request"
        )


type ValidatedCall = tuple[llm.ToolInput, ActionTiming | None]
type ValidationOutcome = ValidatedCall | CorrectableToolFailure


@dataclass(frozen=True, slots=True)
class _TimingPreflight:
    outcome: ValidationOutcome
    intent: TimingIntent
    effects: TimingEffects
    terminal: bool = False
    clarify: bool = False
    native_plan: PreparedNativePlan | None = None
    native_refusal: NativePreparationRefusal | None = None


def _native_dispatch_outcome(
    entity: Any, call: llm.ToolInput, plan: PreparedNativePlan
) -> dict[str, Any] | None:
    ledger = getattr(entity, "_execution_effect_receipts", None)
    if not isinstance(ledger, Mapping):
        return None
    receipts = ledger.get(id(call), ())
    completed = set()
    uncertain = set()
    for receipt in receipts:
        if receipt.kind != "ha_service":
            continue
        index = receipt.child_path[0] + 1 if receipt.child_path else 1
        if receipt.outcome == "completed":
            completed.add(index)
        elif receipt.outcome == "uncertain":
            uncertain.add(index)
    if not completed and not uncertain:
        return None
    return {
        "effect_outcome": "uncertain"
        if uncertain
        else ("completed" if len(completed) == len(plan.actions) else "partial"),
        "completed_actions": sorted(completed),
        "uncertain_actions": sorted(uncertain),
    }


def _call_access(
    entity: Any, tool: dict[str, Any], arguments: Any, checked: _TimingPreflight | None
) -> TimingAccess:
    if checked is not None and checked.native_plan is not None:
        return TimingAccess(checked.effects)
    return action_timing_access(entity.hass, tool, arguments)


def _unmatched_timing_preflight(
    effects: TimingEffects = TimingEffectScope.UNKNOWN,
) -> _TimingPreflight:
    return _TimingPreflight(
        correctable_validation_failure(_UnmatchedTimingAction()),
        TimingIntent.UNCLEAR,
        effects,
        terminal=True,
        clarify=True,
    )


def _reject_conflicting_future_calls(
    preflight: dict[str, _TimingPreflight],
    future_calls: dict[str, TimingEffects],
    restrictions: list[TimingRestriction],
) -> None:
    """Settle future timing conflicts before checking any immediate write."""
    established_now = tuple(
        effect
        for restriction in restrictions
        if restriction.intent is TimingIntent.IMMEDIATE
        and restriction.effects is not TimingEffectScope.UNKNOWN
        for effect in restriction.effects
        if effect.operation is not None
    )
    for call_id in tuple(future_calls):
        checked = preflight[call_id]
        for restriction in restrictions:
            if conflict := restriction.conflict(checked.intent, checked.effects):
                preflight[call_id] = replace(
                    checked,
                    outcome=correctable_validation_failure(conflict),
                    clarify=True,
                )
                del future_calls[call_id]
                # Keep the refused call's full scope, while preserving precise
                # "now" evidence that was already present for its correction.
                restrictions.append(
                    TimingRestriction(
                        TimingIntent.FUTURE, checked.effects, established_now
                    )
                )
                break


def _order_calls_for_future_admission(
    entity: Any,
    calls: list[llm.ToolInput],
    tools: Mapping[str, dict[str, Any]],
    preflight: Mapping[str, _TimingPreflight],
    future_calls: Mapping[str, TimingEffects],
) -> list[llm.ToolInput]:
    """Hold potential substitutes and preserve the order of dependent writes."""
    if not future_calls:
        return calls

    ordered = []
    waiting: list[tuple[llm.ToolInput, TimingAccess]] = []
    later_futures = dict(future_calls)
    for call in calls:
        if call.id in later_futures:
            del later_futures[call.id]
        elif (later_futures or waiting) and (
            tool := tools.get(call.tool_name)
        ) is not None:
            checked = preflight.get(call.id)
            outcome = checked.outcome if checked else None
            if not isinstance(outcome, CorrectableToolFailure):
                arguments = outcome[0].tool_args if outcome else call.tool_args
                access = _call_access(entity, tool, arguments, checked)
                if any(
                    access.depends_on(TimingAccess(future))
                    for future in later_futures.values()
                ) or any(access.depends_on(earlier) for _, earlier in waiting):
                    waiting.append((call, access))
                    continue
        ordered.append(call)
    ordered.extend(call for call, _ in waiting)
    return ordered


def _legacy_timing_intent(spec: dict[str, Any], arguments: Any) -> TimingIntent:
    if not isinstance(arguments, Mapping) or arguments.get("delay") is None:
        return TimingIntent.IMMEDIATE
    if not isinstance(arguments["delay"], Mapping):
        return TimingIntent.DELAY
    try:
        _, delay = split_legacy_execution_delay(spec, arguments)
    except HomeAssistantError:
        return TimingIntent.DELAY
    return TimingIntent.DELAY if delay is not None else TimingIntent.IMMEDIATE


def _has_native_action(name: str, arguments: Any) -> bool:
    """Retain timing evidence for a refused call even when it cannot be planned."""
    try:
        actions = (
            _validate_execute_service_request(arguments)
            if name == "execute_service"
            else [arguments]
        )
        for action in actions:
            prepare_service_arguments(action, replay=True)
    except HomeAssistantError:
        return False
    return True


async def _async_preflight_timing_call(
    entity: Any,
    tool: dict[str, Any],
    call: llm.ToolInput,
    recovery: ToolRecoveryState,
    timing_specs: Mapping[str, dict[str, Any]],
    timing_zone: str | None,
    llm_context: llm.LLMContext | None,
    exposed_entities: list[dict[str, Any]],
) -> _TimingPreflight:
    """Gather timing evidence using the same validators as the dispatch path."""
    opted_in = uses_action_timing(tool)
    spec = timing_specs[call.tool_name] if opted_in else tool["spec"]
    native_name = stock_native_implementation(tool)
    prepared_composite = composite_scheduling_mode(tool["function"]) == PREPARED
    raw = call.tool_args
    if opted_in:
        intent = timing_intent(raw, spec)
        if current_snapshot().require_positive_delay and (
            intent is TimingIntent.IMMEDIATE
            or (isinstance(raw, Mapping) and raw.get("timing") is None)
        ):
            intent = TimingIntent.FUTURE
        arguments = (
            without_timing_arguments(raw, spec) if isinstance(raw, Mapping) else raw
        )
    else:
        intent = _legacy_timing_intent(spec, raw)
        arguments = raw
    outcome = await _async_validate_recoverable_call(
        entity, tool, call, recovery, timing_specs, timing_zone
    )
    concrete = (
        arguments
        if isinstance(outcome, CorrectableToolFailure)
        else outcome[0].tool_args
    )
    if intent in FUTURE_TIMING and (
        native_batch_has_row_timing(native_name, arguments)
        or native_batch_has_row_timing(native_name, concrete)
    ):
        return _TimingPreflight(
            correctable_validation_failure(
                ActionTimingError("Set timing once on the native Function Tool call")
            ),
            intent,
            action_timing_access(entity.hass, tool, concrete).writes,
            clarify=True,
        )
    terminal = False
    plan = None
    refusal = None
    if isinstance(outcome, CorrectableToolFailure):
        if (
            native_name
            and (opted_in or intent is not TimingIntent.IMMEDIATE)
            and not _has_native_action(native_name, arguments)
        ):
            outcome = correctable_validation_failure(_UnmatchedTimingAction())
            terminal = True
            if intent is not TimingIntent.IMMEDIATE:
                intent = TimingIntent.UNCLEAR
        elif intent is TimingIntent.UNCLEAR:
            outcome = correctable_validation_failure(
                ActionTimingError(
                    "The action's timing is unclear. Ask the user when to perform it"
                )
            )
    else:
        validated, timing = outcome
        arguments = validated.tool_args
        if timing is None:
            intent = _legacy_timing_intent(spec, arguments)
        if native_name or prepared_composite:
            try:
                business, legacy_delay = split_legacy_execution_delay(
                    tool["spec"], arguments
                )
                delay = (
                    timing.delay
                    if timing is not None
                    else (
                        _delay_as_timedelta(legacy_delay)
                        if legacy_delay is not None
                        else None
                    )
                )
                due_at = timing.due_at if timing is not None else None
                if delay is not None:
                    try:
                        due_at = dt_util.utcnow() + delay
                    except OverflowError as err:
                        raise ActionTimingError(
                            "Delay exceeds the supported scheduling range"
                        ) from err
                context = (
                    getattr(llm_context, "context", None) or get_active_ha_context()
                )
                # A rule can omit the prompt snapshot without disabling explicit
                # tools. Resolve Assist visibility for authorization only.
                if "exposed_states" in _ACTIVE_TURN.get().request_skips:
                    exposed_entities = entity._get_exposed_entities()
                if prepared_composite:
                    plan = await async_prepare_composite_plan(
                        entity.hass,
                        tool,
                        business,
                        context,
                        exposed_entities,
                        due_at=due_at,
                    )
                else:
                    assert native_name is not None
                    plan = await async_prepare_native_plan(
                        entity.hass,
                        native_name,
                        business,
                        context,
                        exposed_entities,
                        due_at=due_at,
                        authored_spec=tool["spec"],
                        authored_arguments=arguments,
                    )
            except FunctionValidationInfrastructureError:
                # Local checks failed before the action could be admitted.
                # Never turn this into a provider correction or live dispatch.
                raise
            except HomeAssistantError as err:
                if (
                    native_name is not None
                    and intent is TimingIntent.IMMEDIATE
                    and not isinstance(err, NativeActionInputError)
                ):
                    # Preserve the admitted refusal while allowing the live
                    # policy and the native result boundary to report it.
                    refusal = NativePreparationRefusal(native_name, err)
                else:
                    terminal = not isinstance(
                        err, (NativeActionInputError, ScheduledServiceSchemaError)
                    )
                    outcome = correctable_validation_failure(err)
    if plan is not None:
        plan_effects = plan.effects
        effects = TimingEffectScope.UNKNOWN if plan_effects is None else plan_effects
        return _TimingPreflight(outcome, intent, effects, native_plan=plan)
    effects = (
        action_timing_access(entity.hass, tool, arguments).writes
        if intent in FUTURE_TIMING or isinstance(outcome, CorrectableToolFailure)
        else TimingEffectScope.UNKNOWN
    )
    return _TimingPreflight(outcome, intent, effects, terminal, native_refusal=refusal)


async def _async_validate_recoverable_call(
    entity: Any,
    function_tool: dict[str, Any],
    tool_input: llm.ToolInput,
    recovery_state: ToolRecoveryState,
    timing_specs: Mapping[str, dict[str, Any]],
    timing_zone: str | None,
) -> ValidationOutcome:
    """Validate one already-resolved call without crossing dispatch."""
    opted_in = uses_action_timing(function_tool)
    malformed = recovery_state.pop_malformed(tool_input.id)
    if malformed is not None:
        return malformed

    # HA LLM Tools own their live schema and permission boundary. Do not
    # reinterpret that external schema with our configured-tool validator.
    if is_ha_tool(function_tool):
        return tool_input, None

    function = function_tool.get("function", {})
    if function.get("type") == "simple_request_rule":
        # Preserve the exact argument shapes for shortcut admission.
        return tool_input, None
    if function.get("type") == "guest_mode":
        from .guest_mode import validate_guest_activation_arguments

        try:
            validate_guest_activation_arguments(tool_input.tool_args)
        except ValueError as err:
            return correctable_validation_failure(HomeAssistantError(str(err)))
        return tool_input, None

    timing = None
    spec = function_tool.get("spec", {})
    future_only = False
    legacy_delay_supported = not opted_in and supports_function_tool_delay(spec)
    if opted_in:
        if timing_zone is None or tool_input.tool_name not in timing_specs:
            raise FunctionNotFound(tool_input.tool_name)
        spec = timing_specs[tool_input.tool_name]
        future_only = current_snapshot().require_positive_delay
    try:
        if opted_in and timing_zone is not None:
            timing = parse_action_timing(tool_input.tool_args, spec, timing_zone)
            if timing.due_at is not None:
                check_exact_admission(entity.hass, timing.due_at, timing_zone)
            elif timing.delay is None and future_only:
                raise ActionTimingError("This request requires timing.mode delay or at")
        # The configured-tool validator also accepts comma-separated arrays for
        # compatibility. A blank scalar must never become an unfiltered lookup.
        if (
            function.get("type") == "knowledge"
            and function.get("operation") == "search"
        ):
            arguments = tool_input.tool_args
            if not isinstance(arguments, Mapping):
                raise HomeAssistantError("Function input must be an object")
            if isinstance(arguments.get("source_ids"), str):
                raise HomeAssistantError("Function input `source_ids` must be an array")
        try:
            arguments = await async_validate_function_arguments(
                entity.hass, spec, tool_input.tool_args, distinguish_infrastructure=True
            )
        except FunctionValidationInfrastructureError:
            raise
        except HomeAssistantError:
            native = stock_native_implementation(function_tool)
            if native is None or not isinstance(tool_input.tool_args, Mapping):
                raise
            adapted = adapt_native_aliases(native, tool_input.tool_args)
            if adapted == tool_input.tool_args:
                raise
            arguments = await async_validate_function_arguments(
                entity.hass, spec, adapted, distinguish_infrastructure=True
            )
        if (
            function.get("type") == "native"
            and function.get("name") == "get_statistics"
        ):
            # Only argument errors are correctable. Keep exposure checks, SQL,
            # metadata and any backend exceptions behind the execution boundary.
            statistics_request(
                _normalized_statistics_arguments(arguments),
                measurements=function.get("statistics_format") == "measurements",
            )
        if legacy_delay_supported:
            _, legacy_delay = split_legacy_execution_delay(spec, arguments)
            if legacy_delay is not None:
                _delay_as_timedelta(legacy_delay)
    except HomeAssistantError as err:
        return correctable_validation_failure(err)

    if timing is not None:
        del arguments["timing"]
    if (
        function.get("operation") == "search"
        and (family := function.get("type")) in {"archive", "knowledge", "memory"}
        and tool_input.tool_name == runtime_function_tool_name(family, "search")
    ):
        try:
            _require_nonblank_query(
                arguments,
                max_length=MAX_MEMORY_SEARCH_QUERY_CHARACTERS
                if family == "memory"
                else None,
            )
        except ValueError as err:
            return correctable_validation_failure(HomeAssistantError(str(err)))

    return _validated_tool_input(tool_input, arguments), timing


async def _execute_bound(
    entity: Any,
    function_tool: dict[str, Any],
    tool_input: llm.ToolInput,
    llm_context: llm.LLMContext | None,
    exposed_entities: list[dict[str, Any]],
    recovery_state: ToolRecoveryState,
    retained_tool_input: llm.ToolInput,
    timing: ActionTiming | None,
    business_fields: set[str],
    native_preparation: NativePreparation | None,
) -> conversation.ToolResultContent:
    """Execute one prepared call with strict runtime-failure semantics bound."""
    with (
        bind_tool_recovery_state(recovery_state),
        validated_function_call(
            tool_input,
            function_tool.get("spec", {}),
            retained_tool_input=retained_tool_input,
            timing=timing,
            timing_business_inputs={
                key: tool_input.tool_args[key]
                for key in business_fields
                if key in tool_input.tool_args
            },
            native_preparation=native_preparation,
        ),
    ):
        return cast(
            conversation.ToolResultContent,
            await entity._execute_function_tool(
                function_tool, tool_input, llm_context, exposed_entities
            ),
        )


async def _async_execute_with_recovery(
    entity: Any,
    chat_log: conversation.ChatLog,
    pending_tool_calls: list[llm.ToolInput],
    request_function_tools: list[dict[str, Any]],
    function_call_budget: FunctionCallBudget,
    llm_context: llm.LLMContext | None,
    exposed_entities: list[dict[str, Any]],
    function_tools_factory: Callable[[], list[dict[str, Any]]] | None,
    recovery_state: ToolRecoveryState,
    timing_specs: Mapping[str, dict[str, Any]],
    timing_zone: str | None,
    request_config_data: Any,
) -> None:
    """Apply one timing policy before either provider can dispatch a write."""
    request_tools_by_name = _index_tools(request_function_tools)
    preflight: dict[str, _TimingPreflight] = {}
    business_fields: dict[str, set[str]] = {}
    future_calls: dict[str, TimingEffects] = {}
    restrictions = recovery_state.timing_restrictions
    terminal_error: BaseException | None = None
    checked: _TimingPreflight | None
    outcome: ValidationOutcome
    function_tool: dict[str, Any] | None
    try:
        for call in pending_tool_calls:
            tool = request_tools_by_name.get(call.tool_name)
            malformed = recovery_state.malformed_calls.get(call.id)
            if tool is None:
                unmatched, effects = unavailable_action_timing(
                    getattr(entity, "hass", None), call.tool_args
                )
                if malformed is None and not unmatched:
                    continue
                checked = _unmatched_timing_preflight(effects)
            else:
                opted_in = uses_action_timing(tool)
                legacy_delay = supports_legacy_action_delay(tool)
                if malformed is not None or not isinstance(call.tool_args, Mapping):
                    if not (opted_in or legacy_delay):
                        if malformed is not None and not recovery_state.enabled:
                            raise malformed.original
                        continue
                    checked = _unmatched_timing_preflight()
                else:
                    unmatched, accepted, effects = await async_classify_model_timing(
                        entity.hass,
                        tool,
                        call.tool_args,
                        timing_spec=timing_specs.get(call.tool_name)
                        if opted_in
                        else None,
                        legacy_delay=legacy_delay and not opted_in,
                    )
                    if accepted:
                        business_fields[call.id] = accepted
                    if unmatched:
                        checked = _unmatched_timing_preflight(effects)
                    elif (
                        stock_native_implementation(tool)
                        or opted_in
                        or composite_scheduling_mode(tool["function"]) is not None
                        or (legacy_delay and call.tool_args.get("delay") is not None)
                    ):
                        current = _resolve_current_tool(
                            entity, call, request_tools_by_name, function_tools_factory
                        )
                        checked = await _async_preflight_timing_call(
                            entity,
                            current,
                            call,
                            recovery_state,
                            timing_specs,
                            timing_zone,
                            llm_context,
                            exposed_entities,
                        )
                    else:
                        continue
            if malformed is not None:
                recovery_state.pop_malformed(call.id)
            preflight[call.id] = checked
            if isinstance(checked.outcome, CorrectableToolFailure):
                implicit_now = (
                    checked.intent is TimingIntent.IMMEDIATE
                    and tool is not None
                    and stock_native_implementation(tool) is not None
                    and not uses_action_timing(tool)
                )
                if not implicit_now:
                    restrictions.append(
                        TimingRestriction(checked.intent, checked.effects)
                    )
            elif checked.intent in FUTURE_TIMING:
                future_calls[call.id] = checked.effects

        _reject_conflicting_future_calls(preflight, future_calls, restrictions)
        # A queue failure is still possible after preflight. Delay overlapping
        # immediate writes until the applicable future calls have been handled.
        ordered_calls = _order_calls_for_future_admission(
            entity, pending_tool_calls, request_tools_by_name, preflight, future_calls
        )
    except BaseException as err:
        append_unresolved_tool_results(
            chat_log, entity.entity_id, pending_tool_calls, error=err
        )
        raise

    failed_futures: list[TimingAccess] = []
    for tool_input in ordered_calls:
        checked = preflight.get(tool_input.id)
        requested = request_tools_by_name.get(tool_input.tool_name)
        planned_future = bool(
            checked
            and checked.intent in FUTURE_TIMING
            and (
                checked.native_plan
                or (
                    requested is not None
                    and composite_scheduling_mode(requested["function"]) is not None
                )
            )
        )
        try:
            reason = "tool_unavailable"
            if checked and isinstance(checked.outcome, CorrectableToolFailure):
                function_tool = None
                outcome = checked.outcome
                reason = "argument_validation_failed"
            else:
                function_tool = _resolve_current_tool(
                    entity, tool_input, request_tools_by_name, function_tools_factory
                )
                reason = "argument_validation_failed"
                outcome = (
                    checked.outcome
                    if checked
                    else await _async_validate_recoverable_call(
                        entity,
                        function_tool,
                        tool_input,
                        recovery_state,
                        timing_specs,
                        timing_zone,
                    )
                )
            timing_refusal = (
                isinstance(outcome, CorrectableToolFailure) and checked is not None
            )
            clarify = bool(
                checked and (checked.clarify or checked.intent is TimingIntent.UNCLEAR)
            )
            if (
                restrictions
                and not isinstance(outcome, CorrectableToolFailure)
                and (checked is None or checked.intent not in FUTURE_TIMING)
            ):
                assert function_tool is not None
                validated, _ = outcome
                intent = checked.intent if checked else TimingIntent.IMMEDIATE
                effects = _call_access(
                    entity, function_tool, validated.tool_args, checked
                ).writes
                for restriction in restrictions:
                    if conflict := restriction.conflict(intent, effects):
                        outcome = correctable_validation_failure(conflict)
                        timing_refusal = True
                        clarify = True
                        break
            if isinstance(outcome, CorrectableToolFailure):
                record_tool_decision(tool_input, "argument_validation_rejected")
                if not (checked and checked.terminal) and _append_recovery(
                    chat_log, entity, tool_input, outcome, recovery_state
                ):
                    record_tool_decision(tool_input, "recovery_requested")
                    continue
                if timing_refusal:
                    append_unresolved_tool_results(
                        chat_log, entity.entity_id, [tool_input], error=outcome.original
                    )
                    if isinstance(outcome.original, _UnmatchedTimingAction):
                        _forget_unusable_timing_arguments(chat_log, tool_input)
                    if clarify:
                        terminal_error = TimingClarificationRequired()
                    elif terminal_error is None:
                        terminal_error = outcome.original
                    continue
                raise outcome.original
            validated_input, timing = outcome
            assert function_tool is not None
            if (
                not planned_future
                and failed_futures
                and any(
                    _call_access(
                        entity, function_tool, validated_input.tool_args, checked
                    ).depends_on(failed)
                    for failed in failed_futures
                )
            ):
                append_unresolved_tool_results(
                    chat_log,
                    entity.entity_id,
                    [tool_input],
                    error=HomeAssistantError(
                        "Dependent action was held because scheduling could not be confirmed"
                    ),
                )
                continue
            if (
                (timing is not None or (checked and checked.native_plan is not None))
                and request_config_data is not None
                and current_configuration_data(entity) is not request_config_data
            ):
                raise HomeAssistantError(
                    "Function Tool configuration changed during the provider request; the pending tool call was stopped"
                )
            try:
                function_call_budget.claim(tool_input.tool_name)
            except FunctionCallLimitReached:
                if planned_future:
                    assert checked is not None
                    failed_futures.append(TimingAccess(checked.effects))
                record_tool_decision(tool_input, "execution_limit")
                chat_log.async_add_assistant_content_without_tools(
                    _budget_refusal(entity.entity_id, tool_input)
                )
                continue
            reason = "handler_failed"
            tool_result_content = await _execute_bound(
                entity,
                function_tool,
                validated_input,
                llm_context,
                exposed_entities,
                recovery_state,
                tool_input,
                timing,
                business_fields.get(tool_input.id, set()),
                (checked.native_plan or checked.native_refusal) if checked else None,
            )
        except BaseException as err:
            if (
                reason == "handler_failed"
                and planned_future
                and isinstance(err, (HomeAssistantError, OSError))
            ):
                assert checked is not None
                failed_futures.append(TimingAccess(checked.effects))
                append_unresolved_tool_results(
                    chat_log, entity.entity_id, [tool_input], error=err
                )
                if terminal_error is None or isinstance(err, EffectOutcomeUnknown):
                    terminal_error = err
                continue
            if reason != "handler_failed":
                record_tool_decision(tool_input, reason)
            append_unresolved_tool_results(
                chat_log,
                entity.entity_id,
                pending_tool_calls,
                failed_call_id=tool_input.id,
                error=err,
                known_effects=_native_dispatch_outcome(
                    entity, tool_input, checked.native_plan
                )
                if reason == "handler_failed" and checked and checked.native_plan
                else None,
            )
            raise
        chat_log.async_add_assistant_content_without_tools(tool_result_content)
    if terminal_error is not None:
        raise terminal_error


@with_effect_replay_scope
async def async_execute_tool_exchange(
    entity: Any,
    chat_log: conversation.ChatLog,
    pending_tool_calls: list[llm.ToolInput],
    request_function_tools: list[dict[str, Any]],
    function_call_budget: FunctionCallBudget,
    llm_context: llm.LLMContext | None,
    exposed_entities: list[dict[str, Any]],
    *,
    function_tools_factory: Callable[[], list[dict[str, Any]]] | None = None,
    recovery_state: ToolRecoveryState | None = None,
    request_config_data: Any | None = None,
    existing_content_ids: set[int] | None = None,
    timing_specs: Mapping[str, dict[str, Any]] | None = None,
    timing_zone: str | None = None,
) -> None:
    """Execute one provider tool batch while keeping retained history complete."""
    if not pending_tool_calls:
        return
    validate_retained_tool_calls(
        entity,
        chat_log,
        pending_tool_calls,
        request_config_data=request_config_data,
        existing_content_ids=existing_content_ids,
    )
    # No side effect may dispatch until *all* candidate calls have cleared
    # the replay guard. Configured pattern-key membership can launch an isolated
    # regex worker, so canonical comparisons are awaited off the HA event loop.
    try:
        repeated = False
        for call in pending_tool_calls:
            if await async_was_unacknowledged_equivalent(entity, chat_log, call):
                record_tool_decision(call, "replay_blocked")
                repeated = True
                break
    except BaseException as err:
        # The regex comparison can now be cancelled while calls are retained.
        # Nothing in this batch has dispatched: settle pending calls before
        # propagating the original cancellation or validation error.
        append_unresolved_tool_results(
            chat_log, entity.entity_id, pending_tool_calls, error=err
        )
        raise
    if repeated:
        error = EffectReplayBlocked(
            "I blocked a similar request because its prior result was not acknowledged. "
            "Check the result before repeating the command."
        )
        append_unresolved_tool_results(
            chat_log, entity.entity_id, pending_tool_calls, error=error
        )
        raise error
    await _async_execute_with_recovery(
        entity,
        chat_log,
        pending_tool_calls,
        request_function_tools,
        function_call_budget,
        llm_context,
        exposed_entities,
        function_tools_factory,
        recovery_state
        if recovery_state is not None
        else ToolRecoveryState(enabled=False),
        timing_specs or {},
        timing_zone,
        request_config_data,
    )
