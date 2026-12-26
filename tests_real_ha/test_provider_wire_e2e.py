"""End-to-end provider-wire acceptance through Home Assistant's public API."""

from __future__ import annotations

from tests_real_ha.entity_service_probe import register_entity_service_probe

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from custom_components.extended_openai_conversation_responses import debug, ha_actions, provider_loop, request
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_REASONING_EFFORT,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    DEFAULT_CONF_FUNCTION_TOOLS,
    GUEST_POLICY_VERSION,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry

_ENTITY_ID = "light.provider_wire"
_TOOL_CALL_ID = "call-provider-wire"
_TOOL_ARGUMENTS = {
    "list": [
        {
            "domain": "light",
            "service": "turn_off",
            "service_data": {"entity_id": [_ENTITY_ID]},
        }
    ]
}


def _chat_sse_tool_call(
    call_id: str = _TOOL_CALL_ID,
    name: str = "execute_services",
    arguments: dict[str, Any] | None = None,
    *,
    raw_arguments: str | None = None,
) -> bytes:
    arguments = _TOOL_ARGUMENTS if arguments is None else arguments
    chunk = {
        "id": "chatcmpl-provider-wire-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": raw_arguments
                                if raw_arguments is not None
                                else json.dumps(arguments, separators=(",", ":")),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _chat_sse_text(text: str) -> bytes:
    chunk = {
        "id": "chatcmpl-provider-wire-2",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _response_object(response_id: str, output: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": 500,
        "model": "gpt-5.6",
        "output": output,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {"effort": "medium", "summary": None},
        "store": False,
        "temperature": None,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": None,
    }


def _responses_sse_tool_call(
    call_id: str = _TOOL_CALL_ID,
    name: str = "execute_services",
    tool_arguments: dict[str, Any] | None = None,
    *,
    raw_arguments: str | None = None,
) -> bytes:
    arguments = (
        raw_arguments
        if raw_arguments is not None
        else json.dumps(
            _TOOL_ARGUMENTS if tool_arguments is None else tool_arguments,
            separators=(",", ":"),
        )
    )
    item = {
        "id": "fc-provider-wire",
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "arguments": "", "status": "in_progress"},
            "sequence_number": 0,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": item,
            "sequence_number": 1,
        },
        {
            "type": "response.completed",
            "response": _response_object("resp-provider-wire-1", [item]),
            "sequence_number": 2,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _response_text_item(text: str) -> dict[str, Any]:
    return {
        "id": "msg-provider-wire",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
                "logprobs": [],
            }
        ],
    }


def _responses_sse_text(text: str) -> bytes:
    item = _response_text_item(text)
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "status": "in_progress", "content": []},
            "sequence_number": 0,
        },
        {
            "type": "response.output_text.delta",
            "content_index": 0,
            "delta": text,
            "item_id": item["id"],
            "logprobs": [],
            "output_index": 0,
            "sequence_number": 1,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": item,
            "sequence_number": 2,
        },
        {
            "type": "response.completed",
            "response": _response_object("resp-provider-wire-2", [item]),
            "sequence_number": 3,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


async def _replay_turn(hass, agent, conversation_id, text):
    """Keep the caller's conversation ID even when older Core drops generated IDs."""
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=conversation_id,
        context=Context(),
        language="en",
        agent_id=agent.entry.entry_id,
    )


def _interrupted_output():
    return [
        {
            "type": "reasoning",
            "id": "rs_partial",
            "summary": [],
            "encrypted_content": "unfinished-secret",
        },
        {
            "type": "function_call",
            "id": "fc_partial",
            "call_id": _TOOL_CALL_ID,
            "name": "execute_services",
            "arguments": json.dumps(_TOOL_ARGUMENTS),
            "status": "completed",
        },
        {**_response_text_item("Discard this partial answer"), "status": "in_progress"},
    ]


@pytest.mark.parametrize(
    "interrupt", ["eof", "cancel_before_call", "cancel_after_call"]
)
async def test_interrupted_response_next_request(hass, monkeypatch, interrupt):
    """The actual next SDK request must be clean even when Core queues deltas."""
    agent = await _agent(hass, API_MODE_RESPONSES)
    effects = await _prepare_service(hass)
    events = [
        {
            "type": "response.output_item.added"
            if index == 2
            else "response.output_item.done",
            "output_index": index,
            "item": item,
            "sequence_number": index,
        }
        for index, item in enumerate(_interrupted_output())
    ]
    if interrupt == "cancel_before_call":
        events = events[:1]
    packet = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    blocked = asyncio.Event()

    class PausedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield packet
            blocked.set()
            await asyncio.Event().wait()

    wire = _install_wire(
        monkeypatch,
        agent,
        [
            packet if interrupt == "eof" else PausedStream(),
            _responses_sse_text("Recovered."),
        ],
    )
    conversation_id = uuid4().hex

    request_turn = _replay_turn(hass, agent, conversation_id, "Turn off the light")
    if interrupt == "eof":
        result = await request_turn
        assert result.response.error_code
        assert result.conversation_id == conversation_id
    else:
        task = asyncio.create_task(request_turn)
        try:
            await asyncio.wait_for(blocked.wait(), 10)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    answer = await _replay_turn(hass, agent, conversation_id, "What happened?")
    assert answer.conversation_id == conversation_id
    assert _speech(answer) == "Recovered."
    assert len(wire.requests) == 2
    body = wire.requests[-1]["body"]["input"]
    for forbidden in (
        "unfinished-secret",
        "rs_partial",
        "fc_partial",
        "Discard this partial answer",
    ):
        assert forbidden not in json.dumps(body)
    parts = [item for item in body if item.get("call_id") == _TOOL_CALL_ID]
    # Cancellation can land before Core publishes the queued call. If it did
    # publish one, a matching error result is required for subsequent replay.
    if parts or interrupt == "eof":
        assert interrupt != "cancel_before_call"
        assert [item["type"] for item in parts] == [
            "function_call",
            "function_call_output",
        ]
        assert json.loads(parts[1]["output"])["result"]["status"] == "error"
    assert not effects


