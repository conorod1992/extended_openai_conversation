"""Energy disclosure is limited to complete, understood, readable entries."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.functions import native


def _preferences():
    return {
        "energy_sources": [
            {
                "type": "solar",
                "stat_energy_from": "sensor.solar",
                "name": "Roof",
                "config_entry_solar_forecast": ["forecast-id"],
            },
            {
                "type": "grid",
                "stat_energy_from": "sensor.grid",
                "stat_cost": "sensor.cost",
                "entity_energy_price": None,
                "number_energy_price": None,
                "cost_adjustment_day": 2,
                "name": "Private tariff",
            },
            {
                "type": "battery",
                "stat_energy_from": "sensor.discharge",
                "stat_energy_to": "sensor.charge",
                "stat_rate": "sensor.power",
                "power_config": {
                    "stat_rate_from": "sensor.power",
                    "stat_rate_to": "sensor.power_to",
                },
                "stat_soc": "sensor.soc",
                # Older HA rejects this field and would drop the whole battery,
                # leaving the nested power reference check untested.
                **(
                    {"capacity": 12}
                    if "capacity" in native.energy.data.BatterySourceType.__annotations__
                    else {}
                ),
                "name": "Private battery",
            },
        ],
        "device_consumption": [
            {
                "stat_consumption": "sensor.parent",
                "stat_rate": "sensor.parent_power",
                "name": "Private appliance",
            },
            {"stat_consumption": "sensor.child", "included_in_stat": "sensor.parent"},
            {
                "stat_consumption": "sensor.grandchild",
                "included_in_stat": "sensor.child",
            },
            {"stat_consumption": "sensor.kettle", "name": "Kettle"},
        ],
        "device_consumption_water": [{"stat_consumption": "sensor.water"}],
    }


@pytest.mark.parametrize("visibility", ["all", "mixed", "none"])
async def test_energy_filtered_copy_and_private_metadata(hass, monkeypatch, visibility):
    data = _preferences()
    original = deepcopy(data)
    allowed = native._energy_entity_ids(data)
    if visibility == "mixed":
        allowed -= {
            "sensor.cost",
            "sensor.power_to",
            "sensor.parent_power",
            "sensor.water",
        }
    elif visibility == "none":
        allowed = set()
    monkeypatch.setattr(
        native.energy,
        "async_get_manager",
        AsyncMock(return_value=SimpleNamespace(data=data)),
    )
    result = await native.NativeFunction().get_energy(
        hass, {}, {}, None, [{"entity_id": value} for value in allowed]
    )
    if visibility == "all":
        assert result == original
    elif visibility == "mixed":
        assert result == {
            "energy_sources": [data["energy_sources"][0]],
            "device_consumption": [data["device_consumption"][-1]],
            "device_consumption_water": [],
        }
        assert "Private" not in repr(result)
        assert "capacity" not in repr(result) and "cost_adjustment_day" not in repr(
            result
        )
    else:
        assert result == {key: [] for key in data}
    assert native._energy_entity_ids(result) <= allowed
    if native.energy.data.STORAGE_VERSION == 2:
        from homeassistant.components.energy.resources import (
            LEGACY_ENERGY_SOURCE_SCHEMA,
        )

        validate_sources = LEGACY_ENERGY_SOURCE_SCHEMA
        validate_device = native.energy.data.LEGACY_DEVICE_CONSUMPTION_SCHEMA
    else:
        validate_sources = native.energy.data.ENERGY_SOURCE_SCHEMA
        validate_device = native.energy.data.DEVICE_CONSUMPTION_SCHEMA
    for source in result["energy_sources"]:
        validate_sources([source])
    for key in ("device_consumption", "device_consumption_water"):
        for device in result[key]:
            validate_device(device)
    assert data == original
    if result["energy_sources"]:
        result["energy_sources"][0]["config_entry_solar_forecast"].append("changed")
        assert data == original


@pytest.mark.parametrize(
    "field,value",
    [
        ("resource", "private"),
        ("rate_config", {"stat_rate_from": "sensor.gas"}),
        ("stat_cost", "sensor.hidden"),
        ("entity_energy_price", "sensor.hidden"),
        ("stat_energy_from", "unverifiable statistic syntax"),
        ("entity_energy_price", "external:price_is_not_an_entity"),
        ("unexpected", {"entity_id": "sensor.hidden", "secret": "private metadata"}),
    ],
)
def test_unknown_or_unverifiable_source_is_omitted(field, value):
    source = {"type": "gas", "stat_energy_from": "sensor.gas", field: value}
    data = {"energy_sources": [source], "private_metadata": "do not disclose"}
    assert native._filtered_energy_preferences(data, {"sensor.gas"}) == {
        "energy_sources": [],
        "device_consumption": [],
    }


@pytest.mark.parametrize(
    "entry",
    [
        None,
        [],
        {},
        {"type": "future", "name": "secret"},
        {"type": "solar", "stat_energy_from": ["sensor.visible"]},
    ],
)
def test_unknown_structures_fail_conservatively(entry):
    assert native._filtered_energy_preferences(
        {"energy_sources": [entry]}, {"sensor.visible"}
    ) == {
        "energy_sources": [],
        "device_consumption": [],
    }


def test_external_statistics_do_not_bypass_nested_entity_price_authority():
    source = {
        "type": "grid",
        "stat_energy_from": "utility:import",
        "stat_cost": "utility:cost",
        "stat_energy_to": "utility:export",
        "stat_compensation": "utility:compensation",
        "cost_adjustment_day": 0,
    }
    data = {"energy_sources": [source], "device_consumption": []}
    assert native._filtered_energy_preferences(data, set()) == data
    source["entity_energy_price_export"] = "sensor.hidden_price"
    source["name"] = "Private export tariff"
    assert native._filtered_energy_preferences(data, set()) == {
        "energy_sources": [],
        "device_consumption": [],
    }


@pytest.mark.parametrize(
    "data",
    [
        {"unknown": [{"name": "private"}]},
        {"devices": [], "energy_sources": []},
    ],
)
def test_incompatible_energy_layout_is_not_reported_as_empty(data):
    with pytest.raises(native.HomeAssistantError, match="preferences format") as err:
        native._filtered_energy_preferences(data, set())
    assert "private" not in str(err.value)


def test_legacy_sources_keep_the_same_scope_as_unified_resources():
    """HA Dev also accepts heat through its legacy validation adapter."""
    gas = {"type": "gas", "stat_energy_from": "sensor.gas"}
    water = {"type": "water", "stat_energy_from": "sensor.water"}
    heat = {"type": "heat", "stat_energy_from": "sensor.heat", "name": "Private"}
    data = {"energy_sources": [gas, heat, water]}
    result = native._filtered_energy_preferences(data, native._energy_entity_ids(data))
    assert result == {"energy_sources": [gas, water], "device_consumption": []}


def test_missing_energy_converter_fails_closed_even_for_readable_entries(monkeypatch):
    """A missing Core adapter must not leak the raw format or imply no sources."""
    monkeypatch.delattr(native.energy.data, "source_to_legacy", raising=False)
    data = {
        "sources": [
            {
                "resource": "electricity",
                "type": "production",
                "stat_energy_from": "sensor.solar",
                "name": "Private roof",
            }
        ],
        "devices": [],
    }
    with pytest.raises(native.HomeAssistantError, match="preferences format") as err:
        native._filtered_energy_preferences(data, {"sensor.solar"})
    assert "Private" not in str(err.value)
    assert "solar" not in str(err.value)


def test_current_energy_layout_resource_isolation_and_nested_authority():
    """Exercise the manager shape on each HA, not just the WebSocket shape."""
    prefs = _preferences()
    water = prefs["device_consumption_water"]
    water.extend(
        [
            {"stat_consumption": "sensor.orphan", "included_in_stat": "sensor.kettle"},
            {"stat_consumption": "sensor.tap", "included_in_stat": "sensor.water"},
        ]
    )
    prefs["device_consumption_gas"] = [{"stat_consumption": "sensor.gas"}]
    prefs["fixed_costs"] = [{"name": "Private fee", "entity_amount": "sensor.fee"}]
    data = deepcopy(prefs)
    if native.energy.data.STORAGE_VERSION == 2:
        from homeassistant.components.energy.data import source_from_legacy

        data = {
            "sources": [
                source_from_legacy(source) for source in prefs["energy_sources"]
            ],
            "devices": [
                {"resource": resource, **item}
                for key, resource in [
                    ("device_consumption", "electricity"),
                    ("device_consumption_water", "water"),
                    ("device_consumption_gas", "gas"),
                ]
                for item in prefs[key]
            ],
            "fixed_costs": prefs["fixed_costs"],
        }
        data["sources"].extend(
            [
                {"type": "future", "resource": "electricity", "name": "Private"},
                {
                    "type": "meter",
                    "resource": "heat",
                    "stat_energy_from": "sensor.heat",
                },
            ]
        )
        data["devices"].extend(
            [
                {"stat_consumption": "sensor.heat", "resource": "heat"},
                {"stat_consumption": "sensor.unknown", "resource": "future"},
                {
                    "stat_consumption": "sensor.broken",
                    "resource": "water",
                    "secret": "Private",
                },
            ]
        )
    before = deepcopy(data)
    allowed = native._energy_entity_ids(data)
    result = native._filtered_energy_preferences(data, allowed)
    assert result == {
        "energy_sources": prefs["energy_sources"],
        "device_consumption": prefs["device_consumption"],
        "device_consumption_water": [water[0], water[2]],
        "device_consumption_gas": prefs["device_consumption_gas"],
    }
    # Excluding a nested power reference must drop the whole battery,
    # even with the new rate_config key. Do not retain orphaned children.
    restricted = native._filtered_energy_preferences(
        data, allowed - {"sensor.power_to", "sensor.parent_power", "sensor.cost"}
    )
    assert restricted["energy_sources"] == [prefs["energy_sources"][0]]
    assert restricted["device_consumption"] == [prefs["device_consumption"][-1]]
    assert "Private" not in repr(restricted)
    result["energy_sources"][0]["config_entry_solar_forecast"].clear()
    assert data == before
