"""Malformed SDK streams yield handled errors on both public processing paths."""

import json

import httpx
import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.debug import (
    get_debug_manager,
)
from homeassistant.components import conversation
from tests_real_ha.chat_sessions import async_get_chat_session
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_cross_feature_acceptance import _say as _say_in_history
from tests_real_ha.test_provider_input_history import _owned_chat_session
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _install_wire,
    _prepare_service,
    _responses_sse_text,
    _responses_sse_tool_call,
    _say,
    _speech,
)


def _duplicated_native_content():
    events = _responses_sse_text("Invalid repeated content").decode().split("\n\n")
    result = []
    for event in events:
        if not event:
            continue
        result.append(event)
        if (
            json.loads(event.removeprefix("data: "))["type"]
            == "response.output_item.done"
        ):
            result.append(event)
    return ("\n\n".join(result) + "\n\n").encode()


@pytest.mark.parametrize("field", ["name", "call_id"])
@pytest.mark.parametrize("omitted", [False, True], ids=["conflict", "omission"])
async def test_unindexed_tool_completion_preserves_opening_identity(
    hass, monkeypatch, field, omitted
):
    agent = await _agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    events = [
        json.loads(line.removeprefix("data: "))
        for line in _responses_sse_tool_call("call-unindexed").decode().splitlines()
        if line
    ]
    added, done, _ = events
    del added["output_index"], done["output_index"]
    if omitted:
        del added["item"][field]
    else:
        added["item"][field] = "contradictory-opening-value"
    stream = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
    wire = _install_wire(monkeypatch, agent, [stream, _responses_sse_text("Ready")])

    with _owned_chat_session(hass, agent) as session:
        cid = session.conversation_id
    result = await _say_in_history(
        hass, agent, "Turn off the provider wire test light", cid
    )
    if omitted:
        assert _speech(result) == "Ready"
        assert len(calls) == 1
        retained = wire.requests[1]["body"]["input"]
        [call, receipt] = [
            item
            for item in retained
            if item.get("type") in {"function_call", "function_call_output"}
        ]
        assert call["type"] == "function_call" and call["name"] == "execute_services"
        assert receipt["type"] == "function_call_output"
        assert call["call_id"] == receipt["call_id"] == "call-unindexed"
    else:
        assert calls == []
        assert result.response.error_code is not None
        assert len(wire.requests) == 1
        followup = await _say_in_history(hass, agent, "Are you ready?", cid)
        assert _speech(followup) == "Ready"
        assert followup.conversation_id == cid
        retained = wire.requests[1]["body"]["input"]
        assert not any(
            item.get("type") in {"function_call", "function_call_output"}
            for item in retained
        )
        assert calls == []


@pytest.mark.parametrize(
    "decision",
    ["allowed", "blocked", "filter-error", "prompt-blocked", "blocked-length"],
)
async def test_azure_filter_decisions_control_summary_retention(
    hass, monkeypatch, decision
):
    entry = _make_entry(
        include_ai_task=False,
        base_url="https://resource.openai.azure.com",
        data={"api_provider": "azure", "api_version": "2024-10-21"},
        conversation_options={
            "api_mode": API_MODE_CHAT_COMPLETIONS,
            "azure_model": "gpt-4o",
            "chat_model": "gpt-4o",
            "prompt": "System",
            "context_threshold": 3000,
            "context_truncate_strategy": "summarize",
            "memory_mode": "off",
            "temporary_memory": "off",
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    with _owned_chat_session(hass, agent) as session:
        cid = session.conversation_id
        with conversation.async_get_chat_log(hass, session) as log:
            log.content.extend(
                [
                    conversation.UserContent(
                        content="Oversized older turn " + "x" * 20000
                    ),
                    conversation.AssistantContent(
                        agent_id=agent.entity_id, content="Old reply"
                    ),
                    conversation.UserContent(content="Recent device question"),
                    conversation.AssistantContent(
                        agent_id=agent.entity_id, content="Recent device answer"
                    ),
                ]
            )

    completion_filter = {
        "violence": {"filtered": decision in {"blocked", "blocked-length"}}
    }
    if decision == "filter-error":
        completion_filter["error"] = {"code": "content_filter_error"}
    summary = {
        "id": "summary",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Generated historical synopsis",
                },
                "finish_reason": "length" if decision == "blocked-length" else "stop",
                "content_filter_results": completion_filter,
            }
        ],
        "prompt_filter_results": [
            {
                "prompt_index": 0,
                "content_filter_results": {
                    "violence": {"filtered": decision == "prompt-blocked"}
                },
            }
        ],
    }
    wire = _install_wire(
        monkeypatch, agent, [(200, summary), _chat_sse_text("Current reply")]
    )

    result = await _say_in_history(hass, agent, "Current question", cid)
    assert _speech(result) == "Current reply"
    auxiliary, foreground = wire.requests
    assert (
        auxiliary["path"]
        == foreground["path"]
        == "/openai/deployments/gpt-4o/chat/completions"
    )
    assert auxiliary["body"]["stream"] is False
    messages = json.dumps(foreground["body"]["messages"])
    assert "Oversized older turn" in json.dumps(auxiliary["body"]["messages"])
    assert "Oversized older turn" not in messages
    assert "Recent device question" in messages and "Recent device answer" in messages
    assert ("Generated historical synopsis" in messages) is (decision == "allowed")
    with (
        async_get_chat_session(hass, cid) as retained_session,
        conversation.async_get_chat_log(hass, retained_session) as log,
    ):
        assert any(item.content == "Recent device answer" for item in log.content)
        assert any(
            "Generated historical synopsis" in (item.content or "")
            for item in log.content
        ) is (decision == "allowed")
    assert [record.successful for record in agent._usage.requests] == [
        decision == "allowed",
        True,
    ]


