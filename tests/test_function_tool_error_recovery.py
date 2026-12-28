"""Safety and protocol coverage for correctable Function Tool recovery."""

from __future__ import annotations

from collections.abc import AsyncIterator
import inspect
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    FUNCTION_GROUP_LOADER_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
    _convert_content_to_param,
    _convert_content_to_responses_param,
    _serialize_response_item,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    FunctionNotFound,
    ParseArgumentsFailed,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    MalformedToolArguments,
    ToolRecoveryState,
    bind_tool_recovery_state,
    correctable_validation_failure,
    recovery_tool_result,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.request import (
    CONTINUE_CONVERSATION_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.tool_exchange import (
    async_execute_tool_exchange,
)
from custom_components.extended_openai_conversation_responses.tool_replay_guard import (
    replay_safety,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm


def test_stream_transformer_contract_does_not_expose_recovery_state() -> None:
    """Keep request-local recovery out of the long-standing transformer call API."""
    assert "recovery_state" not in inspect.signature(
        ExtendedOpenAIBaseLLMEntity._transform_chat_stream
    ).parameters
    assert "recovery_state" not in inspect.signature(
        ExtendedOpenAIBaseLLMEntity._transform_responses_stream
    ).parameters


class FakeStream:
    """Small async iterator accepted by both provider stream transformers."""

    def __init__(self, items: list[Any]) -> None:
        self.items = items

    async def __aiter__(self) -> AsyncIterator[Any]:
        for item in self.items:
            yield item


def _chat_log(hass: Any) -> conversation.ChatLog:
    chat_log = conversation.ChatLog(hass, "recovery-test")
    chat_log.content[0] = conversation.SystemContent(content="Be helpful")
    chat_log.async_add_user_content(conversation.UserContent(content="Do it"))
    return chat_log


def _call(call_id: str, name: str, arguments: dict[str, Any] | None = None) -> llm.ToolInput:
    return llm.ToolInput(
        id=call_id,
        tool_name=name,
        tool_args=arguments or {},
        external=True,
    )


def _retain_calls(
    chat_log: conversation.ChatLog, calls: list[llm.ToolInput]
) -> None:
    chat_log.async_add_assistant_content_without_tools(
        conversation.AssistantContent(
            agent_id="conversation.recovery",
            tool_calls=calls,
        )
    )


def _tool(
    name: str,
    *,
    parameters: dict[str, Any] | None = None,
    function_type: str = "service",
    function: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if function is None:
        function = {"type": function_type}
        if function_type == "service":
            function["service"] = f"test.{name}"
    return {
        "spec": {
            "name": name,
            "description": f"Test {name}",
            "parameters": parameters
            or {"type": "object", "properties": {}, "additionalProperties": False},
        },
        "function": function,
    }


def _entity(hass: Any) -> Any:
    return SimpleNamespace(
        hass=hass,
        entity_id="conversation.recovery",
        _execute_function_tool=AsyncMock(),
    )


def _result(entity: Any, tool_input: llm.ToolInput, value: Any = "ok") -> Any:
    from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
        make_tool_result_content,
    )

    return make_tool_result_content(
        agent_id=entity.entity_id,
        tool_call_id=tool_input.id,
        tool_name=tool_input.tool_name,
        tool_result={"result": value},
    )


def _results(chat_log: conversation.ChatLog) -> list[conversation.ToolResultContent]:
    return [
        content
        for content in chat_log.content
        if isinstance(content, conversation.ToolResultContent)
    ]


async def test_corrected_retry_can_execute_with_one_execution_slot(hass) -> None:
    tool = _tool("action", parameters={"type": "object", "properties": {"required": {"type": "string"}}, "required": ["required"]})
    chat_log = _chat_log(hass)
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)
    budget = FunctionCallBudget(1)
    invalid = _call("invalid", "action")
    _retain_calls(chat_log, [invalid])
    await async_execute_tool_exchange(entity, chat_log, [invalid], [tool], budget, None, [], recovery_state=state)
    corrected = _call("corrected", "action", {"required": "valid"})
    _retain_calls(chat_log, [corrected])
    entity._execute_function_tool.return_value = _result(entity, corrected)
    await async_execute_tool_exchange(entity, chat_log, [corrected], [tool], budget, None, [], recovery_state=state)
    entity._execute_function_tool.assert_awaited_once()
    assert budget.used == 1


async def test_replay_rejection_retains_matching_error_result(hass) -> None:
    from custom_components.extended_openai_conversation_responses.tool_replay_guard import (
        _signature,
    )
    entity = _entity(hass)
    chat_log = _chat_log(hass)
    call = _call("new-id", "action")
    replay_safety(entity).schemas = {chat_log.conversation_id: {_signature(call): {}}}
    _retain_calls(chat_log, [call])
    with pytest.raises(HomeAssistantError, match="not acknowledged"):
        await async_execute_tool_exchange(entity, chat_log, [call], [_tool("action")], FunctionCallBudget(1), None, [])
    assert _results(chat_log)[0].tool_call_id == call.id
    entity._execute_function_tool.assert_not_awaited()


async def test_duplicate_id_rejection_removes_only_new_occurrence(hass) -> None:
    entity = _entity(hass)
    chat_log = _chat_log(hass)
    original = _call("same-id", "action")
    _retain_calls(chat_log, [original])
    chat_log.async_add_assistant_content_without_tools(_result(entity, original))
    duplicate = _call("same-id", "action")
    _retain_calls(chat_log, [duplicate])
    with pytest.raises(HomeAssistantError, match="completed tool call id"):
        await async_execute_tool_exchange(entity, chat_log, [duplicate], [_tool("action")], FunctionCallBudget(1), None, [])
    retained = [call for content in chat_log.content if isinstance(content, conversation.AssistantContent) for call in content.tool_calls or []]
    assert retained == [original]
    assert len(_results(chat_log)) == 1


async def test_duplicate_batch_cleanup_covers_separate_assistant_entries(hass):
    entity = _entity(hass)
    chat_log = _chat_log(hass)
    originals = [_call("original-a", "action"), _call("original-b", "action")]
    for original in originals:
        _retain_calls(chat_log, [original])
        chat_log.async_add_assistant_content_without_tools(_result(entity, original))
    duplicates = [_call(original.id, "action") for original in originals]
    for duplicate in duplicates:
        _retain_calls(chat_log, [duplicate])
    with pytest.raises(HomeAssistantError, match="completed tool call id"):
        await async_execute_tool_exchange(entity, chat_log, duplicates, [_tool("action")], FunctionCallBudget(2), None, [])
    retained = [call for content in chat_log.content if isinstance(content, conversation.AssistantContent) for call in content.tool_calls or []]
    assert retained == originals


async def test_skipped_calls_do_not_enter_replay_ledger(hass) -> None:
    from custom_components.extended_openai_conversation_responses.tool_replay_guard import remember_unacknowledged_calls, async_was_unacknowledged_equivalent
    from custom_components.extended_openai_conversation_responses.tool_exchange import append_unresolved_tool_results
    entity = _entity(hass)
    chat_log = _chat_log(hass)
    existing = {id(content) for content in chat_log.content}
    failed, skipped = _call("failed", "first"), _call("skipped", "second")
    _retain_calls(chat_log, [failed, skipped])
    from custom_components.extended_openai_conversation_responses.tool_replay_guard import record_dispatch
    record_dispatch(entity, failed)
    append_unresolved_tool_results(chat_log, entity.entity_id, [failed, skipped], failed_call_id=failed.id, error=HomeAssistantError("failed"))
    remember_unacknowledged_calls(entity, chat_log, existing)
    assert await async_was_unacknowledged_equivalent(entity, chat_log, failed)
    assert not await async_was_unacknowledged_equivalent(entity, chat_log, skipped)


async def test_synthetic_failure_without_dispatch_does_not_block_retry(hass) -> None:
    from custom_components.extended_openai_conversation_responses.tool_replay_guard import remember_unacknowledged_calls, async_was_unacknowledged_equivalent
    from custom_components.extended_openai_conversation_responses.tool_exchange import append_unresolved_tool_results
    entity = _entity(hass)
    chat_log = _chat_log(hass)
    call = _call("synthetic", "action")
    _retain_calls(chat_log, [call])
    append_unresolved_tool_results(chat_log, entity.entity_id, [call], error=HomeAssistantError("stream aborted before dispatch"))
    remember_unacknowledged_calls(entity, chat_log, set())
    assert not await async_was_unacknowledged_equivalent(entity, chat_log, call)


@pytest.mark.parametrize(
    ("parameters", "arguments", "expected_text"),
    [
        (
            {
                "type": "object",
                "properties": {"entity_id": {"type": "string"}},
                "required": ["entity_id"],
                "additionalProperties": False,
            },
            {},
            "Missing required function input",
        ),
        (
            {
                "type": "object",
                "properties": {"level": {"type": "integer"}},
                "required": ["level"],
                "additionalProperties": False,
            },
            {"level": "not-a-number"},
            "must be integer",
        ),
        (
            {
                "type": "object",
                "properties": {"level": {"type": "integer", "minimum": 1, "maximum": 10}},
                "required": ["level"],
                "additionalProperties": False,
            },
            {"level": 20},
            "must be at most 10",
        ),
        (
            {
                "type": "object",
                "properties": {"mode": {"type": "string", "pattern": "^(on|off)$"}},
                "required": ["mode"],
                "additionalProperties": False,
            },
            {"mode": "maybe"},
            "does not match",
        ),
    ],
)
async def test_pre_dispatch_argument_failures_are_recoverable(
    hass,
    parameters: dict[str, Any],
    arguments: dict[str, Any],
    expected_text: str,
) -> None:
    tool = _tool("action", parameters=parameters)
    call = _call("call-1", "action", arguments)
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)
    budget = FunctionCallBudget(3)

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [call],
        [tool],
        budget,
        None,
        [],
        recovery_state=state,
    )

    entity._execute_function_tool.assert_not_awaited()
    assert budget.used == 0
    assert state.used == 1
    result = tool_result_data(_results(chat_log)[0])["result"]
    assert result["reason"] == "correctable_tool_error"
    assert result["stage"] == "pre_dispatch_validation"
    assert expected_text in result["error"]


