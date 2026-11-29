"""Actual registry observations and queued HA callbacks retain their ownership."""

import asyncio
from copy import deepcopy
from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.extended_openai_conversation_responses.quiet_hours import (
    QuietHoursManager,
    async_get_quiet_hours,
)
from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as runtime,
)
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from tests_real_ha.test_quiet_hours_scheduling import (
    _install_control_services,
    _install_satellite_entities,
)


async def _enabled_manager(hass, volume):
    satellite, media, _ = _install_satellite_entities(hass, volume=volume)
    calls = []
    _install_control_services(hass, calls)
    manager = await async_get_quiet_hours(hass)
    now = dt_util.now()
    await manager.async_update_config(
        {
            "enabled": True,
            "start": (now - timedelta(hours=1)).strftime("%H:%M"),
            "end": (now + timedelta(hours=1)).strftime("%H:%M"),
            "max_volume": 0.2,
            "wake_sound": "unchanged",
        }
    )
    return manager, satellite, media, calls


@pytest.mark.parametrize("departure", ["none", "ambiguous", "removed", "disabled", "manual"])
async def test_missing_satellite_preserves_effect_until_verified_departure(
    hass, departure
):
    manager, satellite, media, calls = await _enabled_manager(hass, 0.8)
    registry = er.async_get(hass)
    hass.states.async_remove(satellite)
    try:
        if departure == "ambiguous":
            registry.async_get_or_create(
                "media_player", "test", "other-candidate",
                device_id=registry.async_get(media).device_id,
            )
        await manager.async_reconcile()
        assert calls == [("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        await manager.async_suspend()
        manager = QuietHoursManager(hass)
        await manager.async_setup()
        assert calls == [("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        if departure == "removed":
            registry.async_remove(satellite)
        elif departure == "disabled":
            registry.async_update_entity(satellite, disabled_by=er.RegistryEntryDisabler.USER)
        elif departure == "manual":
            other = registry.async_get_or_create(
                "media_player", "test", "new-speaker", suggested_object_id="new_speaker"
            ).entity_id
            hass.states.async_set(other, "idle", {"volume_level": 0.7})
            config = manager.config.as_dict()
            config["overrides"] = {satellite: {"media_player_entity_id": other}}
            await manager.async_update_config(config)
            assert hass.states.get(other).attributes["volume_level"] == 0.7
        else:
            hass.states.async_set(satellite, "idle")
        await manager.async_reconcile()
        if departure in {"none", "ambiguous"}:
            assert calls == [("volume_set", media)]
            assert hass.states.get(media).attributes["volume_level"] == 0.2
            await manager.async_set_enabled(False)
        assert calls == [("volume_set", media), ("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.8
    finally:
        await manager.async_shutdown()


async def test_unavailable_retarget_service_cannot_claim_independent_exact_value(hass):
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    try:
        hass.services.async_remove("media_player", "volume_set")
        config = {**manager.config.as_dict(), "max_volume": 0.1}
        await manager.async_update_config(config)
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        assert manager.snapshot()["control_status"][0]["status"] == "pending_retarget"
        # A state report from a physical knob need not carry a HA user ID.
        hass.states.async_set(media, "idle", {"volume_level": 0.1})
        await manager.async_suspend()
        manager = QuietHoursManager(hass)
        _install_control_services(hass, calls)
        await manager.async_setup()
        await manager.async_set_enabled(False)
        assert calls == [("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.1
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("past_end", [False, True])
async def test_ha_stop_retains_effect_until_fresh_manager_checks_schedule(
    hass, freezer, past_end
):
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    try:
        await manager._async_home_assistant_stop(None)
        assert calls == [("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        if past_end:
            freezer.move_to(dt_util.now() + timedelta(hours=2))
        manager = QuietHoursManager(hass)
        await manager.async_setup()
        assert hass.states.get(media).attributes["volume_level"] == (
            0.8 if past_end else 0.2
        )
        assert calls == [("volume_set", media)] * (2 if past_end else 1)
    finally:
        await manager.async_shutdown()
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert calls == [("volume_set", media)] * 2


async def test_new_manual_selection_binds_current_owner_of_reused_id(hass):
    manager, satellite, media, calls = await _enabled_manager(hass, 0.8)
    registry = er.async_get(hass)
    renamed = "media_player.original_speaker"
    try:
        quiet = hass.states.get(media)
        registry.async_update_entity(media, new_entity_id=renamed)
        hass.states.async_remove(media)
        hass.states.async_set(renamed, quiet.state, dict(quiet.attributes), context=quiet.context)
        replacement = registry.async_get_or_create(
            "media_player", "test", "independent-speaker",
            suggested_object_id=media.partition(".")[2],
        )
        assert replacement.entity_id == media
        hass.states.async_set(media, "idle", {"volume_level": 0.65})
        await manager.async_update_config({
            **manager.config.as_dict(),
            "overrides": {satellite: {"media_player_entity_id": media}},
        })
        assert manager.config.overrides[0].media_player_entity_id == media
        assert hass.states.get(renamed).attributes["volume_level"] == 0.8
        assert hass.states.get(media).attributes["volume_level"] == 0.2
        await manager.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.65
        assert calls == [
            ("volume_set", media), ("volume_set", renamed),
            ("volume_set", media), ("volume_set", media),
        ]
    finally:
        await manager.async_shutdown()


async def test_stalled_dispatch_follows_identity_across_manager_and_entity_rename(
    hass, monkeypatch
):
    _, original, _ = _install_satellite_entities(hass, volume=0.8)
    _, other, _ = _install_satellite_entities(hass, slug="other", volume=0.6)
    renamed = "media_player.renamed_while_dispatching"
    first = QuietHoursManager(hass)
    release = asyncio.Event()
    cancelled = asyncio.Event()
    calls = []

    async def volume(call):
        entity_id = call.data["entity_id"]
        value = call.data["volume_level"]
        calls.append((entity_id, value))
        if entity_id == original:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
            entity_id = renamed
        hass.states.async_set(entity_id, "idle", {"volume_level": value}, context=call.context)

    hass.services.async_register("media_player", "volume_set", volume)
    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(runtime, "_CONTROL_SERVICE_TIMEOUT", 0)
            with pytest.raises(TimeoutError, match="service timed out"):
                await first._async_set_volume(original, 0.2)
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        dispatch, = first._pending_service_calls.values()
        await first.async_suspend()
        er.async_get(hass).async_update_entity(original, new_entity_id=renamed)
        hass.states.async_set(renamed, "idle", {"volume_level": 0.8})
        second = QuietHoursManager(hass)
        with pytest.raises(runtime._ControlDispatchRejected, match="still running"):
            await second._async_set_volume(renamed, 0.8)
        await second._async_set_volume(other, 0.3)
        assert hass.states.get(other).attributes["volume_level"] == 0.3
        release.set()
        await dispatch
        assert hass.states.get(renamed).attributes["volume_level"] == 0.2
        await second._async_set_volume(renamed, 0.8)
        assert hass.states.get(renamed).attributes["volume_level"] == 0.8
        assert calls == [(original, 0.2), (other, 0.3), (renamed, 0.8)]
    finally:
        release.set()
        await asyncio.gather(*first._pending_service_calls.values(), return_exceptions=True)


async def test_cancelled_shutdown_waits_for_lock_and_restores_before_removal(hass):
    from custom_components.extended_openai_conversation_responses import (
        async_remove_entry,
    )
    from tests_real_ha.test_live_subentry_removal import _entry

    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    await manager._lock.acquire()
    stopped = asyncio.create_task(async_remove_entry(hass, _entry()))
    try:
        async with asyncio.timeout(10):
            while not manager._stopping:
                await asyncio.sleep(0)
        stopped.cancel()
        await asyncio.sleep(0)
        stopped.cancel()
        await asyncio.sleep(0)
        assert not stopped.done(), "Removal must retain ownership while shutdown waits"
    finally:
        manager._lock.release()
    with pytest.raises(asyncio.CancelledError):
        await stopped
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert calls == [("volume_set", media), ("volume_set", media)]
    assert manager.active is None
    assert (await manager._store.async_load())["active"] is None
    assert not manager._unsubscribers
    assert manager._registry_unsubscribe is None
    assert hass.states.get(manager._state_entity_id()) is None
    assert (
        "quiet_hours_manager" not in hass.data["extended_openai_conversation_responses"]
    )


@pytest.mark.parametrize("original", [0.1, 0.8])
async def test_observation_identity_survives_rename_and_restart(hass, original):
    manager, _, media, calls = await _enabled_manager(hass, original)
    try:
        hass.states.async_set(
            media, "idle", {"volume_level": 0.7}, context=Context(user_id="manual")
        )
        await manager.async_reconcile()
        calls.clear()
        registry = er.async_get(hass)
        entry = registry.async_get(media)
        renamed = "media_player.renamed_observation"
        registry.async_update_entity(media, new_entity_id=renamed)
        state = hass.states.get(media)
        hass.states.async_remove(media)
        hass.states.async_set(
            renamed, state.state, dict(state.attributes), context=state.context
        )
        await manager.async_reconcile()
        assert not calls
        assert hass.states.get(renamed).attributes["volume_level"] == 0.7
        stored = await manager._store.async_load()
        assert renamed in stored["active"]["observed_controls"]
        assert media not in stored["active"]["observed_controls"]
        assert stored["active"]["observed_identities"][renamed] == [
            entry.domain,
            entry.platform,
            entry.unique_id,
        ]
        # Recreate the manager without a graceful restoration that could hide
        # a lost observation by constructing a new baseline.
        manager._cancel_scheduled_callbacks()
        from custom_components.extended_openai_conversation_responses.quiet_hours import (
            QuietHoursManager,
        )

        restarted = QuietHoursManager(hass)
        await restarted.async_setup()
        try:
            assert not calls
            assert hass.states.get(renamed).attributes["volume_level"] == 0.7
            await restarted.async_set_enabled(False)
            assert not calls
        finally:
            await restarted.async_shutdown()
    finally:
        await manager.async_shutdown()


async def test_deleted_observation_does_not_suppress_reused_id(hass):
    manager, _, media, calls = await _enabled_manager(hass, 0.1)
    try:
        registry = er.async_get(hass)
        entry = registry.async_get(media)
        registry.async_remove(media)
        hass.states.async_remove(media)
        replacement = registry.async_get_or_create(
            entry.domain,
            entry.platform,
            "replacement-speaker",
            suggested_object_id=media.split(".")[1],
            device_id=entry.device_id,
        )
        assert replacement.entity_id == media
        hass.states.async_set(media, "idle", {"volume_level": 0.8})
        await manager.async_reconcile()
        assert calls == [("volume_set", media)]
        assert manager.active["controls"][media]["original_value"] == 0.8
        await manager.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == 0.8
    finally:
        await manager.async_shutdown()


async def test_registered_callback_queued_behind_shutdown_cannot_reapply(
    hass, monkeypatch
):
    manager, _, media, calls = await _enabled_manager(hass, 0.7)
    save = manager._store.async_save
    entered, finish = asyncio.Event(), asyncio.Event()
    writes = []

    async def blocked_save(data):
        writes.append(deepcopy(data))
        entered.set()
        await finish.wait()
        await save(data)

    monkeypatch.setattr(manager._store, "async_save", blocked_save)
    await manager._lock.acquire()
    stopped = asyncio.create_task(manager.async_shutdown())
    await asyncio.sleep(0)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await asyncio.sleep(0)
    manager._lock.release()
    try:
        await entered.wait()
        finish.set()
        await stopped
        await hass.async_block_till_done(wait_background_tasks=True)
        assert calls == [("volume_set", media), ("volume_set", media)]
        assert hass.states.get(media).attributes["volume_level"] == 0.7
        assert writes[-1]["active"] is None
        assert (await manager._store.async_load())["active"] is None
        assert manager.active is None
        assert not manager._unsubscribers
        assert hass.states.get(manager._state_entity_id()) is None
        await manager.async_setup()
        await manager.async_reconcile()
        assert hass.states.get(media).attributes["volume_level"] == 0.7
        assert len(calls) == 2
    finally:
        finish.set()
        await stopped


@pytest.mark.parametrize("setup_timing", ["queued", "after_shutdown"])
async def test_public_getter_after_shutdown_cannot_reattach_registry_listener(
    hass, monkeypatch, setup_timing
):
    registry_events = []
    original_callback = QuietHoursManager._async_registry_updated

    async def observed_callback(self, event):
        registry_events.append(event)
        await original_callback(self, event)

    monkeypatch.setattr(QuietHoursManager, "_async_registry_updated", observed_callback)
    manager, _, media, calls = await _enabled_manager(hass, 0.8)
    await hass.async_block_till_done()
    state_id = manager._state_entity_id()
    listeners_before = hass.bus.async_listeners()[er.EVENT_ENTITY_REGISTRY_UPDATED]
    assert manager._registry_unsubscribe is not None
    assert manager._unsubscribers
    entered, finish = asyncio.Event(), asyncio.Event()
    stopped = setup = None
    try:
        if setup_timing == "queued":
            save = manager._store.async_save

            async def blocked_save(data):
                entered.set()
                await finish.wait()
                await save(data)

            monkeypatch.setattr(manager._store, "async_save", blocked_save)
            stopped = asyncio.create_task(manager.async_shutdown())
            async with asyncio.timeout(10):
                await entered.wait()
            assert manager._stopping
            assert manager._lock.locked()
            setup = asyncio.create_task(async_get_quiet_hours(hass))
            await asyncio.sleep(0)
            assert not setup.done()
            finish.set()
            await stopped
            assert await setup is manager
        else:
            await manager.async_shutdown()
            assert await async_get_quiet_hours(hass) is manager

        await hass.async_block_till_done()
        registry_events.clear()
        assert manager._registry_unsubscribe is None
        assert (
            hass.bus.async_listeners().get(er.EVENT_ENTITY_REGISTRY_UPDATED, 0)
            == listeners_before - 1
        )
        assert not manager._unsubscribers
        assert manager.active is None
        assert hass.states.get(state_id) is None
        assert hass.states.get(media).attributes["volume_level"] == 0.8
        assert calls == [("volume_set", media), ("volume_set", media)]

        er.async_get(hass).async_update_entity(state_id, name="Stopped Quiet Hours")
        await hass.async_block_till_done()
        assert not registry_events
        assert not manager._unsubscribers
        assert hass.states.get(state_id) is None
        assert len(calls) == 2
    finally:
        finish.set()
        if stopped is not None:
            await stopped
        if setup is not None:
            await setup
        await manager.async_shutdown()


async def _manual_manager(hass, *, enabled=True):
    satellite, automatic_media, automatic_wake = _install_satellite_entities(hass)
    registry = er.async_get(hass)
    media = registry.async_get_or_create(
        "media_player", "test", "manual-speaker", suggested_object_id="chosen_speaker"
    ).entity_id
    wake = registry.async_get_or_create(
        "switch", "test", "manual-wake", suggested_object_id="chosen_wake"
    ).entity_id
    hass.states.async_set(media, "idle", {"volume_level": 0.8})
    hass.states.async_set(wake, "on")
    calls = []
    _install_control_services(hass, calls)
    manager = await async_get_quiet_hours(hass)
    now = dt_util.now()
    await manager.async_update_config(
        {
            "enabled": enabled,
            "start": (now - timedelta(hours=1)).strftime("%H:%M"),
            "end": (now + timedelta(hours=1)).strftime("%H:%M"),
            "max_volume": 0.2,
            "wake_sound": "off",
            "overrides": {
                satellite: {
                    "media_player_entity_id": media,
                    "wake_sound_entity_id": wake,
                }
            },
        }
    )
    return manager, satellite, media, wake, automatic_media, automatic_wake, calls


def _rename_selected(hass, old_id, new_id):
    registry = er.async_get(hass)
    entry = registry.async_get(old_id)
    registry.async_update_entity(old_id, new_entity_id=new_id)
    state = hass.states.get(old_id)
    hass.states.async_remove(old_id)
    hass.states.async_set(
        new_id, state.state, dict(state.attributes), context=state.context
    )
    return [entry.domain, entry.platform, entry.unique_id]


def _retire_for_restart(manager):
    # Model a process replacement without the graceful end-of-period restore.
    manager._stopping = True
    manager._cancel_scheduled_callbacks()
    if manager._registry_unsubscribe is not None:
        manager._registry_unsubscribe()
        manager._registry_unsubscribe = None


@pytest.mark.parametrize("enabled", [True, False])
async def test_manual_selections_follow_registry_renames_and_restart(hass, enabled):
    (
        manager,
        satellite,
        media,
        wake,
        auto_media,
        auto_wake,
        calls,
    ) = await _manual_manager(hass, enabled=enabled)
    new_satellite, new_media, new_wake = (
        "assist_satellite.renamed",
        "media_player.renamed",
        "switch.renamed",
    )
    bindings = {
        new_media: _rename_selected(hass, media, new_media),
        new_wake: _rename_selected(hass, wake, new_wake),
        new_satellite: _rename_selected(hass, satellite, new_satellite),
    }
    calls.clear()
    await manager.async_reconcile()
    await hass.async_block_till_done()
    assert not calls, (
        calls,
        manager._config,
        manager._selection_identities,
        manager.active,
    )
    stored = await manager._store.async_load()
    assert stored["config"]["overrides"] == {
        new_satellite: {
            "media_player_entity_id": new_media,
            "wake_sound_entity_id": new_wake,
        }
    }
    assert stored["selection_identities"] == bindings
    _retire_for_restart(manager)
    restarted = QuietHoursManager(hass)
    await restarted.async_setup()
    try:
        assert not calls
        if not enabled:
            await restarted.async_set_enabled(True)
            assert sorted(calls) == sorted(
                [("volume_set", new_media), ("turn_off", new_wake)]
            )
        assert hass.states.get(new_media).attributes["volume_level"] == 0.2
        assert hass.states.get(new_wake).state == "off"
        assert hass.states.get(auto_media).attributes["volume_level"] == 0.6
        assert hass.states.get(auto_wake).state == "on"
        calls.clear()
        await restarted.async_update_config(restarted._config.as_dict())
        assert not calls
        await restarted.async_set_enabled(False)
        assert sorted(calls) == sorted(
            [("volume_set", new_media), ("turn_on", new_wake)]
        )
        assert hass.states.get(new_media).attributes["volume_level"] == 0.8
        assert hass.states.get(new_wake).state == "on"
    finally:
        await restarted.async_shutdown()


async def test_manual_selection_rename_preserves_independent_choice(hass):
    manager, satellite, media, wake, _, _, calls = await _manual_manager(hass)
    try:
        hass.states.async_set(wake, "on", context=Context(user_id="independent"))
        await manager.async_reconcile()
        renamed = "switch.released_choice"
        _rename_selected(hass, wake, renamed)
        calls.clear()
        await manager.async_reconcile()
        await manager.async_update_config(manager._config.as_dict())
        assert not calls
        assert hass.states.get(renamed).state == "on"
        assert renamed not in manager.active["controls"]
        await manager.async_set_enabled(False)
        assert calls == [("volume_set", media)]
    finally:
        await manager.async_shutdown()


async def test_deleted_manual_selection_does_not_control_reused_id(hass):
    manager, _, media, wake, _, _, calls = await _manual_manager(hass)
    try:
        registry = er.async_get(hass)
        registry.async_remove(wake)
        hass.states.async_remove(wake)
        replacement = registry.async_get_or_create(
            "switch", "test", "different-wake", suggested_object_id=wake.split(".")[1]
        )
        assert replacement.entity_id == wake
        hass.states.async_set(wake, "on")
        calls.clear()
        await manager.async_reconcile()
        await manager.async_update_config(manager._config.as_dict())
        assert not calls
        assert hass.states.get(wake).state == "on"
        await manager.async_set_enabled(False)
        assert calls == [("volume_set", media)]
    finally:
        await manager.async_shutdown()


async def test_selection_rename_save_failure_prevents_device_writes(hass, monkeypatch):
    manager, _, media, _, _, _, calls = await _manual_manager(hass)
    try:
        renamed = "media_player.renamed_during_save_failure"
        await manager._lock.acquire()
        _rename_selected(hass, media, renamed)
        original = manager._store.async_save

        async def fail(_data):
            raise OSError("save unavailable")

        monkeypatch.setattr(manager._store, "async_save", fail)
        calls.clear()
        manager._lock.release()
        with pytest.raises(OSError):
            await manager.async_reconcile()
        assert not calls
        assert hass.states.get(renamed).attributes["volume_level"] == 0.2
        monkeypatch.setattr(manager._store, "async_save", original)
        await manager.async_reconcile()
        assert not calls
        await manager.async_set_enabled(False)
        assert hass.states.get(renamed).attributes["volume_level"] == 0.8
    finally:
        monkeypatch.setattr(manager._store, "async_save", original)
        await manager.async_shutdown()


@pytest.mark.parametrize("kind", ["media_player", "switch", "assist_satellite"])
@pytest.mark.parametrize(
    "revisioned,reuse", [(False, False), (True, False), (True, True)]
)
async def test_stale_quiet_hours_save_cannot_undo_renames(
    hass, kind, revisioned, reuse
):
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses.management_permissions import (
        async_quiet_hours_command,
    )

    manager, satellite, media, wake, _, _, calls = await _manual_manager(hass)
    stale = deepcopy(manager.snapshot())
    old = {"media_player": media, "switch": wake, "assist_satellite": satellite}[kind]
    new = f"{kind}.renamed_after_page_loaded"
    _rename_selected(hass, old, new)
    await manager.async_reconcile()
    if reuse:
        entry = er.async_get(hass).async_get_or_create(
            kind, "test", "unrelated-replacement", suggested_object_id=old.split(".")[1]
        )
        assert entry.entity_id == old
        hass.states.async_set(
            old, "on" if kind == "switch" else "idle", {"volume_level": 0.95}
        )
    calls.clear()
    stale["config"]["max_volume"] = 0.25
    try:
        if revisioned:
            with pytest.raises(HomeAssistantError, match="changed; reload"):
                await async_quiet_hours_command(
                    hass,
                    True,
                    {
                        "action": "update",
                        "config": stale["config"],
                        "revision": stale["revision"],
                    },
                )
        else:
            with pytest.raises(ValueError, match="no longer exists; reload"):
                await manager.async_update_config(stale["config"])
        assert not calls
        assert manager.config.max_volume == 0.2
        assert new in manager._selected_entity_ids()
        if reuse:
            assert hass.states.get(old).attributes["volume_level"] == 0.95
        fresh = manager.snapshot()
        fresh["config"]["max_volume"] = 0.25
        await async_quiet_hours_command(
            hass,
            True,
            {
                "action": "update",
                "config": fresh["config"],
                "revision": fresh["revision"],
            },
        )
        assert manager.config.max_volume == 0.25
        current_media = new if kind == "media_player" else media
        assert hass.states.get(current_media).attributes["volume_level"] == 0.25
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("kind", ["volume", "switch"])
@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("change", ["rename", "rename_during_save", "replacement"])
async def test_pending_application_follows_satellite_identity_after_restart(
    hass, monkeypatch, kind, manual, change
):
    (
        manager,
        satellite,
        media,
        wake,
        auto_media,
        auto_wake,
        calls,
    ) = await _manual_manager(hass, enabled=False)
    if not manual:
        config = manager.config.as_dict()
        config["overrides"] = {}
        await manager.async_update_config(config)
        media, wake = auto_media, auto_wake
    if kind == "switch":
        hass.states.async_set(media, "idle", {"volume_level": 0.1})
    target = media if kind == "volume" else wake
    original = manager._store.async_save
    captured = None

    async def interrupted(data):
        nonlocal captured
        await original(data)
        if captured is None and target in (data.get("active") or {}).get(
            "pending_controls", {}
        ):
            captured = deepcopy(data)
            raise OSError("process lost after durable intent")

    monkeypatch.setattr(manager._store, "async_save", interrupted)
    with pytest.raises(OSError):
        await manager.async_set_enabled(True)
    assert captured is not None
    assert not calls
    _retire_for_restart(manager)
    renamed = "assist_satellite.renamed_before_dispatch"
    if change == "replacement":
        registry = er.async_get(hass)
        previous = registry.async_get(satellite)
        registry.async_remove(satellite)
        hass.states.async_remove(satellite)
        created = registry.async_get_or_create(
            "assist_satellite",
            previous.platform,
            "replacement-before-dispatch",
            suggested_object_id=satellite.split(".", 1)[1],
            device_id=previous.device_id,
        )
        assert created.entity_id == satellite
        hass.states.async_set(satellite, "idle")
    else:
        _rename_selected(hass, satellite, renamed)
    restarted = QuietHoursManager(hass)
    if change == "rename_during_save":
        first_name = renamed
        renamed += "_again"
        save = restarted._store.async_save
        renamed_again = False

        async def save_with_rename(data):
            nonlocal renamed_again
            await save(data)
            if not renamed_again:
                renamed_again = True
                _rename_selected(hass, first_name, renamed)

        monkeypatch.setattr(restarted._store, "async_save", save_with_rename)
    try:
        await restarted.async_setup()
        if change == "replacement":
            assert not any(entity_id == target for _, entity_id in calls)
            assert target not in restarted.active["controls"]
            assert hass.states.get(media).attributes["volume_level"] == (
                (0.8 if manual else 0.6) if kind == "volume" else 0.1
            )
            assert hass.states.get(wake).state == (
                "off" if not manual and kind == "volume" else "on"
            )
            await restarted.async_reconcile()
            assert not any(entity_id == target for _, entity_id in calls)
            return
        if manual:
            assert restarted.config.overrides[0].satellite_entity_id == renamed
        assert hass.states.get(media).attributes["volume_level"] == (
            0.2 if kind == "volume" else 0.1
        )
        assert hass.states.get(wake).state == "off"
        assert restarted.active["controls"][target]["satellite_entity_id"] == renamed
        await restarted.async_reconcile()
        assert (
            calls.count(("volume_set" if kind == "volume" else "turn_off", target)) == 1
        )
        await restarted.async_set_enabled(False)
        assert hass.states.get(media).attributes["volume_level"] == (
            (0.8 if manual else 0.6) if kind == "volume" else 0.1
        )
        assert hass.states.get(wake).state == "on"
    finally:
        await restarted.async_shutdown()


async def test_enable_toggle_resolves_unprocessed_manual_selection_rename(hass):
    manager, _, media, _, _, _, calls = await _manual_manager(hass)
    # Hold the registry notification to exercise the service path before a
    # periodic/event reconciliation has migrated its saved selections.
    manager._registry_unsubscribe()
    manager._registry_unsubscribe = None
    renamed = "media_player.renamed_before_toggle"
    _rename_selected(hass, media, renamed)
    calls.clear()
    try:
        await manager.async_set_enabled(False)
        assert hass.states.get(renamed).attributes["volume_level"] == 0.8
        assert calls.count(("volume_set", renamed)) == 1
        assert manager.config.overrides[0].media_player_entity_id == renamed
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("kind", ["volume", "switch"])
async def test_public_policy_skips_unregistered_control_and_retries_after_restart(
    hass, caplog, kind
):
    """An unsupported YAML control cannot poison verified offline restoration."""
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from custom_components.extended_openai_conversation_responses.management_ui import (
        async_management_command,
    )

    satellite, media, wake = _install_satellite_entities(hass, volume=0.8)
    unsupported = (
        "media_player.yaml_speaker" if kind == "volume" else "switch.yaml_wake"
    )
    healthy = wake if kind == "volume" else media
    attributes = {"volume_level": 0.8} if kind == "volume" else {}
    hass.states.async_set(unsupported, "idle" if kind == "volume" else "on", attributes)
    original = hass.states.get(unsupported)
    registry = er.async_get(hass)
    assert registry.async_get(unsupported) is None
    calls = []
    _install_control_services(hass, calls)
    admin = await hass.auth.async_create_user("Quiet admin", group_ids=["system-admin"])

    async def manage(action, **fields):
        return await async_management_command(
            hass, admin.id, True, {"section": "quiet_hours", "action": action, **fields}
        )

    now = dt_util.now()
    field = "media_player_entity_id" if kind == "volume" else "wake_sound_entity_id"
    config = {
        "enabled": True,
        "start": (now - timedelta(hours=1)).strftime("%H:%M"),
        "end": (now + timedelta(hours=1)).strftime("%H:%M"),
        "max_volume": 0.2,
        "wake_sound": "off",
        "overrides": {satellite: {field: unsupported}},
    }
    result = await manage("update", config=config)
    manager = await async_get_quiet_hours(hass)
    try:
        assert result["config"]["overrides"][satellite][field] == unsupported
        assert hass.states.get(unsupported) is original
        assert all(entity_id != unsupported for _, entity_id in calls)
        assert unsupported in caplog.text and "registry identity" in caplog.text
        assert unsupported not in manager.active["observed_controls"]
        assert unsupported not in manager.active["pending_controls"]
        assert set(manager.active["controls"]) == {healthy}
        healthy_quiet = hass.states.get(healthy)
        record = deepcopy(manager.active["controls"][healthy])
        assert record["registry_identity"]

        # A graceful shutdown must retain the healthy device's offline baseline.
        for entity_id in (unsupported, healthy):
            hass.states.async_set(entity_id, "unavailable")
        await manager.async_shutdown()
        record["restoration_pending"] = True
        stored = await manager._store.async_load()
        assert stored["active"]["controls"][healthy] == record
        assert unsupported not in stored["active"]["controls"]
        hass.data[DOMAIN].pop("quiet_hours_manager")
        manager = await async_get_quiet_hours(hass)
        assert not manager.startup_unavailable
        assert (await manage("get"))["config"]["overrides"][satellite][
            field
        ] == unsupported
        assert manager.active["controls"][healthy] == record

        # The retained selection is retryable; its genuine registry event applies
        # the policy without an editor save or a synthetic ownership identity.
        hass.states.async_remove(unsupported)
        registered = registry.async_get_or_create(
            unsupported.split(".")[0],
            "test",
            "now-durable-control",
            suggested_object_id=unsupported.split(".")[1],
        )
        assert registered.entity_id == unsupported
        hass.states.async_set(unsupported, original.state, dict(original.attributes))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert manager.active["controls"][unsupported]["registry_identity"] == [
            registered.domain,
            registered.platform,
            registered.unique_id,
        ]
        assert manager.active["controls"][unsupported]["original_value"] == (
            0.8 if kind == "volume" else True
        )
        assert (
            calls.count(("volume_set" if kind == "volume" else "turn_off", unsupported))
            == 1
        )

        # Disabling restores the new control, preserving the older offline one
        # until it reports the quiet value again with its original effect context.
        await manage("update", config={**config, "enabled": False})
        assert hass.states.get(unsupported).state == original.state
        assert dict(hass.states.get(unsupported).attributes) == dict(
            original.attributes
        )
        record["restore_before_apply"] = True
        assert manager.active["controls"][healthy] == record
        hass.states.async_set(
            healthy,
            healthy_quiet.state,
            dict(healthy_quiet.attributes),
            context=healthy_quiet.context,
        )
        await manager.async_reconcile()
        restored = hass.states.get(healthy)
        assert (
            restored.state if kind == "volume" else restored.attributes["volume_level"]
        ) == ("on" if kind == "volume" else 0.8)
        assert manager.active is None
    finally:
        await manager.async_shutdown()


@pytest.mark.parametrize("kind", ["volume", "switch"])
async def test_unregistered_no_change_observation_still_respects_manual_release(
    hass, kind
):
    """Only a new effect requires identity; a non-owning observation stays released."""
    satellite, _, _ = _install_satellite_entities(hass)
    entity_id = "media_player.yaml_quiet" if kind == "volume" else "switch.yaml_quiet"
    hass.states.async_set(
        entity_id,
        "idle" if kind == "volume" else "off",
        {"volume_level": 0.1} if kind == "volume" else {},
    )
    calls = []
    _install_control_services(hass, calls)
    manager = await async_get_quiet_hours(hass)
    now = dt_util.now()
    try:
        await manager.async_update_config(
            {
                "enabled": True,
                "start": (now - timedelta(hours=1)).strftime("%H:%M"),
                "end": (now + timedelta(hours=1)).strftime("%H:%M"),
                "max_volume": 0.2,
                "wake_sound": "off",
                "overrides": {
                    satellite: {
                        "media_player_entity_id"
                        if kind == "volume"
                        else "wake_sound_entity_id": entity_id,
                    }
                },
            }
        )
        assert entity_id in manager.active["observed_controls"]
        hass.states.async_set(
            entity_id,
            "idle" if kind == "volume" else "on",
            {"volume_level": 0.7} if kind == "volume" else {},
        )
        manual = hass.states.get(entity_id)
        hass.states.async_remove(entity_id)
        registered = er.async_get(hass).async_get_or_create(
            entity_id.split(".")[0],
            "test",
            "registered-after-observation",
            suggested_object_id=entity_id.split(".")[1],
        )
        assert registered.entity_id == entity_id
        hass.states.async_set(
            entity_id,
            manual.state,
            dict(manual.attributes),
            context=manual.context,
        )
        manual = hass.states.get(entity_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        await manager.async_reconcile()
        await manager.async_set_enabled(False)
        assert hass.states.get(entity_id) is manual
        assert all(target != entity_id for _, target in calls)
    finally:
        await manager.async_shutdown()