async def test_completed_error_never_publishes_output(hass, monkeypatch):
    """Even a complete-looking reply must fail before its tool call is executed."""
    agent = await _agent(hass, API_MODE_RESPONSES)
    effects = await _prepare_service(hass)
    capabilities = request.request_model_capabilities
    monkeypatch.setattr(
        request,
        "request_model_capabilities",
        lambda *a, **kw: {**capabilities(*a, **kw), "streaming": False},
    )
    broken = _response_object(
        "resp-broken",
        _interrupted_output()[:2] + [_response_text_item("False success")],
    )
    broken["error"] = {"code": "server_error", "message": "Synthetic failure"}
    recovered = _response_object("resp-recovered", [_response_text_item("Recovered.")])
    wire = _install_wire(monkeypatch, agent, [(200, broken), (200, recovered)])
    conversation_id = uuid4().hex
    failed = await _replay_turn(hass, agent, conversation_id, "Turn off the light")
    assert failed.response.error_code
    assert failed.conversation_id == conversation_id
    assert "False success" not in str(failed.response.as_dict())
    answer = await _replay_turn(hass, agent, conversation_id, "What happened?")
    assert _speech(answer) == "Recovered."
    assert answer.conversation_id == conversation_id
    assert len(wire.requests) == 2
    assert not wire.requests[0]["body"].get("stream")
    replay = json.dumps(wire.requests[1]["body"]["input"])
    for forbidden in ("False success", "unfinished-secret", _TOOL_CALL_ID):
        assert forbidden not in replay
    assert not effects


