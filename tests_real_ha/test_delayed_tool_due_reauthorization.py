"""Real HA acceptance coverage for delayed Function Tool due-time authorization."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses.agent_config import (
    configured_function_tools_from_data,
    normalize_agent_config,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
    scheduled_action_local_time,
)
from custom_components.extended_openai_conversation_responses.ha_actions import (
    action_target_revalidation,
    async_call_ha_action,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    bind_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.ha_schema import schema_for_ha
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
    update_live_subentry,
)
from homeassistant.auth.models import Group
from homeassistant.auth.permissions.const import (
    CAT_ENTITIES,
    POLICY_CONTROL,
    POLICY_READ,
)
from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from tests_real_ha.test_provider_wire_e2e import _agent
from tests_stress.native_light_fixture import install_lights

_ENTITY_ID = "light.delayed_due_reauthorization"
_USER_ID = "delayed-due-reauthorization-user"
_DEVICE_ID = "delayed-due-reauthorization-device"
_TOOL_NAME = "execute_services"


def _permission_group(*, control: bool) -> Group:
    entity_policy = {POLICY_READ: True}
    if control:
        entity_policy[POLICY_CONTROL] = True
    return Group(
        id="delayed-due-reauthorization-group",
        name="Delayed due reauthorization",
        policy={CAT_ENTITIES: {ENTITY_ENTITY_IDS: {_ENTITY_ID: entity_policy}}},
    )


def _restricted_user() -> MockUser:
    return MockUser(
        id=_USER_ID,
        name="Delayed due reauthorization user",
        is_owner=False,
        groups=[_permission_group(control=True)],
    )


def _set_control_permission(user: MockUser, *, allowed: bool) -> None:
    """Change the live HA permission policy through HA's cache-invalidating setter."""
    # User.groups has Home Assistant's permissions-change on_setattr hook. Replacing
    # the list therefore invalidates the cached PolicyPermissions object; mutating the
    # existing list in place bypasses that hook and leaves stale permissions active.
    user.groups = [_permission_group(control=allowed)]


async def _schedule_delayed_call(
    agent: Any,
    manager: DelayedToolManager,
    user: MockUser,
    call_id: str,
    *,
    delay_seconds: int = 30,
) -> str:
    """Schedule through the integration's effective configured-tool seam."""
    raw_tools = agent.subentry.data.get(CONF_FUNCTION_TOOLS)
    configured = (
        validate_function_tools(raw_tools)
        if isinstance(raw_tools, list)
        else configured_function_tools_from_data(agent.subentry.data)
    )
    function_tool = next(
        tool for tool in configured if tool["spec"]["name"] == _TOOL_NAME
    )
    before = set(manager._records)
    tool_input = llm.ToolInput(
        id=call_id,
        tool_name=_TOOL_NAME,
        tool_args={
            "delay": {"seconds": delay_seconds},
            "list": [
                {
                    "domain": "light",
                    "service": "turn_off",
                    "service_data": {"entity_id": [_ENTITY_ID]},
                }
            ],
        },
        external=True,
    )
    llm_context = SimpleNamespace(
        context=Context(user_id=user.id),
        device_id=_DEVICE_ID,
    )

    with bind_active_ha_context(llm_context.context):
        if agent._guest_mode.is_active():
            live = agent._effective_guest_policy()
            assert live.allows_configured_tool(_TOOL_NAME), live
            assert live.allows_entity_control(_ENTITY_ID), live
        result = await agent._execute_function_tool(
            function_tool,
            tool_input,
            llm_context,
            [],
        )

    created = set(manager._records) - before
    assert len(created) == 1, tool_result_data(result)
    delayed_call_id = created.pop()
    record = manager._records[delayed_call_id]
    assert tool_result_data(result) == {
        "result": "Scheduled",
        "action_id": record.call_id,
        "scheduled_at": record.due_at,
        "scheduled_at_local": scheduled_action_local_time(agent.hass, record.due_at),
    }
    assert record.tool_name == _TOOL_NAME
    assert record.user_id == user.id
    assert record.device_id == _DEVICE_ID
    assert record.status == "pending"
    return delayed_call_id


