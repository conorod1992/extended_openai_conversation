"""Tests for Chat Completions and Responses API adapters."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from openai.types.responses import ResponseOutputTextAnnotationAddedEvent
import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_REASONING_EFFORT,
    CONF_WEB_SEARCH,
    CONF_WEB_SEARCH_CONTEXT,
    CONTINUE_CONVERSATION_ALWAYS,
    CONTINUE_CONVERSATION_CONDITIONAL,
    DEFAULT_CONTINUE_CONVERSATION,
    FUNCTION_GROUP_LOADER_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    _get_continue_conversation_mode,
    _resolve_continue_conversation,
)
from custom_components.extended_openai_conversation_responses.entity import (
    CONTINUE_CONVERSATION_TOOL_NAME,
    ExtendedOpenAIBaseLLMEntity,
    _convert_content_to_responses_param,
    _format_tools,
    _normalize_url_citation,
)
from custom_components.extended_openai_conversation_responses.helpers import (
    get_api_mode,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_web_search_tool as _build_web_search_tool,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError


@pytest.fixture(autouse=True)
async def own_completion_notifications():
    """Direct internal-handler tests still own and await their notification work."""
    from custom_components.extended_openai_conversation_responses.completion_events import (
        completion_event_scope,
    )

    async with completion_event_scope():
        yield


class FakeStream:
    """Async iterator over fake SDK stream events."""

    def __init__(self, events: list[Any]) -> None:
        self.events = events

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in self.events:
            yield event


class FakeReasoningItem:
    """Minimal serializable reasoning response item."""

    type = "reasoning"

    def __init__(self) -> None:
        self.id = "rs_1"

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Return the fields accepted as a Responses input reasoning item."""
        return {
            "type": "reasoning",
            "id": self.id,
            "summary": [],
            "encrypted_content": "encrypted",
            "status": "completed",
        }


