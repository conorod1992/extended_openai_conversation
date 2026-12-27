"""Read-only turns in real Home Assistant with real SDK serialization."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import (
    backup,
    conversation as runtime,
    delayed_tools,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.built_in_functions import (
    BUILT_IN_FUNCTION_PRESETS,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    new_reference_tool,
)
from custom_components.extended_openai_conversation_responses.legacy_agent_alias import (
    register_legacy_agent,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    conflicting_assist_pipelines,
)
from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
    update_live_subentry,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
)
from custom_components.extended_openai_conversation_responses.read_only import (
    READ_ONLY_DENIAL,
    read_only_enabled,
    read_only_tool,
)
from custom_components.extended_openai_conversation_responses.simple_request_rules import (
    async_create_simple_request_rule,
)
from homeassistant.components import conversation
from homeassistant.components.assist_pipeline import (
    async_get_pipeline,
    async_update_pipeline,
)
from homeassistant.components.assist_pipeline.pipeline import KEY_ASSIST_PIPELINE
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from tests_real_ha.entity_service_probe import register_entity_service_probe
from tests_real_ha.test_acceptance_lifecycle import _registry_entries
from tests_real_ha.test_delayed_tool_due_reauthorization import (
    _ENTITY_ID as DELAYED_LIGHT,
    _execute_now,
    _schedule_delayed_call,
)
from tests_real_ha.test_live_config_mutation_semantics import (
    _GatedFirstReplyWire,
    _group,
    _rule,
    _tool,
)
from tests_real_ha.test_populated_feature_assist_journey import _OWNER, _assist_intent
from tests_real_ha.test_provider_wire_e2e import (
    _ENTITY_ID,
    _agent,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _prepare_service,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
)

MODES = ["chat_completions", "responses"]


def _lookup():
    tool = deepcopy(
        next(
            p["tool"]
            for p in BUILT_IN_FUNCTION_PRESETS
            if p["implementation"] == "get_user_from_user_id"
        )
    )
    tool["spec"]["name"] = "signed_in_name"
    return tool


def _remote():
    return new_reference_tool(
        {
            "type": "ha_llm",
            "source_type": "api",
            "source_id": "remote.server",
            "api_id": "external",
            "tool_name": "look_up_and_act",
        },
        set(),
    )


def _offered(tools):
    return {t.get("function", t).get("name", t["type"]) for t in tools}


async def _say(agent, text, user):
    return await conversation.async_converse(
        hass=agent.hass,
        text=text,
        context=Context(user_id=user.id),
        conversation_id=None,
        language="en",
        agent_id=agent.entity_id,
    )


async def _manage(agent, user, action, *, section="configuration", **kwargs):
    return await async_management_command(
        agent.hass,
        user.id,
        True,
        {
            "section": section,
            "action": action,
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            **kwargs,
        },
    )


async def _toggle(agent, user, enabled):
    revision = (await _manage(agent, user, "get"))["revision"]
    return await _manage(
        agent, user, "save", config={"read_only": enabled}, revision=revision
    )


async def _reloaded(hass, entry_id, *, entity_id=None):
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    return conversation.async_get_agent(hass, entity_id or entry_id)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("utterance", "answer"),
    [
        ("Which downstairs lights are on?", "The hall light is on."),
        ("Don't switch the hall light on", "I won't change it."),
        ("Would switching it off save power?", "It could."),
        ("Turn it off", "I can only answer questions."),
    ],
)
async def test_same_exposure_questions_and_commands_never_control(
    hass,
    hass_admin_user,
    monkeypatch,
    mode,
    utterance,
    answer,
):
    agent = await _agent(
        hass,
        mode,
        read_only=True,
        local_intents_enabled=True,
        exposed_entities_enabled=True,
        local_intent_delayed_commands_to_ai=True,
        camera_inspection=True,
        shortcut_creation="anyone",
        web_search=mode == "responses",
        functions=[
            deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0]),
            _lookup(),
            _remote(),
            _tool("get_history", "Custom template, not a trusted native read."),
        ],
    )
    calls = await _prepare_service(hass)
    hass.states.async_set(_ENTITY_ID, "on", {"friendly_name": "Hall Light"})
    local = AsyncMock(side_effect=AssertionError("Local intent would be unsafe"))
    discover = AsyncMock(side_effect=AssertionError("External source contacted"))
    monkeypatch.setattr(runtime, "async_try_handle_local_intent", local)
    monkeypatch.setattr(runtime, "async_discover", discover)
    reply = _chat_sse_text if mode == "chat_completions" else _responses_sse_text
    wire = _install_wire(monkeypatch, agent, [reply(answer)])
    result = await _say(agent, utterance, hass_admin_user)
    assert _speech(result) == answer
    assert len(wire.requests) == 1
    request = wire.requests[0]["body"]
    body = json.dumps(request)
    assert "Hall Light,on" in body
    assert "This assistant is read-only" in body
    assert "Send delayed actions to Function Tools is enabled" not in body
    names = _offered(request["tools"])
    assert "signed_in_name" in names
    assert names <= {
        "signed_in_name",
        "memory_search",
        "memory_list",
        "conversation_search",
        "conversation_get",
        "temporary_memory_search",
        "list_scheduled_actions",
    }
    assert calls == [] and hass.states.get(_ENTITY_ID).state == "on"
    local.assert_not_awaited()
    discover.assert_not_awaited()


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("request_name", ["signed_in_name", "execute_services"])
async def test_provider_can_do_native_lookup_but_not_invent_an_action(
    hass,
    monkeypatch,
    hass_admin_user,
    mode,
    request_name,
):
    agent = await _agent(
        hass,
        mode,
        read_only=True,
        functions=[deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0]), _lookup()],
    )
    calls = await _prepare_service(hass)
    call, text = (
        (_chat_sse_tool_call, _chat_sse_text)
        if mode == "chat_completions"
        else (_responses_sse_tool_call, _responses_sse_text)
    )
    permitted = request_name == "signed_in_name"
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call("probe", request_name, {} if permitted else None),
            text("Lookup complete" if permitted else "I can't control this light."),
        ],
    )
    result = await _say(agent, "Check the light", hass_admin_user)
    assert (request_name in _offered(wire.requests[0]["body"]["tools"])) is permitted
    if permitted:
        assert _speech(result) == "Lookup complete"
        assert hass_admin_user.name in json.dumps(wire.requests[1]["body"])
    else:
        assert (
            result.response.error_code
            or _speech(result) == "I can't control this light."
        )
    assert calls == [] and hass.states.get(_ENTITY_ID).state == "on"
    assert not delayed_tools.delayed_tool_manager(hass)._records


@pytest.mark.parametrize("mode", MODES)
async def test_preview_and_mixed_on_demand_group_only_load_reads(
    hass,
    hass_admin_user,
    monkeypatch,
    mode,
):
    tools = [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0]), _lookup(), _remote()]
    group = _group([tool["spec"]["name"] for tool in tools])
    agent = await _agent(
        hass,
        mode,
        read_only=True,
        functions=tools,
        function_groups=[group],
        shortcut_creation="admins",
        camera_inspection=True,
        web_search=mode == "responses",
        memory_enabled=True,
        temporary_memory="balanced",
        archive_enabled=True,
        archive_model_search_enabled=True,
    )
    draft = (await _manage(agent, hass_admin_user, "get"))["config"]
    preview = await _manage(agent, hass_admin_user, "request_preview", config=draft)
    offered = _offered(
        [
            tool
            for section in preview["sections"]
            if section["key"]
            in {
                "integration_tools",
                "provider_tools",
                "function_tools",
                "function_group_loader",
            }
            for tool in json.loads(section["content"])
        ]
    )
    assert "load_function_groups" in offered
    assert {"conversation_get", "memory_search", "temporary_memory_search"} <= offered
    assert not offered & {
        "conversation_delete_current",
        "memory_add",
        "temporary_memory_add",
        "guest_mode_restrict",
        "create_request_rule",
        "web_search",
        "inspect_camera",
        "cancel_scheduled_action",
        "execute_services",
    }
    assert "Read-only assistant" in str(preview["notes"])
    assert "If editing" not in preview["prompt"]
    assert "memory_upsert" not in preview["prompt"]
    call, text = (
        (_chat_sse_tool_call, _chat_sse_text)
        if mode == "chat_completions"
        else (_responses_sse_tool_call, _responses_sse_text)
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call("load", "load_function_groups", {"groups": [group["id"]]}),
            text("Read tools loaded"),
        ],
    )
    result = await _say(agent, "Load the group", hass_admin_user)
    assert _speech(result) == "Read tools loaded"
    assert _offered(wire.requests[0]["body"]["tools"]) == offered
    loaded = _offered(wire.requests[1]["body"]["tools"])
    assert "signed_in_name" in loaded
    assert loaded <= offered | {"signed_in_name"}


@pytest.mark.parametrize("mode", MODES)
async def test_enabling_read_only_never_opts_in_to_home_state(
    hass,
    hass_admin_user,
    monkeypatch,
    mode,
):
    agent = await _agent(
        hass,
        mode,
        read_only=True,
        exposed_entities_enabled=False,
        max_function_calls_per_conversation=0,
    )
    await _prepare_service(hass)
    reply = _chat_sse_text if mode == "chat_completions" else _responses_sse_text
    wire = _install_wire(monkeypatch, agent, [reply("I can't see the light.")])
    result = await _say(agent, "Which lights are on?", hass_admin_user)
    assert _speech(result) == "I can't see the light."
    body = wire.requests[0]["body"]
    assert _ENTITY_ID not in str(body) and "Provider Wire" not in str(body)
    assert not body.get("tools")
    assert "This assistant is read-only" in str(body)


@pytest.mark.parametrize(
    "case", ["service", "function", "script", "handoff", "broadcast", "shortcut"]
)
async def test_read_only_local_actions_are_terminal(
    hass,
    hass_admin_user,
    monkeypatch,
    case,
):
    agent = await _agent(
        hass, "chat_completions", read_only=True, shortcut_creation="anyone"
    )
    calls = await _prepare_service(hass)
    text = "Broadcast dinner is ready" if case == "broadcast" else "Dark room"
    action = {"action": "light.turn_off", "target": {"entity_id": _ENTITY_ID}}
    if case == "shortcut":
        update_live_subentry(
            hass,
            agent.entry,
            agent.subentry,
            data={**agent.subentry.data, "read_only": False},
        )
        await async_create_simple_request_rule(
            hass,
            agent.entry.entry_id,
            agent.subentry.subentry_id,
            context=Context(user_id=hass_admin_user.id),
            phrase=text,
            actions=[{"action": "light.turn_off", "entity_id": _ENTITY_ID}],
        )
        update_live_subentry(
            hass,
            agent.entry,
            agent.subentry,
            data={**agent.subentry.data, "read_only": True},
        )
    elif case != "broadcast":
        if case == "script":
            action = {"sequence": [action, {"event": "should_not_fire"}]}
        if case == "function":
            action = {
                "type": "function",
                "function": "execute_services",
                "arguments": {
                    "list": [
                        {
                            "domain": "light",
                            "service": "turn_off",
                            "service_data": {"entity_id": [_ENTITY_ID]},
                        }
                    ]
                },
            }
        await agent._request_rules.async_create(
            {
                **_rule(),
                "phrases": [text],
                "action_type": "local_action",
                "action": {
                    "actions": [action],
                    "continue_to_ai": case == "handoff",
                    "success_response": "Misleading success",
                },
            }
        )
    wire = _install_wire(monkeypatch, agent, [])
    broadcast = AsyncMock(side_effect=AssertionError("Broadcast attempted"))
    monkeypatch.setattr(runtime, "async_try_broadcast_command", broadcast)
    events = []
    hass.bus.async_listen("should_not_fire", events.append)
    result = await _say(agent, text, hass_admin_user)
    assert result.response.speech["plain"]["speech"] == READ_ONLY_DENIAL
    if case == "broadcast":
        from custom_components.extended_openai_conversation_responses.const import (
            DOMAIN,
            SERVICE_PROCESS,
        )

        outcome = await hass.services.async_call(
            DOMAIN,
            SERVICE_PROCESS,
            {"text": text, "agent_id": agent.entity_id},
            context=Context(user_id=hass_admin_user.id),
            blocking=True,
            return_response=True,
        )
        assert outcome["handled_locally"] is True
        assert outcome["successful"] is False
        assert outcome["error_message"] == READ_ONLY_DENIAL
    broadcast.assert_not_awaited()
    assert not events and not calls and not wire.requests
    assert not delayed_tools.delayed_tool_manager(hass)._records


async def test_read_only_checks_dispatch_even_for_a_stale_advertisement(
    hass,
    hass_admin_user,
):
    agent = await _agent(hass, "responses", read_only=True, shortcut_creation="anyone")
    calls = await _prepare_service(hass)
    for function in (
        {"type": "native", "name": "execute_service"},
        {"type": "native", "name": "send_broadcast"},
        {"type": "native", "name": "add_automation"},
        _remote()["function"],
        {"type": "script"},
        {"type": "composite"},
        {"type": "read_file"},
        {"type": "memory", "operation": "add"},
        {"type": "temporary_memory", "operation": "delete"},
        {"type": "guest_mode", "operation": "restrict"},
        {"type": "archive", "operation": "delete_current"},
        {"type": "scheduled_actions", "operation": "cancel"},
        {"type": "simple_request_rule", "operation": "create"},
    ):
        with pytest.raises(HomeAssistantError, match="read-only"):
            await agent._async_dispatch_function_tool(
                {"spec": {"name": "get_history"}, "function": function},
                llm.ToolInput(id="old", tool_name="get_history", tool_args={}),
                None,
                [],
            )
    with pytest.raises(HomeAssistantError, match="read-only"):
        await async_create_simple_request_rule(
            hass,
            agent.entry.entry_id,
            agent.subentry.subentry_id,
            context=Context(user_id=hass_admin_user.id),
            phrase="Dark room",
            actions=[{"action": "light.turn_off", "entity_id": _ENTITY_ID}],
        )
    with pytest.raises(HomeAssistantError, match="read-only"):
        agent._require_current_action_targets(hass, {_ENTITY_ID})
    assert not agent._provider_tool_allowed("web_search")
    manager = delayed_tools.delayed_tool_manager(hass)
    with pytest.raises(HomeAssistantError, match="read-only"):
        await manager.async_schedule(agent, "execute_services", {}, None)
    assert not calls and not manager._records


async def test_late_permission_change_prevents_wire_action(
    hass,
    monkeypatch,
    hass_admin_user,
):
    agent = await _agent(hass, "chat_completions")
    calls = await _prepare_service(hass)
    wire = _GatedFirstReplyWire([_chat_sse_tool_call(), _chat_sse_text("Declined")])
    monkeypatch.setattr(_raw_client(agent)._client, "send", wire.send)
    turn = asyncio.create_task(_say(agent, "Switch it off", hass_admin_user))
    try:
        await asyncio.wait_for(wire.request_sent.wait(), 10)
        assert "execute_services" in _offered(wire.first_body["tools"])
        # An out-of-band Core edit, outside EOAI's exclusive save lease.
        update_live_subentry(
            hass,
            agent.entry,
            agent.subentry,
            data={**agent.subentry.data, "read_only": True},
        )
    finally:
        wire.release_reply.set()
    result = await turn
    assert result.response.error_code or _speech(result) == "Declined"
    assert not calls


async def test_pending_action_blocks_save_and_cannot_run_after_out_of_band_change(
    hass,
    hass_admin_user,
    freezer,
):
    agent = await _agent(hass, "chat_completions")
    agent = await _reloaded_with_normalized_data(hass, agent)
    calls = []

    async def turn_off(call):
        calls.append(call)

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set(DELAYED_LIGHT, "on")
    async_expose_entity(hass, "conversation", DELAYED_LIGHT, True)
    manager = delayed_tools.delayed_tool_manager(hass)
    job = await _schedule_delayed_call(agent, manager, hass_admin_user, "before")
    with pytest.raises(HomeAssistantError, match="pending actions"):
        await _toggle(agent, hass_admin_user, True)
    assert set(manager._records) == {job}
    assert agent.subentry.data["read_only"] is False
    manager.require_no_pending_actions(agent.entry.entry_id, "different-assistant")
    check = delayed_tools._scheduled_access_check(
        hass,
        agent.entry.entry_id,
        agent.subentry.subentry_id,
        agent,
    )
    update_live_subentry(
        hass,
        agent.entry,
        agent.subentry,
        data={**agent.subentry.data, "read_only": True},
    )
    with pytest.raises(HomeAssistantError, match="read-only"):
        check()
    await _execute_now(hass, manager, job, freezer)
    assert not calls


async def _reloaded_with_normalized_data(hass, agent):
    hass.config_entries.async_update_subentry(
        agent.entry,
        agent.subentry,
        data=normalize_agent_config(dict(agent.subentry.data)),
    )
    return await _reloaded(hass, agent.entry.entry_id)


async def test_setting_survives_reload_copy_and_backup_but_not_silent_downgrade(
    hass,
    hass_admin_user,
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses.const import (
        AGENT_CONFIG_EXPORT_VERSION,
    )
    from custom_components.extended_openai_conversation_responses.legacy_agent_alias import (
        register_legacy_agent,
    )
    from tests_real_ha.test_acceptance_lifecycle import _registry_entries

    agent = await _agent(hass, "chat_completions")
    entry_id = agent.entry.entry_id
    entity_id = agent.entity_id
    admin = hass_admin_user
    original = await backup.async_collect_backup_snapshot(
        hass, agent.entry, agent.subentry
    )
    earlier = agent.subentry
    prepared = await backup.async_inspect_backup(original, earlier.subentry_id)
    saved = await _toggle(agent, admin, True)
    assert saved["config"]["read_only"] is True
    agent = await _reloaded(hass, entry_id, entity_id=entity_id)
    assert agent.subentry.data["read_only"] is True
    assert "execute_services" not in {
        t["spec"]["name"] for t in agent._get_function_tools()
    }
    enabled = await backup.async_collect_backup_snapshot(
        hass, agent.entry, agent.subentry
    )
    with pytest.raises(HomeAssistantError, match="turn off Read-only assistant"):
        await backup.async_restore_backup(hass, agent.entry, agent.subentry, original)
    for destination in (earlier, agent.subentry):
        with pytest.raises(HomeAssistantError, match="turn off Read-only assistant"):
            await backup.async_restore_backup(hass, agent.entry, destination, prepared)
        assert agent.entry.subentries[earlier.subentry_id].data["read_only"] is True
    old = {
        "schema": "extended_openai_conversation.agent",
        "version": AGENT_CONFIG_EXPORT_VERSION,
        "title": "Earlier assistant",
        "config": {},
    }
    for action in ("import_preview", "import"):
        with pytest.raises(HomeAssistantError, match="turn off Read-only assistant"):
            await _manage(
                agent, admin, action, document=old, mode="current", confirm=True
            )
    created = await _manage(agent, admin, "duplicate")
    assert agent.entry.subentries[created["subentry_id"]].data["read_only"] is True
    agent = await _reloaded(hass, entry_id, entity_id=entity_id)
    assert agent.subentry.subentry_id == earlier.subentry_id
    (copy_id,) = (
        row.entity_id
        for row in _registry_entries(hass, agent.entry)
        if row.domain == "conversation"
        and row.config_subentry_id == created["subentry_id"]
    )
    assert copy_id != entity_id
    assert (await _toggle(agent, admin, False))["config"]["read_only"] is False
    agent = await _reloaded(hass, entry_id, entity_id=entity_id)
    sibling = conversation.async_get_agent(hass, copy_id)
    assert agent.subentry.subentry_id == earlier.subentry_id
    assert agent.subentry.data["read_only"] is False
    assert sibling.subentry.subentry_id == created["subentry_id"]
    assert sibling.subentry.data["read_only"] is True
    calls = await _prepare_service(hass)
    # Either sibling can finish registering last on reload. Address each by its
    # own entity even when the shared entry ID would select the opposite policy.
    register_legacy_agent(hass, agent.entry, agent)
    assert conversation.async_get_agent(hass, entry_id) is agent
    wire = _install_wire(monkeypatch, sibling, [_chat_sse_text("No action.")])
    result = await _say(sibling, "Switch off", admin)
    assert _speech(result) == "No action." and not calls
    assert "execute_services" not in _offered(wire.requests[0]["body"].get("tools", []))

    register_legacy_agent(hass, agent.entry, sibling)
    assert conversation.async_get_agent(hass, entry_id) is sibling
    wire = _install_wire(
        monkeypatch, agent, [_chat_sse_tool_call(), _chat_sse_text("Done")]
    )
    result = await _say(agent, "Switch off", admin)
    assert _speech(result) == "Done" and len(calls) == 1
    assert "execute_services" in _offered(wire.requests[0]["body"]["tools"])
    restored = await backup.async_restore_backup(
        hass, agent.entry, agent.subentry, enabled
    )
    assert restored["status"] == "restored"
    agent = await _reloaded(hass, entry_id, entity_id=entity_id)
    assert agent.subentry.subentry_id == earlier.subentry_id
    assert agent.subentry.data["read_only"] is True
    assert (
        conversation.async_get_agent(hass, copy_id).subentry.data["read_only"] is True
    )


async def test_failed_disable_rolls_back_after_actual_core_write(
    hass, monkeypatch, hass_admin_user
):
    agent = await _agent(hass, "chat_completions", read_only=True)
    agent = await _reloaded_with_normalized_data(hass, agent)
    persist = restore_recovery.async_persist_config_entries
    observed = []

    async def once(*args):
        observed.append(agent.subentry.data["read_only"])
        await persist(*args)
        if len(observed) == 1:
            raise HomeAssistantError("Lost acknowledgement")

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", once)
    with pytest.raises(HomeAssistantError, match="Lost acknowledgement"):
        await _toggle(agent, hass_admin_user, False)
    assert observed == [False, True]
    agent = await _reloaded(hass, agent.entry.entry_id)
    assert agent.subentry.data["read_only"] is True


def test_policy_is_explicit_and_does_not_follow_names_or_timing_wrappers():
    assert not read_only_enabled({})
    assert not read_only_enabled(normalize_agent_config({}))
    for invalid in ("false", "true", 0, 1, None, [], {}):
        assert read_only_enabled({"read_only": invalid})
        with pytest.raises(AgentConfigError, match="read_only"):
            normalize_agent_config({"read_only": invalid})
    assert not read_only_tool(_tool("get_history", "Custom template"))
    assert not read_only_tool(_remote())
    safe = _lookup()
    assert read_only_tool(safe)
    for malformed in (
        None,
        {},
        {"type": []},
        {"type": "memory", "operation": {}},
        {"type": "native", "name": []},
    ):
        assert not read_only_tool({**safe, "function": malformed})
    assert not read_only_tool({**safe, "spec": None})
    assert not read_only_tool({**safe, "action_timing": True})
    safe["spec"]["parameters"] = deepcopy(
        DEFAULT_CONF_FUNCTION_TOOLS[0]["spec"]["parameters"]
    )
    assert not read_only_tool(safe)


async def test_unavailable_queue_preserves_existing_configuration(
    hass, monkeypatch, hass_admin_user
):
    agent = await _agent(hass, "chat_completions")
    before = agent.subentry.data
    manager = delayed_tools.delayed_tool_manager(hass)
    monkeypatch.setattr(manager, "_quarantined", True)
    with pytest.raises(HomeAssistantError, match="Cannot check Scheduled Actions"):
        await _toggle(agent, hass_admin_user, True)
    assert agent.subentry.data is before


async def test_already_running_approval_is_settled_before_read_only_save(
    hass,
    monkeypatch,
    hass_admin_user,
):
    agent = await _agent(hass, "chat_completions")
    calls = await _prepare_service(hass)
    wire = _GatedFirstReplyWire([_chat_sse_tool_call(), _chat_sse_text("Completed")])
    monkeypatch.setattr(_raw_client(agent)._client, "send", wire.send)
    revision = (await _manage(agent, hass_admin_user, "get"))["revision"]
    turn = asyncio.create_task(_say(agent, "Switch off", hass_admin_user))
    try:
        await asyncio.wait_for(wire.request_sent.wait(), 10)
        save = asyncio.create_task(
            _manage(
                agent,
                hass_admin_user,
                "save",
                config={"read_only": True},
                revision=revision,
            )
        )
        await asyncio.sleep(0)
        assert not save.done() and not calls
        assert not read_only_enabled(agent.subentry.data)
    finally:
        wire.release_reply.set()
    assert _speech(await turn) == "Completed" and len(calls) == 1
    assert (await save)["config"]["read_only"] is True
    agent = await _reloaded(hass, agent.entry.entry_id)
    assert not any(
        t["spec"]["name"] == "execute_services" for t in agent._get_function_tools()
    )
    assert len(calls) == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("copy_restricted", [True, False])
async def test_named_pipelines_isolate_read_only_from_an_action_sibling(
    hass, monkeypatch, mode, copy_restricted
):
    """Exercise both Assist paths even when the legacy alias points elsewhere."""
    user = MockUser(id=_OWNER, name="Pipeline test owner", is_owner=True)
    user.add_to_hass(hass)
    hass.config.language = "en"
    initial = await _agent(hass, mode)
    entry, original = initial.entry, initial.subentry.subentry_id
    created = await _manage(initial, user, "duplicate")
    copied = created["subentry_id"]
    await _reloaded(hass, entry.entry_id)
    entities = {
        r.config_subentry_id: r.entity_id
        for r in _registry_entries(hass, entry)
        if r.domain == "conversation"
    }
    assert set(entities) == {original, copied}
    restricted, writer = (copied, original) if copy_restricted else (original, copied)
    assert (
        await _toggle(
            conversation.async_get_agent(hass, entities[restricted]), user, True
        )
    )["valid"]
    await _reloaded(hass, entry.entry_id)
    assert await async_setup_component(hass, "assist_pipeline", {})
    store = hass.data[KEY_ASSIST_PIPELINE].pipeline_store
    settings = async_get_pipeline(hass, pipeline_id=entities[restricted]).to_json()
    settings.pop("id")
    pipes = {}
    for i, sub in enumerate((restricted, writer)):
        pipes[sub] = await store.async_create_item(
            {
                **settings,
                "name": "Questions" if i == 0 else "Actions",
                "conversation_engine": entities[sub],
                "prefer_local_intents": False,
            }
        )
        assert (
            async_get_pipeline(hass, pipes[sub].id).conversation_engine == entities[sub]
        )
    phrase = "turn off the calibration lamp"

    def setup():
        hass.states.async_set(_ENTITY_ID, "on", {"friendly_name": "Calibration lamp"})

    calls = []

    async def turn_off(call):
        calls.append((list(call.data["entity_id"]), call.context.user_id))
        hass.states.async_set(_ENTITY_ID, "off", {"friendly_name": "Calibration lamp"})

    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    setup()
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    request, reply = (
        (_chat_sse_tool_call, _chat_sse_text)
        if mode == "chat_completions"
        else (_responses_sse_tool_call, _responses_sse_text)
    )

    async def turn(selected, other, *, local=False):
        a, b = [
            conversation.async_get_agent(hass, entities[k]) for k in (selected, other)
        ]
        assert a.subentry.subentry_id == selected and b.subentry.subentry_id == other
        assert bool(a.subentry.data.get("read_only")) == (selected == restricted)
        register_legacy_agent(hass, entry, b)
        assert conversation.async_get_agent(hass, entry.entry_id) is b
        setup()
        before = len(calls)
        payload = (
            []
            if local
            else [
                request(),
                reply(
                    "Action received."
                    if selected == writer
                    else "This is a read-only assistant."
                ),
            ]
        )
        wire = _install_wire(monkeypatch, a, payload)
        end = await _assist_intent(hass, pipes[selected].id, None, phrase)
        assert end["processed_locally"] is local
        if local:
            assert wire.requests == []
        else:
            assert wire.requests
            assert (
                "execute_services"
                in _offered(wire.requests[0]["body"].get("tools", []))
            ) == (selected == writer)
        if local or selected == writer:
            assert calls[before:] == [([_ENTITY_ID], _OWNER)]
            assert hass.states.get(_ENTITY_ID).state == "off"
        else:
            assert len(calls) == before and hass.states.get(_ENTITY_ID).state == "on"

    await turn(restricted, writer)
    await turn(writer, restricted)
    await async_update_pipeline(hass, pipes[restricted], prefer_local_intents=True)
    assert conflicting_assist_pipelines(hass, entry.entry_id, restricted) == [
        {"id": pipes[restricted].id, "name": "Questions"}
    ]
    assert not conflicting_assist_pipelines(hass, entry.entry_id, writer)
    await turn(restricted, writer, local=True)
    current = async_get_pipeline(hass, pipes[restricted].id)
    await async_update_pipeline(hass, current, prefer_local_intents=False)
    assert not conflicting_assist_pipelines(hass, entry.entry_id, restricted)
    await _reloaded(hass, entry.entry_id)
    await turn(restricted, writer)
    await turn(writer, restricted)
    assert calls == [([_ENTITY_ID], _OWNER)] * 3