async def _execute_now(
    hass: HomeAssistant, manager: DelayedToolManager, call_id: str, freezer
) -> None:
    """Advance to the actual due time; retain production time and lease checks."""
    task = manager._tasks.pop(call_id, None)
    if task is not None and not task.done():
        # This helper explicitly takes over the waiter to advance the wall clock.
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    assert call_id not in manager._tasks

    record = manager._records[call_id]
    due_at = dt_util.parse_datetime(record.due_at)
    assert due_at is not None
    freezer.move_to(due_at)
    gate = get_agent_maintenance_gate(hass, record.entry_id, record.subentry_id)
    async with gate.shared():
        retry = await manager._async_execute_due(call_id)

    assert retry is False
    assert call_id not in manager._records


@pytest.mark.parametrize("change", ["read_only", "unexpose", "unchanged"])
async def test_immediate_action_checks_access_after_a_stateful_service_schema(
    hass, change
):
    """Run the actual registry path with no artificial pause at the last lookup."""
    user = _restricted_user()
    user.add_to_hass(hass)
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    validations, calls = [], []

    def schema(data):
        validations.append(dict(data))
        if change == "read_only":
            _set_control_permission(user, allowed=False)
            assert user.permissions.check_entity(_ENTITY_ID, POLICY_READ)
            assert not user.permissions.check_entity(_ENTITY_ID, POLICY_CONTROL)
        elif change == "unexpose":
            async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, False)
        return data

    async def turn_off(call):
        calls.append(call.context.user_id)

    hass.states.async_set(_ENTITY_ID, "on")
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)
    hass.services.async_register(
        "light", "turn_off", turn_off, schema=schema_for_ha(schema)
    )
    data = {"entity_id": [_ENTITY_ID]}
    with (
        bind_active_ha_context(Context(user_id=user.id)),
        action_target_revalidation(agent._require_current_action_targets),
    ):
        action = async_call_ha_action(
            hass, "light", "turn_off", data=data, blocking=True
        )
        if change == "unchanged":
            await action
        else:
            with pytest.raises(HomeAssistantError):
                await action
    assert validations == [data]
    assert calls == ([user.id] if change == "unchanged" else [])


