"""Real Home Assistant acceptance coverage for authenticated user permissions."""

from __future__ import annotations

import asyncio
import contextvars
import json
from typing import Any

from homeassistant.auth.models import Group
from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_CONTROL, POLICY_READ
from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant
from pytest_homeassistant_custom_component.common import CLIENT_ID, MockUser

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    WS_COMMAND,
)
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _install_wire,
    _speech,
)

_ALLOWED_ENTITY = "light.permission_allowed"
_DENIED_ENTITY = "light.permission_denied"
_USER_ID = "real-ha-permission-user"


def _chat_sse_tool_call(entity_id: str, call_id: str) -> bytes:
    arguments = {
        "list": [
            {
                "domain": "light",
                "service": "turn_off",
                "service_data": {"entity_id": [entity_id]},
            }
        ]
    }
    chunk = {
        "id": f"chatcmpl-{call_id}",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "execute_services",
                                "arguments": json.dumps(arguments, separators=(",", ":")),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _tool_result_from_chat_request(
    request: dict[str, Any], expected_call_id: str
) -> dict[str, Any]:
    """Decode the tool result while asserting this test's own call identity."""
    tool_message = next(
        item for item in request["messages"] if item.get("role") == "tool"
    )
    assert tool_message["tool_call_id"] == expected_call_id
    return json.loads(tool_message["content"])


def _restricted_user(allowed_entity=_ALLOWED_ENTITY, denied_entity=_DENIED_ENTITY) -> MockUser:
    group = Group(
        id="real-ha-permission-group",
        name="Real HA permission acceptance",
        policy={
            CAT_ENTITIES: {
                ENTITY_ENTITY_IDS: {
                    allowed_entity: {
                        POLICY_READ: True,
                        POLICY_CONTROL: True,
                    },
                    denied_entity: {POLICY_READ: True},
                }
            }
        },
    )
    return MockUser(
        id=_USER_ID,
        name="Restricted acceptance user",
        is_owner=False,
        groups=[group],
    )


async def _restricted_ws_client(
    hass: HomeAssistant, hass_ws_client: Any, user: MockUser
) -> Any:
    refresh_token = await hass.auth.async_create_refresh_token(user, CLIENT_ID)
    access_token = hass.auth.async_create_access_token(refresh_token)
    return await hass_ws_client(hass, access_token)


async def _from_unbound(operation):
    from custom_components.extended_openai_conversation_responses import ha_permissions

    async def run():
        assert (
            ha_permissions._ACTIVE_HA_CONTEXT.get()
            is ha_permissions._AuthorityState.UNBOUND
        )
        return await operation

    return await contextvars.Context().run(asyncio.create_task, run())


async def _say_as_user(
    hass: HomeAssistant,
    agent: Any,
    user: MockUser,
    text: str,
) -> conversation.ConversationResult:
    return await _from_unbound(
        conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=None,
            context=Context(user_id=user.id),
            language="en",
            agent_id=agent.entry.entry_id,
        )
    )


