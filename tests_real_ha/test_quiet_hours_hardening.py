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
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.global_runtime import (
    initialize_global_runtime,
)
from homeassistant.components.media_player.const import MediaPlayerEntityFeature
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context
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
    sensor = manager._state_entity_id()
    path = Path(manager._store.path)
    original = await hass.async_add_executor_job(path.read_bytes)
    envelope = json.loads(original)
    active = envelope["data"]["active"]
    active["controls"][media][field] = value
    with pytest.raises(ValueError, match=detail):
        await manager._store.async_save(envelope["data"])
    assert await hass.async_add_executor_job(path.read_bytes) == original
    await manager.async_suspend()
    assert hass.states.get(sensor).state == "on"
    damaged = json.dumps(envelope).encode()
    await hass.async_add_executor_job(path.write_bytes, damaged)
    hass.data[DOMAIN].pop("quiet_hours_manager")
    initialize_global_runtime(hass).add("loaded-provider")
    replacement = await quiet_hours.async_get_quiet_hours(hass)
    try:
        assert await quiet_hours.async_get_quiet_hours(hass) is replacement
        assert replacement.snapshot()["available"] is False
        assert hass.states.get(sensor) is None
        assert replacement._registry_unsubscribe is None
        assert replacement._stop_unsubscribe is None
        assert replacement._startup_restore_unsubscribe is None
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


async def test_absent_satellite_observes_independent_adjustment_across_reload(hass):
    manager, satellite, media, calls = await _enabled_manager(hass, 0.8)
    try:
        hass.states.async_remove(satellite)
        hass.states.async_set(media, "idle", {"volume_level": 0.43})
        await manager.async_reconcile()
        assert hass.states.get(media).attributes["volume_level"] == 0.43
        assert calls == [("volume_set", media)]
        # The device independently returns to its old quiet value before the
        # satellite reports again. That value alone does not recover ownership.
        hass.states.async_set(media, "idle", {"volume_level": 0.2})
        await manager.async_suspend()
        manager = quiet_hours.QuietHoursManager(hass)
        await manager.async_setup()
        hass.states.async_set(satellite, "idle")
        await manager.async_reconcile()
        await manager.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert calls == [("volume_set", media)]
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize(
    "first_report", ["changed-first", "retained-first", "delayed-feedback"]
)
async def test_absent_satellite_observes_carry_forward_in_new_period(
    hass, freezer, first_report
):
    freezer.move_to(QUIET)
    await hass.config.async_set_time_zone("UTC")
    satellite, media, _ = _install_satellite_entities(hass, volume=0.8)
    commands = []
    feedback_context = None

    def report(volume, context=None):
        hass.states.async_set(media, "idle", {"volume_level": volume}, context=context)

    async def volume_set(call):
        nonlocal feedback_context
        assert call.data["entity_id"] == media
        level = call.data["volume_level"]
        commands.append(level)
        if first_report == "delayed-feedback" and len(commands) == 1:
            feedback_context = call.context
        else:
            report(level, call.context)

    hass.services.async_register("media_player", "volume_set", volume_set)
    manager = await quiet_hours.async_get_quiet_hours(hass)
    changed_first = first_report == "changed-first"
    try:
        await manager.async_update_config(
            {
                "enabled": True,
                "start": "22:00",
                "end": "00:00",
                "max_volume": 0.2,
                "wake_sound": "unchanged",
            }
        )
        hass.states.async_remove(satellite)
        next_period = QUIET + timedelta(days=1)
        if changed_first:
            report(0.43)
        elif first_report == "delayed-feedback":
            assert feedback_context is not None
            assert hass.states.get(media).attributes["volume_level"] == 0.8
            report(0.2, feedback_context)
        await manager.async_reconcile(now=next_period)
        assert commands == [0.2]
        assert hass.states.get(media).attributes["volume_level"] == (
            0.43 if changed_first else 0.2
        )

        await manager.async_suspend()
        freezer.move_to(next_period)
        if not changed_first:
            report(0.43)
        manager = quiet_hours.QuietHoursManager(hass)
        await manager.async_setup()
        await manager.async_reconcile()
        assert commands == [0.2]
        assert hass.states.get(media).attributes["volume_level"] == 0.43

        hass.states.async_set(satellite, "idle")
        await manager.async_reconcile()
        assert commands == ([0.2, 0.2] if changed_first else [0.2])
        assert hass.states.get(media).attributes["volume_level"] == (
            0.2 if changed_first else 0.43
        )

        freezer.move_to(next_period + timedelta(hours=2))
        await manager.async_reconcile()
        assert commands == ([0.2, 0.2, 0.43] if changed_first else [0.2])
        assert hass.states.get(media).attributes["volume_level"] == 0.43
    finally:
        await manager.async_shutdown()