class _ScriptedWire:
    """Intercept only the SDK's outbound HTTP call and return wire-format replies."""

    def __init__(
        self, replies: list[bytes | httpx.AsyncByteStream | tuple[int, dict[str, Any]]]
    ) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def send(
        self, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        del args, kwargs
        body = json.loads(request.content.decode())
        self.requests.append({"path": request.url.path, "body": body})
        index = len(self.requests) - 1
        assert index < len(self._replies), "Unexpected extra OpenAI SDK request"
        reply = self._replies[index]
        if isinstance(reply, tuple):
            status, payload = reply
            return httpx.Response(
                status,
                headers={"content-type": "application/json"},
                json=payload,
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            request=request,
            **({"stream": reply} if isinstance(reply, httpx.AsyncByteStream) else {"content": reply}),
        )


async def _agent(
    hass: HomeAssistant, api_mode: str, model: str = "gpt-5.6", **options: Any
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    entry = _make_entry(
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: api_mode,
            CONF_CHAT_MODEL: model,
            CONF_FUNCTION_TOOLS: [tool],
            **options,
        },
    )
    await _setup_entry(hass, entry)
    return conversation.async_get_agent(hass, entry.entry_id)


def _raw_client(agent: Any) -> Any:
    """Unwrap integration instrumentation while leaving the real SDK intact."""
    client = agent._client
    while hasattr(client, "_delegate"):
        client = client._delegate
    return client


def _install_wire(monkeypatch: Any, agent: Any, replies: list[Any]) -> _ScriptedWire:
    wire = _ScriptedWire(replies)
    # This is deliberately below responses.create/chat.completions.create. The SDK
    # must still serialize the request, choose the endpoint and parse the SSE stream.
    monkeypatch.setattr(_raw_client(agent)._client, "send", wire.send)
    return wire


@pytest.mark.parametrize("when", ["before_menu", "before_send", "during_selection"])
async def test_camera_menu_retires_changed_sources_or_permissions(
    hass, monkeypatch, hass_admin_user, when,
):
    from custom_components.extended_openai_conversation_responses import conversation as runtime, entity
    from custom_components.extended_openai_conversation_responses.camera_inspection import CAMERA_TOOL
    from homeassistant.components import camera
    from homeassistant.helpers import entity_registry as er
    from homeassistant.setup import async_setup_component
    from tests_real_ha.test_user_permission_acceptance import _say_as_user

    fetches = []

    class Still(camera.Camera):
        _attr_should_poll = False
        _attr_name = "Synthetic camera"
        _attr_unique_id = "synthetic-camera-original"

        async def async_camera_image(self, width=None, height=None):
            fetches.append(self.unique_id)
            return None

    agent = await _agent(hass, API_MODE_RESPONSES, model="gpt-6.1-terra", camera_inspection=True)
    assert await async_setup_component(hass, "camera", {})
    component = hass.data[camera.DATA_COMPONENT]
    original = Still()
    await component.async_add_entities([original])
    await hass.async_block_till_done()
    entity_id = original.entity_id
    async_expose_entity(hass, "conversation", entity_id, True)
    replacement = Still()
    replacement._attr_unique_id = "synthetic-camera-replacement"
    replacement._attr_name = "Different camera at the same ID"
    replacement.entity_id = entity_id
    wire = _install_wire(monkeypatch, agent, [
        _responses_sse_tool_call(name=CAMERA_TOOL, tool_arguments={"entity_id": entity_id}),
        _responses_sse_text("The camera is unavailable."),
    ])

    async def replace_camera():
        await original.async_remove(force_remove=True)
        registry = er.async_get(hass)
        if registry.async_get(entity_id):
            registry.async_remove(entity_id)
        await component.async_add_entities([replacement])
        assert replacement.entity_id == entity_id
        async_expose_entity(hass, "conversation", entity_id, True)

    async def replace_after_offer(*args, **kwargs):
        response = await wire.send(*args, **kwargs)
        if len(wire.requests) == 1:
            tools = wire.requests[0]["body"]["tools"]
            assert any(t.get("name") == CAMERA_TOOL and entity_id in t["description"] for t in tools)
            await replace_camera()
        return response

    prepare = runtime.async_prepare_exposed_entity_context
    async def replace_before_menu(*args, **kwargs):
        await prepare(*args, **kwargs)
        await replace_camera()

    revision = entity.async_prepared_input_revision
    async def hide_before_send(*args, **kwargs):
        result = await revision(*args, **kwargs)
        async_expose_entity(hass, "conversation", entity_id, False)
        return result

    if when == "before_menu":
        monkeypatch.setattr(runtime, "async_prepare_exposed_entity_context", replace_before_menu)
    elif when == "before_send":
        monkeypatch.setattr(entity, "async_prepared_input_revision", hide_before_send)
    else:
        monkeypatch.setattr(_raw_client(agent)._client, "send", replace_after_offer)
    result = await _say_as_user(hass, agent, hass_admin_user, "Is a parcel visible?")
    assert not fetches
    if when != "during_selection":
        assert not wire.requests
        assert result.response.error_code
        return
    assert len(wire.requests) == 2
    assert "camera_denied_or_unavailable" in str(wire.requests[1]["body"])
    assert "input_image" not in str(wire.requests[1]["body"])
    assert not fetches


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_complex_function_schema_survives_real_sdk_request_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Only HTTP transport is mocked; the SDK serializes the complete schema."""
    schema = {
        "type": "object",
        "properties": {
            "targets": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_id": {"type": "string", "description": "Lumière 東京"},
                        "brightness": {
                            "type": ["integer", "null"],
                            "minimum": 0,
                            "maximum": 255,
                        },
                        "mode": {
                            "type": "string",
                            "enum": [f"mode_{index}" for index in range(24)],
                        },
                    },
                    "required": ["entity_id"],
                    "additionalProperties": False,
                },
            },
            "metadata": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        "required": ["targets"],
        "additionalProperties": False,
    }
    tool = {
        "spec": {
            "name": "complex_schema_wire",
            "description": "Nested actions for Éireann 東京",
            "parameters": schema,
        },
        "function": {"type": "template", "value_template": "ok"},
        "enabled": True,
    }
    entry = _make_entry(
        "Complex schema wire",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: api_mode,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [tool],
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _responses_sse_text("Schema sent")
            if api_mode == API_MODE_RESPONSES
            else _chat_sse_text("Schema sent")
        ],
    )
    result = await _say(hass, agent)
    assert _speech(result) == "Schema sent"
    body = wire.requests[0]["body"]
    emitted = next(
        item
        for item in body["tools"]
        if (
            item.get("name")
            if api_mode == API_MODE_RESPONSES
            else item.get("function", {}).get("name")
        )
        == "complex_schema_wire"
    )
    assert (
        emitted["parameters"]
        if api_mode == API_MODE_RESPONSES
        else emitted["function"]["parameters"]
    ) == schema


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    ("service_data", "expected_brightness"),
    [
        ({"entity_id": [_ENTITY_ID], "brightness": 100}, 100),
        ({"entity_id": [_ENTITY_ID], "brightness": "100"}, 100),
        ({"entity_id": [_ENTITY_ID], "brightness": None}, None),
        ({"entity_id": [_ENTITY_ID], "brightness": [100]}, None),
        ({"entity_id": [_ENTITY_ID], "brightness": 256}, None),
        ({"entity_id": [_ENTITY_ID], "brightness": 100, "unknown": True}, None),
        (None, None),
        ([], None),
    ],
)
async def test_provider_argument_shapes_gate_real_ha_service(
    hass: HomeAssistant,
    monkeypatch: Any,
    api_mode: str,
    service_data: Any,
    expected_brightness: int | None,
) -> None:
    """The SDK JSON, configured schema, and HA service see one typed boundary."""
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    service_schema = tool["spec"]["parameters"]["properties"]["list"]["items"][
        "properties"
    ]["service_data"]
    service_schema["properties"]["brightness"] = {
        "type": "integer",
        "minimum": 0,
        "maximum": 255,
    }
    service_schema["additionalProperties"] = False
    entry = _make_entry(
        "Typed service wire",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: api_mode,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [tool],
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    calls = []

    async def turn_on(call: Any) -> None:
        calls.append(call)

    register_entity_service_probe(hass, "light", "turn_on", turn_on)
    hass.states.async_set(_ENTITY_ID, "off")
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    arguments = {
        "list": [
            {
                "domain": "light",
                "service": "turn_on",
                "service_data": service_data,
            }
        ]
    }
    first = (
        _responses_sse_tool_call(tool_arguments=arguments)
        if api_mode == API_MODE_RESPONSES
        else _chat_sse_tool_call(arguments=arguments)
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            first,
            (
                _responses_sse_text("Done")
                if api_mode == API_MODE_RESPONSES
                else _chat_sse_text("Done")
            ),
        ],
    )
    await _say(hass, agent)
    if expected_brightness is None:
        assert calls == []
    else:
        assert len(calls) == 1
        assert calls[0].data["brightness"] == expected_brightness
        assert type(calls[0].data["brightness"]) is int
    assert wire.requests[0]["path"] == (
        "/v1/responses" if api_mode == API_MODE_RESPONSES else "/v1/chat/completions"
    )


async def _prepare_service(hass: HomeAssistant) -> list[Any]:
    calls: list[Any] = []

    async def turn_off(call: Any) -> None:
        calls.append(call)

    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    hass.states.async_set(_ENTITY_ID, "on", {"friendly_name": "Provider Wire"})
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    return calls


async def _say(hass: HomeAssistant, agent: Any) -> conversation.ConversationResult:
    return await conversation.async_converse(
        hass=hass,
        text="Turn off the provider wire test light",
        conversation_id=None,
        context=Context(),
        language="en",
        agent_id=agent.entry.entry_id,
    )


def _speech(result: conversation.ConversationResult) -> str:
    assert result.response.error_code is None
    return result.response.as_dict()["speech"]["plain"]["speech"]


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
@pytest.mark.parametrize("failure", [None, "prompt_filter_results", "prompt_annotations", "choice"], ids=["success", "prompt-results", "prompt-annotations", "choice"])
async def test_foreground_chat_checks_azure_prompt_and_choice_filters(
    hass, monkeypatch, streaming, failure
):
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request, "request_model_capabilities",
            lambda *args, **kwargs: {**capabilities(*args, **kwargs), "streaming": False},
        )
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    text = "Provider text."
    frame = json.loads(_chat_sse_text(text).splitlines()[0].removeprefix(b"data: "))
    choice = frame["choices"][0]
    allowed = {"hate": {"filtered": False, "severity": "safe"}}
    denied = {"error": {"code": "content_filter_error"}}
    annotations = {
        key: [{"content_filter_results": denied if failure == key else allowed}]
        for key in ("prompt_filter_results", "prompt_annotations")
    }
    choice["content_filter_results"] = denied if failure == "choice" else allowed
    usage = {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14}
    if streaming:
        # A late prompt annotation may arrive after the text and stop signal.
        empty_frame = {**frame, "choices": []}
        frames = [frame, {**empty_frame, **annotations}, {**empty_frame, "usage": usage}]
        reply = ("".join(f"data: {json.dumps(item)}\n\n" for item in frames) + "data: [DONE]\n\n").encode()
    else:
        choice["message"] = choice.pop("delta")
        reply = (200, {**frame, **annotations, "object": "chat.completion", "usage": usage})
    wire = _install_wire(monkeypatch, agent, [reply])

    result = await _say(hass, agent)
    if failure:
        assert result.response.error_code is not None
        assert "content filtering failed" in json.dumps(result.response.as_dict())
        assert text not in json.dumps(result.response.as_dict())
    else:
        assert _speech(result) == text
    assert wire.requests[0]["body"]["stream"] is streaming
    run = (await agent._usage.async_backup_data())["runs"][-1]
    assert run["total_tokens"] == 14
    assert run["successful"] is (failure is None)
    assert run["failed_request_count"] == int(failure is not None)


def _tool_result_from_chat_request(request: dict[str, Any]) -> dict[str, Any]:
    tool_message = next(
        item for item in request["messages"] if item.get("role") == "tool"
    )
    assert tool_message["tool_call_id"] == _TOOL_CALL_ID
    return json.loads(tool_message["content"])


def _tool_result_from_responses_request(request: dict[str, Any]) -> dict[str, Any]:
    tool_item = next(
        item for item in request["input"] if item.get("type") == "function_call_output"
    )
    assert tool_item["call_id"] == _TOOL_CALL_ID
    return json.loads(tool_item["output"])


async def test_chat_completions_real_sdk_wire_executes_ha_service_once(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [_chat_sse_tool_call(), _chat_sse_text("The test light is off.")],
    )

    result = await _say(hass, agent)

    assert _speech(result) == "The test light is off."
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ENTITY_ID]
    assert [request["path"] for request in wire.requests] == [
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    assert wire.requests[0]["body"]["stream"] is True
    assert any(
        tool["function"]["name"] == "execute_services"
        for tool in wire.requests[0]["body"]["tools"]
    )
    tool_result = _tool_result_from_chat_request(wire.requests[1]["body"])
    assert tool_result["result"][0]["success"] is True


async def test_responses_real_sdk_wire_executes_ha_service_once(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    agent = await _agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [_responses_sse_tool_call(), _responses_sse_text("The test light is off.")],
    )

    result = await _say(hass, agent)

    assert _speech(result) == "The test light is off."
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ENTITY_ID]
    assert [request["path"] for request in wire.requests] == [
        "/v1/responses",
        "/v1/responses",
    ]
    assert wire.requests[0]["body"]["stream"] is True
    assert any(
        tool["type"] == "function" and tool["name"] == "execute_services"
        for tool in wire.requests[0]["body"]["tools"]
    )
    tool_result = _tool_result_from_responses_request(wire.requests[1]["body"])
    assert tool_result["result"][0]["success"] is True


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
@pytest.mark.parametrize("api_mode", [API_MODE_AUTO, API_MODE_CHAT_COMPLETIONS])
async def test_gpt_62_assist_tools_use_responses(hass, monkeypatch, model, api_mode):
    agent = await _agent(
        hass,
        api_mode,
        model,
        **{CONF_REASONING_EFFORT: "low", CONF_TEMPERATURE: 0.4, CONF_TOP_P: 0.7},
    )
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch, agent, [_responses_sse_tool_call(), _responses_sse_text("Done.")]
    )

    result = await _say(hass, agent)

    if api_mode == API_MODE_CHAT_COMPLETIONS:
        assert result.response.error_code is not None
        assert "does not support function/tool calling" in (
            result.response.as_dict()["speech"]["plain"]["speech"]
        )
        assert wire.requests == calls == []
        return

    assert _speech(result) == "Done."
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ENTITY_ID]
    assert [request["path"] for request in wire.requests] == ["/v1/responses"] * 2
    for request in wire.requests:
        body = request["body"]
        assert body["model"] == model
        assert body["stream"] is True
        assert body["reasoning"] == {"effort": "low"}
        assert {"temperature", "top_p", "logprobs", "top_logprobs", "max_tokens"}.isdisjoint(body)
        assert "message.output_text.logprobs" not in body.get("include", [])
    assert _tool_result_from_responses_request(wire.requests[1]["body"])["result"][0]["success"]


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_duplicate_nested_arguments_recover_without_dispatch(hass, monkeypatch, api_mode):
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_FUNCTION_TOOL_ERROR_RECOVERY,
    )

    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["parameters"]["properties"].pop("delay")
    entry = _make_entry(
        "Duplicate key wire",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: api_mode,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [tool],
            CONF_FUNCTION_TOOL_ERROR_RECOVERY: True,
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    calls = await _prepare_service(hass)
    arguments = (
        '{"list":[{"domain":"light","service":"turn_on","service_data":'
        f'{{"entity_id":["light.invalid"],"entity_id":["{_ENTITY_ID}"]}}}}]}}'
    )
    if api_mode == API_MODE_RESPONSES:
        first = _responses_sse_tool_call(raw_arguments=arguments)
        followup = _responses_sse_text("No action was taken.")
        read_result = _tool_result_from_responses_request
    else:
        first = _chat_sse_tool_call(raw_arguments=arguments)
        followup = _chat_sse_text("No action was taken.")
        read_result = _tool_result_from_chat_request
    wire = _install_wire(monkeypatch, agent, [first, followup])

    assert _speech(await _say(hass, agent)) == "No action was taken."
    assert calls == []
    assert len(wire.requests) == 2
    retry = wire.requests[1]["body"]
    assert read_result(retry)["result"]["code"] == "invalid_json"
    if api_mode == API_MODE_RESPONSES:
        retained = next(item for item in retry["input"] if item["type"] == "function_call")
    else:
        retained = next(message["tool_calls"][0]["function"] for message in retry["messages"] if message.get("tool_calls"))
    assert retained["arguments"] == arguments


async def test_terminal_responses_call_status_conflict_prevents_service_dispatch(hass, monkeypatch):
    agent = await _agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    events = [
        json.loads(line.removeprefix("data: "))
        for line in _responses_sse_tool_call().decode().splitlines()
        if line
    ]
    events[-1]["response"]["output"][0]["status"] = "incomplete"
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    wire = _install_wire(monkeypatch, agent, [body])

    result = await _say(hass, agent)
    assert result.response.error_code is not None
    assert calls == []
    assert len(wire.requests) == 1


async def test_debug_event_capture_failure_preserves_wire_effects_history_and_usage(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = await _agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    manager = debug.get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    answer = _responses_sse_text("The test light is off.")
    answer = answer.replace(
        b'"usage": null',
        b'"usage": {"input_tokens": 20, "output_tokens": 2, "total_tokens": 22}',
    )

    async def exercise(enabled):
        manager.configure(enabled=enabled)
        calls.clear()
        wire = _install_wire(
            monkeypatch, agent,
            [_responses_sse_tool_call(), answer, _responses_sse_text("Yes.")],
        )
        result = await _say(hass, agent)
        assert _speech(result) == "The test light is off."
        assert len(wire.requests) == 2
        run = agent._usage.runs[-1]
        followup = await conversation.async_converse(
            hass=hass, text="Was that done?", conversation_id=result.conversation_id,
            context=Context(), language="en", agent_id=agent.entry.entry_id,
        )
        assert _speech(followup) == "Yes."
        assert len(wire.requests) == 3
        history = wire.requests[2]["body"]["input"]
        assert any(
            "The test light is off." in json.dumps(item)
            for item in history if item.get("role") == "assistant"
        )
        usage = [request for request in agent._usage.requests if request.run_id == run.run_id]
        return (
            [item["path"] for item in wire.requests],
            [call.data for call in calls],
            _tool_result_from_responses_request(wire.requests[1]["body"]),
            _tool_result_from_responses_request(wire.requests[2]["body"]),
            [(request.request_stage, request.successful, request.total_tokens) for request in usage],
            run,
        )

    baseline = await exercise(False)
    assert manager.summaries() == []
    captured = await exercise(True)
    assert captured[:-1] == baseline[:-1]
    healthy = manager.summaries()[1]
    assert healthy["capture_incomplete"] is False
    capture = manager.get(healthy["debug_id"])
    first, second = capture["provider_requests"]
    assert first["sdk_submissions"] == second["sdk_submissions"] == 1
    assert not first["after_tool"] and second["after_tool"]
    assert 0 < second["remaining_reply_ms"] <= first["remaining_reply_ms"] <= 180_000
    [tool_call] = capture["payload_latency_diagnostics"]["function_tool_calls"]
    assert tool_call["result_characters"] == len(
        json.dumps(captured[2]["result"], ensure_ascii=False, separators=(",", ":"))
    )

    def broken_event_capture(*_args):
        raise RuntimeError("injected event serialization failure")

    monkeypatch.setattr(debug.DebugProviderRequest, "add_event", broken_event_capture)
    degraded = await exercise(True)
    summary = manager.summaries()[1]
    assert degraded[:-1] == baseline[:-1]
    assert len(degraded[1]) == 1
    assert degraded[4] == [("initial", True, 0), ("after_tool", True, 22)]
    assert summary["capture_incomplete"] is True
    assert summary["successful"] is True
    assert summary["total_tokens"] == degraded[-1].total_tokens == 22
    assert summary["usage_run_id"] == degraded[-1].run_id
    assert summary["resolved_conversation_id"] == degraded[-1].home_assistant_conversation_id


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("same_conversation", [True, False])
@pytest.mark.parametrize("failure", [400, 429, 503, "malformed"])
async def test_toggle_receipt_and_replay_scope(
    hass, monkeypatch, mode, same_conversation, failure
):
    """A missing answer must not invite the user to bypass the replay guard."""
    agent = await _agent(hass, mode)
    states = ["off"]
    attributes = {"friendly_name": "Provider Wire"}

    async def toggle(call):
        assert _ENTITY_ID in call.data["entity_id"]
        states.append("on" if hass.states.get(_ENTITY_ID).state == "off" else "off")
        hass.states.async_set(_ENTITY_ID, states[-1], attributes, context=call.context)

    register_entity_service_probe(hass, "light", "toggle", toggle)
    hass.states.async_set(_ENTITY_ID, states[0], attributes)
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    arguments = deepcopy(_TOOL_ARGUMENTS)
    arguments["list"][0]["service"] = "toggle"

    def invoke(ident):
        if mode == API_MODE_CHAT_COMPLETIONS:
            return _chat_sse_tool_call(ident, arguments=arguments)
        return _responses_sse_tool_call(ident, tool_arguments=arguments)

    reply = _chat_sse_text if mode == API_MODE_CHAT_COMPLETIONS else _responses_sse_text
    fault = (
        b"data: invalid-json\n\n"
        if failure == "malformed"
        else (failure, {"error": {"message": "Service failure"}})
    )
    wire = _install_wire(
        monkeypatch, agent,
        [invoke("call_first"), fault, invoke("call_next"), reply("Second response.")],
    )
    cid = uuid4().hex
    text = "Toggle the Provider Wire light"
    first = await _replay_turn(hass, agent, cid, text)
    speech = first.response.as_dict()["speech"]["plain"]["speech"]
    assert first.response.error_code
    assert speech.startswith("Home Assistant accepted the command.")
    assert "Check the result before repeating" in speech
    assert _ENTITY_ID not in speech and "new conversation" not in speech.lower()
    assert states == ["off", "on"]
    assert len(wire.requests) == 2

    second = await _replay_turn(hass, agent, cid if same_conversation else uuid4().hex, text)
    speech = second.response.as_dict()["speech"]["plain"]["speech"]
    if same_conversation:
        assert second.response.error_code
        assert "not acknowledged" in speech and "Check the result" in speech
        assert "new conversation" not in speech.lower()
        assert "accepted the command" not in speech
        assert states == ["off", "on"]
        assert len(wire.requests) == 3
    else:
        assert not second.response.error_code
        assert speech == "Second response."
        assert states == ["off", "on", "off"]
        assert len(wire.requests) == 4


def _control_reply_timers(monkeypatch):
    """Retain the real task-cancelling timer, controlling only when it fires."""
    timers = []

    def start(when):
        timers.append(asyncio.timeout_at(when))
        return timers[-1]

    monkeypatch.setattr(
        provider_loop, "asyncio",
        SimpleNamespace(get_running_loop=asyncio.get_running_loop, timeout_at=start),
    )
    return timers


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("satellite", [False, True])
async def test_provider_http_deadline_and_retry_after(hass, monkeypatch, mode, satellite):
    """A long Retry-After never sleeps and resubmits a home prompt."""
    agent = await _agent(hass, mode, provider_timeout=44, satellite_provider_timeout=22)
    raw = _raw_client(agent)
    calls = await _prepare_service(hass)
    attempts = []

    async def send(request, *args, **kwargs):
        attempts.append(request.extensions["timeout"])
        assert "timeout" not in json.loads(request.content)
        return httpx.Response(
            429, headers={"retry-after": "120"},
            json={"error": {"message": "Unavailable", "code": "rate_limit_exceeded"}},
            request=request,
        )

    monkeypatch.setattr(raw._client, "send", send)
    async with asyncio.timeout(10):
        result = await conversation.async_converse(
            hass=hass, text="Turn off the light", context=Context(), language="en",
            conversation_id=None, agent_id=agent.entry.entry_id,
            satellite_id="assist_satellite.test" if satellite else None,
        )
    assert result.response.error_code
    assert "accepted the command" not in result.response.as_dict()["speech"]["plain"]["speech"]
    assert calls == [] and raw.max_retries == 0
    assert len(agent._usage.requests) == 1
    [phases] = attempts
    assert phases["connect"] == 5
    assert phases["write"] == phases["pool"] == phases["read"]
    limit = 22 if satellite else 44
    assert limit - 10 < phases["read"] <= limit


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("stage", ["connect", "first_byte", "partial", "after_tool"])
async def test_deadline_closes_stalled_request_without_restarting_it(
    hass, monkeypatch, mode, stage
):
    """Exercise the real SDK's connect, first byte and incomplete SSE paths."""
    agent = await _agent(hass, mode)
    calls = await _prepare_service(hass)
    timers = _control_reply_timers(monkeypatch)
    closed = asyncio.Event()
    chat = mode == API_MODE_CHAT_COMPLETIONS
    invoke = _chat_sse_tool_call() if chat else _responses_sse_tool_call()

    async def stall():
        timers[-1].reschedule(0)
        await asyncio.Event().wait()

    class Stalled(httpx.AsyncByteStream):
        async def __aiter__(self):
            if stage == "partial":
                # Even a complete tool delta is not a terminal provider event.
                yield invoke.split(b"\n\n", maxsplit=1)[0] + b"\n\n"
            await stall()

        async def aclose(self):
            closed.set()

    if stage == "connect":
        async def send(*args, **kwargs):
            try:
                await stall()
            finally:
                closed.set()
        monkeypatch.setattr(_raw_client(agent)._client, "send", send)
    else:
        wire = _install_wire(
            monkeypatch, agent, ([invoke] if stage == "after_tool" else []) + [Stalled()]
        )
    async with asyncio.timeout(10):
        result = await _say(hass, agent)
    assert closed.is_set()
    speech = result.response.as_dict()["speech"]["plain"]["speech"]
    assert result.response.error_code and "model reply timed out" in speech
    assert ("accepted the command" in speech) is (stage == "after_tool")
    assert len(calls) == int(stage == "after_tool")
    assert len(timers) == len(agent._usage.requests) == 1 + len(calls)
    assert timers[-1].expired()
    if stage != "connect":
        assert len(wire.requests) == len(timers)
    assert agent._usage.requests[-1].error_type == "ProviderDeadlineExceeded"


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_spent_reply_limit_preserves_in_flight_tool(hass, monkeypatch, mode):
    """Let an accepted invocation settle. No extra inference after it does."""
    agent = await _agent(hass, mode)
    timers = _control_reply_timers(monkeypatch)
    calls = []
    deadlines = []
    create = provider_loop.ProviderDeadline.__init__

    def observe(self, options, purpose):
        create(self, options, purpose)
        deadlines.append(self)

    async def turn_off(call):
        [timer] = timers
        assert not timer.expired()
        deadlines[0]._end = asyncio.get_running_loop().time()
        await asyncio.sleep(0)
        calls.append(call)

    monkeypatch.setattr(provider_loop.ProviderDeadline, "__init__", observe)
    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    hass.states.async_set(_ENTITY_ID, "on")
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    action = _chat_sse_tool_call() if mode == API_MODE_CHAT_COMPLETIONS else _responses_sse_tool_call()
    wire = _install_wire(monkeypatch, agent, [action])
    result = await _say(hass, agent)
    speech = result.response.as_dict()["speech"]["plain"]["speech"]
    assert result.response.error_code and "model reply timed out" in speech
    assert "accepted the command" in speech
    assert len(calls) == len(wire.requests) == len(timers) == 1


async def test_second_provider_request_failure_does_not_repeat_side_effect(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(),
            (
                400,
                {
                    "error": {
                        "message": "provider-wire failure after tool execution",
                        "type": "invalid_request_error",
                        "param": None,
                        "code": "provider_wire_test",
                    }
                },
            ),
        ],
    )

    result = await _say(hass, agent)

    assert result.response.error_code is not None
    assert (
        "problem talking to OpenAI"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )
    speech = result.response.as_dict()["speech"]["plain"]["speech"]
    assert speech.startswith("Home Assistant accepted the command.")
    assert "Check the result before repeating" in speech
    assert _ENTITY_ID not in speech
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ENTITY_ID]
    assert len(wire.requests) == 2
    # The failed second request reached the SDK only after the integration had
    # serialized the real tool result; the side effect is never replayed/retried.
    tool_result = _tool_result_from_chat_request(wire.requests[1]["body"])
    assert tool_result["result"][0]["success"] is True


