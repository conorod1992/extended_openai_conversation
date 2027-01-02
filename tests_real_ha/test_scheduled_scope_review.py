"""Verify fixed target scope and delayed authority at the service boundary."""

import asyncio
from copy import deepcopy
import logging

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.extended_openai_conversation_responses import (
    ha_service_compat,
    native_action_plan,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_FUNCTION_TOOLS,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    delayed_tool_manager,
)
from custom_components.extended_openai_conversation_responses.functions import web
from homeassistant.components import conversation
from homeassistant.components.group.light import LightGroup
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.light.const import DATA_COMPONENT as LIGHT_COMPONENT
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context
from homeassistant.helpers import device_registry as dr, entity_registry as er
from tests_real_ha.test_composite_scheduling import _tool as _composite_tool
from tests_real_ha.test_delayed_tool_due_reauthorization import _execute_now
from tests_real_ha.test_exact_action_timing import (
    _converse,
    _install_timing_lights,
    _timed_agent,
    _timing_light_action,
    _wire_batch,
    _wire_formats,
)
from tests_real_ha.test_native_action_plan import _APIS, _LATER, _NOW, _OTHER, _TARGET
from tests_real_ha.test_provider_wire_e2e import _install_wire, _speech
from tests_real_ha.test_scheduled_action_authorization_races import (
    _TOOL as _REST_TOOL,
    _schedule,
)


