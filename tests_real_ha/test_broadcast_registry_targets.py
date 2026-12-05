"""Resolve Broadcast and model entity names against real HA registries."""

import pytest
from attrs import evolve
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.extended_openai_conversation_responses.helpers import (
    get_exposed_entities,
)
from custom_components.extended_openai_conversation_responses.intercom import (
    ANNOUNCE_FEATURE,
    async_get_intercom,
)
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers import intent, label_registry as lr


async def test_broadcast_legacy_composite_targets_live_devices(hass, hass_read_only_user):
    devices = dr.async_get(hass)
    config = MockConfigEntry(domain="test")
    other = MockConfigEntry(domain="test")
    for entry in (config, other):
        entry.add_to_hass(hass)
    first = devices.async_get_or_create(
        config_entry_id=config.entry_id, identifiers={("test", "first")}
    )
    second = devices.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("test", "second")}
    )
    legacy = "a" * 32
    expand = getattr(devices, "async_get_devices_for_composite_device_id", None)
    if expand is not None:
        # Insert the same indexed entries that a migrated storage load produces.
        for device in (first, second):
            devices._devices[device.id] = evolve(device, composite_device_id=legacy)
        assert {device.id for device in expand(legacy)} == {first.id, second.id}

    def satellite(unique_id, device_id, entry):
        entity_id = er.async_get(hass).async_get_or_create(
            "assist_satellite", "test", unique_id, config_entry=entry,
            device_id=device_id,
        ).entity_id
        hass.states.async_set(entity_id, "idle", {ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE})
        return entity_id

    origin = satellite("origin", first.id, config)
    destination = satellite("destination", second.id, other)
    manager = await async_get_intercom(hass)
    if expand is None:
        assert manager.resolve_targets(device_ids=[legacy]) == []
        assert manager.resolve_targets(device_ids=[second.id]) == [destination]
        return
    if create_child := getattr(devices, "async_get_or_create_child", None):
        child = create_child(
            config_entry_id=config.entry_id, identifiers={("test", "child")},
            parent_device_id=first.id, name="Child satellite",
        )
        child_id = satellite("child", child.id, config)
    else:
        child_id = destination
    assert set(manager.resolve_targets(device_ids=[legacy])) == {origin, destination, child_id}
    mixed = manager.resolve_targets(
        device_ids=[legacy, second.id, first.id],
        entity_ids=[destination, origin, child_id],
        origin_device_id=first.id,
    )
    assert sorted(mixed) == sorted({destination, child_id})
    await manager.async_set_enabled(True)
    with pytest.raises(HomeAssistantError, match="does not have permission"):
        await manager.async_send(
            "Restricted", device_ids=[legacy], context=Context(user_id=hass_read_only_user.id),
        )
    assert manager.history() == []


async def test_parent_device_and_label_reach_announcing_child(hass):
    devices = dr.async_get(hass)
    if not hasattr(devices, "async_get_or_create_child"):
        pytest.skip("Core does not support child devices")
    config = MockConfigEntry(domain="test")
    config.add_to_hass(hass)
    parent = devices.async_get_or_create(
        config_entry_id=config.entry_id,
        identifiers={("test", "parent")},
        name="Voice hub",
    )
    label = lr.async_get(hass).async_create("Downstairs speakers")
    devices.async_update_device(parent.id, labels={label.label_id})
    child = devices.async_get_or_create_child(
        config_entry_id=config.entry_id,
        identifiers={("test", "child")},
        parent_device_id=parent.id,
        name="Kitchen endpoint",
    )
    entities = er.async_get(hass)

    def satellite(unique_id, device_id, features=ANNOUNCE_FEATURE):
        entry = entities.async_get_or_create(
            "assist_satellite",
            "test",
            unique_id,
            suggested_object_id=unique_id,
            config_entry=config,
            device_id=device_id,
        )
        hass.states.async_set(
            entry.entity_id, "idle", {ATTR_SUPPORTED_FEATURES: features}
        )
        return entry.entity_id

    kitchen = satellite("kitchen", child.id)
    origin = satellite("origin", parent.id)
    satellite("unavailable_for_announce", child.id, 0)
    manager = await async_get_intercom(hass)
    assert manager.resolve_targets(
        device_ids=[parent.id], origin_device_id=parent.id
    ) == [kitchen]
    assert manager.resolve_targets(
        label_ids=[label.label_id], origin_entity_id=origin
    ) == [kitchen]
    assert manager.resolve_targets(
        entity_ids=[kitchen],
        device_ids=[parent.id, child.id],
        label_ids=[label.label_id],
        origin_entity_id=origin,
    ) == [kitchen]
    catalog = manager.catalog(entity_ids={kitchen})
    assert {item["id"] for item in catalog["devices"]} == {parent.id, child.id}
    assert [item["id"] for item in catalog["labels"]] == [label.label_id]
    assert manager.resolve_named_target("Voice hub", catalog=catalog)["device_ids"] == [
        parent.id
    ]


async def test_computed_assist_alias_is_used_for_broadcast_and_model_context(hass):
    if not hasattr(er, "async_get_entity_aliases"):
        pytest.skip("Core does not support computed aliases")
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "assist_satellite",
        "test",
        "breakfast",
        original_name="Breakfast nook",
    )
    entity_id = entry.entity_id
    registry.async_update_entity(entity_id, aliases=[er.COMPUTED_NAME])
    hass.states.async_set(
        entity_id,
        "idle",
        {
            ATTR_SUPPORTED_FEATURES: ANNOUNCE_FEATURE,
            "friendly_name": "Voice PE Breakfast nook",
        },
    )
    async_expose_entity(hass, "conversation", entity_id, True)
    await hass.async_block_till_done()
    manager = await async_get_intercom(hass)
    if hasattr(intent, "async_get_entity_aliases"):
        assert intent.async_get_entity_aliases(
            hass, registry.async_get(entity_id), state=hass.states.get(entity_id)
        ) == ["Breakfast nook"]
    assert manager.resolve_named_target("Breakfast nook")["entity_ids"] == [entity_id]
    assert next(
        item for item in get_exposed_entities(hass) if item["entity_id"] == entity_id
    )["aliases"] == ["Breakfast nook"]

    registry.async_update_entity(entity_id, original_name="Morning nook")
    await hass.async_block_till_done()
    assert manager.resolve_named_target("Morning nook")["entity_ids"] == [entity_id]
    assert next(
        item for item in get_exposed_entities(hass) if item["entity_id"] == entity_id
    )["aliases"] == ["Morning nook"]

    config = MockConfigEntry(domain="test")
    config.add_to_hass(hass)
    devices = dr.async_get(hass)
    device = devices.async_get_or_create(
        config_entry_id=config.entry_id,
        identifiers={("test", "voice")},
        name="Voice PE",
    )
    registry.async_update_entity(
        entity_id, device_id=device.id, has_entity_name=True, original_name=None
    )
    await hass.async_block_till_done()
    assert next(
        item for item in get_exposed_entities(hass) if item["entity_id"] == entity_id
    )["aliases"] == ["Voice PE"]
    devices.async_update_device(device.id, name_by_user="Hall speaker")
    await hass.async_block_till_done()
    assert next(
        item for item in get_exposed_entities(hass) if item["entity_id"] == entity_id
    )["aliases"] == ["Hall speaker"]
