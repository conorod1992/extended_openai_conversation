"""Real HA Assist coverage for streaming spoken-response processing."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_SPEECH_PROCESSING_ENABLED,
    CONF_SPEECH_REGEX_REPLACEMENTS,
    CONF_SPEECH_STRIP_MARKDOWN,
    CONF_SPEECH_STRIP_URLS,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from homeassistant.components import conversation, tts
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _TOOL_CALL_ID,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _prepare_service,
    _response_object,
    _response_text_item,
    _responses_sse_text,
    _responses_sse_tool_call,
    _say,
    _speech,
    _tool_result_from_chat_request,
    _tool_result_from_responses_request,
)

_RAW_RESPONSE = (
    "**Hello** see https://example.com/path and "
    "[docs](https://example.org/help) done."
)
_SPOKEN_RESPONSE = "Hello see and docs done."


def _speech_wire_reply(body: bytes, api_mode: str, streaming: bool):
    if streaming:
        return body
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in body.decode().splitlines()
        if line.startswith("data: {")
    ]
    if api_mode == API_MODE_RESPONSES:
        return 200, frames[-1]["response"]
    response = frames[-1]
    response["object"] = "chat.completion"
    for choice in response["choices"]:
        choice["message"] = choice.pop("delta")
    return 200, response


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("async_cleanup", [False, True])
async def test_optional_speech_failure_preserves_effect_and_success(
    hass, monkeypatch, api_mode, streaming, async_cleanup
):
    from custom_components.extended_openai_conversation_responses import (
        conversation as agent_module,
        request,
    )
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    agent = await _speech_agent(hass, **{
        CONF_API_MODE: api_mode,
        "continue_conversation": "always",
        CONF_SPEECH_REGEX_REPLACEMENTS: (
            [{"pattern": "light", "replacement": "lamp"}] if async_cleanup else []
        ),
    })
    calls = await _prepare_service(hass)
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request, "request_model_capabilities",
            lambda *args, **kwargs: {**capabilities(*args, **kwargs), "streaming": False},
        )
    cleanup = "async_process_speech_text" if async_cleanup else "process_speech_text"
    failed_cleanup = AsyncMock(side_effect=RuntimeError("optional cleanup fault")) if async_cleanup else Mock(side_effect=RuntimeError("optional cleanup fault"))
    monkeypatch.setattr(agent_module, cleanup, failed_cleanup)
    raw = "**The light is on.**"
    if api_mode == API_MODE_RESPONSES:
        replies = [_responses_sse_tool_call(), _responses_sse_text(raw)]
        read_result = _tool_result_from_responses_request
    else:
        replies = [_chat_sse_tool_call(), _chat_sse_text(raw)]
        read_result = _tool_result_from_chat_request
    wire = _install_wire(monkeypatch, agent, [
        _speech_wire_reply(reply, api_mode, streaming) for reply in replies
    ])

    result = await _say(hass, agent)

    assert _speech(result) == raw
    assert result.continue_conversation
    assert len(calls) == 1
    assert agent._usage.runs[-1].successful
    failed_cleanup.assert_called_once()
    assert [record["body"]["stream"] for record in wire.requests] == [streaming, streaming]
    assert read_result(wire.requests[-1]["body"])["result"][0]["success"] is True
    assert any(
        item.content == raw
        for log in hass.data[DATA_CHAT_LOGS].values()
        for item in log.content
        if isinstance(item, conversation.AssistantContent)
    )


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_failed_provider_stream_does_not_publish_pending_speech(
    hass, hass_ws_client, monkeypatch, api_mode
):
    agent = await _speech_agent(hass, **{CONF_API_MODE: api_mode})
    assert await async_setup_component(hass, "assist_pipeline", {})
    raw = "Already heard http:"
    if api_mode == API_MODE_CHAT_COMPLETIONS:
        body = _chat_sse_deltas([raw]).replace(b'"finish_reason": "stop"', b'"finish_reason": null')
    else:
        frames = [
            json.loads(line.removeprefix("data: "))
            for line in _responses_sse_text(raw).decode().splitlines()
            if line
        ]
        pending = []
        for frame in frames:
            if frame["type"] == "response.output_item.added":
                frame["item"]["phase"] = "final_answer"
                pending.append(frame)
            elif frame["type"] == "response.output_text.delta":
                pending.append(frame)
        body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in pending).encode()
    wire = _install_wire(monkeypatch, agent, [body])
    events = await _run_assist(
        await hass_ws_client(hass), pipeline_id=agent.entity_id,
        conversation_id=f"failed-speech-{api_mode}",
    )
    # Chat Completions offers no confirmed phase before a terminal chunk.
    # Responses had already delivered its explicitly marked final answer.
    assert _progressive_text(events).rstrip() == (
        "Already heard" if api_mode == API_MODE_RESPONSES else ""
    )
    assert "http:" not in _final_speech(events)
    assert len(wire.requests) == 1
    assert not agent._usage.runs[-1].successful


def _speech_frames(body):
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b"data: {")]


def _speech_events(frames):
    return b"".join(b"data: " + json.dumps(frame).encode() + b"\n\n" for frame in frames)


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_disconnect_before_tool_completion_never_speaks_a_success_claim(
    hass, hass_ws_client, monkeypatch, api_mode
):
    agent = await _speech_agent(hass, **{CONF_API_MODE: api_mode})
    spoken = await _record_assist_tts(hass, monkeypatch)
    calls = await _prepare_service(hass)
    claim = "I have switched off the provider wire test light for you. All the lights are now off. "
    if api_mode == API_MODE_CHAT_COMPLETIONS:
        first = _speech_frames(_chat_sse_text(claim))[0]
        first["choices"][0]["finish_reason"] = None
        call = _speech_frames(_chat_sse_tool_call(raw_arguments='{"list": ['))[0]
        call["id"] = first["id"]
        call["choices"][0]["finish_reason"] = None
        del call["choices"][0]["delta"]["role"]
        frames = [first, call]
    else:
        call = _speech_frames(_responses_sse_tool_call())[0]
        call.update(output_index=1, sequence_number=3)
        frames = [*_speech_frames(_responses_sse_text(claim))[:3], call]
    wire = _install_wire(monkeypatch, agent, [_speech_events(frames)])
    events = await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        text="Turn off the provider wire test light",
        conversation_id="disconnect-before-tool",
    )
    assert not calls and len(wire.requests) == 1
    assert "execute_services" in str(wire.requests[0]["body"]["tools"])
    assert not agent._usage.runs[-1].successful
    assert not _progressive_text(events).strip()
    assert "switched off" not in _final_speech(events)
    assert spoken == [_final_speech(events)]


@pytest.mark.parametrize("streaming", [True, False])
async def test_final_answer_supersedes_provisional_tool_speech(
    hass, hass_ws_client, monkeypatch, streaming
):
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    agent = await _speech_agent(hass, api_mode=API_MODE_RESPONSES,
                                chat_model="gpt-5.6" if streaming else "o3-pro")
    spoken = await _record_assist_tts(hass, monkeypatch)
    calls = await _prepare_service(hass)
    claim = "I switched off the light. "
    correction = "I couldn't turn off that light."
    first = _speech_frames(_responses_sse_text(claim))[:3]
    opening, delta, done, end = _speech_frames(_responses_sse_text(correction))
    for sequence, frame in enumerate((opening, delta, done), 3):
        frame.update(output_index=1, sequence_number=sequence)
        if frame is delta:
            frame["item_id"] = "msg-final"
        else:
            frame["item"].update(id="msg-final", phase="final_answer")
    end["sequence_number"] = 6
    end["response"]["output"] = [first[-1]["item"], done["item"]]
    body = _speech_events([*first, opening, delta, done, end])
    wire = _install_wire(monkeypatch, agent, [_speech_wire_reply(body, API_MODE_RESPONSES, streaming)])
    events = await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        text="Turn off the provider wire test light",
        conversation_id="provisional-tool-speech",
    )
    assert not calls and len(wire.requests) == 1
    assert bool(wire.requests[0]["body"].get("stream")) is streaming
    assert _progressive_text(events) == _final_speech(events) == correction
    assert spoken == [correction]
    history = [item.content for log in hass.data[DATA_CHAT_LOGS].values()
               for item in log.content if isinstance(item, conversation.AssistantContent)]
    assert correction in history
    assert all("switched off" not in text for text in history if text)


@pytest.mark.parametrize("raw,expected,progressive_expected", [
    ("Result\n5.\nDone", "Result\n5.\nDone", None),
    ("~~~yaml\nurl: https://example.com/automation\n  delay: 5\n~~~", "url: https://example.com/automation\n  delay: 5", None),
    ("> 5.\n", "5.", None),
    ("The switch is ***off*** [a.com](https://a.com) [b.com](https://b.com) ***now***.", "The switch is off now.", None),
    (r"\![a photograph](https://example.com/image.png)", "!a photograph", None),
    ("Result\n5.\nDone\n***off*** [a.com](https://a.com) [b.com](https://b.com) ***now***. " + r"\![photo](https://example.com/image.png)" + "\n2) [Check documentation](https://example.com)\n3) https://example.com.\n4) https://a.com **[b.com](https://b.com)**\n5) **https://a.com https://b.com**\nBefore **https://a.com https://b.com** after.", "Result\n5.\nDone\noff now. !photo\n2. Check documentation\nBefore after.", "Result\n5.\nDone\noff now. !photo\n2. Check documentation\nBefore after."),
    (r"\*literal\* `\*code\*`", r"*literal* \*code\*", None),
    ("Heading\n===", "Heading", None),
    (r"off now. \!photo", "off now. !photo", None),
    (r"*hello \!world*", "hello !world", None),
    (r"**outer _hello \!world_ tail**", "outer hello !world tail", None),
    ("Off now . Next !", "Off now. Next!", "Off now . Next !"),
    ("Read https://demo\u2013alias@example.invalid/guide first.", "Read first.", None),
    ("Router: http://router.local:8080\u2014never press Reset.", "Router: \u2014never press Reset.", None),
    ('Open "https://example.invalid"\u2014contact@example.invalid can help.', "Open \u2014contact@example.invalid can help.", None),
    ("**Open https://example.invalid**\u2014contact@example.invalid can help.", "Open\u2014contact@example.invalid can help.", None),
    ("Open **https://example.invalid/guide**,\u2014never press Reset.", "Open,\u2014never press Reset.", None),
    ("Open \u201chttps://example.invalid/guide\u201d\u2014\u201ccontact@example.invalid\u201d can help.", "Open \u2014\u201ccontact@example.invalid\u201d can help.", None),
    ("Open **https://example.invalid/guide**\u2014**never**\u2014press Reset.", "Open \u2014never\u2014press Reset.", None),
], ids=["standalone-number", "tilde-fenced-yaml", "quoted-number", "consecutive-links", "escaped-image", "combined", "escaped-punctuation-code", "setext-equals", "literal-spacing", "single-emphasis-spacing", "nested-emphasis-spacing", "punctuation-attachment", "dashed-url-userinfo", "prose-dash-after-port", "dashed-prose-after-quoted-url", "dashed-prose-after-emphasized-phrase", "comma-before-dashed-negation", "separate-quoted-prose", "separate-emphasized-negation"])
async def test_assist_speech_regressions_preserve_provider_history(
    hass, hass_ws_client, monkeypatch, raw, expected, progressive_expected
):
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    agent = await _speech_agent(hass)
    assert await async_setup_component(hass, "assist_pipeline", {})
    _install_wire(monkeypatch, agent, [_chat_sse_deltas(list(raw))])
    events = await _run_assist(await hass_ws_client(hass), pipeline_id=agent.entity_id,
                               conversation_id="speech-regressions")
    # Ordinary punctuation attachment remains a completed-response stage;
    # escaped punctuation retains its authored separation in both paths.
    assert _progressive_text(events).strip() == (
        expected if progressive_expected is None else progressive_expected
    )
    assert _final_speech(events) == expected
    assert any(
        item.content == raw
        for log in hass.data[DATA_CHAT_LOGS].values()
        for item in log.content
        if isinstance(item, conversation.AssistantContent)
    )


@pytest.mark.parametrize("formatted", [r"**off** now. \!photo TOKEN", r"*off now. \!photo* TOKEN"], ids=["strong", "single"])
async def test_assist_custom_replacements_preserve_literal_spacing_and_history(
    hass, hass_ws_client, monkeypatch, formatted,
):
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    raw = formatted
    agent = await _speech_agent(hass, **{CONF_SPEECH_REGEX_REPLACEMENTS: [
        {"pattern": "photo", "replacement": "image"},
        {"pattern": "TOKEN", "replacement": " !"},
    ]})
    assert await async_setup_component(hass, "assist_pipeline", {})
    _install_wire(monkeypatch, agent, [_chat_sse_deltas(list(raw))])
    events = await _run_assist(await hass_ws_client(hass), pipeline_id=agent.entity_id,
                               conversation_id="literal-spacing-replacements")
    assert _final_speech(events) == "off now. !image!"
    assert agent.supports_streaming is False
    assert _progressive_text(events) == ""
    assert any(
        item.content == raw
        for log in hass.data[DATA_CHAT_LOGS].values()
        for item in log.content
        if isinstance(item, conversation.AssistantContent)
    )


@pytest.mark.parametrize(
    "case",
    ["chat", "responses", "completed-responses", "nonstreaming-tts", "short", "tool", "built-ins"],
)
async def test_assist_tts_engine_receives_cleaned_text(hass, hass_ws_client, monkeypatch, case):
    """Observe the actual ResultStream input instead of the intent or TTS event."""
    from custom_components.extended_openai_conversation_responses import request
    from homeassistant.components.assist_pipeline import websocket_api
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    use_replacements = case != "built-ins"
    raw = "**HA** says the window is closed. See https://example.invalid/manual for more information about the kitchen sensor."
    spoken = "HA says the window is closed. See for more information about the kitchen sensor."
    if case in {"short", "tool"}:
        raw, spoken = "**HA** is ready.", "HA is ready."
    if use_replacements:
        spoken = spoken.replace("HA", "Home Assistant", 1)
    api = API_MODE_RESPONSES if case in {"responses", "completed-responses"} else API_MODE_CHAT_COMPLETIONS
    agent = await _speech_agent(hass, **{
        CONF_API_MODE: api,
        CONF_SPEECH_REGEX_REPLACEMENTS: (
            [{"pattern": "HA", "replacement": "Home Assistant"}] if use_replacements else []
        ),
        CONF_FUNCTION_TOOLS: [{
            "spec": {"name": "check_window", "description": "Check window", "parameters": {"type": "object", "properties": {}}},
            "function": {"type": "template", "value_template": "closed"},
        }],
    })
    assert await async_setup_component(hass, "assist_pipeline", {})

    if case == "completed-responses":
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request, "request_model_capabilities",
            lambda *args, **kwargs: {**capabilities(*args, **kwargs), "streaming": False},
        )
        replies = [(200, _response_object("completed-speech", [_response_text_item(raw)]))]
    elif api == API_MODE_RESPONSES:
        replies = [_responses_sse_text(raw)]
    else:
        replies = [_chat_sse_deltas(list(raw))]
    if case == "tool":
        tool = _chat_sse_tool_call(name="check_window", arguments={})
        tool = tool.replace(b'"tool_calls": [', b'"content": "**HA** is checking. ", "tool_calls": [', 1)
        replies.insert(0, tool)
    wire = _install_wire(monkeypatch, agent, replies)

    original_pipeline_lookup = websocket_api.async_get_pipeline

    def pipeline_with_tts(hass, pipeline_id=None):
        return replace(
            original_pipeline_lookup(hass, pipeline_id=pipeline_id),
            tts_engine="tts.recording", tts_language="en",
        )

    spoken_inputs = []
    collect_tasks = []

    def record_completed(*, message, **_kwargs):
        spoken_inputs.append(("complete", message))
        return object()

    def record_stream(*, message_stream, **_kwargs):
        async def collect():
            spoken_inputs.append(("stream", "".join([part async for part in message_stream])))
        collect_tasks.append(asyncio.create_task(collect()))
        return object()

    monkeypatch.setattr(websocket_api, "async_get_pipeline", pipeline_with_tts)
    monkeypatch.setattr(
        tts, "async_create_stream",
        lambda **_kwargs: tts.ResultStream(
            hass=hass, token="speech-test", extension="wav", content_type="audio/wav",
            engine="tts.recording", use_file_cache=False, language="en", options={},
            supports_streaming_input=case != "nonstreaming-tts",
            _manager=SimpleNamespace(
                async_cache_message_in_memory=record_completed,
                async_cache_message_stream_in_memory=record_stream,
                token_to_stream={},
                token_to_stream_cleanup=SimpleNamespace(schedule=lambda: None),
            ),
        ),
    )
    try:
        events = await _run_assist(
            await hass_ws_client(hass), pipeline_id=agent.entity_id,
            conversation_id="actual-tts-speech", end_stage="tts",
        )
        async with asyncio.timeout(5):
            await asyncio.gather(*collect_tasks)
    finally:
        for task in collect_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*collect_tasks, return_exceptions=True)

    assert not [event for event in events if event["type"] == "error"]
    assert _final_speech(events) == spoken
    assert spoken_inputs == [("stream" if case == "built-ins" else "complete", spoken)]
    assert wire.requests[-1]["body"]["stream"] is (case != "completed-responses")
    assert len(wire.requests) == (2 if case == "tool" else 1)
    assert _progressive_text(events) == ("" if use_replacements else spoken)
    assert any(
        item.content == raw
        for log in hass.data[DATA_CHAT_LOGS].values()
        for item in log.content
        if isinstance(item, conversation.AssistantContent)
    )


def _chat_sse_deltas(
    parts: list[str], *, filtered_refusal: str | None = None
) -> bytes:
    """Return one real Chat Completions SSE response split across provider deltas."""
    events: list[str] = []
    for index, content in enumerate(parts):
        delta: dict[str, Any] = {"content": content}
        if index == 0:
            delta["role"] = "assistant"
        finish_reason = None
        if index == len(parts) - 1:
            if filtered_refusal is None:
                finish_reason = "stop"
            else:
                delta["refusal"] = filtered_refusal
                finish_reason = "content_filter"
        chunk = {
            "id": "chatcmpl-assist-streaming-speech",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-5.6",
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
        events.append(f"data: {json.dumps(chunk)}\n\n")
    events.append("data: [DONE]\n\n")
    return "".join(events).encode()


@pytest.mark.parametrize("preamble", ["", "Let me check. "])
@pytest.mark.parametrize("final_text", [False, True])
@pytest.mark.parametrize("tool_rounds", [1, 2])
async def test_conditional_final_answer_reaches_actual_assist_progress(hass, hass_ws_client, monkeypatch, preamble, final_text, tool_rounds):
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_CONTINUE_CONVERSATION, CONTINUE_CONVERSATION_CONDITIONAL,
    )
    tool = {"spec": {"name": "check_door", "description": "Check door",
            "parameters": {"type": "object", "properties": {}}},
            "function": {"type": "template", "value_template": "unlocked"}}
    agent = await _speech_agent(hass, **{CONF_CONTINUE_CONVERSATION: CONTINUE_CONVERSATION_CONDITIONAL,
                                        CONF_FUNCTION_TOOLS: [tool]})
    assert await async_setup_component(hass, "assist_pipeline", {})
    question = "The door is unlocked. Would you like me to lock it?"

    call_serial = 0
    def tool_sse(name, arguments, text=""):
        nonlocal call_serial
        call_serial += 1
        chunk = {"id": "chatcmpl-followup", "object": "chat.completion.chunk", "created": 0,
            "model": "gpt-5.6", "choices": [{"index": 0, "delta": {"role": "assistant",
            "content": text, "tool_calls": [{"index": 0, "id": f"call-{call_serial}-{name}",
            "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]},
            "finish_reason": "tool_calls"}]}
        return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()

    wire = _install_wire(monkeypatch, agent, [tool_sse("check_door", {}, preamble),
        *[tool_sse("check_door", {}) for _ in range(tool_rounds - 1)],
        tool_sse("set_continue_conversation", {"continue_conversation": True, "response": question}, question if final_text else "")])
    events = await _run_assist(await hass_ws_client(hass), pipeline_id=agent.entity_id,
                               conversation_id="conditional-followup")
    spoken = _progressive_text(events)
    assert question in spoken
    assert spoken.count(question) == 1
    assert _final_speech(events) == question
    assert len(wire.requests) == tool_rounds + 1


async def _speech_agent(
    hass: HomeAssistant,
    *,
    azure: bool = False,
    base_url: str | None = None,
    entry_data: dict[str, Any] | None = None,
    **options,
) -> Any:
    """Create a real conversation entity with progressive speech cleanup enabled."""
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    entry = _make_entry(
        "Assist Streaming Speech",
        include_ai_task=False,
        base_url=base_url or ("https://resource.openai.azure.com" if azure else None),
        data={
            **({"api_provider": "azure", "api_version": "2024-10-21"} if azure else {}),
            **(entry_data or {}),
        },
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            **({"azure_model": "gpt-4o"} if azure else {}),
            CONF_FUNCTION_TOOLS: [tool],
            CONF_SPEECH_PROCESSING_ENABLED: True,
            CONF_SPEECH_STRIP_MARKDOWN: True,
            CONF_SPEECH_STRIP_URLS: True,
            CONF_SPEECH_REGEX_REPLACEMENTS: [],
            **options,
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    assert agent.entity_id.startswith("conversation.")
    assert agent._attr_supports_streaming == (not options.get(CONF_SPEECH_REGEX_REPLACEMENTS))  # noqa: SLF001
    return agent


@pytest.mark.parametrize(
    ("case", "text", "expected", "effects"),
    [
        ("cut_time", "Turn the lights on at 6 p.m. unless your alarm is armed", "I hit the response limit.", 0),
        ("cut_amount", "The estimated wait is approx. 19 minutes", "I hit the response limit.", 0),
        ("cut_fence", "No changes were made.\n~~~yaml\naction: open\n", "No changes were made. I hit the response limit. Say 'continue' if you want the rest.", 0),
        ("correction", "The lamp is ~~on~~ off.", "The lamp is off.", 0),
        ("condition", "Off. https://a.invalid?x=1—except when I say so.", "Off. —except when I say so.", 0),
        ("literal", 'execute_services(domain="light", service="turn_off")', None, 0),
        ("mixed", 'execute_services(domain="light", service="turn_off")', "Done.", 1),
        ("after", 'execute_services(domain="light", service="turn_off") Done.', None, 1),
    ],
    ids=["time", "amount", "fence", "correction", "condition", "text", "mixed", "after"],
)
async def test_tts_preserves_conditions_and_never_acts_on_text(
    hass, hass_ws_client, monkeypatch, case, text, expected, effects
):
    """Measure progressive, final and actual TTS input as well as dispatches."""
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    cutoff = case.startswith("cut")
    agent = await _speech_agent(
        hass, api_mode=API_MODE_RESPONSES if cutoff else API_MODE_CHAT_COMPLETIONS
    )
    spoken = await _record_assist_tts(hass, monkeypatch)
    calls = await _prepare_service(hass)
    if cutoff:
        frames = _speech_frames(_responses_sse_text(text))
        frames[-2]["item"]["status"] = "incomplete"
        terminal = frames[-1]
        terminal["type"] = "response.incomplete"
        terminal["response"].update(
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
        terminal["response"]["output"][0]["status"] = "incomplete"
        replies = [_speech_events(frames)]
    elif case == "mixed":
        [tool] = _speech_frames(_chat_sse_tool_call())
        tool["choices"][0]["delta"]["content"] = text
        replies = [_speech_events([tool]) + b"data: [DONE]\n\n", _chat_sse_text("Done.")]
    else:
        replies = ([_chat_sse_tool_call()] if effects else []) + [_chat_sse_deltas(list(text))]
    wire = _install_wire(monkeypatch, agent, replies)
    events = await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="speech-corrections",
        text="Turn off the light",
    )
    if expected is None:
        expected = (
            "I received a tool request instead of a spoken answer. "
            "Check the result before repeating the command."
        )
    for heard in (_progressive_text(events), _final_speech(events), "".join(spoken)):
        assert heard.split() == expected.split()
    assert len(calls) == effects
    assert len(wire.requests) == effects + 1
    if not cutoff and case != "mixed":
        assert any(
            item.content == text
            for log in hass.data[DATA_CHAT_LOGS].values()
            for item in log.content
            if isinstance(item, conversation.AssistantContent)
        )


# Four silent MPEG-1 Layer III frames at 128 kbps, 44.1 kHz, mono. HA writes
# ID3 metadata when it caches speech, so the recorder must return real frames.
_SILENT_FRAME = bytes.fromhex("ff fb 90 c0") + bytes(413)


async def _run_recorded_assist(
    hass, client: Any, **kwargs: Any
) -> list[dict[str, Any]]:
    """Run Assist through the recording engine and wait for its actual audio."""
    events = await _run_assist(client, end_stage="tts", **kwargs)
    # run-end can come before the TTS engine has received the text.
    (token,) = [
        event["data"]["tts_output"]["token"]
        for event in events
        if event["type"] == "tts-end"
    ]
    stream = tts.async_get_stream(hass, token)
    assert stream is not None
    async with asyncio.timeout(5):
        audio = b"".join([part async for part in stream.async_stream_result()])
    assert audio == _SILENT_FRAME * 4
    return events


async def _record_assist_tts(hass, monkeypatch):
    from homeassistant.components.assist_pipeline import websocket_api
    from homeassistant.components.tts.const import DATA_COMPONENT
    from homeassistant.components.tts.entity import TTSAudioResponse, TextToSpeechEntity

    spoken = []

    class RecordingTts(TextToSpeechEntity):
        _attr_name = "Moderation test recorder"
        _attr_default_language = "en"
        _attr_supported_languages = ["en"]
        entity_id = "tts.moderation_recorder"

        async def async_stream_tts_audio(self, request):
            spoken.append("".join([part async for part in request.message_gen]))

            async def audio():
                for _ in range(4):
                    yield _SILENT_FRAME

            return TTSAudioResponse("mp3", audio())

    assert await async_setup_component(hass, "tts", {})
    assert await async_setup_component(hass, "assist_pipeline", {})
    await hass.data[DATA_COMPONENT].async_add_entities([RecordingTts()])
    get_pipeline = websocket_api.async_get_pipeline

    def pipeline_with_tts(hass, pipeline_id=None):
        return replace(
            get_pipeline(hass, pipeline_id),
            tts_engine="tts.moderation_recorder",
            tts_language="en",
        )

    monkeypatch.setattr(websocket_api, "async_get_pipeline", pipeline_with_tts)
    return spoken


@pytest.fixture
def moderation_usage_window(monkeypatch):
    """Allow the real SDK to parse accounting after a rejected moderation event."""
    from custom_components.extended_openai_conversation_responses import (
        context_usage_hardening as hardening,
    )

    # A busy runner can spend the entire 200 ms recovery window scheduling the
    # reader. test_output_error_usage_recovery.py covers deadlines and cancellation.
    monkeypatch.setattr(hardening, "_TRAILING_USAGE_TIMEOUT", 5)


@pytest.mark.usefixtures("moderation_usage_window")
@pytest.mark.parametrize(
    "decision",
    [
        "blocked",
        "filter-error",
        "content-with-refusal",
        "refusal-only",
        "allowed",
        "tool",
        "conditional",
        "env-blocked",
        "env-filter-error",
        "env-content-with-refusal",
        "env-refusal-only",
        "env-allowed",
    ],
)
async def test_azure_moderation_precedes_assist_progress_and_tts(
    hass, hass_ws_client, monkeypatch, decision
):
    env_endpoint = decision.startswith("env-")
    decision = decision.removeprefix("env-")
    if env_endpoint:
        monkeypatch.setenv(
            "OPENAI_BASE_URL", "https://resource.openai.azure.com/openai/v1/"
        )
    agent = await _speech_agent(
        hass,
        azure=not env_endpoint,
        **(
            {"continue_conversation": "conditional"}
            if decision == "conditional"
            else {}
        ),
    )
    spoken = await _record_assist_tts(hass, monkeypatch)
    content = (
        "The kitchen window was open for the entire morning and is now ready to close."
    )
    refusal = "I cannot help with that request."
    allowed = {"violence": {"filtered": False, "severity": "safe"}}
    annotations = {
        "blocked": {"violence": {"filtered": True, "severity": "high"}},
        "filter-error": {"error": {"code": "content_filter_error"}},
    }

    def filter_after_finish(reply, results=allowed, *, accounting=True):
        body = reply.removesuffix(b"data: [DONE]\n\n")
        base = json.loads(body.splitlines()[0].removeprefix(b"data: "))
        annotation = {
            **base,
            "choices": [
                {
                    "index": 0,
                    "content_filter_results": results,
                    "content_filter_offsets": {
                        "start_offset": 0,
                        "end_offset": len(content),
                    },
                }
            ],
        }
        frames = [annotation]
        if accounting:
            frames.append(
                {
                    **base,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 11,
                        "completion_tokens": 19,
                        "total_tokens": 30,
                    },
                }
            )
        return (
            body
            + "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode()
            + b"data: [DONE]\n\n"
        )

    calls = await _prepare_service(hass) if decision == "tool" else []
    if decision == "conditional":
        answer = _chat_sse_tool_call(
            name="set_continue_conversation",
            arguments={
                "continue_conversation": True,
                "response": content,
            },
        )
    else:
        parts = [content[:48], content[48:]]
        if decision in {"content-with-refusal", "refusal-only"}:
            parts = [*parts, ""] if decision == "content-with-refusal" else [""]
            answer = _chat_sse_deltas(parts, filtered_refusal=refusal)
        else:
            answer = _chat_sse_deltas(parts)
    followup = (
        _chat_sse_tool_call(
            "followup-finalizer",
            "set_continue_conversation",
            {"continue_conversation": False, "response": "Follow-up reply."},
        )
        if decision == "conditional"
        else _chat_sse_text("Follow-up reply.")
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            *(
                [filter_after_finish(_chat_sse_tool_call(), accounting=False)]
                if decision == "tool"
                else []
            ),
            filter_after_finish(answer, annotations.get(decision, allowed)),
            filter_after_finish(followup),
        ],
    )
    client = await hass_ws_client(hass)
    conversation_id = "moderation-assist-tts"
    events = await _run_recorded_assist(
        hass,
        client,
        pipeline_id=agent.entity_id,
        conversation_id=conversation_id,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    if env_endpoint:
        assert not agent.entry.data.get("base_url")
        assert wire.requests[0]["path"] == "/openai/v1/chat/completions"
    run = (await agent._usage.async_backup_data())["runs"][-1]
    assert run["total_tokens"] == 30
    expected = refusal if decision == "refusal-only" else content
    rejected = decision in annotations or decision == "content-with-refusal"
    if rejected:
        error = _final_speech(events)
        assert content not in json.dumps(events)
        assert all(content not in text for text in spoken)
        assert error == (
            "The AI service couldn't check the reply for safety, so I withheld it."
            if decision == "filter-error"
            else "The AI service blocked the reply for safety reasons. Try rephrasing your request."
        )
        assert (_progressive_text(events), spoken) == ("", [error])
    else:
        assert _progressive_text(events) == expected
        assert _final_speech(events) == expected
        assert spoken == [expected]
    assert run["successful"] is not rejected
    if decision == "tool":
        assert len(calls) == 1
        assert _tool_result_from_chat_request(wire.requests[1]["body"])["result"][0][
            "success"
        ]
    events = await _run_assist(
        client,
        pipeline_id=agent.entity_id,
        conversation_id=conversation_id,
        text="Follow up",
    )
    assert _final_speech(events) == "Follow-up reply."
    history = json.dumps(wire.requests[-1]["body"]["messages"])
    assert (expected in history) is not rejected
    assert (refusal in history) is (decision == "refusal-only")


@pytest.mark.usefixtures("moderation_usage_window")
@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
@pytest.mark.parametrize(
    ("decision", "environment"),
    [
        pytest.param("allowed", False, id="allowed"),
        pytest.param("blocked", True, id="env-blocked"),
        pytest.param("filtered", False, id="filtered"),
        pytest.param("filter-error", False, id="filter-error"),
        pytest.param("filter-terminal", False, id="filter-terminal"),
        pytest.param("allowed-tool", False, id="allowed-tool"),
        pytest.param("blocked-tool", False, id="blocked-tool"),
        pytest.param("gateway", False, id="explicit-openai-gateway"),
    ],
)
async def test_azure_responses_moderation_precedes_assist_and_tool_dispatch(
    hass, hass_ws_client, monkeypatch, decision, environment, streaming
):
    from custom_components.extended_openai_conversation_responses import request
    from custom_components.extended_openai_conversation_responses.helpers import (
        CONF_EXPLICIT_OPENAI_APIM,
    )

    gateway = decision == "gateway"
    endpoint = (
        "https://resource.azure-api.net/gateway/v1/"
        if gateway
        else "https://resource.openai.azure.com/openai/v1/"
    )
    if environment:
        monkeypatch.setenv("OPENAI_BASE_URL", endpoint)
    agent = await _speech_agent(
        hass,
        azure=not (environment or gateway),
        base_url=None if environment else endpoint,
        entry_data=(
            {"api_provider": "openai", CONF_EXPLICIT_OPENAI_APIM: True}
            if gateway
            else None
        ),
        **{CONF_API_MODE: API_MODE_RESPONSES},
    )
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request,
            "request_model_capabilities",
            lambda *args, **kwargs: {
                **capabilities(*args, **kwargs),
                "streaming": False,
            },
        )
    spoken = await _record_assist_tts(hass, monkeypatch)
    calls = await _prepare_service(hass)
    content = (
        "The kitchen window was open for the entire morning and is ready to close."
    )
    followup = "Follow-up reply."
    informational = {
        "violence": {"filtered": False, "severity": "high"},
        "jailbreak": {"filtered": False, "detected": True},
    }

    def reply(
        raw, *, blocked=False, category_results=informational, terminal_filter=False
    ):
        events = [
            json.loads(line.removeprefix(b"data: "))
            for line in raw.splitlines()
            if line.startswith(b"data: ")
        ]
        response = events[-1]["response"]
        tool_output = response["output"][0]["type"] == "function_call"
        response["content_filters"] = [
            {
                "source_type": "tool_call" if tool_output else "completion",
                **({"tool_call_id": _TOOL_CALL_ID} if tool_output else {}),
                "blocked": blocked,
                "content_filter_offsets": {
                    "start_offset": 0,
                    "end_offset": len(content),
                    "check_offset": len(content),
                },
                "content_filter_results": category_results,
            }
        ]
        response["usage"] = {
            "input_tokens": 11,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": 19,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 30,
        }
        if terminal_filter:
            response.pop("content_filters")
            if streaming:
                # The SDK exposes this typed SSE event without a response object.
                # The following frame supplies terminal accounting only.
                events.insert(
                    -1,
                    {
                        "type": "error",
                        "code": "content_filter_error",
                        "message": "Test standalone evaluation failure",
                        "param": None,
                        "sequence_number": events[-1]["sequence_number"],
                    },
                )
                events[-1]["sequence_number"] += 1
            else:
                response["status"] = "incomplete"
                response["incomplete_details"] = {"reason": "content_filter"}
        if not streaming:
            return 200, response
        return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()

    if decision.endswith("-tool"):
        raw = _responses_sse_tool_call()
    else:
        raw = _responses_sse_text(content)
    rejected = decision not in {"allowed", "allowed-tool", "gateway"}
    first_reply = reply(
        raw,
        blocked=decision in {"blocked", "blocked-tool", "gateway"},
        terminal_filter=decision == "filter-terminal",
        category_results={
            "filtered": {"violence": {"filtered": True, "severity": "high"}},
            "filter-error": {
                "error": {"code": 500, "message": "Test evaluation failure"}
            },
        }.get(decision, informational),
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            first_reply,
            *(
                [
                    reply(
                        _responses_sse_text(
                            followup if decision == "blocked-tool" else content
                        )
                    )
                ]
                if decision.endswith("-tool")
                else []
            ),
            reply(_responses_sse_text(followup)),
        ],
    )
    client = await hass_ws_client(hass)
    conversation_id = "responses-moderation-assist-tts"
    events = await _run_recorded_assist(
        hass,
        client,
        pipeline_id=agent.entity_id,
        conversation_id=conversation_id,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert wire.requests[0]["path"] == (
        "/gateway/v1/responses" if gateway else "/openai/v1/responses"
    )
    assert wire.requests[0]["body"]["stream"] == streaming
    expected_requests = 2 if decision == "allowed-tool" else 1
    if environment:
        assert not agent.entry.data.get("base_url")
    assert len(calls) == (1 if decision == "allowed-tool" else 0)
    assert len(wire.requests) == expected_requests
    run = (await agent._usage.async_backup_data())["runs"][-1]
    assert run["total_tokens"] == 30 * expected_requests
    if rejected:
        error = _final_speech(events)
        assert content not in json.dumps(events)
        assert all(content not in text for text in spoken)
        assert error == (
            "The AI service couldn't check the reply for safety, so I withheld it."
            if decision == "filter-error" or (streaming and decision == "filter-terminal")
            else "The AI service blocked the reply for safety reasons. Try rephrasing your request."
        )
        assert _progressive_text(events) == ""
        assert spoken == [error]
    else:
        assert _progressive_text(events) == content
        assert _final_speech(events) == content
        assert spoken == [content]
    assert run["successful"] is not rejected
    if decision == "allowed-tool":
        assert _tool_result_from_responses_request(wire.requests[1]["body"])["result"][
            0
        ]["success"]
    next_events = await _run_assist(
        client,
        pipeline_id=agent.entity_id,
        conversation_id=conversation_id,
        text="Follow up",
    )
    assert _final_speech(next_events) == followup
    history = json.dumps(wire.requests[-1]["body"]["input"])
    assert (content in history) is not rejected
    assert (_TOOL_CALL_ID in history) is (decision == "allowed-tool")


async def test_assist_progressive_speech_preserves_split_literal_identifiers(
    hass, hass_ws_client, monkeypatch
):
    """Real Assist listeners retain literals split inside Markdown/URL prefixes."""
    agent = await _speech_agent(hass)
    assert await async_setup_component(hass, "assist_pipeline", {})
    parts = ["sensor.kitchen", "_", "_", "temperature mailbox", "ht", "tps://example.com"]
    expected = "sensor.kitchen__temperature mailboxhttps://example.com"
    wire = _install_wire(monkeypatch, agent, [_chat_sse_deltas(parts)])
    events = await _run_assist(
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="literal-speech-boundaries",
    )
    assert _progressive_text(events) == expected
    assert _final_speech(events) == expected
    assert len(wire.requests) == 1


async def test_long_assist_answer_keeps_ha_progressing_during_final_cleanup(
    hass, hass_ws_client, monkeypatch
):
    """Actual completed cleanup runs outside the loop; HA can act before it ends."""
    from custom_components.extended_openai_conversation_responses import (
        regex_execution,
        speech,
    )

    agent = await _speech_agent(hass)
    assert await async_setup_component(hass, "assist_pipeline", {})
    raw = "**hello** world sensor.kitchen__temperature mailboxhttps://example.com " * 512
    expected = "hello world sensor.kitchen__temperature mailboxhttps://example.com " * 512
    parts = [raw[index : index + 256] for index in range(0, len(raw), 256)]
    wire = _install_wire(monkeypatch, agent, [_chat_sse_deltas(parts)])
    started, release, finished = (threading.Event() for _ in range(3))
    loop_thread = threading.get_ident()
    cleanup = speech._built_in_cleanup

    def observed_cleanup(text, **kwargs):
        assert threading.get_ident() != loop_thread, "completed cleanup blocked HA"
        assert text == raw
        started.set()
        # A deterministic checkpoint in the real cleanup path. No result is
        # mocked: HA must independently advance before the sanitizer can finish.
        assert release.wait(5), "HA did not progress during completed cleanup"
        result = cleanup(text, **kwargs)
        finished.set()
        return result

    monkeypatch.setattr(regex_execution, "_built_in_cleanup", observed_cleanup)
    monkeypatch.setattr(speech, "_built_in_cleanup", observed_cleanup)

    async def advance(call):
        hass.states.async_set("sensor.speech_cleanup_witness", "advanced")

    hass.services.async_register("test", "speech_cleanup_progress", advance)
    client = await hass_ws_client(hass)
    run = asyncio.create_task(
        _run_assist(
            client, pipeline_id=agent.entity_id, conversation_id="long-cleanup"
        )
    )
    try:
        async with asyncio.timeout(5):
            while not started.is_set():
                if run.done():
                    await run
                    raise AssertionError("completed cleanup never started")
                await asyncio.sleep(0.001)
        assert not finished.is_set()
        await hass.services.async_call("test", "speech_cleanup_progress", {}, blocking=True)
        assert hass.states.get("sensor.speech_cleanup_witness").state == "advanced"
        assert not finished.is_set()
        release.set()
        events = await run
        assert finished.is_set()
        assert _progressive_text(events).strip() == expected.strip()
        assert _final_speech(events) == expected.strip()
        assert len(wire.requests) == 1
    finally:
        release.set()
        if not run.done():
            run.cancel()
        await asyncio.gather(run, return_exceptions=True)


async def _run_assist(
    client: Any,
    *,
    pipeline_id: str,
    conversation_id: str,
    text: str = "Give me the streaming speech test response",
    end_stage: str = "intent",
    on_event=None,
) -> list[dict[str, Any]]:
    """Run the public HA Assist websocket pipeline and collect its real events."""
    await client.send_json_auto_id(
        {
            "type": "assist_pipeline/run",
            "start_stage": "intent",
            "end_stage": end_stage,
            "pipeline": pipeline_id,
            "input": {"text": text},
            "conversation_id": conversation_id,
            "device_id": "assist-streaming-speech-device",
        }
    )

    result = await client.receive_json()
    assert result["success"] is True

    events: list[dict[str, Any]] = []
    async with asyncio.timeout(5):
        while True:
            message = await client.receive_json()
            event = message["event"]
            events.append(event)
            if on_event is not None:
                on_event(event)
            if event["type"] == "run-end":
                return events


def _progressive_text(events: list[dict[str, Any]]) -> str:
    """Concatenate exactly what HA Assist exposed as progressive assistant speech."""
    return "".join(
        content
        for event in events
        if event["type"] == "intent-progress"
        and isinstance(event.get("data"), dict)
        and isinstance(event["data"].get("chat_log_delta"), dict)
        and isinstance(
            content := event["data"]["chat_log_delta"].get("content"), str
        )
    )


def _final_speech(events: list[dict[str, Any]]) -> str:
    """Return the completed IntentResponse speech emitted by the Assist pipeline."""
    intent_end = next(event for event in events if event["type"] == "intent-end")
    return intent_end["data"]["intent_output"]["response"]["speech"]["plain"][
        "speech"
    ]


async def test_actual_assist_stream_sanitizes_split_provider_deltas(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: Any,
) -> None:
    """Actual HA Assist must receive speech-safe deltas while OpenAI is streaming."""
    agent = await _speech_agent(hass)
    assert await async_setup_component(hass, "assist_pipeline", {})

    # Both unsafe constructs cross provider-delta boundaries. A completed-response
    # cleanup test cannot prove this: HA Assist sees these deltas progressively while
    # the provider stream is still open.
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_deltas(
                [
                    "**Hello** see ht",
                    "tps://example.com/path and [docs](https://exa",
                    "mple.org/help) done.",
                ]
            )
        ],
    )

    client = await hass_ws_client(hass)
    events = await _run_assist(
        client,
        pipeline_id=agent.entity_id,
        conversation_id="assist-streaming-speech",
    )

    event_types = [event["type"] for event in events]
    assert event_types[0] == "run-start"
    assert "intent-start" in event_types
    assert "intent-progress" in event_types
    assert "intent-end" in event_types
    assert event_types[-1] == "run-end"

    progressive = _progressive_text(events)
    assert progressive == _SPOKEN_RESPONSE
    assert _final_speech(events) == _SPOKEN_RESPONSE

    # Nothing unsafe may leak into any progressive Assist content event, including
    # partial URL prefixes that existed only while adjacent provider chunks arrived.
    progress_deltas = [
        event["data"]["chat_log_delta"]
        for event in events
        if event["type"] == "intent-progress"
        and isinstance(event.get("data"), dict)
        and isinstance(event["data"].get("chat_log_delta"), dict)
    ]
    assert any(delta.get("role") == "assistant" for delta in progress_deltas)
    assert len([delta for delta in progress_deltas if delta.get("content")]) >= 2
    for delta in progress_deltas:
        content = delta.get("content")
        if not isinstance(content, str):
            continue
        assert "http" not in content
        assert "example.com" not in content
        assert "example.org" not in content
        assert "[docs]" not in content
        assert "**" not in content

    assert len(wire.requests) == 1
    assert wire.requests[0]["path"] == "/v1/chat/completions"
    assert wire.requests[0]["body"]["stream"] is True

    # The expected final text is deliberately derived from a raw response containing
    # both Markdown and URLs, so this cannot accidentally pass with plain provider
    # output that needed no transformation.
    assert _RAW_RESPONSE != _SPOKEN_RESPONSE


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("line_break", ["\n", "\n\n"], ids=["line-break", "blank-line"])
async def test_live_assist_citation_list_boundary_is_chunk_independent(
    hass, hass_ws_client, monkeypatch, api_mode, line_break
):
    source = f"Intro{line_break}- https://example.test\n[example.test](https://example.test)\nNext"
    await _assert_live_assist_stream_boundary(
        hass, hass_ws_client, monkeypatch, api_mode, source, list(source)
    )


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("line_break", ["\n", "\n\n"], ids=["line-break", "blank-line"])
async def test_live_assist_image_boundary_is_chunk_independent(
    hass, hass_ws_client, monkeypatch, api_mode, line_break
):
    source = f"Intro{line_break}![photo](https://example.test/image.png)\nNext"
    split = source.index("![") + 1
    await _assert_live_assist_stream_boundary(
        hass,
        hass_ws_client,
        monkeypatch,
        api_mode,
        source,
        [source[:split], source[split:]],
    )


async def _assert_live_assist_stream_boundary(
    hass, hass_ws_client, monkeypatch, api_mode, source, split_parts
):
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS

    agent = await _speech_agent(hass, **{CONF_API_MODE: api_mode})
    assert await async_setup_component(hass, "assist_pipeline", {})
    client = await hass_ws_client(hass)

    def wire_reply(parts):
        if api_mode == API_MODE_CHAT_COMPLETIONS:
            return _chat_sse_deltas(parts)
        frames = [
            json.loads(line.removeprefix("data: "))
            for line in _responses_sse_text(source).decode().splitlines()
            if line.startswith("data: {")
        ]
        wire_frames = []
        for frame in frames:
            if frame["type"] == "response.output_text.delta":
                wire_frames.extend({**frame, "delta": part} for part in parts)
            else:
                wire_frames.append(frame)
        return "".join(
            f"data: {json.dumps({**frame, 'sequence_number': number})}\n\n"
            for number, frame in enumerate(wire_frames)
        ).encode()

    def retained_assistant_messages():
        return {
            id(item): item
            for log in hass.data.get(DATA_CHAT_LOGS, {}).values()
            for item in log.content
            if isinstance(item, conversation.AssistantContent)
        }

    heard = []
    for index, parts in enumerate(([source], split_parts)):
        before = retained_assistant_messages()
        conversation_id = f"live-speech-boundary-{index}"
        wire = _install_wire(monkeypatch, agent, [wire_reply(parts)])
        events = await _run_assist(
            client, pipeline_id=agent.entity_id, conversation_id=conversation_id
        )
        heard.append(_progressive_text(events))
        assert _final_speech(events) == "Intro Next"
        assert any(
            item.content == source
            for identity, item in retained_assistant_messages().items()
            if identity not in before
        )
        assert len(wire.requests) == 1
    assert heard == ["Intro Next", "Intro Next"]
