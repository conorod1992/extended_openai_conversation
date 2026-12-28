"""First-run and live requests through HA, real SDK serialization and a local transport."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from tests_real_ha.test_acceptance_lifecycle import (
    _make_entry,
    _registry_entries,
    _setup_entry,
)
from tests_real_ha.test_config_flow import _suggested_values
from tests_real_ha.test_provider_wire_e2e import (
    _TOOL_ARGUMENTS,
    _prepare_service,
    _say,
    _speech,
)

from custom_components.extended_openai_conversation_responses import (
    helpers,
    provider_credentials,
    provider_setup,
)
from custom_components.extended_openai_conversation_responses.agent_test import (
    async_test_agent,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from homeassistant.components import ai_task, conversation
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
)
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

BASE = "https://voice.invalid/v1"
CHAT = "chat_completions"
RESPONSES = "responses"
MODEL = "home-local"
ID = "call_9876543210"
SAMPLE = {"name": "sample_colour", "arguments": '{"sample":"lamp"}'}


def _reply(mode=CHAT, content="OK", *, call=None, identity=ID):
    if mode == CHAT:
        message = {"role": "assistant", "content": content}
        if call:
            message["tool_calls"] = [
                {"id": identity, "type": "function", "function": call}
            ]
        return {
            "id": "chat-test",
            "object": "chat.completion",
            "created": 1,
            "model": MODEL,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls" if call else "stop",
                }
            ],
        }
    item = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": content, "annotations": []}],
    }
    if call:
        item = {
            "type": "function_call",
            "id": "fc_1",
            "call_id": identity,
            "status": "completed",
            **call,
        }
    return {
        "id": "resp_1",
        "model": MODEL,
        "object": "response",
        "status": "completed",
        "output": [item],
    }


@pytest.fixture
async def server(hass, monkeypatch):
    state = SimpleNamespace(
        models=[MODEL],
        list_status=200,
        requests=[],
        replies=[],
        entered=asyncio.Event(),
        hold=None,
    )

    async def transport(request):
        body = json.loads(request.content) if request.content else {}
        state.requests.append((request, body))
        if state.hold is not None:
            state.entered.set()
            await state.hold.wait()
        if request.method == "GET":
            if state.list_status != 200:
                return httpx.Response(
                    state.list_status, json={"error": {"message": "private-list-error"}}
                )
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": identifier,
                            "created": 1,
                            "owned_by": "test",
                            "object": "model",
                        }
                        for identifier in state.models
                    ],
                },
            )
        reply = state.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(
                reply, json={"error": {"message": "private deployment error"}}
            )
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        yield state


async def _start(hass, provider="compatible"):
    first = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert first["step_id"] == "user"
    flow_id = first["flow_id"]

    async def send(**kwargs):
        return await hass.config_entries.flow.async_configure(flow_id, kwargs)

    result = await send(api_provider=provider, name="Test connection")
    return send, result


async def _local(hass, server, *, base=BASE, **credentials):
    send, result = await _start(hass)
    assert result["step_id"] == "compatible_endpoint"
    result = await send(base_url=base)
    assert result["step_id"] == "compatible_credentials", result
    assert not server.requests
    result = await send(**credentials)
    return send, result


async def _save(hass, send):
    result = await send(decision="save")
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert {s.subentry_type for s in entry.subentries.values()} == {
        "conversation",
        "ai_task_data",
    }
    return entry


@pytest.mark.parametrize("mode", [CHAT, RESPONSES])
async def test_local_setup_to_live_conversation_and_ai_task(
    hass, server, monkeypatch, mode
):
    """Listing, three optional exchanges and three distinct live paths stay on one route."""
    monkeypatch.setenv("OPENAI_API_KEY", "private-environment-key")
    calls = await _prepare_service(hass)
    send, picker = await _local(hass, server)
    assert picker["step_id"] == "setup_model"
    assert _suggested_values(picker["data_schema"]) == {"chat_model": MODEL}
    assert [r.url.path for r, _ in server.requests] == ["/v1/models"]
    assert picker["data_schema"]({"chat_model": MODEL}) == {
        "chat_model": MODEL,
        "api_mode": CHAT,
        "test_reply": False,
        "test_tools": False,
    }
    server.replies = [
        _reply(mode),
        _reply(mode, None, call=SAMPLE),
        _reply(mode, "Blue."),
    ]
    review = await send(
        chat_model=MODEL, api_mode=mode, test_reply=True, test_tools=True
    )
    assert review["step_id"] == "setup_review_reply_tools", review.get("errors")
    assert set(review["description_placeholders"]) == {"origin", "model", "mode"}
    assert len(server.requests) == 4
    first, tool, result = [body for _, body in server.requests[1:]]
    field = "messages" if mode == CHAT else "input"
    assert first[field] == [{"role": "user", "content": "Reply with only OK."}]
    assert "tools" not in first
    assert first["max_tokens" if mode == CHAT else "max_output_tokens"] == 128
    assert len(tool["tools"]) == 1
    assert "sample_colour" in str(tool) and "execute_services" not in str(tool)
    if mode == CHAT:
        assert result[field][-2]["content"] == ""
        assert (
            result[field][-2]["tool_calls"][0]["id"]
            == result[field][-1]["tool_call_id"]
            == ID
        )
    else:
        assert result["store"] is False
        assert result[field][-2]["call_id"] == result[field][-1]["call_id"] == ID
        assert result[field][-1]["type"] == "function_call_output"
    entry = await _save(hass, send)
    assert all(
        s.data["chat_model"] == MODEL and s.data["api_mode"] == mode
        for s in entry.subentries.values()
    )
    agent = next(
        s for s in entry.subentries.values() if s.subentry_type == "conversation"
    )
    assert agent.data["functions"] == "[]" and agent.data["function_groups"] == []
    assert agent.data["max_function_calls_per_conversation"] == 0
    assert not agent.data["exposed_entities_enabled"]
    assert entry.data["api_provider"] == "openai"
    assert "private" not in str(entry.data) and "call_987" not in str(entry.data)
    server.replies = [
        _reply(mode),
        _reply(mode, "Conversation works."),
        _reply(mode, "Task works."),
    ]
    report = await async_test_agent(hass, entry, agent)
    assert report.status == "Passed", [
        (c.name, c.message) for c in report.checks if c.status == "Failed"
    ]
    assert any(
        c.name == "Setup history" and "simulated" in c.message for c in report.checks
    )
    actual = await _say(hass, conversation.async_get_agent(hass, entry.entry_id))
    assert _speech(actual) == "Conversation works."
    task_id = next(
        e.entity_id for e in _registry_entries(hass, entry) if e.domain == "ai_task"
    )
    task = await ai_task.async_generate_data(
        hass, task_name="Example", entity_id=task_id, instructions="Give the result"
    )
    assert task.data == "Task works."
    assert not server.replies
    assert len(server.requests) == 8
    for request, body in server.requests:
        assert request.headers["authorization"] == "Bearer local-no-key"
        assert request.url.host == "voice.invalid"
        if body:
            assert request.url.path == (
                "/v1/chat/completions" if mode == CHAT else "/v1/responses"
            )
            assert body["model"] == MODEL
            assert not body.get("stream") and "stream_options" not in body
            assert "light.provider_wire" not in str(body)
    assert all(not b.get("tools") for _, b in server.requests[-3:])
    assert not calls


@pytest.mark.parametrize(
    "models",
    [
        [],
        [
            "multi/a:large",
            "multi/b:small",
            "multi/a:large",
            "",
            " a ",
            "a" + "x" * 256,
            "a\nb",
            "bad`name",
        ],
        [f"id-{n}" for n in range(220)],
    ],
    ids=["empty", "multiple", "long_list"],
)
async def test_manual_model_no_billing_and_clean_draft(hass, server, models):
    server.models = models
    send, result = await _local(hass, server, api_key="fixture-server-key")
    assert result["step_id"] == "setup_model"
    schema = result["data_schema"]
    assert _suggested_values(schema) == {}
    selector = schema.schema["chat_model"]
    if models:
        missing = await send(test_reply=True)
        assert missing["errors"] == {"chat_model": "setup_model_id"}
        assert [request.method for request, _ in server.requests] == ["GET"]
        expected = models[:200] if len(models) > 200 else models[:2]
        assert selector.config["options"] == expected
    else:
        assert selector is str
    for invalid in (" ", "abc\n", "foo`bar", "a" * 257):
        failed = await send(chat_model=invalid, test_reply=True)
        assert failed["errors"] == {"chat_model": "setup_model_id"}
        assert not failed["data_schema"]({"chat_model": "valid"})["test_reply"]
    review = await send(chat_model="vendor/private:3", api_mode=RESPONSES)
    assert review["step_id"] == "setup_review"
    assert review["description_placeholders"]["model"] == "vendor/private:3"
    edited = await send(decision="edit")
    assert _suggested_values(edited["data_schema"]) == {
        "chat_model": "vendor/private:3",
        "api_mode": RESPONSES,
    }
    await send(chat_model="vendor/private:4")
    entry = await _save(hass, send)
    assert all(
        s.data["chat_model"] == "vendor/private:4" for s in entry.subentries.values()
    )
    assert "setup_check" not in entry.data
    assert [r.method for r, _ in server.requests] == ["GET", "GET"]


async def test_setup_endpoint_and_fresh_key_before_listing(hass, server):
    send, result = await _start(hass)
    example = {"example_url": "http://server.local:11434/v1"}
    assert result["description_placeholders"] == example
    for endpoint in (
        "server/v1",
        "https://api.openai.com/v1",
        "https://a.example:fail",
        "https://name:password@voice.invalid/v1",
        BASE + "#anything",
        BASE + "/responses",
        BASE + "/chat/completions/",
        BASE + "/models?private=1",
        "https://a.openai.azure.com/openai/v1/",
    ):
        result = await send(base_url=endpoint)
        assert result["errors"] == {"base_url": "setup_base_url"}, endpoint
        assert result["description_placeholders"] == example
    assert not server.requests
    result = await send(base_url=BASE + "?tenant=private-tenant")
    assert result["description_placeholders"] == {"origin": "https://voice.invalid"}
    assert "private-tenant" not in repr(result)
    server.list_status = 401
    result = await send(api_key="private-rejected")
    assert result["errors"] == {"base": "invalid_auth"}
    assert "private" not in repr(result)
    assert len(server.requests) == 1
    server.list_status = 404
    result = await send(api_key="fixture")
    assert result["errors"] == {"base": "setup_list_failed"}, result["errors"]
    assert result["step_id"] == "compatible_credentials"
    result = await send(api_key="fresh", list_models=False)
    assert result["step_id"] == "setup_model"
    assert len(server.requests) == 2
    await send(chat_model=MODEL)
    result = await send(decision="connection")
    assert result["step_id"] == "user" and "fresh" not in repr(result)
    await send(api_provider="compatible")
    await send(base_url="http://[::1]:11434/v1")
    await send(list_models=False, compatible_replies=False)
    await send(chat_model="elsewhere")
    entry = await _save(hass, send)
    assert len(server.requests) == 2
    assert entry.data["base_url"] == "http://[::1]:11434/v1"
    assert entry.data["api_key"] == "local-no-key"
    assert entry.data["compatible_replies"] is False
    assert entry.data["skip_authentication"] is True


async def test_environment_endpoint_requires_fresh_key(hass, server, monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", BASE + "/")
    send, _ = await _start(hass, "openai")
    result = await send(api_key="private-key-for-openai")
    assert result["step_id"] == "compatible_credentials"
    assert "private" not in repr(result) and not server.requests
    await send(api_key="gateway")
    assert server.requests[0][0].headers["authorization"] == "Bearer gateway"
    monkeypatch.setenv("OPENAI_BASE_URL", "https://different.invalid/v1")
    await send(chat_model=MODEL)
    entry = await _save(hass, send)
    assert entry.data["base_url"] == BASE + "/"
    assert all(r.url.host == "voice.invalid" for r, _ in server.requests)


@pytest.mark.parametrize("mode", [CHAT, RESPONSES])
async def test_azure_deployment_has_distinct_metadata_and_optional_check(
    hass, server, mode
):
    send, _ = await _start(hass, "azure")
    result = await send(
        api_key="azure-key",
        base_url="https://test.openai.azure.com/openai/v1/",
        skip_authentication=True,
    )
    assert result["step_id"] == "setup_model"
    result = await send(deployment="alias", azure_model=" ", test_reply=True)
    assert result["errors"] == {"azure_model": "setup_model_id"}
    assert not server.requests
    server.replies = [404, _reply(mode)]
    result = await send(
        deployment="unknown", azure_model="gpt-4o", api_mode=mode, test_reply=True
    )
    assert result["errors"] == {"base": "setup_reply_failed"}, result.get("errors")
    assert "private" not in repr(result)
    assert len(server.requests) == 1
    assert _suggested_values(result["data_schema"])["deployment"] == "unknown"
    result = await send(
        deployment="alias", azure_model="gpt-4o", api_mode=mode, test_reply=True
    )
    assert result["step_id"] == "setup_review_reply", result.get("errors")
    entry = await _save(hass, send)
    assert "compatible_replies" not in entry.data
    assert (
        provider_setup.setup_observation(entry.data, entry.data["setup_model"])
        == "a short reply"
    )
    assert [b["model"] for _, b in server.requests] == ["unknown", "alias"]
    assert all(
        b["stream"] is False and "stream_options" not in b for _, b in server.requests
    )
    assert all(
        s.data["chat_model"] == "alias" and s.data["azure_model"] == "gpt-4o"
        for s in entry.subentries.values()
    )


@pytest.mark.parametrize("mode", [CHAT, RESPONSES])
@pytest.mark.parametrize(
    "fault",
    [
        "prose",
        "no_id",
        "wrong_name",
        "duplicate",
        "extra",
        "invalid",
        "many",
        "empty",
        "wrong_reply",
        "rejected_result",
        "incomplete",
        "malformed",
        "slow",
        "forbidden",
        "failed",
        "wrong_role",
        "incomplete_item",
    ],
)
async def test_unverified_exchange_never_passes_or_dispatches(
    hass, server, mode, fault
):
    send, _ = await _local(hass, server, list_models=False)
    sample = deepcopy(SAMPLE)
    key = "setup_tool_failed"
    if fault == "wrong_name":
        sample["name"] = "execute_services"
    elif fault == "duplicate":
        sample["arguments"] = '{"sample":"other","sample":"lamp"}'
    elif fault == "extra":
        sample["arguments"] = '{"sample":"lamp","secret":"private"}'
    elif fault == "invalid":
        sample["arguments"] = "{"
    reply = _reply(mode, None, call=sample, identity="" if fault == "no_id" else ID)
    array = reply["choices"] if mode == CHAT else reply["output"]
    if fault == "prose":
        reply = _reply(mode, json.dumps(sample))
    elif fault == "many":
        array.append(deepcopy(array[0]))
    elif fault == "empty":
        array.clear()
    elif fault == "incomplete":
        reply["status"] = "in_progress"
        if mode == CHAT:
            array[0]["finish_reason"] = "length"
    elif fault == "wrong_role":
        if mode == CHAT:
            array[0]["message"]["role"] = "user"
        else:
            array[0]["type"] = "message"
    elif fault == "incomplete_item":
        if mode == CHAT:
            array[0]["message"]["tool_calls"] = []
        else:
            array[0]["status"] = "in_progress"
    elif fault == "malformed":
        # Return malformed provider data. SDK 2 and SDK 3 wrap exceptions
        # raised by the HTTP transport in different connection errors.
        reply = {"status": "completed", "output": [0], "choices": [None]}
    elif fault == "slow":
        reply = TimeoutError("private delay")
        key = "setup_timed_out"
    elif fault == "forbidden":
        reply = 403
        key = "provider_forbidden"
    elif fault == "failed":
        reply = {"error": {"code": "invalid_arguments", "message": "private failure"}}
    server.replies = [reply]
    if fault in ("wrong_reply", "rejected_result"):
        server.replies.append(
            400 if fault == "rejected_result" else _reply(mode, "green")
        )
        key = "setup_result_failed"
    count = len(server.replies)
    response = await send(chat_model=MODEL, api_mode=mode, test_tools=True)
    assert response["errors"] == {"base": key}, response.get("errors")
    assert "private" not in repr(response)
    assert not response["data_schema"]({"chat_model": MODEL})["test_tools"]
    assert len(server.requests) == count
    assert not hass.config_entries.async_entries(DOMAIN)
    if fault == "prose":
        # Explicitly continuing without a test is a separate, unverified action.
        result = await send(chat_model=MODEL, api_mode=mode)
        assert result["step_id"] == "setup_review"
        entry = await _save(hass, send)
        assert "setup_check" not in entry.data
        assert len(server.requests) == count


@pytest.mark.parametrize("stage", ["list", "reply", "tool", "catalogue", "review"])
async def test_closing_or_replacing_catalogue_retires_draft(
    hass, server, stage, monkeypatch
):
    from homeassistant.data_entry_flow import UnknownFlow

    send, result = await _start(hass)
    await send(base_url=BASE)
    if stage != "list":
        await send(list_models=False)
    if stage == "review":
        await send(chat_model=MODEL)
        monkeypatch.setattr(provider_setup, "catalog_generation", lambda: -1)
        result = await send(decision="save")
        assert result["reason"] == "provider_changed"
        assert not server.requests
    else:
        server.replies = [
            _reply() if stage == "reply" else _reply(CHAT, None, call=SAMPLE)
        ]
        server.hold = asyncio.Event()
        if stage == "list":
            coro = send(api_key="discarded")
        else:
            coro = send(chat_model=MODEL, test_reply=stage == "reply", test_tools=True)
        request = asyncio.create_task(coro)
        try:
            async with asyncio.timeout(10):
                await server.entered.wait()
            if stage == "catalogue":
                monkeypatch.setattr(provider_setup, "catalog_generation", lambda: -1)
            else:
                hass.config_entries.flow.async_abort(result["flow_id"])
        finally:
            server.hold.set()
        try:
            outcome = await request
        except UnknownFlow:
            assert stage != "catalogue"
        else:
            assert outcome["reason"] == "provider_changed"
        assert len(server.requests) == 1
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_setup_model_route_rejected_locally_before_billing(hass, server):
    send, _ = await _local(hass, server, list_models=False)
    failed = await send(
        chat_model="gpt-5.4-pro", api_mode=CHAT, test_reply=True, test_tools=True
    )
    assert failed["errors"] == {"base": "setup_unsupported"}
    assert not server.requests


@pytest.mark.parametrize("mode", [CHAT, RESPONSES])
async def test_text_must_be_a_completed_answer(hass, server, mode):
    send, _ = await _local(hass, server, list_models=False)
    refusal = _reply(mode)
    if mode == CHAT:
        refusal["choices"][0]["message"]["refusal"] = "declined"
    else:
        refusal["output"][0]["content"] = [{"type": "refusal", "refusal": "declined"}]
    server.replies = [_reply(mode, "wrong"), refusal, _reply(mode, None, call=SAMPLE)]
    for count in (1, 2, 3):
        failed = await send(
            chat_model=MODEL, api_mode=mode, test_reply=True, test_tools=True
        )
        assert failed["errors"] == {"base": "setup_reply_failed"}
        assert len(server.requests) == count


async def test_historical_observation_is_specific_never_authority(
    hass, server, monkeypatch
):
    send, _ = await _local(hass, server, api_key="fixture", list_models=False)
    server.replies = [_reply(CHAT, None, call=SAMPLE), _reply(CHAT, "blue")]
    review = await send(chat_model=MODEL, test_tools=True)
    assert review["step_id"] == "setup_review_tools"
    entry = await _save(hass, send)
    model = entry.data["setup_model"]
    assert (
        provider_setup.setup_observation(entry.data, model)
        == "a simulated tool exchange"
    )
    for changed in (
        {"chat_model": "elsewhere"},
        {"api_mode": RESPONSES},
        {"azure_model": "something"},
    ):
        assert (
            provider_setup.setup_observation(entry.data, {**model, **changed}) is None
        )
    with monkeypatch.context() as scoped:
        scoped.setattr(provider_setup, "active_catalog_version", lambda: -1)
        assert provider_setup.setup_observation(entry.data, model) is None
    assert "fixture" not in repr(entry.data["setup_check"])
    assert "sample_colour" not in repr(entry.data)
    await provider_credentials.async_replace_api_key(hass, entry, "fresh")
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert "setup_check" not in entry.data
    assert entry.data["setup_model"] == model
    assert provider_setup.setup_observation(entry.data, model) is None

    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert flow["step_id"] == "reconfigure"
    review = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            "base_url": "https://elsewhere.invalid/v1",
            "api_provider": "openai",
            "skip_authentication": True,
        },
    )
    fields = review["data_schema"]({"api_key": "other", "confirm_without_probe": True})
    assert fields["compatible_replies"] is True
    result = await hass.config_entries.flow.async_configure(flow["flow_id"], fields)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert result["reason"] == "provider_updated"
    assert "setup_model" not in entry.data
    assert entry.data["compatible_replies"] is True
    assert all(sub.data["chat_model"] == MODEL for sub in entry.subentries.values())
    with pytest.raises(HomeAssistantError, match="compatible replies"):
        provider_credentials.validate_provider_connection(
            {**entry.data, "compatible_replies": "true"}
        )


@pytest.mark.parametrize("content", ["missing", None, "", "I'll do that."])
@pytest.mark.parametrize("shorten", [False, True])
async def test_strict_chat_tool_result_uses_empty_content_for_compatible_profile(
    hass, server, content, shorten
):
    calls = await _prepare_service(hass)
    entry = _make_entry(
        include_ai_task=False,
        base_url=BASE,
        data={"compatible_replies": True},
        conversation_options={
            "api_mode": CHAT,
            "chat_model": "gpt-5.6",
            "shorten_tool_call_id": shorten,
            "functions": [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
        },
    )
    await _setup_entry(hass, entry)
    first = _reply(
        CHAT,
        content,
        call={"name": "execute_services", "arguments": json.dumps(_TOOL_ARGUMENTS)},
    )
    if content == "missing":
        del first["choices"][0]["message"]["content"]
    server.replies = [first, _reply(CHAT, "Done.")]
    result = await _say(hass, conversation.async_get_agent(hass, entry.entry_id))
    assert _speech(result) == "Done."
    assert len(calls) == 1 and len(server.requests) == 2
    assert all(
        not b.get("stream") and "stream_options" not in b for _, b in server.requests
    )
    assistant, tool = server.requests[-1][1]["messages"][-2:]
    assert assistant["role"] == "assistant" and tool["role"] == "tool"
    assert assistant["content"] == ("" if content == "missing" else content or "")
    assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"]
    assert (tool["tool_call_id"] != ID) is shorten


class _ExpireDuringTransport:
    """Trigger the real asyncio deadline only once the SDK reaches the wire."""

    def __init__(self, seconds, *, reply_late=False):
        self.seconds = seconds
        self.reply_late = reply_late

    def timeout(self, seconds):
        assert seconds == self.seconds
        self.deadline = asyncio.timeout(seconds)
        return self.deadline

    async def wait(self):
        self.deadline.reschedule(asyncio.get_running_loop().time())
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if not self.reply_late:
                raise


async def test_real_deadline_and_malformed_sdk_result_stop_before_tools(
    hass, server, monkeypatch
):
    send, _ = await _local(hass, server, list_models=False)
    server.hold = _ExpireDuringTransport(20)
    server.replies = [_reply()]
    with monkeypatch.context() as scoped:
        scoped.setattr(provider_setup, "asyncio", server.hold)
        timed = await send(chat_model=MODEL, test_reply=True, test_tools=True)
    assert timed["errors"] == {"base": "setup_timed_out"}
    assert len(server.requests) == 1
    server.hold = None
    server.replies = [{"object": "response", "status": "completed", "output": None}]
    malformed = await send(
        chat_model=MODEL, api_mode=RESPONSES, test_reply=True, test_tools=True
    )
    assert malformed["errors"] == {"base": "setup_reply_failed"}
    assert len(server.requests) == 2

    # A transport returning a response during cancellation cannot earn a
    # passing check or start the optional second charge.
    server.hold = _ExpireDuringTransport(20, reply_late=True)
    server.replies = [_reply()]
    monkeypatch.setattr(provider_setup, "asyncio", server.hold)
    timed = await send(chat_model=MODEL, test_reply=True, test_tools=True)
    assert timed["errors"] == {"base": "setup_timed_out"}
    assert len(server.requests) == 3


async def test_setup_handles_unexpected_sdk_exception_without_disclosure(hass, server):
    send, result = await _local(hass, server, list_models=False)
    with patch(
        "openai.AsyncOpenAI.with_options", side_effect=RuntimeError("private content")
    ):
        result = await send(chat_model=MODEL, test_reply=True)
    assert result["errors"] == {"base": "setup_reply_failed"}
    assert "private" not in repr(result)
    assert not server.requests


@pytest.mark.parametrize("route", ["local", "azure_v1", "azure_dated"])
async def test_guided_clients_exclude_ambient_credentials_across_lifecycle(
    hass, server, route, monkeypatch, caplog
):
    """Explicit user credentials win across two SDK generations and client copies."""
    import logging
    import os

    from custom_components.extended_openai_conversation_responses.restore_recovery import (
        _async_construct_provider_client,
    )

    for key in (
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_PROJECT_ID",
        "AZURE_OPENAI_API_KEY",
    ):
        monkeypatch.setenv(key, "fictional-ambient-" + key)
    custom = "\n".join(
        (
            "invalid-line",
            "X-Fiction: fictional-ambient-hint",
            "AuThOrIzAtIoN: Bearer fictional-ambient-auth",
            "Api-Key: fictional-ambient-azure",
        )
    )
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", custom)
    caplog.set_level(logging.DEBUG, logger="openai._base_client")
    if route == "local":
        send, result = await _local(hass, server, api_key="fictional-selected")
        values = {"chat_model": MODEL}
    else:
        send, _ = await _start(hass, "azure")
        endpoint = "https://azure.invalid"
        if route == "azure_v1":
            endpoint += "/openai/v1/"
        result = await send(
            api_key="fictional-selected", base_url=endpoint, api_version="2024-10-21"
        )
        values = {"deployment": MODEL}
    assert result["step_id"] == "setup_model", result.get("errors")
    server.replies = [_reply(), _reply(), _reply()]
    result = await send(**values, test_reply=True)
    assert result["step_id"] == "setup_review_reply", result.get("errors")
    entry = await _save(hass, send)
    assert entry.data["connection_headers_only"]
    await entry.runtime_data.chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "Reply OK."}]
    )
    first = len(server.requests)
    await provider_credentials.async_replace_api_key(hass, entry, "fictional-rotated")
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    restored = await _async_construct_provider_client(hass, dict(entry.data))
    await restored.with_options(max_retries=0).chat.completions.create(
        model=MODEL, messages=[{"role": "user", "content": "Reply OK."}]
    )
    assert first == 4 and len(server.requests) == 7
    for i, (req, _) in enumerate(server.requests):
        assert "fictional-ambient-" not in str(dict(req.headers))
        assert not {"openai-project", "openai-organization", "x-fiction"} & set(
            req.headers
        )
        expected = "fictional-selected" if i < first else "fictional-rotated"
        if route == "azure_dated":
            assert req.headers["api-key"] == expected
            assert len(req.headers.get_list("api-key")) == 1
        else:
            assert req.headers["authorization"] == "Bearer " + expected
            assert len(req.headers.get_list("authorization")) == 1
            assert "api-key" not in req.headers
    assert "fictional-selected" not in caplog.text
    assert "fictional-ambient-" not in caplog.text
    assert os.environ["OPENAI_CUSTOM_HEADERS"] == custom
    with pytest.raises(HomeAssistantError, match="connection headers"):
        provider_credentials.validate_provider_connection(
            {**entry.data, "connection_headers_only": "true"}
        )


async def test_azure_dated_environment_token_conflict_never_contacts_host(
    hass, server, monkeypatch
):
    monkeypatch.setenv("AZURE_OPENAI_AD_TOKEN", "fictional-never-send")
    send, _ = await _start(hass, "azure")
    values = {
        "api_key": "fictional-selected",
        "base_url": "https://azure.invalid",
        "api_version": "2024-10-21",
    }
    result = await send(**values)
    assert result["errors"] == {"base": "setup_azure_environment"}
    assert "fictional-never-send" not in repr(result)
    assert not server.requests
    result = await send(
        api_key="fictional-selected",
        base_url="https://azure.invalid/openai/v1/",
        skip_authentication=True,
    )
    assert result["step_id"] == "setup_model"
    await send(deployment=MODEL)
    entry = await _save(hass, send)
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    review = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {
            "api_provider": "azure",
            "base_url": values["base_url"],
            "api_version": values["api_version"],
        },
    )
    result = await hass.config_entries.flow.async_configure(
        review["flow_id"], {"api_key": "new-key", "confirm": True}
    )
    assert result["errors"] == {"base": "setup_azure_environment"}
    assert entry.data["api_key"] == "fictional-selected"
    assert not server.requests


async def test_duplicate_submit_does_not_buy_a_second_probe(hass, server):
    send, _ = await _local(hass, server, list_models=False)
    server.replies = [_reply()]
    server.hold = asyncio.Event()
    first = asyncio.create_task(send(chat_model=MODEL, test_reply=True))
    try:
        async with asyncio.timeout(10):
            await server.entered.wait()
            result = await send(chat_model=MODEL, test_reply=True)
            assert result["errors"] == {"base": "setup_pending"}
    finally:
        server.hold.set()
    review = await first
    assert review["step_id"] == "setup_review_reply"
    await _save(hass, send)
    assert len(server.requests) == 1


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        ("text/html", b"<html>private-login-page</html>"),
        ("application/json", b"null"),
        ("application/json", b'{"object":"other"}'),
        ("application/json", b'[{"id":"model"}]'),
        ("application/json", b'{"data":"invalid"}'),
        ("application/json", b'{"data":[{},{"id":""}]}'),
    ],
    ids=["login", "null", "other", "array", "wrong_type", "no_valid_ids"],
)
async def test_malformed_list_can_be_skipped_explicitly(
    hass, monkeypatch, caplog, content_type, body
):
    """A 200 login screen or unrelated payload cannot verify the user's key."""
    urls = []

    async def transport(request):
        urls.append(request.url.path)
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        send, _ = await _start(hass)
        await send(base_url=BASE)
        result = await send(api_key="private-retry-key")
        assert result["step_id"] == "compatible_credentials"
        assert result["errors"] == {"base": "setup_list_failed"}
        for marker in ("private-login-page", "private-retry-key"):
            assert marker not in repr(result) and marker not in caplog.text
        assert (await send(list_models=False))["step_id"] == "setup_model"
        await send(chat_model=MODEL)
        entry = await _save(hass, send)
        assert entry.data["api_key"] == "local-no-key"
        assert urls == ["/v1/models"]


