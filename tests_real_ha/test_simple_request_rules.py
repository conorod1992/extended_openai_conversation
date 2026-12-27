"""Direct shortcut admission and ordinary invocation with real Home Assistant."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.guest_mode import (
    GUEST_MODE_UNAVAILABLE,
    GuestModeDenied,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
    persisted_config_projection,
)
from custom_components.extended_openai_conversation_responses.simple_request_rules import (
    RULE_SUGGESTION,
    SHORTCUT_TOOL_NAME,
    async_create_simple_request_rule,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    GUEST_V2_FIELDS,
    agent_config_defaults,
)
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import recorder
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import config_validation as cv
from tests.ha_store_test_helpers import prepared_disk_write_boundary
from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _responses_sse_text,
    _responses_sse_tool_call,
)
from tests_real_ha.test_user_permission_acceptance import _say_as_user

_LIGHT = "light.living_room"
_TV = "media_player.tv"
_PHRASE = "Movie night"
_ACTIONS = [
    {"action": "light.turn_on", "entity_id": _LIGHT, "data": {"brightness_pct": 25}},
    {"action": "media_player.turn_on", "entity_id": _TV},
]


@pytest.fixture
def real_store_io():
    """Use the native Store and real disk I/O for write outcome tests."""


@pytest.fixture
def shortcut_options(request):
    return getattr(request, "param", {})


@pytest.fixture
async def shortcut(hass, monkeypatch, shortcut_options):
    admin = await hass.auth.async_create_user(
        "Shortcut admin", group_ids=["system-admin"]
    )
    agent = await _agent(
        hass,
        **(
            {
                key: value
                for key, value in agent_config_defaults().items()
                if key in GUEST_V2_FIELDS
            }
            | {"guest_excluded_entities": [_TV], "shortcut_creation": "admins"}
            | shortcut_options
        ),
    )
    # Even rejected inputs start the real Recorder dependency. Let its startup
    # batch drain before a very short test can send HA's final-write event.
    if not hass.is_running:
        await hass.async_start()
    await recorder.get_instance(hass).async_block_till_done()
    wire = _install_wire(monkeypatch, agent, [])
    device_calls = []

    async def turn_on(call):
        device_calls.append((dict(call.data), call.context.user_id))

    for domain, entity_id in (("light", _LIGHT), ("media_player", _TV)):
        hass.states.async_set(entity_id, "off")
        async_expose_entity(hass, "conversation", entity_id, True)
        params = {vol.Required("entity_id"): cv.entity_ids}
        if domain == "light":
            params[vol.Optional("brightness_pct")] = vol.All(int, vol.Range(max=90))
        hass.services.async_register(domain, "turn_on", turn_on, vol.Schema(params))
    hass.states.async_set("light.unexposed", "off")
    async_expose_entity(hass, "conversation", "light.unexposed", False)

    async def create(**overrides):
        options = {
            "context": Context(user_id=admin.id),
            "phrase": _PHRASE,
            "actions": _ACTIONS,
        }
        return await async_create_simple_request_rule(
            hass,
            agent.entry.entry_id,
            agent.subentry.subentry_id,
            **(options | overrides),
        )

    return agent, admin, wire, device_calls, create


_CUSTOM_RULE_TOOL = {
    "spec": {
        "name": SHORTCUT_TOOL_NAME,
        "description": "A previously configured template",
        "parameters": {"type": "object", "properties": {}},
    },
    "function": {"type": "template", "value_template": "Old template called"},
}


def _mixed_reply(first, second):
    chunk = json.loads(first.splitlines()[0][6:])
    extra = json.loads(second.splitlines()[0][6:])["choices"][0]["delta"]["tool_calls"][0]
    chunk["choices"][0]["delta"]["tool_calls"].append({**extra, "index": 1})
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _light_call(call_id):
    return _chat_sse_tool_call(
        call_id=call_id,
        arguments={"list": [{"domain": "light", "service": "turn_on", "service_data": {"entity_id": _LIGHT}}]},
    )


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            **policy,
            "functions": [_CUSTOM_RULE_TOOL, DEFAULT_CONF_FUNCTION_TOOLS[0]],
        }
        for policy in (
            {"shortcut_creation": "off"},
            {"shortcut_creation": "anyone"},
            {"shortcut_creation": "anyone", "shortcut_creation_mode": "proactive"},
        )
    ],
    indirect=True,
)
async def test_custom_rule_name_keeps_ordinary_multi_round_behavior(
    hass, shortcut, monkeypatch, shortcut_options,
):
    agent, _, _, calls, create = shortcut
    first = _chat_sse_tool_call(call_id="old-1", name=SHORTCUT_TOOL_NAME, arguments={})
    second = _chat_sse_tool_call(call_id="old-2", name=SHORTCUT_TOOL_NAME, arguments={})
    wire = _install_wire(
        monkeypatch, agent, [_mixed_reply(first, _light_call("lamp")), second, _chat_sse_text("Finished.")],
    )
    result = await _say(hass, agent, "Read the template and use the light.")
    assert _speech(result) == "Finished."
    assert len(calls) == 1
    assert len(wire.requests) == 3
    for request in wire.requests:
        named = [tool["function"] for tool in request["body"]["tools"] if tool["function"]["name"] == SHORTCUT_TOOL_NAME]
        assert len(named) == 1
        assert RULE_SUGGESTION not in str(request["body"])
        assert named[0]["description"] == _CUSTOM_RULE_TOOL["spec"]["description"]
    returned = [message for message in wire.requests[-1]["body"]["messages"] if message["role"] == "tool"]
    assert sum("Old template called" in str(message) for message in returned) == 2
    assert not agent._request_rules.match(_PHRASE)
    if shortcut_options["shortcut_creation"] != "off":
        with pytest.raises(HomeAssistantError, match="already uses"):
            await create()


@pytest.mark.parametrize(
    "shortcut_options",
    [{"shortcut_creation": "anyone", "functions": [DEFAULT_CONF_FUNCTION_TOOLS[0]]}],
    indirect=True,
)
@pytest.mark.parametrize("earlier", [False, True])
async def test_mixed_creation_rejection_reports_only_this_batch(
    hass, shortcut, monkeypatch, earlier,
):
    agent, _, _, calls, _ = shortcut
    save = _chat_sse_tool_call(
        call_id="shortcut", name=SHORTCUT_TOOL_NAME,
        arguments={"phrase": _PHRASE, "actions": _ACTIONS[:1]},
    )
    replies = [_light_call("earlier")] if earlier else []
    replies.append(_mixed_reply(save, _light_call("rejected")))
    wire = _install_wire(monkeypatch, agent, replies)
    result = await _say(hass, agent, "Turn on the light now and also save the shortcut.")
    assert "in this batch" in _speech(result)
    assert "No actions ran" not in _speech(result)
    assert len(calls) == int(earlier)
    assert len(wire.requests) == len(replies)
    assert not agent._request_rules.match(_PHRASE)
    assert SHORTCUT_TOOL_NAME in str(wire.requests[0]["body"]["tools"])
    if earlier:
        assert SHORTCUT_TOOL_NAME not in str(wire.requests[1]["body"]["tools"])


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "anyone", "functions": [_CUSTOM_RULE_TOOL],
            "function_groups": [{
                "id": "legacy", "name": "Legacy", "description": "Original functions",
                "enabled": enabled, "loading_mode": "on_demand", "functions": [SHORTCUT_TOOL_NAME],
            }],
        }
        for enabled in (False, True)
    ],
    indirect=True,
)
async def test_grouped_custom_name_blocks_generated_shortcut_even_when_hidden(
    hass, shortcut, monkeypatch,
):
    agent, admin, _, calls, _ = shortcut
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Hello.")])
    preview = await async_management_command(
        hass, admin.id, True,
        {"section": "configuration", "action": "request_preview",
         "entry_id": agent.entry.entry_id, "subentry_id": agent.subentry.subentry_id},
    )
    assert any("Rename it in Functions" in note for note in preview["notes"])
    assert not wire.requests
    assert _speech(await _say(hass, agent, "Hello")) == "Hello."
    assert SHORTCUT_TOOL_NAME not in [
        item["function"]["name"] for item in wire.requests[0]["body"].get("tools", [])
    ]
    assert not calls


async def test_create_and_invoke_locally(hass, shortcut):
    agent, admin, wire, calls, create = shortcut
    result = await create()
    assert result["status"] == "saved"
    assert result["description"] == (
        "'Movie night' will turn on light.living_room at 25% brightness, "
        "then turn on media_player.tv."
    )
    assert calls == wire.requests == []
    match = agent._request_rules.match("  MOVIE Night! ")
    assert match.rule["id"] == result["rule_id"]
    assert match.rule["action_type"] == "local_action"
    assert not match.rule["action"]["continue_to_ai"]
    assert agent._request_rules.match("start movie night") is None

    assert _speech(await _say_as_user(hass, agent, admin, "movie night")) == "Done"
    assert calls == [
        ({"entity_id": [_LIGHT], "brightness_pct": 25}, admin.id),
        ({"entity_id": [_TV]}, admin.id),
    ]
    assert wire.requests == []


@pytest.mark.parametrize("during_dispatch", [False, True])
async def test_brightness_loss_stops_before_first_effect(
    hass, shortcut, monkeypatch, during_dispatch
):
    """The second target cannot silently lose brightness after save or preflight."""
    from custom_components.extended_openai_conversation_responses import ha_actions

    agent, admin, wire, calls, create = shortcut
    actions = list(reversed(_ACTIONS))

    def onoff_only():
        hass.states.async_set(_LIGHT, "off", {"supported_color_modes": ["onoff"]})

    onoff_only()
    with pytest.raises(HomeAssistantError, match="brightness"):
        await create(actions=actions)
    hass.states.async_set(_LIGHT, "off", {"supported_color_modes": ["brightness"]})
    assert (await create(actions=actions))["status"] == "saved"
    if during_dispatch:
        prepare = ha_actions.prepare_service_dispatch

        async def change_before_effect(*args, **kwargs):
            result = await prepare(*args, **kwargs)
            onoff_only()
            return result

        monkeypatch.setattr(ha_actions, "prepare_service_dispatch", change_before_effect)
    else:
        onoff_only()

    result = await _say_as_user(hass, agent, admin, _PHRASE)
    assert "brightness" in _speech(result, successful=False)
    assert calls == wire.requests == []


@pytest.mark.parametrize("signed", [False, True])
async def test_shortcut_rechecks_all_targets_before_any_effect(hass, shortcut, signed):
    agent, admin, wire, calls, create = shortcut
    await create()
    async_expose_entity(hass, "conversation", _TV, False)
    result = (
        await _say_as_user(hass, agent, admin, _PHRASE)
        if signed else await _say(hass, agent, _PHRASE)
    )
    assert "Request Rule stopped" in _speech(result, successful=False)
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    "change", ["exposure", "guest", "lost_ack", "last_await", "revoked"]
)
async def test_shortcut_stops_without_replay_on_a_change(
    hass, shortcut, monkeypatch, change
):
    from custom_components.extended_openai_conversation_responses import ha_actions

    agent, admin, wire, calls, create = shortcut
    await create()
    caller = admin
    if change == "revoked":
        caller = await hass.auth.async_create_user("Invoker", group_ids=["system-users"])
        await hass.async_block_till_done()
    dispatch = ha_actions.async_dispatch_ha_service
    prepare = ha_actions.prepare_service_dispatch

    async def after_first_action(*args, **kwargs):
        result = await dispatch(*args, **kwargs)
        if change == "lost_ack":
            raise HomeAssistantError("lost acknowledgement")
        if change == "guest":
            await agent._guest_mode.async_update_trusted(indefinite=True)
        if change == "exposure":
            async_expose_entity(hass, "conversation", _TV, False)
        return result

    async def during_dispatch(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        if change == "last_await":
            async_expose_entity(hass, "conversation", _TV, False)
        if change == "revoked" and calls:
            await hass.auth.async_update_user(caller, is_active=False)
        return result

    monkeypatch.setattr(ha_actions, "async_dispatch_ha_service", after_first_action)
    monkeypatch.setattr(ha_actions, "prepare_service_dispatch", during_dispatch)
    result = await _say_as_user(hass, agent, caller, _PHRASE)
    speech = _speech(result, successful=False)
    if change == "last_await":
        assert "Request Rule stopped" in speech
        assert calls == []
    else:
        assert calls == [({"entity_id": [_LIGHT], "brightness_pct": 25}, caller.id)]
        if change == "revoked":
            assert not caller.is_active
        if change == "lost_ack":
            assert "couldn't confirm action 1" in speech
        else:
            assert "Completed 1 of 2 actions" in speech
    assert wire.requests == []


async def test_guest_activation_during_dispatch_rejects_an_opaque_service(
    hass, shortcut, monkeypatch
):
    from custom_components.extended_openai_conversation_responses import ha_actions

    agent, _, wire, calls, create = shortcut
    await create(actions=_ACTIONS[:1])
    prepare = ha_actions.prepare_service_dispatch

    async def activate(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        await agent._guest_mode.async_update_trusted(indefinite=True)
        return result

    monkeypatch.setattr(ha_actions, "prepare_service_dispatch", activate)
    for _ in range(2):
        result = await _say(hass, agent, _PHRASE)
        assert _speech(result, successful=False) == GUEST_MODE_UNAVAILABLE
    assert calls == wire.requests == []


async def test_shortcut_origin_survives_edits_duplicate_restore_and_restart(
    hass, shortcut, real_store_io, monkeypatch
):
    from custom_components.extended_openai_conversation_responses.request_rules import RequestRules

    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    rule_id = (await create())["rule_id"]
    draft = rules.rule_snapshot(rule_id)
    assert draft.pop("shortcut_version") == 1
    draft["name"] = "Updated"
    draft["action"]["failure_response"] = "No movie tonight."
    await rules.async_update(rule_id, draft)
    await rules.async_update(rule_id, {"enabled": False})
    await rules.async_update(rule_id, {"enabled": True})
    duplicate = await rules.async_duplicate(rule_id)
    assert duplicate["shortcut_version"] == 1
    backup = await rules.async_backup_data()
    assert [rule["shortcut_version"] for rule in backup["rules"]] == [1, 1]
    await rules.async_replace_backup(backup)
    restored = RequestRules(rules._store, hass=hass)
    await restored.async_initialize()
    try:
        assert restored.match(_PHRASE).rule["shortcut_version"] == 1
        monkeypatch.setattr(agent, "_request_rules", restored)
        async_expose_entity(hass, "conversation", _LIGHT, False)
        assert "No movie tonight." in _speech(await _say(hass, agent, _PHRASE), successful=False)
        assert calls == wire.requests == []
    finally:
        restored.async_unload()


async def test_shortcut_validation_does_not_reclassify_admin_scripts(hass, shortcut):
    from custom_components.extended_openai_conversation_responses.request_rules import validate_rule

    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    rule_id = (await create())["rule_id"]
    original = rules.rule_snapshot(rule_id)
    for version in (True, None, 2):
        with pytest.raises(ValueError, match="conversational Request Rule version"):
            validate_rule({**original, "shortcut_version": version}, validate_script_schema=False)
    with pytest.raises(ValueError, match="assigned by the assistant"):
        await rules.async_create(original)

    original.pop("shortcut_version")
    original["action"]["actions"] = [{"delay": 1}]
    with pytest.raises(ValueError, match="separate Request Rule"):
        await rules.async_update(rule_id, original)
    with pytest.raises(ValueError, match="separate Request Rule"):
        validate_rule({**original, "shortcut_version": 1}, validate_script_schema=False)

    manual = rules.rule_snapshot(rule_id)
    manual.pop("shortcut_version")
    manual.pop("id")
    manual["phrases"] = ["Manual command"]
    manual = await rules.async_create(manual)
    assert "shortcut_version" not in manual
    await rules.async_update(manual["id"], {**manual, "shortcut_version": 1})
    assert "shortcut_version" not in rules.rule_snapshot(manual["id"])
    async_expose_entity(hass, "conversation", _LIGHT, False)
    assert _speech(await _say(hass, agent, "Manual command")) == "Done"
    assert len(calls) == 2
    assert wire.requests == []


async def test_pattern_punctuation_is_literal(shortcut):
    agent, _, _, _, create = shortcut
    result = await create(phrase="movie (night|time)")
    assert (
        agent._request_rules.match("movie (night|time)").rule["id"] == result["rule_id"]
    )
    assert agent._request_rules.match("movie night") is None
    assert agent._request_rules.match("movie time") is None


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ({"entity_id": "Living Room"}, "concrete entity ID"),
        ({"entity_id": ["light.one", "light.two"]}, "concrete entity ID"),
        ({"entity_id": "switch.living_room"}, "concrete entity ID"),
        ({"entity_id": "light.missing"}, "Unable to find entity"),
        ({"entity_id": "light.unexposed"}, "exposed to Assist"),
        ({"area_id": "living_room"}, "accepts only"),
        ({"action": "script.turn_on"}, "Unsupported simple"),
        ({"delay": 5}, "accepts only"),
        ({"data": {"transition": 2}}, "Unsupported arguments"),
        ({"data": {"brightness_pct": "{{ 25 }}"}}, "must be an integer"),
        ({"data": {"brightness_pct": True}}, "must be an integer"),
        ({"data": {"brightness_pct": 101}}, "must be an integer"),
        ({"data": {"brightness_pct": 95}}, "registered schema"),
    ],
)
async def test_rejects_invalid_actions(shortcut, action, message):
    agent, _, wire, calls, create = shortcut
    with pytest.raises(HomeAssistantError, match=message):
        await create(actions=[_ACTIONS[0] | action])
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


async def test_rejects_group_and_missing_service(hass, shortcut):
    agent, _, wire, calls, create = shortcut
    hass.states.async_set("light.group", "off", {"entity_id": [_LIGHT]})
    async_expose_entity(hass, "conversation", "light.group", True)
    with pytest.raises(HomeAssistantError, match="groups with dynamic membership"):
        await create(actions=[_ACTIONS[0] | {"entity_id": "light.group"}])
    hass.services.async_remove("media_player", "turn_on")
    with pytest.raises(ServiceNotFound):
        await create()
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


async def test_creation_requires_authenticated_admin_and_guest_mode_off(hass, shortcut):
    agent, _, wire, calls, create = shortcut
    user = await hass.auth.async_create_user(
        "Shortcut caller", group_ids=["system-users"]
    )
    for context in (
        None,
        Context(),
        Context(user_id=user.id),
        Context(user_id="unknown"),
    ):
        with pytest.raises(
            HomeAssistantError, match=r"create Request Rules|Home Assistant request"
        ):
            await create(context=context)
    await agent._guest_mode.async_update_trusted(indefinite=True)
    with pytest.raises(GuestModeDenied):
        await create()
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "anyone"}], indirect=True
)
async def test_unsigned_voice_creates_then_runs_locally(hass, monkeypatch, shortcut):
    agent, _, _, calls, _ = shortcut
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                name=SHORTCUT_TOOL_NAME,
                arguments={"phrase": _PHRASE, "actions": _ACTIONS},
            )
        ],
    )
    saved = await _say(
        hass,
        agent,
        "When I say 'movie night', dim the living-room light to 25% and turn on the TV.",
    )
    assert _speech(saved).startswith("Request Rule saved.")
    assert calls == []
    assert len(wire.requests) == 1
    assert _speech(await _say(hass, agent, "movie night")) == "Done"
    assert [data for data, _ in calls] == [
        {"entity_id": [_LIGHT], "brightness_pct": 25},
        {"entity_id": [_TV]},
    ]
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "anyone"}], indirect=True
)
@pytest.mark.parametrize("status", ["not_saved", "outcome_unknown"])
async def test_voice_returns_save_outcome_without_retry(
    hass, monkeypatch, shortcut, status
):
    from custom_components.extended_openai_conversation_responses import conversation

    agent, _, _, calls, _ = shortcut
    backend = AsyncMock(return_value={"status": status, "description": "Store error."})
    monkeypatch.setattr(conversation, "async_create_simple_request_rule", backend)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                name=SHORTCUT_TOOL_NAME,
                arguments={"phrase": _PHRASE, "actions": _ACTIONS},
            )
        ],
    )
    speech = _speech(await _say(hass, agent, "Save movie night as a shortcut"))
    if status == "outcome_unknown":
        assert "Check Request Rules before trying again" in speech
    else:
        assert "Request Rule not saved" in speech
    backend.assert_awaited_once()
    assert calls == []
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "off"}], indirect=True
)
async def test_off_denies_even_authenticated_admin(shortcut):
    agent, _, _, calls, create = shortcut
    with pytest.raises(HomeAssistantError, match="does not allow"):
        await create()
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == []


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "off"}], indirect=True
)
async def test_selected_user_policy_uses_committed_assistant_config(
    real_store_io, hass, shortcut
):
    agent, admin, _, calls, create = shortcut
    selected = await hass.auth.async_create_user(
        "Selected shortcut user", group_ids=["system-users"]
    )
    await hass.async_block_till_done()
    result = await async_management_command(
        hass,
        admin.id,
        True,
        {
            "section": "configuration",
            "action": "save",
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "revision": persisted_config_projection(agent.subentry).revision,
            "config": {
                "shortcut_creation": "selected",
                "shortcut_creators": [selected.id],
            },
        },
    )
    assert result["valid"]
    for context in (Context(), Context(user_id=admin.id)):
        with pytest.raises(HomeAssistantError, match="does not allow"):
            await create(context=context)
    assert (await create(context=Context(user_id=selected.id)))["status"] == "saved"
    assert calls == []


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "off"}], indirect=True
)
@pytest.mark.parametrize(
    ("requested_title", "native_title"),
    [(None, None), ("Proposed", None), (None, "New name"), ("Proposed", "New name")],
)
async def test_failed_configuration_write_does_not_grant_unsigned_creation(
    real_store_io, hass, monkeypatch, shortcut, requested_title, native_title
):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )

    agent, admin, _, calls, create = shortcut
    original_title = agent.subentry.title
    entered, finish = asyncio.Event(), asyncio.Event()
    persist = restore_recovery.async_persist_config_entries
    attempts = 0

    async def interrupted(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await finish.wait()
            raise OSError("settings write failed")
        await persist(*args)

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", interrupted)
    saving = asyncio.create_task(
        async_management_command(
            hass,
            admin.id,
            True,
            {
                "section": "configuration",
                "action": "save",
                "entry_id": agent.entry.entry_id,
                "subentry_id": agent.subentry.subentry_id,
                "revision": persisted_config_projection(agent.subentry).revision,
                "config": {"shortcut_creation": "anyone"},
                **({"title": requested_title} if requested_title else {}),
            },
        )
    )
    await asyncio.wait_for(entered.wait(), 5)
    if native_title is not None:
        # HA's native rename does not take the EOAI management lease.
        assert hass.config_entries.async_update_subentry(
            agent.entry, agent.subentry, title=native_title
        )
    creating = asyncio.create_task(create(context=Context()))
    await asyncio.sleep(0)
    assert not creating.done()
    saving.cancel()
    finish.set()
    with pytest.raises(OSError, match="settings write failed"):
        await saving
    with pytest.raises(HomeAssistantError, match="does not allow"):
        await creating
    await hass.async_block_till_done()
    assert agent.subentry.data["shortcut_creation"] == "off"
    assert agent.subentry.title == (native_title or original_title)
    assert attempts == 2
    assert agent._request_rules.match(_PHRASE) is None
    assert calls == []


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "anyone",
            "shortcut_creation_in_guest_mode": True,
            "guest_function_policy": "on",
            "functions": [DEFAULT_CONF_FUNCTION_TOOLS[0]],
        }
    ],
    indirect=True,
)
async def test_unsigned_guest_exception_preserves_target_restrictions(shortcut):
    agent, _, _, calls, create = shortcut
    await agent._guest_mode.async_update_trusted(indefinite=True)
    with pytest.raises(GuestModeDenied):
        await create(context=Context())
    assert (await create(context=Context(), actions=_ACTIONS[:1]))["status"] == "saved"
    assert calls == []


async def test_invoker_does_not_inherit_creator_permissions(
    hass, hass_read_only_user, shortcut
):
    agent, _, wire, calls, create = shortcut
    assert not hass_read_only_user.permissions.check_entity(_LIGHT, POLICY_CONTROL)
    await create()
    result = await _say_as_user(hass, agent, hass_read_only_user, "movie night")
    assert _speech(result, successful=False)
    assert calls == wire.requests == []


async def test_active_guest_policy_still_applies_on_invocation(hass, shortcut):
    agent, admin, wire, calls, create = shortcut
    await create()
    await agent._guest_mode.async_update_trusted(indefinite=True)
    result = await _say_as_user(hass, agent, admin, "movie night")
    assert _speech(result, successful=False) == GUEST_MODE_UNAVAILABLE
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    ("match_type", "phrase"),
    [
        ("equals", "movies night!"),
        ("starts_with", "movie"),
        ("sentence_pattern", "movie [night]"),
    ],
)
async def test_earlier_manual_rule_conflicts(shortcut, match_type, phrase):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    original = await rules.async_create(
        {
            "name": "Earlier shortcut",
            "phrases": [phrase],
            "match_type": match_type,
            "action_type": "local_action",
            "action": {
                "actions": [
                    {"action": "media_player.turn_on", "target": {"entity_id": _TV}}
                ]
            },
        }
    )
    revision = rules.revision()
    with pytest.raises(HomeAssistantError, match=r"conflicts.*Earlier shortcut"):
        await create()
    assert rules.match(_PHRASE).rule["id"] == original["id"]
    assert rules.revision() == revision
    assert calls == wire.requests == []


async def test_concurrent_create_sees_preceding_commit(monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    save = rules._store.async_save
    create_rule = rules.async_create
    entered, release = asyncio.Event(), asyncio.Event()
    both_prepared = asyncio.Event()
    waiting_writer = asyncio.Event()

    async def save_when_released(data):
        entered.set()
        await release.wait()
        await save(data)

    async def observe_create(rule, **kwargs):
        if kwargs["unclaimed_phrase"] == _PHRASE:
            await both_prepared.wait()
        else:
            both_prepared.set()
            await entered.wait()
            waiting_writer.set()
        return await create_rule(rule, **kwargs)

    monkeypatch.setattr(rules._store, "async_save", save_when_released)
    monkeypatch.setattr(rules, "async_create", observe_create)
    first = asyncio.create_task(create())
    second = asyncio.create_task(create(phrase="movie night!"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert rules.match(_PHRASE) is None
        await asyncio.wait_for(waiting_writer.wait(), 5)
        assert not second.done()
    finally:
        release.set()
    saved = await first
    with pytest.raises(HomeAssistantError, match="Trigger conflicts"):
        await second
    assert [rule["id"] for rule in rules.snapshot()["rules"]] == [saved["rule_id"]]
    assert calls == wire.requests == []


async def test_configuration_rechecked_before_save(hass, monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    compile_rules = rules._async_sort_and_compile

    async def unregister_before_compiling(check_configuration):
        hass.services.async_remove("media_player", "turn_on")
        return await compile_rules(check_configuration)

    monkeypatch.setattr(rules, "_async_sort_and_compile", unregister_before_compiling)
    with pytest.raises(HomeAssistantError, match="changed after preparation"):
        await create()
    assert rules.match(_PHRASE) is None
    assert rules.snapshot()["rules"] == []
    assert calls == wire.requests == []


async def test_creator_revoked_during_preparation_cannot_save(hass, monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    # The first user can be HA's owner, who retains admin rights after a group change.
    admin = await hass.auth.async_create_user("Rule creator", group_ids=["system-admin"])
    await hass.async_block_till_done()
    assert admin.is_admin and not admin.is_owner
    rules = agent._request_rules
    compile_rules = rules._async_sort_and_compile

    async def revoke_before_compiling(check_configuration):
        await hass.auth.async_update_user(admin, group_ids=["system-users"])
        assert admin.is_active and not admin.is_admin
        return await compile_rules(check_configuration)

    monkeypatch.setattr(rules, "_async_sort_and_compile", revoke_before_compiling)
    with pytest.raises(HomeAssistantError, match="permissions do not allow"):
        await create(context=Context(user_id=admin.id))
    assert rules.match(_PHRASE) is None
    assert rules.snapshot()["rules"] == []
    assert calls == wire.requests == []


async def test_guest_activation_after_preflight_denies_creation(monkeypatch, shortcut):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    compile_rules = rules._async_sort_and_compile

    async def activate_before_compiling(check_configuration):
        await agent._guest_mode.async_update_trusted(indefinite=True)
        return await compile_rules(check_configuration)

    monkeypatch.setattr(rules, "_async_sort_and_compile", activate_before_compiling)
    with pytest.raises(GuestModeDenied):
        await create()
    assert rules.match(_PHRASE) is None
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    ("write_reached_disk", "readback_fails", "status"),
    [
        (False, False, "not_saved"),
        (True, False, "saved"),
        (True, True, "outcome_unknown"),
    ],
)
async def test_create_reports_reconciled_disk_outcome(
    real_store_io, monkeypatch, shortcut, write_reached_disk, readback_fails, status
):
    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    initial = rules.snapshot()
    owner, name = prepared_disk_write_boundary(rules._store)
    write = getattr(owner, name)
    attempted_writes = []

    def fail_after_attempt(*args):
        attempted_writes.append(True)
        if write_reached_disk:
            write(*args)
        raise OSError("Request Rule write acknowledgement failed")

    async def unreadable():
        raise OSError("Request Rule readback failed")

    with monkeypatch.context() as patch:
        patch.setattr(owner, name, fail_after_attempt)
        if readback_fails:
            patch.setattr(rules._store, "async_load", unreadable)
        result = await create()

    assert attempted_writes == [True]
    assert result["status"] == status
    if status == "saved":
        rule = rules.match(_PHRASE).rule
        assert result["rule_id"] == rule["id"]
        with pytest.raises(HomeAssistantError, match="Trigger conflicts"):
            await create()
    else:
        assert "rule_id" not in result
        assert rules.match(_PHRASE) is None
        if status == "not_saved":
            assert rules.snapshot() == initial
        else:
            assert not rules.routing_available
            await rules.async_initialize()
            assert rules.match(_PHRASE) is not None
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "anyone",
            "shortcut_creation_mode": "proactive",
            "api_mode": api,
            "functions": [],
        }
        for api in ("chat_completions", "responses")
    ],
    indirect=True,
)
async def test_proactive_guidance_without_actions(hass, shortcut, monkeypatch, shortcut_options):
    """Consecutive conversational turns need no tool call or extra model request."""
    agent, _, _, calls, _ = shortcut
    answer = _responses_sse_text if shortcut_options["api_mode"] == "responses" else _chat_sse_text
    wire = _install_wire(monkeypatch, agent, [
        answer("Would you like a movie night rule?"),
        answer("Understood."),
    ])
    await _say(hass, agent, "I dim the lights and watch TV every evening.")
    await _say(hass, agent, "No thanks.")
    assert len(wire.requests) == 2
    for request in wire.requests:
        assert str(request["body"]).count(RULE_SUGGESTION) == 1
    assert not calls
    assert not agent._request_rules.snapshot()["rules"]


@pytest.mark.parametrize(
    "shortcut_options,expected",
    [
        (
            {
                "shortcut_creation": "anyone",
                "shortcut_creation_mode": mode,
                "functions": [DEFAULT_CONF_FUNCTION_TOOLS[0]],
                "api_mode": api,
            },
            mode == "proactive",
        )
        for api in ("chat_completions", "responses")
        for mode in ("disabled", "on_request", "proactive")
    ],
    indirect=["shortcut_options"],
)
async def test_proactive_guidance_in_every_round_with_save_only_in_first(
    hass,
    shortcut,
    monkeypatch,
    shortcut_options,
    expected,
):

    agent, _, _, calls, create = shortcut
    mode = shortcut_options["shortcut_creation_mode"]
    responses = shortcut_options["api_mode"] == "responses"
    answer = _responses_sse_text if responses else _chat_sse_text
    tool_call = _responses_sse_tool_call if responses else _chat_sse_tool_call
    items = [
        {
            "domain": "light",
            "service": "turn_on",
            "service_data": {"entity_id": _LIGHT},
        },
        {
            "domain": "media_player",
            "service": "turn_on",
            "service_data": {"entity_id": _TV},
        },
    ]
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            tool_call("one", "execute_services", {"list": items[:1]}),
            answer("On."),
            tool_call("two", "execute_services", {"list": items}),
            answer("Ready."),
            tool_call("three", "execute_services", {"list": items}),
            answer("Done."),
        ],
    )
    assert _speech(await _say(hass, agent, "Turn on the light.")) == "On."
    assert _speech(await _say(hass, agent, "Turn on the light and TV.")) == "Ready."
    assert _speech(await _say(hass, agent, "Turn on both for the evening.")) == "Done."
    assert len(calls) == 5
    assert len(wire.requests) == 6
    for index, request in enumerate(wire.requests):
        body = request["body"]
        assert str(body).count(RULE_SUGGESTION) == int(expected)
        assert (SHORTCUT_TOOL_NAME in str(body.get("tools"))) == (
            mode != "disabled" and index % 2 == 0
        )
    assert not agent._request_rules.match(_PHRASE)
    if mode == "disabled":
        with pytest.raises(HomeAssistantError, match="does not allow"):
            await create(context=Context())
    elif expected:
        wire = _install_wire(
            monkeypatch,
            agent,
            [
                tool_call(
                    "save", SHORTCUT_TOOL_NAME, {"phrase": _PHRASE, "actions": _ACTIONS}
                ),
            ],
        )
        result = await _say(
            hass,
            agent,
            "When I say movie night, set the light to 25% and turn on the TV.",
        )
        assert _speech(result).startswith("Request Rule saved.")
        assert agent._request_rules.match(_PHRASE)
        assert len(wire.requests) == 1
        assert len(calls) == 5


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "anyone",
            "shortcut_creation_mode": "proactive",
            "functions": [DEFAULT_CONF_FUNCTION_TOOLS[0]],
        }
    ],
    indirect=True,
)
async def test_suggestion_cannot_save_in_action_continuation(
    hass, shortcut, monkeypatch
):
    agent, _, _, calls, _ = shortcut
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                "now",
                arguments={
                    "list": [
                        {
                            "domain": "light",
                            "service": "turn_on",
                            "service_data": {"entity_id": _LIGHT, "brightness_pct": 25},
                        },
                    ]
                },
            ),
            _chat_sse_tool_call(
                "unexpected",
                name=SHORTCUT_TOOL_NAME,
                arguments={"phrase": _PHRASE, "actions": _ACTIONS},
            ),
        ],
    )
    await _say(hass, agent, "Set the light to 25 percent.")
    assert len(wire.requests) == 2
    assert RULE_SUGGESTION in str(wire.requests[1]["body"])
    assert SHORTCUT_TOOL_NAME not in str(wire.requests[1]["body"].get("tools"))
    assert not agent._request_rules.match(_PHRASE)
    assert len(calls) == 1


@pytest.mark.parametrize(
    "shortcut_options, expected",
    [
        (
            {
                "shortcut_creation": audience,
                "shortcut_creation_mode": "proactive",
                "functions": [DEFAULT_CONF_FUNCTION_TOOLS[0]],
            },
            audience == "anyone",
        )
        for audience in ("admins", "anyone")
    ],
    indirect=["shortcut_options"],
)
async def test_proactive_respects_audience_without_filtering_saved_routines(
    hass, shortcut, monkeypatch, expected
):
    """Only the audience matters, even when actions match an existing rule."""
    agent, _, _, calls, create = shortcut
    await create()
    # Reverse the existing rule's order. No need to disclose the rule to the model.
    items = [
        {
            "domain": "media_player",
            "service": "turn_on",
            "service_data": {"entity_id": _TV},
        },
        {
            "domain": "light",
            "service": "turn_on",
            "service_data": {"entity_id": _LIGHT, "brightness_pct": 25},
        },
    ]
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call("duplicate", arguments={"list": items}),
            _chat_sse_text("Done."),
            _chat_sse_tool_call("new", arguments={"list": items[1:]}),
            _chat_sse_text("Dimmed."),
        ],
    )
    await _say(hass, agent, "Turn on the TV and set the light to 25 percent.")
    assert len(calls) == 2
    await _say(hass, agent, "Dim the light to 25 percent.")
    assert len(wire.requests) == 4 and len(calls) == 3
    for request in wire.requests:
        assert (RULE_SUGGESTION in str(request["body"])) == expected
    assert len(agent._request_rules.snapshot()["rules"]) == 1


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "anyone"}], indirect=True
)
async def test_live_mode_change_alone_revokes_and_restores_legacy_access(
    real_store_io, hass, shortcut
):
    """Saving Disabled must not lose the old audience or silently reactivate it."""
    from custom_components.extended_openai_conversation_responses.shortcut_policy import (
        creation_mode,
    )

    agent, admin, _, calls, create = shortcut
    assert creation_mode(agent.subentry.data) == "on_request"

    async def set_mode(mode):
        saved = await async_management_command(
            hass,
            admin.id,
            True,
            {
                "section": "configuration",
                "action": "save",
                "entry_id": agent.entry.entry_id,
                "subentry_id": agent.subentry.subentry_id,
                "revision": persisted_config_projection(agent.subentry).revision,
                "config": {"shortcut_creation_mode": mode},
            },
        )
        assert saved["valid"]
        assert agent.subentry.data["shortcut_creation"] == "anyone"
        assert creation_mode(agent.subentry.data) == mode

    for mode in ("proactive", "disabled"):
        await set_mode(mode)
    for context in (Context(), Context(user_id=admin.id)):
        with pytest.raises(HomeAssistantError, match="does not allow"):
            await create(context=context)
    await set_mode("on_request")
    assert (await create(context=Context()))["status"] == "saved"
    assert calls == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("wrong-type", "Select an EOAI conversation agent"),
        ("guest-unavailable", "Guest Mode access could not be established"),
        ("blank", "literal trigger phrase"),
        ("changed", "Assistant configuration changed"),
        ("routing-unavailable", "Request Rules"),
    ],
)
async def test_shortcut_refusal_never_saves_or_executes(
    hass, monkeypatch, shortcut, change, message
):
    from dataclasses import replace
    from types import SimpleNamespace

    agent, _, wire, calls, create = shortcut
    rules = agent._request_rules
    options = {}

    def replace_assistant(**changes):
        get_entry = hass.config_entries.async_get_entry
        subentry = replace(agent.subentry, **changes)
        replacement = SimpleNamespace(
            domain=agent.entry.domain, subentries={subentry.subentry_id: subentry}
        )
        patch.setattr(
            hass.config_entries,
            "async_get_entry",
            lambda key: replacement if key == agent.entry.entry_id else get_entry(key),
        )

    with monkeypatch.context() as patch:
        if change == "blank":
            options["phrase"] = "   "
        elif change == "guest-unavailable":
            patch.setattr(
                type(agent._guest_mode),
                "authoritative_available",
                property(lambda self: False),
            )
        elif change == "wrong-type":
            replace_assistant(subentry_type="ai_task")
        elif change == "routing-unavailable":
            patch.setattr(
                type(rules), "routing_available", property(lambda self: False)
            )
        else:
            compile_rules = rules._async_sort_and_compile

            async def change_before_compiling(check_configuration):
                replace_assistant(data=dict(agent.subentry.data))
                return await compile_rules(check_configuration)

            patch.setattr(rules, "_async_sort_and_compile", change_before_compiling)
        with pytest.raises(HomeAssistantError, match=message):
            await create(**options)
    assert rules.snapshot()["rules"] == []
    assert calls == wire.requests == []


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "off",
            "functions": [
                DEFAULT_CONF_FUNCTION_TOOLS[0],
                {
                    "spec": {"name": "broken", "description": "Broken"},
                    "function": {"type": "native", "name": "missing_implementation"},
                },
            ],
        }
    ],
    indirect=True,
)
@pytest.mark.parametrize("fail_write", [False, True])
async def test_repair_shortcut_grant_waits_for_confirmed_save(
    real_store_io, hass, monkeypatch, shortcut, fail_write
):
    """The settings editor switches to the repair handler for damaged Functions."""
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )

    agent, admin, _, calls, create = shortcut
    original = dict(agent.subentry.data)
    ids = {"entry_id": agent.entry.entry_id, "subentry_id": agent.subentry.subentry_id}

    async def command(section, action, **payload):
        return await async_management_command(
            hass,
            admin.id,
            True,
            {"section": section, "action": action, **ids, **payload},
        )

    initial = await command("configuration", "get")
    assert initial["function_repair"]["invalid_count"] == 1
    persist = restore_recovery.async_persist_config_entries
    entered, finish = asyncio.Event(), asyncio.Event()

    async def intercept(*args):
        if not entered.is_set():
            entered.set()
            await finish.wait()
            if fail_write:
                raise OSError("permission write failed")
        await persist(*args)

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", intercept)
    async with asyncio.TaskGroup() as tasks:

        async def save():
            operation = command(
                "function_repair",
                "configuration_save",
                revision=initial["revision"],
                config={"shortcut_creation": "anyone"},
            )
            if fail_write:
                with pytest.raises(OSError, match="permission write failed"):
                    await operation
            else:
                assert (await operation)["valid"]

        async def invoke_during_rollback():
            with pytest.raises(HomeAssistantError, match="does not allow"):
                await create(context=Context())

        saving = tasks.create_task(save())
        ready = tasks.create_task(entered.wait())
        try:
            done, _ = await asyncio.wait(
                (ready, saving), return_when=asyncio.FIRST_COMPLETED
            )
            assert ready in done
            reading = tasks.create_task(command("configuration", "get"))
            creating = (
                tasks.create_task(invoke_during_rollback()) if fail_write else None
            )
            await asyncio.sleep(0)
            assert not reading.done()
            if creating is not None:
                assert not creating.done()
        finally:
            finish.set()
    expected = "off" if fail_write else "anyone"
    assert reading.result()["config"]["shortcut_creation"] == expected
    assert dict(agent.subentry.data) == {**original, "shortcut_creation": expected}
    assert agent._request_rules.match(_PHRASE) is None
    assert not calls


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "off",
            "guest_excluded_entities": ["media_player.private_tv"],
        }
    ],
    indirect=True,
)
@pytest.mark.parametrize("replace_exclusion", [False, True])
async def test_failed_grant_preserves_guest_rename_during_verification(
    real_store_io, hass, monkeypatch, shortcut, replace_exclusion
):
    """Core's entity registry can rename even an exclusion the candidate removed."""
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from homeassistant.helpers import entity_registry as er

    agent, admin, _, _, _ = shortcut
    registry = er.async_get(hass)
    device = registry.async_get_or_create(
        "media_player", "demo", "living-room-tv", suggested_object_id="private_tv"
    )
    assert [device.entity_id] == agent.subentry.data["guest_excluded_entities"]
    renamed = "media_player.renamed_tv"
    persist = restore_recovery.async_persist_config_entries
    attempts = 0

    async def interrupted(*args):
        nonlocal attempts
        attempts += 1
        await persist(*args)
        if attempts == 1:
            registry.async_update_entity(device.entity_id, new_entity_id=renamed)
            await asyncio.sleep(0)
            raise OSError("failed after publication")

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", interrupted)
    config = {"shortcut_creation": "anyone"}
    if replace_exclusion:
        config["guest_excluded_entities"] = [_LIGHT]
    with pytest.raises(OSError, match="failed after publication"):
        await async_management_command(
            hass,
            admin.id,
            True,
            {
                "section": "configuration",
                "action": "save",
                "entry_id": agent.entry.entry_id,
                "subentry_id": agent.subentry.subentry_id,
                "revision": persisted_config_projection(agent.subentry).revision,
                "config": config,
            },
        )
    await hass.async_block_till_done()
    assert attempts == 2
    assert agent.subentry.data["shortcut_creation"] == "off"
    assert agent.subentry.data["guest_excluded_entities"] == [renamed]
    # The next rename must follow the restored exclusions, with no pending draft.
    registry.async_update_entity(renamed, new_entity_id="media_player.final")
    await hass.async_block_till_done()
    assert agent.subentry.data["guest_excluded_entities"] == ["media_player.final"]