async def test_delayed_native_tool_reauthorizes_live_user_when_due(
    hass: HomeAssistant,
    freezer,
) -> None:
    """Scheduling authorization must not survive later HA permission/user changes."""
    user = _restricted_user()
    user.add_to_hass(hass)
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    assert agent is not None

    # The shared provider-wire fixture keeps Function Tools as an in-memory list.
    # Delayed execution intentionally reparses the live persisted subentry at due
    # time, so put this acceptance test through the same normalization/reload path a
    # real management save uses before exercising authorization changes.
    entry_id = agent.entry.entry_id
    normalized = normalize_agent_config(
        {
            **agent.subentry.data,
            "guest_function_policy": "on",
            "guest_excluded_entities": [_ENTITY_ID],
        }
    )
    hass.config_entries.async_update_subentry(
        agent.entry,
        agent.subentry,
        data=normalized,
    )
    live_subentry = agent.entry.subentries[agent.subentry.subentry_id]
    assert isinstance(live_subentry.data[CONF_FUNCTION_TOOLS], str)
    assert await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry_id)
    assert agent is not None

    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert isinstance(manager, DelayedToolManager)

    calls: list[Any] = []
    validations: list[dict] = []

    def stateful_schema(data: dict) -> dict:
        validations.append(dict(data))
        return data

    async def turn_off(call: Any) -> None:
        calls.append(call)
        hass.states.async_set(_ENTITY_ID, "off")

    hass.services.async_register(
        "light", "turn_off", turn_off, schema=schema_for_ha(stateful_schema)
    )
    hass.states.async_set(
        _ENTITY_ID,
        "on",
        {"friendly_name": "Delayed due reauthorization light"},
    )
    async_expose_entity(hass, conversation.DOMAIN, _ENTITY_ID, True)

    assert user.permissions.check_entity(_ENTITY_ID, POLICY_READ)
    assert user.permissions.check_entity(_ENTITY_ID, POLICY_CONTROL)

    permission_call = await _schedule_delayed_call(
        agent, manager, user, "call-delayed-permission-revoked"
    )
    assert len(validations) == 1
    assert calls == []

    _set_control_permission(user, allowed=False)
    assert user.permissions.check_entity(_ENTITY_ID, POLICY_READ)
    assert not user.permissions.check_entity(_ENTITY_ID, POLICY_CONTROL)

    await _execute_now(hass, manager, permission_call, freezer)
    assert len(validations) == 1
    assert calls == []

    _set_control_permission(user, allowed=True)
    inactive_call = await _schedule_delayed_call(
        agent, manager, user, "call-delayed-user-deactivated"
    )
    assert len(validations) == 2
    await hass.auth.async_update_user(user, is_active=False)
    await hass.async_block_till_done()
    assert user.is_active is False

    await _execute_now(hass, manager, inactive_call, freezer)
    assert len(validations) == 2
    assert calls == []

    await hass.auth.async_update_user(user, is_active=True)
    await hass.async_block_till_done()
    assert user.is_active is True
    assert user.permissions.check_entity(_ENTITY_ID, POLICY_CONTROL)

    recovery_call = await _schedule_delayed_call(
        agent, manager, user, "call-delayed-reauthorization-recovered"
    )
    assert len(validations) == 3
    assert not calls
    assert hass.states.get(_ENTITY_ID).state == "on"
    await _execute_now(hass, manager, recovery_call, freezer)

    assert len(validations) == 4
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == [_ENTITY_ID]
    assert calls[0].context.user_id == user.id
    assert hass.states.get(_ENTITY_ID).state == "off"
    assert manager._records == {}

    calls.clear()
    validations.clear()
    hass.services.async_remove("light", "turn_off")
    hass.states.async_remove(_ENTITY_ID)
    await install_lights(hass, [_ENTITY_ID], turn_off)
    owner_call = await _schedule_delayed_call(agent, manager, user, "call-before-guest")
    await agent._guest_mode.async_update_trusted(indefinite=True)
    assert manager._records[owner_call].status == "pending"
    await _execute_now(hass, manager, owner_call, freezer)
    assert not calls and not validations
    assert hass.states.get(_ENTITY_ID).state == "on"

    update_live_subentry(
        hass, agent.entry, agent.subentry,
        data={**agent.subentry.data, "guest_excluded_entities": []},
    )
    await hass.async_block_till_done()
    assert agent.subentry.data["guest_excluded_entities"] == []
    guest_call = await _schedule_delayed_call(agent, manager, user, "call-during-guest")
    await agent._guest_mode.async_disable_trusted()
    assert manager._records[guest_call].status == "pending"
    await _execute_now(hass, manager, guest_call, freezer)
    assert len(calls) == 1
    assert calls[0].context.user_id == user.id
    assert hass.states.get(_ENTITY_ID).state == "off"


async def test_user_disabled_after_target_preparation_settles_without_replay(
    hass, freezer, monkeypatch, caplog
):
    """Deactivate the real account after target checks on a claimed job."""
    from custom_components.extended_openai_conversation_responses import (
        ha_service_compat,
    )

    user = _restricted_user()
    user.add_to_hass(hass)
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    update_live_subentry(
        hass,
        agent.entry,
        agent.subentry,
        data=normalize_agent_config(dict(agent.subentry.data)),
    )
    await hass.async_block_till_done()
    calls = []

    async def turn_off(call):
        calls.append(call)

    await install_lights(hass, [_ENTITY_ID], turn_off)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    call_id = await _schedule_delayed_call(
        agent, manager, user, "deactivate-during-dispatch"
    )
    original = ha_service_compat._entity_target_identity
    reached = []

    async def deactivate_after_check(*args, **kwargs):
        result = await original(*args, **kwargs)
        reached.append(call_id)
        await hass.auth.async_update_user(user, is_active=False)
        return result

    with monkeypatch.context() as change:
        change.setattr(
            ha_service_compat, "_entity_target_identity", deactivate_after_check
        )
        await _execute_now(hass, manager, call_id, freezer)
    assert reached == [call_id]
    assert not calls and not user.is_active
    assert "outcome=rejected" in caplog.text
    await hass.auth.async_update_user(user, is_active=True)
    await hass.async_block_till_done()
    assert not calls and call_id not in manager._records
    fresh = await _schedule_delayed_call(agent, manager, user, "fresh-after-recovery")
    await _execute_now(hass, manager, fresh, freezer)
    assert [call.context.user_id for call in calls] == [user.id]
