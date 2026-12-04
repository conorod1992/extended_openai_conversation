"""Exercise the stock service plan through both provider wires and real HA Stores."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
import json
from pathlib import Path

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DELAYED_TOOL_STORAGE_KEY,
    DelayedToolCall,
    DelayedToolManager,
    ScheduledActionOwner,
    tool_definition_fingerprint,
)
from custom_components.extended_openai_conversation_responses.ha_schema import (
    schema_for_ha,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    is_tool_result_content,
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.strict_store import (
    PropagatingWriteStore,
)
from homeassistant.components import conversation
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.chat_session import DATA_CHAT_SESSION
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from tests.ha_store_test_helpers import invalidate_store_cache
from tests_real_ha.test_delayed_tool_due_reauthorization import _execute_now
from tests_real_ha.test_exact_action_timing import (
    _NAME,
    _converse,
    _install_timing_lights,
    _timed_agent,
    _timing_light_action,
    _wire_batch,
    _wire_formats,
    _wire_result,
)
from tests_real_ha.test_provider_wire_e2e import _install_wire, _speech

_APIS = (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS)
_TARGET = "light.planned_target"
_OTHER = "light.planned_other"
_NOW = {"mode": "now"}
_LATER = {"mode": "at", "local_time": "2026-12-02T23:00:00"}


@pytest.fixture
def real_store_io():
    """Use native Store envelope reads and atomic disk writes."""


def _call(call_id, timing, *actions):
    return call_id, _NAME, {"list": list(actions), "timing": timing}


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("failure", ["none", "refused", "unconfirmed"])
async def test_native_plan_orders_effects_by_durable_admission(
    hass, freezer, monkeypatch, real_store_io, api, failure
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    save = manager._store.async_save
    faults = 0

    async def save_plan(payload):
        nonlocal faults
        if any(call["status"] == "pending" for call in payload["calls"]):
            assert effects == [(_OTHER, 80)]
            faults += 1
            if failure == "refused":
                raise OSError("fixture refused queue write")
            if failure == "unconfirmed":
                if faults == 1:
                    await save(payload)
                raise OSError("fixture lost queue acknowledgement")
        await save(payload)

    monkeypatch.setattr(manager._store, "async_save", save_plan)
    _, text, _ = _wire_formats(api)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                _call(
                    "dependent", _NOW, _timing_light_action(_TARGET, service="turn_off")
                ),
                _call("independent", _NOW, _timing_light_action(_OTHER, brightness=80)),
                _call("future", _LATER, _timing_light_action(_TARGET, brightness=55)),
            ),
            text("Scheduled."),
        ],
    )
    reply = await _converse(hass, agent, "Turn one light off now and back on at 11 pm")
    if failure == "none":
        assert _speech(reply) == "Scheduled."
        assert effects == [(_OTHER, 80), (_TARGET, "off")]
        (record,) = manager._records.values()
        assert (
            _wire_result(api, wire.requests[1], "future")["action_id"] == record.call_id
        )
    else:
        assert reply.response.error_code is not None
        assert effects == [(_OTHER, 80)]
        if failure == "refused":
            assert not manager._records
            return
        (record,) = manager._records.values()

    assert record.native_plan is not None
    assert record.native_plan.due_at == record.due_at == "2026-12-02T23:00:00+00:00"
    assert record.native_plan.actions[0].service_data["brightness"] == 55
    assert record.native_plan.actions[0].scope[0][0] == _TARGET
    assert (await manager._store.async_load())["calls"] == [record.as_dict()]
    await _execute_now(hass, manager, record.call_id, freezer)
    assert effects.count((_TARGET, 55)) == 1
    assert not await manager._async_execute_due(record.call_id)
    assert (await manager._store.async_load())["calls"] == []


@pytest.mark.parametrize("api", _APIS)
async def test_malformed_native_record_refuses_entire_immediate_batch(
    hass, monkeypatch, api
):
    agent = await _timed_agent(hass, api, recovery=True)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    _, text, _ = _wire_formats(api)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                _call(
                    "batch",
                    _NOW,
                    _timing_light_action(_TARGET, brightness=55),
                    {**_timing_light_action(_OTHER, brightness=80), "surprise": 1},
                ),
            ),
            text("Please correct the action."),
        ],
    )
    await _converse(hass, agent, "Set both lights now")
    assert not effects
    assert "accept only domain, service and service_data" in str(
        _wire_result(api, wire.requests[1], "batch")
    )


@pytest.mark.parametrize("api", _APIS)
async def test_native_alias_preserves_service_schema_payload(hass, monkeypatch, api):
    agent = await _timed_agent(hass, api)
    await _install_timing_lights(hass, _TARGET)
    effects = []
    validations = []

    def schema(data):
        validations.append(dict(data))
        return vol.Schema({"entity_id": [str], "delay": vol.Coerce(int)})(data)

    async def apply(call):
        effects.append(dict(call.data))

    hass.services.async_register(
        "light", "apply_fixture", apply, schema=schema_for_ha(schema)
    )
    _, text, _ = _wire_formats(api)
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                _call(
                    "alias",
                    _NOW,
                    {
                        "domain": "LIGHT",
                        "service": "APPLY_FIXTURE",
                        "entity_id": [_TARGET],
                        "data": {"delay": "7"},
                    },
                ),
            ),
            text("Done."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Apply the fixture now")) == "Done."
    assert validations == [{"entity_id": [_TARGET], "delay": "7"}]
    assert effects == [{"entity_id": [_TARGET], "delay": 7}]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("outcome", ["partial", "uncertain"])
async def test_native_batch_reports_receipts_and_refuses_replay(
    hass, monkeypatch, api, outcome
):
    agent = await _timed_agent(hass, api, recovery=True)
    await _install_timing_lights(hass, _TARGET)
    effects = []

    async def first(call):
        effects.append("first")
        if outcome == "partial":
            hass.services.async_remove("light", "second_fixture")

    async def second(call):
        effects.append("second")
        raise HomeAssistantError("fixture lost acknowledgement after effect")

    hass.services.async_register("light", "first_fixture", first)
    hass.services.async_register("light", "second_fixture", second)
    actions = [
        _timing_light_action(_TARGET, service="first_fixture"),
        _timing_light_action(_TARGET, service="second_fixture"),
    ]
    _, text, _ = _wire_formats(api)
    _install_wire(monkeypatch, agent, [text("Ready.")])
    conversation_id = (await _converse(hass, agent, "Hello")).conversation_id
    _install_wire(
        monkeypatch, agent, [_wire_batch(api, _call("batch", _NOW, *actions))]
    )
    failed = await _converse(hass, agent, "Apply the fixture actions", conversation_id)
    assert failed.response.error_code is not None
    session = hass.data[DATA_CHAT_SESSION][conversation_id]
    with conversation.async_get_chat_log(hass, session) as log:
        (result,) = [item for item in log.content if is_tool_result_content(item)]
        status = tool_result_data(result)["result"]
        assert status["effect_outcome"] == outcome
        assert status["completed_actions"] == [1]
        assert status["uncertain_actions"] == ([2] if outcome == "uncertain" else [])
    retry = actions[1] if outcome == "uncertain" else actions[0]
    _install_wire(monkeypatch, agent, [_wire_batch(api, _call("retry", _NOW, retry))])
    await _converse(hass, agent, "Try again", conversation_id)
    assert effects == (["first", "second"] if outcome == "uncertain" else ["first"])


async def test_native_plan_refuses_expanded_area_at_due_time(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, API_MODE_RESPONSES)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    area = ar.async_get(hass).async_create("Planned area")
    registry = er.async_get(hass)
    registry.async_update_entity(_TARGET, area_id=area.id)
    _, text, _ = _wire_formats(API_MODE_RESPONSES)
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                API_MODE_RESPONSES,
                _call(
                    "plan",
                    _LATER,
                    _timing_light_action(None, area_id=[area.id], brightness=55),
                ),
            ),
            text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Set the area lights at 11 pm"))
        == "Scheduled."
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.native_plan is not None
    assert record.native_plan.actions[0].scope == (
        (_TARGET, registry.async_get(_TARGET).id),
    )
    registry.async_update_entity(_OTHER, area_id=area.id)
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not effects


async def test_native_plan_refuses_changed_prepared_effect_at_due_time(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, API_MODE_CHAT_COMPLETIONS)
    await _install_timing_lights(hass, _TARGET)
    effective_amount = 1
    effects = []

    def schema(data):
        return {**data, "amount": effective_amount}

    async def apply(call):
        effects.append(call.data["amount"])

    hass.services.async_register(
        "light", "apply_fixture", apply, schema=schema_for_ha(schema)
    )
    _, text, _ = _wire_formats(API_MODE_CHAT_COMPLETIONS)
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                API_MODE_CHAT_COMPLETIONS,
                _call(
                    "plan",
                    _LATER,
                    _timing_light_action(_TARGET, service="apply_fixture"),
                ),
            ),
            text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Apply the fixture at 11 pm"))
        == "Scheduled."
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.native_plan is not None
    assert record.native_plan.actions[0].effect_identity
    effective_amount = 2
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not effects


async def _close_waiters(manager):
    for call_id in list(manager._tasks):
        task = manager._tasks.pop(call_id)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


@pytest.mark.parametrize("api", _APIS)
async def test_native_queue_upgrade_restore_and_older_reader(
    hass, freezer, monkeypatch, real_store_io, api
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    initial = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    _, text, _ = _wire_formats(api)
    legacy_due = (dt_util.utcnow() + timedelta(hours=2)).isoformat()
    from custom_components.extended_openai_conversation_responses.agent_config import (
        configured_function_tools_from_data,
    )

    (definition,) = configured_function_tools_from_data(agent.subentry.data)
    legacy = DelayedToolCall(
        "saved-legacy-id",
        agent.entry.entry_id,
        agent.subentry.subentry_id,
        _NAME,
        {"list": [_timing_light_action(_OTHER, brightness=95)]},
        legacy_due,
        dt_util.utcnow().isoformat(),
        definition_fingerprint=tool_definition_fingerprint(definition),
    )
    key = DELAYED_TOOL_STORAGE_KEY
    await Store(hass, 1, key, private=True, atomic_writes=True).async_save(
        {"calls": [legacy.as_dict()]}
    )
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    assert manager._records[legacy.call_id] == legacy
    hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER] = manager
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                _call("plan", _LATER, _timing_light_action(_TARGET, brightness=55)),
            ),
            text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Set the light at 11 pm")) == "Scheduled."
    )
    plan = next(
        record for record in manager._records.values() if record.native_plan is not None
    )
    await _close_waiters(manager)
    path = Path(manager._store.path)
    snapshot = path.read_bytes()
    assert json.loads(snapshot)["version"] == 2
    # Exercise the actual rollback reader against an untouched restored envelope.
    await manager._store.async_remove()
    path.write_bytes(snapshot)
    invalidate_store_cache(manager._store)
    with pytest.raises(UnsupportedStorageVersionError):
        await Store(hass, 1, key).async_load()
    older_guarded_store = PropagatingWriteStore(
        hass, 1, key, private=True, atomic_writes=True
    )
    with pytest.raises(UnsupportedStorageVersionError):
        await older_guarded_store.async_load()
    with pytest.raises(UnsupportedStorageVersionError):
        await older_guarded_store.async_save({"calls": []})
    assert path.read_bytes() == snapshot
    assert not effects

    owner = ScheduledActionOwner(
        agent.entry.entry_id, agent.subentry.subentry_id, administrator=True
    )
    queued = await manager.async_list_scheduled_actions(owner)
    assert len(queued["actions"]) == 2
    for action in queued["actions"]:
        cancelled = await manager.async_cancel_scheduled_action(
            owner, action["action_id"]
        )
        assert cancelled["status"] == "cancelled"
    empty_snapshot = path.read_bytes()
    empty = json.loads(empty_snapshot)
    assert empty["version"] == 2 and empty["data"]["calls"] == []
    with pytest.raises(UnsupportedStorageVersionError):
        await Store(hass, 1, key).async_load()
    assert path.read_bytes() == empty_snapshot

    stripped = json.loads(snapshot)
    for raw in stripped["data"]["calls"]:
        if raw["call_id"] == plan.call_id:
            raw.pop("native_plan")
    path.write_text(json.dumps(stripped), encoding="utf-8")
    incomplete = DelayedToolManager(hass)
    await incomplete.async_setup()
    await _execute_now(hass, incomplete, plan.call_id, freezer)
    assert not effects
    await _close_waiters(incomplete)

    freezer.move_to("2026-12-02T22:00:00Z")
    path.write_bytes(snapshot)
    restored = DelayedToolManager(hass)
    await restored.async_setup()
    assert restored._records == {legacy.call_id: legacy, plan.call_id: plan}
    await _execute_now(hass, restored, plan.call_id, freezer)
    await _execute_now(hass, restored, legacy.call_id, freezer)
    assert effects == [(_TARGET, 55), (_OTHER, 95)]
    assert (await restored._store.async_load())["calls"] == []
    await _close_waiters(initial)
