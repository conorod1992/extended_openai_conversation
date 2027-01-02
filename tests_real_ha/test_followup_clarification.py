"""Clarifications must reach both Assist and the next provider turn."""

import json

import httpx
import pytest

from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from tests_real_ha.provider_wire_helpers import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _responses_sse_text,
    _responses_sse_tool_call,
)
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry


@pytest.fixture
def expected_lingering_timers():
    return True


@pytest.fixture
def expected_lingering_tasks():
    return True


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize(
    ("tool", "args", "question"),
    [
        ("execute_services", {}, "Which actions should I perform?"),
        (
            "execute_services",
            {"list": "invalid"},
            "I couldn't use those details. Please clarify your request.",
        ),
        (
            "execute_services",
            {"list": [], "schedule_at": "2027-01-02T18:00:00"},
            "Please confirm which action should run and when.",
        ),
        ("memory_search", {"query": ""}, "What would you like me to search for?"),
        (
            "cancel_scheduled_action",
            {"action_id": "first"},
            "Which scheduled action would you like to cancel?",
        ),
    ],
)
async def test_clarify(
    hass, hass_admin_user, monkeypatch, api, prior, tool, args, question
):
    requests = []
    chat = api == "chat_completions"
    reply = (_chat_sse_text if chat else _responses_sse_text)("Okay.")
    call = (
        _chat_sse_tool_call(name=tool, arguments=args)
        if chat
        else _responses_sse_tool_call(name=tool, tool_arguments=args)
    )
    responses = ([reply] if prior else []) + [call, reply]

    async def send(self, request, *a, **kw):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            request=request,
            content=responses.pop(0),
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    entry = _make_entry(
        "Home",
        base_url="http://provider.test/v1",
        conversation_options=dict(
            chat_model="gpt-5.6",
            api_mode=api,
            continue_conversation="always",
            memory_enabled=True,
            memory_mode="on_demand",
        ),
    )
    await _setup_entry(hass, entry)
    agent = next(
        x.entity_id
        for x in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if x.domain == "conversation"
    )

    async def ask(text, cid=None):
        result = await conversation.async_converse(
            hass, text, cid, Context(user_id=hass_admin_user.id), "en", agent
        )
        await hass.async_block_till_done()
        return result

    cid = (await ask("Good evening")).conversation_id if prior else None
    result = await ask("My original request", cid)
    assert result.continue_conversation and result.conversation_id
    assert result.response.speech["plain"]["speech"] == question
    await ask("My clarification", result.conversation_id)
    history = json.dumps(requests[-1]["messages" if chat else "input"])
    assert (
        history.index("My original request")
        < history.index(question)
        < history.index("My clarification")
    )
    assert history.count(question) == 1
    assert not prior or "Good evening" in history


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("case", ["hidden", "removed", "service", "batch"])
async def test_refused_preflight(hass, monkeypatch, enabled, case):
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from tests_real_ha.test_provider_wire_e2e import register_entity_service_probe

    actions = []
    requests = []

    async def lamp(call):
        actions.append(call)

    def row(device, service="turn_off"):
        return {
            "domain": "light",
            "service": service,
            "service_data": {"entity_id": ["light." + device]},
        }

    rows = {
        "hidden": [row("hidden")],
        "removed": [row("removed")],
        "service": [row("lamp", "sparkle")],
        "batch": [row("lamp"), row("hidden")],
    }

    async def send(self, request, *args, **kw):
        requests.append(json.loads(request.content))
        body = (
            _responses_sse_tool_call(tool_arguments={"list": rows[case]})
            if len(requests) == 1
            else _responses_sse_text("Unavailable.")
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            request=request,
            content=body,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    entry = _make_entry(
        "Home",
        base_url="http://provider.test/v1",
        conversation_options=dict(
            chat_model="gpt-5.6", function_tool_error_recovery=enabled
        ),
    )
    await _setup_entry(hass, entry)
    register_entity_service_probe(hass, "light", "turn_off", lamp)
    for name in ("lamp", "hidden"):
        hass.states.async_set("light." + name, "on")
        async_expose_entity(hass, "conversation", "light." + name, name == "lamp")
    result = await conversation.async_converse(
        hass, "Lights off", None, Context(), "en", entry.entry_id
    )
    await hass.async_block_till_done()
    assert not actions
    assert len(requests) == (1 if enabled else 2)
    if enabled:
        assert result.response.speech["plain"]["speech"] == (
            "I couldn't use one of the requested devices or actions. "
            "Check availability and access in Home Assistant."
        )


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
async def test_pending_tool_disabled(hass, monkeypatch, api):
    """Stop a late provider dispatch without narrating internal configuration."""
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses.const import (
        DEFAULT_CONF_FUNCTION_TOOLS,
    )
    from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
        update_live_subentry,
    )
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from tests_real_ha.test_provider_wire_e2e import register_entity_service_probe

    actions = []
    calls = []

    async def lamp(call):
        actions.append(call)

    async def send(self, request, *args, **kw):
        calls.append(request)
        sub = agent.subentry
        tools = deepcopy(list(sub.data["functions"]))
        tools[0]["enabled"] = False
        update_live_subentry(hass, entry, sub, data={**sub.data, "functions": tools})
        arguments = {
            "list": [
                {
                    "domain": "light",
                    "service": "turn_off",
                    "service_data": {"entity_id": ["light.lamp"]},
                }
            ]
        }
        reply = (
            _responses_sse_tool_call(tool_arguments=arguments)
            if api == "responses"
            else _chat_sse_tool_call(arguments=arguments)
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            request=request,
            content=reply,
        )

    entry = _make_entry(
        "Home",
        base_url="http://provider.test/v1",
        conversation_options=dict(
            chat_model="gpt-5.6",
            api_mode=api,
            functions=[deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
        ),
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    register_entity_service_probe(hass, "light", "turn_off", lamp)
    hass.states.async_set("light.lamp", "on")
    async_expose_entity(hass, "conversation", "light.lamp", True)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    result = await conversation.async_converse(
        hass, "Lamp off", None, Context(), "en", entry.entry_id
    )
    await hass.async_block_till_done()
    assert len(calls) == 1 and not actions
    assert not result.continue_conversation
    assert result.response.speech["plain"]["speech"] == (
        "The assistant's settings changed, so I stopped the pending action."
    )


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
@pytest.mark.parametrize("tool", ["execute_services", "cancel_scheduled_action"])
@pytest.mark.parametrize("recovery", [False, True])
async def test_after_accepted_action_never_prompt_or_repeat(
    hass, hass_admin_user, monkeypatch, api, tool, recovery
):
    from tests_real_ha.test_provider_wire_e2e import (
        _agent,
        _install_wire,
        _prepare_service,
    )

    from custom_components.extended_openai_conversation_responses.const import (
        DEFAULT_CONF_FUNCTION_TOOLS,
    )

    agent = await _agent(
        hass,
        api,
        functions=DEFAULT_CONF_FUNCTION_TOOLS,
        continue_conversation="always",
        function_tool_error_recovery=recovery,
    )
    effects = await _prepare_service(hass)
    call = (
        _chat_sse_tool_call if api == "chat_completions" else _responses_sse_tool_call
    )
    # A recovery-enabled provider may correct malformed input once. Never
    # return an executable command in response to the failed validation.
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call("first"),
            call("second", tool, {}),
            call("third", tool, {}),
            call("fourth", tool, {}),
        ],
    )
    result = await conversation.async_converse(
        hass,
        "Turn off the light",
        None,
        Context(user_id=hass_admin_user.id),
        "en",
        agent.entity_id,
    )
    assert len(effects) == 1
    assert 2 <= len(wire.requests) <= 4
    speech = result.response.speech["plain"]["speech"]
    assert speech.startswith(
        "Home Assistant accepted the command. Check the result before repeating"
    )
    assert not result.continue_conversation
    assert "?" not in speech
    assert ("cancel" if tool == "cancel_scheduled_action" else "actions") in speech


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
async def test_lookup_cannot_be_scheduled(hass, monkeypatch, caplog, api):
    from tests_real_ha.test_evaluation_and_lookups import lookup_fixture
    from tests_real_ha.test_provider_wire_e2e import _agent, _install_wire

    args, params, calls, context = lookup_fixture(hass)
    tool = {
        "spec": {
            "name": "lookup",
            "description": "Check recipes",
            "strict": False,
            "parameters": params,
        },
        "function": {"type": "native", "name": "execute_service_single"},
        "action_timing": True,
    }
    agent = await _agent(
        hass,
        api,
        model="gpt-4.1-mini",
        functions=[tool],
        function_tool_error_recovery=True,
    )
    args["timing"] = {"mode": "delay", "delay_seconds": 1200}
    call = (
        _chat_sse_tool_call if api == "chat_completions" else _responses_sse_tool_call
    )
    wire = _install_wire(monkeypatch, agent, [call("lookup-1", "lookup", args)])
    result = await conversation.async_converse(
        hass, "Check later", None, context, "en", agent.entity_id
    )
    speech = result.response.speech["plain"]["speech"]
    assert not calls and len(wire.requests) == 1
    assert "separately and immediately" in speech
    assert "cannot be scheduled or batched" in caplog.text
    assert args["service_data"]["config_entry_id"] not in speech
