"""Confirmed management requests exercise real HA and the SDK provider wire."""

import asyncio

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
)
from tests_real_ha.test_provider_wire_e2e import _agent, _chat_sse_text, _install_wire


@pytest.mark.parametrize("matched", [False, True])
async def test_live_rule_request_reaches_provider(hass, monkeypatch, matched):
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    if matched:
        await agent._request_rules.async_create(
            {
                "name": "AI route",
                "phrases": ["hello"],
                "match_type": "equals",
                "action_type": "model_routing",
                "action": {
                    "model": "gpt-5.6",
                    "scope": "request",
                    "continue_to_ai": True,
                },
            }
        )
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Live provider response")])
    owner = await hass.auth.async_create_user(
        "Live request admin", group_ids=["system-admin"]
    )
    result = await async_management_command(
        hass,
        owner.id,
        True,
        {
            "section": "request_rules",
            "action": "test",
            "confirm": True,
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "text": "hello",
        },
    )
    assert result["response"] == "Live provider response"
    assert result["conversation_id"]
    assert len(wire.requests) == 1


@pytest.mark.parametrize("executing", [False, True])
async def test_native_rule_edit_during_wait_keeps_original_outcome(
    hass, monkeypatch, executing
):
    from tests_real_ha.test_cross_feature_acceptance import _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local, _record_action

    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    wire = _install_wire(monkeypatch, agent, [])
    entered, release = asyncio.Event(), asyncio.Event()
    markers = []

    async def wait(_call):
        entered.set()
        await release.wait()

    async def record(call):
        markers.append(call.data["message"])

    hass.services.async_register("rule_probe", "wait", wait)
    hass.services.async_register("rule_probe", "record", record)
    original = await agent._request_rules.async_create(
        _local(
            [
                {"action": "rule_probe.wait"},
                _record_action("original marker"),
            ]
        )
    )
    other = await agent._request_rules.async_create(
        _local([_record_action("unrelated")], phrase="other")
    )
    pending = asyncio.create_task(_say(hass, agent, "run rule"))
    await asyncio.wait_for(entered.wait(), 5)
    target = original if executing else other
    await agent._request_rules.async_update(
        target["id"],
        {
            **target,
            "action": {
                **target["action"],
                "actions": [_record_action("replacement marker")],
                "success_response": "Future requests only",
            },
        },
    )
    release.set()
    result = await asyncio.wait_for(pending, 5)
    assert _speech(result) == "Done"
    assert markers == ["original marker"]
    assert wire.requests == []


async def _manage_rule_boundary(hass, agent, section, action, **fields):
    from custom_components.extended_openai_conversation_responses.management_ui import (
        persisted_config_projection,
    )

    revision = (
        agent._request_rules.revision()
        if section == "request_rules"
        else persisted_config_projection(agent.subentry).revision
    )
    return await async_management_command(
        hass,
        None,
        True,
        {
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "section": section,
            "action": action,
            "revision": revision,
            **fields,
        },
    )


