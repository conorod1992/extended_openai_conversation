"""Quiet Hours failure handling through native HA registries, services and Store."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.extended_openai_conversation_responses import (
    quiet_hours,
    quiet_hours_runtime as runtime,
)
from custom_components.extended_openai_conversation_responses.global_runtime import (
    initialize_global_runtime,
)
from homeassistant.components.media_player.const import MediaPlayerEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.helpers import entity_registry as er
from tests_real_ha.test_quiet_hours_identity_shutdown import _enabled_manager
from tests_real_ha.test_quiet_hours_scheduling import (
    _install_control_services,
    _install_satellite_entities,
)

QUIET = datetime(2026, 11, 1, 23, tzinfo=UTC)
DAY = datetime(2026, 11, 2, 8, tzinfo=UTC)


@pytest.fixture
def real_store_io():
    """Select native Store files for the integrity test."""


async def test_period_publication_and_fallback_survive_exact_timers_and_registry_failure(
    hass, monkeypatch, freezer
):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(QUIET)
    failure = RuntimeError("exact callback registration failed")

    def fail_timer(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(runtime, "async_track_time_change", fail_timer)
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    sensor = manager._state_entity_id()
    try:
        assert hass.states.get(sensor).state == "on"
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert len(manager._unsubscribers) == 1
        resolve = manager._async_resolve_control_identities_locked
        monkeypatch.setattr(
            manager,
            "_async_resolve_control_identities_locked",
            AsyncMock(return_value=False),
        )
        freezer.move_to(DAY)
        async_fire_time_changed(hass, DAY)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(sensor).state == "off"
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert calls == [("volume_set", media)]
        monkeypatch.setattr(
            manager, "_async_resolve_control_identities_locked", resolve
        )
        freezer.move_to(DAY + timedelta(minutes=6))
        async_fire_time_changed(hass, DAY + timedelta(minutes=6))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert calls == [("volume_set", media), ("volume_set", media)]
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    ("field", "value", "detail"),
    [
        (
            "prior_retarget_receipts",
            {"valid-receipt": "2026-11-01T23:22:00+00:00", "broken-receipt": None},
            "prior retarget receipts",
        ),
        ("retarget_feedback_until", "2026-11-01T23:22:00", "retarget_feedback_until"),
        ("restoration_awaiting_feedback", True, "restoration_awaiting_feedback"),
        (
            "satellite_registry_identity",
            ["switch", "test", "bad"],
            "satellite identity",
        ),
        ("pending_retarget_state", "dispatched", "pending retarget state"),
    ],
)
async def test_corrupt_receipt_survives_failed_write_and_fresh_reader(
    hass, real_store_io, field, value, detail
):
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    path = Path(manager._store.path)
    original = await hass.async_add_executor_job(path.read_bytes)
    envelope = json.loads(original)
    active = envelope["data"]["active"]
    active["controls"][media][field] = value
    with pytest.raises(ValueError, match=detail):
        await manager._store.async_save(envelope["data"])
    assert await hass.async_add_executor_job(path.read_bytes) == original
    await manager.async_suspend()
    damaged = json.dumps(envelope).encode()
    await hass.async_add_executor_job(path.write_bytes, damaged)
    replacement = quiet_hours.QuietHoursManager(hass)
    try:
        await replacement.async_setup()
        assert replacement.snapshot()["available"] is False
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert calls == [("volume_set", media)]
        assert await hass.async_add_executor_job(path.read_bytes) == damaged
    finally:
        await replacement.async_shutdown()


async def test_volume_feature_and_sensor_disablement_are_independent(hass, freezer):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(QUIET)
    _, media, _ = _install_satellite_entities(hass, volume=0.8)
    calls = []
    _install_control_services(hass, calls)
    manager = await quiet_hours.async_get_quiet_hours(hass)
    sensor = manager._state_entity_id()

    def report(level, features):
        hass.states.async_set(
            media, "idle", {"volume_level": level, ATTR_SUPPORTED_FEATURES: features}
        )

    try:
        report(0.8, MediaPlayerEntityFeature.VOLUME_STEP)
        await manager.async_update_config({"enabled": True, "wake_sound": "unchanged"})
        assert hass.states.get(sensor).state == "on"
        assert manager.snapshot()["control_status"] == [
            {"entity_id": media, "status": "unsupported", "available": True}
        ]
        assert calls == []
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        registry = er.async_get(hass)
        registry.async_update_entity(sensor, disabled_by=er.RegistryEntryDisabler.USER)
        await hass.async_block_till_done()
        assert hass.states.get(sensor) is None
        assert manager.snapshot()["state_entity_enabled"] is False
        report(0.8, MediaPlayerEntityFeature.VOLUME_SET)
        await manager.async_reconcile()
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert manager.snapshot()["control_status"][0]["status"] == "applied"
        assert calls == [("volume_set", media)]
        hass.states.async_set(media, "unavailable")
        await manager.async_set_enabled(False)
        assert manager.snapshot()["control_status"] == [
            {"entity_id": media, "status": "pending_restoration", "available": False}
        ]
        report(0.2, MediaPlayerEntityFeature.VOLUME_SET)
        await manager.async_reconcile()
        assert calls == [("volume_set", media), ("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert manager.snapshot()["control_status"] == []
    finally:
        await manager.async_shutdown()


async def test_orphaned_retry_restores_on_return_without_publishing_or_applying(
    hass, freezer
):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(QUIET)
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    sensor = manager._state_entity_id()
    await manager.async_suspend()
    initialize_global_runtime(hass)
    # An otherwise eligible new speaker is out of scope for restoration.
    _, new_media, _ = _install_satellite_entities(hass, slug="new", volume=0.65)
    hass.states.async_set(media, "unavailable")
    await quiet_hours.async_restore_saved_quiet_hours(hass)
    assert hass.states.get(sensor) is None
    assert calls == [("volume_set", media)]
    hass.states.async_set(media, "idle", {"volume_level": 0.2})
    due = QUIET + timedelta(minutes=6)
    freezer.move_to(due)
    async_fire_time_changed(hass, due)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert hass.states.get(new_media).attributes["volume_level"] == 0.65
    assert hass.states.get(sensor) is None
    assert calls == [("volume_set", media), ("volume_set", media)]
    assert quiet_hours._RESTORATION_RETRY not in hass.data


async def test_shutdown_bounds_device_waits_and_keeps_unattempted_restorations(
    hass, monkeypatch
):
    _, other, _ = _install_satellite_entities(hass, slug="other", volume=0.65)
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert hass.states.get(other).attributes["volume_level"] == 0.2
    attempted = []

    async def stalled(call):
        attempted.append(call.data["entity_id"])
        await asyncio.Future()

    hass.services.async_register("media_player", "volume_set", stalled)
    monkeypatch.setattr(runtime, "_RESTORATION_SERVICE_BUDGET", 0.15)
    await asyncio.wait_for(manager.async_shutdown(), timeout=2)
    assert len(attempted) == 1
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert hass.states.get(other).attributes["volume_level"] == 0.2
    saved = await manager._store.async_load()
    assert {
        entity_id: control["original_value"]
        for entity_id, control in saved["active"]["controls"].items()
    } == {media: 0.8, other: 0.65}

    _install_control_services(hass, calls)
    monkeypatch.setattr(runtime, "_RESTORATION_SERVICE_BUDGET", 20)
    recovery_time = runtime.dt_util.utcnow() + runtime._CONTROL_FEEDBACK_GRACE
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: recovery_time)
    await hass.async_block_till_done()
    recovery = runtime.QuietHoursManager(hass)
    assert not await recovery.async_restore_saved_controls()
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert hass.states.get(other).attributes["volume_level"] == 0.65
    assert len(calls) == 4


async def test_replacement_registration_failure_restores_previous_effect(
    hass, monkeypatch
):
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    sensor = manager._state_entity_id()
    await manager.async_suspend()
    listen = type(hass.bus).async_listen

    def fail_registry_listener(bus, event_type, *args, **kwargs):
        if bus is hass.bus and event_type == er.EVENT_ENTITY_REGISTRY_UPDATED:
            raise RuntimeError("registry listener registration failed")
        return listen(bus, event_type, *args, **kwargs)

    monkeypatch.setattr(type(hass.bus), "async_listen", fail_registry_listener)
    replacement = quiet_hours.QuietHoursManager(hass)
    try:
        await replacement.async_setup()
        assert replacement.startup_unavailable
        assert hass.states.get(sensor) is None
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert calls == [("volume_set", media), ("volume_set", media)]
        assert replacement._stop_unsubscribe is None
    finally:
        await replacement.async_shutdown()
