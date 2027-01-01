"""An AI handoff is one turn, even though a Request Rule ran first."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from custom_components.extended_openai_conversation_responses import request_rules as rr
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from tests_real_ha.entity_service_probe import register_entity_service_probe
from tests_real_ha.test_assist_streaming_speech_processing import (
    _final_speech,
    _record_assist_tts,
    _run_recorded_assist,
    _speech_agent,
)
from tests_real_ha.test_provider_wire_e2e import (
    _ENTITY_ID,
    _TOOL_ARGUMENTS,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _replay_turn,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
)

PHRASE = "Toggle the hall lamp"
OTHER = "light.other"
FAULT = (503, {"error": {"message": "Service failure"}})
ACCEPTED = "Home Assistant accepted the command in the local rule."
BLOCKED = "I stopped the AI from repeating that command."
MODES = ["chat_completions", "responses"]


async def setup_rule(hass, mode, scenario):
    agent = await _speech_agent(hass, api_mode=mode)
    effects = []

    async def toggle(call):
        [entity_id] = call.data["entity_id"]
        old = hass.states.get(entity_id)
        value = "on" if old.state == "off" else "off"
        hass.states.async_set(entity_id, value, old.attributes, context=call.context)
        effects.append((entity_id, value))

    register_entity_service_probe(hass, "light", "toggle", toggle)
    for entity_id in (_ENTITY_ID, OTHER):
        hass.states.async_set(
            entity_id,
            "off",
            {"friendly_name": "Hall" if entity_id == _ENTITY_ID else "Other"},
        )
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    command = {
        "action": "homeassistant.toggle"
        if scenario == "local_generic"
        else "light.toggle",
        "target": {"entity_id": _ENTITY_ID},
    }
    actions = [command]
    if scenario == "disabled":
        command["enabled"] = False
    if scenario == "deliberate":
        actions.append(deepcopy(command))
    if scenario == "sequence":
        actions = [{"sequence": actions}]
    if scenario == "variables":
        actions = [{"variables": {"test": 1}}]
    rule = {
        "name": "Hall lamp",
        "phrases": [PHRASE],
        "match_type": "equals",
        "action_type": "local_action",
        "action": {
            "continue_to_ai": scenario != "deliberate",
            "actions": actions,
            "success_response": "Finished the local sequence.",
        },
    }
    if scenario == "skip":
        rule["request_skips"] = ["function_tools"]
    if scenario == "custom":
        rule.update(
            ai_input_mode="custom", ai_input_custom="Explain the current state."
        )
    await agent._request_rules.async_create(rule)
    return agent, effects


async def test_local_rule_without_a_handoff_flag_finishes_locally(hass):
    """An incomplete match must still run once, without starting an AI request."""
    agent, effects = await setup_rule(hass, "responses", "repeat")
    match = await agent._request_rules.async_match(hass, PHRASE)
    action = dict(match.rule["action"])
    del action["continue_to_ai"]
    partial = replace(match, rule={**match.rule, "action": action})
    rules = SimpleNamespace(async_match=AsyncMock(return_value=partial))
    result = await rr.async_evaluate_rule(
        hass, rules, rr.RequestRuleRuntime(), PHRASE, uuid4().hex
    )
    assert result.successful and result.consume
    assert result.response == "Finished the local sequence."
    assert result.provider_input is result.accepted_power_key is None
    assert effects == [(_ENTITY_ID, "on")]


def command_for(mode, scenario, ident="call_foreground"):
    arguments = deepcopy(_TOOL_ARGUMENTS)
    step = arguments["list"][0]
    step["service"] = "toggle"
    if scenario == "generic":
        step["domain"] = "homeassistant"
    if scenario == "other":
        step["service_data"]["entity_id"] = [OTHER]
    if scenario == "different":
        step["service_data"]["transition"] = 1
    if mode == "chat_completions":
        return _chat_sse_tool_call(ident, arguments=arguments)
    return _responses_sse_tool_call(ident, tool_arguments=arguments)


def answer(mode):
    render = _chat_sse_text if mode == "chat_completions" else _responses_sse_text
    return render("Request received.")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "scenario", ["repeat", "generic", "local_generic", "drop", "skip"]
)
async def test_exact_power_handoff_reaches_speech_once(
    hass, hass_ws_client, monkeypatch, mode, scenario
):
    agent, effects = await setup_rule(hass, mode, scenario)
    spoken = await _record_assist_tts(hass, monkeypatch)
    wire = _install_wire(
        monkeypatch,
        agent,
        [FAULT if scenario == "drop" else command_for(mode, scenario)],
    )
    events = await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        text=PHRASE,
        conversation_id=uuid4().hex,
    )
    reply = _final_speech(events)
    assert "".join(spoken) == reply
    assert reply.startswith(ACCEPTED)
    assert "not acknowledged" not in reply
    assert _ENTITY_ID not in reply and "Hall lamp" not in reply
    assert effects == [(_ENTITY_ID, "on")]
    assert hass.states.get(_ENTITY_ID).state == "on"
    assert len(wire.requests) == 1
    if scenario in ("drop", "skip"):
        assert "Check the result" in reply
        if scenario == "drop":
            assert "temporarily unavailable" in reply
            assert "503" not in reply
        else:
            assert not wire.requests[0]["body"].get("tools")
    else:
        assert reply == f"{ACCEPTED} {BLOCKED}"


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("scenario", ["sequence", "variables", "disabled", "custom"])
async def test_completed_rule_does_not_prove_a_command_ran(
    hass, monkeypatch, mode, scenario
):
    agent, effects = await setup_rule(hass, mode, scenario)
    wire = _install_wire(monkeypatch, agent, [FAULT])
    result = await _replay_turn(hass, agent, uuid4().hex, PHRASE)
    reply = result.response.as_dict()["speech"]["plain"]["speech"]
    assert reply.startswith("The local rule ran before the AI request.")
    assert "accepted" not in reply and "Check the result" in reply
    assert len(effects) == int(scenario in ("sequence", "custom"))
    assert len(wire.requests) == 1


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "scenario", ["different", "other", "deliberate", "later", "second_drop"]
)
async def test_power_guard_does_not_merge_other_commands_or_later_turns(
    hass, monkeypatch, mode, scenario
):
    agent, effects = await setup_rule(hass, mode, scenario)
    target = "other" if scenario == "second_drop" else scenario
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            command_for(mode, target),
            FAULT if scenario == "second_drop" else answer(mode),
        ],
    )
    cid = uuid4().hex
    result = await _replay_turn(hass, agent, cid, PHRASE)
    if scenario == "deliberate":
        assert _speech(result) == "Finished the local sequence."
        assert effects == [(_ENTITY_ID, "on"), (_ENTITY_ID, "off")]
        assert not wire.requests
    elif scenario == "later":
        assert result.response.error_code
        assert effects == [(_ENTITY_ID, "on")]
        # Issue a distinct command with the same effect in the same conversation.
        more = _install_wire(
            monkeypatch,
            agent,
            [command_for(mode, "repeat", "call_again"), answer(mode)],
        )
        again = await _replay_turn(
            hass, agent, cid, "Switch the hall lamp to its opposite state"
        )
        assert _speech(again) == "Request received."
        assert effects == [(_ENTITY_ID, "on"), (_ENTITY_ID, "off")]
        assert len(wire.requests) == 1 and len(more.requests) == 2
    else:
        if scenario == "second_drop":
            reply = result.response.as_dict()["speech"]["plain"]["speech"]
            assert reply.startswith(f"{ACCEPTED} Home Assistant accepted the command.")
            assert reply.count("Check the result") == 1
        else:
            assert _speech(result) == "Request received."
        assert effects == [
            (_ENTITY_ID, "on"),
            (OTHER, "on") if target == "other" else (_ENTITY_ID, "off"),
        ]
        assert len(wire.requests) == 2


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    ("route", "service"),
    [
        (route, service)
        for route in ["direct", "local_generic", "model_generic"]
        for service in ["toggle", "turn_on", "turn_off"]
    ]
    + [("same_level", "turn_on"), ("new_level", "turn_on")],
)
async def test_native_light_handoff_uses_the_prepared_ha_service(
    hass, hass_admin_user, monkeypatch, mode, service, route
):
    """Cover native Core light defaults and real generic power delegation."""
    from homeassistant.core import Context
    from tests_real_ha.test_exact_action_timing import _install_timing_lights

    agent = await _speech_agent(hass, api_mode=mode)
    calls = await _install_timing_lights(
        hass, _ENTITY_ID, initially_on=service == "turn_off"
    )
    local = "homeassistant" if route == "local_generic" else "light"
    model = "homeassistant" if route == "model_generic" else "light"
    level = route in ("same_level", "new_level")
    await agent._request_rules.async_create(
        {
            "name": "Test the native lamp",
            "match_type": "equals",
            "phrases": [PHRASE],
            "action_type": "local_action",
            "action": {
                "continue_to_ai": True,
                "actions": [
                    {
                        "action": f"{local}.{service}",
                        "target": {"entity_id": _ENTITY_ID},
                        **({"data": {"brightness": 120}} if level else {}),
                    }
                ],
            },
        }
    )
    arguments = deepcopy(_TOOL_ARGUMENTS)
    arguments["list"][0].update(domain=model, service=service)
    if level:
        arguments["list"][0]["service_data"]["brightness"] = (
            180 if route == "new_level" else 120
        )
    tool = (
        _chat_sse_tool_call("call_again", arguments=arguments)
        if mode == "chat_completions"
        else _responses_sse_tool_call("call_again", tool_arguments=arguments)
    )
    wire = _install_wire(monkeypatch, agent, [tool, answer(mode)])
    response = await conversation.async_converse(
        hass=hass,
        text=PHRASE,
        conversation_id=uuid4().hex,
        context=Context(user_id=hass_admin_user.id),
        language="en",
        agent_id=agent.entry.entry_id,
    )
    reply = response.response.as_dict()["speech"]["plain"]["speech"]
    if route == "new_level":
        assert calls == [(_ENTITY_ID, 120), (_ENTITY_ID, 180)]
        assert len(wire.requests) == 2 and reply == "Request received."
        return
    assert reply == f"{ACCEPTED} {BLOCKED}", (reply, calls)
    assert len(calls) == 1 and len(wire.requests) == 1
    if level:
        assert calls == [(_ENTITY_ID, 120)]
    assert hass.states.get(_ENTITY_ID).state == (
        "off" if service == "turn_off" else "on"
    )
