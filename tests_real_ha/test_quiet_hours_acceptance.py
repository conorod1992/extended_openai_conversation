"""Real-Home-Assistant acceptance coverage for global Quiet Hours."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.quiet_hours import (
    async_get_quiet_hours,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

_STATE_ENTITY_ID = "binary_sensor.extended_openai_quiet_hours"
_RUNTIME_KEY = "quiet_hours_manager"


@pytest.mark.parametrize("kind", ["volume", "switch"])
@pytest.mark.parametrize("restart", [False, True])
async def test_identical_policy_saves_do_not_reclaim_manual_choice(hass, kind, restart):
    _, media_player_id, wake_sound_id = _install_satellite_entities(hass)
    _install_control_services(hass)
    manager = await async_get_quiet_hours(hass)
    start, end = _active_window()
    try:
        await manager.async_update_config({
            "enabled": True, "start": start, "end": end,
            "max_volume": 0.2, "wake_sound": "off", "overrides": {},
        })
        entity_id = media_player_id if kind == "volume" else wake_sound_id
        state = hass.states.get(entity_id)
        hass.states.async_set(
            entity_id, "idle" if kind == "volume" else "on",
            {**state.attributes, **({"volume_level": 0.4} if kind == "volume" else {})},
        )
        manual = hass.states.get(entity_id)
        for attempt in range(3):
            await manager.async_update_config(manager.config.as_dict())
            await hass.async_block_till_done(wait_background_tasks=True)
            if restart and attempt == 0:
                manager._cancel_scheduled_callbacks()
                if manager._registry_unsubscribe is not None:
                    manager._registry_unsubscribe()
                    manager._registry_unsubscribe = None
                hass.data[DOMAIN].pop(_RUNTIME_KEY, None)
                manager = await async_get_quiet_hours(hass)
                await hass.async_block_till_done(wait_background_tasks=True)
            assert hass.states.get(entity_id) is manual
            assert entity_id not in manager.active["controls"]
            assert entity_id in manager.active["observed_controls"]
        await manager.async_set_enabled(False)
        assert hass.states.get(entity_id) is manual
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("restart", [False, True])
async def test_delayed_rounded_feedback_restores_without_extra_volume_commands(
    hass, restart
):
    _, media_player_id, _ = _install_satellite_entities(hass)
    calls, pending = [], []

    def publish(requested, context):
        state = hass.states.get(media_player_id)
        hass.states.async_set(
            media_player_id,
            state.state,
            {**state.attributes, "volume_level": round(requested / 0.05) * 0.05},
            context=context,
        )

    async def volume_set(call: ServiceCall) -> None:
        requested = call.data["volume_level"]
        calls.append(requested)
        if len(calls) == 1:
            pending.append((requested, call.context))
        else:
            publish(requested, call.context)

    hass.services.async_register("media_player", "volume_set", volume_set)
    manager = await async_get_quiet_hours(hass)
    start, end = _active_window()
    await manager.async_update_config(
        {
            "enabled": True,
            "start": start,
            "end": end,
            "max_volume": 0.23,
            "wake_sound": "unchanged",
            "overrides": {},
        }
    )
    await hass.async_block_till_done()
    assert calls == [0.23]
    publish(*pending.pop())
    await manager.async_reconcile()
    if restart:
        manager._cancel_scheduled_callbacks()
        if manager._registry_unsubscribe is not None:
            manager._registry_unsubscribe()
            manager._registry_unsubscribe = None
        hass.data[DOMAIN].pop(_RUNTIME_KEY, None)
        manager = await async_get_quiet_hours(hass)
    await manager.async_reconcile()
    assert hass.states.get(media_player_id).attributes["volume_level"] == pytest.approx(
        0.25
    )
    assert calls == [0.23]
    await manager.async_update_config({**manager.config.as_dict(), "enabled": False})
    await hass.async_block_till_done()
    assert calls == [0.23, 0.60]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "requested, retarget", [(0.21, 0.22), (0.23, 0.24), (0.21, 0.19)]
)
async def test_quantized_retarget_without_state_report_restores_baseline(
    hass, restart, requested, retarget
):
    """A real HA service may succeed without reporting an unchanged volume step."""
    _, media_player_id, _ = _install_satellite_entities(hass)
    calls = []

    async def volume_set(call: ServiceCall) -> None:
        state = hass.states.get(media_player_id)
        requested = call.data["volume_level"]
        calls.append(requested)
        attained = round(requested / 0.05) * 0.05
        if attained != state.attributes["volume_level"]:
            hass.states.async_set(
                media_player_id,
                state.state,
                {**state.attributes, "volume_level": attained},
                context=call.context,
            )

    hass.services.async_register("media_player", "volume_set", volume_set)
    manager = await async_get_quiet_hours(hass)
    start, end = _active_window()
    await manager.async_update_config(
        {
            "enabled": True,
            "start": start,
            "end": end,
            "max_volume": requested,
            "wake_sound": "unchanged",
            "overrides": {},
        }
    )
    await hass.async_block_till_done()
    owned_report = hass.states.get(media_player_id)
    assert owned_report.attributes["volume_level"] == pytest.approx(
        round(requested / 0.05) * 0.05
    )
    await manager.async_update_config(
        {**manager.config.as_dict(), "max_volume": retarget}
    )
    await hass.async_block_till_done()
    assert hass.states.get(media_player_id) is owned_report
    if restart:
        manager._cancel_scheduled_callbacks()
        if manager._registry_unsubscribe is not None:
            manager._registry_unsubscribe()
            manager._registry_unsubscribe = None
        hass.data[DOMAIN].pop(_RUNTIME_KEY, None)
        manager = await async_get_quiet_hours(hass)
        await hass.async_block_till_done()
    assert hass.states.get(media_player_id) is owned_report
    await manager.async_update_config({**manager.config.as_dict(), "enabled": False})
    await hass.async_block_till_done()
    assert hass.states.get(media_player_id).attributes["volume_level"] == pytest.approx(
        0.60
    )
    assert calls == [requested, retarget, 0.60]


def _active_window() -> tuple[str, str]:
    """Return a schedule that safely contains the current HA-local time."""
    now = dt_util.now()
    return (
        (now - timedelta(hours=1)).strftime("%H:%M"),
        (now + timedelta(hours=1)).strftime("%H:%M"),
    )


def _install_satellite_entities(hass: HomeAssistant) -> tuple[str, str, str]:
    """Create one real registry-backed Assist satellite device and its controls."""
    source_entry = MockConfigEntry(domain="esphome", title="Bedroom Voice test device")
    source_entry.add_to_hass(hass)

    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source_entry.entry_id,
        identifiers={("esphome", "quiet-hours-bedroom-voice")},
        manufacturer="Nabu Casa",
        model="Home Assistant Voice PE",
        name="Bedroom Voice",
    )
    registry = er.async_get(hass)
    satellite = registry.async_get_or_create(
        "assist_satellite",
        "esphome",
        "quiet-hours-bedroom-satellite",
        config_entry=source_entry,
        suggested_object_id="bedroom_voice",
        device_id=device.id,
        original_name="Assist satellite",
    )
    media_player = registry.async_get_or_create(
        "media_player",
        "esphome",
        "quiet-hours-bedroom-media-player",
        config_entry=source_entry,
        suggested_object_id="bedroom_voice",
        device_id=device.id,
        original_name="Media Player",
    )
    wake_sound = registry.async_get_or_create(
        "switch",
        "esphome",
        "quiet-hours-bedroom-wake-sound",
        config_entry=source_entry,
        suggested_object_id="bedroom_voice_wake_sound",
        device_id=device.id,
        original_name="Wake sound",
        entity_category=EntityCategory.CONFIG,
    )

    hass.states.async_set(
        satellite.entity_id,
        "idle",
        {"friendly_name": "Bedroom Voice"},
    )
    hass.states.async_set(
        media_player.entity_id,
        "idle",
        {"friendly_name": "Bedroom Voice", "volume_level": 0.60},
    )
    hass.states.async_set(
        wake_sound.entity_id,
        "on",
        {"friendly_name": "Bedroom Voice Wake sound"},
    )
    return satellite.entity_id, media_player.entity_id, wake_sound.entity_id


def _install_control_services(hass: HomeAssistant) -> None:
    """Register real HA services whose handlers update the real state machine."""

    async def volume_set(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        state = hass.states.get(entity_id)
        assert state is not None
        attributes = dict(state.attributes)
        attributes["volume_level"] = call.data["volume_level"]
        hass.states.async_set(entity_id, state.state, attributes)

    async def turn_on(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        state = hass.states.get(entity_id)
        assert state is not None
        hass.states.async_set(entity_id, "on", dict(state.attributes))

    async def turn_off(call: ServiceCall) -> None:
        entity_id = call.data["entity_id"]
        state = hass.states.get(entity_id)
        assert state is not None
        hass.states.async_set(entity_id, "off", dict(state.attributes))

    hass.services.async_register("media_player", "volume_set", volume_set)
    hass.services.async_register("switch", "turn_on", turn_on)
    hass.services.async_register("switch", "turn_off", turn_off)


async def test_discovery_counts_registered_controls_without_state(hass: HomeAssistant) -> None:
    """Exercise the public HA inventory helper, including an absent candidate."""
    from custom_components.extended_openai_conversation_responses.quiet_hours_runtime import (
        QuietHoursConfig, discover_satellite_capabilities,
    )
    satellite, media, wake = _install_satellite_entities(hass)
    registry = er.async_get(hass)
    device_id = registry.async_get(satellite).device_id
    config = QuietHoursConfig()
    other = registry.async_get_or_create("media_player", "other", "unloaded-player", device_id=device_id)
    assert hass.states.get(other.entity_id) is None
    found = discover_satellite_capabilities(hass, config)[0]
    assert set(found.media_player_candidates) == {media, other.entity_id}
    assert found.media_player_entity_id is None
    hass.states.async_set(other.entity_id, "unavailable")
    assert discover_satellite_capabilities(hass, config)[0].media_player_entity_id is None
    registry.async_remove(other.entity_id)
    for state, attributes in (("idle", {}), ("unavailable", {}), ("idle", {"volume_level": 0.5})):
        hass.states.async_set(media, state, attributes)
        assert discover_satellite_capabilities(hass, config)[0].media_player_entity_id == media
    generic = registry.async_get_or_create("switch", "esphome", "generic-switch", device_id=device_id, original_name="Mute")
    assert discover_satellite_capabilities(hass, config)[0].wake_sound_entity_id == wake
    registry.async_remove(wake)
    assert discover_satellite_capabilities(hass, config)[0].wake_sound_entity_id is None
    assert generic.entity_id in discover_satellite_capabilities(hass, config)[0].wake_sound_candidates


async def test_active_ambiguous_controls_survive_real_store_restart(hass: HomeAssistant) -> None:
    satellite, media, wake = _install_satellite_entities(hass)
    _install_control_services(hass)
    manager = await async_get_quiet_hours(hass)
    start, end = _active_window()
    await manager.async_update_config({"enabled": True, "start": start, "end": end,
                                       "max_volume": 0.2, "wake_sound": "off"})
    registry = er.async_get(hass)
    device_id = registry.async_get(satellite).device_id
    registry.async_get_or_create("media_player", "other", "other-player", device_id=device_id)
    registry.async_get_or_create("switch", "esphome", "other-wake", device_id=device_id,
                                 original_name="Wake sound", entity_category=EntityCategory.CONFIG)
    await manager.async_reconcile()
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert hass.states.get(wake).state == "off"
    assert manager.discovery_snapshot()[0]["media_player_entity_id"] is None
    assert manager.discovery_snapshot()[0]["wake_sound_entity_id"] is None
    manager._cancel_scheduled_callbacks()
    if manager._registry_unsubscribe is not None:
        manager._registry_unsubscribe()
        manager._registry_unsubscribe = None
    hass.data[DOMAIN].pop(_RUNTIME_KEY)
    restarted = await async_get_quiet_hours(hass)
    assert set(restarted.active["controls"]) == {media, wake}
    assert restarted.config.overrides == ()
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    await restarted.async_set_enabled(False)
    assert hass.states.get(media).attributes["volume_level"] == 0.6
    assert hass.states.get(wake).state == "on"


@pytest.mark.asyncio
async def test_real_ha_quiet_hours_discovers_applies_survives_restart_and_restores(
    hass: HomeAssistant,
) -> None:
    """Prove the complete Quiet Hours contract across real HA-owned seams."""
    satellite_id, media_player_id, wake_sound_id = _install_satellite_entities(hass)
    _install_control_services(hass)
    start, end = _active_window()

    manager = await async_get_quiet_hours(hass)
    snapshot = await manager.async_update_config(
        {
            "enabled": True,
            "start": start,
            "end": end,
            "max_volume": 0.20,
            "wake_sound": "off",
            "overrides": {},
        }
    )
    await hass.async_block_till_done()

    # Discovery must use real entity/device registry relationships rather than a
    # hand-provided mapping.
    assert len(snapshot["satellites"]) == 1
    satellite = snapshot["satellites"][0]
    assert satellite["satellite_entity_id"] == satellite_id
    assert satellite["media_player_entity_id"] == media_player_id
    assert satellite["media_player_source"] == "auto"
    assert satellite["wake_sound_entity_id"] == wake_sound_id
    assert satellite["wake_sound_source"] == "auto"

    # The real HA service registry/state machine must reflect the applied policy.
    media_state = hass.states.get(media_player_id)
    wake_state = hass.states.get(wake_sound_id)
    assert media_state is not None
    assert wake_state is not None
    assert media_state.attributes["volume_level"] == pytest.approx(0.20)
    assert wake_state.state == "off"

    quiet_state = hass.states.get(_STATE_ENTITY_ID)
    assert quiet_state is not None
    assert quiet_state.state == "on"
    assert quiet_state.attributes["max_volume"] == pytest.approx(0.20)

    active = manager.active
    assert active is not None
    assert active["controls"][media_player_id]["original_value"] == pytest.approx(0.60)
    assert active["controls"][wake_sound_id]["original_value"] is True
    first_period_id = active["period_started_at"]

    # Recreate the domain-global manager against the same HA storage to model an
    # integration/HA restart. The already-ducked value must not become the new
    # baseline, and the same schedule occurrence must retain its ownership record.
    # A process loss does not restore healthy devices before startup. Preserve
    # the already-ducked persisted generation so the assertion tests recovery.
    manager._cancel_scheduled_callbacks()
    if manager._registry_unsubscribe is not None:
        manager._registry_unsubscribe()
        manager._registry_unsubscribe = None
    hass.data[DOMAIN].pop(_RUNTIME_KEY, None)
    restarted = await async_get_quiet_hours(hass)
    await hass.async_block_till_done()

    restarted_active = restarted.active
    assert restarted_active is not None
    assert restarted_active["period_started_at"] == first_period_id
    assert restarted_active["controls"][media_player_id][
        "original_value"
    ] == pytest.approx(0.60)
    assert restarted_active["controls"][wake_sound_id]["original_value"] is True

    restarted_media_state = hass.states.get(media_player_id)
    restarted_wake_state = hass.states.get(wake_sound_id)
    assert restarted_media_state is not None
    assert restarted_wake_state is not None
    assert restarted_media_state.attributes["volume_level"] == pytest.approx(0.20)
    assert restarted_wake_state.state == "off"
    restarted_state = hass.states.get(_STATE_ENTITY_ID)
    assert restarted_state is not None
    assert restarted_state.state == "on"

    # Disabling the schedule uses the same conditional restoration path as the end
    # boundary and must return both controls to their pre-Quiet-Hours values.
    disabled = restarted.config.as_dict()
    disabled["enabled"] = False
    await restarted.async_update_config(disabled)
    await hass.async_block_till_done()

    final_media_state = hass.states.get(media_player_id)
    final_wake_state = hass.states.get(wake_sound_id)
    assert final_media_state is not None
    assert final_wake_state is not None
    assert final_media_state.attributes["volume_level"] == pytest.approx(0.60)
    assert final_wake_state.state == "on"
    assert restarted.active is None

    final_state = hass.states.get(_STATE_ENTITY_ID)
    assert final_state is not None
    assert final_state.state == "off"
    assert final_state.attributes["enabled"] is False


@pytest.mark.asyncio
async def test_unavailable_quiet_hours_controls_restore_after_return(hass):
    _satellite, media, wake = _install_satellite_entities(hass)
    _install_control_services(hass)
    start, end = _active_window()
    manager = await async_get_quiet_hours(hass)
    try:
        await manager.async_update_config(
            {
                "enabled": True,
                "start": start,
                "end": end,
                "max_volume": 0.2,
                "wake_sound": "off",
            }
        )
        hass.states.async_set(media, "unavailable", {"volume_level": 0.2})
        hass.states.async_set(wake, "unavailable")
        await manager.async_set_enabled(False)
        assert set(manager.active["controls"]) == {media, wake}
        assert all(
            item["restoration_pending"] for item in manager.active["controls"].values()
        )
        hass.states.async_set(media, "idle", {"volume_level": 0.2})
        hass.states.async_set(wake, "off")
        await manager.async_reconcile()
        assert hass.states.get(media).attributes["volume_level"] == pytest.approx(0.6)
        assert hass.states.get(wake).state == "on"
        assert manager.active is None
        assert not manager._unsubscribers
    finally:
        await manager.async_shutdown()
        await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_failed_quiet_hours_settings_save_preserves_actual_device_policy(
    hass, monkeypatch
):
    from copy import deepcopy
    from unittest.mock import AsyncMock

    _satellite, media, wake = _install_satellite_entities(hass)
    _install_control_services(hass)
    start, end = _active_window()
    manager = await async_get_quiet_hours(hass)
    await manager.async_update_config(
        {
            "enabled": True,
            "start": start,
            "end": end,
            "max_volume": 0.2,
            "wake_sound": "off",
        }
    )
    baseline = deepcopy(manager.active)
    with monkeypatch.context() as failure:
        failure.setattr(
            manager._store,
            "async_save",
            AsyncMock(side_effect=OSError("settings save failed")),
        )
        with pytest.raises(OSError, match="settings save failed"):
            await manager.async_set_enabled(False)
    assert manager.config.enabled
    assert manager.active == baseline
    assert hass.states.get(media).attributes["volume_level"] == pytest.approx(0.2)
    assert hass.states.get(wake).state == "off"
    await manager.async_shutdown()
    await hass.async_block_till_done()


@pytest.mark.parametrize("discovery", ["before", "after", "restart"])
@pytest.mark.parametrize(
    ("manual", "limit"), [(0.71, 0.30), (0.71, 0.10), (0.15, 0.10), (None, 0.30)]
)
async def test_active_limit_change_respects_the_same_manual_volume(
    hass, freezer, discovery, manual, limit
):
    """The five-minute discovery callback must not change who owns this speaker."""
    from datetime import UTC, datetime

    from homeassistant.const import EVENT_CALL_SERVICE
    from homeassistant.core import callback
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    now = datetime(2026, 12, 12, 22, tzinfo=UTC)
    freezer.move_to(now)
    _, player, _ = _install_satellite_entities(hass)
    _install_control_services(hass)
    manager = await async_get_quiet_hours(hass)
    start, end = _active_window()
    calls = []

    @callback
    def track(event):
        if event.data.get("domain") == "media_player" and event.data.get("service") == "volume_set":
            calls.append(event.data["service_data"]["volume_level"])

    remove = hass.bus.async_listen(EVENT_CALL_SERVICE, track)
    try:
        await manager.async_update_config({
            "enabled": True, "start": start, "end": end,
            "max_volume": 0.20, "wake_sound": "unchanged", "overrides": {},
        })
        await hass.async_block_till_done()
        assert calls == [0.20]
        freezer.move_to(now + timedelta(minutes=1))
        if manual is not None:
            state = hass.states.get(player)
            hass.states.async_set(
                player, state.state, {**state.attributes, "volume_level": manual}
            )
        await hass.async_block_till_done()
        tick = now + timedelta(minutes=2 if discovery == "before" else 5, seconds=1)
        freezer.move_to(tick)
        async_fire_time_changed(hass, tick)
        await hass.async_block_till_done(wait_background_tasks=True)
        if discovery != "before" and manual is not None:
            assert player not in manager.active["controls"]
        if discovery == "restart":
            manager._cancel_scheduled_callbacks()
            if manager._registry_unsubscribe is not None:
                manager._registry_unsubscribe()
                manager._registry_unsubscribe = None
            hass.data[DOMAIN].pop(_RUNTIME_KEY, None)
            manager = await async_get_quiet_hours(hass)
            await hass.async_block_till_done(wait_background_tasks=True)

        freezer.move_to(tick + timedelta(minutes=1))
        await manager.async_update_config({**manager.config.as_dict(), "max_volume": limit})
        await hass.async_block_till_done()
        assert hass.states.get(player).attributes["volume_level"] == (
            manual if manual is not None else limit
        )
        await manager.async_set_enabled(False)
        await hass.async_block_till_done()
        assert hass.states.get(player).attributes["volume_level"] == (
            manual if manual is not None else 0.60
        )
        assert calls == ([0.20] if manual is not None else [0.20, limit, 0.60])
    finally:
        remove()
        await manager.async_shutdown()
