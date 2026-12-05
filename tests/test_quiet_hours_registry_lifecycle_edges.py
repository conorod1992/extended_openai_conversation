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
async def test_detached_manual_observation_is_reconsidered_only_for_changed_control_kind(
    setup_controls, change_kind
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    s.report(MEDIA, 0.6)
    await s.manager.async_reconcile(now=MID)
    assert MEDIA not in s.manager.active["controls"]
    s.entries.pop(MEDIA)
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
    assert s.manager.active.get("detached_observations", {}) == (
        {} if change_kind == "volume" else before
    )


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