@pytest.mark.parametrize(
    "api_mode,body",
    [
        (API_MODE_CHAT_COMPLETIONS, b"data: {invalid\n\n"),
        (API_MODE_RESPONSES, b"data: {invalid\n\n"),
        (API_MODE_RESPONSES, _duplicated_native_content()),
        (
            API_MODE_RESPONSES,
            _responses_sse_text("Duplicate terminal")
            + _responses_sse_text("Duplicate terminal"),
        ),
    ],
    ids=["chat-json", "responses-json", "responses-duplicate", "responses-terminal"],
)
@pytest.mark.parametrize("route", ["assist", "process"])
async def test_protocol_error_is_handled_and_next_request_recovers(
    hass, monkeypatch, api_mode, body, route
):
    agent = await _agent(hass, api_mode)
    debug = get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True)
    good = (
        _responses_sse_text("Healthy next request")
        if api_mode == API_MODE_RESPONSES
        else _chat_sse_text("Healthy next request")
    )
    wire = _install_wire(monkeypatch, agent, [body, good])

    async def turn():
        if route == "assist":
            result = await _say(hass, agent)
            return result.response.error_code is not None, result.response.as_dict()[
                "speech"
            ]["plain"]["speech"]
        result = await hass.services.async_call(
            DOMAIN,
            "process",
            {"agent_id": agent.entity_id, "text": "hello"},
            blocking=True,
            return_response=True,
        )
        return result.get("error") is not None, result["response"]

    failed, speech = await turn()
    assert "couldn't read the reply" in speech
    assert "malformed data" not in speech
    if route == "assist":
        assert failed
    assert not agent._usage.runs[-1].successful
    assert not debug.summaries()[0]["successful"]
    assert debug.summaries()[0]["error_type"] == "ProviderStreamError"
    failed, speech = await turn()
    assert speech == "Healthy next request"
    assert not failed
    assert agent._usage.runs[-1].successful
    assert debug.summaries()[0]["successful"]
    assert len(wire.requests) == 2


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_invalid_history_argument_has_one_failed_terminal_outcome(
    hass, monkeypatch, api_mode, caplog
):
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_API_MODE,
        CONF_CHAT_MODEL,
        CONF_FUNCTION_TOOL_ERROR_RECOVERY,
        CONF_FUNCTION_TOOLS,
    )
    from homeassistant.components import conversation
    from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_tool_call,
        _responses_sse_tool_call,
    )

    tool = {
        "spec": {
            "name": "read_history",
            "description": "Read history",
            "parameters": {
                "type": "object",
                "properties": {
                    "start_time": {"type": "string"},
                    "entity_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "function": {"type": "native", "name": "get_history"},
        "enabled": True,
    }
    entry = _make_entry(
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
    debug = get_debug_manager(hass, entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True)
    arguments = {"start_time": "not-a-date", "entity_ids": ["sensor.history_probe"]}
    body = (
        _chat_sse_tool_call(name="read_history", arguments=arguments)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(name="read_history", tool_arguments=arguments)
    )
    _install_wire(monkeypatch, agent, [body])
    caplog.set_level(
        "DEBUG", logger="custom_components.extended_openai_conversation_responses"
    )
    caplog.clear()
    result = await _say(hass, agent)
    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith(
            "custom_components.extended_openai_conversation_responses."
        )
        and r.levelno >= 30
    ]
    assert len(warnings) == 1
    assert "A Function Tool failed" in warnings[0]
    assert "error_type=" not in warnings[0]
    assert "backend=native" in caplog.text
    assert result.response.error_code is not None
    assert (
        "I couldn't complete that action. Check the result in Home Assistant."
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )
    assert not agent._usage.runs[-1].successful
    assert not debug.summaries()[0]["successful"]
    assert debug.summaries()[0]["error_type"] == agent._usage.runs[-1].error_type


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_partial_stream_disconnect_is_failed_in_debug_and_usage(
    hass, monkeypatch, api_mode
):
    from tests.test_openai_sdk_malformed_wire import (
        _chat_partial_text_stream,
        _responses_partial_text_stream,
    )
    from tests_real_ha.test_provider_wire_e2e import _raw_client

    agent = await _agent(hass, api_mode)
    debug = get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True)

    class DisconnectedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield (
                _chat_partial_text_stream()
                if api_mode == API_MODE_CHAT_COMPLETIONS
                else _responses_partial_text_stream()
            )
            raise httpx.ReadError("provider disconnected after partial content")

    async def send(request, *args, **kwargs):
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=DisconnectedStream(),
            request=request,
        )

    monkeypatch.setattr(_raw_client(agent)._client, "send", send)
    result = await _say(hass, agent)
    assert result.response.error_code is not None
    assert not agent._usage.runs[-1].successful
    assert not debug.summaries()[0]["successful"]
    assert debug.summaries()[0]["error_type"] == agent._usage.runs[-1].error_type