class FakeWebSearchItem:
    """Minimal serializable hosted Web Search response item."""

    type = "web_search_call"

    def __init__(self) -> None:
        self.id = "ws_1"
        self.status = "completed"

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Return a Responses input-compatible hosted-tool item."""
        return {
            "type": self.type,
            "id": self.id,
            "status": self.status,
            "action": {"type": "search", "query": "weather in Dublin"},
        }


class FakeCitedMessageItem:
    """Minimal serializable message containing a URL citation annotation."""

    type = "message"

    def __init__(self) -> None:
        self.id = "msg_1"
        self.content = [SimpleNamespace(type="output_text", text="It is mild today.")]

    def model_dump(self, **kwargs: Any) -> dict[str, Any]:
        """Return the message and its structured citation annotation."""
        return {
            "type": self.type,
            "id": self.id,
            "status": "completed",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": "It is mild today.",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "start_index": 0,
                            "end_index": 18,
                            "title": "Forecast",
                            "url": "https://example.com/forecast",
                        }
                    ],
                }
            ],
        }


def _event(event_type: str, **kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(type=event_type, **kwargs)


def _completed_event() -> SimpleNamespace:
    return _event(
        "response.completed",
        response=SimpleNamespace(
            usage=SimpleNamespace(input_tokens=10, output_tokens=5)
        ),
    )


def test_url_citation_annotation_accepts_object_and_mapping() -> None:
    """Pinned SDK generic objects and compatible-provider mappings are accepted."""
    expected = {
        "type": "url_citation",
        "start_index": 10,
        "end_index": 42,
        "title": "Example",
        "url": "https://example.com/article",
    }
    assert _normalize_url_citation(SimpleNamespace(**expected)) == expected
    assert _normalize_url_citation(expected) == expected
    assert _normalize_url_citation({"type": "file_citation"}) is None


async def test_responses_annotation_event_after_cited_text_is_observed(caplog) -> None:
    """Real event shape may deliver structured metadata after its text delta."""
    cited_text = "Answer. ([example.com](https://example.com/article))"
    annotation = {
        "type": "url_citation",
        "start_index": 8,
        "end_index": 50,
        "title": "Example",
        "url": "https://example.com/article",
    }
    item = SimpleNamespace(
        type="message",
        id="msg_1",
        content=[SimpleNamespace(type="output_text", text=cited_text)],
    )
    stream = FakeStream(
        [
            _event("response.output_item.added", item=SimpleNamespace(type="message")),
            _event(
                "response.output_text.delta",
                output_index=0,
                content_index=0,
                delta=cited_text,
            ),
            ResponseOutputTextAnnotationAddedEvent(
                type="response.output_text.annotation.added",
                item_id="msg_1",
                output_index=0,
                content_index=0,
                annotation_index=0,
                sequence_number=3,
                annotation=annotation,
            ),
            _event("response.output_item.done", output_index=0, item=item),
            _event("response.completed", response=SimpleNamespace(usage=None)),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)

    with caplog.at_level("DEBUG"):
        deltas = [
            delta
            async for delta in entity._transform_responses_stream(
                SimpleNamespace(), stream
            )
        ]

    assert deltas[-2]["content"].startswith("Answer.")
    assert deltas[-1]["native"] is item
    assert "structured URL citation after cited text" in caplog.text


def _function_call(
    name: str, arguments: str, call_id: str = "call_1"
) -> SimpleNamespace:
    """Create a Responses API function-call output item."""
    return SimpleNamespace(
        type="function_call",
        call_id=call_id,
        name=name,
        arguments=arguments,
    )


@pytest.mark.parametrize(
    ("configured_mode", "model", "expected"),
    [
        (API_MODE_AUTO, "gpt-5.4-mini", API_MODE_CHAT_COMPLETIONS),
        (API_MODE_AUTO, "gpt-5.6-luna", API_MODE_RESPONSES),
        (API_MODE_AUTO, "gpt-5.10", API_MODE_RESPONSES),
        (API_MODE_CHAT_COMPLETIONS, "gpt-5.6-luna", API_MODE_CHAT_COMPLETIONS),
        (API_MODE_RESPONSES, "gpt-4.1-mini", API_MODE_RESPONSES),
    ],
)
def test_get_api_mode(configured_mode: str, model: str, expected: str) -> None:
    """Auto is conservative and explicit modes always win."""
    assert get_api_mode(configured_mode, model) == expected


def test_responses_history_and_tools_mapping() -> None:
    """Tool calls and outputs use Responses input item types."""
    tool_input = SimpleNamespace(
        id="call_1", tool_name="turn_on", tool_args={"entity_id": "light.kitchen"}
    )
    history = [
        conversation.SystemContent(content="Be helpful"),
        conversation.UserContent(content="Turn on the kitchen"),
        conversation.AssistantContent(
            agent_id="agent.test", native=FakeReasoningItem()
        ),
        conversation.AssistantContent(agent_id="agent.test", tool_calls=[tool_input]),
        conversation.ToolResultContent(
            agent_id="agent.test",
            tool_call_id="call_1",
            tool_name="turn_on",
            tool_result={"result": "done"},
        ),
    ]

    result = _convert_content_to_responses_param(history)

    assert [item["type"] for item in result] == [
        "message",
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert result[2] == {
        "type": "reasoning",
        "id": "rs_1",
        "summary": [],
        "encrypted_content": "encrypted",
    }
    assert result[3]["call_id"] == "call_1"
    assert result[4]["call_id"] == "call_1"

    function_tools = [
        {
            "spec": {
                "name": "turn_on",
                "description": "Turn on an entity",
                "parameters": {"type": "object", "properties": {}},
            }
        }
    ]
    assert _format_tools(function_tools, API_MODE_RESPONSES)[0] == {
        "type": "function",
        **function_tools[0]["spec"],
        "strict": False,
    }
    assert (
        _format_tools(function_tools, API_MODE_CHAT_COMPLETIONS)[0]["function"]
        == function_tools[0]["spec"]
    )


def test_web_search_defaults_off() -> None:
    """Existing agents do not expose the hosted tool without the new option."""
    assert _build_web_search_tool({}, API_MODE_RESPONSES, {}) is None


@pytest.mark.parametrize("context_size", ["low", "medium", "high"])
@pytest.mark.parametrize("host", ["api.openai.com", "us.api.openai.com", "eu.api.openai.com"])
def test_web_search_tool_schema(context_size: str, host: str) -> None:
    """Responses receives the native hosted-tool schema and selected context."""
    assert _build_web_search_tool(
        {
            CONF_WEB_SEARCH: True,
            CONF_WEB_SEARCH_CONTEXT: context_size,
            CONF_REASONING_EFFORT: "low",
        },
        API_MODE_RESPONSES,
        {
            CONF_API_PROVIDER: "openai",
            CONF_BASE_URL: f"https://{host}/v1",
        },
    ) == {
        "type": "web_search",
        "search_context_size": context_size,
    }


@pytest.mark.parametrize(
    ("api_mode", "entry_data", "message"),
    [
        (API_MODE_CHAT_COMPLETIONS, {}, "requires the Responses API"),
        (
            API_MODE_RESPONSES,
            {CONF_API_PROVIDER: "azure"},
            "direct OpenAI Responses API",
        ),
        (
            API_MODE_RESPONSES,
            {CONF_BASE_URL: "https://example.com/v1"},
            "direct OpenAI Responses API",
        ),
    ],
)
def test_web_search_rejects_unsupported_api_configuration(
    api_mode: str, entry_data: dict[str, Any], message: str
) -> None:
    """Hosted Web Search is never sent to unsupported API endpoints."""
    with pytest.raises(HomeAssistantError, match=message):
        _build_web_search_tool({CONF_WEB_SEARCH: True}, api_mode, entry_data)


def test_responses_native_search_and_citations_are_replayed() -> None:
    """Hosted search state and citation annotations survive stateless rounds."""
    search_item = FakeWebSearchItem()
    message_item = FakeCitedMessageItem()
    history = [
        conversation.AssistantContent(agent_id="agent.test", native=search_item),
        conversation.AssistantContent(
            agent_id="agent.test",
            content="It is mild today.",
            native=message_item,
        ),
    ]

    result = _convert_content_to_responses_param(history)

    assert result[0] == search_item.model_dump()
    assert result[1] == message_item.model_dump()
    assert result[1]["content"][0]["annotations"][0]["type"] == "url_citation"
    assert len(result) == 2


async def test_responses_stream_separates_native_output_items(hass) -> None:
    """Each native Responses output item gets its own HA content entry."""
    reasoning_item = FakeReasoningItem()
    search_item = FakeWebSearchItem()
    message_item = FakeCitedMessageItem()
    stream = FakeStream(
        [
            _event("response.output_item.added", item=reasoning_item),
            _event("response.output_item.done", item=reasoning_item),
            _event("response.output_item.added", item=search_item),
            _event("response.output_item.done", item=search_item),
            _event("response.output_item.added", item=message_item),
            _event("response.output_text.delta", delta="It is mild today."),
            _event("response.output_item.done", item=message_item),
            _completed_event(),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = SimpleNamespace(data={})
    chat_log = conversation.ChatLog(hass, "conversation-id")

    contents = [
        content
        async for content in chat_log.async_add_delta_content_stream(
            "conversation.test",
            entity._transform_responses_stream(chat_log, stream),
        )
    ]

    assert [content.native.type for content in contents] == [
        "reasoning",
        "web_search_call",
        "message",
    ]
    assert contents[-1].content == "It is mild today."


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("reasoning_effort", ["low", "medium", "high"])
async def test_responses_tool_chain_preserves_reasoning(
    hass, reasoning_effort: str, overlap: bool
) -> None:
    """A Responses tool result is fed into a second streamed request."""
    reasoning_item = FakeReasoningItem()
    from openai.types.responses import ResponseFunctionToolCall

    from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
        make_tool_result_content,
    )

    function_call = ResponseFunctionToolCall(
        type="function_call",
        id="fc_get_state",
        call_id="call_1",
        name="get_state",
        arguments='{"entity_id":"light.kitchen"}',
    )
    message_item = SimpleNamespace(type="message")
    starts = [
        _event("response.output_item.added", output_index=index, item=item)
        for index, item in enumerate([reasoning_item, function_call])
    ]
    ends = [
        _event("response.output_item.done", output_index=index, item=item)
        for index, item in enumerate([reasoning_item, function_call])
    ]
    first_events = (
        [*starts, *reversed(ends)]
        if overlap
        else [starts[0], ends[0], starts[1], ends[1]]
    )

    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            *first_events,
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=message_item),
                            _event(
                                "response.output_text.delta", delta="The light is on."
                            ),
                            _event("response.output_item.done", item=message_item),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={
            CONF_CHAT_MODEL: "gpt-5.6-luna",
            CONF_API_MODE: API_MODE_AUTO,
            CONF_REASONING_EFFORT: reasoning_effort,
        }
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._usage = SimpleNamespace(
        async_record_conversation=AsyncMock(),
        async_record_request=AsyncMock(),
    )
    entity._execute_function_tool = AsyncMock(
        return_value=make_tool_result_content(
            agent_id=entity.entity_id,
            tool_call_id="call_1",
            tool_name="get_state",
            tool_result={"result": "on"},
        )
    )

    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.content[0] = conversation.SystemContent(content="Be helpful")
    chat_log.async_add_user_content(conversation.UserContent(content="Is it on?"))
    function_tools = [
        {
            "spec": {
                "name": "get_state",
                "description": "Get an entity state",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
    ]

    await entity._async_handle_chat_log(chat_log, function_tools, [])

    assert client.responses.create.await_count == 2
    entity._usage.async_record_conversation.assert_awaited_once()
    assert entity._usage.async_record_request.await_count == 2
    assert all(
        call.kwargs["successful"] is True and call.kwargs["usage"].total_tokens == 15
        for call in entity._usage.async_record_request.await_args_list
    )
    first_request = client.responses.create.await_args_list[0].kwargs
    assert first_request["reasoning"] == {"effort": reasoning_effort}
    assert first_request["store"] is False
    assert first_request["tools"][0]["name"] == "get_state"

    second_input = client.responses.create.await_args_list[1].kwargs["input"]
    assert any(item["type"] == "reasoning" for item in second_input)
    assert any(item["type"] == "function_call" for item in second_input)
    assert any(item["type"] == "function_call_output" for item in second_input)
    provider_outputs = [
        item
        for item in second_input
        if item["type"] in {"reasoning", "function_call", "function_call_output"}
    ]
    assert [item["type"] for item in provider_outputs] == [
        "reasoning",
        "function_call",
        "function_call_output",
    ]
    assert provider_outputs[1]["id"] == "fc_get_state"
    entity._execute_function_tool.assert_awaited_once()
    assert chat_log.content[-1].content == "The light is on."


async def test_function_group_loader_refreshes_tools_without_using_real_call_quota(
    hass,
) -> None:
    """A loader-only round exposes schemas before one allowed real function round."""
    loader_call = _function_call(
        FUNCTION_GROUP_LOADER_TOOL_NAME,
        '{"groups":["reminders"]}',
        "load_call",
    )
    reminder_call = _function_call(
        "create_reminder", '{"text":"Put the bins out"}', "reminder_call"
    )
    message_item = SimpleNamespace(type="message")
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=loader_call),
                            _event("response.output_item.done", item=loader_call),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=reminder_call),
                            _event("response.output_item.done", item=reminder_call),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=message_item),
                            _event(
                                "response.output_text.delta", delta="Reminder created."
                            ),
                            _event("response.output_item.done", item=message_item),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={
            CONF_CHAT_MODEL: "gpt-5.6-luna",
            CONF_API_MODE: API_MODE_RESPONSES,
            CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 1,
        }
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._usage = None
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="reminder_call",
            tool_name="create_reminder",
            tool_result={"result": "created"},
        )
    )
    loaded = False
    reminder_tool = {
        "spec": {
            "name": "create_reminder",
            "description": "Create a reminder",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "unused-in-test"},
    }
    loader_tool = {
        "spec": {
            "name": FUNCTION_GROUP_LOADER_TOOL_NAME,
            "description": "Load reminders",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "function_group_loader"},
    }

    def tool_factory() -> list[dict[str, Any]]:
        return [reminder_tool] if loaded else [loader_tool]

    def loader(groups: Any, admission) -> dict[str, Any]:
        nonlocal loaded
        assert groups == ["reminders"]
        assert admission.max_tools is None
        assert admission.loader_available
        loaded = True
        return {"status": "success", "loaded": ["reminders"]}

    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(content="Remind me to put the bins out")
    )
    await entity._async_handle_chat_log(
        chat_log,
        tool_factory(),
        [],
        function_tools_factory=tool_factory,
        function_group_loader=loader,
    )

    assert client.responses.create.await_count == 3
    requests = client.responses.create.await_args_list
    assert requests[0].kwargs["tools"][0]["name"] == FUNCTION_GROUP_LOADER_TOOL_NAME
    assert requests[1].kwargs["tools"][0]["name"] == "create_reminder"
    assert "tools" not in requests[2].kwargs
    assert "tool_choice" not in requests[2].kwargs
    entity._execute_function_tool.assert_awaited_once()
    assert chat_log.content[-1].content == "Reminder created."


async def test_user_defined_loader_named_tool_is_executed_normally(hass) -> None:
    """The reserved name is intercepted only for the synthesized loader tool."""
    configured_call = _function_call(
        FUNCTION_GROUP_LOADER_TOOL_NAME,
        '{"value":"configured"}',
        "configured_loader_call",
    )
    message_item = SimpleNamespace(type="message")
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=configured_call),
                            _event("response.output_item.done", item=configured_call),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=message_item),
                            _event("response.output_text.delta", delta="Configured."),
                            _event("response.output_item.done", item=message_item),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._usage = None
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="configured_loader_call",
            tool_name=FUNCTION_GROUP_LOADER_TOOL_NAME,
            tool_result={"result": "configured"},
        )
    )
    configured_tool = {
        "spec": {
            "name": FUNCTION_GROUP_LOADER_TOOL_NAME,
            "description": "A user-configured function",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "unused-in-test"},
    }
    loader = Mock()
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(conversation.UserContent(content="Run it"))

    await entity._async_handle_chat_log(
        chat_log,
        [configured_tool],
        [],
        function_group_loader=loader,
    )

    loader.assert_not_called()
    entity._execute_function_tool.assert_awaited_once()
    assert chat_log.content[-1].content == "Configured."


async def test_function_group_loader_has_an_independent_hard_round_limit(hass) -> None:
    """Repeated loader calls stop reaching the runtime after five rounds."""
    streams = []
    for index in range(6):
        call = _function_call(
            FUNCTION_GROUP_LOADER_TOOL_NAME,
            '{"groups":["reminders"]}',
            f"load_{index}",
        )
        streams.append(
            FakeStream(
                [
                    _event("response.output_item.added", item=call),
                    _event("response.output_item.done", item=call),
                    _completed_event(),
                ]
            )
        )
    message_item = SimpleNamespace(type="message")
    streams.append(
        FakeStream(
            [
                _event("response.output_item.added", item=message_item),
                _event("response.output_text.delta", delta="Unable to load more."),
                _event("response.output_item.done", item=message_item),
                _completed_event(),
            ]
        )
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(create=AsyncMock(side_effect=streams))
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._usage = None
    loader_tool = {
        "spec": {
            "name": FUNCTION_GROUP_LOADER_TOOL_NAME,
            "description": "Load reminders",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "function_group_loader"},
    }
    handled = 0

    def loader(_groups: Any, _admission) -> dict[str, Any]:
        nonlocal handled
        handled += 1
        return {"status": "error"}

    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(conversation.UserContent(content="Loop"))
    await entity._async_handle_chat_log(
        chat_log,
        [loader_tool],
        [],
        function_tools_factory=lambda: [loader_tool],
        function_group_loader=loader,
    )

    assert handled == 5
    assert "tools" not in client.responses.create.await_args_list[5].kwargs
    assert chat_log.content[-1].content == "Unable to load more."


async def test_responses_stream_supports_multiple_tool_calls() -> None:
    """Parallel function-call output items become separate HA tool inputs."""
    calls = [
        SimpleNamespace(
            type="function_call",
            call_id=f"call_{index}",
            name="get_state",
            arguments=f'{{"entity_id":"light.room_{index}"}}',
        )
        for index in (1, 2)
    ]
    stream = FakeStream(
        [
            event
            for call in calls
            for event in (
                _event("response.output_item.added", item=call),
                _event("response.output_item.done", item=call),
            )
        ]
        + [_event("response.completed", response=SimpleNamespace(usage=None))]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)

    deltas = [
        delta
        async for delta in entity._transform_responses_stream(SimpleNamespace(), stream)
    ]
    tool_calls = [
        tool_call for delta in deltas for tool_call in delta.get("tool_calls", [])
    ]

    assert [tool_call.id for tool_call in tool_calls] == ["call_1", "call_2"]
    assert all(tool_call.external for tool_call in tool_calls)


async def test_responses_stream_preserves_web_search_and_citations() -> None:
    """Hosted-tool progress is silent while completed native items are retained."""
    search_item = FakeWebSearchItem()
    message_item = FakeCitedMessageItem()
    stream = FakeStream(
        [
            _event("response.web_search_call.in_progress", item_id="ws_1"),
            _event("response.web_search_call.searching", item_id="ws_1"),
            _event("response.output_item.added", item=search_item),
            _event("response.output_item.done", item=search_item),
            _event("response.output_item.added", item=message_item),
            _event("response.output_text.delta", delta="It is mild today."),
            _event("response.output_item.done", item=message_item),
            _event("response.completed", response=SimpleNamespace(usage=None)),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)

    deltas = [
        delta
        async for delta in entity._transform_responses_stream(SimpleNamespace(), stream)
    ]

    assert [delta["native"] for delta in deltas if "native" in delta] == [
        search_item,
        message_item,
    ]
    assert [delta.get("content") for delta in deltas if "content" in delta] == [
        "It is mild today."
    ]
    assert not any(delta.get("tool_calls") for delta in deltas)


async def test_web_search_coexists_with_ha_tool_and_conditional_finalizer(hass) -> None:
    """Search output is replayed before an HA action and final structured answer."""
    search_item = FakeWebSearchItem()
    action_call = _function_call(
        "turn_on", '{"entity_id":"light.kitchen"}', "action_call"
    )
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"The kitchen light is on.","continue_conversation":false}',
        "final_call",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=search_item),
                            _event("response.output_item.done", item=search_item),
                            _event("response.output_item.added", item=action_call),
                            _event("response.output_item.done", item=action_call),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=finalizer),
                            _event("response.output_item.done", item=finalizer),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client, data={})
    entity.subentry = SimpleNamespace(
        data={
            CONF_CHAT_MODEL: "gpt-5.6-luna",
            CONF_API_MODE: API_MODE_RESPONSES,
            CONF_WEB_SEARCH: True,
            CONF_WEB_SEARCH_CONTEXT: "medium",
        }
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="action_call",
            tool_name="turn_on",
            tool_result={"result": "done"},
        )
    )
    function_tools = [
        {
            "spec": {
                "name": "turn_on",
                "description": "Turn on an entity",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
    ]
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(content="Check the weather, then turn on the light")
    )

    result = await entity._async_handle_chat_log(
        chat_log, function_tools, [], conditional_continue=True
    )

    assert result is False
    assert client.responses.create.await_count == 2
    first_request = client.responses.create.await_args_list[0].kwargs
    assert first_request["tool_choice"] == "required"
    assert first_request["tools"][0] == {
        "type": "web_search",
        "search_context_size": "medium",
    }
    assert {tool["name"] for tool in first_request["tools"][1:]} == {
        "turn_on",
        CONTINUE_CONVERSATION_TOOL_NAME,
    }
    second_input = client.responses.create.await_args_list[1].kwargs["input"]
    assert any(item["type"] == "web_search_call" for item in second_input)
    assert any(item["type"] == "function_call" for item in second_input)
    assert any(item["type"] == "function_call_output" for item in second_input)
    assert chat_log.content[-1].content == "The kitchen light is on."


@pytest.mark.parametrize("decision", [False, True])
async def test_conditional_continue_uses_structured_finalizer(
    hass, decision: bool
) -> None:
    """Conditional mode consumes structured control without another request."""
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        json.dumps(
            {
                "response": "Which room did you mean?",
                "continue_conversation": decision,
            }
        ),
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                return_value=FakeStream(
                    [
                        _event("response.output_item.added", item=finalizer),
                        _event("response.output_item.done", item=finalizer),
                        _completed_event(),
                    ]
                )
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"

    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(conversation.UserContent(content="Help me"))

    result = await entity._async_handle_chat_log(
        chat_log, [], [], conditional_continue=True
    )

    assert result is decision
    assert chat_log.content[-1].content == "Which room did you mean?"
    assert chat_log.content[-1].tool_calls is None
    assert client.responses.create.await_count == 1
    request = client.responses.create.await_args.kwargs
    assert request["tool_choice"] == "required"
    assert request["tools"][0]["name"] == CONTINUE_CONVERSATION_TOOL_NAME


async def test_conditional_continue_after_home_assistant_tool(hass) -> None:
    """The structured decision is applied after the normal tool flow completes."""
    action_call = _function_call(
        "turn_on", '{"entity_id":"light.kitchen"}', "action_call"
    )
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"The kitchen light is on.","continue_conversation":false}',
        "final_call",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=action_call),
                            _event("response.output_item.done", item=action_call),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=finalizer),
                            _event("response.output_item.done", item=finalizer),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="action_call",
            tool_name="turn_on",
            tool_result={"result": "done"},
        )
    )
    function_tools = [
        {
            "spec": {
                "name": "turn_on",
                "description": "Turn on an entity",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
    ]
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(content="Turn on the kitchen light")
    )

    result = await entity._async_handle_chat_log(
        chat_log, function_tools, [], conditional_continue=True
    )

    assert result is False
    assert client.responses.create.await_count == 2
    assert entity._execute_function_tool.await_count == 1
    assert chat_log.content[-1].content == "The kitchen light is on."
    for request in client.responses.create.await_args_list:
        assert request.kwargs["tool_choice"] == "required"
        assert {tool["name"] for tool in request.kwargs["tools"]} == {
            "turn_on",
            CONTINUE_CONVERSATION_TOOL_NAME,
        }


async def test_conditional_continue_allows_multiple_tools_before_finalizer(
    hass,
) -> None:
    """Conditional mode keeps action tools available until work is complete."""
    first_action = _function_call(
        "turn_on", '{"entity_id":"light.kitchen"}', "first_action"
    )
    second_action = _function_call(
        "get_state", '{"entity_id":"lock.back_door"}', "second_action"
    )
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"The light is on and the back door is locked.",'
        '"continue_conversation":false}',
        "final_call",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=first_action),
                            _event("response.output_item.done", item=first_action),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=second_action),
                            _event("response.output_item.done", item=second_action),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=finalizer),
                            _event("response.output_item.done", item=finalizer),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._execute_function_tool = AsyncMock(
        side_effect=[
            conversation.ToolResultContent(
                agent_id=entity.entity_id,
                tool_call_id="first_action",
                tool_name="turn_on",
                tool_result={"result": "done"},
            ),
            conversation.ToolResultContent(
                agent_id=entity.entity_id,
                tool_call_id="second_action",
                tool_name="get_state",
                tool_result={"result": "locked"},
            ),
        ]
    )
    function_tools = [
        {
            "spec": {
                "name": name,
                "description": f"Run {name}",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
        for name in ("turn_on", "get_state")
    ]
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(
            content="Turn on the kitchen light and check the back door"
        )
    )

    result = await entity._async_handle_chat_log(
        chat_log, function_tools, [], conditional_continue=True
    )

    assert result is False
    assert client.responses.create.await_count == 3
    assert entity._execute_function_tool.await_count == 2
    assert all(
        request.kwargs["tool_choice"] == "required"
        for request in client.responses.create.await_args_list
    )
    assert chat_log.content[-1].content == (
        "The light is on and the back door is locked."
    )


async def test_conditional_continue_retries_ordinary_text_with_finalizer(hass) -> None:
    """Unexpected ordinary text gets one finalizer-only continuation request."""
    message_item = SimpleNamespace(type="message")
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"Which room did you mean?","continue_conversation":true}',
        "final_call",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=message_item),
                            _event(
                                "response.output_text.delta",
                                delta="Draft answer without a finalizer.",
                            ),
                            _event("response.output_item.done", item=message_item),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=finalizer),
                            _event("response.output_item.done", item=finalizer),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    chat_log = conversation.ChatLog(hass, "conversation-id")
    heard = []
    chat_log.delta_listener = lambda _log, delta: heard.append(delta)
    chat_log.async_add_user_content(conversation.UserContent(content="Help me"))

    result = await entity._async_handle_chat_log(
        chat_log, [], [], conditional_continue=True
    )

    assert result is True
    assert client.responses.create.await_count == 2
    retry = client.responses.create.await_args_list[1].kwargs
    assert retry["tool_choice"] == "required"
    assert [tool["name"] for tool in retry["tools"]] == [
        CONTINUE_CONVERSATION_TOOL_NAME
    ]
    assert any(
        item.get("content") == "Draft answer without a finalizer."
        for item in retry["input"]
    )
    assert all(
        getattr(content, "content", None) != "Draft answer without a finalizer."
        for content in chat_log.content
    )
    assert chat_log.content[-1].content == "Which room did you mean?"
    assert "Draft answer" not in "".join(delta.get("content", "") for delta in heard)
    assert "Which room did you mean?" in "".join(
        delta.get("content", "") for delta in heard
    )


async def test_conditional_continue_finalization_retry_is_bounded(hass) -> None:
    """A provider that ignores required tool choice gets only one retry."""
    first_message = SimpleNamespace(type="message")
    second_message = SimpleNamespace(type="message")
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=first_message),
                            _event(
                                "response.output_text.delta",
                                delta="First unstructured draft.",
                            ),
                            _event("response.output_item.done", item=first_message),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=second_message),
                            _event(
                                "response.output_text.delta",
                                delta="Usable fallback response.",
                            ),
                            _event("response.output_item.done", item=second_message),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(conversation.UserContent(content="Help me"))

    result = await entity._async_handle_chat_log(
        chat_log, [], [], conditional_continue=True
    )

    assert result is None
    assert client.responses.create.await_count == 2
    assert all(
        getattr(content, "content", None) != "First unstructured draft."
        for content in chat_log.content
    )
    assert chat_log.content[-1].content == "Usable fallback response."


async def test_conditional_continue_discards_premature_finalizer(hass) -> None:
    """A finalizer beside an action does not end the tool workflow."""
    action = _function_call("turn_on", '{"entity_id":"light.kitchen"}', "action_call")
    premature = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"I will turn it on.","continue_conversation":false}',
        "premature_call",
    )
    finalizer = _function_call(
        CONTINUE_CONVERSATION_TOOL_NAME,
        '{"response":"The kitchen light is on.","continue_conversation":false}',
        "final_call",
    )
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=[
                    FakeStream(
                        [
                            _event("response.output_item.added", item=action),
                            _event("response.output_item.done", item=action),
                            _event("response.output_item.added", item=premature),
                            _event("response.output_item.done", item=premature),
                            _completed_event(),
                        ]
                    ),
                    FakeStream(
                        [
                            _event("response.output_item.added", item=finalizer),
                            _event("response.output_item.done", item=finalizer),
                            _completed_event(),
                        ]
                    ),
                ]
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="action_call",
            tool_name="turn_on",
            tool_result={"result": "done"},
        )
    )
    function_tools = [
        {
            "spec": {
                "name": "turn_on",
                "description": "Turn on an entity",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
    ]
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(content="Turn on the kitchen light")
    )

    result = await entity._async_handle_chat_log(
        chat_log, function_tools, [], conditional_continue=True
    )

    assert result is False
    assert client.responses.create.await_count == 2
    assert entity._execute_function_tool.await_count == 1
    assert all(
        getattr(content, "content", None) != "I will turn it on."
        for content in chat_log.content
    )
    assert chat_log.content[-1].content == "The kitchen light is on."


async def test_conditional_continue_rejects_tool_name_collision(hass) -> None:
    """A user tool cannot collide with the internal finalizer name."""
    client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock()))
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    function_tools = [
        {
            "spec": {
                "name": CONTINUE_CONVERSATION_TOOL_NAME,
                "description": "Conflicting user tool",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused-in-test"},
        }
    ]
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(conversation.UserContent(content="Help me"))

    with pytest.raises(HomeAssistantError, match="reserved"):
        await entity._async_handle_chat_log(
            chat_log, function_tools, [], conditional_continue=True
        )

    client.responses.create.assert_not_awaited()


@pytest.mark.parametrize(
    ("mode", "ha_default", "decision", "expected"),
    [
        (DEFAULT_CONTINUE_CONVERSATION, False, None, False),
        (DEFAULT_CONTINUE_CONVERSATION, True, None, True),
        (CONTINUE_CONVERSATION_ALWAYS, False, None, True),
        (CONTINUE_CONVERSATION_CONDITIONAL, True, False, False),
        (CONTINUE_CONVERSATION_CONDITIONAL, False, True, True),
    ],
)
def test_resolve_continue_conversation(
    mode: str, ha_default: bool, decision: bool | None, expected: bool
) -> None:
    """Each configured mode resolves independently of spoken punctuation."""
    assert _resolve_continue_conversation(mode, ha_default, decision) is expected


def test_missing_continue_conversation_option_uses_ha_default() -> None:
    """Existing config entries need no migration to preserve prior behavior."""
    assert _get_continue_conversation_mode({}) == DEFAULT_CONTINUE_CONVERSATION


async def test_responses_image_attachment(hass, tmp_path) -> None:
    """Image attachments are encoded as Responses input_image content."""
    image_path = tmp_path / "camera.png"
    image_path.write_bytes(b"image-data")
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.async_add_user_content(
        conversation.UserContent(
            content="What is shown?",
            attachments=[
                conversation.Attachment(
                    media_content_id="media-source://camera/test",
                    mime_type="image/png",
                    path=image_path,
                )
            ],
        )
    )
    messages = _convert_content_to_responses_param(chat_log.content)
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.hass = hass

    await entity._async_add_attachments(chat_log, messages, API_MODE_RESPONSES)

    assert messages[-1]["content"][0] == {
        "type": "input_text",
        "text": "What is shown?",
    }
    assert messages[-1]["content"][1]["type"] == "input_image"
    assert messages[-1]["content"][1]["image_url"].startswith("data:image/png;base64,")


async def test_failed_api_request_is_forwarded_to_usage_statistics(hass) -> None:
    """Request creation failures increment the per-agent failure counter."""
    client = SimpleNamespace(
        responses=SimpleNamespace(
            create=AsyncMock(
                side_effect=HomeAssistantError("provider rejected request")
            )
        )
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(runtime_data=client)
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-5.6-luna", CONF_API_MODE: API_MODE_RESPONSES}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    entity._usage = SimpleNamespace(
        async_record_conversation=AsyncMock(),
        async_record_request=AsyncMock(),
    )
    chat_log = conversation.ChatLog(hass, "conversation-id")
    chat_log.content[0] = conversation.SystemContent(content="Be helpful")
    chat_log.async_add_user_content(conversation.UserContent(content="Hello"))

    with pytest.raises(HomeAssistantError, match="provider rejected"):
        await entity._async_handle_chat_log(chat_log, [], [])

    entity._usage.async_record_conversation.assert_awaited_once()
    entity._usage.async_record_request.assert_awaited_once()
    assert entity._usage.async_record_request.await_args.kwargs["successful"] is False


def _control_stream(api_mode, name, arguments, call_id="control"):
    """Emit the same tool call using each provider's real stream shape."""
    if api_mode == API_MODE_RESPONSES:
        call = _function_call(name, json.dumps(arguments), call_id)
        return FakeStream(
            [
                _event("response.output_item.added", item=call),
                _event("response.output_item.done", item=call),
                _completed_event(),
            ]
        )
    from openai.types.chat import ChatCompletionChunk

    return FakeStream(
        [
            ChatCompletionChunk.model_validate(
                {
                    "id": "chat",
                    "created": 0,
                    "model": "test",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": call_id,
                                        "type": "function",
                                        "function": {
                                            "name": name,
                                            "arguments": json.dumps(arguments),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            )
        ]
    )


def _control_entity(hass, api_mode, streams):
    create = AsyncMock(side_effect=streams)
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.entry = SimpleNamespace(
        runtime_data=SimpleNamespace(
            responses=SimpleNamespace(create=create),
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        )
    )
    entity.subentry = SimpleNamespace(
        data={CONF_CHAT_MODEL: "gpt-4o-mini", CONF_API_MODE: api_mode}
    )
    entity.hass = hass
    entity.entity_id = "conversation.test"
    log = conversation.ChatLog(hass, "conversation-id")
    log.async_add_user_content(conversation.UserContent(content="Help me"))
    return entity, log, create


@pytest.mark.parametrize("decision", [False, True])
@pytest.mark.parametrize("action_first", [False, True])
async def test_chat_completions_finalizer_directly_and_after_function(
    hass, decision, action_first
):
    streams = []
    if action_first:
        streams.append(
            _control_stream(API_MODE_CHAT_COMPLETIONS, "turn_on", {}, "action")
        )
    streams.append(
        _control_stream(
            API_MODE_CHAT_COMPLETIONS,
            CONTINUE_CONVERSATION_TOOL_NAME,
            {"response": "Which room?", "continue_conversation": decision},
        )
    )
    entity, log, create = _control_entity(hass, API_MODE_CHAT_COMPLETIONS, streams)
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="action",
            tool_name="turn_on",
            tool_result={"result": "done"},
        )
    )
    tools = [
        {
            "spec": {
                "name": "turn_on",
                "description": "Turn on",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {"type": "native", "name": "unused"},
        }
    ]
    result = await entity._async_handle_chat_log(
        log, tools, [], conditional_continue=True
    )
    assert result is decision
    assert log.content[-1].content == "Which room?"
    assert log.content[-1].tool_calls is None
    assert create.await_count == (2 if action_first else 1)
    assert entity._execute_function_tool.await_count == int(action_first)
    for call in create.await_args_list:
        assert call.kwargs["tool_choice"] == "required"
        assert {tool["function"]["name"] for tool in call.kwargs["tools"]} == {
            "turn_on",
            CONTINUE_CONVERSATION_TOOL_NAME,
        }
    if action_first:
        assert any(
            message.get("role") == "tool" and message.get("tool_call_id") == "action"
            for message in create.await_args_list[1].kwargs["messages"]
        )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "mode",
    [
        DEFAULT_CONTINUE_CONVERSATION,
        CONTINUE_CONVERSATION_ALWAYS,
        CONTINUE_CONVERSATION_CONDITIONAL,
    ],
)
async def test_continue_mode_controls_provider_finalizer_injection(
    hass, monkeypatch, api_mode, mode
):
    conditional = mode == CONTINUE_CONVERSATION_CONDITIONAL
    if conditional:
        stream = _control_stream(
            api_mode,
            CONTINUE_CONVERSATION_TOOL_NAME,
            {"response": "Done", "continue_conversation": False},
        )
    elif api_mode == API_MODE_RESPONSES:
        stream = FakeStream(
            [_event("response.output_text.delta", delta="Done"), _completed_event()]
        )
    else:
        from openai.types.chat import ChatCompletionChunk

        stream = FakeStream(
            [
                ChatCompletionChunk.model_validate(
                    {
                        "id": "chat",
                        "created": 0,
                        "model": "test",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "Done"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                )
            ]
        )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_CONTINUE_CONVERSATION,
    )
    from tests.test_conversation_orchestration import _assist_fixture

    entity, invoke, _, _ = _assist_fixture(monkeypatch)
    entity.hass = hass
    provider_entity, _, create = _control_entity(hass, api_mode, [stream])
    entity.entry.runtime_data = provider_entity.entry.runtime_data
    entity.subentry.data.update(provider_entity.subentry.data)
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = mode
    del entity._async_handle_chat_log
    # Use HA's stream-capable ChatLog while retaining the normal entry pipeline.
    from contextlib import nullcontext

    from custom_components.extended_openai_conversation_responses import (
        conversation as conversation_module,
    )

    def chat_log(_hass, _session, user_input):
        log = conversation.ChatLog(hass, "conversation-id")
        log.async_add_user_content(conversation.UserContent(content=user_input.text))
        return nullcontext(log)

    monkeypatch.setattr(conversation_module, "async_get_chat_log", chat_log)
    result = await invoke()
    assert result.continue_conversation is (mode == CONTINUE_CONVERSATION_ALWAYS)
    request = create.await_args.kwargs
    names = {
        tool["name"] if api_mode == API_MODE_RESPONSES else tool["function"]["name"]
        for tool in request.get("tools", [])
    }
    assert (CONTINUE_CONVERSATION_TOOL_NAME in names) is conditional
    if conditional:
        assert request["tool_choice"] == "required"
    else:
        assert request.get("tool_choice") != "required"


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_captured_rule_punctuation_reaches_final_provider_input(
    hass, monkeypatch, api_mode
):
    """The raw capture omits '?'; preview and both provider payloads restore it."""
    from contextlib import nullcontext

    from custom_components.extended_openai_conversation_responses import (
        conversation as conversation_module,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_CONTINUE_CONVERSATION,
    )
    from custom_components.extended_openai_conversation_responses.request_rule_match_preview import (
        async_request_rule_match_preview,
    )
    from custom_components.extended_openai_conversation_responses.request_rules import (
        RequestRuleRuntime,
        RequestRules,
    )
    from tests.test_conversation_orchestration import _assist_fixture
    from tests.test_request_rule_captured_input import captured_routing_rule
    from tests.test_request_rules import MemoryStore

    text = "deep think why is the sky blue?"
    entity, invoke, _, _ = _assist_fixture(monkeypatch)
    entity.hass = hass
    stream = _control_stream(
        api_mode,
        CONTINUE_CONVERSATION_TOOL_NAME,
        {"response": "Scattered sunlight", "continue_conversation": False},
    )
    provider_entity, _, create = _control_entity(hass, api_mode, [stream])
    entity.entry.runtime_data = provider_entity.entry.runtime_data
    entity.subentry.data.update(provider_entity.subentry.data)
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = CONTINUE_CONVERSATION_CONDITIONAL
    del entity._async_handle_chat_log
    rules = RequestRules(MemoryStore({"rules": [captured_routing_rule()]}))
    await rules.async_initialize()
    entity._request_rules = rules
    entity._request_rule_runtime = RequestRuleRuntime()

    def chat_log(_hass, _session, user_input):
        log = conversation.ChatLog(hass, "conversation-id")
        log.async_add_user_content(conversation.UserContent(content=user_input.text))
        return nullcontext(log)

    monkeypatch.setattr(conversation_module, "async_get_chat_log", chat_log)
    assert rules.match(text).slots == {"question": "why is the sky blue"}
    preview = await async_request_rule_match_preview(hass, rules, text)
    assert preview["matched_rules"][0]["ai_input"]["provider_input"] == "why is the sky blue?"
    create.assert_not_awaited()

    result = await invoke(text)

    assert result.response.error_code is None
    create.assert_awaited_once()
    request = create.await_args.kwargs
    messages = request["input" if api_mode == API_MODE_RESPONSES else "messages"]
    user_messages = [message for message in messages if message.get("role") == "user"]
    assert len(user_messages) == 1
    assert user_messages[0]["content"] == "why is the sky blue?"


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "arguments",
    [{"response": "Done"}, {"response": "Done", "continue_conversation": "yes"}],
)
async def test_malformed_finalizer_raises_instead_of_enabling_listening(
    hass, api_mode, arguments
):
    from custom_components.extended_openai_conversation_responses.exceptions import (
        ParseArgumentsFailed,
    )

    entity, log, create = _control_entity(
        hass,
        api_mode,
        [
            _control_stream(api_mode, CONTINUE_CONVERSATION_TOOL_NAME, arguments),
        ],
    )
    with pytest.raises(ParseArgumentsFailed):
        await entity._async_handle_chat_log(log, [], [], conditional_continue=True)
    assert create.await_count == 1
    assert log.continue_conversation is False


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_responses_overlapping_items_keep_native_replay(
    hass, overlap, mixed, reverse
):
    """Indexed concurrent lifetimes retain each item's own text and native output."""
    from openai.types.responses import (
        ResponseFunctionToolCall,
        ResponseOutputMessage,
        ResponseOutputText,
        ResponseReasoningItem,
    )

    calls = [
        ResponseFunctionToolCall(
            type="function_call",
            id=f"fc_{i}",
            call_id=f"call_{i}",
            name=f"probe_{i}",
            arguments='{"value":1}',
            status="completed",
        )
        for i in range(2)
    ]
    items = calls
    if mixed:
        items = [
            ResponseReasoningItem(
                type="reasoning",
                id="rs_overlap",
                summary=[],
                encrypted_content="opaque",
            ),
            ResponseOutputMessage(
                type="message",
                id="msg_overlap",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(
                        type="output_text", text="Checking now", annotations=[]
                    )
                ],
            ),
            *calls,
        ]

    def events_for(index, item):
        events = []
        if item.type == "message":
            events.append(
                _event(
                    "response.output_text.delta",
                    output_index=index,
                    content_index=0,
                    item_id=item.id,
                    delta="Checking now",
                )
            )
        if item.type == "function_call":
            events.extend(
                _event(
                    "response.function_call_arguments.delta",
                    output_index=index,
                    item_id=item.id,
                    delta=fragment,
                )
                for fragment in ['{"value":', "1}"]
            )
        events.append(
            _event("response.output_item.done", output_index=index, item=item)
        )
        return events

    starts = [
        _event("response.output_item.added", output_index=index, item=item)
        for index, item in enumerate(items)
    ]
    if overlap:
        # Finish later items first, with argument fragments interleaved by index.
        tails = [events_for(index, item) for index, item in enumerate(items)]
        events = starts + [tail.pop(0) for tail in tails if len(tail) > 1]
        events += [
            event for tail in (reversed(tails) if reverse else tails) for event in tail
        ]
    else:
        events = [
            event
            for index, item in enumerate(items)
            for event in [starts[index], *events_for(index, item)]
        ]
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = SimpleNamespace(data={})
    log = conversation.ChatLog(hass, "overlap")
    retained = [
        content
        async for content in log.async_add_delta_content_stream(
            "conversation.test",
            entity._transform_responses_stream(
                log, FakeStream([*events, _completed_event()])
            ),
        )
    ]
    assert [content.native.id for content in retained] == [item.id for item in items]
    assert [call.id for content in retained for call in content.tool_calls or []] == [
        item.call_id for item in calls
    ]
    if mixed:
        assert retained[1].content == "Checking now"
        assert all(
            not content.content for index, content in enumerate(retained) if index != 1
        )
    replay = _convert_content_to_responses_param(retained)
    assert replay == [item.model_dump(exclude_none=True) for item in items]


