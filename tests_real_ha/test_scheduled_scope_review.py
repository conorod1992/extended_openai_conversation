"""Verify fixed target scope and delayed authority at the service boundary."""

import asyncio
from copy import deepcopy

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.extended_openai_conversation_responses import native_action_plan
from custom_components.extended_openai_conversation_responses.const import (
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


@pytest.mark.parametrize("revoke", ["previous_read", "write_preparation", "none"])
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
    _, manager, record, caller, _ = await _schedule(hass, tool, {})
    entered, release = asyncio.Event(), asyncio.Event()
    update = web._private_rest_update

    async def read(method, url, _data):
        if revoke == "previous_read":
            entered.set()
            await release.wait()
        return AiohttpClientMockResponse(method=method, url=url, status=204)

    async def pause(data, **kwargs):
        if str(data._resource) == write_url and revoke == "write_preparation":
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
                await hass.auth.async_update_user(caller, is_active=False)
            finally:
                release.set()
    assert [call[0] for call in aioclient_mock.mock_calls] == (
        ["GET", "POST"] if revoke == "none" else ["GET"]
    )
    assert (await manager._store.async_load())["calls"] == []
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("placement", ["single", "batch", "record"])
async def test_authored_confirmations_are_validated_without_reaching_the_service(
    hass, monkeypatch, api, placement
):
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
        parameters = {
            "type": "object",
            "properties": {"list": {"type": "array", "items": item}},
            "required": ["list"],
            "additionalProperties": False,
        }
        confirmation = item if placement == "record" else parameters
    confirmation["properties"]["confirmed"] = {"type": "boolean", "const": True}
    confirmation["required"].append("confirmed")
    tool["spec"]["parameters"] = parameters
    agent = await _timed_agent(hass, api, tool=tool)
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
            assert result.response.error_code and not effects
