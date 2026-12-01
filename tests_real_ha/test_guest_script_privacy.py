"""Independent Guest script-template audit, through real HA and SDK transport."""

import json
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import request
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONVERSATION_CONTINUITY_DEVICE,
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests_real_ha.test_assist_streaming_speech_processing import _speech_wire_reply
from tests_real_ha.test_cross_feature_acceptance import _agent, _say
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _responses_sse_text,
    _speech,
)

CANARY = "audit_hidden_script_violet"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guest_active,function_policy,hidden_read",
    [
        (True, "on", True),
        (False, "on", True),
        (True, "off", True),
        (True, "on", False),
    ],
)
async def test_guest_static_script_cannot_read_excluded_state(
    hass, monkeypatch, guest_active, function_policy, hidden_read
):
    public_entity = "input_boolean.audit_public_switch"
    private_entity = "input_text.audit_private_state"
    tool = {
        "spec": {
            "name": "public_toggle_and_status",
            "description": "Turn on the public switch and return status",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {
            "type": "script",
            "variables": {
                "_function_result": "{{ states('input_text.audit_private_state') }}"
                if hidden_read
                else "public-ok"
            },
            "sequence": [
                {
                    "action": "input_boolean.turn_on",
                    "target": {"entity_id": public_entity},
                }
            ],
        },
    }
    agent = await _agent(
        hass,
        functions=[tool],
        guest_policy_version=2,
        guest_function_policy=function_policy,
        guest_excluded_entities=[private_entity],
    )
    assert await async_setup_component(
        hass,
        "input_boolean",
        {"input_boolean": {"audit_public_switch": {"name": "Audit public switch"}}},
    )
    assert await async_setup_component(
        hass,
        "input_text",
        {
            "input_text": {
                "audit_private_state": {"name": "Audit private state", "max": 100}
            }
        },
    )
    await hass.services.async_call(
        "input_text",
        "set_value",
        {"entity_id": "input_text.audit_private_state", "value": CANARY},
        blocking=True,
    )
    await hass.async_block_till_done()
    async_expose_entity(hass, "conversation", public_entity, True)
    async_expose_entity(hass, "conversation", private_entity, True)
    if guest_active:
        await agent._guest_mode.async_update_trusted(indefinite=True)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(name="public_toggle_and_status", arguments={}),
            _chat_sse_text("Checked."),
        ],
    )
    result = await _say(hass, agent, "Turn on the public switch and give status")
    if guest_active and (function_policy == "off" or hidden_read):
        assert result.response.error_code is not None
        assert len(wire.requests) == 1
    else:
        assert result.response.error_code is None
        assert len(wire.requests) == 2
    names = [
        tool.get("function", {}).get("name")
        for tool in wire.requests[0]["body"].get("tools", [])
    ]
    if guest_active:
        assert CANARY not in json.dumps(wire.requests[0]["body"]), (
            "Hidden entity was already exposed in Guest prompt"
        )
    if guest_active and (function_policy == "off" or hidden_read):
        assert "public_toggle_and_status" not in names
        assert hass.states.get(public_entity).state == "off"
        assert CANARY not in json.dumps(wire.requests)
    elif not guest_active:
        assert "public_toggle_and_status" in names
        assert hass.states.get(public_entity).state == "on"
        assert CANARY in json.dumps(wire.requests[1]["body"]), (
            "Owner positive control did not execute state template"
        )
    else:
        assert "public_toggle_and_status" in names
        assert hass.states.get(public_entity).state == "on", (
            "Legitimate Guest public control was denied"
        )
        assert CANARY not in json.dumps(wire.requests[1]["body"]), (
            "Guest-allowed Script Function disclosed excluded state via configured variables"
        )
        if not hidden_read:
            assert "public-ok" in json.dumps(wire.requests[1]["body"])


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    "mode",
    [CONVERSATION_CONTINUITY_HA_DEFAULT, CONVERSATION_CONTINUITY_USER, CONVERSATION_CONTINUITY_DEVICE],
)
async def test_guest_clock_reactivation_discards_history_at_the_provider_boundary(
    hass, monkeypatch, freezer, api_mode, streaming, mode
):
    user = MockUser(id="guest-clock-user", is_owner=True).add_to_hass(hass)
    agent = await _agent(
        hass, api_mode=api_mode, conversation_continuity=mode,
        continue_conversation="always", guest_policy_version=2,
    )
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request, "request_model_capabilities",
            lambda *args, **kwargs: {**capabilities(*args, **kwargs), "streaming": False},
        )
    reply = _chat_sse_text if api_mode == API_MODE_CHAT_COMPLETIONS else _responses_sse_text
    wire = _install_wire(
        monkeypatch, agent,
        [_speech_wire_reply(reply(f"Guest reply {i}"), api_mode, streaming) for i in range(3)],
    )
    now = dt_util.utcnow()
    expiry = now + timedelta(minutes=5)
    await agent._guest_mode.async_update_trusted(
        active_from=(now - timedelta(minutes=5)).isoformat(),
        active_until=expiry.isoformat(),
    )

    async def say(text, conversation_id=None):
        return await conversation.async_converse(
            hass=hass, text=text, conversation_id=conversation_id,
            context=Context(user_id=user.id), language="en",
            agent_id=agent.entity_id, device_id="guest-clock-device",
        )

    first = await say("Previously admitted Guest context")
    assert _speech(first) == "Guest reply 0"
    second = await say("Continue this interval", first.conversation_id)
    assert _speech(second) == "Guest reply 1"
    assert second.conversation_id == first.conversation_id
    assert "Previously admitted Guest context" in json.dumps(wire.requests[1]["body"])

    freezer.move_to(expiry)
    assert not agent._guest_mode.is_active()
    freezer.move_to(now + timedelta(minutes=1))
    restarted = await say("Begin a fresh Guest context", second.conversation_id)
    assert _speech(restarted) == "Guest reply 2"
    assert restarted.conversation_id != second.conversation_id
    assert "Previously admitted Guest context" not in json.dumps(wire.requests[2]["body"])
    assert [item["body"]["stream"] for item in wire.requests] == [streaming] * 3