async def test_completed_responses_multiple_messages_preserve_indexed_text(hass):
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText

    from custom_components.extended_openai_conversation_responses.non_streaming import (
        completed_responses_events,
    )

    items = [
        ResponseOutputMessage(
            type="message",
            id=f"msg_{index}",
            role="assistant",
            status="completed",
            content=[ResponseOutputText(type="output_text", text=text, annotations=[])],
        )
        for index, text in enumerate(["First message", "Second message"])
    ]
    result = SimpleNamespace(output=items, status="completed", usage=None)
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = SimpleNamespace(data={})
    log = conversation.ChatLog(hass, "completed-indexed")
    retained = [
        content
        async for content in log.async_add_delta_content_stream(
            "conversation.test",
            entity._transform_responses_stream(log, completed_responses_events(result)),
        )
    ]
    assert [content.content for content in retained] == [
        "First message",
        "Second message",
    ]
    assert _convert_content_to_responses_param(retained) == [
        item.model_dump(exclude_none=True) for item in items
    ]


@pytest.mark.parametrize("mode", [API_MODE_AUTO, API_MODE_RESPONSES])
@pytest.mark.parametrize("change", ["request_rule", "admin"])
async def test_reasoning_history_model_transitions(hass, mode, change, tmp_path):
    """Real request turns filter only reasoning, then replay it after switching back."""
    from copy import deepcopy
    from dataclasses import replace

    from custom_components.extended_openai_conversation_responses.request_rules import (
        RequestRuleRuntime,
        RequestRules,
        async_evaluate_rule,
    )

    requests = []

    async def respond(**kwargs):
        requests.append(deepcopy(kwargs))
        reasoning = FakeReasoningItem()
        message = SimpleNamespace(type="message")
        events = []
        if kwargs["model"] == "gpt-5-mini":
            events.extend(
                [
                    _event("response.output_item.added", item=reasoning),
                    _event("response.output_item.done", item=reasoning),
                ]
            )
        return FakeStream(
            [
                *events,
                _event("response.output_item.added", item=message),
                _event("response.output_text.delta", delta="Answer"),
                _event("response.output_item.done", item=message),
                _completed_event(),
            ]
        )

    entity, log, create = _control_entity(hass, mode, [])
    create.side_effect = respond
    entity._usage = None
    # Web Search selects Responses even when Auto would otherwise choose Chat.
    entity.subentry.data.update(
        {
            CONF_CHAT_MODEL: "gpt-5-mini",
            CONF_WEB_SEARCH: True,
            CONF_REASONING_EFFORT: "medium",
        }
    )
    await entity._async_handle_chat_log(log, [], [])
    reasoning_content = next(
        c
        for c in log.content
        if getattr(getattr(c, "native", None), "type", None) == "reasoning"
    )
    # A combined HA content object must keep its text and calls when its native
    # reasoning projection is omitted. Include a completed historical exchange.
    call = SimpleNamespace(id="historical", tool_name="get_state", tool_args={})
    combined = replace(
        reasoning_content, content="Historical explanation", tool_calls=[call]
    )
    log.content[log.content.index(reasoning_content)] = combined
    reasoning_content = combined
    log.content.extend(
        [
            conversation.ToolResultContent(
                agent_id=entity.entity_id,
                tool_call_id=call.id,
                tool_name=call.tool_name,
                tool_result={"state": "on"},
            ),
            conversation.AssistantContent(
                agent_id=entity.entity_id, native=FakeWebSearchItem()
            ),
            conversation.AssistantContent(
                agent_id=entity.entity_id, content="Historical answer"
            ),
        ]
    )
    retained = tuple(log.content)
    image = tmp_path / "image.png"
    image.write_bytes(b"image-data")
    log.async_add_user_content(
        conversation.UserContent(
            content="Next",
            attachments=[
                conversation.Attachment(
                    media_content_id="media-source://test/image",
                    mime_type="image/png",
                    path=image,
                )
            ],
        )
    )

    options = None
    if change == "admin":
        entity.subentry.data = {**entity.subentry.data, CONF_CHAT_MODEL: "gpt-4.1"}
    else:
        rule = {
            "id": "route",
            "name": "Route",
            "enabled": True,
            "phrases": ["Next"],
            "match_type": "equals",
            "action_type": "model_routing",
            "action": {
                "model": "gpt-4.1",
                "reasoning_effort": None,
                "scope": "request",
                "reset": False,
                "success_response": "Updated",
                "continue_to_ai": True,
            },
            "matching_behavior": "defaults",
            "order": 0,
        }
        rules = RequestRules(
            SimpleNamespace(
                async_load=AsyncMock(return_value={"rules": [rule]}),
                async_save=AsyncMock(),
            )
        )
        await rules.async_initialize()
        runtime = RequestRuleRuntime()
        result = await async_evaluate_rule(
            hass,
            rules,
            runtime,
            "Next",
            log.conversation_id,
            configured_model="gpt-5-mini",
            request_options=entity.subentry.data,
        )
        assert result is not None and not result.consume
        assert runtime.get(log.conversation_id) == {}
        options = runtime.effective_options(
            entity.subentry.data, log.conversation_id, result.request_override
        )
        assert entity.subentry.data[CONF_CHAT_MODEL] == "gpt-5-mini"

    await entity._async_handle_chat_log(log, [], [], request_options=options)
    nonreasoning = requests[1]
    assert nonreasoning["model"] == "gpt-4.1"
    assert not any(item.get("type") == "reasoning" for item in nonreasoning["input"])
    assert {item["type"] for item in nonreasoning["input"]} >= {
        "message",
        "function_call",
        "function_call_output",
        "web_search_call",
    }
    assert any(
        item.get("content") == "Historical explanation"
        for item in nonreasoning["input"]
    )
    assert (
        next(
            item
            for item in nonreasoning["input"]
            if item.get("call_id") == "historical"
        )["type"]
        == "function_call"
    )
    image_content = next(
        item["content"]
        for item in nonreasoning["input"]
        if item.get("role") == "user" and isinstance(item["content"], list)
    )
    assert image_content[1]["type"] == "input_image"
    assert image_content[1]["image_url"].startswith("data:image/png;base64,")
    assert all(
        any(item is content for item in log.content)
        for content in retained
        if not isinstance(
            content, (conversation.ToolResultContent, conversation.SystemContent)
        )
    )
    assert (
        reasoning_content.native.item.model_dump()["encrypted_content"] == "encrypted"
    )

    entity.subentry.data = {**entity.subentry.data, CONF_CHAT_MODEL: "gpt-5-mini"}
    log.async_add_user_content(conversation.UserContent(content="Back"))
    await entity._async_handle_chat_log(log, [], [])
    assert any(item.get("type") == "reasoning" for item in requests[2]["input"])
    assert (
        next(item for item in requests[2]["input"] if item.get("type") == "reasoning")[
            "encrypted_content"
        ]
        == "encrypted"
    )

    # A different connection using the same model can consume the visible
    # history, but cannot consume any previously retained reasoning item.
    entity.entry.runtime_data.base_url = "https://independent.example/v1"
    log.async_add_user_content(
        conversation.UserContent(content="Use the new connection")
    )
    await entity._async_handle_chat_log(
        log,
        [],
        [],
        request_options={
            **entity.subentry.data,
            CONF_API_MODE: API_MODE_RESPONSES,
            CONF_WEB_SEARCH: False,
        },
    )
    assert not any(item["type"] == "reasoning" for item in requests[3]["input"])
    assert any(
        item.get("content") == "Historical explanation" for item in requests[3]["input"]
    )


