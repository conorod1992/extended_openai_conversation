"""Tests for the Extended OpenAI AI Task platform."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from openai import OpenAIError
import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    ai_task as ai_task_platform,
)
from homeassistant.components import ai_task, conversation
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.json import json_bytes
from tests.malformed_json_corpus import DUPLICATE_JSON_KEYS, NONFINITE_JSON_NUMBERS


def _subentry(
    subentry_id: str = "task-1", *, subentry_type: str = "ai_task_data"
) -> SimpleNamespace:
    return SimpleNamespace(
        subentry_id=subentry_id,
        subentry_type=subentry_type,
        title="AI Task",
        data={},
    )


def _entity() -> ai_task_platform.ExtendedOpenAITaskEntity:
    return ai_task_platform.ExtendedOpenAITaskEntity(
        cast(Any, SimpleNamespace(data={}, runtime_data=object())),
        cast(Any, _subentry()),
    )


@pytest.mark.parametrize(
    ("result", "valid"),
    [
        ({"items": [{"duration": 2.0}, {"duration": None}]}, True),
        ({"items": [{"duration": float("nan")}]}, False),
        ({"items": (float("inf"),)}, False),
        ({"items": {float("-inf")}}, False),
    ],
)
def test_validated_ai_task_result_rejects_nonfinite_numbers(result, valid):
    if valid:
        ai_task_platform._require_serializable_response(result)
    else:
        with pytest.raises(HomeAssistantError, match="cannot be returned as Home Assistant JSON"):
            ai_task_platform._require_serializable_response(result)


@pytest.mark.parametrize(
    ("identifier", "serializable"),
    [
        (-(2**63) - 1, False),
        (-(2**63), True),
        (2**64 - 1, True),
        (2**64, False),
    ],
)
async def test_structured_task_checks_home_assistant_integer_limits(
    monkeypatch, identifier, serializable
):
    entity = _entity()
    task = ai_task.GenDataTask(
        name="Read an identifier",
        instructions="Extract the numeric identifier",
        structure=vol.Schema({vol.Required("identifier"): int}),
    )
    chat_log = SimpleNamespace(llm_api=None, content=[], conversation_id="task")

    async def respond(log, *, structure_schema, **kwargs):
        assert structure_schema["properties"]["identifier"]["type"] == "integer"
        log.content.append(
            conversation.AssistantContent(
                agent_id="task", content=f'{{"identifier": {identifier}}}'
            )
        )

    monkeypatch.setattr(entity, "_async_handle_chat_log", respond)
    if serializable:
        result = await entity._async_generate_data(task, chat_log)
        assert result.data == {"identifier": identifier}
        assert str(identifier).encode() in json_bytes(result.as_dict())
    else:
        with pytest.raises(HomeAssistantError, match="cannot be returned") as error:
            await entity._async_generate_data(task, chat_log)
        assert str(identifier) not in str(error.value)


@pytest.mark.parametrize("literal", NONFINITE_JSON_NUMBERS)
def test_structured_task_rejects_nonfinite_json(literal):
    with pytest.raises(HomeAssistantError, match="Error with structured response"):
        ai_task_platform.parse_ai_task_structured_response(f'{{"value": {literal}}}')


@pytest.mark.parametrize("payload", (r'{"value":"\ud800"}', *DUPLICATE_JSON_KEYS))
def test_structured_task_rejects_malformed_json_values(payload):
    with pytest.raises(HomeAssistantError, match="Error with structured response"):
        ai_task_platform.parse_ai_task_structured_response(payload)


def test_structured_task_accepts_unicode_pairs():
    parse = ai_task_platform.parse_ai_task_structured_response
    assert parse(r'{"value":"\ud83d\ude00"}') == {"value": "😀"}


@pytest.mark.asyncio
async def test_setup_entry_adds_only_ai_task_subentries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[str] = []
    added: list[tuple[list[object], str]] = []

    def fake_entity(_entry: object, subentry: SimpleNamespace) -> object:
        created.append(subentry.subentry_id)
        return SimpleNamespace(subentry_id=subentry.subentry_id)

    monkeypatch.setattr(ai_task_platform, "ExtendedOpenAITaskEntity", fake_entity)
    entry = SimpleNamespace(
        subentries={
            "conversation": _subentry("conversation", subentry_type="conversation"),
            "task": _subentry("task"),
        }
    )

    await ai_task_platform.async_setup_entry(
        cast(Any, SimpleNamespace()),
        cast(Any, entry),
        lambda entities, *, config_subentry_id: added.append(
            (list(entities), config_subentry_id)
        ),
    )

    assert created == ["task"]
    assert len(added) == 1
    assert added[0][1] == "task"
    assert added[0][0][0].subentry_id == "task"


def test_entity_advertises_generate_data_and_attachment_features() -> None:
    entity = _entity()

    assert entity.unique_id == "task-1"
    assert entity.supported_features == (
        ai_task.AITaskEntityFeature.GENERATE_DATA
        | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS
    )


@pytest.mark.asyncio
async def test_generate_plain_data_without_llm_api_uses_empty_tool_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity()
    handled: dict[str, Any] = {}

    async def fake_handle(_chat_log: object, **kwargs: Any) -> None:
        handled.update(kwargs)

    monkeypatch.setattr(entity, "_async_handle_chat_log", fake_handle)
    chat_log = SimpleNamespace(
        llm_api=None,
        content=[conversation.AssistantContent(agent_id="agent", content="plain text")],
        conversation_id="conversation-1",
    )
    task = SimpleNamespace(name="plain", structure=None)

    result = await entity._async_generate_data(cast(Any, task), cast(Any, chat_log))

    assert handled["function_tools"] == []
    assert handled["exposed_entities"] == []
    assert handled["llm_context"] is None
    assert handled["structure_name"] == "plain"
    assert result.conversation_id == "conversation-1"
    assert result.data == "plain text"


@pytest.mark.asyncio
async def test_generate_structured_data_preserves_caller_api_and_serializer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity()
    llm_context = object()
    caller_api = SimpleNamespace(llm_context=llm_context, custom_serializer=None)
    snapshot = object()
    tools = [{"spec": {"name": "caller_tool"}}]
    provided: dict[str, Any] = {}
    handled: dict[str, Any] = {}

    monkeypatch.setattr(
        ai_task_platform,
        "caller_api_tools",
        lambda api: (snapshot, tools) if api is caller_api else AssertionError(),
    )

    async def fake_provide_llm_data(**kwargs: Any) -> None:
        provided.update(kwargs)
        chat_log.llm_api = None

    async def fake_handle(_chat_log: object, **kwargs: Any) -> None:
        handled.update(kwargs)
        chat_log.content.append(
            conversation.AssistantContent(agent_id="agent", content='{"answer": "ok"}')
        )

    chat_log = SimpleNamespace(
        llm_api=caller_api,
        content=[],
        conversation_id="conversation-2",
        async_provide_llm_data=fake_provide_llm_data,
    )
    monkeypatch.setattr(entity, "_async_handle_chat_log", fake_handle)
    monkeypatch.setattr(
        ai_task_platform,
        "tool_snapshot_scope",
        lambda current: (
            pytest.MonkeyPatch.context() if current is snapshot else AssertionError()
        ),
    )

    structure = vol.Schema({vol.Required("answer"): str})
    task = SimpleNamespace(name="structured", structure=structure)
    result = await entity._async_generate_data(cast(Any, task), cast(Any, chat_log))

    assert provided["llm_context"] is llm_context
    assert provided["user_llm_prompt"] == ai_task_platform.DEFAULT_SYSTEM_PROMPT
    assert chat_log.llm_api is caller_api
    assert handled["function_tools"] is tools
    assert handled["llm_context"] is llm_context
    assert handled["structure_name"] == "structured"
    assert handled["structure"] is structure
    assert result.data == {"answer": "ok"}


@pytest.mark.asyncio
async def test_generate_provider_error_records_failure_and_reauthentication(
    hass: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entity = _entity()
    entity._hass = hass
    error = OpenAIError("provider failed")
    calls: list[tuple[str, object]] = []

    async def fail_handle(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(entity, "_async_handle_chat_log", fail_handle)
    monkeypatch.setattr(
        ai_task_platform,
        "request_reauthentication",
        lambda _hass, entry, err: calls.append(("reauth", err)),
    )
    monkeypatch.setattr(
        ai_task_platform,
        "record_current_provider_failure",
        lambda err: calls.append(("record", err)),
    )
    monkeypatch.setattr(
        ai_task_platform,
        "log_provider_failure",
        lambda *args: calls.append(("log", args[-1])),
    )
    chat_log = SimpleNamespace(
        llm_api=None,
        content=[],
        conversation_id="conversation-3",
    )

    with pytest.raises(HomeAssistantError, match="Provider request failed") as raised:
        await entity._async_generate_data(
            cast(Any, SimpleNamespace(name="plain", structure=None)),
            cast(Any, chat_log),
        )

    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert calls == [("reauth", error), ("record", error), ("log", error)]


@pytest.mark.asyncio
async def test_generate_rejects_non_assistant_final_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entity = _entity()

    async def fake_handle(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(entity, "_async_handle_chat_log", fake_handle)
    chat_log = SimpleNamespace(
        llm_api=None,
        content=[object()],
        conversation_id="conversation-4",
    )

    with pytest.raises(
        HomeAssistantError,
        match="AI Task completed without assistant output",
    ):
        await entity._async_generate_data(
            cast(Any, SimpleNamespace(name="plain", structure=None)),
            cast(Any, chat_log),
        )


@pytest.mark.parametrize("debug_enabled", [False, True])
async def test_nested_ai_task_owns_debug_trace_and_invocation(
    hass, monkeypatch, debug_enabled
):
    from custom_components.extended_openai_conversation_responses import debug
    from custom_components.extended_openai_conversation_responses.request_context import (
        _ACTIVE_INVOCATION,
        RequestInvocation,
    )

    entity = _entity()
    entity.entry.entry_id = "entry"
    entity.hass = hass
    child = debug.get_debug_manager(hass, "entry", "task-1")
    child.configure(enabled=debug_enabled)
    parent = debug.DebugManager().begin(
        entry_id="entry",
        subentry_id="assistant",
        user_input={},
        incoming_conversation_id="parent",
    )
    inherited = RequestInvocation(routing_rule="parent-rule")

    async def fake_handle(log, **kwargs):
        assert _ACTIVE_INVOCATION.get().routing_rule is None
        trace = debug.current_debug_trace()
        if debug_enabled:
            assert trace is not None and trace is not parent
            trace.start_provider_request("responses", (), {"input": "child-private"})
        else:
            assert trace is None
        log.content.append(
            conversation.AssistantContent(agent_id="task", content="Task answer")
        )
        log.content.append(
            conversation.AssistantContent(
                agent_id="task",
                native=SimpleNamespace(type="reasoning"),
            )
        )

    monkeypatch.setattr(entity, "_async_handle_chat_log", fake_handle)
    trace_token = debug._ACTIVE_DEBUG_TRACE.set(parent)
    invocation_token = _ACTIVE_INVOCATION.set(inherited)
    try:
        log = SimpleNamespace(llm_api=None, content=[], conversation_id="child")
        result = await entity._async_generate_data(
            SimpleNamespace(name="test", structure=None), log
        )
        assert result.data == "Task answer"
        assert debug.current_debug_trace() is parent
        assert _ACTIVE_INVOCATION.get() is inherited
    finally:
        _ACTIVE_INVOCATION.reset(invocation_token)
        debug._ACTIVE_DEBUG_TRACE.reset(trace_token)
    assert parent.provider_requests == []
    assert child.status()["count"] == int(debug_enabled)


@pytest.mark.parametrize("delayed", [None, "error", "success"])
async def test_retired_ai_task_model_uses_the_native_settings_and_recovers(
    hass: Any, monkeypatch: pytest.MonkeyPatch, delayed: str | None
) -> None:
    from unittest.mock import AsyncMock, Mock

    from custom_components.extended_openai_conversation_responses import model_lifecycle
    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
        provider_authentication_snapshot,
    )

    entity = _entity()
    entity.hass = hass
    entity.entry.entry_id = "entry"
    entity.entry.data["base_url"] = "https://api.openai.com/v1"
    entity.subentry.data["chat_model"] = "retired-model"
    monkeypatch.setattr(
        model_lifecycle,
        "lifecycle_snapshot",
        lambda model: {
            "model": model,
            "status": "deprecated",
            "shutdown_reached": True,
            "shutdown_at": "2026-01-01",
        },
    )
    create = Mock()
    delete = Mock()
    monkeypatch.setattr(model_lifecycle.ir, "async_create_issue", create)
    monkeypatch.setattr(model_lifecycle.ir, "async_delete_issue", delete)
    error = ProviderStreamError("private detail", code="model_not_found", status_code=404)
    monkeypatch.setattr(entity, "_async_handle_chat_log", AsyncMock(side_effect=error))
    task = SimpleNamespace(name="plain", structure=None)
    log = SimpleNamespace(llm_api=None, content=[], conversation_id="task-retired")
    if delayed == "error":
        stale = ProviderStreamError("private detail", code="model_not_found", status_code=404)
        stale._eoai_authentication_snapshot = provider_authentication_snapshot(entity.entry)
        entity.entry.data = {**entity.entry.data, "api_key": "replacement"}
        monkeypatch.setattr(entity, "_async_handle_chat_log", AsyncMock(side_effect=stale))
        with pytest.raises(HomeAssistantError) as old_failure:
            await entity._async_generate_data(task, log)
        create.assert_not_called()
        assert "previous provider connection" in str(old_failure.value)
        assert "Reconfigure" not in str(old_failure.value)
        monkeypatch.setattr(entity, "_async_handle_chat_log", AsyncMock(side_effect=error))

    with pytest.raises(HomeAssistantError) as raised:
        await entity._async_generate_data(task, log)

    assert "retired-model" in str(raised.value)
    assert "AI Task agent" in str(raised.value) and "Reconfigure" in str(raised.value)
    assert "private detail" not in str(raised.value)
    create.assert_called_once()

    async def succeed(*args, **kwargs):
        log.content.append(conversation.AssistantContent(agent_id="task", content="OK"))

    if delayed == "success":
        async def change_while_answering(*args, **kwargs):
            entity.entry.data = {**entity.entry.data, "api_key": "replacement"}
            # The replacement has independently failed while the old turn waited.
            assert model_lifecycle.record_entity_retirement_failure(entity, error)
            await succeed()

        monkeypatch.setattr(entity, "_async_handle_chat_log", change_while_answering)
        assert (await entity._async_generate_data(task, log)).data == "OK"
        assert create.call_count == 2
        delete.assert_not_called()
        log.content.clear()

    monkeypatch.setattr(entity, "_async_handle_chat_log", succeed)
    assert (await entity._async_generate_data(task, log)).data == "OK"
    delete.assert_called_once()


async def test_structured_output_capability_error_reaches_automation(
    monkeypatch, caplog
):
    from unittest.mock import AsyncMock

    entity = _entity()
    entity.entity_id = "ai_task.kitchen"
    task = ai_task.GenDataTask(
        name="Extract",
        instructions="Read the value",
        structure=vol.Schema({vol.Required("value"): int}),
    )
    chat = SimpleNamespace(llm_api=None, content=[], conversation_id="task")
    error = ai_task_platform.StructuredOutputsUnavailable("unsupported")
    monkeypatch.setattr(entity, "_async_handle_chat_log", AsyncMock(side_effect=error))
    with pytest.raises(ai_task_platform.StructuredOutputsUnavailable) as caught:
        await entity._async_generate_data(task, chat)
    assert caught.value is error
    assert (
        "ai_task.kitchen requires a model with native Structured Outputs" in caplog.text
    )
