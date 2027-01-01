"""Conversation correlation through HA admission and the real SDK transport."""

import asyncio
from copy import deepcopy
from io import BytesIO
import json
import logging
import re

import httpx
from PIL import Image
import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_header as correlation,
    custom_headers,
    debug,
    helpers,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CONVERSATION_HEADER,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from homeassistant.components import camera, conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.setup import async_setup_component
from tests_real_ha.provider_wire_helpers import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _response_object,
    _response_text_item,
    _responses_sse_text,
    _responses_sse_tool_call,
)
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_input_history import _owned_chat_session
from tests_real_ha.test_provider_wire_e2e import (
    _prepare_service,
    _replay_turn,
    _say,
    _speech,
)
from tests_real_ha.test_user_permission_acceptance import _say_as_user

ORIGIN = "https://gateway.invalid"
URL = ORIGIN + "/v1"
NAME = "x-litellm-session-id"


async def _agent(
    hass,
    monkeypatch,
    mode,
    respond,
    *,
    enabled=True,
    static=False,
    task=False,
    url=URL,
    **options,
):
    data = {}
    if enabled:
        data[CONF_CONVERSATION_HEADER] = {
            "name": NAME,
            "endpoint": correlation.endpoint_id({"base_url": url}),
        }
    if static:
        data[custom_headers.FIELD] = {
            "origin": ORIGIN,
            "headers": {"X-Static": "fixed"},
            "override": False,
        }
    shared = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(
        custom_headers, "create_async_httpx_client", lambda hass: shared
    )
    monkeypatch.setattr(helpers, "get_async_client", lambda hass: shared)
    entry = _make_entry(
        include_ai_task=task,
        base_url=url,
        data=data,
        conversation_options={
            "api_mode": mode,
            "chat_model": "gpt-5.6",
            "functions": [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
            **options,
        },
    )
    await _setup_entry(hass, entry)
    return conversation.async_get_agent(hass, entry.entry_id)


def _stream(body):
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=body
    )


