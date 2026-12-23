"""Native History and Statistics against a real Recorder SQLite database."""

from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from homeassistant.components import conversation, recorder
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.recorder import statistics
from homeassistant.components.recorder.models.statistics import StatisticMeanType
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry

_EXPOSED = [{"entity_id": "sensor.recorder_acceptance"}]


@pytest.mark.parametrize("location", ["default", "custom", "uri"])
async def test_sqlite_function_follows_running_recorder(hass, tmp_path, location):
    import sqlite3

    from custom_components.extended_openai_conversation_responses.functions.sqlite import SqliteFunction

    config = {}
    if location != "default":
        # A stale legacy file is valid SQLite, but is not the running Recorder.
        with sqlite3.connect(hass.config.path("home-assistant_v2.db")) as conn:
            conn.execute("CREATE TABLE stale_marker (value TEXT)")
        path = tmp_path / "configured-recorder.db"
        config["db_url"] = f"sqlite:///{path.as_uri()}?uri=true" if location == "uri" else f"sqlite:///{path.as_posix()}"
    assert await async_setup_component(hass, "recorder", {"recorder": config})
    await hass.async_start()
    await recorder.get_instance(hass).async_block_till_done()
    result = await SqliteFunction().execute(hass, {"query": "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN ('states', 'stale_marker') ORDER BY name"}, {}, None, [])
    assert result == [{"name": "states"}]


async def test_energy_filters_real_assist_read_and_guest_boundaries(
    hass: HomeAssistant, caplog
):
    """A loaded Energy manager must never publish inaccessible source metadata."""
    from copy import deepcopy

    from homeassistant.auth.models import Group
    from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_READ
    from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
    from homeassistant.components import energy
    from pytest_homeassistant_custom_component.common import MockUser

    from custom_components.extended_openai_conversation_responses.ha_permissions import (
        async_setup_ha_permissions,
        bind_active_ha_context,
    )
    from custom_components.extended_openai_conversation_responses.helpers import (
        get_exposed_entities,
    )
    from custom_components.extended_openai_conversation_responses.native_read_scope import (
        native_read_scope,
    )

    ids = [
        f"sensor.energy_{name}"
        for name in ("allowed", "unreadable", "unexposed", "guest_excluded")
    ]
    for entity_id in ids:
        hass.states.async_set(entity_id, "42")
        async_expose_entity(hass, conversation.DOMAIN, entity_id, entity_id != ids[2])
    user = MockUser(
        is_owner=False,
        groups=[
            Group(
                id="energy-reader",
                name="Energy reader",
                policy={
                    CAT_ENTITIES: {
                        ENTITY_ENTITY_IDS: {
                            entity_id: {POLICY_READ: True}
                            for entity_id in ids
                            if entity_id != ids[1]
                        }
                    }
                },
            )
        ],
    )
    user.add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    data = {
        "energy_sources": [
            {
                "type": "solar",
                "stat_energy_from": entity_id,
                "name": f"metadata for {entity_id}",
                "config_entry_solar_forecast": [f"forecast for {entity_id}"],
            }
            for entity_id in ids
        ],
        "device_consumption": [{"stat_consumption": entity_id} for entity_id in ids],
    }
    energy_manager = await energy.async_get_manager(hass)
    stored = deepcopy(data)
    if energy.data.STORAGE_VERSION == 2:
        # Use Core's migration from the 2026.12 layout, not the legacy
        # WebSocket response which still contains both sets of keys.
        stored = await energy_manager._store._async_migrate_func(1, 5, stored)
        assert "sources" in stored and "devices" in stored
        assert "energy_sources" not in stored
    await energy_manager.async_update(stored)
    original = deepcopy(energy_manager.data)
    admitted = [{"entity_id": entity_id} for entity_id in ids]
    # Fixture state creation legitimately appears in HA's own debug log. Only
    # capture the reads below when checking for disclosure by the Energy tool.
    caplog.clear()
    with bind_active_ha_context(Context(user_id=user.id)):
        result = await NativeFunction().get_energy(hass, {}, {}, None, admitted)
        assert result["energy_sources"] == [
            data["energy_sources"][0],
            data["energy_sources"][3],
        ]
        assert result["device_consumption"] == [
            data["device_consumption"][0],
            data["device_consumption"][3],
        ]
        # This is the same live, narrowing resolver used by the Guest dispatch path.
        with native_read_scope(
            lambda: [
                item
                for item in get_exposed_entities(hass)
                if item["entity_id"] != ids[3]
            ]
        ):
            result = await NativeFunction().get_energy(hass, {}, {}, None, admitted)
        assert result["energy_sources"] == [data["energy_sources"][0]]
        assert result["device_consumption"] == [data["device_consumption"][0]]
        async_expose_entity(hass, conversation.DOMAIN, ids[0], False)
        with native_read_scope(lambda: []):
            empty = await NativeFunction().get_energy(hass, {}, {}, None, admitted)
            expected_keys = {"energy_sources", "device_consumption"}
            # Older managers also store separate empty water/gas device lists.
            if energy.data.STORAGE_VERSION == 1:
                expected_keys.update(
                    key
                    for key in ("device_consumption_water", "device_consumption_gas")
                    if key in original
                )
            assert empty == {key: [] for key in expected_keys}
    assert energy_manager.data == original
    for hidden in ids[1:]:
        assert hidden not in repr(result)
        assert hidden not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("current_state", ["later", "unavailable", "unknown"])