async def test_disabled_recovery_validates_without_consuming_execution_slots(hass) -> None:
    """Opting out must not insert local pre-dispatch recovery behavior."""
    tool = _tool(
        "action",
        parameters={
            "type": "object",
            "properties": {"entity_id": {"type": "string"}},
            "required": ["entity_id"],
            "additionalProperties": False,
        },
    )
    call = _call("call-1", "action", {})
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    entity._execute_function_tool.return_value = _result(entity, call, {"status": "legacy"})

    budget = FunctionCallBudget(2)
    with pytest.raises(HomeAssistantError, match="Missing required function input"):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            [call],
            [tool],
            budget,
            None,
            [],
            recovery_state=ToolRecoveryState(enabled=False),
        )

    entity._execute_function_tool.assert_not_awaited()
    assert budget.used == 0


async def test_normal_function_budget_applies_before_execution(hass) -> None:
    tool = _tool(
        "action",
        parameters={
            "type": "object",
            "properties": {"required": {"type": "string"}},
            "required": ["required"],
            "additionalProperties": False,
        },
    )
    call = _call("call-1", "action", {"required": "valid"})
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [call],
        [tool],
        FunctionCallBudget(0),
        None,
        [],
        recovery_state=state,
    )

    assert state.used == 0
    entity._execute_function_tool.assert_not_awaited()
    assert tool_result_data(_results(chat_log)[0])["result"]["status"] == "not_executed"


