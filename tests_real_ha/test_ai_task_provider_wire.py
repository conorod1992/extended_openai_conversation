"""Public AI Task acceptance through the real SDK's serialized HTTP exchange."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from openai import RateLimitError
import pytest
from pytest_homeassistant_custom_component.common import MockUser
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_CHAT_MODEL,
    DEFAULT_AI_TASK_OPTIONS,
    DOMAIN,
)
from homeassistant.components import ai_task, conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.script import Script
from tests.strict_provider_contract import validate_request
from tests_real_ha.test_acceptance_lifecycle import _make_entry
from tests_real_ha.test_ai_task_runtime import (
    CallerAPI,
    ContextProbeTool,
    _entry,
    _task_context,
)
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
    _say,
    _speech,
)

MODES = (API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("suggestions", [[], ["suggested"]], ids=["empty", "suggested"])
async def test_custom_select_schema_matches_home_assistant(hass, monkeypatch, mode, suggestions):
    from jsonschema import Draft202012Validator

    from homeassistant.helpers.selector import SelectSelector

    single = SelectSelector({"options": suggestions, "custom_value": True})
    multiple = SelectSelector({"options": suggestions, "custom_value": True, "multiple": True})
    closed = SelectSelector({"options": ["closed"]})
    structure = vol.Schema(
        {
            vol.Required("single"): single,
            vol.Required("nested"): {
                vol.Required("multiple"): multiple,
                vol.Required("closed"): closed,
            },
        }
    )
    payload = {"single": "custom", "nested": {"multiple": ["another", "another"], "closed": "closed"}}
    assert structure(payload) == payload
    entry, entity_id = await _task_entity(hass, mode)
    wire = _wire(monkeypatch, entry, [_text_reply(mode, json.dumps(payload))])
    result = await ai_task.async_generate_data(
        hass, task_name="Custom Select", entity_id=entity_id,
        instructions="Return selections", structure=structure,
    )
    assert result.data == payload
    body = wire.requests[0]["body"]
    response_format = (
        body["text"]["format"]
        if mode == API_MODE_RESPONSES
        else body["response_format"]["json_schema"]
    )
    assert response_format["strict"] is True
    validator = Draft202012Validator(response_format["schema"])
    validator.validate(payload)
    invalid = {**payload, "nested": {**payload["nested"], "closed": "custom"}}
    assert not validator.is_valid(invalid)
    with pytest.raises(vol.Invalid):
        structure(invalid)


@pytest.mark.parametrize(
    ("mode", "legacy"),
    [(mode, legacy) for mode in MODES for legacy in (False, True)],
    ids=["chat-canonical", "chat-legacy", "responses-canonical", "responses-legacy"],
)
async def test_change_config_azure_task_keeps_original_number_bounds(
    hass, monkeypatch, hass_admin_user, mode, legacy
):
    """Public service/reload and AI Task use one provider contract at the SDK wire."""
    import importlib

    from openai import AsyncAzureOpenAI

    entry, entity_id = await _task_entity(hass, mode)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "api_provider": "openai"}
    )
    await hass.async_block_till_done()
    shared_http = _raw_client(SimpleNamespace(_client=entry.runtime_data))._client
    requests = []
    replies = iter((5, 11))

    async def send(request, *args, **kwargs):
        requests.append(request)
        if request.method == "GET":
            assert request.url.path.endswith("/models")
            return httpx.Response(
                200, json={"object": "list", "data": []}, request=request
            )
        assert request.method == "POST"
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_text_reply(mode, json.dumps({"score": next(replies)})),
            request=request,
        )

    monkeypatch.setattr(shared_http, "send", send)
    await hass.services.async_call(
        DOMAIN,
        "change_config",
        {
            "config_entry": entry.entry_id,
            "base_url": "https://schema.openai.azure.com",
            "api_key": "schema-test-key",
            "api_version": "2025-04-01-preview",
            "skip_authentication": False,
        },
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    await hass.async_block_till_done()
    assert entry.data["api_provider"] == "azure"
    assert entry.state is ConfigEntryState.LOADED
    if legacy:
        # Independently exercise runtime protection for a pre-existing mismatch.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "api_provider": "openai"}
        )
        await hass.async_block_till_done()
        assert entry.data["api_provider"] == "openai"
    client = _raw_client(SimpleNamespace(_client=entry.runtime_data))
    assert isinstance(client, AsyncAzureOpenAI)
    assert client._client is shared_http
    assert any(request.method == "GET" for request in requests)

    api = (
        ai_task
        if hasattr(ai_task, "STRUCTURE_FIELD_SCHEMA")
        else importlib.import_module("homeassistant.components.ai_task.services")
    )
    fields = {
        "score": api.STRUCTURE_FIELD_SCHEMA(
            {
                "required": True,
                "selector": {"number": {"min": 0, "max": 10}},
            }
        )
    }
    structure = api._validate_structure_fields(fields)
    result = await ai_task.async_generate_data(
        hass,
        task_name="Bounded Azure task",
        entity_id=entity_id,
        instructions="Choose a score",
        structure=structure,
        **_task_context(Context(user_id=hass_admin_user.id)),
    )
    assert result.data == {"score": 5}
    with pytest.raises(HomeAssistantError, match="structure"):
        await ai_task.async_generate_data(
            hass,
            task_name="Reject out of bounds",
            entity_id=entity_id,
            instructions="Choose a score",
            structure=structure,
            **_task_context(Context(user_id=hass_admin_user.id)),
        )
    posts = [request for request in requests if request.method == "POST"]
    assert len(posts) == 2
    for request in posts:
        assert request.url.host == "schema.openai.azure.com"
        assert request.url.path.startswith("/openai/")
        if mode == API_MODE_RESPONSES:
            assert request.url.path.endswith("/responses")
        else:
            assert "/deployments/" in request.url.path
            assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        output = (
            body["text"]["format"]
            if mode == API_MODE_RESPONSES
            else body["response_format"]["json_schema"]
        )
        assert output["schema"]["properties"]["score"] == {"type": "number"}
    with pytest.raises(vol.Invalid):
        structure({"score": 11})


async def _task_entity(hass: HomeAssistant, mode: str, **options) -> tuple[Any, str]:
    entry = _entry(mode)
    entry.add_to_hass(hass)
    if options:
        from custom_components.extended_openai_conversation_responses.agent_config import (
            normalize_agent_config,
        )

        subentry = next(
            s for s in entry.subentries.values() if s.subentry_type == "ai_task_data"
        )
        hass.config_entries.async_update_subentry(
            entry, subentry, data=normalize_agent_config({**subentry.data, **options})
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    subentry = next(
        s for s in entry.subentries.values() if s.subentry_type == "ai_task_data"
    )
    entity_id = er.async_get(hass).async_get_entity_id(
        ai_task.DOMAIN, DOMAIN, subentry.subentry_id
    )
    assert entity_id is not None
    return entry, entity_id


def _wire(monkeypatch: pytest.MonkeyPatch, entry: Any, replies: list[Any]) -> Any:
    return _install_wire(
        monkeypatch, SimpleNamespace(_client=entry.runtime_data), replies
    )


def _text_reply(mode: str, text: str) -> bytes:
    return (
        _responses_sse_text(text)
        if mode == API_MODE_RESPONSES
        else _chat_sse_text(text)
    )


def _truncated_reply(mode: str) -> bytes:
    if mode == API_MODE_RESPONSES:
        frames = _responses_sse_text("partial").strip().split(b"\n\n")
        return b"\n\n".join(frames[:-1]) + b"\n\n"
    first = _chat_sse_text("partial").split(b"\n\n", 1)[0]
    event = json.loads(first.removeprefix(b"data: "))
    event["choices"][0]["finish_reason"] = None
    return f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()


def _assert_paths(wire: Any, mode: str, count: int) -> None:
    endpoint = "/v1/responses" if mode == API_MODE_RESPONSES else "/v1/chat/completions"
    assert [request["path"] for request in wire.requests] == [endpoint] * count
    for request in wire.requests:
        validate_request(request["path"], request["body"])


def _input_text(body: dict[str, Any]) -> str:
    return json.dumps(body.get("input", body.get("messages", [])), sort_keys=True)


@pytest.mark.parametrize("mode", MODES)
async def test_plain_and_structured_ai_tasks_cross_sdk_wire(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    entry, entity_id = await _task_entity(hass, mode)
    wire = _wire(
        monkeypatch,
        entry,
        [
            _text_reply(mode, "Plain result"),
            _text_reply(mode, '{"answer":"ready","count":2}'),
        ],
    )
    plain = await ai_task.async_generate_data(
        hass,
        task_name="Plain Wire Task",
        entity_id=entity_id,
        instructions="PLAIN_WIRE_INSTRUCTIONS",
    )
    schema = vol.Schema({vol.Required("answer"): str, vol.Required("count"): int})
    structured = await ai_task.async_generate_data(
        hass,
        task_name="Structured Wire Task",
        entity_id=entity_id,
        instructions="STRUCTURED_WIRE_INSTRUCTIONS",
        structure=schema,
    )
    assert plain.data == "Plain result"
    assert structured.data == {"answer": "ready", "count": 2}
    _assert_paths(wire, mode, 2)
    first, second = (request["body"] for request in wire.requests)
    input_key = "input" if mode == API_MODE_RESPONSES else "messages"
    assert (
        next(item for item in first[input_key] if item.get("role") == "user")["content"]
        == "PLAIN_WIRE_INSTRUCTIONS"
    )
    assert (
        next(item for item in second[input_key] if item.get("role") == "user")[
            "content"
        ]
        == "STRUCTURED_WIRE_INSTRUCTIONS"
    )
    assert first["stream"] is True
    assert second["stream"] is True
    assert "PLAIN_WIRE_INSTRUCTIONS" in _input_text(first)
    assert "STRUCTURED_WIRE_INSTRUCTIONS" in _input_text(second)
    assert "PLAIN_WIRE_INSTRUCTIONS" not in _input_text(second)
    output_format = (
        second["text"]["format"]
        if mode == API_MODE_RESPONSES
        else second["response_format"]["json_schema"]
    )
    assert output_format["strict"] is True
    assert set(output_format["schema"]["properties"]) == {"answer", "count"}
    assert output_format["schema"]["required"] == ["answer", "count"]


@pytest.mark.parametrize("model", ["gpt-6.2-sol", "gpt-6.2-astra"])
@pytest.mark.parametrize("mode", MODES)
async def test_gpt_62_ai_task_structured_output(hass, monkeypatch, model, mode):
    entry, entity_id = await _task_entity(hass, mode, chat_model=model)
    wire = _wire(monkeypatch, entry, [_text_reply(mode, '{"ready":true}')])

    result = await ai_task.async_generate_data(
        hass,
        task_name="Readiness",
        entity_id=entity_id,
        instructions="Return readiness.",
        structure=vol.Schema({vol.Required("ready"): bool}),
    )

    assert result.data == {"ready": True}
    _assert_paths(wire, mode, 1)
    body = wire.requests[0]["body"]
    assert body["model"] == model
    if mode == API_MODE_RESPONSES:
        output_format = body["text"]["format"]
        assert body["reasoning"] == {"effort": "low"}
    else:
        output_format = body["response_format"]["json_schema"]
        assert body["reasoning_effort"] == "low"
    assert output_format["strict"] is True
    assert output_format["schema"]["required"] == ["ready"]
    assert {"temperature", "top_p", "logprobs", "top_logprobs", "max_tokens"}.isdisjoint(body)
    assert "message.output_text.logprobs" not in body.get("include", [])


@pytest.mark.parametrize(
    ("mode", "saved_model", "effort", "expected_model", "wire_mode"),
    [
        (API_MODE_AUTO, None, "low", "gpt-6.1-terra", API_MODE_RESPONSES),
        (API_MODE_CHAT_COMPLETIONS, None, "medium", "gpt-5.2", API_MODE_CHAT_COMPLETIONS),
        (API_MODE_CHAT_COMPLETIONS, "gpt-6-luna", "none", "gpt-6-luna", API_MODE_CHAT_COMPLETIONS),
        (API_MODE_CHAT_COMPLETIONS, None, "minimal", None, API_MODE_CHAT_COMPLETIONS),
    ],
    ids=["auto", "chat", "explicit-model", "no-compatible-model"],
)
async def test_omitted_direct_model_upgrades_for_conversation_and_ai_task(
    hass, monkeypatch, mode, saved_model, effort, expected_model, wire_mode
):
    from custom_components.extended_openai_conversation_responses.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    options = {"api_mode": mode, "reasoning_effort": effort, "max_tokens": 777}
    if saved_model is not None:
        options[CONF_CHAT_MODEL] = saved_model
    entry = _make_entry(conversation_options=options)
    entry.add_to_hass(hass)
    task = next(s for s in entry.subentries.values() if s.subentry_type == "ai_task_data")
    task_options = dict(DEFAULT_AI_TASK_OPTIONS)
    task_options.pop(CONF_CHAT_MODEL)
    task_options.update(options)
    hass.config_entries.async_update_subentry(entry, task, data=task_options)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry.entry_id)
    entity_id = er.async_get(hass).async_get_entity_id(ai_task.DOMAIN, DOMAIN, task.subentry_id)
    wire = _wire(
        monkeypatch,
        entry,
        [_text_reply(wire_mode, "Assist ready."), _text_reply(wire_mode, '{"ready":true}')],
    )

    assert _speech(await _say(hass, agent)) == "Assist ready."
    result = await ai_task.async_generate_data(
        hass,
        task_name="Readiness",
        entity_id=entity_id,
        instructions="Report readiness.",
        structure=vol.Schema({vol.Required("ready"): bool}),
    )
    assert result.data == {"ready": True}
    _assert_paths(wire, wire_mode, 2)
    for request in wire.requests:
        body = request["body"]
        assert body["model"] == (expected_model or "gpt-5-mini")
        if wire_mode == API_MODE_RESPONSES:
            assert body["reasoning"]["effort"] == effort
            assert body["max_output_tokens"] == 777
        else:
            assert body["reasoning_effort"] == effort
            assert body["max_completion_tokens"] == 777
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    if expected_model is None:
        assert agent.subentry.data == options
        assert task.data == task_options
        notices = diagnostics["model_selection_notices"]
        assert {notice["subentry_type"] for notice in notices} == {
            "conversation", "ai_task_data"
        }
        assert all("Select a current model" in notice["message"] for notice in notices)
    else:
        assert agent.subentry.data == {**options, CONF_CHAT_MODEL: expected_model}
        assert task.data == {**task_options, CONF_CHAT_MODEL: expected_model}
        assert "model_selection_notices" not in diagnostics


@pytest.mark.parametrize("mode", MODES)
async def test_caller_tool_round_trip_crosses_sdk_wire_with_ha_context(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    entry, entity_id = await _task_entity(hass, mode)
    probe = ContextProbeTool()
    caller = CallerAPI(hass=hass, id="wire-probe", name="Wire Probe")
    caller.tools = [probe]
    user = MockUser(id="ai-task-wire-user", name="AI Task Wire User", is_owner=True)
    user.add_to_hass(hass)
    task_context = _task_context(Context(user_id=user.id))
    requests: list[dict[str, Any]] = []

    async def send(request: httpx.Request, *args: Any, **kwargs: Any) -> httpx.Response:
        del args, kwargs
        body = json.loads(request.content)
        requests.append({"path": request.url.path, "body": body})
        if len(requests) == 1:
            tools = body["tools"]
            assert len(tools) == 1
            name = (
                tools[0]["name"]
                if mode == API_MODE_RESPONSES
                else tools[0]["function"]["name"]
            )
            schema = (
                tools[0]["parameters"]
                if mode == API_MODE_RESPONSES
                else tools[0]["function"]["parameters"]
            )
            assert "value" in schema["properties"]
            payload = (
                _responses_sse_tool_call(
                    "call-ai-task-wire", name, {"value": "from-wire"}
                )
                if mode == API_MODE_RESPONSES
                else _chat_sse_tool_call(
                    "call-ai-task-wire", name, {"value": "from-wire"}
                )
            )
        else:
            payload = _text_reply(
                mode, "Tool wire complete" if len(requests) == 2 else "Next independent"
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=payload,
            request=request,
        )

    raw = _raw_client(SimpleNamespace(_client=entry.runtime_data))
    monkeypatch.setattr(raw._client, "send", send)
    result = await ai_task.async_generate_data(
        hass,
        task_name="Caller Tool Wire Task",
        entity_id=entity_id,
        instructions="Call the context probe.",
        llm_api=caller,
        **task_context,
    )
    assert result.data == "Tool wire complete"
    next_task = await ai_task.async_generate_data(
        hass,
        task_name="After Caller Tool",
        entity_id=entity_id,
        instructions="NEXT_INDEPENDENT_MARKER",
    )
    assert next_task.data == "Next independent"
    assert len(requests) == 3
    endpoint = "/v1/responses" if mode == API_MODE_RESPONSES else "/v1/chat/completions"
    assert [request["path"] for request in requests] == [endpoint] * 3
    assert len(probe.calls) == 1
    tool_input, llm_context = probe.calls[0]
    assert tool_input.tool_name == "context_probe"
    assert tool_input.tool_args == {"value": "from-wire"}
    # Preserve the exact caller where available and never invent one on older Core.
    assert llm_context.context is task_context.get("context")
    second = requests[1]["body"]
    if mode == API_MODE_RESPONSES:
        function_call = next(
            item for item in second["input"] if item.get("type") == "function_call"
        )
        assert function_call["call_id"] == "call-ai-task-wire"
        output = next(
            item
            for item in second["input"]
            if item.get("type") == "function_call_output"
        )
        assert output["call_id"] == "call-ai-task-wire"
        serialized = output["output"]
    else:
        assistant = next(item for item in second["messages"] if item.get("tool_calls"))
        assert assistant["tool_calls"][0]["id"] == "call-ai-task-wire"
        output = next(item for item in second["messages"] if item.get("role") == "tool")
        assert output["tool_call_id"] == "call-ai-task-wire"
        serialized = output["content"]
    assert json.loads(serialized) == {"result": {"echo": "from-wire"}}
    last_body = requests[2]["body"]
    assert "tools" not in last_body
    assert "NEXT_INDEPENDENT_MARKER" in _input_text(last_body)
    assert "from-wire" not in json.dumps(last_body)
    assert "call-ai-task-wire" not in json.dumps(last_body)


@pytest.mark.parametrize("mode", (*MODES, API_MODE_AUTO))
@pytest.mark.parametrize(
    "mime_type,filename", [("image/png", "probe.png"), ("application/pdf", "probe.pdf")]
)
async def test_local_attachment_bytes_cross_sdk_wire(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    mime_type: str,
    filename: str,
) -> None:
    source = tmp_path / filename
    content = b"EOAI local attachment bytes \x00\xff"
    source.write_bytes(content)
    hass.config.media_dirs["local"] = str(tmp_path)
    entry, entity_id = await _task_entity(hass, mode, chat_model="gpt-5-mini")
    wire_mode = mode
    if mode == API_MODE_AUTO:
        wire_mode = (
            API_MODE_RESPONSES
            if mime_type == "application/pdf"
            else API_MODE_CHAT_COMPLETIONS
        )
    wire = _wire(monkeypatch, entry, [_text_reply(wire_mode, "Attachment inspected")])
    attachment = {
        "media_content_id": f"media-source://media_source/local/{filename}",
        "media_content_type": mime_type,
    }
    if mode == API_MODE_CHAT_COMPLETIONS and mime_type == "application/pdf":
        with pytest.raises(HomeAssistantError, match="supports image attachments"):
            await ai_task.async_generate_data(
                hass,
                task_name="Unsupported PDF",
                entity_id=entity_id,
                instructions="Inspect file",
                attachments=[attachment],
            )
        assert wire.requests == []
        return
    result = await ai_task.async_generate_data(
        hass,
        task_name="Attachment Wire Task",
        entity_id=entity_id,
        instructions="Inspect file",
        attachments=[attachment],
    )
    assert result.data == "Attachment inspected"
    _assert_paths(wire, wire_mode, 1)
    user = next(
        item
        for item in wire.requests[0]["body"].get(
            "input", wire.requests[0]["body"].get("messages")
        )
        if item.get("role") == "user"
    )
    part = next(
        item
        for item in user["content"]
        if item["type"] != ("input_text" if wire_mode == API_MODE_RESPONSES else "text")
    )
    if mime_type == "application/pdf":
        assert part["type"] == "input_file"
        assert part["filename"] == filename
        data_url = part["file_data"]
    elif wire_mode == API_MODE_RESPONSES:
        assert part["type"] == "input_image"
        data_url = part["image_url"]
    else:
        assert part["type"] == "image_url"
        data_url = part["image_url"]["url"]
    assert data_url.startswith(f"data:{mime_type};base64,")
    assert base64.b64decode(data_url.split(",", 1)[1]) == content


@pytest.mark.parametrize("mode", MODES)
async def test_unavailable_local_attachment_never_reaches_provider(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    hass.config.media_dirs["local"] = str(tmp_path)
    entry, entity_id = await _task_entity(hass, mode)
    wire = _wire(monkeypatch, entry, [])
    with pytest.raises(HomeAssistantError, match="does not exist"):
        await ai_task.async_generate_data(
            hass,
            task_name="Missing Local Attachment",
            entity_id=entity_id,
            instructions="Inspect absent image",
            attachments=[
                {
                    "media_content_id": "media-source://media_source/local/absent.png",
                    "media_content_type": "image/png",
                }
            ],
        )
    assert wire.requests == []


@pytest.mark.parametrize("mode", MODES)
async def test_failed_ai_task_does_not_leak_request_state_to_next_task(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    source = tmp_path / "private.png"
    source.write_bytes(b"PRIVATE_ATTACHMENT_MARKER")
    hass.config.media_dirs["local"] = str(tmp_path)
    entry, entity_id = await _task_entity(hass, mode)
    wire = _wire(
        monkeypatch,
        entry,
        [
            _text_reply(mode, "invalid json"),
            (
                400,
                {
                    "error": {
                        "message": "provider rejected request",
                        "type": "invalid_request_error",
                    }
                },
            ),
            _text_reply(mode, "Independent task complete"),
        ],
    )
    attachment = {
        "media_content_id": "media-source://media_source/local/private.png",
        "media_content_type": "image/png",
    }
    with pytest.raises(HomeAssistantError, match="structured response"):
        await ai_task.async_generate_data(
            hass,
            task_name="Private Structured Task",
            entity_id=entity_id,
            instructions="PRIVATE_INSTRUCTIONS_MARKER",
            structure=vol.Schema({vol.Required("answer"): str}),
            attachments=[attachment],
        )
    with pytest.raises(HomeAssistantError, match="Provider request failed"):
        await ai_task.async_generate_data(
            hass,
            task_name="Provider Failure Task",
            entity_id=entity_id,
            instructions="FAILED_TASK_MARKER",
        )
    recovered = await ai_task.async_generate_data(
        hass,
        task_name="Independent Task",
        entity_id=entity_id,
        instructions="INDEPENDENT_TASK_MARKER",
    )
    assert recovered.data == "Independent task complete"
    _assert_paths(wire, mode, 3)
    final_body = wire.requests[2]["body"]
    final_text = json.dumps(final_body, sort_keys=True)
    encoded_private = base64.b64encode(source.read_bytes()).decode()
    assert encoded_private in json.dumps(wire.requests[0]["body"])
    assert "INDEPENDENT_TASK_MARKER" in final_text
    for absent in (
        "PRIVATE_INSTRUCTIONS_MARKER",
        encoded_private,
        "FAILED_TASK_MARKER",
        "function_call_output",
    ):
        assert absent not in final_text
    assert "response_format" not in final_body
    assert (
        "text" not in final_body
        or final_body["text"].get("format", {}).get("type") != "json_schema"
    )


@pytest.mark.parametrize("mode", MODES)
async def test_truncated_provider_stream_cannot_complete_ai_task_or_poison_next(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    entry, entity_id = await _task_entity(hass, mode)
    wire = _wire(
        monkeypatch, entry, [_truncated_reply(mode), _text_reply(mode, "Recovered")]
    )
    with pytest.raises(HomeAssistantError):
        await ai_task.async_generate_data(
            hass,
            task_name="Truncated Provider Task",
            entity_id=entity_id,
            instructions="TRUNCATED_TASK_MARKER",
        )
    recovered = await ai_task.async_generate_data(
        hass,
        task_name="Recovered Provider Task",
        entity_id=entity_id,
        instructions="RECOVERED_TASK_MARKER",
    )
    assert recovered.data == "Recovered"
    _assert_paths(wire, mode, 2)
    second = _input_text(wire.requests[1]["body"])
    assert "RECOVERED_TASK_MARKER" in second
    assert "TRUNCATED_TASK_MARKER" not in second


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "payload,valid",
    [
        ("null", False),
        ("[]", False),
        ("{}", False),
        ('{"answer":"ready"}', False),
        ('{"answer":"ready","count":"two"}', False),
        ('{"answer":"ready","count":2}', True),
        ('{"answer":"ready","count":0,"active":false,"note":null}', True),
    ],
)
async def test_structured_task_output_matches_caller_contract_and_recovers(
    hass, monkeypatch, mode, payload, valid
):
    entry, entity_id = await _task_entity(hass, mode)
    schema = vol.Schema(
        {
            vol.Required("answer"): str,
            vol.Required("count"): int,
            vol.Optional("active"): bool,
            vol.Optional("note"): vol.Any(None, str),
        }
    )
    wire = _wire(
        monkeypatch,
        entry,
        [
            _text_reply(mode, payload),
            _text_reply(mode, '{"answer":"healthy","count":0}'),
        ],
    )

    async def generate(name):
        return await ai_task.async_generate_data(
            hass,
            task_name=name,
            entity_id=entity_id,
            instructions=name,
            structure=schema,
        )

    if valid:
        result = await generate("Contract task")
        assert result.data == json.loads(payload)
    else:
        with pytest.raises(
            HomeAssistantError, match="does not match the requested structure"
        ):
            await generate("Contract task")
    healthy = await generate("Healthy independent task")
    assert healthy.data == {"answer": "healthy", "count": 0}
    _assert_paths(wire, mode, 2)
    assert "Contract task" not in _input_text(wire.requests[-1]["body"])


@pytest.mark.parametrize("mode", MODES)
async def test_structured_task_returns_selector_normalized_data(
    hass, monkeypatch, mode
):
    from homeassistant.helpers import selector

    entry, entity_id = await _task_entity(hass, mode)
    schema = vol.Schema(
        {vol.Required("count"): selector.NumberSelector({"mode": "box", "min": 0})}
    )
    _wire(
        monkeypatch,
        entry,
        [_text_reply(mode, '{"count":"NaN"}'), _text_reply(mode, '{"count":2}')],
    )
    with pytest.raises(
        HomeAssistantError, match="cannot be returned as Home Assistant JSON"
    ):
        await ai_task.async_generate_data(
            hass,
            task_name="Non-finite selector result",
            entity_id=entity_id,
            instructions="Return count",
            structure=schema,
        )
    result = await ai_task.async_generate_data(
        hass,
        task_name="Selector task",
        entity_id=entity_id,
        instructions="Return count",
        structure=schema,
    )
    assert result.data == {"count": 2.0}
    assert isinstance(result.data["count"], float)


@pytest.mark.parametrize("mode", MODES)
async def test_invalid_final_task_structure_does_not_replay_completed_caller_action(
    hass, monkeypatch, mode
):
    await replay_invalid_final_task_action(hass, monkeypatch, mode)


async def replay_invalid_final_task_action(hass, monkeypatch, mode, trace=None):
    """Shared production journey with optional realised operation evidence."""

    def record(op, **fields):
        if trace is not None:
            trace.append({"op": op, **fields})

    entry, entity_id = await _task_entity(hass, mode)
    effects = []

    async def action(call):
        effects.append(call.data["value"])
        hass.states.async_set("sensor.task_effect_count", len(effects))
        record("execute_effect", marker="once")

    hass.services.async_register("task_probe", "record", action)

    class ActionProbe(ContextProbeTool):
        async def async_call(self, hass, tool_input, llm_context):
            await hass.services.async_call(
                "task_probe",
                "record",
                {"value": tool_input.tool_args["value"]},
                blocking=True,
                context=llm_context.context,
            )
            return await super().async_call(hass, tool_input, llm_context)

    probe = ActionProbe()
    caller = CallerAPI(hass=hass, id="structured-action", name="Structured action")
    caller.tools = [probe]
    requests = []

    async def send(request, *args, **kwargs):
        body = json.loads(request.content)
        requests.append({"path": request.url.path, "body": body})
        if len(requests) == 1:
            record("request_tool")
            tool = body["tools"][0]
            name = (
                tool["name"] if mode == API_MODE_RESPONSES else tool["function"]["name"]
            )
            tool_reply = (
                _responses_sse_tool_call
                if mode == API_MODE_RESPONSES
                else _chat_sse_tool_call
            )
            payload = tool_reply(
                "completed-task-action", name, {"value": "already completed"}
            )
        elif len(requests) == 2:
            record("return_invalid_structured_output")
            payload = _text_reply(mode, '{"answer":"partial"}')
        elif len(requests) == 3:
            payload = _text_reply(mode, '{"answer":"healthy","count":0}')
        else:
            raise AssertionError("Invalid final output replayed the task")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=payload,
            request=request,
        )

    monkeypatch.setattr(
        _raw_client(SimpleNamespace(_client=entry.runtime_data))._client, "send", send
    )
    schema = vol.Schema({vol.Required("answer"): str, vol.Required("count"): int})
    with pytest.raises(
        HomeAssistantError, match="does not match the requested structure"
    ):
        await ai_task.async_generate_data(
            hass,
            task_name="Action then invalid output",
            entity_id=entity_id,
            instructions="Call the action then answer",
            structure=schema,
            llm_api=caller,
            **_task_context(Context()),
        )
    assert effects == ["already completed"]
    record("assert_failure")
    assert len(probe.calls) == 1
    assert len(requests) == 2
    assert hass.states.get("sensor.task_effect_count").state == "1"
    healthy = await ai_task.async_generate_data(
        hass,
        task_name="Healthy independent task",
        entity_id=entity_id,
        instructions="Answer only",
        structure=schema,
    )
    assert healthy.data == {"answer": "healthy", "count": 0}
    record("healthy_independent_task")
    assert effects == ["already completed"]
    assert len(probe.calls) == 1
    assert len(requests) == 3
    assert "already completed" not in _input_text(requests[-1]["body"])
    record("assert_effect_count", count=1)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("nested_present", [False, True])
async def test_optional_structured_output_round_trips_provider_contract(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    nested_present: bool,
) -> None:
    """Provider-accepted optional nulls become omission; caller nulls survive."""
    from jsonschema import Draft202012Validator

    entry, entity_id = await _task_entity(hass, mode)
    schema = vol.Schema(
        {
            vol.Required("answer"): str,
            vol.Optional("text"): str,
            vol.Optional("language", default="en"): str,
            vol.Required("default"): str,
            vol.Optional("number"): int,
            vol.Optional("select"): vol.In(["red", "blue"]),
            vol.Optional("fixed"): vol.Equal("fixed"),
            vol.Optional("nested"): {
                vol.Required("key"): str,
                vol.Optional("count", default=3): int,
            },
            vol.Optional("nullable"): vol.Any(None, str),
            vol.Required("required_nullable"): vol.Any(None, str),
            vol.Optional("rows"): [
                {vol.Optional("text", default="row"): vol.Any(str, int)}
            ],
        }
    )
    payload = {
        "answer": "ready",
        "text": None,
        "language": None,
        "default": "user field",
        "number": None,
        "select": None,
        "fixed": None,
        "nested": {"key": "inside", "count": None} if nested_present else None,
        "nullable": None,
        "required_nullable": None,
        "rows": [{"text": None}],
    }
    invalid = dict(payload, answer=None)
    wire = _wire(
        monkeypatch,
        entry,
        [
            _text_reply(mode, json.dumps(payload)),
            _text_reply(mode, json.dumps(invalid)),
            _text_reply(mode, json.dumps(dict(payload, number="not-a-number"))),
        ],
    )
    result = await ai_task.async_generate_data(
        hass,
        task_name="Optional wire",
        entity_id=entity_id,
        instructions="Return structured data",
        structure=schema,
    )
    emitted = wire.requests[0]["body"]
    emitted = (
        emitted["text"]["format"]
        if mode == API_MODE_RESPONSES
        else emitted["response_format"]["json_schema"]
    )["schema"]
    assert set(emitted["required"]) == set(emitted["properties"])
    assert emitted["properties"]["answer"] == {"type": "string"}
    assert emitted["properties"]["default"] == {"type": "string"}
    for property_schema in (
        emitted["properties"]["language"],
        emitted["properties"]["nested"]["properties"]["count"],
        emitted["properties"]["rows"]["items"]["properties"]["text"],
    ):
        assert "default" not in property_schema
    Draft202012Validator(emitted).validate(payload)
    assert not Draft202012Validator(emitted).is_valid(invalid)
    expected = {
        "answer": "ready",
        "language": "en",
        "default": "user field",
        "nullable": None,
        "required_nullable": None,
        "rows": [{"text": "row"}],
    }
    if nested_present:
        expected["nested"] = {"key": "inside", "count": 3}
    assert result.data == expected
    assert schema(result.data) == result.data
    for _ in range(2):
        with pytest.raises(HomeAssistantError, match="requested structure"):
            await ai_task.async_generate_data(
                hass,
                task_name="Invalid wire",
                entity_id=entity_id,
                instructions="Return structured data",
                structure=schema,
            )
    _assert_paths(wire, mode, 3)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("continue_on_error", [False, True])
async def test_provider_failure_script_respects_continue_on_error(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    continue_on_error: bool,
) -> None:
    entry, entity_id = await _task_entity(hass, mode)
    from custom_components.extended_openai_conversation_responses import (
        ai_task as platform,
    )

    failures = []
    record_failure = platform.record_current_provider_failure

    def record_once(error):
        failures.append(error)
        record_failure(error)

    monkeypatch.setattr(platform, "record_current_provider_failure", record_once)
    raw_client = _raw_client(SimpleNamespace(_client=entry.runtime_data))
    monkeypatch.setattr(raw_client, "max_retries", 0)
    wire = _wire(
        monkeypatch,
        entry,
        [
            (
                429,
                {
                    "error": {
                        "message": "Optional summary rate limited",
                        "type": "rate_limit_error",
                        "code": "rate_limit_exceeded",
                    }
                },
            )
        ],
    )
    followups = []
    hass.bus.async_listen("eoai_followup_action", lambda event: followups.append(event))
    sequence = cv.SCRIPT_SCHEMA(
        [
            {
                "action": "ai_task.generate_data",
                "continue_on_error": continue_on_error,
                "data": {
                    "entity_id": entity_id,
                    "task_name": "Optional summary",
                    "instructions": "Summarize",
                },
                "response_variable": "task_result",
            },
            {"event": "eoai_followup_action"},
        ]
    )
    script = Script(
        hass, sequence, "AI Task fallback", "extended_openai_conversation_responses"
    )
    if continue_on_error:
        await script.async_run(context=Context())
    else:
        with pytest.raises(
            HomeAssistantError, match="Provider rate limit reached"
        ) as raised:
            await script.async_run(context=Context())
        assert "Optional summary rate limited" not in str(raised.value)
        assert raised.value.__cause__ is None
        assert raised.value.__context__ is None
    await hass.async_block_till_done()
    assert len(followups) == int(continue_on_error)
    _assert_paths(wire, mode, 1)
    assert len(failures) == 1
    assert isinstance(failures[0], RateLimitError)


@pytest.mark.parametrize("mode", MODES)
async def test_provider_cancellation_is_not_translated_or_retried(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    entry, entity_id = await _task_entity(hass, mode)
    started = asyncio.Event()
    calls = []

    async def blocked(request, *args, **kwargs):
        calls.append(request)
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(
        _raw_client(SimpleNamespace(_client=entry.runtime_data))._client,
        "send",
        blocked,
    )
    pending = asyncio.create_task(
        hass.services.async_call(
            "ai_task",
            "generate_data",
            {
                "entity_id": entity_id,
                "task_name": "Cancelled summary",
                "instructions": "Summarize",
            },
            blocking=True,
            return_response=True,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert len(calls) == 1
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
@pytest.mark.parametrize("structured", [False, True])
async def test_ai_task_combines_final_response_messages_and_omits_commentary(
    hass, monkeypatch, structured, streaming
):
    from tests_real_ha.test_provider_input_history import _multi_message_response

    entry, entity_id = await _task_entity(
        hass,
        API_MODE_RESPONSES,
        **(
            {}
            if streaming
            else {"chat_model": "gpt-5.5-pro", "reasoning_effort": "medium"}
        ),
    )
    parts = [
        ("commentary", "Working on it"),
        ("final_answer", '{"answer":"hel' if structured else "First answer"),
        ("commentary", "Still working"),
        ("final_answer", 'lo"}' if structured else "Second answer"),
    ]
    wire = _wire(
        monkeypatch, entry, [_multi_message_response(parts, streaming=streaming)]
    )
    result = await ai_task.async_generate_data(
        hass,
        task_name="Multi-message task",
        entity_id=entity_id,
        instructions="Return the answer",
        **(
            {"structure": vol.Schema({vol.Required("answer"): str})}
            if structured
            else {}
        ),
    )
    assert result.data == (
        {"answer": "hello"} if structured else "First answer\n\nSecond answer"
    )
    _assert_paths(wire, API_MODE_RESPONSES, 1)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("limit", [37, 600, None, "legacy"])
async def test_nested_task_owns_its_provider_deadline(hass, monkeypatch, mode, limit):
    """AI Task keeps its own deadline inside a voice request and outside it."""
    from custom_components.extended_openai_conversation_responses.request_origin import (
        bind_request_satellite,
    )
    from tests_real_ha import test_ai_task_runtime

    if limit == "legacy":
        previous = dict(test_ai_task_runtime.DEFAULT_AI_TASK_OPTIONS)
        previous.pop("provider_timeout")
        monkeypatch.setattr(test_ai_task_runtime, "DEFAULT_AI_TASK_OPTIONS", previous)
    options = (
        {"provider_timeout": limit, "satellite_provider_timeout": 9}
        if isinstance(limit, int)
        else {}
    )
    entry, entity_id = await _task_entity(hass, mode, **options)
    if limit == "legacy":
        (task,) = entry.subentries.values()
        assert "provider_timeout" not in task.data
    raw = _raw_client(SimpleNamespace(_client=entry.runtime_data))
    wire = _wire(monkeypatch, entry, [_text_reply(mode, "Ready.")] * 2)
    phases = []

    async def send(request, *args, **kwargs):
        phases.append(request.extensions["timeout"])
        return await wire.send(request, *args, **kwargs)

    monkeypatch.setattr(raw._client, "send", send)
    expected = options.get("provider_timeout", 600)
    clock = asyncio.get_running_loop().time
    for origin in ("assist_satellite.room", None):
        with bind_request_satellite(hass, origin):
            started = clock()
            result = await ai_task.async_generate_data(
                hass,
                task_name="Independent budget",
                entity_id=entity_id,
                instructions="Ready?",
            )
            elapsed = clock() - started
        assert result.data == "Ready."
        phase = phases[-1]
        assert phase["connect"] == 5
        assert phase["pool"] == phase["write"] == phase["read"]
        assert expected - elapsed - 0.001 <= phase["read"] <= expected
        assert not wire.requests[-1]["body"].keys() & {
            "timeout",
            "provider_timeout",
            "satellite_provider_timeout",
        }
    assert len(phases) == len(wire.requests) == 2
    assert raw.max_retries == 0