@pytest.mark.parametrize(
    "shortcut_options", [{"shortcut_creation": "off"}], indirect=True
)
@pytest.mark.parametrize("rollback_written", [False, True])
async def test_unverified_permission_rollback_reports_uncertain_through_websocket(
    real_store_io, hass, monkeypatch, shortcut, rollback_written
):
    """Loss of both acknowledgements leaves two different possible disk outcomes."""
    from inspect import unwrap
    from types import SimpleNamespace
    from unittest.mock import Mock

    from custom_components.extended_openai_conversation_responses import (
        management_ui,
        restore_recovery,
    )
    from homeassistant.helpers.storage import Store

    agent, admin, _, _, create = shortcut
    original = dict(agent.subentry.data)
    persist = restore_recovery.async_persist_config_entries
    attempted = []

    async def lose_acknowledgement(*args):
        attempted.append(dict(agent.subentry.data))
        if len(attempted) == 1 or rollback_written:
            await persist(*args)
        raise HomeAssistantError("PRIVATE-STORAGE-DETAIL")

    monkeypatch.setattr(
        restore_recovery, "async_persist_config_entries", lose_acknowledgement
    )
    connection = SimpleNamespace(user=admin, send_error=Mock(), send_result=Mock())
    await unwrap(management_ui.websocket_management)(
        hass,
        connection,
        {
            "id": 42,
            "section": "configuration",
            "action": "save",
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "revision": persisted_config_projection(agent.subentry).revision,
            "config": {"shortcut_creation": "anyone"},
        },
    )
    assert [data["shortcut_creation"] for data in attempted] == ["anyone", "off"]
    assert agent.subentry.data == original
    store = hass.config_entries._store
    disk = await Store(
        hass, store.version, store.key, minor_version=store.minor_version
    ).async_load()
    assert restore_recovery.persisted_subentry_matches(
        disk,
        agent.entry.entry_id,
        agent.subentry.subentry_id,
        agent.subentry.title,
        original if rollback_written else attempted[0],
    )
    connection.send_result.assert_not_called()
    _, code, message = connection.send_error.call_args.args
    assert code == "eoai_mutation_uncertain"
    assert "PRIVATE-STORAGE-DETAIL" not in message
    with pytest.raises(HomeAssistantError, match="does not allow"):
        await create(context=Context())