@pytest.fixture
def real_store_io():
    """Keep actual queue persistence for already accepted actions."""


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("prepared", [False, True])
async def test_fixed_group_refusal_at_admission_and_for_existing_jobs(
    hass, freezer, monkeypatch, real_store_io, api, prepared
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    tool = (
        _composite_tool("{{ records }}")
        if prepared
        else deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    )
    agent = await _timed_agent(hass, api, tool=tool)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    members = [_TARGET]
    group = LightGroup(
        "mutable_scheduled_group", "Mutable Scheduled Group", members, False
    )
    await hass.data[LIGHT_COMPONENT].async_add_entities([group])
    async_expose_entity(hass, conversation.DOMAIN, group.entity_id, True)
    action = _timing_light_action(group.entity_id, brightness=120)
    args = {"records" if prepared else "list": [action], "timing": _LATER}
    _, text, _ = _wire_formats(api)
    manager = delayed_tool_manager(hass)
    assert manager is not None
    _install_wire(
        monkeypatch, agent, [_wire_batch(api, ("refused", tool["spec"]["name"], args))]
    )
    result = await _converse(hass, agent, "Set the fixture group at 11 pm")
    assert result.response.error_code
    assert not manager._records and not effects

    # Recreate an older saved plan that listed only the group itself.
    with monkeypatch.context() as legacy:
        legacy.setattr(native_action_plan, "_require_fixed_targets", lambda *args: None)
        _install_wire(
            legacy,
            agent,
            [
                _wire_batch(api, ("legacy", tool["spec"]["name"], args)),
                text("Scheduled."),
            ],
        )
        assert (
            _speech(await _converse(hass, agent, "Schedule the fixture group"))
            == "Scheduled."
        )
    (record,) = manager._records.values()
    assert record.native_plan is not None
    assert [entity_id for entity_id, _ in record.native_plan.actions[0].scope] == [
        group.entity_id
    ]
    members.append(_OTHER)
    group.async_write_ha_state()
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not effects
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize(
    "revoke",
    [
        "previous_read",
        "write_preparation",
        "guest_during_read",
        "guest_before_write",
        "tool_removed",
        "registration_retired",
        "unrelated_edit",
        "none",
    ],
)
async def test_deferred_rest_rechecks_origin_before_each_submission(
    hass, aioclient_mock, freezer, monkeypatch, real_store_io, revoke
):
    freezer.move_to("2026-12-02T22:00:00Z")
    read_url = "https://scheduled-action.invalid/observe"
    write_url = _REST_TOOL["function"]["resource"]
    tool = deepcopy(_REST_TOOL)
    tool["function"] = {
        "type": "composite",
        "scheduling": {"mode": "deferred", "targets": "dynamic"},
        "sequence": [
            {"type": "rest", "method": "GET", "resource": read_url},
            deepcopy(_REST_TOOL["function"]),
        ],
    }
    agent, manager, record, caller, _ = await _schedule(hass, tool, {})
    entered, release = asyncio.Event(), asyncio.Event()
    update = web._private_rest_update

    async def read(method, url, _data):
        if revoke in {
            "previous_read",
            "guest_during_read",
            "tool_removed",
            "registration_retired",
            "unrelated_edit",
        }:
            entered.set()
            await release.wait()
        return AiohttpClientMockResponse(method=method, url=url, status=204)

    async def pause(data, **kwargs):
        if str(data._resource) == write_url and revoke in {
            "write_preparation", "guest_before_write"
        }:
            entered.set()
            await release.wait()
        await update(data, **kwargs)

    aioclient_mock.get(read_url, side_effect=read)
    aioclient_mock.post(write_url, status=204)
    monkeypatch.setattr(web, "_private_rest_update", pause)
    async with asyncio.TaskGroup() as tasks:
        execution = tasks.create_task(
            _execute_now(hass, manager, record.call_id, freezer)
        )
        if revoke != "none":
            try:
                reached = tasks.create_task(entered.wait())
                done, _ = await asyncio.wait(
                    (execution, reached), return_when=asyncio.FIRST_COMPLETED
                )
                assert reached in done, (
                    "Scheduled Action did not reach the REST boundary"
                )
                assert aioclient_mock.call_count == 1
                if revoke in {"guest_during_read", "guest_before_write"}:
                    await agent._guest_mode.async_update_trusted(indefinite=True)
                elif revoke == "tool_removed":
                    hass.config_entries.async_update_subentry(
                        agent.entry,
                        agent.subentry,
                        data={**agent.subentry.data, CONF_FUNCTION_TOOLS: "[]"},
                    )
                elif revoke == "registration_retired":
                    agent._agent_registration.retire()
                elif revoke == "unrelated_edit":
                    from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
                        update_live_subentry,
                    )

                    update_live_subentry(
                        hass, agent.entry, agent.subentry,
                        data={**agent.subentry.data, "max_tokens": 2543},
                    )
                else:
                    await hass.auth.async_update_user(caller, is_active=False)
            finally:
                release.set()
    assert [call[0] for call in aioclient_mock.mock_calls] == (
        ["GET", "POST"] if revoke in {"none", "unrelated_edit"} else ["GET"]
    )
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize(
    "placement", ["single", "batch", "record", "list-ref", "item-ref", "list-item-ref"]
)
async def test_authored_confirmations_are_validated_without_reaching_the_service(
    hass, monkeypatch, api, placement
):
    referenced = placement.endswith("-ref")
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["name"] = "confirmed_lights"
    fields = {
        "domain": {"type": "string"},
        "service": {"type": "string"},
        "service_data": {"type": "object"},
    }
    item = {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }
    if placement == "single":
        tool["function"]["name"] = "execute_service_single"
        parameters = item
        confirmation = item
    else:
        batch = {"type": "array", "items": item}
        parameters = {
            "type": "object",
            "properties": {"list": batch},
            "required": ["list"],
            "additionalProperties": False,
        }
        confirmation = parameters if placement == "batch" else item
        if referenced:
            # The authored validator accepts extras here. The executable
            # wrapper must still reject any name the schema did not declare.
            item["additionalProperties"] = True
            definitions = parameters["$defs"] = {}
            if placement in {"item-ref", "list-item-ref"}:
                definitions["confirmed/action"] = item
                batch["items"] = {"$ref": "#/$defs/confirmed~1action"}
            if placement in {"list-ref", "list-item-ref"}:
                definitions["batch"] = batch
                parameters["properties"]["list"] = {"$ref": "#/$defs/batch"}
    confirmation["properties"]["confirmed"] = {"type": "boolean", "const": True}
    confirmation["required"].append("confirmed")
    tool["spec"]["parameters"] = parameters
    agent = await _timed_agent(hass, api, tool=tool, opt_in=not referenced)
    effects = await _install_timing_lights(hass, _TARGET)
    _, text, _ = _wire_formats(api)

    for confirmed in (False, True):
        action = _timing_light_action(_TARGET, brightness=60)
        if placement == "single":
            args = {**action, "confirmed": confirmed}
        elif placement == "batch":
            args = {"list": [action], "confirmed": confirmed}
        else:
            args = {"list": [{**action, "confirmed": confirmed}]}
        if not referenced:
            args["timing"] = _NOW
        _install_wire(
            monkeypatch,
            agent,
            [
                _wire_batch(
                    api, (f"confirmed-{confirmed}", tool["spec"]["name"], args)
                ),
                text("Accepted."),
            ],
        )
        result = await _converse(hass, agent, "Set the test light")
        if confirmed:
            assert _speech(result) == "Accepted."
            assert effects == [(_TARGET, 60)]
        else:
            assert not effects
            if referenced:
                assert result.response.error_code
            else:
                assert result.response.error_code is None
                assert result.continue_conversation and result.conversation_id
                assert _speech(result) == (
                    "I couldn't use those details. Please clarify your request."
                )

    if referenced:
        args["list"][0]["undeclared"] = True
        _install_wire(
            monkeypatch,
            agent,
            [_wire_batch(api, ("extra", tool["spec"]["name"], args))],
        )
        assert (
            await _converse(hass, agent, "Set the fixture light")
        ).response.error_code
        assert effects == [(_TARGET, 60)]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("future", [False, True])
