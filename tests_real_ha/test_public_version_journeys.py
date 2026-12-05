"""Compact public EOAI journeys shared by supported Home Assistant versions."""

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_MODE,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_MEMORY_MODE,
    CONF_REASONING_EFFORT,
    CONF_SKIP_AUTHENTICATION,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
    MEMORY_MODE_MANUAL,
)
from custom_components.extended_openai_conversation_responses.memory import (
    async_get_memory,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    DEFAULT_MATCHING,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_backup_transfer_protocol import (
    _download_archive,
    _transfer_call,
    _upload_archive,
    _user_token,
)
from tests_real_ha.test_management_backend_acceptance import (
    _admin_client,
    _fresh_reload,
    _management_call,
)
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _speech,
)


async def _say(hass: HomeAssistant, entry, text: str, *, user_id=None):
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=None,
        context=Context(user_id=user_id),
        language="en",
        agent_id=entry.entry_id,
    )


def _agent(hass: HomeAssistant, entry):
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    return agent


async def test_config_flow_basic_assist_and_healthy_reload(hass, monkeypatch):
    """A public config flow creates an agent that serves Assist across reload."""
    with patch(
        "custom_components.extended_openai_conversation_responses.config_flow.get_authenticated_client",
        new_callable=AsyncMock,
    ):
        started = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert started["type"] is FlowResultType.FORM
        created = await hass.config_entries.flow.async_configure(
            started["flow_id"],
            {CONF_API_KEY: "sk-public-version-journey", CONF_SKIP_AUTHENTICATION: True},
        )
    assert created["type"] is FlowResultType.CREATE_ENTRY
    entry = created["result"]
    # A successful HA config flow schedules entry setup itself.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    subentry = next(
        item
        for item in entry.subentries.values()
        if item.subentry_type == "conversation"
    )
    hass.config_entries.async_update_subentry(
        entry,
        subentry,
        data={
            **subentry.data,
            CONF_API_MODE: "chat_completions",
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "none",
        },
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    wire = _install_wire(monkeypatch, _agent(hass, entry), [_chat_sse_text("Ready")])
    assert _speech(await _say(hass, entry, "Hello")) == "Ready"
    assert len(wire.requests) == 1
    assert wire.requests[0]["path"] == "/v1/chat/completions"

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    again = _install_wire(
        monkeypatch, _agent(hass, entry), [_chat_sse_text("Ready again")]
    )
    assert _speech(await _say(hass, entry, "Hello again")) == "Ready again"
    assert len(again.requests) == 1


async def test_function_tool_side_effect_and_provider_continuation(hass, monkeypatch):
    """The SDK tool call reaches one HA service and gets a continuation."""
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    entry = _make_entry(
        "Public Function Journey",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: "chat_completions",
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "none",
            CONF_FUNCTION_TOOLS: [tool],
        },
    )
    await _setup_entry(hass, entry)
    calls = []

    async def turn_off(call):
        calls.append(call)

    entity_id = "light.public_version_journey"
    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set(entity_id, "on")
    async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    wire = _install_wire(
        monkeypatch,
        _agent(hass, entry),
        [
            _chat_sse_tool_call(
                arguments={
                    "list": [
                        {
                            "domain": "light",
                            "service": "turn_off",
                            "service_data": {"entity_id": [entity_id]},
                        }
                    ]
                }
            ),
            _chat_sse_text("Light handled"),
        ],
    )
    assert _speech(await _say(hass, entry, "Turn off the light")) == "Light handled"
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [entity_id]
    assert len(wire.requests) == 2
    assert all(item["path"] == "/v1/chat/completions" for item in wire.requests)