async def test_recovery_limit_fails_closed_without_dispatch(hass) -> None:
    tool = _tool(
        "action",
        parameters={
            "type": "object",
            "properties": {"required": {"type": "string"}},
            "required": ["required"],
            "additionalProperties": False,
        },
    )
    calls = [_call(f"call-{index}", "action") for index in range(1, 4)]
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, calls)
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True, limit=2)

    with pytest.raises(HomeAssistantError, match="Missing required function input"):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            calls,
            [tool],
            FunctionCallBudget(3),
            None,
            [],
            recovery_state=state,
        )

    entity._execute_function_tool.assert_not_awaited()
    assert state.used == 2
    results = _results(chat_log)
    assert [result.tool_call_id for result in results] == ["call-1", "call-2", "call-3"]
    assert [tool_result_data(result)["result"].get("reason") for result in results[:2]] == [
        "correctable_tool_error",
        "correctable_tool_error",
    ]
    assert tool_result_data(results[2])["result"]["status"] == "error"


async def test_post_dispatch_home_assistant_error_is_not_recovered(hass) -> None:
    tool = _tool("action")
    call = _call("call-1", "action")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    entity._execute_function_tool.side_effect = HomeAssistantError("service failed")
    state = ToolRecoveryState(enabled=True)

    with pytest.raises(HomeAssistantError, match="service failed"):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            [call],
            [tool],
            FunctionCallBudget(2),
            None,
            [],
            recovery_state=state,
        )

    assert state.used == 0
    entity._execute_function_tool.assert_awaited_once()
    result = tool_result_data(_results(chat_log)[0])["result"]
    assert result["status"] == "error"
    assert result.get("reason") != "correctable_tool_error"