@pytest.mark.parametrize("placement", ["single-ref", "row-ref"])
async def test_referenced_native_confirmation_is_required_before_effect(
    hass, freezer, monkeypatch, real_store_io, api, future, placement
):
    freezer.move_to("2026-12-02T22:00:00Z")
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    name = tool["spec"]["name"] = "referenced_confirmation"
    delay = _REST_TOOL["spec"]["parameters"]["properties"]["delay"]
    properties = {
        "domain": {"type": "string"},
        "service": {"type": "string"},
        "service_data": {"type": "object"},
        "confirmed": {"const": True},
    }
    record_schema = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    definitions = {"action": record_schema}
    anchor = {"$ref": "#/$defs/action"}
    if placement == "single-ref":
        tool["function"]["name"] = "execute_service_single"
        properties["delay"] = delay
        parameters = {**anchor, "$defs": definitions, "properties": {"delay": delay}}
    else:
        parameters = {
            "type": "object",
            "$defs": definitions,
            "properties": {"list": {"type": "array", "items": anchor}, "delay": delay},
            "required": ["list"],
            "additionalProperties": False,
        }
    tool["spec"]["parameters"] = parameters
    agent = await _timed_agent(hass, api, tool=tool, opt_in=False)
    effects = await _install_timing_lights(hass, _TARGET)
    manager = delayed_tool_manager(hass)
    assert manager is not None
    _, text, _ = _wire_formats(api)

    for confirmed in (None, False, True):
        action = _timing_light_action(_TARGET, brightness=62)
        if confirmed is not None:
            action["confirmed"] = confirmed
        args = action if placement == "single-ref" else {"list": [action]}
        if future:
            args["delay"] = {"seconds": 30}
        wire = [_wire_batch(api, (f"confirmation-{confirmed}", name, args))]
        if confirmed:
            wire.append(text("Accepted."))
        _install_wire(monkeypatch, agent, wire)
        result = await _converse(hass, agent, "Set the fixture light")
        if confirmed is not True:
            assert result.response.error_code
            assert not effects and not manager._records
            stored = await manager._store.async_load()
            assert stored is None or stored["calls"] == []
            continue
        assert _speech(result) == "Accepted."
        if future:
            assert not effects
            (record,) = manager._records.values()
            assert record.due_at == "2026-12-02T22:00:30+00:00"
            await _execute_now(hass, manager, record.call_id, freezer)
            assert not await manager._async_execute_due(record.call_id)
        assert effects == [(_TARGET, 62)]