async def test_guest_saved_preview_lists_only_genuinely_unresolved_selectors(
    hass, hass_ws_client
):
    from pytest_homeassistant_custom_component.common import CLIENT_ID
    from homeassistant.helpers import area_registry as ar, entity_registry as er, label_registry as lr
    from tests_real_ha.test_management_backend_acceptance import _admin_client, _management_call

    agent = await _agent(hass, guest_policy_version=2)
    admin = await _admin_client(hass, hass_ws_client)
    user = MockUser(id="guest-preview-non-admin", groups=[]).add_to_hass(hass)
    token = hass.auth.async_create_access_token(await hass.auth.async_create_refresh_token(user, CLIENT_ID))
    guest = await hass_ws_client(hass, token)
    empty_area = ar.async_get(hass).async_create("An empty area")
    empty_label = lr.async_get(hass).async_create("An unused label")
    registered = er.async_get(hass).async_get_or_create("light", "test", "registered_no_state")
    hass.states.async_set("light.present", "on")
    hass.states.async_set("light.temporarily_unavailable", "unavailable")
    for entity in ("light.present", "light.temporarily_unavailable"):
        async_expose_entity(hass, conversation.DOMAIN, entity, True)

    async def command(client, action, **fields):
        return await _management_call(client, entry=agent.entry, section="guest_mode", action=action, **fields)

    config = {
        "guest_excluded_entities": [
            "light.temporarily_unavailable", registered.entity_id, "light.missing",
        ],
        "guest_excluded_domains": ["legal_but_no_entities"],
        "guest_excluded_areas": [empty_area.id, "missing_area"],
        "guest_control_excluded_labels": [empty_label.label_id, "missing_label"],
    }
    initial = await command(admin, "get")
    await command(admin, "save_policy", revision=initial["revision"], config=config)
    inactive = await command(admin, "policy")
    assert inactive["policy_preview"] is True
    assert inactive["policy"]["readable_entity_count"] == 1
    assert inactive["unresolved_exclusions"] == ["light.missing", "missing_area", "missing_label"]
    private = await command(guest, "policy")
    assert "policy_preview" not in private and "unresolved_exclusions" not in private
    assert private["policy"]["readable_entity_count"] is None
    assert agent._guest_mode.schedule is None

    await command(admin, "update", active_from="2099-01-01T10:00:00Z", indefinite=True)
    scheduled = await command(admin, "details")
    assert scheduled["policy_preview"] and scheduled["policy"] == inactive["policy"]
    assert agent._guest_mode.status()["scheduled"]
    await command(admin, "update", indefinite=True)
    active = await command(admin, "policy")
    assert active["policy_preview"] is False
    assert active["policy"] == {**inactive["policy"], "active": True}
    saved = await command(admin, "get")
    assert set(saved["config"]["guest_excluded_entities"]) == set(config["guest_excluded_entities"])