@pytest.mark.parametrize("initially_exposed", [False, True])
async def test_provider_tool_cannot_use_stale_guest_entity_exposure(
    hass: HomeAssistant,
    monkeypatch: Any,
    initially_exposed: bool,
) -> None:
    """An old provider proposal cannot borrow exposure added or revoked in flight."""
    entity_id = _ENTITY_ID
    hass.states.async_set(entity_id, "on")
    async_expose_entity(hass, conversation.DOMAIN, entity_id, initially_exposed)
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    entry = _make_entry(
        title="Guest exposure provider race",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [tool],
            CONF_GUEST_MODE_ENABLED: True,
            CONF_GUEST_FUNCTION_POLICY: "custom",
            CONF_GUEST_ALLOWED_FUNCTION_NAMES: ["execute_services"],
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    await agent._guest_mode.async_update_trusted(indefinite=True)

    calls: list[Any] = []

    async def turn_off(call: Any) -> None:
        calls.append(call)

    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    provider_entered = asyncio.Event()
    release_provider = asyncio.Event()
    permission_entered = asyncio.Event()
    release_permission = asyncio.Event()
    real_permission = ha_actions.async_require_control_permission

    async def pause_permission(
        permission_hass: HomeAssistant,
        entity_ids: set[str],
        *,
        context=None,
    ) -> None:
        permission_entered.set()
        await release_permission.wait()
        await real_permission(permission_hass, entity_ids, context=context)

    monkeypatch.setattr(
        ha_actions, "async_require_control_permission", pause_permission
    )

    wire = _ScriptedWire(
        [_chat_sse_tool_call(), _chat_sse_text("The request was handled safely.")]
    )

    async def gated_send(
        request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        del args, kwargs
        body = json.loads(request.content.decode())
        wire.requests.append({"path": request.url.path, "body": body})
        provider_entered.set()
        await release_provider.wait()
        index = len(wire.requests) - 1
        body = (
            _chat_sse_tool_call()
            if index == 0
            else _chat_sse_text("The request was handled safely.")
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body,
            request=request,
        )

    raw = _raw_client(agent)
    monkeypatch.setattr(raw, "max_retries", 0)
    monkeypatch.setattr(raw._client, "send", gated_send)
    pending = asyncio.create_task(
        conversation.async_converse(
            hass=hass,
            text="Turn off the provider wire test light",
            conversation_id=None,
            context=Context(),
            language="en",
            agent_id=agent.entry.entry_id,
        )
    )
    await asyncio.wait_for(provider_entered.wait(), timeout=10)

    if initially_exposed:
        release_provider.set()
        await asyncio.wait_for(permission_entered.wait(), timeout=10)
        async_expose_entity(hass, conversation.DOMAIN, entity_id, False)
        await hass.async_block_till_done()
        release_permission.set()
    else:
        # The model request was built while this target was forbidden. Making it
        # visible now must not expand the authorization carried by that request.
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
        await hass.async_block_till_done()
        release_provider.set()

    result = await asyncio.wait_for(pending, timeout=10)
    assert calls == []
    if initially_exposed:
        # Revocation also invalidates the admitted guest continuity scope.
        assert result.response.error_code is not None
        assert len(wire.requests) == 1
        return
    assert _speech(result) == "The request was handled safely."
    assert len(wire.requests) == 2
    tool_result = _tool_result_from_chat_request(wire.requests[1]["body"])
    tool_results = tool_result.get("result")
    assert not (
        isinstance(tool_results, list)
        and any(
            isinstance(item, dict) and item.get("success") is True
            for item in tool_results
        )
    )


async def test_lost_tool_ack_replay_does_not_reuse_revoked_guest_exposure(
    hass: HomeAssistant,
    monkeypatch: Any,
) -> None:
    """A committed guest action stays singular after exposure is revoked and replayed."""
    hass.states.async_set(_ENTITY_ID, "on")
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    entry = _make_entry(
        title="Guest exposure replay",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
            CONF_GUEST_MODE_ENABLED: True,
            CONF_GUEST_FUNCTION_POLICY: "custom",
            CONF_GUEST_ALLOWED_FUNCTION_NAMES: ["execute_services"],
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    await agent._guest_mode.async_update_trusted(indefinite=True)

    calls: list[Any] = []

    async def turn_off(call: Any) -> None:
        calls.append(call)

    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    requests: list[dict[str, Any]] = []

    async def send(request: httpx.Request, *args: Any, **kwargs: Any) -> httpx.Response:
        del args, kwargs
        requests.append(
            {"path": request.url.path, "body": json.loads(request.content.decode())}
        )
        index = len(requests) - 1
        if index in {0, 2}:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_chat_sse_tool_call(),
                request=request,
            )
        if index == 1:
            assert (
                _tool_result_from_chat_request(requests[1]["body"])["result"][0][
                    "success"
                ]
                is True
            )
            raise httpx.ConnectError(
                "provider lost completed tool result", request=request
            )
        if index == 3:
            replay_result = _tool_result_from_chat_request(requests[3]["body"])
            assert json.loads(replay_result["result"])["reason"] == "guest_mode"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_chat_sse_text("Recovered without repeating the action."),
            request=request,
        )

    raw = _raw_client(agent)
    monkeypatch.setattr(raw, "max_retries", 0)
    monkeypatch.setattr(raw._client, "send", send)
    conversation_id = uuid4().hex

    async def turn(text: str) -> conversation.ConversationResult:
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=conversation_id,
            context=Context(),
            language="en",
            agent_id=agent.entry.entry_id,
        )

    first = await turn("Turn off the provider wire test light")
    assert first.response.error_code is not None
    assert len(calls) == 1
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, False)
    await hass.async_block_till_done()

    replay = await turn("Retry the interrupted action")
    assert replay.response.error_code is None
    assert len(calls) == 1
    recovered = await turn("Continue without repeating that action")
    assert _speech(recovered) == "Recovered without repeating the action."
    assert len(calls) == 1
    assert len(requests) == 5


@pytest.mark.parametrize("kind", ["chat_image", "responses_image", "responses_reasoning"])
@pytest.mark.parametrize("strategy", ["keep_recent", "summary", "summary_failure"])
async def test_native_chat_log_eviction_keeps_fitting_recent_turns(hass, kind, strategy):
    """Run the provider-handler matrix with genuine HA content accumulation."""
    from tests.test_context_followup_chat import test_prepared_eviction_preserves_newer_turns

    await test_prepared_eviction_preserves_newer_turns(hass, kind, strategy)