@pytest.mark.parametrize("mode", ["chat_completions", "responses"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_wire_tool_rounds_and_followups(hass, monkeypatch, caplog, mode, enabled):
    text, tool = (
        (_responses_sse_text, _responses_sse_tool_call)
        if mode == "responses"
        else (_chat_sse_text, _chat_sse_tool_call)
    )
    requests = []
    replies = iter([tool(), text("Done."), text("Yes."), text("New conversation.")])

    def respond(request):
        assert request.headers["x-static"] == "fixed"
        tag = request.headers.get(NAME)
        requests.append((tag, request))
        assert not any(
            key in request.content
            for key in (NAME.encode(), b"eoai-", b"extra_headers")
        )
        return _stream(next(replies))

    agent = await _agent(hass, monkeypatch, mode, respond, enabled=enabled, static=True)
    manager = debug.get_debug_manager(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    manager.configure(enabled=True)
    calls = await _prepare_service(hass)
    first = await _say(hass, agent)
    assert _speech(first) == "Done."
    assert len(calls) == 1
    assert (
        _speech(await _replay_turn(hass, agent, first.conversation_id, "Finished?"))
        == "Yes."
    )
    assert (
        _speech(await _replay_turn(hass, agent, None, "A fresh turn"))
        == "New conversation."
    )
    tags = [tag for tag, _ in requests]
    assert len(tags) == 4
    assert all(NAME not in request.headers for _, request in requests)
    if not enabled:
        assert tags == [None] * 4
        return
    assert tags[0] == tags[1] == tags[2] != tags[3]
    traces = [manager.get(item["debug_id"]) for item in manager.summaries()]
    assert traces
    for tag in tags:
        assert re.fullmatch(r"eoai-[0-9a-f]{32}", tag)
        assert tag not in caplog.text and tag not in json.dumps(traces)


@pytest.mark.parametrize("mode", ["chat_completions", "responses"])
async def test_wire_simultaneous_conversations(hass, monkeypatch, mode):
    seen = []
    text = _responses_sse_text if mode == "responses" else _chat_sse_text

    async def respond(request):
        tag = request.headers[NAME]
        seen.append(tag)
        await asyncio.sleep(0)
        assert tag == request.headers[NAME]
        return _stream(text("Okay."))

    agent = await _agent(hass, monkeypatch, mode, respond)
    results = await asyncio.gather(
        *(_replay_turn(hass, agent, f"küche-{index}", "Hello") for index in range(6))
    )
    assert [_speech(result) for result in results] == ["Okay."] * 6
    assert len(set(seen)) == 6
    assert all(re.fullmatch(r"eoai-[0-9a-f]{32}", tag) for tag in seen)


@pytest.mark.parametrize("mode", ["chat_completions", "responses"])
async def test_wire_summary_and_main_share_id(hass, monkeypatch, mode):
    seen = []

    def respond(request):
        seen.append(request.headers[NAME])
        if len(seen) == 1:
            if mode == "responses":
                return httpx.Response(
                    200,
                    json=_response_object(
                        "summary", [_response_text_item("Compact history")]
                    ),
                )
            return httpx.Response(
                200,
                json={
                    "id": "summary",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "gpt-5.6",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": "Compact history",
                            },
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        assert b"Compact history" in request.content
        return _stream(
            (_responses_sse_text if mode == "responses" else _chat_sse_text)("Answer")
        )

    agent = await _agent(
        hass,
        monkeypatch,
        mode,
        respond,
        prompt="System",
        context_threshold=3000,
        context_truncate_strategy="summarize",
        memory_mode="off",
        temporary_memory="off",
    )
    with _owned_chat_session(hass, agent) as session:
        cid = session.conversation_id
        with conversation.async_get_chat_log(hass, session) as log:
            log.content.extend(
                [
                    conversation.UserContent(content="Previous " + "x" * 20000),
                    conversation.AssistantContent(
                        agent_id=agent.entity_id, content="Old answer"
                    ),
                ]
            )
    assert _speech(await _replay_turn(hass, agent, cid, "Question")) == "Answer"
    assert len(seen) == 2 and seen[0] == seen[1]


async def test_camera_followup_uses_same_tag_on_sdk_copy(
    hass, monkeypatch, hass_admin_user
):
    from custom_components.extended_openai_conversation_responses.camera_inspection import (
        CAMERA_TOOL,
    )

    image = BytesIO()
    Image.new("RGB", (64, 64), "green").save(image, "JPEG")

    class Still(camera.Camera):
        _attr_should_poll = False
        _attr_name = "Test still"
        _attr_unique_id = "conversation-header-test"

        async def async_camera_image(self, width=None, height=None):
            return image.getvalue()

    seen = []

    def respond(request):
        seen.append(request.headers[NAME])
        if len(seen) == 1:
            return _stream(
                _responses_sse_tool_call(
                    name=CAMERA_TOOL, tool_arguments={"entity_id": still.entity_id}
                )
            )
        assert b"input_image" in request.content
        return _stream(_responses_sse_text("A green frame."))

    agent = await _agent(
        hass,
        monkeypatch,
        "responses",
        respond,
        chat_model="gpt-6.1-terra",
        camera_inspection=True,
        url=None,
    )
    assert await async_setup_component(hass, "camera", {})
    still = Still()
    await hass.data[camera.DATA_COMPONENT].async_add_entities([still])
    await hass.async_block_till_done()
    async_expose_entity(hass, "conversation", still.entity_id, True)
    assert (
        _speech(await _say_as_user(hass, agent, hass_admin_user, "What is visible?"))
        == "A green frame."
    )
    assert len(seen) == 2 and seen[0] == seen[1]


async def test_admin_header_draft_collision_probe_and_move(
    hass, monkeypatch, hass_admin_user
):
    from homeassistant.components.http.const import KEY_HASS_USER
    from homeassistant.helpers.http import current_request

    probes = []

    def respond(request):
        probes.append(request.headers.get(NAME))
        return httpx.Response(200, json={"object": "list", "data": []})

    entry = _make_entry(base_url=URL)
    await _setup_entry(hass, entry)
    options = hass.config_entries.options

    async def submit(action=None, **data):
        return await options.async_configure(
            flow_id, {"next_step_id": action} if action else data
        )

    with current_request.set({KEY_HASS_USER: hass_admin_user}):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
            monkeypatch.setattr(helpers, "get_async_client", lambda hass: shared)
            monkeypatch.setattr(
                custom_headers, "create_async_httpx_client", lambda hass: shared
            )
            flow_id = (await options.async_init(entry.entry_id))["flow_id"]
            await submit("custom_headers")
            await submit("header_add")
            await submit(name=NAME.upper(), value="static")
            await submit("conversation_header")
            retry = await submit(enabled=True, name=NAME)
            assert retry["errors"]["base"] == "conversation_header_duplicate"
            defaults = {str(k): k.default() for k in retry["data_schema"].schema}
            assert defaults == {"enabled": True, "name": NAME}
            await submit(enabled=False)
            await submit("header_discard")
            assert (await submit(confirm=True))["reason"] == "header_discarded"
            flow_id = (await options.async_init(entry.entry_id))["flow_id"]
            await submit("custom_headers")
            await submit("conversation_header")
            assert (await submit(enabled=True, name="Authorization"))["errors"][
                "base"
            ] == "conversation_header_name"
            await submit(enabled=True, name=NAME)
            await submit("header_add")
            assert (await submit(name=NAME.upper(), value="static"))["errors"][
                "base"
            ] == "conversation_header_duplicate"
            await submit()
            await submit("header_test")
            await submit(confirm=True)
            assert probes == [None]
            assert CONF_CONVERSATION_HEADER not in entry.data
            await submit("header_save")
            assert (await submit(confirm=True))["reason"] == "header_saved"
            await hass.async_block_till_done(wait_background_tasks=True)
            assert correlation.configured_name(entry.data) == NAME
            assert custom_headers.FIELD not in entry.data
            change = await entry.start_reconfigure_flow(hass)
            configure = hass.config_entries.flow.async_configure
            review = await configure(
                change["flow_id"],
                {"api_provider": "openai", "base_url": ORIGIN + "/new/v1"},
            )
            assert review["step_id"] == "reconfigure_confirm"
            done = await configure(
                review["flow_id"], {"api_key": "replacement", "confirm": True}
            )
            assert done["reason"] == "provider_updated"
            await hass.async_block_till_done(wait_background_tasks=True)
            assert CONF_CONVERSATION_HEADER not in entry.data
            assert not any(probes)


async def test_gateway_error_echo_is_redacted(hass, monkeypatch, caplog):
    tags = []
    caplog.set_level(logging.DEBUG)

    def respond(request):
        tag = request.headers[NAME]
        tags.append(tag)
        if len(tags) == 1:
            return httpx.Response(
                400,
                headers={"X-Request-ID": "req-" + tag},
                json={"error": {"message": "invalid header " + tag, "code": tag}},
            )
        # An unrecognised tool name is provider data, even when it looks valid.
        return _stream(_responses_sse_tool_call(name=tag))

    agent = await _agent(hass, monkeypatch, "responses", respond)
    manager = debug.get_debug_manager(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    manager.configure(enabled=True)
    for _ in range(2):
        result = await _say(hass, agent)
        assert result.response.error_code
        assert tags[-1] not in str(result.response.as_dict())
    traces = [manager.get(item["debug_id"]) for item in manager.summaries()]
    assert len(traces) == len(tags) == 2
    for tag in tags:
        assert tag not in json.dumps(traces)
        assert tag not in caplog.text



async def test_shared_provider_omits_tag_for_ai_task(hass, monkeypatch):
    from homeassistant.components import ai_task
    from homeassistant.helpers import entity_registry as er

    tags = []

    def respond(request):
        tags.append(request.headers.get(NAME))
        reply = (
            _responses_sse_text
            if request.url.path.endswith("/responses")
            else _chat_sse_text
        )
        return _stream(reply("Ready."))

    agent = await _agent(hass, monkeypatch, "responses", respond, task=True)
    assert _speech(await _say(hass, agent)) == "Ready."
    rows = er.async_entries_for_config_entry(er.async_get(hass), agent.entry.entry_id)
    entity_id = next(row.entity_id for row in rows if row.domain == "ai_task")
    result = await ai_task.async_generate_data(
        hass, task_name="Standalone task", entity_id=entity_id, instructions="Say ready"
    )
    assert result.data == "Ready."
    assert len(tags) == 2 and tags[0] and tags[1] is None


@pytest.mark.parametrize("action", ["disable", "move"])
async def test_retire_conversation_approval(hass, monkeypatch, hass_admin_user, action):
    from homeassistant.components.http.const import KEY_HASS_USER
    from homeassistant.helpers.http import current_request

    def respond(request):
        assert NAME not in request.headers
        return httpx.Response(200, json={"object": "list", "data": []})

    agent = await _agent(hass, monkeypatch, "responses", respond)
    entry = agent.entry
    assert correlation.configured_name(entry.data) == NAME
    if action == "disable":
        with current_request.set({KEY_HASS_USER: hass_admin_user}):
            options = hass.config_entries.options
            flow = (await options.async_init(entry.entry_id))["flow_id"]
            for data in [
                {"next_step_id": "custom_headers"},
                {"next_step_id": "conversation_header"},
                {"enabled": False},
                {"next_step_id": "header_save"},
                {"confirm": True},
            ]:
                result = await options.async_configure(flow, data)
            assert result["reason"] == "header_saved"
            await hass.async_block_till_done(wait_background_tasks=True)
    else:
        for url in (ORIGIN + "/different/v1", URL):
            await hass.services.async_call(
                entry.domain,
                "change_config",
                {"config_entry": entry.entry_id, "base_url": url},
                blocking=True,
            )
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.data["base_url"] == url
            assert CONF_CONVERSATION_HEADER not in entry.data
    assert CONF_CONVERSATION_HEADER not in entry.data