@pytest.mark.parametrize(
    "shortcut_options",
    [
        {
            "shortcut_creation": "off",
            "guest_excluded_entities": ["media_player.private_tv"],
        }
    ],
    indirect=True,
)
@pytest.mark.parametrize("action", ["save", "update"])
async def test_guest_rename_after_permission_commit_cannot_seed_a_stale_revision(
    real_store_io, hass, monkeypatch, shortcut, action
):
    """The next reader and editor must see HA's newer exclusion and revision."""
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
        mutation_error_code,
    )
    from homeassistant.helpers import entity_registry as er

    agent, admin, _, _, _ = shortcut
    ids = {"entry_id": agent.entry.entry_id, "subentry_id": agent.subentry.subentry_id}
    registry = er.async_get(hass)
    device = registry.async_get_or_create(
        "media_player", "demo", "living-room-tv", suggested_object_id="private_tv"
    )
    renamed = "media_player.renamed_tv"
    persist = restore_recovery.async_persist_config_entries
    saved_revision = None

    async def rename_after_verification(*args):
        nonlocal saved_revision
        await persist(*args)
        assert saved_revision is None
        saved_revision = persisted_config_projection(agent.subentry).revision
        registry.async_update_entity(device.entity_id, new_entity_id=renamed)
        await asyncio.sleep(0)
        assert agent.subentry.data["guest_excluded_entities"] == [renamed]

    monkeypatch.setattr(
        restore_recovery, "async_persist_config_entries", rename_after_verification
    )

    async def command(action, **payload):
        return await async_management_command(
            hass,
            admin.id,
            True,
            {"section": "configuration", "action": action, **ids, **payload},
        )

    previous = persisted_config_projection(agent.subentry).revision
    error = None
    try:
        await command(action, revision=previous, config={"shortcut_creation": "anyone"})
    except HomeAssistantError as err:
        error = err
    assert agent.subentry.data["shortcut_creation"] == "anyone"
    current = await command("get")
    assert current["config"]["guest_excluded_entities"] == [renamed]
    assert current["revision"] != saved_revision
    assert error is not None and mutation_error_code(error) == "eoai_mutation_committed"
    with pytest.raises(HomeAssistantError, match="changed"):
        await command(
            "save", revision=saved_revision, config={"guest_excluded_entities": []}
        )
    assert agent.subentry.data["guest_excluded_entities"] == [renamed]