@pytest.mark.parametrize("route", ["script", "composite"])
@pytest.mark.parametrize(
    "change",
    [
        "deactivate",
        "remove",
        "none",
        "continue-event",
        "continue-service",
        "continue-unexposed-target",
        "continue-guest",
        "continue-tool-removed",
        "unsigned",
        "continue-unsigned-guest",
    ],
)
async def test_delayed_script_rechecks_origin_before_firing_event(
    hass, freezer, monkeypatch, real_store_io, route, change, caplog
):
    freezer.move_to("2026-12-02T22:00:00Z")
    release_event = "eoai_release_delayed_inline_script"
    effect_event = "eoai_delayed_inline_script_effect"
    effect = {
        "event": effect_event,
        "event_data": {"marker": "{{ wait.trigger.event.data.marker }}"},
    }
    service_effect = change in {"continue-service", "continue-unexposed-target"}
    if service_effect:
        effect = {
            "action": "light.turn_on",
            "target": {"entity_id": _TARGET},
            "data": {"brightness": 63},
        }
    if change.startswith("continue-"):
        effect["continue_on_error"] = True
    script = {
        "type": "script",
        "sequence": [
            {"wait_for_trigger": [{"trigger": "event", "event_type": release_event}]},
            effect if route == "script" else {"sequence": [effect]},
        ],
    }
    tool = deepcopy(_REST_TOOL)
    tool["spec"]["name"] = "delayed_script_event"
    tool["function"] = (
        script
        if route == "script"
        else {
            "type": "composite",
            "scheduling": {"mode": "deferred", "targets": "dynamic"},
            "sequence": [script],
        }
    )
    agent, manager, record, caller, _ = await _schedule(
        hass, tool, {}, unsigned="unsigned" in change
    )
    light_effects = (
        await _install_timing_lights(hass, _TARGET) if service_effect else []
    )
    if change == "continue-unexposed-target":
        async_expose_entity(hass, conversation.DOMAIN, _TARGET, False)
    caplog.set_level(logging.INFO, logger=manager.__class__.__module__)
    events = []
    hass.bus.async_listen(effect_event, events.append)

    waiting = asyncio.Event()
    bus_type = type(hass.bus)
    listen = bus_type.async_listen

    def observe_wait(bus, event_name, listener, *args, **kwargs):
        unsubscribe = listen(bus, event_name, listener, *args, **kwargs)
        if bus is hass.bus and event_name == release_event:
            waiting.set()
        return unsubscribe

    monkeypatch.setattr(bus_type, "async_listen", observe_wait)
    async with asyncio.TaskGroup() as tasks:
        execution = tasks.create_task(
            _execute_now(hass, manager, record.call_id, freezer)
        )
        reached = tasks.create_task(waiting.wait())
        try:
            done, _ = await asyncio.wait(
                (reached, execution), return_when=asyncio.FIRST_COMPLETED
            )
            assert reached in done and not events
            if change in {"deactivate", "continue-event", "continue-service"}:
                await hass.auth.async_update_user(caller, is_active=False)
            elif change == "remove":
                await hass.auth.async_remove_user(caller)
            elif change in {"continue-guest", "continue-unsigned-guest"}:
                await agent._guest_mode.async_update_trusted(indefinite=True)
            elif change == "continue-tool-removed":
                hass.config_entries.async_update_subentry(
                    agent.entry,
                    agent.subentry,
                    data={**agent.subentry.data, CONF_FUNCTION_TOOLS: "[]"},
                )
        finally:
            hass.bus.async_fire(release_event, {"marker": "fixture payload"})

    await hass.async_block_till_done()
    if change in {"none", "unsigned"}:
        (event,) = events
        assert event.data == {"marker": "fixture payload"}
        assert event.context.user_id == record.user_id
    else:
        assert not events and not light_effects
    if change.startswith("continue-"):
        outcomes = [
            item.getMessage().split(" outcome=", 1)[1].split()[0]
            for item in caplog.records
            if item.name == manager.__class__.__module__
            and " outcome=" in item.getMessage()
        ]
        assert len(outcomes) == 1 and outcomes[0] in {"rejected", "partial"}
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("route", ["script", "composite"])
@pytest.mark.parametrize("target_state", ["available", "unexposed", "unavailable"])
async def test_device_origin_script_records_suppressed_target_refusal(
    hass, freezer, monkeypatch, real_store_io, route, target_state, caplog
):
    freezer.move_to("2026-12-02T22:00:00Z")
    script = {
        "type": "script",
        "sequence": [
            {
                "action": "light.turn_on",
                "target": {"entity_id": _TARGET},
                "data": {"brightness": 63},
                "continue_on_error": True,
            }
        ],
    }
    tool = deepcopy(_REST_TOOL)
    name = tool["spec"]["name"] = "device_origin_script"
    tool["function"] = (
        script
        if route == "script"
        else {
            "type": "composite",
            "scheduling": {"mode": "deferred", "targets": "dynamic"},
            "sequence": [script],
        }
    )
    api = API_MODE_CHAT_COMPLETIONS
    agent = await _timed_agent(hass, api, tool=tool, opt_in=False)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=agent.entry.entry_id,
        identifiers={("audit_probe", "script-origin")},
    )
    satellite = er.async_get(hass).async_get_or_create(
        "assist_satellite", "audit_probe", "script-origin", device_id=device.id
    )
    effects = await _install_timing_lights(hass, _TARGET)
    manager = delayed_tool_manager(hass)
    assert manager is not None
    _, text, _ = _wire_formats(api)
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api, ("scheduled", name, {"delay": {"seconds": 30}})),
            text("Scheduled."),
        ],
    )
    reply = await conversation.async_converse(
        hass=hass,
        text="Set the fixture light in 30 seconds",
        conversation_id=None,
        context=Context(),
        language="en",
        agent_id=agent.entry.entry_id,
        device_id=device.id,
        satellite_id=satellite.entity_id,
    )
    assert _speech(reply) == "Scheduled."
    (record,) = manager._records.values()
    assert record.user_id is None and record.device_id == device.id
    assert record.satellite_id == satellite.entity_id
    assert record.satellite_identity == ("audit_probe", "script-origin")
    assert not effects

    if target_state == "unexposed":
        async_expose_entity(hass, conversation.DOMAIN, _TARGET, False)
    elif target_state == "unavailable":
        hass.states.async_set(_TARGET, STATE_UNAVAILABLE)
    caplog.set_level(logging.INFO, logger=manager.__class__.__module__)
    await _execute_now(hass, manager, record.call_id, freezer)
    await hass.async_block_till_done()
    outcomes = [
        item.getMessage().split(" outcome=", 1)[1].split()[0]
        for item in caplog.records
        if item.name == manager.__class__.__module__
        and " outcome=" in item.getMessage()
    ]
    if target_state == "available":
        assert effects == [(_TARGET, 63)]
        assert outcomes == ["successful"]
    else:
        assert not effects
        assert outcomes in (["rejected"], ["partial"])
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("route", ["script", "composite"])
@pytest.mark.parametrize(
    "revoked", [False, True, "registration-changed", "unexposed", "unavailable"]
)
async def test_delayed_script_records_suppressed_service_preparation_refusal(
    hass, freezer, monkeypatch, real_store_io, route, revoked, caplog
):
    freezer.move_to("2026-12-02T22:00:00Z")
    script = {
        "type": "script",
        "sequence": [
            {
                "action": "light.scheduled_fixture_turn_on",
                "target": {"entity_id": _TARGET},
                "continue_on_error": True,
            }
        ],
    }
    tool = deepcopy(_REST_TOOL)
    tool["spec"]["name"] = "delayed_script_service"
    tool["function"] = (
        script
        if route == "script"
        else {
            "type": "composite",
            "scheduling": {"mode": "deferred", "targets": "dynamic"},
            "sequence": [script],
        }
    )
    _, manager, record, caller, _ = await _schedule(hass, tool, {})
    effects = await _install_timing_lights(hass, _TARGET)
    # A method-backed entity service uses HA's permission-aware target lookup
    # during receipt preparation. Built-in light.turn_on uses a callable.
    hass.data[LIGHT_COMPONENT].async_register_entity_service(
        "scheduled_fixture_turn_on", {}, "async_turn_on"
    )
    caplog.set_level(logging.INFO, logger=manager.__class__.__module__)

    preparing = asyncio.Event()
    release = asyncio.Event()
    build_identity = ha_service_compat._entity_target_identity

    async def pause_before_live_lookup(*args, **kwargs):
        # The Script has already authorized the call. Let the real HA auth
        # lookup inside service preparation observe any revocation.
        preparing.set()
        await release.wait()
        return await build_identity(*args, **kwargs)

    monkeypatch.setattr(
        ha_service_compat, "_entity_target_identity", pause_before_live_lookup
    )
    async with asyncio.TaskGroup() as tasks:
        execution = tasks.create_task(
            _execute_now(hass, manager, record.call_id, freezer)
        )
        reached = tasks.create_task(preparing.wait())
        try:
            done, _ = await asyncio.wait(
                (reached, execution), return_when=asyncio.FIRST_COMPLETED
            )
            assert reached in done and not effects
            if revoked is True:
                await hass.auth.async_update_user(caller, is_active=False)
            elif revoked == "unexposed":
                async_expose_entity(hass, conversation.DOMAIN, _TARGET, False)
            elif revoked == "unavailable":
                hass.states.async_set(_TARGET, STATE_UNAVAILABLE)
            elif revoked == "registration-changed":
                hass.services.async_remove("light", "scheduled_fixture_turn_on")
                hass.data[LIGHT_COMPONENT].async_register_entity_service(
                    "scheduled_fixture_turn_on", {}, "async_turn_on"
                )
        finally:
            release.set()

    await hass.async_block_till_done()
    outcomes = [
        item.getMessage().split(" outcome=", 1)[1].split()[0]
        for item in caplog.records
        if item.name == manager.__class__.__module__
        and " outcome=" in item.getMessage()
    ]
    if revoked:
        assert not effects
        assert outcomes in (["rejected"], ["partial"])
    else:
        assert effects == [(_TARGET, None)]
        assert outcomes == ["successful"]
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("future", [False, True])
@pytest.mark.parametrize(
    "declaration", ["wrapper-branch", "row-branch", "wrapper-pattern", "row-pattern"]
)
async def test_native_projects_only_fields_declared_for_the_accepted_input(
    hass, freezer, monkeypatch, real_store_io, api, future, declaration
):
    freezer.move_to("2026-12-02T22:00:00Z")
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["name"] = "approved_light_action"
    row_schema = {
        "type": "object",
        "properties": {
            "domain": {"type": "string"},
            "service": {"type": "string"},
            "service_data": {"type": "object"},
        },
        "required": ["domain", "service", "service_data"],
    }
    parameters = {
        "type": "object",
        "properties": {
            "list": {"type": "array", "items": row_schema},
            "delay": _REST_TOOL["spec"]["parameters"]["properties"]["delay"],
        },
        "required": ["list"],
    }
    on_row = declaration.startswith("row")
    declared = row_schema if on_row else parameters
    conditional = declaration.endswith("branch")
    if conditional:
        declared["properties"]["mode"] = {"type": "string"}
        declared["anyOf"] = [
            {
                "properties": {
                    "mode": {"const": "confirm"},
                    "approved": {"const": True},
                },
                "required": ["mode", "approved"],
            },
            {"properties": {"mode": {"const": "other"}}, "required": ["mode"]},
        ]
    else:
        declared["patternProperties"] = {"^approval_[0-9]+$": {"const": True}}
    tool["spec"]["parameters"] = parameters
    agent = await _timed_agent(hass, api, tool=tool, opt_in=False)
    effects = await _install_timing_lights(hass, _TARGET)
    _, text, _ = _wire_formats(api)
    manager = delayed_tool_manager(hass)
    assert manager is not None

    for accepted in (False, True):
        action = _timing_light_action(_TARGET, brightness=64)
        args = {"list": [action]}
        if future:
            args["delay"] = {"seconds": 30}
        target = action if on_row else args
        if conditional:
            target.update(mode="confirm" if accepted else "other", approved=True)
        else:
            target["approval_3" if accepted else "approval_unmatched"] = True
        wire = [_wire_batch(api, (f"case-{accepted}", tool["spec"]["name"], args))]
        if accepted:
            wire.append(text("Accepted."))
        _install_wire(monkeypatch, agent, wire)
        result = await _converse(hass, agent, "Set the fixture light")
        if not accepted:
            assert result.response.error_code
            assert not effects and not manager._records
            continue
        assert _speech(result) == "Accepted."
        if future:
            assert not effects
            (record,) = manager._records.values()
            assert record.native_plan is not None
            assert record.native_plan.actions[0].service_data == action["service_data"]
            await _execute_now(hass, manager, record.call_id, freezer)
            assert not await manager._async_execute_due(record.call_id)
        assert effects == [(_TARGET, 64)]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("declaration", ["branch", "pattern"])