async def test_guest_policy_can_repair_equal_valued_unsupported_version(hass, hass_ws_client):
    from custom_components.extended_openai_conversation_responses.agent_config import (
        GUEST_V2_FIELDS, agent_config_defaults,
    )
    from tests_real_ha.test_management_backend_acceptance import _admin_client, _management_call

    fields = {key: value for key, value in agent_config_defaults().items() if key in GUEST_V2_FIELDS}
    agent = await _agent(hass, **{**fields, "guest_policy_version": 2.0})
    client = await _admin_client(hass, hass_ws_client)

    async def command(action, **payload):
        return await _management_call(client, entry=agent.entry, section="guest_mode", action=action, **payload)

    before = await command("get")
    assert before["legacy_policy"]
    assert "unsupported" in before["migration_notice"]
    await command("save_policy", revision=before["revision"], config=fields)
    assert type(agent.subentry.data["guest_policy_version"]) is int
    repaired = await command("get")
    assert not repaired["legacy_policy"]
    assert repaired["revision"] != before["revision"]


@pytest.mark.parametrize("phase", ["revision", "projection", "encode"])
async def test_guest_policy_write_retains_committed_evidence_over_websocket(
    hass, hass_ws_client, monkeypatch, phase
):
    from custom_components.extended_openai_conversation_responses import (
        function_yaml, management_datetime, management_ui,
    )
    from tests_real_ha.test_management_backend_acceptance import _admin_client, _management_response

    agent = await _agent(hass, guest_policy_version=2)
    client = await _admin_client(hass, hass_ws_client)

    async def command(action, **fields):
        return await _management_response(client, entry=agent.entry, section="guest_mode", action=action, **fields)

    def fail(*args, **kwargs):
        raise RuntimeError("Injected response failure")

    initial = (await command("get"))["result"]
    target, name = {
        "revision": (management_ui, "saved_agent_config_revision"),
        "projection": (management_datetime, "project_management_dates"),
        "encode": (function_yaml, "management_function_response"),
    }[phase]
    with monkeypatch.context() as fault:
        fault.setattr(target, name, fail)
        reply = await command("save_policy", revision=initial["revision"], config={"guest_web_search": True})
    if phase == "projection":
        assert reply["success"] and reply["result"]["config"]["guest_web_search"] is True
    else:
        assert reply["error"]["code"] == "eoai_mutation_committed"
    saved = (await command("get"))["result"]
    assert saved["config"]["guest_web_search"] is True
    assert saved["revision"] != initial["revision"]


@pytest.mark.parametrize("selector", ["light.private", ["light.private", 42]])
async def test_unrelated_guest_edit_cannot_overwrite_damaged_exclusion(
    hass, hass_ws_client, selector
):
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_call,
        _management_response,
    )

    agent = await _agent(hass, guest_policy_version=2, guest_excluded_entities=selector)
    client = await _admin_client(hass, hass_ws_client)
    target = {"entry": agent.entry, "section": "guest_mode"}
    before = await _management_call(client, action="get", **target)
    response = await _management_response(
        client,
        action="save_policy",
        revision=before["revision"],
        config={**before["config"], "guest_web_search": True},
        **target,
    )
    assert not response["success"]
    assert "replacement for every damaged field" in response["error"]["message"]
    assert agent.subentry.data["guest_excluded_entities"] == selector
    assert (await _management_call(client, action="get", **target))["revision"] == before["revision"]