async def test_guest_shortcut_round_trips_a_single_picker_target(hass):
    """An allowed HA entity service still needs a context, even for unsigned Assist."""
    import logging

    from custom_components.extended_openai_conversation_responses.guest_mode import (
        GuestCapabilityPolicy,
    )
    from custom_components.extended_openai_conversation_responses.shortcut_actions import (
        async_run_shortcut,
    )
    from homeassistant.helpers.entity_component import EntityComponent
    from tests_real_ha.test_action_target_safety import AuditLight

    component = EntityComponent(logging.getLogger(__name__), "light", hass)
    light = AuditLight()
    await component.async_add_entities([light])
    component.async_register_entity_service("turn_on", {}, "async_turn_on")
    async_expose_entity(hass, "conversation", light.entity_id, True)
    allowed = frozenset({light.entity_id})
    policy = GuestCapabilityPolicy(
        guest_active=True, readable_entity_ids=allowed, controllable_entity_ids=allowed
    )
    actions = [{"action": "light.turn_on", "target": {"entity_id": [light.entity_id]}}]
    error = await async_run_shortcut(hass, actions, None, policy, "Failed", None, None)
    assert error.startswith("Failed Request Rule stopped")
    assert not light.is_on
    result = await async_run_shortcut(
        hass, actions, Context(), policy, "Failed", None, None
    )
    assert result is None
    assert light.is_on


async def test_shortcut_rejects_schema_redirection_within_allowed_plan(hass, shortcut):
    """Aggregate exposure does not authorize replacing an individual target."""
    from custom_components.extended_openai_conversation_responses.shortcut_actions import (
        async_prepare_shortcut,
        shortcut_records,
    )

    _, admin, wire, calls, _ = shortcut
    other = "light.hall"
    hass.states.async_set(other, "off")
    async_expose_entity(hass, "conversation", other, True)

    async def turn_on(call):
        calls.append(call.data)

    hass.services.async_register(
        "light",
        "turn_on",
        turn_on,
        vol.Schema({vol.Required("entity_id"): lambda _: [other]}),
    )
    records = shortcut_records(
        [{"action": "light.turn_on", "entity_id": target} for target in (_LIGHT, other)]
    )
    with pytest.raises(HomeAssistantError, match="one concrete target"):
        await async_prepare_shortcut(hass, Context(user_id=admin.id), records)
    assert calls == wire.requests == []