async def test_unknown_runtime_exception_is_not_recovered(hass) -> None:
    tool = _tool("action")
    call = _call("call-1", "action")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    entity._execute_function_tool.side_effect = RuntimeError("unknown internal failure")
    state = ToolRecoveryState(enabled=True)

    with pytest.raises(RuntimeError, match="unknown internal failure"):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            [call],
            [tool],
            FunctionCallBudget(2),
            None,
            [],
            recovery_state=state,
        )

    assert state.used == 0


async def test_live_tool_disappearance_remains_fail_fast(hass) -> None:
    """Availability filtering can encode security state, so it is never auto-recovery."""
    tool = _tool("action")
    call = _call("call-1", "action")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)

    with pytest.raises(FunctionNotFound):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            [call],
            [tool],
            FunctionCallBudget(2),
            None,
            [],
            function_tools_factory=lambda: [],
            recovery_state=state,
        )

    assert state.used == 0
    entity._execute_function_tool.assert_not_awaited()


async def test_ha_llm_tool_runtime_failure_is_not_recovered(hass) -> None:
    reference = {
        "type": "ha_llm",
        "source_type": "platform",
        "source_id": "test",
        "api_id": "assist",
        "tool_name": "do_thing",
    }
    tool = _tool("ha_saved", function=reference)
    call = _call("call-ha", "ha_saved")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    entity._execute_function_tool.side_effect = HomeAssistantError("permission denied")
    state = ToolRecoveryState(enabled=True)

    with pytest.raises(HomeAssistantError, match="permission denied"):
        await async_execute_tool_exchange(
            entity,
            chat_log,
            [call],
            [tool],
            FunctionCallBudget(2),
            None,
            [],
            recovery_state=state,
        )

    assert state.used == 0
    assert tool_result_data(_results(chat_log)[0])["result"]["status"] == "error"


async def test_integration_owned_tool_schema_failure_can_recover_before_dispatch(hass) -> None:
    tool = _tool(
        "knowledge_search",
        parameters={
            "type": "object",
            "properties": {"query": {"type": "string", "minLength": 1}},
            "required": ["query"],
            "additionalProperties": False,
        },
        function={"type": "knowledge", "operation": "search"},
    )
    call = _call("call-k", "knowledge_search")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [call],
        [tool],
        FunctionCallBudget(2),
        None,
        [],
        recovery_state=state,
    )

    entity._execute_function_tool.assert_not_awaited()
    assert tool_result_data(_results(chat_log)[0])["result"]["code"] == "invalid_arguments"


async def test_delayed_tool_invalid_delay_is_rejected_before_scheduling(hass) -> None:
    tool = _tool(
        "delayed_action",
        parameters={
            "type": "object",
            "properties": {
                "delay": {
                    "type": "object",
                    "properties": {"seconds": {"type": "integer", "minimum": 0}},
                    "required": ["seconds"],
                    "additionalProperties": False,
                }
            },
            "required": ["delay"],
            "additionalProperties": False,
        },
    )
    call = _call("call-delay", "delayed_action", {"delay": {"seconds": "later"}})
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [call])
    entity = _entity(hass)
    state = ToolRecoveryState(enabled=True)

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [call],
        [tool],
        FunctionCallBudget(2),
        None,
        [],
        recovery_state=state,
    )

    entity._execute_function_tool.assert_not_awaited()
    assert tool_result_data(_results(chat_log)[0])["result"]["stage"] == "pre_dispatch_validation"


