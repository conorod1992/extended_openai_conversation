"""Exercise Scheduled Action authorization at queue and dispatch boundaries."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pytest_homeassistant_custom_component.common import CLIENT_ID

from custom_components.extended_openai_conversation_responses import (
    entity,
    ha_service_compat,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    configured_function_tools_from_data,
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_FUNCTION_TOOLS,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    delayed_tool_manager,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    validated_function_call,
)
from custom_components.extended_openai_conversation_responses.functions import (
    native,
    script,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    bind_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.ha_schema import (
    schema_for_ha,
)
from custom_components.extended_openai_conversation_responses.native_action_plan import (
    async_prepare_native_plan,
)
from custom_components.extended_openai_conversation_responses.scheduled_action_tools import (
    async_execute_scheduled_action_tool,
    conversation_scheduled_action_owner,
)
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY, GROUP_ID_USER
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.util import dt as dt_util
from tests_real_ha.test_delayed_tool_due_reauthorization import (
    _ENTITY_ID,
    _execute_now,
    _permission_group,
)
from tests_real_ha.test_management_backend_acceptance import _management_response
from tests_real_ha.test_provider_wire_e2e import _agent

_RESOURCE = "https://scheduled-action.invalid/effect"
_DELAY_SCHEMA = {"type": "object", "properties": {"seconds": {"type": "integer"}}}
_TOOL = {
    "spec": {
        "name": "delayed_rest",
        "description": "Submit a local test fixture request",
        "parameters": {"type": "object", "properties": {"delay": _DELAY_SCHEMA}},
    },
    "function": {"type": "rest", "method": "POST", "resource": _RESOURCE},
}


@pytest.fixture
def real_store_io():
    """Use actual HA Store files for the durable acceptance assertions."""


async def _schedule(
    hass, configured_tool, arguments, group_id=GROUP_ID_USER, *, unsigned=False
):
    # The first account becomes HA's owner, which Core protects from revocation.
    if await hass.auth.async_get_owner() is None:
        await hass.auth.async_create_user("Fixture owner", group_ids=[GROUP_ID_ADMIN])
    caller = await hass.auth.async_create_user("Caller", group_ids=[group_id])
    assert not caller.is_owner
    user_id = None if unsigned else caller.id
    context = SimpleNamespace(context=Context(user_id=user_id), device_id=None)
    options = normalize_agent_config({CONF_FUNCTION_TOOLS: [configured_tool]})
    agent = await _agent(
        hass,
        API_MODE_CHAT_COMPLETIONS,
        **{CONF_FUNCTION_TOOLS: options[CONF_FUNCTION_TOOLS]},
    )
    manager = delayed_tool_manager(hass)
    assert manager is not None
    (tool,) = configured_function_tools_from_data(agent.subentry.data)
    tool_input = llm.ToolInput(
        id="schedule-action",
        tool_name=tool["spec"]["name"],
        tool_args={"delay": {"seconds": 30}, **arguments},
        external=True,
    )
    with bind_active_ha_context(context.context):
        await agent._execute_function_tool(tool, tool_input, context, [])
    (record,) = manager._records.values()
    assert record.user_id == user_id
    return agent, manager, record, caller, context


@pytest.fixture
async def scheduled_job(hass, aioclient_mock, real_store_io):
    """Schedule through the real conversation entity and persist the job."""
    return await _schedule(hass, _TOOL, {})


@asynccontextmanager
async def _held_queue_lock(manager, monkeypatch):
    """Signal at the actual lock wait, before changing the HA account."""
    waiting = asyncio.Event()
    acquire = manager._lock.acquire

    async def observe_acquire():
        if manager._lock.locked():
            waiting.set()
        return await acquire()

    async with manager._lock:
        monkeypatch.setattr(manager._lock, "acquire", observe_acquire)
        yield waiting


async def _expire_without_waiter(manager, record):
    if (waiter := manager._tasks.pop(record.call_id, None)) is not None:
        waiter.cancel()
        with suppress(asyncio.CancelledError):
            await waiter
    now = dt_util.utcnow()
    expired = replace(
        record,
        due_at=(now - timedelta(seconds=2)).isoformat(),
        expires_at=(now - timedelta(seconds=1)).isoformat(),
    )
    await manager._async_replace_record(expired)
    return expired


@pytest.fixture
async def management_admin(hass, hass_ws_client, scheduled_job):
    admin = await hass.auth.async_create_user(
        "Administrator", group_ids=[GROUP_ID_ADMIN]
    )
    assert admin.is_admin and not admin.is_owner
    token = await hass.auth.async_create_refresh_token(admin, CLIENT_ID)
    return admin, await hass_ws_client(hass, hass.auth.async_create_access_token(token))


@pytest.mark.parametrize("change", ["guest", "tool_removed", "retired", "deactivate"])
@pytest.mark.parametrize("boundary", ["prepare", "queue", "writer"])
async def test_legacy_delay_rechecks_access_before_queue_write(
    hass, scheduled_job, monkeypatch, change, boundary
):
    """A plain delay must not accept a new job on stale authority."""
    agent, manager, record, caller, context = scheduled_job
    (tool,) = configured_function_tools_from_data(agent.subentry.data)
    before = await manager._store.async_load()
    request = llm.ToolInput(
        id="blocked-delay",
        tool_name=record.tool_name,
        tool_args={"delay": {"seconds": 60}},
        external=True,
    )

    async def revoke():
        if change == "guest":
            await agent._guest_mode.async_update_trusted(indefinite=True)
        elif change == "retired":
            agent._agent_registration.retire()
        elif change == "tool_removed":
            hass.config_entries.async_update_subentry(
                agent.entry,
                agent.subentry,
                data={**agent.subentry.data, CONF_FUNCTION_TOOLS: "[]"},
            )
        else:
            await hass.auth.async_update_user(caller, is_active=False)

    async def schedule():
        with bind_active_ha_context(context.context):
            return await agent._execute_function_tool(tool, request, context, [])

    if boundary == "queue":
        async with _held_queue_lock(manager, monkeypatch) as waiting:
            task = asyncio.create_task(schedule())
            await asyncio.wait_for(waiting.wait(), timeout=10)
            await revoke()
    else:
        if boundary == "prepare":
            prepare = entity.async_execution_arguments

            async def preparing(*args):
                result = await prepare(*args)
                await revoke()
                return result

            monkeypatch.setattr(entity, "async_execution_arguments", preparing)
        else:
            get_user = hass.auth.async_get_user

            async def authorizing(user_id):
                if user_id == caller.id and manager._lock.locked():
                    monkeypatch.setattr(hass.auth, "async_get_user", get_user)
                    await revoke()
                return await get_user(user_id)

            monkeypatch.setattr(hass.auth, "async_get_user", authorizing)
        task = asyncio.create_task(schedule())

    with pytest.raises(HomeAssistantError, match=r"changed|no longer"):
        await task
    assert manager._records == {record.call_id: record}
    assert await manager._store.async_load() == before


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "attribute",
        "recreated",
        "members",
        "unsigned_attribute",
        "unsigned_recreated",
        "permission",
        "read_only",
        "unexpose",
        "unavailable",
        "removed",
        "unrelated",
        "unsigned_unexpose",
        "unsigned_unrelated",
    ],
)
async def test_native_queue_rechecks_entire_batch_before_write(
    hass, real_store_io, change, prepared, freezer
):
    """Change the first member on the loop turn before the owned queue write."""
    if await hass.auth.async_get_owner() is None:
        await hass.auth.async_create_user("Fixture owner", group_ids=[GROUP_ID_ADMIN])
    caller = await hass.auth.async_create_user("Caller", group_ids=[GROUP_ID_USER])
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    manager = delayed_tool_manager(hass)
    before = await manager._store.async_load()
    unsigned = change.startswith("unsigned_")
    change = change.removeprefix("unsigned_")
    context = Context(user_id=None if unsigned else caller.id)
    tool = DEFAULT_CONF_FUNCTION_TOOLS[0]
    first = "light.first_in_batch"
    targets = [first, _ENTITY_ID]
    events = []
    read_only = await hass.auth.async_get_group(GROUP_ID_READ_ONLY)
    assert read_only is not None

    def update():
        events.append("updated")
        if change in {"permission", "read_only"}:
            # Keep control over the last member, but lose the first.
            groups = [_permission_group(control=True)]
            if change == "read_only":
                # The Assist read filter must not mask a missing CONTROL check.
                groups.append(read_only)
            caller.groups = groups
        elif change == "unexpose":
            async_expose_entity(hass, "conversation", first, False)
        elif change == "attribute":
            hass.states.async_set(first, "on", {"brightness": 128})
        elif change == "members":
            hass.states.async_set(first, "on", {"entity_id": ["light.other"]})
        elif change == "recreated":
            hass.states.async_remove(first)
            hass.states.async_set(first, "on")
        elif change == "unavailable":
            hass.states.async_set(first, "unavailable")
        elif change == "removed":
            hass.services.async_remove("light", "turn_off")
        else:
            hass.states.async_set("light.outside_batch", "on")

    def validate(data):
        events.append(data["entity_id"][0])
        if len(events) == 2:
            asyncio.get_running_loop().call_soon(update)
        return data

    async def turn_off(call):
        pytest.fail("Scheduling must not run a service")

    hass.services.async_register(
        "light", "turn_off", turn_off, schema=schema_for_ha(validate)
    )
    for key in targets:
        hass.states.async_set(key, "on")
        async_expose_entity(hass, "conversation", key, True)
    original = hass.states.get(first)
    actions = [
        {"domain": "light", "service": "turn_off", "service_data": {"entity_id": [key]}}
        for key in targets
    ]
    request = llm.ToolInput(
        id="pending-native",
        tool_name=tool["spec"]["name"],
        external=True,
        tool_args={"list": actions, "delay": {"seconds": 30}},
    )
    exposed = [{"entity_id": key} for key in targets]
    with bind_active_ha_context(context):
        plan = None
        if prepared:
            plan = await async_prepare_native_plan(
                hass,
                "execute_service",
                {"list": actions},
                context,
                exposed,
                due_at=dt_util.utcnow() + timedelta(seconds=30),
            )
        with validated_function_call(request, tool["spec"], native_preparation=plan):
            operation = agent._execute_function_tool(
                tool, request, SimpleNamespace(context=context, device_id=None), exposed
            )
            if change in {"unrelated", "attribute"}:
                await operation
            else:
                with pytest.raises(HomeAssistantError):
                    await operation
    assert events == [*targets, "updated"]
    if change == "recreated":
        assert hass.states.get(first).last_changed == original.last_changed
    if change == "read_only":
        assert caller.permissions.check_entity(first, POLICY_READ)
        assert not caller.permissions.check_entity(first, POLICY_CONTROL)
        assert caller.permissions.check_entity(_ENTITY_ID, POLICY_CONTROL)
    stored = await manager._store.async_load()
    if change in {"unrelated", "attribute"}:
        (record,) = manager._records.values()
        assert record.user_id == context.user_id
        assert (record.native_plan is not None) is prepared
        assert len(stored["calls"]) == 1
    else:
        assert not manager._records and stored == before


@pytest.mark.parametrize("action", ["list", "cancel"])
@pytest.mark.parametrize("change", ["remove", "deactivate"])
async def test_conversation_rechecks_caller_inside_queue_lock(
    hass, scheduled_job, monkeypatch, action, change
):
    agent, manager, record, caller, context = scheduled_job
    owner = conversation_scheduled_action_owner(agent, context)
    arguments = {"action_id": record.call_id} if action == "cancel" else {}
    before = await manager._store.async_load()

    async with _held_queue_lock(manager, monkeypatch) as waiting:
        request = asyncio.create_task(
            async_execute_scheduled_action_tool(agent, owner, action, arguments)
        )
        await asyncio.wait_for(waiting.wait(), timeout=10)
        if change == "remove":
            await hass.auth.async_remove_user(caller)
            assert await hass.auth.async_get_user(caller.id) is None
        else:
            await hass.auth.async_update_user(caller, is_active=False)
            assert not caller.is_active

    assert await request == {"status": "denied"}
    assert manager._records == {record.call_id: record}
    assert await manager._store.async_load() == before


@pytest.mark.parametrize("action", ["list", "cancel", "cleanup"])
async def test_management_rechecks_demoted_admin_inside_queue_lock(
    hass, management_admin, scheduled_job, monkeypatch, action
):
    agent, manager, record, _caller, _context = scheduled_job
    admin, client = management_admin
    arguments = {"action_id": record.call_id} if action == "cancel" else {}
    if action == "cleanup":
        # Make cleanup a real write if the stale authorization is accepted.
        record = await _expire_without_waiter(manager, record)
    before = await manager._store.async_load()

    async with _held_queue_lock(manager, monkeypatch) as waiting:
        request = asyncio.create_task(
            _management_response(
                client,
                entry=agent.entry,
                section="scheduled_actions",
                action=action,
                **arguments,
            )
        )
        await asyncio.wait_for(waiting.wait(), timeout=10)
        await hass.auth.async_update_user(admin, group_ids=[GROUP_ID_USER])
        assert admin.is_active and not admin.is_admin

    response = await request
    assert response["success"] is False
    assert "Administrator permission is required" in response["error"]["message"]
    assert "result" not in response
    assert manager._records == {record.call_id: record}
    assert manager._cleanup == {}
    assert await manager._store.async_load() == before


@pytest.mark.parametrize("action", ["cancel", "cleanup"])
async def test_accepted_management_mutation_settles_after_demotion(
    hass, management_admin, scheduled_job, monkeypatch, action
):
    agent, manager, record, _caller, _context = scheduled_job
    admin, client = management_admin
    arguments = {"action_id": record.call_id} if action == "cancel" else {}
    if action == "cleanup":
        await _expire_without_waiter(manager, record)
    saving = asyncio.Event()
    release = asyncio.Event()
    save = manager._store.async_save

    async def pause_write(payload):
        if not payload["calls"]:
            saving.set()
            await release.wait()
        await save(payload)

    monkeypatch.setattr(manager._store, "async_save", pause_write)
    request = asyncio.create_task(
        _management_response(
            client,
            entry=agent.entry,
            section="scheduled_actions",
            action=action,
            **arguments,
        )
    )
    try:
        await asyncio.wait_for(saving.wait(), timeout=10)
        await hass.auth.async_update_user(admin, group_ids=[GROUP_ID_USER])
        assert not admin.is_admin
    finally:
        release.set()

    response = await request
    assert response["success"] is True
    assert (
        response["result"]["status"]
        == {"cancel": "cancelled", "cleanup": "cleaned"}[action]
    )
    assert manager._records == {}
    assert (await manager._store.async_load())["calls"] == []


@pytest.mark.parametrize(
    "change", ["none", "deactivate", "remove", "retired", "guest", "tool_removed"]
)
async def test_due_rest_checks_origin_after_durable_claim(
    hass, scheduled_job, aioclient_mock, freezer, monkeypatch, change
):
    agent, manager, record, caller, _context = scheduled_job
    aioclient_mock.post(_RESOURCE, status=204)
    committed = asyncio.Event()
    release = asyncio.Event()
    save = manager._store.async_save

    async def pause_after_write(payload):
        await save(payload)
        if any(call["status"] == "executing" for call in payload["calls"]):
            committed.set()
            await release.wait()

    monkeypatch.setattr(manager._store, "async_save", pause_after_write)
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_execute_now(hass, manager, record.call_id, freezer))
        try:
            await committed.wait()
            assert aioclient_mock.call_count == 0
            if change == "deactivate":
                await hass.auth.async_update_user(caller, is_active=False)
            elif change == "remove":
                await hass.auth.async_remove_user(caller)
            elif change == "retired":
                agent._agent_registration.retire()
            elif change == "guest":
                await agent._guest_mode.async_update_trusted(indefinite=True)
            elif change == "tool_removed":
                hass.config_entries.async_update_subentry(
                    agent.entry,
                    agent.subentry,
                    data={**agent.subentry.data, CONF_FUNCTION_TOOLS: "[]"},
                )
        finally:
            release.set()
    assert (await manager._store.async_load())["calls"] == []
    assert await manager._async_execute_due(record.call_id) is False
    assert aioclient_mock.call_count == int(change == "none")


@pytest.mark.parametrize(
    "change", ["deactivate", "guest", "expire_after_claim", "expire_after_arguments"]
)
async def test_due_rest_stops_after_awaited_preparation(
    hass, scheduled_job, aioclient_mock, freezer, monkeypatch, change
):
    agent, manager, record, caller, _context = scheduled_job
    aioclient_mock.post(_RESOURCE, status=204)
    if change in {"deactivate", "guest"}:
        prepare = entity.async_execution_arguments

        async def revoke_during_preparation(*args):
            result = await prepare(*args)
            if change == "deactivate":
                await hass.auth.async_update_user(caller, is_active=False)
            else:
                await agent._guest_mode.async_update_trusted(indefinite=True)
            return result

        monkeypatch.setattr(
            entity, "async_execution_arguments", revoke_during_preparation
        )
    else:
        get_user = hass.auth.async_get_user

        async def expire_during_authorization(user_id):
            user = await get_user(user_id)
            if (
                user_id == caller.id
                and manager._records[record.call_id].status == "executing"
                and manager._lock.locked() == (change == "expire_after_claim")
            ):
                freezer.move_to(dt_util.parse_datetime(record.expires_at))
            return user

        monkeypatch.setattr(hass.auth, "async_get_user", expire_during_authorization)

    await _execute_now(hass, manager, record.call_id, freezer)
    assert (await manager._store.async_load())["calls"] == []
    assert await manager._async_execute_due(record.call_id) is False
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize("revoke", ["admin", "guest", "retired"])
async def test_due_automation_rechecks_admin_before_submitting_write(
    hass, freezer, monkeypatch, real_store_io, revoke
):
    tool = {
        "spec": {
            "name": "create_automation",
            "description": "Create a Home Assistant automation",
            "parameters": {
                "type": "object",
                "properties": {
                    "delay": _DELAY_SCHEMA,
                    "automation_config": {"type": "string"},
                },
            },
        },
        "function": {"type": "native", "name": "add_automation"},
    }
    agent, manager, record, caller, _context = await _schedule(
        hass,
        tool,
        {"automation_config": "alias: Test automation\ntrigger: []\naction: []"},
        GROUP_ID_ADMIN,
    )
    validate = native.automation.config.async_validate_config_item

    revoked = asyncio.Event()

    async def revoke_after_validation(*args, **kwargs):
        result = await validate(*args, **kwargs)
        if revoke == "admin":
            await hass.auth.async_update_user(caller, group_ids=[GROUP_ID_USER])
        elif revoke == "guest":
            await agent._guest_mode.async_update_trusted(indefinite=True)
        else:
            agent._agent_registration.retire()
        revoked.set()
        return result

    append = Mock(side_effect=AssertionError("Automation write was submitted"))
    monkeypatch.setattr(
        native.automation.config, "async_validate_config_item", revoke_after_validation
    )
    monkeypatch.setattr(native, "_append_automation_atomic", append)

    await _execute_now(hass, manager, record.call_id, freezer)
    assert revoked.is_set() and caller.is_active
    assert caller.is_admin == (revoke != "admin")
    append.assert_not_called()
    assert (await manager._store.async_load())["calls"] == []


async def test_due_script_rechecks_origin_after_ha_action_validation(
    hass, freezer, monkeypatch, real_store_io
):
    event_type = "eoai_scheduled_script_effect"
    tool = {
        "spec": {
            **_TOOL["spec"],
            "name": "delayed_script",
            "description": "Fire a local test fixture event",
        },
        "function": {"type": "script", "sequence": [{"event": event_type}]},
    }
    _agent, manager, record, caller, _context = await _schedule(hass, tool, {})
    validate = script.async_validate_actions_config

    async def deactivate_after_validation(*args):
        result = await validate(*args)
        await hass.auth.async_update_user(caller, is_active=False)
        return result

    events = []
    hass.bus.async_listen(event_type, events.append)
    monkeypatch.setattr(
        script, "async_validate_actions_config", deactivate_after_validation
    )

    await _execute_now(hass, manager, record.call_id, freezer)
    await hass.async_block_till_done()
    assert not caller.is_active
    assert not events
    assert (await manager._store.async_load())["calls"] == []


@pytest.mark.parametrize(
    "change", ["deactivate", "unexpose", "unavailable", "read_only", "unchanged"]
)
@pytest.mark.parametrize("handler_kind", ["entity", "custom"])
async def test_due_native_service_rechecks_access_during_dispatch_preparation(
    hass, freezer, monkeypatch, real_store_io, change, handler_kind
):
    effects = []

    class ProbeLight(LightEntity):
        _attr_name = "Delayed native effect"
        _attr_should_poll = False
        _attr_is_on = True
        _attr_supported_color_modes = frozenset({ColorMode.ONOFF})
        _attr_color_mode = ColorMode.ONOFF

        async def async_turn_off(self, **kwargs):
            effects.append(kwargs)

    light = ProbeLight()
    component = EntityComponent(logging.getLogger(__name__), "light", hass)
    await component.async_add_entities([light])
    if handler_kind == "entity":
        component.async_register_entity_service("turn_off", {}, "async_turn_off")
        handler = hass.services.async_services_for_domain("light")["turn_off"]
        assert ha_service_compat._entity_dispatcher(handler.job.target) is not None
    else:
        # A custom service may not run Core's entity dispatcher permission check.
        async def custom_handler(call):
            effects.append(call.data)

        hass.services.async_register("light", "turn_off", custom_handler)
    _agent, manager, record, caller, _context = await _schedule(
        hass,
        DEFAULT_CONF_FUNCTION_TOOLS[0],
        {
            "list": [
                {
                    "domain": "light",
                    "service": "turn_off",
                    "service_data": {"entity_id": [light.entity_id]},
                }
            ]
        },
    )
    identify = ha_service_compat._entity_target_identity

    preparing = asyncio.Event()
    resume = asyncio.Event()

    async def pause_before_lookup(*args, **kwargs):
        preparing.set()
        await resume.wait()
        return await identify(*args, **kwargs)

    monkeypatch.setattr(
        ha_service_compat, "_entity_target_identity", pause_before_lookup
    )
    async with asyncio.TaskGroup() as group:
        execution = group.create_task(
            _execute_now(hass, manager, record.call_id, freezer)
        )
        reached = group.create_task(preparing.wait())
        try:
            done, _ = await asyncio.wait(
                (reached, execution), return_when=asyncio.FIRST_COMPLETED
            )
            assert reached in done and effects == []
            if change == "deactivate":
                await hass.auth.async_update_user(caller, is_active=False)
                assert not caller.is_active
            elif change == "unexpose":
                async_expose_entity(hass, "conversation", light.entity_id, False)
            elif change == "unavailable":
                hass.states.async_set(light.entity_id, "unavailable")
            elif change == "read_only":
                await hass.auth.async_update_user(
                    caller, group_ids=[GROUP_ID_READ_ONLY]
                )
        finally:
            resume.set()
    await hass.async_block_till_done()
    assert len(effects) == (1 if change == "unchanged" else 0)
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)