async def test_absent_satellite_settles_late_feedback_and_retries_rejected_correction(
    hass, monkeypatch
):
    manager, satellite, media, calls = await _enabled_manager(hass, 0.8)
    assert calls == [("volume_set", media)]
    history = [0.2]
    report_time = runtime.dt_util.utcnow()
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: report_time)
    delayed = None

    def report(value, context):
        hass.states.async_set(media, "idle", {"volume_level": value}, context=context)

    async def volume_set(call):
        nonlocal delayed
        value = call.data["volume_level"]
        assert call.data["entity_id"] == media
        history.append(value)
        if value == 0.35:
            delayed = call.context
        else:
            report(value, call.context)

    hass.services.async_register("media_player", "volume_set", volume_set)
    try:
        await manager.async_update_config(
            {**manager.config.as_dict(), "max_volume": 0.35}
        )
        report_time += runtime._CONTROL_FEEDBACK_GRACE
        await manager.async_update_config(
            {**manager.config.as_dict(), "max_volume": 0.15}
        )
        assert delayed is not None
        assert history == [0.2, 0.35, 0.15]
        hass.states.async_remove(satellite)
        report(0.35, delayed)
        await manager.async_reconcile()
        assert history == [0.2, 0.35, 0.15]
        assert manager.snapshot()["control_status"][0]["status"] == "pending_retarget"

        hass.states.async_set(satellite, "idle")
        hass.services.async_remove("media_player", "volume_set")
        await manager.async_reconcile()
        assert hass.states.get(media).attributes["volume_level"] == 0.35
        assert history == [0.2, 0.35, 0.15]
        await manager.async_suspend()
        manager = quiet_hours.QuietHoursManager(hass)
        hass.services.async_register("media_player", "volume_set", volume_set)
        await manager.async_setup()
        assert hass.states.get(media).attributes["volume_level"] == 0.15
        assert manager.snapshot()["control_status"][0]["status"] == "applied"
        await manager.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert history == [0.2, 0.35, 0.15, 0.15, 0.8]
    finally:
        await manager.async_shutdown()


async def test_bounded_fresh_recovery_pass_advances_after_stalled_control(
    hass, monkeypatch
):
    _, healthy, _ = _install_satellite_entities(hass, slug="other", volume=0.65)
    manager, _, faulty, _ = await _enabled_manager(hass, 0.8)
    await manager.async_suspend()
    history = []
    report_time = runtime.dt_util.utcnow()
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: report_time)
    monkeypatch.setattr(runtime, "_RESTORATION_SERVICE_BUDGET", 0.15)

    async def restore(call):
        entity_id, value = call.data["entity_id"], call.data["volume_level"]
        history.append((entity_id, value))
        if entity_id == faulty:
            await asyncio.Future()
        hass.states.async_set(
            entity_id, "idle", {"volume_level": value}, context=call.context
        )

    hass.services.async_register("media_player", "volume_set", restore)
    assert await runtime.QuietHoursManager(hass).async_restore_saved_controls()
    assert history == [(faulty, 0.8)]
    assert hass.states.get(healthy).attributes["volume_level"] == 0.2
    report_time += runtime._CONTROL_FEEDBACK_GRACE
    assert await runtime.QuietHoursManager(hass).async_restore_saved_controls()
    assert history == [(faulty, 0.8), (healthy, 0.65), (faulty, 0.8)]
    assert hass.states.get(healthy).attributes["volume_level"] == 0.65
    assert hass.states.get(faulty).attributes["volume_level"] == 0.2
    stored = await manager._store.async_load()
    assert set(stored["active"]["controls"]) == {faulty}


@pytest.mark.parametrize("failure", ["timer", "store_read", "retry_registration"])
async def test_operational_startup_failure_retries_restoration_with_loaded_owner(
    hass, monkeypatch, freezer, failure
):
    freezer.move_to(QUIET)
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    sensor = manager._state_entity_id()
    await manager.async_suspend()
    cached = hass.data[DOMAIN]
    del cached["quiet_hours_manager"]
    initialize_global_runtime(hass).add("loaded-provider")
    _, untouched, _ = _install_satellite_entities(hass, slug="untouched", volume=0.64)
    hass.states.async_set(media, "unavailable")

    def fail_timers(*_args):
        raise RuntimeError("schedule setup failed")

    retry_registrations = 0
    track_interval = quiet_hours.async_track_time_interval

    def fail_retry_registration_once(*args):
        nonlocal retry_registrations
        retry_registrations += 1
        if retry_registrations == 1:
            raise RuntimeError("restoration timer registration failed")
        return track_interval(*args)

    if failure in {"timer", "retry_registration"}:
        monkeypatch.setattr(quiet_hours.QuietHoursManager, "_reschedule", fail_timers)
        if failure == "retry_registration":
            monkeypatch.setattr(
                quiet_hours, "async_track_time_interval", fail_retry_registration_once
            )
    else:
        load = runtime._QuietHoursStore.async_load
        first_read = True

        async def fail_read_once(store):
            nonlocal first_read
            if first_read:
                first_read = False
                raise OSError("store read deferred")
            return await load(store)

        monkeypatch.setattr(runtime._QuietHoursStore, "async_load", fail_read_once)
    replacement = await quiet_hours.async_get_quiet_hours(hass)
    assert replacement.startup_unavailable
    assert hass.states.get(sensor) is None
    assert calls == [("volume_set", media)]
    if failure == "retry_registration":
        assert retry_registrations == 1
        first, second = await asyncio.gather(
            quiet_hours.async_get_quiet_hours(hass),
            quiet_hours.async_get_quiet_hours(hass),
        )
        assert first is second is replacement
        assert retry_registrations == 2
        assert calls == [("volume_set", media)]
    hass.states.async_set(media, "idle", {"volume_level": 0.2}, context=Context())
    due = QUIET + timedelta(minutes=6)
    freezer.move_to(due)
    async_fire_time_changed(hass, due)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == [("volume_set", media), ("volume_set", media)]
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert hass.states.get(untouched).attributes["volume_level"] == 0.64
    assert hass.states.get(sensor) is None
    assert replacement._startup_restore_unsubscribe is None
    assert replacement._startup_restoration_pending is False
    if failure == "retry_registration":
        assert await quiet_hours.async_get_quiet_hours(hass) is replacement
        assert retry_registrations == 2