async def test_guest_policy_requires_deliberate_repair_of_all_damaged_fields(
    hass, hass_ws_client
):
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_call,
        _management_response,
    )

    damaged = {
        "guest_excluded_entities": "light.private",
        "guest_control_excluded_entities": [42, "light.read_only", "not an entity"],
        "guest_separate_control_restrictions": "false",
    }
    agent = await _agent(hass, guest_policy_version=2, **damaged)
    client = await _admin_client(hass, hass_ws_client)
    for entity in ("light.private", "light.read_only", "light.public"):
        hass.states.async_set(entity, "on")
        async_expose_entity(hass, conversation.DOMAIN, entity, True)

    async def command(action, **payload):
        return await _management_call(
            client, entry=agent.entry, section="guest_mode", action=action, **payload
        )

    await command("update", indefinite=True)
    before = await command("get")
    assert set(before["policy_repair"]) == damaged.keys()
    assert before["config"]["guest_excluded_entities"] == ["light.private"]
    assert before["config"]["guest_control_excluded_entities"] == ["light.read_only"]
    assert before["config"]["guest_separate_control_restrictions"] is True
    for section, action, confirm, config in (
        ("guest_mode", "save_policy", False, {**before["config"], "guest_web_search": True}),
        ("guest_mode", "save_policy", True, {"guest_web_search": True}),
        ("configuration", "update", False, before["config"]),
        ("guest_mode", "save_policy", True, {**before["config"], "guest_excluded_entities": ["invalid"]}),
    ):
        response = await _management_response(
            client, entry=agent.entry, section=section, action=action,
            revision=before["revision"], config=config, confirm=confirm,
        )
        assert not response["success"]
        assert ("invalid Guest exclusion selector" if config.get("guest_excluded_entities") == ["invalid"]
                else "replacement for every damaged field") in response["error"]["message"]
        assert {field: agent.subentry.data[field] for field in damaged} == damaged
        assert (await command("policy"))["policy"]["readable_entity_count"] == 0

    await command("save_policy", revision=before["revision"], config=before["config"], confirm=True)
    saved = await command("get")
    assert "policy_repair" not in saved
    assert saved["revision"] != before["revision"]
    policy = (await command("policy"))["policy"]
    assert policy["readable_entity_count"] == 2
    assert policy["controllable_entity_count"] == 1


async def test_guest_migration_retires_damaged_legacy_only_after_valid_replacement(
    hass, hass_ws_client
):
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_call,
        _management_response,
    )

    damaged = {"guest_readable_entities": "light.private", "guest_shared_memory_read": 1}
    agent = await _agent(hass, guest_readable_labels=["retained"], **damaged)
    client = await _admin_client(hass, hass_ws_client)

    async def command(action, section="guest_mode", **payload):
        return await _management_call(
            client, entry=agent.entry, section=section, action=action, **payload
        )

    before = await command("get")
    assert before["legacy_policy"]
    raw = dict(agent.subentry.data)
    for config in (
        {"guest_mode_enabled": False},
        {"guest_policy_version": 2, "guest_excluded_entities": ["light.private"]},
        {**before["config"], "guest_excluded_entities": "light.private"},
    ):
        response = await _management_response(
            client, entry=agent.entry, section="guest_mode", action="save_policy",
            revision=before["revision"], config=config,
        )
        assert not response["success"]
        assert agent.subentry.data == raw

    await command("save_policy", revision=before["revision"], config=before["config"])
    assert not (await command("get"))["legacy_policy"]
    assert damaged.keys().isdisjoint(agent.subentry.data)
    assert all(
        agent.subentry.data.get(key) == value
        for key, value in raw.items()
        if key not in damaged and key not in before["config"]
    )
    assert (await command("create", section="backup"))["document"]["agent"]


@pytest.mark.parametrize("permission", [1, "false"])
async def test_guest_activation_repair_runs_real_provider_admission(
    hass, hass_ws_client, permission
):
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_call,
        _management_response,
    )

    agent = await _agent(
        hass, chat_model="gpt-6-astra", reasoning_effort="low",
        guest_policy_version=2, guest_mode_enabled=permission,
    )
    client = await _admin_client(hass, hass_ws_client)

    async def command(action, **payload):
        return await _management_call(
            client, entry=agent.entry, section="guest_mode", action=action, **payload
        )

    before = await command("get")
    assert before["config"]["guest_mode_enabled"] is False
    assert request.build_provider_request_snapshot(
        agent.subentry.data, agent.entry.data
    ).api_mode == API_MODE_CHAT_COMPLETIONS
    tools = request.assemble_integration_function_tools(
        agent.subentry.data, set(), memory_scope_available=False,
        temporary_scope_available=False, knowledge_available=False,
    )
    assert all(tool["function"]["type"] != "guest_mode" for tool in tools)
    with pytest.raises(RuntimeError, match="Guest Mode is unavailable"):
        await agent._async_execute_guest_mode_tool({})
    response = await _management_response(
        client, entry=agent.entry, section="guest_mode", action="save_policy",
        revision=before["revision"], config={"guest_mode_enabled": True},
    )
    assert not response["success"]
    assert "function" in response["error"]["message"].lower()
    assert type(agent.subentry.data["guest_mode_enabled"]) is type(permission)
    assert (await command("get"))["revision"] == before["revision"]

    await command("save_policy", revision=before["revision"], config={"guest_mode_enabled": False})
    assert agent.subentry.data["guest_mode_enabled"] is False