async def test_authored_row_timing_holds_overlapping_writes_before_native_projection(
    hass, freezer, monkeypatch, real_store_io, api, declaration
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    name = tool["spec"]["name"] = "custom_timed_lights"
    now_schema = {"const": _NOW}
    row_schema = {"type": "object"}
    if declaration == "branch":
        row_schema["anyOf"] = [
            {"properties": {"timing": now_schema}, "required": ["timing"]},
            {"not": {"required": ["timing"]}},
        ]
    else:
        row_schema["patternProperties"] = {"^timing$": now_schema}
    tool["spec"]["parameters"] = {
        "type": "object",
        "properties": {"list": {"type": "array", "items": row_schema}},
        "required": ["list"],
    }
    agent = await _timed_agent(hass, api, tool=tool)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    manager = delayed_tool_manager(hass)
    assert manager is not None
    _, text, _ = _wire_formats(api)
    target = _timing_light_action(_TARGET, brightness=64)
    separate = _timing_light_action(_OTHER, brightness=81)

    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                ("overlap", name, {"list": [target], "timing": _NOW}),
                (
                    "conflict",
                    name,
                    {"list": [{**target, "timing": _NOW}], "timing": _LATER},
                ),
                (
                    "independent",
                    name,
                    {"list": [{**separate, "timing": _NOW}], "timing": _NOW},
                ),
            )
        ],
    )
    result = await _converse(hass, agent, "Set one light at 11 pm and the other now")
    assert result.response.error_code
    assert effects == [(_OTHER, 81)]
    assert not manager._records
    stored = await manager._store.async_load()
    assert stored is None or stored["calls"] == []

    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api, ("valid", name, {"list": [target], "timing": _LATER})),
            text("Scheduled."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Set the fixture light at 11 pm")) == (
        "Scheduled."
    )
    (record,) = manager._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert effects == [(_OTHER, 81)]
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not await manager._async_execute_due(record.call_id)
    assert effects == [(_OTHER, 81), (_TARGET, 64)]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("future", [False, True])