async def test_successful_serial_sibling_is_never_replayed(hass) -> None:
    first = _tool("first")
    second = _tool(
        "second",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
    )
    first_call = _call("call-1", "first")
    second_call = _call("call-2", "second")
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [first_call, second_call])
    entity = _entity(hass)

    async def execute(
        _tool_definition: dict[str, Any],
        tool_input: llm.ToolInput,
        _context: Any,
        _entities: list[dict[str, Any]],
    ) -> Any:
        return _result(entity, tool_input)

    entity._execute_function_tool.side_effect = execute
    state = ToolRecoveryState(enabled=True)

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [first_call, second_call],
        [first, second],
        FunctionCallBudget(3),
        None,
        [],
        recovery_state=state,
    )

    assert entity._execute_function_tool.await_count == 1
    assert entity._execute_function_tool.await_args.args[1].id == "call-1"
    assert [result.tool_call_id for result in _results(chat_log)] == ["call-1", "call-2"]


async def test_read_only_sibling_executes_once_when_previous_call_is_malformed(hass) -> None:
    from custom_components.extended_openai_conversation_responses.built_in_functions import (
        built_in_function_catalog,
    )

    first = _tool("history", function={"type": "native", "name": "get_history"})
    second = next(
        entry["tool"]
        for entry in built_in_function_catalog()
        if entry["implementation"] == "get_statistics"
    )
    first_call = _call("call-1", "history")
    arguments = {
        "statistic_ids": ["sensor.study_temperature"],
        "start_time": "2026-03-29T00:00:00Z",
        "end_time": "2026-03-30T00:00:00+01:00",
    }
    second_call = _call("call-2", second["spec"]["name"], arguments)
    chat_log = _chat_log(hass)
    _retain_calls(chat_log, [first_call, second_call])
    entity = _entity(hass)
    entity._execute_function_tool.return_value = _result(entity, second_call)
    state = ToolRecoveryState(enabled=True)
    state.remember_malformed(first_call.id, "{")

    await async_execute_tool_exchange(
        entity,
        chat_log,
        [first_call, second_call],
        [first, second],
        FunctionCallBudget(2),
        None,
        [],
        recovery_state=state,
    )

    entity._execute_function_tool.assert_awaited_once()
    assert entity._execute_function_tool.await_args.args[1].id == "call-2"
    assert entity._execute_function_tool.await_args.args[1].tool_args == arguments
    results = _results(chat_log)
    assert [result.tool_call_id for result in results] == ["call-1", "call-2"]
    assert tool_result_data(results[0])["result"]["code"] == "invalid_json"