async def test_management_save_durable_rule_and_conversation_after_reload(
    hass, hass_ws_client, monkeypatch
):
    """Management updates and a durable local rule remain usable after reload."""
    entry = _make_entry(
        "Public Management Journey",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: "chat_completions",
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "none",
        },
    )
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    before = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    saved = await _management_call(
        client,
        entry=entry,
        section="configuration",
        action="update",
        revision=before["revision"],
        config={CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 47},
    )
    assert saved["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 47
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    await _management_call(
        client,
        entry=entry,
        section="request_rules",
        action="create",
        rule={
            "name": "Public durable rule",
            "enabled": True,
            "phrases": ["public local action"],
            "match_type": "equals",
            "action_type": "local_action",
            "action": {
                "actions": [
                    {"action": "rule_probe.record", "data": {"message": "persisted"}}
                ],
                "success_response": "Rule retained",
                "failure_response": "Rule failed",
            },
            "matching_behavior": "defaults",
            "matching": dict(DEFAULT_MATCHING),
            "order": 0,
        },
    )
    await _fresh_reload(hass, entry)
    effective = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    assert effective["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 47
    guard = _install_wire(monkeypatch, _agent(hass, entry), [])
    assert _speech(await _say(hass, entry, "public local action")) == "Rule retained"
    assert calls == ["persisted"]
    assert guard.requests == []
    wire = _install_wire(
        monkeypatch, _agent(hass, entry), [_chat_sse_text("Still conversing")]
    )
    assert _speech(await _say(hass, entry, "Normal Assist")) == "Still conversing"
    assert len(wire.requests) == 1


async def test_backup_restore_privacy_boundary_and_assist(
    hass, hass_ws_client, monkeypatch
):
    """An admin restores durable state; a regular user cannot export it."""
    entry = _make_entry(
        "Public Backup Journey",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: "chat_completions",
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "none",
            CONF_MEMORY_MODE: MEMORY_MODE_MANUAL,
        },
    )
    await _setup_entry(hass, entry)
    subentry = next(
        item
        for item in entry.subentries.values()
        if item.subentry_type == "conversation"
    )
    admin = await _admin_client(hass, hass_ws_client, user_id="version-admin")
    normal = MockUser(id="version-regular", name="Version Regular")
    normal_client = await hass_ws_client(hass, await _user_token(hass, normal))
    denied = await _transfer_call(
        normal_client, entry=entry, action="export_start", data={"mode": "full"}
    )
    assert denied["success"] is False
    assert denied["error"]["code"] == "unauthorized"

    memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    owner = "user:version-admin"
    created = await memory.async_add(
        owner, "Original durable marker", "test", "explicit"
    )
    original_id = created["memory"]["memory_id"]
    archive, metadata = await _download_archive(admin, entry=entry, mode="full")
    assert await memory.async_delete(owner, [original_id]) == 1
    await memory.async_add(owner, "Mutated marker", "test", "explicit")
    session = await _upload_archive(
        admin, entry=entry, archive=archive, filename=metadata["filename"]
    )
    inspected = await _transfer_call(
        admin, entry=entry, action="import_inspect", data={"session_id": session}
    )
    assert inspected["success"] and inspected["result"]["valid"]
    restored = await _transfer_call(
        admin,
        entry=entry,
        action="import_restore",
        data={
            "session_id": session,
            "preview_token": inspected["result"]["preview_token"],
        },
    )
    assert restored["success"] and restored["result"]["status"] == "restored"
    # Updating the restored subentry schedules HA's config-entry reload.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    current = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    assert [
        (item.memory_id, item.content) for item in await current.async_list(owner)
    ] == [(original_id, "Original durable marker")]
    wire = _install_wire(
        monkeypatch, _agent(hass, entry), [_chat_sse_text("Restored and ready")]
    )
    assert _speech(await _say(hass, entry, "Are you ready?")) == "Restored and ready"
    assert len(wire.requests) == 1