@pytest.mark.parametrize("location", ["wrapper", "row"])
async def test_required_native_confirmation_checks_its_pattern_value(
    hass, freezer, monkeypatch, real_store_io, api, future, location
):
    freezer.move_to("2026-12-02T22:00:00Z")
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    name = tool["spec"]["name"] = "required_confirmation"
    row = {"type": "object"}
    parameters = {
        "type": "object",
        "properties": {
            "list": {"type": "array", "items": row},
            "delay": _REST_TOOL["spec"]["parameters"]["properties"]["delay"],
        },
        "required": ["list"],
    }
    confirmed_schema = row if location == "row" else parameters
    confirmed_schema.setdefault("required", []).append("confirmed")
    confirmed_schema["patternProperties"] = {"^confirmed$": {"const": True}}
    tool["spec"]["parameters"] = parameters
    agent = await _timed_agent(hass, api, tool=tool, opt_in=False)
    effects = await _install_timing_lights(hass, _TARGET)
    _, text, _ = _wire_formats(api)
    manager = delayed_tool_manager(hass)
    assert manager is not None

    for confirmed in (False, True):
        action = _timing_light_action(_TARGET, brightness=73)
        args = {"list": [action]}
        if future:
            args["delay"] = {"seconds": 30}
        (action if location == "row" else args)["confirmed"] = confirmed
        wire = [_wire_batch(api, (f"confirmation-{confirmed}", name, args))]
        if confirmed:
            wire.append(text("Accepted."))
        _install_wire(monkeypatch, agent, wire)
        result = await _converse(hass, agent, "Set the fixture light")
        if not confirmed:
            assert result.response.error_code
            assert not effects and not manager._records
            stored = await manager._store.async_load()
            assert stored is None or stored["calls"] == []
            continue
        assert _speech(result) == "Accepted."
        if future:
            assert not effects
            (record,) = manager._records.values()
            await _execute_now(hass, manager, record.call_id, freezer)
            assert not await manager._async_execute_due(record.call_id)
        assert effects == [(_TARGET, 73)]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("schema", ["default", "picker"])
