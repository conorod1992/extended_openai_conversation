"""Action failures stop real rules and finalize local runs accurately."""

import asyncio
import json
import logging
import os
import shlex
import subprocess
import sys

import pytest
from pytest_homeassistant_custom_component.common import MockUser
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    conversation as conversation_owner,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_ENABLED,
    CONF_FUNCTION_TOOLS,
    DOMAIN,
    EVENT_CONVERSATION_FINISHED,
    SERVICE_CALL_FUNCTION,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    scheduled_action_local_time,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EffectOutcomeUnknown,
)
from custom_components.extended_openai_conversation_responses.functions import (
    BashFunction,
)
from custom_components.extended_openai_conversation_responses.ha_schema import (
    schema_for_ha,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    CONF_LOCAL_INTENTS_ENABLED,
    LocalIntentResult,
)
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent
from tests_real_ha.test_cross_feature_acceptance import (
    _agent,
    _provider,
    _rule,
    _speech,
)
from tests_real_ha.test_entry_point_contract_matrix import _contract_agent, _management
from tests_real_ha.test_provider_input_history import _transport
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _responses_sse_text,
    _responses_sse_tool_call,
)
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401


def _python_command(code):
    arguments = [sys.executable, "-c", code]
    return (
        subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)
    )


def _bash_step(directory, code):
    return {
        "type": "bash",
        "command": _python_command(code),
        "cwd": str(directory),
        "allow_unsafe_shell": True,
        "restrict_to_workspace": False,
    }


def _bash_workflow(directory, outcome):
    first = _bash_step(directory, "print('prepared')")
    if outcome == "timeout":
        first = _bash_step(
            directory,
            "from pathlib import Path; Path('first.txt').write_text('applied'); import time; time.sleep(5)",
        )
    elif outcome == "launch":
        first["cwd"] = str(directory / "missing-directory")
    elif outcome == "nonzero":
        first["command"] = _python_command("import sys; sys.exit(7)")
    elif outcome == "business":
        first = {
            "type": "template",
            "value_template": "{{ {'error': 'application data'} }}",
            "parse_result": True,
        }
    return {
        "type": "composite",
        "sequence": [
            first,
            _bash_step(
                directory,
                "from pathlib import Path; Path('later.txt').write_text('executed'); print('published')",
            ),
        ],
    }


@pytest.mark.parametrize("route", ["model", "rule"])
@pytest.mark.parametrize(
    "outcome", ["timeout", "launch", "success", "nonzero", "business"]
)
async def test_saved_bash_composite_stops_later_step_only_on_execution_failure(
    hass, tmp_path, route, outcome
):
    implementation = _bash_workflow(tmp_path, outcome)
    tool = {
        "spec": {
            "name": "bash_workflow",
            "description": "Prepare then publish",
            "parameters": {
                "type": "object",
                "properties": {"timeout": {"type": "number"}},
                "required": ["timeout"],
            },
        },
        "function": implementation,
    }
    agent = await _contract_agent(
        hass, memory_mode="off", function_tool_error_recovery=False
    )
    command = await _management(hass, agent)
    current = await command("get")
    saved = await command(
        "save", config={"functions": [tool]}, revision=current["revision"]
    )
    assert saved["valid"], saved
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, agent.entry.entry_id)
    failed = outcome in {"timeout", "launch"}
    if route == "rule":
        await agent._request_rules.async_create(
            _rule(
                "local_action",
                {
                    "actions": [
                        {
                            "type": "function",
                            "function": "bash_workflow",
                            "arguments": {"timeout": 1},
                        }
                    ],
                    "success_response": "Published",
                    "failure_response": "Preparation failed",
                },
                phrase="run workflow",
            )
        )
        replies = []
    else:
        replies = [
            _chat_sse_tool_call("bash-workflow-call", "bash_workflow", {"timeout": 1}),
        ]
        if outcome != "timeout":
            replies.append(_chat_sse_text("Stopped" if failed else "Published"))
    async with _transport(agent.entry, replies) as wire:
        result = await _authenticated_say(hass, agent, "run workflow", is_admin=True)
        wire.assert_complete(len(replies))
    assert (tmp_path / "later.txt").exists() is (not failed)
    if outcome == "timeout":
        assert (tmp_path / "first.txt").read_text() == "applied"
        assert "may have taken effect" in _speech(result, successful=False)
        assert not agent._usage.runs[-1].successful
    elif route == "rule":
        assert _speech(result, successful=not failed) == (
            "Preparation failed" if failed else "Published"
        )
        assert agent._usage.runs[-1].successful is (not failed)
    else:
        assert _speech(result) == ("Stopped" if failed else "Published")
        output = next(
            json.loads(item["content"])
            for item in wire.requests[1]["body"]["messages"]
            if item.get("role") == "tool"
        )
        if failed:
            assert output["result"]["status"] == "error", output
            assert output["result"]["error"]
            assert "published" not in str(output)
            assert output["result"]["error"] == "Function execution failed. Check the tool configuration and permissions."
            assert "missing-directory" not in str(output)
        else:
            assert output["result"]["exit_code"] == 0
            assert "published" in output["result"]["stdout"]


