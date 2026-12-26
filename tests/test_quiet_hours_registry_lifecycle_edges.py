"""Verify Quiet Hours defers device changes when discovery or ownership changes."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as runtime,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_quiet_hours_discovery import (
    MEDIA,
    MID,
    SAT,
    WAKE,
    setup_controls as _setup_controls,
)
from tests.test_quiet_hours_runtime import _stateful_public_manager

setup_controls = _setup_controls


async def test_backend_getter_rejects_manager_removed_during_store_setup(
    hass, monkeypatch
):
    original = _stateful_public_manager(hass)
    domain = hass.data.setdefault(runtime.DOMAIN, {})
    domain[runtime._RUNTIME_KEY] = original
    entered, finish = asyncio.Event(), asyncio.Event()

    async def setup():
        entered.set()
        await finish.wait()

    monkeypatch.setattr(original, "async_setup", setup)
    getter = asyncio.create_task(runtime.async_get_quiet_hours(hass))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        domain.pop(runtime._RUNTIME_KEY)
        finish.set()
        with pytest.raises(HomeAssistantError, match="shutting down"):
            await getter
    finally:
        finish.set()
        await asyncio.gather(getter, return_exceptions=True)


async def test_retarget_defers_until_volume_capability_returns(setup_controls):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    assert (MEDIA, 0.2) in s.calls
    s.calls.clear()
    s.states[MEDIA].attributes["supported_features"] = 0

    await s.manager.async_update_config(
        {**s.manager.config.as_dict(), "max_volume": 0.1}
    )

    assert s.calls == []
    assert s.manager.active["controls"][MEDIA]["original_value"] == 0.8
    s.states[MEDIA].attributes.pop("supported_features")
    await s.manager.async_reconcile(now=MID)
    assert s.calls == [(MEDIA, 0.1)]
    assert s.manager.active["controls"][MEDIA]["original_value"] == 0.8


async def test_only_version_two_is_migratable_quiet_hours_storage(hass):
    store = runtime.QuietHoursManager(hass)._store
    generation = {"config": {}, "active": None}
    assert await store._async_migrate_func(2, 1, generation) == generation
    with pytest.raises(NotImplementedError):
        await store._async_migrate_func(1, 1, generation)


@pytest.mark.parametrize("change_kind", ["volume", "wake_sound"])
async def test_detached_manual_observation_survives_either_target_change(
    setup_controls, change_kind
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    s.report(MEDIA, 0.6)
    await s.manager.async_reconcile(now=MID)
    assert MEDIA not in s.manager.active["controls"]
    original = s.entries.pop(MEDIA)
    s.states.pop(MEDIA)
    await s.manager.async_reconcile(now=MID)
    before = s.manager.active["detached_observations"]
    assert {tuple(identity) for identity in before.values()} == {
        ("media_player", "esphome", MEDIA)
    }
    config = s.manager.config.as_dict()
    if change_kind == "volume":
        config["max_volume"] = 0.1
    else:
        config["wake_sound"] = "unchanged"
    await s.manager.async_update_config(config)
    assert s.manager.active["detached_observations"] == before
    restarted = type(s.manager)(s.hass)
    restarted._store = s.manager._store
    assert await restarted._async_load_initial_state_locked()
    returned = "media_player.returned"
    original.entity_id = returned
    s.entries[returned] = original
    s.report(returned, 0.6)
    s.calls.clear()
    await restarted.async_reconcile(now=MID)
    assert s.states[returned].attributes["volume_level"] == 0.6
    assert returned not in restarted.active["controls"]
    assert not [item for item in s.calls if item[0] == returned]


async def test_malformed_control_record_quarantines_the_saved_quiet_hours_generation(
    setup_controls,
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    s.stored["active"]["controls"][MEDIA] = None
    s.calls.clear()
    restarted = runtime.QuietHoursManager(s.hass)
    restarted._store = s.manager._store
    s.manager._store.async_save.reset_mock()
    await restarted.async_setup()
    assert restarted.startup_unavailable
    assert s.stored["active"]["controls"][MEDIA] is None
    assert s.calls == []
    s.manager._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("review_token", ["", "stale"])
async def test_quiet_hours_rebind_rejects_missing_or_stale_review(
    setup_controls, monkeypatch, review_token
):
    from custom_components.extended_openai_conversation_responses import (
        management_permissions,
        management_ui,
    )

    s = setup_controls
    monkeypatch.setattr(
        management_permissions,
        "async_get_quiet_hours",
        AsyncMock(return_value=s.manager),
    )
    with pytest.raises(
        HomeAssistantError, match=r"Reload Quiet Hours|reviewed replacement changed"
    ):
        await management_ui.async_management_command(
            s.hass,
            "admin",
            True,
            {
                "section": "quiet_hours",
                "action": "rebind",
                "selection": MEDIA,
                "revision": s.manager.revision(),
                "review_token": review_token,
            },
        )
    s.manager._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("adjustment", ["unchanged", "manual", "returned", "legacy"])
async def test_untouched_volume_requires_matching_baseline_after_reload(
    setup_controls, adjustment
):
    """Distinguish a speaker that started quiet from a later independent choice."""
    s = setup_controls
    s.report(MEDIA, 0.13)
    await s.manager.async_reconcile(now=MID)
    assert MEDIA not in s.manager.active["controls"]
    assert s.manager._unchanged_observation(MEDIA)[1] == 0.13
    assert next(
        item["status"] for item in s.manager.snapshot()["control_status"]
        if item["entity_id"] == MEDIA
    ) == "already_quiet"
    if adjustment in {"manual", "returned"}:
        s.report(MEDIA, 0.51)
        if adjustment == "returned":
            await s.manager.async_reconcile(now=MID)
            s.report(MEDIA, 0.13)
    elif adjustment == "legacy":
        s.stored["active"].pop("unchanged_values")

    restarted = type(s.manager)(s.hass)
    restarted._store = s.manager._store
    assert await restarted._async_load_initial_state_locked()
    s.calls.clear()
    await restarted.async_update_config(
        {**restarted.config.as_dict(), "max_volume": 0.07}
    )
    if adjustment == "unchanged":
        assert s.calls == [(MEDIA, 0.07)]
        assert restarted.active["controls"][MEDIA]["original_value"] == 0.13
    else:
        assert not s.calls
        assert MEDIA not in restarted.active["controls"]
        assert restarted._unchanged_observation(MEDIA) is None
        assert next(
            item["status"] for item in restarted.snapshot()["control_status"]
            if item["entity_id"] == MEDIA
        ) == "unowned"


@pytest.mark.parametrize("bad", [[], {"unknown": 0.1}, True, -0.5, 1.1, "0.1"])
async def test_invalid_quiet_starting_values_cannot_authorize_retarget(
    setup_controls, bad
):
    s = setup_controls
    s.report(MEDIA, 0.13)
    await s.manager.async_reconcile(now=MID)
    key, _ = s.manager._unchanged_observation(MEDIA)
    active = s.stored["active"]
    active["unchanged_values"] = bad if isinstance(bad, (list, dict)) else {key: bad}
    with pytest.raises(ValueError, match="starting value"):
        s.manager._normalize_active(active)


async def test_retarget_rechecks_manual_adjustment_during_policy_save(setup_controls):
    s = setup_controls
    s.report(MEDIA, 0.15)
    await s.manager.async_reconcile(now=MID)
    s.calls.clear()
    save = s.manager._store.async_save
    adjusted = False

    async def write(data):
        nonlocal adjusted
        await save(data)
        if not adjusted:
            adjusted = True
            s.report(MEDIA, 0.65)

    s.manager._store.async_save = write
    await s.manager.async_update_config({**s.manager.config.as_dict(), "max_volume": 0.10})
    assert adjusted and not s.calls
    assert MEDIA not in s.manager.active["controls"]
    assert s.states[MEDIA].attributes["volume_level"] == 0.65


@pytest.mark.parametrize("removed", [True, False])
async def test_quiet_baseline_cannot_follow_a_reused_entity_id_at_dispatch(
    setup_controls, removed
):
    """Simulate a registry change between discovery and the last ownership check."""
    s = setup_controls
    s.report(MEDIA, 0.13)
    await s.manager.async_reconcile(now=MID)
    s.calls.clear()
    entry = s.entries.pop(MEDIA)
    if not removed:
        entry.unique_id = "replacement"
        s.entries[MEDIA] = entry
    controls = s.manager._active["controls"]
    await s.manager._async_apply_volume_locked(SAT, MEDIA, controls, desired=0.07)
    assert not s.calls
    assert MEDIA not in controls
    assert s.manager._unchanged_observation(MEDIA)[1] == 0.13
    entry.unique_id = MEDIA
    s.entries[MEDIA] = entry
    await s.manager.async_update_config(
        {**s.manager.config.as_dict(), "max_volume": 0.07}
    )
    assert s.calls == [(MEDIA, 0.07)]
    assert s.manager.active["controls"][MEDIA]["original_value"] == 0.13


@pytest.mark.parametrize("manual", [True, False])
async def test_quiet_wake_sound_only_retargets_an_untouched_switch(
    setup_controls, manual
):
    s = setup_controls
    s.report(WAKE, "off")
    await s.manager.async_reconcile(now=MID)
    assert s.manager._unchanged_observation(WAKE)[1] is False
    s.calls.clear()
    if manual:
        s.report(WAKE, "on")
        await s.manager.async_reconcile(now=MID)
        s.report(WAKE, "off")
    await s.manager.async_update_config(
        {**s.manager.config.as_dict(), "wake_sound": "on"}
    )
    assert s.calls == ([] if manual else [(WAKE, "turn_on")])
    assert (WAKE in s.manager.active["controls"]) is not manual