@pytest.mark.parametrize(
    "selector,service",
    [
        ("action", "EXTENDED_OPENAI_CONVERSATION_RESPONSES.call_function"),
        ("service", "extended_openai_conversation_responses.CALL_FUNCTION"),
        ("service_template", "Extended_OpenAI_Conversation_Responses.Call_Function"),
    ],
)
@pytest.mark.parametrize("payload", ["data", "data_template", "mixed"])
async def test_mixed_case_function_dependency_lifecycle(
    hass, monkeypatch, selector, service, payload
):
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses import (
        request_rules as rr,
    )
    from custom_components.extended_openai_conversation_responses.request_rule_match_preview import (
        request_rule_match_preview,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests.test_request_rules import MemoryStore
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local

    tool = {
        "spec": {
            "name": "echo",
            "description": "Echo a value",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string", "minLength": 1}},
                "required": ["message"],
                "additionalProperties": False,
            },
        },
        "function": {
            "type": "template",
            "parse_result": True,
            "value_template": "{{ {'value': message} }}",
        },
    }
    agent = await _agent(hass, functions=[tool])
    # An invalid argument cannot bypass validation simply by changing service case.
    raw = _local([{selector: service, "data": {"function": "echo", "arguments": {}}}])
    with pytest.raises(HomeAssistantError, match="Missing required"):
        await _manage_rule_boundary(hass, agent, "request_rules", "create", rule=raw)
    call = {selector: service, "response_variable": "answer"}
    data = {
        "function": "echo",
        "arguments": {"message": "Keep This Case"},
    }
    if payload == "mixed":
        call.update(data={"function": "unused", "arguments": {}}, data_template=data)
    else:
        call[payload] = data
    await _manage_rule_boundary(
        hass,
        agent,
        "request_rules",
        "create",
        rule=_local([call, {"set_conversation_response": "Value {{ answer.result.value }}"}]),
    )
    rules = agent._request_rules
    snapshot = rules.snapshot()
    rule = snapshot["rules"][0]
    assert rules.function_references("echo") == [
        {"id": rule["id"], "name": rule["name"]}
    ]
    match = rules.match("run rule")
    assert request_rule_match_preview(match)["would_do"]["functions"] == [
        {"name": "echo"}
    ]
    assert _speech(await _say(hass, agent, "run rule")) == "Value Keep This Case"
    with pytest.raises(HomeAssistantError, match="Request Rules"):
        await _manage_rule_boundary(
            hass, agent, "tools", "delete", name="echo", confirm=True
        )
    renamed = deepcopy(tool)
    renamed["spec"]["name"] = "renamed_echo"
    result = await _manage_rule_boundary(
        hass, agent, "tools", "save", original_name="echo", tool=renamed
    )
    assert result["renamed_references"]["request_rules"] == 1
    assert not rules.function_references("echo")
    assert rules.function_references("renamed_echo")
    # Persisted reload sees the same reference and captured-result semantics.
    loaded = rr.RequestRules(MemoryStore(await rules.async_backup_data()))
    await loaded.async_initialize()
    assert not loaded._diagnostics
    assert loaded.function_references("renamed_echo")
    agent._request_rules = loaded
    assert _speech(await _say(hass, agent, "run rule")) == "Value Keep This Case"
    with pytest.raises(HomeAssistantError, match="Request Rules"):
        await _manage_rule_boundary(
            hass, agent, "tools", "delete", name="renamed_echo", confirm=True
        )