@pytest.mark.parametrize("outcome", ["timeout", "launch"])
async def test_direct_bash_execution_failure_keeps_legacy_error_response(
    hass, tmp_path, outcome
):
    function = BashFunction()
    config = function.validate_schema(_bash_workflow(tmp_path, outcome)["sequence"][0])
    if outcome == "timeout":
        with pytest.raises(EffectOutcomeUnknown, match="may have taken effect"):
            await function.execute(hass, config, {"timeout": 1}, None, [])
        assert (tmp_path / "first.txt").read_text() == "applied"
    else:
        result = await function.execute(hass, config, {"timeout": 1}, None, [])
        assert set(result) == {"error"}
        assert "missing-directory" in result["error"]


async def test_origin_only_builtin_broadcast_is_handled_failure(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses.const import (
        SERVICE_PROCESS,
    )
    from custom_components.extended_openai_conversation_responses.intercom import (
        ANNOUNCE_FEATURE,
        async_get_intercom,
    )
    from homeassistant.const import ATTR_FRIENDLY_NAME, ATTR_SUPPORTED_FEATURES
    from homeassistant.helpers import area_registry as ar, entity_registry as er
    from tests_real_ha.test_service_registry_acceptance import (
        _conversation_entity_id,
        _response_service_call,
    )

    agent = await _agent(
        hass, **{CONF_LOCAL_INTENTS_ENABLED: True, CONF_ARCHIVE_ENABLED: True}
    )
    sent = _provider(monkeypatch, agent, ["Unexpected fallback"])
    manager = await async_get_intercom(hass)
    await manager.async_set_enabled(True)
    area = ar.async_get(hass).async_create("Kitchen")
    satellite = er.async_get(hass).async_get_or_create(
        "assist_satellite", "audit_probe", "kitchen"
    )
    er.async_get(hass).async_update_entity(satellite.entity_id, area_id=area.id)
    hass.states.async_set(
        satellite.entity_id,
        "responding",
        {
            ATTR_FRIENDLY_NAME: "Kitchen Voice",
            ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE,
        },
    )
    user = MockUser(id="broadcast-user", name="Broadcast User")
    user.add_to_hass(hass)
    finished = []
    hass.bus.async_listen(EVENT_CONVERSATION_FINISHED, finished.append)
    result = await _response_service_call(
        hass,
        SERVICE_PROCESS,
        {
            "text": "broadcast dinner is ready",
            "agent_id": _conversation_entity_id(hass, agent.entry),
            "satellite_id": satellite.entity_id,
            "language": "en",
        },
        user_id=user.id,
    )
    await hass.async_block_till_done()
    assert result["successful"] is False
    assert "No matching announcement-capable" in str(result)
    assert "Unexpected fallback" not in str(result)
    assert sent == []
    assert manager.history() == []
    assert len(agent._usage.runs) == 1
    assert agent._usage.runs[0].successful is False
    assert len(finished) == 1
    assert finished[0].data["status"] == "error"
    assert finished[0].data["handled_locally"] is True
    turns = [turn for values in agent._archive._turns.values() for turn in values]
    assert len(turns) == 1
    assert turns[0].successful is False


async def test_public_rule_repeat_count_keeps_rendered_value_private(
    hass, monkeypatch, caplog
):
    secret = "FABRICATED-RULE-SECRET-repeat-count-42"
    hass.states.async_set("sensor.private_repeat_input", secret)
    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, ["Unexpected fallback"])
    await agent._request_rules.async_create(
        _rule(
            "local_action",
            {
                "actions": [
                    {
                        "repeat": {
                            "count": "{{ states('sensor.private_repeat_input') }}",
                            "sequence": [{"delay": {"milliseconds": 0}}],
                        }
                    }
                ],
                "success_response": "Done",
                "failure_response": "Failed safely",
            },
            phrase="run rule",
        )
    )
    caplog.clear()
    result = await _authenticated_say(hass, agent, "run rule", is_admin=True)
    await hass.async_block_till_done()
    assert _speech(result, successful=False) == "Failed safely"
    assert not sent
    assert secret not in caplog.text
    assert any(
        record.levelno >= logging.ERROR
        and "EOAI private script diagnostic" in record.getMessage()
        for record in caplog.records
    )