async def test_stock_native_call_avoids_authored_schema_worker(
    hass, monkeypatch, api, schema
):
    from custom_components.extended_openai_conversation_responses.built_in_functions import (
        BUILT_IN_FUNCTION_PRESETS,
    )

    tool = DEFAULT_CONF_FUNCTION_TOOLS[0]
    if schema == "picker":
        tool = next(
            preset["tool"]
            for preset in BUILT_IN_FUNCTION_PRESETS
            if preset["label"] == "Execute services"
        )
    agent = await _timed_agent(hass, api, tool=tool)
    effects = await _install_timing_lights(hass, _TARGET)
    _, text, _ = _wire_formats(api)

    def unexpected_worker(*args):
        pytest.fail("The trusted stock contract does not need a schema worker")

    monkeypatch.setattr(
        native_action_plan, "match_native_schema_keys", unexpected_worker
    )
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                (
                    "stock",
                    tool["spec"]["name"],
                    {
                        "list": [_timing_light_action(_TARGET, brightness=62)],
                        "timing": _NOW,
                    },
                ),
            ),
            text("Accepted."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Set the fixture light")) == "Accepted."
    assert effects == [(_TARGET, 62)]


@pytest.mark.parametrize("condition", ["reference", "conditional"])
@pytest.mark.parametrize("future", [False, True])
async def test_request_rule_native_checks_rendered_required_inputs(
    hass, freezer, monkeypatch, real_store_io, condition, future
):
    from tests_real_ha.test_cross_feature_acceptance import _agent, _provider, _say
    from tests_real_ha.test_request_rules_script_semantics import _local

    freezer.move_to("2026-12-02T22:00:00Z")
    name = "confirmed_rule"
    row = {
        "type": "object",
        "properties": {
            "domain": {"type": "string"},
            "service": {"type": "string"},
            "service_data": {"type": "object"},
            "confirmed": {"const": True},
        },
        "required": ["domain", "service", "service_data"],
    }
    parameters = {
        "type": "object",
        "properties": {
            "list": {"type": "array", "items": row},
            "delay": _REST_TOOL["spec"]["parameters"]["properties"]["delay"],
        },
        "required": ["list"],
    }
    if condition == "reference":
        parameters["$defs"] = {"approval": {"required": ["confirmed"]}}
        row["$ref"] = "#/$defs/approval"
    else:
        row.update(
            {
                "if": {"properties": {"domain": {"const": "light"}}},
                "then": {"required": ["confirmed"]},
            }
        )
    tool = {
        "spec": {
            "name": name,
            "description": "Set a fixture light",
            "parameters": parameters,
        },
        "function": {"type": "native", "name": "execute_service"},
    }
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_FUNCTION_TOOLS,
        DOMAIN,
    )

    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    sent = _provider(monkeypatch, agent, [])
    effects = await _install_timing_lights(hass, _TARGET)
    manager = delayed_tool_manager(hass)
    assert manager is not None
    for confirmed in (False, True):
        action = _timing_light_action(_TARGET, brightness=63)
        if confirmed:
            action["confirmed"] = "{{ true }}"
        args = {"list": [action]}
        if future:
            args["delay"] = {"seconds": 30}
        phrase = f"Run approval fixture {int(confirmed)}"
        await agent._request_rules.async_create(
            _local(
                [
                    {
                        "action": f"{DOMAIN}.call_function",
                        "data": {"function": name, "arguments": args},
                    }
                ],
                phrase=phrase,
            )
        )
        reply = await _say(hass, agent, phrase)
        if not confirmed:
            assert reply.response.error_code
            assert not effects and not manager._records
            stored = await manager._store.async_load()
            assert stored is None or stored["calls"] == []
            continue
        assert _speech(reply) == "Done"
        if future:
            assert not effects
            (record,) = manager._records.values()
            await _execute_now(hass, manager, record.call_id, freezer)
            assert not await manager._async_execute_due(record.call_id)
        assert effects == [(_TARGET, 63)]
    assert not sent