async def test_queued_startup_retry_cannot_restore_under_replacement_policy(
    hass, monkeypatch
):
    original, _, media, calls = await _enabled_manager(hass, 0.8)
    await original.async_suspend()
    cached = hass.data[DOMAIN]
    cached.pop("quiet_hours_manager")
    initialize_global_runtime(hass).add("loaded-provider")
    hass.states.async_set(media, "unavailable")

    def fail_schedule(*_args):
        raise RuntimeError("schedule setup failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(quiet_hours.QuietHoursManager, "_reschedule", fail_schedule)
        failed = await quiet_hours.async_get_quiet_hours(hass)
    assert failed._startup_restore_unsubscribe is not None
    await failed.async_suspend()
    cached.pop("quiet_hours_manager")
    hass.states.async_set(media, "idle", {"volume_level": 0.2})
    current = await quiet_hours.async_get_quiet_hours(hass)
    try:
        await failed.async_setup()
        assert failed._startup_restore_unsubscribe is None
        await failed._async_retry_startup_restoration(runtime.dt_util.utcnow())
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert calls == [("volume_set", media)]
        await current.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert calls == [("volume_set", media), ("volume_set", media)]
    finally:
        await current.async_shutdown()


@pytest.mark.parametrize("volume", [0.1, 0.2, 0.202])
async def test_quiet_devices_are_observed_without_taking_restoration_ownership(
    hass, freezer, volume
):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(QUIET)
    _, media, wake = _install_satellite_entities(hass, volume=volume, wake="off")
    calls = []
    _install_control_services(hass, calls)
    manager = await quiet_hours.async_get_quiet_hours(hass)
    try:
        await manager.async_update_config(
            {"enabled": True, "max_volume": 0.2, "wake_sound": "off"}
        )
        assert not manager._active["controls"]
        await manager.async_set_enabled(False)
        assert not calls
        assert hass.states.get(media).attributes["volume_level"] == volume
        assert hass.states.get(wake).state == "off"
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("stage", ["initial", "retarget", "restore"])
async def test_obsolete_dispatch_can_be_reconciled_without_losing_baseline(
    hass, freezer, monkeypatch, stage
):
    await hass.config.async_set_time_zone("UTC")
    freezer.move_to(QUIET)
    _, media, _ = _install_satellite_entities(hass, volume=0.8)
    calls = []
    _install_control_services(hass, calls)
    manager = await quiet_hours.async_get_quiet_hours(hass)
    initial = {"enabled": True, "max_volume": 0.2, "wake_sound": "unchanged"}
    try:
        if stage != "initial":
            await manager.async_update_config(initial)
        calls.clear()
        stale = AsyncMock(side_effect=runtime._ObsoleteQuietHoursCallback)
        with monkeypatch.context() as patch:
            patch.setattr(manager, "_async_set_volume", stale)
            if stage == "restore":
                with pytest.raises(runtime._ObsoleteQuietHoursCallback):
                    await manager._async_restore_locked()
            else:
                # The outer reconciliation boundary consumes stale callbacks.
                await manager.async_update_config(
                    initial if stage == "initial" else {"max_volume": 0.1}
                )
        stale.assert_awaited_once()
        assert calls == []
        receipt = manager._active["controls"][media]
        assert receipt["original_value"] == 0.8
        if stage == "initial":
            assert receipt["application_state"] == "prepared"
        elif stage == "retarget":
            assert receipt["quiet_value"] == 0.2
            assert not {
                "pending_retarget_state",
                "pending_quiet_value",
                "pending_application_context_id",
            }.intersection(receipt)
        await manager.async_reconcile()
        await manager.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.8
    finally:
        await manager.async_shutdown()