async def _authenticated_say(hass, agent, text, *, is_admin=False):
    if is_admin:
        user = await hass.auth.async_create_user(
            "Action Admin", group_ids=[GROUP_ID_ADMIN]
        )
    else:
        user = MockUser(id="action-user", name="Action User")
        user.add_to_hass(hass)
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=None,
        context=Context(user_id=user.id),
        language="en",
        agent_id=agent.entry.entry_id,
    )


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
@pytest.mark.parametrize(
    "effect", ["service", "memory", "schedule", "schedule_uncertain"]
)
async def test_assist_reports_lost_effect_acknowledgements(
    hass, monkeypatch, api_mode, effect, caplog
):
    """Use the public Assist result and independent service/Store observations."""
    effects = []

    async def apply_action(call):
        effects.append(call.data["entity_id"])
        raise HomeAssistantError("Private service acknowledgement failed")

    hass.services.async_register("light", "toggle", apply_action)
    hass.states.async_set("light.ack_probe", "off")
    async_expose_entity(hass, "conversation", "light.ack_probe", True)
    function = {
        "spec": {
            "name": "ack_probe",
            "description": "Toggle the test light",
            "parameters": {
                "type": "object",
                "properties": {
                    "domain": {"type": "string"},
                    "service": {"type": "string"},
                    "entity_id": {"type": "string"},
                    "delay": {
                        "type": "object",
                        "properties": {"seconds": {"type": "number"}},
                    },
                },
            },
        },
        "function": {"type": "native", "name": "execute_service_single"},
    }
    agent = await _contract_agent(
        hass, api_mode=api_mode, functions=[function], memory_mode="automatic"
    )
    owner = await hass.auth.async_create_user(
        "Acknowledgement owner", group_ids=[GROUP_ID_ADMIN]
    )
    scheduler = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    scheduled = effect in {"schedule", "schedule_uncertain"}
    tool_name = "ack_probe"
    arguments = {"domain": "light", "service": "toggle", "entity_id": "light.ack_probe"}
    if effect == "memory":
        tool_name = "memory_add"
        arguments = {
            "content": "My bicycle is blue",
            "category": "personal",
            "source": "explicit",
            "intent": "user_request",
        }
    elif scheduled:
        arguments["delay"] = {"seconds": 900}

    writes = 0
    if scheduled or effect == "memory":
        store = agent._memory._storage if effect == "memory" else scheduler._store
        save = store.async_save

        async def commit_then_lose_ack(data):
            nonlocal writes
            writes += 1
            await save(data)
            if effect != "schedule" or writes == 1:
                raise OSError("Private Store acknowledgement failed")

        monkeypatch.setattr(store, "async_save", commit_then_lose_ack)

    responses = api_mode == "responses"
    tool_frame = _responses_sse_tool_call if responses else _chat_sse_tool_call
    text_frame = _responses_sse_text if responses else _chat_sse_text
    replies = [tool_frame("effect-ack", tool_name, arguments)]
    if effect == "schedule":
        replies.append(text_frame("Scheduled the action"))
    async with _transport(agent.entry, replies) as wire:
        result = await conversation.async_converse(
            hass=hass,
            text="Please perform this action",
            agent_id=agent.entry.entry_id,
            conversation_id=None,
            context=Context(user_id=owner.id),
            language="en",
        )
        wire.assert_complete(len(replies))
        if scheduled:
            assert writes == 2
            stored = await scheduler._store.async_load()
            assert len(stored["calls"]) == 1
            assert [
                record.as_dict() for record in scheduler._records.values()
            ] == stored["calls"]
        if effect == "schedule":
            assert _speech(result) == "Scheduled the action"
            body = wire.requests[1]["body"]
            if responses:
                result_payload = next(
                    item["output"]
                    for item in body["input"]
                    if item["type"] == "function_call_output"
                    and item["call_id"] == "effect-ack"
                )
            else:
                result_payload = next(
                    item["content"]
                    for item in body["messages"]
                    if item.get("tool_call_id") == "effect-ack"
                )
            assert json.loads(result_payload) == {
                "result": "Scheduled",
                "action_id": stored["calls"][0]["call_id"],
                "scheduled_at": stored["calls"][0]["due_at"],
                "scheduled_at_local": scheduled_action_local_time(
                    hass, stored["calls"][0]["due_at"]
                ),
            }
        else:
            assert "may have taken effect" in _speech(result, successful=False)

    assert len(effects) == int(effect == "service")
    if effect == "service":
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.name.startswith("custom_components.extended_openai_conversation_responses.")
            and record.levelno >= 30
        ]
        assert len(warnings) == 1
        assert "may have taken effect" in warnings[0]
        assert "Check the result" in warnings[0]
        assert "Private service acknowledgement" not in warnings[0]
    if effect == "memory":
        persisted = await agent._memory._storage.async_load()
        assert [item["content"] for item in persisted["memories"]] == [
            arguments["content"]
        ]
        assert [
            item.content for item in await agent._memory.async_list(owner.id)
        ] == [arguments["content"]]