async def test_restricted_user_cannot_bypass_ha_entity_or_management_permissions(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: Any,
) -> None:
    """A real HA user stays inside both entity-control and admin boundaries."""
    user = _restricted_user()
    user.add_to_hass(hass)

    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    entry = hass.config_entries.async_get_entry(agent.entry.entry_id)
    assert entry is not None
    subentry = next(
        item for item in entry.subentries.values() if item.subentry_type == "conversation"
    )

    calls: list[Any] = []

    async def turn_off(call: Any) -> None:
        calls.append(call)
        for entity_id in call.data["entity_id"]:
            state = hass.states.get(entity_id)
            assert state is not None
            hass.states.async_set(
                entity_id, "off", dict(state.attributes), context=call.context
            )

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set(_ALLOWED_ENTITY, "on", {"friendly_name": "Allowed light"})
    hass.states.async_set(_DENIED_ENTITY, "on", {"friendly_name": "Denied light"})
    async_expose_entity(hass, conversation.DOMAIN, _ALLOWED_ENTITY, True)
    async_expose_entity(hass, conversation.DOMAIN, _DENIED_ENTITY, True)

    denied_call_id = "call-permission-denied"
    denied_wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(_DENIED_ENTITY, denied_call_id),
            _chat_sse_text("The denied light was not changed."),
        ],
    )
    denied = await _say_as_user(
        hass, agent, user, "Turn off the denied permission test light"
    )

    assert _speech(denied) == "The denied light was not changed."
    assert calls == []
    assert hass.states.get(_DENIED_ENTITY).state == "on"
    denied_tool_result = _tool_result_from_chat_request(
        denied_wire.requests[1]["body"], denied_call_id
    )
    assert "error" in denied_tool_result["result"][0]
    assert denied_tool_result["result"][0]["error"] == (
        "Function execution failed. Check the tool configuration and permissions."
    )
    assert _DENIED_ENTITY not in denied_tool_result["result"][0]["error"]

    allowed_call_id = "call-permission-allowed"
    allowed_wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(_ALLOWED_ENTITY, allowed_call_id),
            _chat_sse_text("The allowed light is off."),
        ],
    )
    allowed = await _say_as_user(
        hass, agent, user, "Turn off the allowed permission test light"
    )

    assert _speech(allowed) == "The allowed light is off."
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ALLOWED_ENTITY]
    assert calls[0].context.user_id == user.id
    assert hass.states.get(_ALLOWED_ENTITY).state == "off"
    assert hass.states.get(_DENIED_ENTITY).state == "on"
    allowed_tool_result = _tool_result_from_chat_request(
        allowed_wire.requests[1]["body"], allowed_call_id
    )
    assert allowed_tool_result["result"][0]["success"] is True

    client = await _restricted_ws_client(hass, hass_ws_client, user)
    await client.send_json_auto_id(
        {
            "type": WS_COMMAND,
            "section": "configuration",
            "action": "get",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
        }
    )
    response = await client.receive_json()

    assert response["success"] is False
    assert "Administrator permission is required" in str(response)
    from copy import deepcopy
    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses.const import (
        DOMAIN,
        SERVICE_DISABLE_FUNCTION_TOOLS,
    )

    before = deepcopy(dict(subentry.data))
    with pytest.raises(HomeAssistantError):
        await _from_unbound(
            hass.services.async_call(
                DOMAIN,
                SERVICE_DISABLE_FUNCTION_TOOLS,
                {
                    "config_entry": entry.entry_id,
                    "agent_id": subentry.subentry_id,
                    "functions": ["execute_services"],
                },
                blocking=True,
                context=Context(user_id=user.id),
            )
        )
    assert dict(subentry.data) == before



async def test_script_function_enforces_control_in_nested_rendered_actions(hass):
    """The real Script runner applies caller permission before every nested call."""
    from types import SimpleNamespace
    import pytest
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses.functions.script import ScriptFunction

    user = _restricted_user()
    user.add_to_hass(hass)
    hass.states.async_set(_ALLOWED_ENTITY, "on")
    hass.states.async_set(_DENIED_ENTITY, "on")
    calls = []
    async def turn_off(call):
        calls.append((call.data["entity_id"], call.context.user_id))
    hass.services.async_register("light", "turn_off", turn_off)
    function = ScriptFunction()
    config = function.validate_schema({"type": "script", "sequence": [
        {"choose": [{"conditions": "{{ true }}", "sequence": [
            {"repeat": {"count": 1, "sequence": [
                {"action": "light.turn_off", "target": {"entity_id": "{{ allowed }}"}},
                {"action": "light.turn_off", "target": {"entity_id": "{{ denied }}"}},
            ]}}
        ]}]}
    ]})
    with pytest.raises(HomeAssistantError):
        await function.execute(hass, config, {"allowed": _ALLOWED_ENTITY, "denied": _DENIED_ENTITY},
            SimpleNamespace(context=Context(user_id=user.id)),
            [{"entity_id": _ALLOWED_ENTITY}, {"entity_id": _DENIED_ENTITY}])
    assert len(calls) == 1
    assert _ALLOWED_ENTITY in calls[0][0]
    assert calls[0][1] == user.id
    await hass.async_block_till_done()


async def test_script_function_preserves_service_response_and_checks_exposure(hass):
    from types import SimpleNamespace
    import pytest
    from homeassistant.core import SupportsResponse
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses.functions.script import ScriptFunction

    hass.states.async_set(_ALLOWED_ENTITY, "on")
    calls = []
    async def lookup(call):
        calls.append(call.data["entity_id"])
        return {"value": "returned response"}
    hass.services.async_register("light", "lookup", lookup, supports_response=SupportsResponse.ONLY)
    function = ScriptFunction()
    config = function.validate_schema({"type": "script", "sequence": [
        {"action": "light.lookup", "target": {"entity_id": _ALLOWED_ENTITY}, "response_variable": "answer"},
        {"variables": {"_function_result": "{{ answer.value }}"}},
    ]})
    result = await function.execute(hass, config, {}, SimpleNamespace(context=Context()), [{"entity_id": _ALLOWED_ENTITY}])
    assert result == "returned response"
    with pytest.raises(HomeAssistantError):
        await function.execute(hass, config, {}, SimpleNamespace(context=Context()), [])
    assert len(calls) == 1
    await hass.async_block_till_done()