@pytest.mark.parametrize(
    "template", ["{amount}", "{{ amount }}", "{{ request.slots.amount }}"]
)
@pytest.mark.parametrize("array", [False, True])
async def test_inferred_object_rule_arguments_save_reload_and_execute(
    hass, monkeypatch, template, array
):
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses import (
        request_rules as rr,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests.test_request_rules import MemoryStore
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local

    values = {"dynamic": template, "fixed": 2}
    child = {
        "additionalProperties": {"type": "integer", "minimum": 1},
        "minProperties": 2,
    }
    if array:
        values, child = [values], {"items": child, "minItems": 1}
    tool = {
        "spec": {
            "name": "counts",
            "description": "Counts",
            "parameters": {
                "type": "object",
                "properties": {"values": child},
                "required": ["values"],
                "additionalProperties": False,
            },
        },
        "function": {
            "type": "template",
            "parse_result": True,
            "value_template": "{{ values }}",
        },
    }
    agent = await _agent(hass, functions=[tool])
    rule = _local(
        [
            {
                "action": "extended_openai_conversation_responses.CALL_FUNCTION",
                "data": {
                    "function": "counts",
                    "arguments": {"values": values},
                },
                "response_variable": "answer",
            },
            {"set_conversation_response": "Count {{ answer.result[0].dynamic }}" if array else "Count {{ answer.result.dynamic }}"},
        ],
        phrase="count {amount=1..9}",
        match_type="sentence_pattern",
    )
    invalid = deepcopy(rule)
    invalid_value = invalid["action"]["actions"][0]["data"]["arguments"]["values"]
    (invalid_value[0] if array else invalid_value)["fixed"] = 0
    with pytest.raises(HomeAssistantError, match="at least 1"):
        await _manage_rule_boundary(
            hass, agent, "request_rules", "create", rule=invalid
        )
    await _manage_rule_boundary(hass, agent, "request_rules", "create", rule=rule)
    loaded = rr.RequestRules(
        MemoryStore(await agent._request_rules.async_backup_data())
    )
    await loaded.async_initialize()
    assert not loaded._diagnostics
    agent._request_rules = loaded
    assert _speech(await _say(hass, agent, "count 3")) == "Count 3"


@pytest.mark.parametrize("bound", [True, False])
async def test_azure_rule_snapshot_reports_underlying_capability_model(hass, bound):
    from homeassistant.components import conversation
    from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry

    entry = _make_entry(
        include_ai_task=False,
        base_url="https://resource.openai.azure.com",
        data={"api_provider": "azure", "api_version": "2024-10-21"},
        conversation_options={
            "chat_model": "home-deployment" if bound else "gpt-4.1",
            "azure_model": "gpt-5.6" if bound else "",
            "reasoning_effort": "low" if bound else None,
            "api_mode": "responses",
            "functions": [],
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    result = await _manage_rule_boundary(hass, agent, "request_rules", "list")
    assert result["api_provider"] == "azure"
    assert result["effective_model"] == ("gpt-5.6" if bound else "gpt-4.1")
    assert result["azure_model"] == ("gpt-5.6" if bound else None)


@pytest.mark.parametrize("allowed", [False, True])
async def test_mixed_case_function_actions_preserve_guest_permissions(hass, allowed):
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.setup import async_setup_component
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local

    tool = {
        "spec": {
            "name": "public_switch",
            "description": "Switch",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            },
        },
        "function": {"type": "native", "name": "execute_service_single"},
    }
    agent = await _agent(
        hass,
        functions=[tool],
        guest_policy_version=2,
        guest_function_policy="custom",
        guest_allowed_function_names=["public_switch"] if allowed else [],
    )
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"public_switch": {}}}
    )
    await hass.async_block_till_done()
    entity_id = "input_boolean.public_switch"
    async_expose_entity(hass, "conversation", entity_id, True)
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": "EXTENDED_OPENAI_CONVERSATION_RESPONSES.CALL_FUNCTION",
                    "data": {
                        "function": "public_switch",
                        "arguments": {
                            "domain": "input_boolean",
                            "service": "turn_on",
                            "service_data": {"entity_id": entity_id},
                        },
                    },
                }
            ],
            success="Permitted action",
        )
    )
    await agent._guest_mode.async_update_trusted(indefinite=True)
    result = await _say(hass, agent, "run rule")
    assert (result.response.error_code is None) is allowed
    assert hass.states.get(entity_id).state == ("on" if allowed else "off")
    if allowed:
        assert _speech(result) == "Permitted action"