@pytest.mark.parametrize("completion", ["deadline", "late_reply", "caller_cancelled"])
async def test_model_listing_bounds_elapsed_time_without_accepting_late_data(
    hass, monkeypatch, completion
):
    """An incomplete list cannot keep a flow open or populate the next choice."""
    entered = asyncio.Event()
    calls = []
    cancelled = asyncio.Event()
    gate = (
        asyncio.Event()
        if completion == "caller_cancelled"
        else _ExpireDuringTransport(10)
    )

    async def transport(request):
        calls.append(request.url.path)
        entered.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.set()
            if completion != "late_reply":
                raise
            return httpx.Response(200, json={"data": [{"id": "too-late"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        send, _ = await _start(hass)
        await send(base_url=BASE)
        assert helpers._MODEL_LIST_TIMEOUT == 10
        if completion != "caller_cancelled":
            monkeypatch.setattr(helpers, "asyncio", gate)
        async with asyncio.timeout(5):
            work = asyncio.create_task(send(api_key="fixture"))
            await entered.wait()
            if completion == "caller_cancelled":
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await work
            else:
                result = await work
                assert result["step_id"] == "compatible_credentials"
                assert result["errors"] == {"base": "setup_list_failed"}
                assert "too-late" not in repr(result)
                retry = await send(list_models=False)
                assert retry["step_id"] == "setup_model"
                assert _suggested_values(retry["data_schema"]) == {}
        assert cancelled.is_set()
        assert calls == ["/v1/models"]
        assert not hass.config_entries.async_entries(DOMAIN)