def _response_event(event_type: str, **kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(type=event_type, **kwargs)


def _response_completed() -> SimpleNamespace:
    return _response_event(
        "response.completed",
        response=SimpleNamespace(usage=SimpleNamespace(input_tokens=1, output_tokens=1)),
    )


@pytest.mark.parametrize("raw", ["{", '{"value":1,"value":2}', '{"nested":[{"x":1,"x":2}]}'])
async def test_responses_malformed_arguments_are_retained_only_when_enabled(hass, raw) -> None:
    item = SimpleNamespace(
        type="function_call",
        call_id="bad-response",
        name="action",
        arguments=raw,
    )
    stream = FakeStream(
        [
            _response_event("response.output_item.added", item=item),
            _response_event("response.output_item.done", item=item),
            _response_completed(),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    state = ToolRecoveryState(enabled=True)

    with bind_tool_recovery_state(state):
        deltas = [
            delta
            async for delta in entity._transform_responses_stream(_chat_log(hass), stream)
        ]
    tool_input = next(delta["tool_calls"][0] for delta in deltas if "tool_calls" in delta)
    assert isinstance(tool_input.tool_args, MalformedToolArguments)
    assert state.pop_malformed(tool_input.id) is not None

    disabled_stream = FakeStream(
        [
            _response_event("response.output_item.added", item=item),
            _response_event("response.output_item.done", item=item),
        ]
    )
    with bind_tool_recovery_state(ToolRecoveryState(False)):
        with pytest.raises(ParseArgumentsFailed):
            _ = [
                delta
                async for delta in entity._transform_responses_stream(
                    _chat_log(hass), disabled_stream
                )
            ]


@pytest.mark.parametrize("raw", ["{", '{"value":1,"value":2}', '{"nested":[{"x":1,"x":2}]}'])
async def test_chat_completions_malformed_arguments_are_retained_when_enabled(hass, raw) -> None:
    delta = SimpleNamespace(
        content=None,
        refusal=None,
        tool_calls=[
            SimpleNamespace(
                index=0,
                id="bad-chat",
                function=SimpleNamespace(name="action", arguments=raw),
            )
        ],
    )
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason="tool_calls")],
        usage=None,
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    state = ToolRecoveryState(enabled=True)

    with bind_tool_recovery_state(state):
        deltas = [
            item
            async for item in entity._transform_chat_stream(
                _chat_log(hass), FakeStream([chunk])
            )
        ]
    tool_input = next(item["tool_calls"][0] for item in deltas if "tool_calls" in item)
    assert isinstance(tool_input.tool_args, MalformedToolArguments)
    assert state.pop_malformed(tool_input.id) is not None


@pytest.mark.parametrize("name", [CONTINUE_CONVERSATION_TOOL_NAME, FUNCTION_GROUP_LOADER_TOOL_NAME])
@pytest.mark.parametrize("api_mode", ["chat", "responses"])
async def test_malformed_internal_call_is_never_admitted(hass, name, api_mode):
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    raw = '{"groups":["first"],"groups":["second"]}'
    if api_mode == "chat":
        call = SimpleNamespace(
            index=0, id="bad-call", function=SimpleNamespace(name=name, arguments=raw)
        )
        choice = SimpleNamespace(
            delta=SimpleNamespace(tool_calls=[call]), finish_reason="tool_calls"
        )
        frames = [SimpleNamespace(choices=[choice], usage=None)]
        transform = entity._transform_chat_stream
    else:
        call = SimpleNamespace(
            type="function_call", call_id="bad-call", name=name, arguments=raw
        )
        frames = [_response_event("response.output_item.done", item=call), _response_completed()]
        transform = entity._transform_responses_stream
    emitted = []
    with bind_tool_recovery_state(ToolRecoveryState(True)), pytest.raises(ParseArgumentsFailed):
        async for delta in transform(_chat_log(hass), FakeStream(frames)):
            emitted.append(delta)
    assert all("tool_calls" not in delta for delta in emitted)


@pytest.mark.parametrize("arguments", ["", "  \n\t"])
@pytest.mark.parametrize("api_mode", ["chat", "responses"])
async def test_provider_blank_arguments_are_empty_objects_with_recovery_off(
    hass, arguments: str, api_mode: str
) -> None:
    """Parameterless provider calls work without enabling error recovery."""
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    if api_mode == "chat":
        call_delta = SimpleNamespace(
            index=0,
            id="blank-call",
            function=SimpleNamespace(
                name="start_fresh_conversation", arguments=arguments
            ),
        )
        chunk = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None, refusal=None, tool_calls=[call_delta]
                    ),
                    finish_reason="tool_calls",
                )
            ],
            usage=None,
        )
        stream = FakeStream([chunk])
    else:
        item = SimpleNamespace(
            type="function_call",
            call_id="blank-call",
            name="start_fresh_conversation",
            arguments=arguments,
        )
        stream = FakeStream(
            [
                _response_event("response.output_item.added", item=item),
                _response_event("response.output_item.done", item=item),
                _response_completed(),
            ]
        )
    with bind_tool_recovery_state(ToolRecoveryState(enabled=False)):
        deltas = [
            delta
            async for delta in (
                entity._transform_chat_stream(_chat_log(hass), stream)
                if api_mode == "chat"
                else entity._transform_responses_stream(_chat_log(hass), stream)
            )
        ]
    call = next(delta["tool_calls"][0] for delta in deltas if "tool_calls" in delta)
    assert call.tool_args == {}
    assert call.id == "blank-call"


def test_blank_arguments_do_not_bypass_required_function_parameters() -> None:
    """The normal Function Tool validator still refuses missing required fields."""
    from custom_components.extended_openai_conversation_responses.function_execution import (
        validate_function_arguments,
    )

    spec = {
        "name": "requires_target",
        "parameters": {
            "type": "object",
            "properties": {"target": {"type": "string"}},
            "required": ["target"],
            "additionalProperties": False,
        },
    }
    with pytest.raises(HomeAssistantError, match="Missing required function input"):
        validate_function_arguments(spec, {})