async def test_nonreasoning_tool_rounds_trimming_and_accounting(
    hass, monkeypatch, tmp_path
):
    """Every input projection uses the filtered history and prepared attachments."""
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses import (
        context_usage_hardening as usage,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_CONTEXT_THRESHOLD,
        CONF_CONTEXT_TRUNCATE_STRATEGY,
        CONTEXT_TRUNCATE_KEEP_RECENT,
    )

    entity, log, create = _control_entity(hass, API_MODE_RESPONSES, [])
    entity.subentry.data.update(
        {
            CONF_CHAT_MODEL: "gpt-4.1",
            CONF_CONTEXT_THRESHOLD: 600,
            CONF_CONTEXT_TRUNCATE_STRATEGY: CONTEXT_TRUNCATE_KEEP_RECENT,
        }
    )
    entity._usage = SimpleNamespace(
        async_record_conversation=AsyncMock(), async_record_request=AsyncMock()
    )
    log.content[1] = conversation.UserContent(content="Old " * 3000)
    log.content.append(
        conversation.AssistantContent(agent_id=entity.entity_id, content="Old answer")
    )
    image = tmp_path / "camera.png"
    image.write_bytes(b"image-data")
    log.async_add_user_content(
        conversation.UserContent(
            content="Current",
            attachments=[
                conversation.Attachment(
                    media_content_id="media-source://test/camera",
                    mime_type="image/png",
                    path=image,
                )
            ],
        )
    )
    reasoning = conversation.AssistantContent(
        agent_id=entity.entity_id, native=FakeReasoningItem()
    )
    log.content.append(reasoning)
    tool = {
        "spec": {
            "name": "get_state",
            "description": "Get state",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "unused"},
    }
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="live",
            tool_name="get_state",
            tool_result={"state": "on"},
        )
    )
    requests, estimates, revisions, matches = [], [], [], []
    original_estimate = usage.estimate_provider_input_tokens
    original_revision = usage.async_prepared_input_revision
    original_applies = usage.ContextInputMeasurement.async_applies_to

    def estimate(items, tools=None):
        estimates.append(deepcopy(items))
        return original_estimate(items, tools)

    async def revision(items):
        revisions.append(deepcopy(items))
        return await original_revision(items)

    async def applies(self, items):
        result = await original_applies(self, items)
        matches.append(result)
        return result

    monkeypatch.setattr(usage, "estimate_provider_input_tokens", estimate)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.async_prepared_input_revision",
        revision,
    )
    monkeypatch.setattr(usage.ContextInputMeasurement, "async_applies_to", applies)

    async def respond(**kwargs):
        requests.append(deepcopy(kwargs))
        if len(requests) == 1:
            call = _function_call("get_state", "{}", "live")
            return FakeStream(
                [
                    _event("response.output_item.added", item=call),
                    _event("response.output_item.done", item=call),
                    _completed_event(),
                ]
            )
        message = SimpleNamespace(type="message")
        return FakeStream(
            [
                _event("response.output_item.added", item=message),
                _event("response.output_text.delta", delta="On"),
                _event("response.output_item.done", item=message),
                _completed_event(),
            ]
        )

    create.side_effect = respond
    await entity._async_handle_chat_log(log, [tool], [])
    assert len(requests) == 2
    assert all(
        not any(item.get("type") == "reasoning" for item in items)
        for items in estimates + revisions
    )
    assert revisions == [request["input"] for request in requests]
    assert matches == [True]
    assert all(request["input"] in estimates for request in requests)
    assert all(
        not any("Old " in str(item) for item in request["input"])
        for request in requests
    )
    assert reasoning in log.content  # Kept with the current turn, only wire-filtered.
    for request in requests:
        assert any("input_image" in str(item) for item in request["input"])
    assert [
        item["type"] for item in requests[1]["input"] if item.get("call_id") == "live"
    ] == ["function_call", "function_call_output"]
    assert all(
        call.kwargs["usage"].input_tokens == 10
        for call in entity._usage.async_record_request.await_args_list
    )