async def test_public_script_function_cleanup_abort_and_repeat(hass, monkeypatch):
    """The generic adapter runs, rejects a real abort, cleans up and runs again."""
    import json

    tool = {
        "spec": {
            "name": "script_contract",
            "description": "Run a harmless script",
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "abort": {"type": "boolean"},
                },
                "required": ["label", "abort"],
            },
        },
        "function": {
            "type": "script",
            "sequence": [
                {
                    "action": "script_probe.record",
                    "data": {"marker": "{{ label }} before"},
                },
                {
                    "if": "{{ abort }}",
                    "then": [
                        {
                            "wait_template": "{{ false }}",
                            "timeout": {"milliseconds": 10},
                            "continue_on_timeout": False,
                        },
                    ],
                },
                {
                    "action": "script_probe.record",
                    "data": {"marker": "{{ label }} after"},
                },
                {"variables": {"_function_result": 0}},
            ],
        },
    }
    entry = _make_entry(
        "Script compatibility",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: "chat_completions",
            CONF_FUNCTION_TOOLS: [tool],
        },
    )
    effects = []

    async def record(call):
        effects.append(call.data["marker"])

    hass.services.async_register("script_probe", "record", record)
    assistant = next(iter(entry.subentries.values()))
    assert "chat_model" not in assistant.data
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent.subentry.data["chat_model"] == "gpt-5.2"
    assert agent.subentry.data[CONF_API_MODE] == "chat_completions"
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                "first", "script_contract", {"label": "first", "abort": False}
            ),
            _chat_sse_text("First done"),
            _chat_sse_tool_call(
                "aborted", "script_contract", {"label": "aborted", "abort": True}
            ),
            _chat_sse_text("Stopped"),
            _chat_sse_tool_call(
                "healthy", "script_contract", {"label": "healthy", "abort": False}
            ),
            _chat_sse_text("Healthy done"),
        ],
    )
    assert _speech(await _say(hass, entry, "first")) == "First done"
    assert _speech(await _say(hass, entry, "abort")) == "Stopped"
    assert _speech(await _say(hass, entry, "healthy")) == "Healthy done"
    assert len(wire.requests) == 6
    assert all(
        request["path"] == "/v1/chat/completions"
        and request["body"]["model"] == "gpt-5.2"
        for request in wire.requests
    )

    def outcome(index, call_id):
        message = next(
            m
            for m in wire.requests[index]["body"]["messages"]
            if m.get("tool_call_id") == call_id
        )
        return json.loads(message["content"])["result"]

    assert outcome(1, "first") == 0
    failure = outcome(3, "aborted")
    assert failure["status"] == "error"
    assert failure["error"] == (
        "Function execution failed. Check the tool configuration and permissions."
    )
    assert outcome(5, "healthy") == 0
    assert effects == [
        "first before",
        "first after",
        "aborted before",
        "healthy before",
        "healthy after",
    ]


@pytest.mark.parametrize(
    "failure_type", [RuntimeError, asyncio.CancelledError], ids=["error", "cancel"]
)
@pytest.mark.parametrize("stage", ["admission", "processing"])
@pytest.mark.parametrize("reused", [False, True], ids=["new", "reused"])
async def test_failed_owned_session_remains_expirable(
    hass, monkeypatch, failure_type, stage, reused
):
    """Every supported native helper must finish a failed owned session's lifetime."""
    from custom_components.extended_openai_conversation_responses import (
        conversation as agent_module,
        conversation_id_ownership as ownership,
    )
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
    from homeassistant.helpers.chat_session import (
        DATA_CHAT_SESSION,
        DATA_CHAT_SESSION_CLEANUP,
        current_session,
    )
    from homeassistant.util import dt as dt_util

    entry = _make_entry(
        "Failed native session", include_ai_task=False, local_intents=True
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    conversation_id = None
    retained = None
    if reused:
        first = await _say(hass, entry, "what time is it")
        assert first.response.error_code is None
        conversation_id = first.conversation_id
        retained = list(hass.data[DATA_CHAT_LOGS][conversation_id].content)
    error = failure_type("failed owned turn")
    if stage == "admission":

        @contextmanager
        def reject(*args, **kwargs):
            raise error
            yield  # pragma: no cover

        monkeypatch.setattr(agent_module, "async_get_chat_log", reject)
    else:
        monkeypatch.setattr(
            agent, "_async_begin_archive_session", AsyncMock(side_effect=error)
        )
    request = conversation.ConversationInput(
        text="what time is it",
        context=Context(),
        conversation_id=conversation_id,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=agent.entity_id,
    )
    with pytest.raises(failure_type) as caught:
        await agent.async_process(request)
    assert caught.value is error
    registrations = hass.data[ownership._CLEANUP_REGISTRATIONS]
    assert len(registrations) == 1
    actual_id, registration = next(iter(registrations.items()))
    assert hass.data[DATA_CHAT_SESSION][actual_id] is registration.session
    assert current_session.get() is None
    assert hass.data[ownership._CONVERSATION_ID_OWNERS][actual_id] == registration.owner
    if reused:
        assert actual_id == conversation_id
        assert hass.data[DATA_CHAT_LOGS][actual_id].content[: len(retained)] == retained
    for session in hass.data[DATA_CHAT_SESSION].values():
        session.last_updated = dt_util.utcnow() - timedelta(minutes=10)
    cleanup = hass.data[DATA_CHAT_SESSION_CLEANUP]
    if cleanup.unsub:
        cleanup.unsub()
    cleanup._cleanup(dt_util.utcnow())
    assert not hass.data[DATA_CHAT_SESSION]
    assert not hass.data.get(DATA_CHAT_LOGS)
    assert not registrations
    assert not hass.data[ownership._CONVERSATION_ID_OWNERS]