async def test_native_history_reads_real_recorder_and_serializes_tool_result(
    hass: HomeAssistant, tmp_path, current_state
) -> None:
    assert await async_setup_component(
        hass,
        "recorder",
        {"recorder": {"db_url": f"sqlite:///{tmp_path / 'history.db'}"}},
    )
    tool = {
        "spec": {
            "name": "acceptance_history",
            "description": "Read known recorded states.",
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_ids": {"type": "array", "items": {"type": "string"}}
                },
            },
        },
        "function": {"type": "native", "name": "get_history"},
        "enabled": True,
    }
    entry = _make_entry(
        "Recorder History Acceptance",
        include_ai_task=False,
        conversation_options={CONF_FUNCTION_TOOLS: yaml.safe_dump([tool])},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", True)

    hass.states.async_set("sensor.recorder_acceptance", "before")
    await hass.async_block_till_done()
    before = hass.states.get("sensor.recorder_acceptance").last_changed
    hass.states.async_set("sensor.recorder_acceptance", "inside")
    await hass.async_block_till_done()
    inside = hass.states.get("sensor.recorder_acceptance").last_changed
    hass.states.async_set("sensor.recorder_acceptance", "later")
    hass.states.async_set("sensor.unrelated_acceptance", "private")
    await hass.async_block_till_done()
    later = hass.states.get("sensor.recorder_acceptance").last_changed
    await hass.async_block_till_done()
    await recorder.get_instance(hass).async_block_till_done()
    between = inside + (later - inside) / 2

    args = {
        "entity_ids": ["sensor.recorder_acceptance"],
        "start_time": (before + timedelta(microseconds=1)).isoformat(),
        "end_time": between.isoformat(),
        "include_start_time_state": False,
        "significant_changes_only": False,
    }
    hass.states.async_set("sensor.recorder_acceptance", current_state)
    await hass.async_block_till_done()
    await recorder.get_instance(hass).async_block_till_done()
    raw = await NativeFunction().get_history(hass, {}, args, None, _EXPOSED)
    assert [[item["state"] for item in group] for group in raw] == [["inside"]], (
        raw,
        before,
        inside,
        later,
    )
    with_boundary = await NativeFunction().get_history(
        hass,
        {},
        {
            **args,
            "start_time": (inside + timedelta(microseconds=1)).isoformat(),
            "include_start_time_state": True,
        },
        None,
        _EXPOSED,
    )
    assert [[item["state"] for item in group] for group in with_boundary] == [
        ["inside"]
    ]

    result = await agent._execute_function_tool(
        tool,
        llm.ToolInput(
            id="recorder-history-call",
            tool_name="acceptance_history",
            tool_args=args,
            external=True,
        ),
        SimpleNamespace(context=Context(), device_id=None),
        _EXPOSED,
    )
    serialized = tool_result_data(result)
    assert "inside" in json.dumps(serialized)
    assert "private" not in json.dumps(serialized)

    # The admitted argument list is not authority once real Assist exposure is
    # revoked. Re-exposing the same entity must restore the ordinary read path.
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", False)
    with pytest.raises(EntityNotExposed):
        await NativeFunction().get_history(hass, {}, args, None, _EXPOSED)
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", True)
    assert await NativeFunction().get_history(hass, {}, args, None, _EXPOSED) == raw


@pytest.mark.parametrize("boundary", ["unexposed", "missing"])
async def test_native_history_preserves_entity_and_exposure_boundaries(
    hass, tmp_path, boundary
):
    assert await async_setup_component(
        hass,
        "recorder",
        {"recorder": {"db_url": f"sqlite:///{tmp_path / 'boundary.db'}"}},
    )
    hass.states.async_set("sensor.recorder_acceptance", "recorded")
    await hass.async_block_till_done()
    await recorder.get_instance(hass).async_block_till_done()
    if boundary == "missing":
        hass.states.async_remove("sensor.recorder_acceptance")
    else:
        hass.states.async_set("sensor.recorder_acceptance", "unavailable")
    # Missing states also leave the live Assist-visible set. An old admitted
    # list must not authorize Recorder access after that boundary closes.
    with pytest.raises(EntityNotExposed):
        await NativeFunction().get_history(
            hass,
            {},
            {"entity_ids": ["sensor.recorder_acceptance"]},
            None,
            _EXPOSED if boundary == "missing" else [],
        )


@pytest.mark.asyncio
async def test_native_statistics_reads_real_recorder_and_enforces_exposure(
    hass: HomeAssistant, tmp_path
) -> None:
    assert await async_setup_component(
        hass,
        "recorder",
        {"recorder": {"db_url": f"sqlite:///{tmp_path / 'statistics.db'}"}},
    )
    hass.states.async_set("sensor.recorder_acceptance", "recorded")
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", True)
    start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(
        hours=2
    )
    for statistic_id, source in (
        ("sensor.recorder_acceptance", "recorder"),
        ("external:acceptance", "external"),
        ("sensor.hidden_acceptance", "recorder"),
    ):
        metadata = {
            "statistic_id": statistic_id,
            "source": source,
            "name": statistic_id,
            "unit_of_measurement": "°C",
            "unit_class": "temperature",
            "has_mean": True,
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
        }
        values = [
            {"start": start, "mean": 21.5, "min": 20.0, "max": 23.0},
            {
                "start": start + timedelta(hours=1),
                "mean": 22.5,
                "min": 21.0,
                "max": 24.0,
            },
        ]
        if source == "recorder":
            statistics.async_import_statistics(hass, metadata, values)
        else:
            statistics.async_add_external_statistics(hass, metadata, values)
    await recorder.get_instance(hass).async_block_till_done()

    args = {
        "statistic_ids": ["sensor.recorder_acceptance", "external:acceptance"],
        "start_time": start.isoformat(),
        "end_time": (start + timedelta(hours=2)).isoformat(),
        "period": "hour",
        "types": {"mean", "min", "max"},
        "units": {"temperature": "°F"},
    }
    result = await NativeFunction().get_statistics(hass, {}, args, None, _EXPOSED)
    assert set(result) == set(args["statistic_ids"])
    for rows in result.values():
        assert len(rows) == 2
        assert [row["start"] for row in rows] == [
            start.timestamp(),
            (start + timedelta(hours=1)).timestamp(),
        ]
        assert rows[0]["mean"] == pytest.approx(70.7)
        assert rows[0]["min"] == pytest.approx(68.0)
        assert rows[0]["max"] == pytest.approx(73.4)
        assert "sum" not in rows[0]
    assert "sensor.hidden_acceptance" not in result
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", False)
    with pytest.raises(EntityNotExposed):
        await NativeFunction().get_statistics(hass, {}, args, None, _EXPOSED)
    async_expose_entity(hass, conversation.DOMAIN, "sensor.recorder_acceptance", True)
    assert (
        await NativeFunction().get_statistics(hass, {}, args, None, _EXPOSED) == result
    )
    with pytest.raises(EntityNotExposed):
        await NativeFunction().get_statistics(
            hass,
            {},
            {**args, "statistic_ids": ["sensor.hidden_acceptance"]},
            None,
            _EXPOSED,
        )

    edge = {
        **args,
        "start_time": "9999-07-30T00:00:00Z",
        "end_time": "9999-07-30T01:00:00Z",
    }
    assert await NativeFunction().get_statistics(hass, {}, edge, None, _EXPOSED) == {}
    edge["period"] = "year"
    with pytest.raises(HomeAssistantError, match="for year statistics"):
        await NativeFunction().get_statistics(hass, {}, edge, None, _EXPOSED)