@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
@pytest.mark.parametrize("after_dispatch", [False, True])
async def test_script_continue_on_error_preserves_uncertain_outcome(
    hass, api_mode, after_dispatch
):
    effects = []

    async def apply_action(call):
        effects.append("first")
        raise HomeAssistantError("Private acknowledgement failure")

    async def finish_action(call):
        effects.append("second")

    hass.services.async_register(
        "acceptance",
        "first",
        apply_action,
        schema=None
        if after_dispatch
        else schema_for_ha(vol.Schema({vol.Required("required"): str})),
    )
    hass.services.async_register("acceptance", "second", finish_action)
    function = {
        "spec": {
            "name": "script_ack_probe",
            "description": "Run the test sequence",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {
            "type": "script",
            "sequence": [
                {"action": "acceptance.first", "continue_on_error": True},
                {"action": "acceptance.second"},
            ],
        },
    }
    agent = await _contract_agent(hass, api_mode=api_mode, functions=[function])
    owner = await hass.auth.async_create_user(
        "Script acknowledgement owner", group_ids=[GROUP_ID_ADMIN]
    )
    tool_frame = (
        _responses_sse_tool_call if api_mode == "responses" else _chat_sse_tool_call
    )
    text_frame = _responses_sse_text if api_mode == "responses" else _chat_sse_text
    replies = [tool_frame("script-ack", "script_ack_probe", {})]
    if not after_dispatch:
        replies.append(text_frame("The script finished."))
    async with _transport(agent.entry, replies) as wire:
        result = await conversation.async_converse(
            hass=hass,
            text="Run the test sequence",
            agent_id=agent.entry.entry_id,
            conversation_id=None,
            context=Context(user_id=owner.id),
            language="en",
        )
        wire.assert_complete(len(replies))
        if after_dispatch:
            assert "may have taken effect" in _speech(result, successful=False)
        else:
            assert _speech(result) == "The script finished."
            assert "Success" in json.dumps(wire.requests[1]["body"])
    assert effects == (["first", "second"] if after_dispatch else ["second"])


@pytest.mark.parametrize("kind", ["raise", "error", "success", "unmatched"])
async def test_local_dispatch_has_one_accurate_run_and_completion(
    hass, monkeypatch, kind
):
    agent = await _agent(
        hass, **{CONF_LOCAL_INTENTS_ENABLED: True, CONF_ARCHIVE_ENABLED: True}
    )
    sent = _provider(monkeypatch, agent, ["Provider reply"])
    response = intent.IntentResponse(language="en")
    if kind == "error":
        response.async_set_error(
            intent.IntentResponseErrorCode.UNKNOWN, "Local failure"
        )
    else:
        response.async_set_speech("Local reply")

    async def handle(*args, **kwargs):
        await asyncio.sleep(0.02)
        if kind == "raise":
            raise HomeAssistantError("Local failure")
        return (
            None
            if kind == "unmatched"
            else LocalIntentResult(response=response, intent_name="AuditLocalIntent")
        )

    monkeypatch.setattr(conversation_owner, "async_try_handle_local_intent", handle)
    finished = []
    hass.bus.async_listen(EVENT_CONVERSATION_FINISHED, finished.append)
    result = await _authenticated_say(hass, agent, "test local handling")
    await hass.async_block_till_done()
    failed = kind in {"raise", "error"}
    assert bool(result.response.error_code) == failed
    if kind != "raise" and kind != "unmatched":
        assert result.response is response
    assert len(sent) == (1 if kind == "unmatched" else 0)
    assert len(agent._usage.runs) == 1
    run = agent._usage.runs[0]
    assert run.successful is not failed
    assert run.duration_ms >= 15
    turns = [turn for values in agent._archive._turns.values() for turn in values]
    assert len(turns) == 1
    assert turns[0].successful is not failed
    assert len(finished) == 1
    if failed:
        assert finished[0].data["status"] == "error"
        assert finished[0].data["handled_locally"] is True


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("composite", [False, True])
@pytest.mark.parametrize("backend", ["native", "file", "business"])
async def test_real_rule_stops_after_backend_failure(
    hass, monkeypatch, capture, composite, backend
):
    effects = []

    async def record(call):
        effects.append(call.data["marker"])

    async def fail(call):
        raise HomeAssistantError("Controlled service failure")

    hass.services.async_register("audit_probe", "record", record)
    hass.services.async_register("light", "turn_on", fail)
    hass.states.async_set("light.audit", "off")
    async_expose_entity(hass, "conversation", "light.audit", True)
    function = {
        "native": {"type": "native", "name": "execute_service"},
        "file": {"type": "read_file", "path": "missing-audit-file.txt"},
        "business": {
            "type": "template",
            "value_template": "{{ {'error': 'business value'} }}",
            "parse_result": True,
        },
    }[backend]
    if composite:
        function = {
            "type": "composite",
            "sequence": [
                function,
                {
                    "type": "script",
                    "sequence": [
                        {
                            "action": "audit_probe.record",
                            "data": {"marker": "inside_after"},
                        }
                    ],
                },
            ],
        }
    tool = {
        "spec": {
            "name": "audit_function",
            "description": "Audit action",
            "parameters": {
                "type": "object",
                "properties": {"list": {"type": "array", "items": {"type": "object"}}},
            },
        },
        "function": function,
    }
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    sent = _provider(monkeypatch, agent, ["Unexpected provider fallback"])
    arguments = (
        {
            "list": [
                {
                    "domain": "light",
                    "service": "turn_on",
                    "service_data": {"entity_id": "light.audit"},
                }
            ]
        }
        if backend == "native"
        else {}
    )
    action = {
        "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
        "data": {"function": "audit_function", "arguments": arguments},
    }
    if capture:
        action["response_variable"] = "captured"
    await agent._request_rules.async_create(
        _rule(
            "local_action",
            {
                "actions": [
                    {"action": "audit_probe.record", "data": {"marker": "before"}},
                    action,
                    {"action": "audit_probe.record", "data": {"marker": "after"}},
                ],
                "success_response": "Done",
                "failure_response": "Failed",
            },
            phrase="run audit",
        )
    )
    # The probe is a global service with no entity target, so its caller must
    # be allowed to authorize targetless actions. Restricted Script callers
    # are exercised separately by the user-permission acceptance tests.
    result = await _authenticated_say(hass, agent, "run audit", is_admin=True)
    assert _speech(result, successful=backend == "business") == (
        "Done" if backend == "business" else "Failed"
    )
    assert effects == (
        ["before", "inside_after", "after"]
        if composite and backend == "business"
        else ["before", "after"]
        if backend == "business"
        else ["before"]
    )
    assert len(agent._usage.runs) == 1
    assert agent._usage.runs[0].successful is (backend == "business")
    assert sent == []


@pytest.mark.parametrize("retry,blocked", [({"amount":1}, True), ({"ignored":"different"}, True), ({"amount":2}, False)])
async def test_rest_receipts_recover_rendered_defaults(hass, monkeypatch, retry, blocked):
    """Exercise real HA RestData and ChatLog at the failed-continuation boundary."""
    from tests.test_execution_http_audit_regressions import test_rest_recovery_matches_rendered_operation

    await test_rest_recovery_matches_rendered_operation(hass, monkeypatch, retry, blocked)


async def test_public_rest_default_retry_does_not_repeat_completed_post(hass, monkeypatch):
    """A real Assist request recovers a failed SDK continuation without another POST."""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from custom_components.extended_openai_conversation_responses.functions import web

    sent=[]
    class Session:
        @asynccontextmanager
        async def request(self, method, resource, **kwargs):
            sent.append((method, resource, kwargs.get("data")))
            yield SimpleNamespace(status=200, charset="utf-8", headers={"Content-Type":"text/plain"}, text=AsyncMock(return_value="ok"))
    monkeypatch.setattr(web, "_install_bounded_session", lambda _hass, data: setattr(data, "_session", Session()))
    tool={"spec":{"name":"dispense", "description":"Test rendered default receipt", "strict":False, "parameters":{"type":"object", "properties":{"amount":{"type":"integer"}}}},
          "function":{"type":"rest", "method":"POST", "resource":"https://example.invalid/dispense", "payload_template":"{{ amount | default(1) }}"}}
    agent=await _agent(hass, functions=[tool], function_tool_error_recovery=False)
    user=await hass.auth.async_create_user("REST replay admin", group_ids=[GROUP_ID_ADMIN])
    async def say(text, conversation_id=None):
        return await conversation.async_converse(hass=hass,text=text,conversation_id=conversation_id,context=Context(user_id=user.id),language="en",agent_id=agent.entry.entry_id)
    replies=[_chat_sse_tool_call("dispense-first", "dispense", {}), (500,{"error":{"message":"Continuation failed", "type":"server_error"}}), _chat_sse_tool_call("dispense-retry", "dispense", {"amount":1})]
    async with _transport(agent.entry, replies) as wire:
        failed=await say("Dispense once")
        assert failed.response.error_code is not None
        assert sent==[("POST", "https://example.invalid/dispense", "1")]
        recovered=await say("Retry",failed.conversation_id)
        assert recovered.response.error_code is not None
        assert sent==[("POST", "https://example.invalid/dispense", "1")]
        spec=wire.requests[0]["body"]["tools"][0]["function"]
        assert spec["strict"] is False
        wire.assert_complete(3)


@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
async def test_extreme_delay_is_correctable_on_the_provider_wire(hass, api_mode):
    """The failed validation yields model feedback and a corrected call can save."""
    tool = {
        "spec": {
            "name": "delayed_probe",
            "description": "Run a delayed acceptance probe.",
            "parameters": {
                "type": "object",
                "properties": {
                    "delay": {
                        "type": "object",
                        "properties": {"seconds": {"type": "number"}},
                    }
                },
            },
        },
        "function": {"type": "template", "value_template": "{{ 'done' }}"},
    }
    agent = await _contract_agent(
        hass, api_mode=api_mode, functions=[tool], function_tool_error_recovery=True
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    responses = api_mode == "responses"
    tool_frame = _responses_sse_tool_call if responses else _chat_sse_tool_call
    text_frame = _responses_sse_text if responses else _chat_sse_text
    async with _transport(
        agent.entry,
        [
            tool_frame(
                "extreme",
                "delayed_probe",
                {"delay": {"seconds": "1e-9999999999999999999999999999999"}},
            ),
            tool_frame("corrected", "delayed_probe", {"delay": {"seconds": 900}}),
            text_frame("Scheduled the probe."),
        ],
    ) as wire:
        result = await conversation.async_converse(
            hass=hass,
            text="Schedule the probe.",
            conversation_id=None,
            context=Context(),
            language="en",
            agent_id=agent.entry.entry_id,
        )
        assert _speech(result) == "Scheduled the probe."
        wire.assert_complete(3)

    def payload(index, call_id):
        body = wire.requests[index]["body"]
        return next(
            json.loads(item["output" if responses else "content"])
            for item in body["input" if responses else "messages"]
            if item.get("call_id" if responses else "tool_call_id") == call_id
            and (not responses or item["type"] == "function_call_output")
        )

    feedback = payload(1, "extreme")["result"]
    assert feedback["code"] == "invalid_arguments"
    assert feedback["stage"] == "pre_dispatch_validation"
    assert feedback["error"].startswith("Invalid Function Tool delay")
    [record] = manager._records.values()
    assert record.arguments == {"delay": {"seconds": 900}}
    assert payload(2, "corrected") == {
        "result": "Scheduled",
        "action_id": record.call_id,
        "scheduled_at": record.due_at,
        "scheduled_at_local": scheduled_action_local_time(hass, record.due_at),
    }


@pytest.mark.parametrize(
    ("api_mode", "streaming", "provider_fails_after_cancel"),
    [
        ("chat_completions", True, False),
        ("chat_completions", False, False),
        ("responses", True, False),
        ("responses", False, False),
        ("responses", True, True),
    ],
)
async def test_scheduled_action_followup_through_real_ha_and_provider_wire(
    hass, monkeypatch, api_mode, streaming, provider_fails_after_cancel
):
    """List a pending job, then cancel the listed ID on a follow-up."""
    from dataclasses import replace

    from homeassistant.helpers import llm

    from custom_components.extended_openai_conversation_responses import entity

    agent = await _contract_agent(hass, api_mode=api_mode, functions=[])
    user = await hass.auth.async_create_user(
        "Scheduled Actions owner", group_ids=[GROUP_ID_ADMIN]
    )
    context = Context(user_id=user.id)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    # Pending work remains manageable without a configured delay-capable tool.
    record = await manager.async_schedule(
        agent,
        "retired_function",
        {"private": "do not send"},
        llm.LLMContext(
            platform=DOMAIN,
            context=context,
            language=hass.config.language,
            assistant="conversation",
            device_id=None,
        ),
        execution_delay={"seconds": 900},
    )
    build = entity.build_provider_request_snapshot

    def with_streaming(*args, **kwargs):
        snapshot = build(*args, **kwargs)
        return replace(
            snapshot, api_kwargs={**snapshot.api_kwargs, "stream": streaming}
        )

    monkeypatch.setattr(entity, "build_provider_request_snapshot", with_streaming)
    responses = api_mode == "responses"
    tool_frame = _responses_sse_tool_call if responses else _chat_sse_tool_call
    text_frame = _responses_sse_text if responses else _chat_sse_text

    def wire_result(stream):
        if streaming or isinstance(stream, tuple):
            return stream
        frames = [
            json.loads(line.removeprefix(b"data: "))
            for line in stream.splitlines()
            if line.startswith(b"data: ") and line != b"data: [DONE]"
        ]
        if responses:
            return 200, next(
                frame["response"]
                for frame in frames
                if frame["type"] == "response.completed"
            )
        completion = frames[0]
        completion["object"] = "chat.completion"
        for choice in completion["choices"]:
            message = choice.pop("delta")
            for call in message.get("tool_calls", []):
                call.pop("index")
            choice["message"] = message
        return 200, completion

    async def ask(text, cid, frames):
        async with _transport(
            agent.entry, [wire_result(frame) for frame in frames]
        ) as wire:
            result = await conversation.async_converse(
                hass=hass,
                text=text,
                conversation_id=cid,
                context=context,
                language="en",
                agent_id=agent.entry.entry_id,
            )
            wire.assert_complete(2)
            for attempt in wire.requests:
                assert attempt["body"]["stream"] is streaming
            return result, wire.requests

    listed, requests = await ask(
        "What actions are scheduled?",
        None,
        [
            tool_frame("list-pending", "list_scheduled_actions", {}),
            text_frame("There is one action."),
        ],
    )
    assert _speech(listed) == "There is one action."
    schemas = requests[0]["body"]["tools"]
    names = {
        tool["name"] if responses else tool["function"]["name"] for tool in schemas
    }
    assert {"list_scheduled_actions", "cancel_scheduled_action"} <= names

    def result_from(request_list, call_id):
        body = request_list[1]["body"]
        text = next(
            item["output" if responses else "content"]
            for item in body["input" if responses else "messages"]
            if item.get("call_id" if responses else "tool_call_id") == call_id
            and (not responses or item["type"] == "function_call_output")
        )
        return json.loads(json.loads(text)["result"])

    listed_actions = result_from(requests, "list-pending")
    assert listed_actions == {
        "status": "ok",
        "actions": [
            {
                "action_id": record.call_id,
                "scheduled_at": record.due_at,
                "reference": record.call_id[:12],
                "scheduled_at_local": scheduled_action_local_time(hass, record.due_at),
                "created_at": record.created_at,
                "created_at_local": scheduled_action_local_time(hass, record.created_at),
                "description": "Function Tool: retired_function",
            }
        ],
    }

    cancelled, requests = await ask(
        "Cancel that action.",
        listed.conversation_id,
        [
            tool_frame(
                "cancel-pending",
                "cancel_scheduled_action",
                {"action_id": record.call_id},
            ),
            (
                (503, {"error": {"message": "provider unavailable", "type": "server_error"}})
                if provider_fails_after_cancel
                else text_frame("Cancelled.")
            ),
        ],
    )
    if provider_fails_after_cancel:
        assert cancelled.response.error_code is not None
    else:
        assert _speech(cancelled) == "Cancelled."
    assert result_from(requests, "cancel-pending") == {
        "status": "cancelled",
        "action_id": record.call_id,
    }
    assert (await manager._store.async_load())["calls"] == []