async def test_legacy_function_response_repair_through_registered_management(
    hass, hass_ws_client, monkeypatch
):
    from copy import deepcopy

    from homeassistant.components import conversation
    from tests_real_ha.test_cross_feature_acceptance import _agent, _provider, _say, _speech
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_response,
    )
    from tests_real_ha.test_request_rules_script_semantics import _local, _record_action

    hass.config.legacy_templates = False
    agent = await _agent(
        hass,
        functions=[{
            "spec": {
                "name": "battery",
                "description": "Read a battery",
                "parameters": {"type": "object", "properties": {}},
            },
            "function": {
                "type": "template",
                "parse_result": True,
                "value_template": "{{ {'level': 62} }}",
            },
        }],
    )
    entry = agent.entry
    authored = [
        _record_action("before"),
        {
            "action": "extended_openai_conversation_responses.call_function",
            "data": {"function": "battery", "arguments": {}},
            "response_variable": "reading",
        },
        {"set_conversation_response": "Battery {{ reading.result.result.level }}"},
    ]
    old = _local(authored, success="Done")
    old.update(id="legacy")
    await agent._request_rules.async_replace_backup({"rules": [old]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry.entry_id)
    wire = _provider(monkeypatch, agent, [])
    effects = []

    async def record(call):
        effects.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    old_result = await _say(hass, agent, "run rule")
    assert "Function response format changed." in _speech(old_result, successful=False)
    assert effects == []
    assert wire == []

    manager = agent._request_rules
    saved = manager.rule_snapshot("legacy")
    assert saved["action"]["actions"] == authored
    repaired = deepcopy(saved)
    repaired["action"]["actions"][2]["set_conversation_response"] = "Battery {{ reading.result.level }}"
    client = await _admin_client(hass, hass_ws_client)
    request = {
        "entry": entry, "section": "request_rules", "action": "update",
        "rule_id": "legacy", "rule": repaired, "revision": manager.revision(),
    }
    denied = await _management_response(client, **request)
    assert not denied["success"], denied
    assert "Function response format changed." in denied["error"]["message"]
    accepted = await _management_response(client, **request, confirm=True)
    assert accepted["success"], accepted
    assert accepted["result"]["diagnostics"] == {}
    assert _speech(await _say(hass, agent, "run rule")) == "Battery 62"
    assert effects == ["before"]
    assert wire == []


async def test_legacy_dynamic_route_repair_through_registered_management(
    hass, hass_ws_client, monkeypatch
):
    from homeassistant.components import conversation
    from tests_real_ha.test_cross_feature_acceptance import _agent, _provider, _rule, _say, _speech
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _management_response,
    )

    agent = await _agent(hass)
    entry = agent.entry
    legacy = _rule(
        "model_routing",
        {"model": "{model}", "reasoning_effort": "high", "scope": "request", "continue_to_ai": True},
        match_type="sentence_pattern",
        phrase="deep think {question} with {model}",
    )
    legacy.update(id="old-route", ai_input_mode="capture", ai_input_capture="question")
    trigger = "deep think why the dishwasher smells with gpt-5.1"
    fallback = _rule(
        "model_routing",
        {"model": "gpt-5.6", "scope": "request", "continue_to_ai": True},
        phrase=trigger,
    )
    fallback.update(id="fallback", order=1)
    await agent._request_rules.async_replace_backup({"rules": [legacy, fallback]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry.entry_id)

    wire = _provider(monkeypatch, agent, ["A fixed route worked"])
    client = await _admin_client(hass, hass_ws_client)
    preview = await _management_response(
        client, entry=entry, section="request_rules", action="test_match", text=trigger
    )
    assert preview["success"], preview
    assert preview["result"]["would_do"]["needs_repair"]
    assert preview["result"]["would_do"]["provider_input"] == "none"
    assert "Captured routing choices were removed" in _speech(
        await _say(hass, agent, trigger), successful=False
    )
    assert wire == []

    manager = agent._request_rules
    saved = manager.rule_snapshot("old-route")
    assert saved["action"]["model"] == "{model}"
    repaired = {
        **saved,
        "phrases": ["deep think about {question}"],
        "action": {**saved["action"], "model": "gpt-5.1"},
    }
    response = await _management_response(
        client, entry=entry, section="request_rules", action="update",
        rule_id="old-route", rule=repaired, revision=manager.revision(),
    )
    assert response["success"], response
    assert response["result"]["diagnostics"] == {}
    result = await _say(hass, agent, "deep think about why the dishwasher smells")
    assert _speech(result) == "A fixed route worked"
    assert len(wire) == 1
    assert wire[0]["model"] == "gpt-5.1"
    assert wire[0]["reasoning_effort"] == "high"
    assert [msg["content"] for msg in wire[0]["messages"] if msg["role"] == "user"] == [
        "why the dishwasher smells"
    ]


async def test_native_group_enable_then_call_has_management_admission(
    hass, monkeypatch
):
    from homeassistant.components import conversation
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local

    tool = {
        "spec": {
            "name": "echo",
            "description": "Echo a value",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "value_template": "{{ 'Function ran' }}"},
    }
    group = {
        "id": "local-tools",
        "name": "Local tools",
        "description": "Enable before calling",
        "enabled": False,
        "loading_mode": "on_demand",
        "functions": ["echo"],
    }
    agent = await _agent(hass, functions=[tool], function_groups=[group])
    wire = _install_wire(monkeypatch, agent, [])
    target = {
        "config_entry": agent.entry.entry_id,
        "agent_id": agent.subentry.subentry_id,
        "function_groups": [group["id"]],
    }
    enable = {"action": f"{DOMAIN}.enable_function_groups", "data": target}
    disable = {"action": f"{DOMAIN}.disable_function_groups", "data": target}
    call = {
        "action": f"{DOMAIN}.call_function",
        "data": {"function": "echo", "arguments": {}},
        "response_variable": "answer",
    }
    respond = {"set_conversation_response": "{{ answer.result }}"}

    async def create(*actions):
        return await _manage_rule_boundary(
            hass, agent, "request_rules", "create", rule=_local(list(actions))
        )

    # Exercise HA independently of the Management admission decision.
    rule = await agent._request_rules.async_create(
        _local([enable, call, respond, disable])
    )
    assert _speech(await _say(hass, agent, "run rule")) == "Function ran"
    await agent._request_rules.async_delete(rule["id"])
    assert agent.subentry.data["function_groups"][0]["enabled"] is False
    for sequence in (
        [call],
        [call, enable],
        [{**enable, "enabled": False}, call],
        [{**enable, "continue_on_error": True}, call],
        [{**enable, "data": {**target, "agent_id": "another-agent"}}, call],
        [{"if": "{{ false }}", "then": [enable]}, call],
        [enable, disable, call],
        [enable, {"if": "{{ true }}", "then": [disable]}, call],
    ):
        with pytest.raises(HomeAssistantError, match="Function Group.*disabled"):
            await create(*sequence)

    skipped = await create({"enabled": False, "sequence": [call, respond]})
    assert _speech(await _say(hass, agent, "run rule")) == "Done"
    await agent._request_rules.async_delete(skipped["rule"]["id"])

    saved = await create(enable, {"if": "{{ true }}", "then": [call, respond]}, disable)
    duplicated = await _manage_rule_boundary(
        hass, agent, "request_rules", "duplicate", rule_id=saved["rule"]["id"]
    )
    assert duplicated["rule"]["enabled"]
    await hass.auth.async_create_user("Owner", group_ids=["system-admin"])
    member = await hass.auth.async_create_user("Regular user", group_ids=["system-users"])
    assert not member.is_admin
    denied = await conversation.async_converse(
        hass=hass,
        text="run rule",
        conversation_id=None,
        context=Context(user_id=member.id),
        language="en",
        agent_id=agent.entry.entry_id,
    )
    assert _speech(denied, successful=False) == "Failed safely"
    assert agent.subentry.data["function_groups"][0]["enabled"] is False
    assert _speech(await _say(hass, agent, "run rule")) == "Function ran"
    assert agent.subentry.data["function_groups"][0]["enabled"] is False
    assert not wire.requests


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_completed_native_rule_owns_independently_cancelled_cleanup(
    hass, monkeypatch, cancel_request
):
    from homeassistant.helpers.script import Script

    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_request_rules_script_semantics import _local, _record_action

    agent = await _agent(hass)
    wire = _install_wire(monkeypatch, agent, [])
    effects = []
    unloaded, release = asyncio.Event(), asyncio.Event()
    real_unload = Script.async_unload

    async def record(call):
        effects.append(call.data["message"])

    async def unload(script):
        await real_unload(script)
        unloaded.set()
        await release.wait()
        raise asyncio.CancelledError("independent cleanup cancellation")

    hass.services.async_register("rule_probe", "record", record)
    await agent._request_rules.async_create(_local([_record_action("once")]))
    monkeypatch.setattr(Script, "async_unload", unload)
    request = asyncio.create_task(_say(hass, agent, "run rule"))
    try:
        await asyncio.wait_for(unloaded.wait(), 5)
        if cancel_request:
            request.cancel("public request cancellation")
            await asyncio.sleep(0)
            assert not request.done()
        release.set()
        if cancel_request:
            with pytest.raises(
                asyncio.CancelledError, match="public request cancellation"
            ):
                await request
        else:
            assert _speech(await request) == "Done"
        assert effects == ["once"]
        assert not wire.requests
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)