@pytest.mark.parametrize("attachments", [False, True])
async def test_reasoning_filter_uses_final_snapshot_after_attachment_preparation(
    hass, tmp_path, attachments
):
    """The final snapshot wins even if capabilities change during preparation."""
    entity, log, create = _control_entity(hass, API_MODE_RESPONSES, [])
    entity._usage = None
    entity.subentry.data[CONF_CHAT_MODEL] = "gpt-5-mini"
    native = FakeReasoningItem()
    log.content.append(
        conversation.AssistantContent(agent_id=entity.entity_id, native=native)
    )
    image = tmp_path / "image.png"
    image.write_bytes(b"image-data")
    log.async_add_user_content(
        conversation.UserContent(
            content="Next",
            attachments=[
                conversation.Attachment(
                    media_content_id="media-source://test/image",
                    mime_type="image/png",
                    path=image,
                )
            ]
            if attachments
            else None,
        )
    )
    add_attachments = entity._async_add_attachments

    async def prepare(*args):
        await add_attachments(*args)
        entity.subentry.data[CONF_CHAT_MODEL] = "gpt-4.1"

    entity._async_add_attachments = prepare
    message = SimpleNamespace(type="message")
    create.return_value = FakeStream(
        [
            _event("response.output_item.added", item=message),
            _event("response.output_text.delta", delta="Answer"),
            _event("response.output_item.done", item=message),
            _completed_event(),
        ]
    )
    create.side_effect = None
    await entity._async_handle_chat_log(log, [], [])
    request = create.await_args.kwargs
    assert request["model"] == "gpt-4.1"
    assert not any(item.get("type") == "reasoning" for item in request["input"])
    assert any(getattr(content, "native", None) is native for content in log.content)
    assert any("input_image" in str(item) for item in request["input"]) is attachments


async def test_replay_only_response_does_not_repeat_a_completed_action(hass):
    reasoning = FakeReasoningItem()
    entity, log, create = _control_entity(
        hass,
        API_MODE_RESPONSES,
        [
            _control_stream(API_MODE_RESPONSES, "turn_on", {}, "action"),
            FakeStream(
                [
                    _event("response.output_item.added", item=reasoning),
                    _event("response.output_item.done", item=reasoning),
                    _completed_event(),
                ]
            ),
        ],
    )
    entity._execute_function_tool = AsyncMock(
        return_value=conversation.ToolResultContent(
            agent_id=entity.entity_id,
            tool_call_id="action",
            tool_name="turn_on",
            tool_result={"result": "done"},
        )
    )
    tool = {
        "spec": {
            "name": "turn_on",
            "description": "Turn on",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "unused"},
    }
    with pytest.raises(
        HomeAssistantError,
        match="completed without assistant output after tool results",
    ):
        await entity._async_handle_chat_log(log, [tool], [])
    entity._execute_function_tool.assert_awaited_once()
    assert create.await_count == 2
    assert (
        sum(getattr(item, "tool_call_id", None) == "action" for item in log.content)
        == 1
    )