@pytest.mark.parametrize(
    "converter", [_convert_content_to_param, _convert_content_to_responses_param]
)
@pytest.mark.parametrize(
    ("raw", "wire"), [("{", "{"), ('{"x":"\ud800"}', r'{"x":"\ud800"}')]
)
def test_malformed_arguments_replay_raw_provider_text_in_both_protocols(
    hass, converter, raw, wire
) -> None:
    arguments = MalformedToolArguments(raw)
    call = llm.ToolInput(
        id="bad-1",
        tool_name="action",
        tool_args=arguments,
        external=True,
    )
    content = [
        conversation.AssistantContent(
            agent_id="conversation.recovery", tool_calls=[call]
        )
    ]

    serialized = converter(content)
    if converter is _convert_content_to_param:
        assert serialized[0]["tool_calls"][0]["function"]["arguments"] == wire
    else:
        assert serialized[0]["arguments"] == wire
        native = {"type": "function_call", "call_id": call.id, "arguments": raw}
        assert _serialize_response_item(native)["arguments"] == wire
        assert native["arguments"] == raw
    assert arguments.raw == raw


def test_recovery_error_text_is_bounded(hass) -> None:
    call = _call("call-1", "action")
    failure = correctable_validation_failure(HomeAssistantError("x" * 2000))
    result = recovery_tool_result("conversation.recovery", call, failure)
    error = tool_result_data(result)["result"]["error"]
    assert len(error) <= 320
    assert "Traceback" not in error


async def test_batch_cancellation_closes_each_outstanding_call_once(hass):
    import asyncio

    entity = _entity(hass)
    chat = _chat_log(hass)
    calls = [_call("a", "first"), _call("b", "second")]
    _retain_calls(chat, calls)
    entity._execute_function_tool.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await async_execute_tool_exchange(
            entity,
            chat,
            calls,
            [_tool("first"), _tool("second")],
            FunctionCallBudget(2),
            None,
            [],
        )
    entity._execute_function_tool.assert_awaited_once()
    results = _results(chat)
    assert [item.tool_call_id for item in results] == ["a", "b"]
    assert [tool_result_data(item)["result"]["status"] for item in results] == [
        "error",
        "skipped",
    ]


async def test_long_private_tool_error_is_sanitized_in_retained_history(hass):
    from custom_components.extended_openai_conversation_responses.tool_exchange import (
        _MAX_ERROR_TEXT,
    )

    entity = _entity(hass)
    chat = _chat_log(hass)
    call = _call("a", "first")
    _retain_calls(chat, [call])
    entity._execute_function_tool.side_effect = HomeAssistantError(
        "invalid input " * 100
    )
    with pytest.raises(HomeAssistantError):
        await async_execute_tool_exchange(
            entity, chat, [call], [_tool("first")], FunctionCallBudget(1), None, []
        )
    error = tool_result_data(_results(chat)[0])["result"]["error"]
    assert len(error) <= _MAX_ERROR_TEXT
    assert "invalid input" not in error
    assert "Function execution failed" in error


def test_forgetting_bad_timing_preserves_other_calls_and_drops_stale_native_data(hass):
    from custom_components.extended_openai_conversation_responses.tool_exchange import (
        _forget_unusable_timing_arguments,
    )

    chat = _chat_log(hass)
    good = _call("first", "first", {"name": "kitchen"})
    bad = llm.ToolInput(
        id="bad",
        tool_name="second",
        tool_args=MalformedToolArguments("{"),
        external=True,
    )
    chat.async_add_assistant_content_without_tools(
        conversation.AssistantContent(
            agent_id="conversation.recovery",
            tool_calls=[good, bad],
            native=SimpleNamespace(call_id=bad.id),
        )
    )
    _forget_unusable_timing_arguments(chat, bad)
    message = chat.content[-1]
    assert message.native is None
    first, second = message.tool_calls
    assert first is good and first.tool_args == {"name": "kitchen"}
    assert second.id == bad.id and second.tool_name == bad.tool_name
    assert type(second.tool_args) is dict and second.tool_args == {}


@pytest.mark.parametrize("delay", ["soon", {"weeks": 2}, {"seconds": 1}])
def test_bad_legacy_delay_cannot_be_ordered_as_immediate(delay):
    from custom_components.extended_openai_conversation_responses.tool_exchange import (
        TimingIntent,
        _legacy_timing_intent,
    )

    spec = {
        "parameters": {
            "properties": {
                "delay": {
                    "type": "object",
                    "properties": {"seconds": {"type": "integer"}},
                }
            }
        }
    }
    assert _legacy_timing_intent(spec, {"delay": delay}) == TimingIntent.DELAY
    assert (
        _legacy_timing_intent(spec, {"delay": {"seconds": 0}}) == TimingIntent.IMMEDIATE
    )