@pytest.mark.parametrize("inactive", ["action", "rule"])
@pytest.mark.parametrize("operation", ["restore", "edit_tool"])
async def test_retained_inactive_function_arguments_can_round_trip(
    hass, inactive, operation
):
    from copy import deepcopy

    from homeassistant.exceptions import HomeAssistantError

    from custom_components.extended_openai_conversation_responses import (
        backup,
        transfer,
    )
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
        update_live_subentry,
    )
    from custom_components.extended_openai_conversation_responses.request_rules import (
        async_get_request_rules,
    )
    from tests_real_ha.test_cross_feature_acceptance import _agent
    from tests_real_ha.test_request_rules_script_semantics import _local

    tool = {
        "spec": {
            "name": "echo",
            "description": "Echo a value",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "value_template": "{{ 'done' }}"},
    }
    changed_tool = deepcopy(tool)
    changed_tool["spec"]["parameters"] = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": ["count"],
    }
    agent = await _agent(
        hass, functions=[changed_tool if inactive == "action" else tool]
    )
    context = agent.entry, agent.subentry
    call = {
        "action": f"{DOMAIN}.call_function",
        "data": {"function": "echo", "arguments": {}},
    }
    candidate = _local(
        [{"enabled": False, "sequence": [call]}] if inactive == "action" else [call]
    )

    async def rule_command(action, **fields):
        rules = await async_get_request_rules(
            hass, agent.entry.entry_id, agent.subentry.subentry_id
        )
        return await _manage_rule_boundary(
            hass, agent, "request_rules", action, revision=rules.revision(), **fields
        )

    rule = (await rule_command("create", rule=candidate))["rule"]
    rule_id = rule["id"]
    if inactive == "rule":
        # An independently changed schema made the retained arguments stale.
        entry, subentry = context
        update_live_subentry(
            hass, entry, subentry, data={**subentry.data, "functions": [changed_tool]}
        )
        rule = (await rule_command("update", rule_id=rule_id, rule={"enabled": False}))[
            "rule"
        ]
        assert rule["enabled"] is False
        with pytest.raises(HomeAssistantError, match="Missing required"):
            await rule_command(
                "update", rule_id=rule_id, rule={**candidate, "enabled": False}
            )

    if operation == "restore":
        snapshot = await backup.async_collect_backup_snapshot(hass, *context)
        document = backup.finalize_backup_snapshot(snapshot)["document"]
        await rule_command("delete", rule_id=rule_id, confirm=True)
        result = await transfer.async_restore_transfer(
            hass, *context, document, sections=[transfer.SECTION_REQUEST_RULES]
        )
        assert result["status"] == "restored"
    else:
        await _manage_rule_boundary(
            hass,
            agent,
            "tools",
            "save",
            tool={**tool, "spec": {**tool["spec"], "name": "unrelated"}},
        )

    rules = await async_get_request_rules(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    assert rules.rule_snapshot(rule_id) == rule
    assert [ref["id"] for ref in rules.function_references("echo")] == [rule_id]
    with pytest.raises(HomeAssistantError, match="Request Rules"):
        await _manage_rule_boundary(
            hass, agent, "tools", "delete", name="echo", confirm=True
        )
    reactivation = deepcopy(candidate)
    if inactive == "action":
        reactivation["action"]["actions"][0]["enabled"] = True
    else:
        reactivation["enabled"] = True

    with pytest.raises(HomeAssistantError, match="Missing required"):
        await rule_command(
            "update",
            rule_id=rule_id,
            rule=reactivation if inactive == "action" else {"enabled": True},
        )
    assert rules.rule_snapshot(rule_id) == rule
    steps = reactivation["action"]["actions"]
    call = steps[0]["sequence"][0] if inactive == "action" else steps[0]
    call["data"]["arguments"]["count"] = 1
    assert (await rule_command("update", rule_id=rule_id, rule=reactivation))["rule"][
        "enabled"
    ]
