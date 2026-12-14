"""HA config-entry unload/reload suspends global effects without erasing preferences."""

from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import extended_openai_conversation_responses as integration
from custom_components.extended_openai_conversation_responses import quiet_hours
from custom_components.extended_openai_conversation_responses.global_runtime import (
    LOADED_ENTRIES,
)
from custom_components.extended_openai_conversation_responses.intercom import (
    async_get_intercom,
)
from custom_components.extended_openai_conversation_responses.quiet_hours import (
    async_get_quiet_hours,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_quiet_hours_scheduling import (
    _install_control_services,
    _install_satellite_entities,
)


@pytest.mark.parametrize("offline", [False, True])
async def test_last_loaded_entry_unload_and_reload_preserve_global_policy(
    hass, offline
):
    first = _make_entry("First", include_ai_task=False)
    second = _make_entry("Second", include_ai_task=False)
    await _setup_entry(hass, first)
    await _setup_entry(hass, second)
    _, media, _ = _install_satellite_entities(hass, volume=0.8)
    calls = []
    _install_control_services(hass, calls)
    quiet = await async_get_quiet_hours(hass)
    now = dt_util.now()
    await quiet.async_update_config(
        {
            "enabled": True,
            "start": (now - timedelta(hours=1)).strftime("%H:%M"),
            "end": (now + timedelta(hours=1)).strftime("%H:%M"),
            "max_volume": 0.2,
            "wake_sound": "unchanged",
        }
    )
    broadcast = await async_get_intercom(hass)
    await broadcast.async_set_enabled(True)
    await broadcast.async_set_builtin_voice_command(False)
    identity = quiet._state_entity_id()
    registry = er.async_get(hass)
    registry.async_update_entity(identity, name="Saved Quiet Policy")
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert await hass.config_entries.async_unload(first.entry_id)
    assert first.state is ConfigEntryState.NOT_LOADED
    assert hass.data[LOADED_ENTRIES] == {second.entry_id}
    assert await async_get_quiet_hours(hass) is quiet
    if offline:
        hass.states.async_set(media, "unavailable", {"volume_level": 0.2})
    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data[LOADED_ENTRIES] == set()
    assert hass.states.get(identity) is None
    assert registry.async_get(identity).name == "Saved Quiet Policy"
    assert not quiet._unsubscribers and quiet._registry_unsubscribe is None
    if offline:
        stored = await quiet._store.async_load()
        assert stored["active"]["controls"][media]["original_value"] == 0.8
        hass.states.async_set(media, "idle", {"volume_level": 0.2})
    else:
        assert hass.states.get(media).attributes["volume_level"] == 0.8
    for getter in [async_get_quiet_hours, async_get_intercom]:
        with pytest.raises(HomeAssistantError, match="loaded"):
            await getter(hass)
    assert await hass.config_entries.async_setup(first.entry_id)
    await hass.async_block_till_done()
    resumed = await async_get_quiet_hours(hass)
    assert resumed is not quiet
    assert resumed.active["controls"][media]["original_value"] == 0.8
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert resumed._state_entity_id() == identity
    resumed_broadcast = await async_get_intercom(hass)
    assert resumed_broadcast.enabled and not resumed_broadcast.builtin_voice_command
    assert resumed_broadcast.pending() == []
    before_reload = list(calls)
    publication = hass.states.get(identity)
    assert await hass.config_entries.async_reload(first.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls == before_reload
    assert hass.states.get(identity) is publication
    assert hass.data[LOADED_ENTRIES] == {first.entry_id}
    assert (await async_get_quiet_hours(hass)).active["controls"][media][
        "original_value"
    ] == 0.8
    assert await hass.config_entries.async_unload(first.entry_id)


@pytest.mark.parametrize(
    "state", [CoreState.stopping, CoreState.final_write, CoreState.stopped]
)
async def test_late_setup_cannot_rearm_maintenance_after_shutdown(hass, state):
    """A reload can reach setup after Core already ran the one-shot stop hooks."""
    from custom_components.extended_openai_conversation_responses import (
        conversation_archive as archive,
        model_catalog_manager as catalog,
    )

    entry = _make_entry("Late reload", include_ai_task=False)
    await _setup_entry(hass, entry)
    assert archive._ARCHIVE_RETENTION in hass.data
    assert catalog._DATA_REFRESH in hass.data
    original_state = hass.state
    try:
        hass.set_state(state)
        archive.async_stop_archive_retention(hass)
        catalog.async_stop_model_catalog_refresh(hass)
        archive.async_start_archive_retention(hass)
        catalog.async_start_model_catalog_refresh(hass)
        assert catalog._DATA_REFRESH not in hass.data
        assert archive._ARCHIVE_RETENTION not in hass.data
    finally:
        hass.set_state(original_state)
        archive.async_stop_archive_retention(hass)
        catalog.async_stop_model_catalog_refresh(hass)


async def test_last_entry_unload_does_not_restore_after_core_has_stopped(
    hass, monkeypatch
):
    entry = _make_entry("Last provider", include_ai_task=False)
    await _setup_entry(hass, entry)
    recovery = AsyncMock()
    monkeypatch.setattr(integration, "async_restore_saved_quiet_hours", recovery)
    saved_manager = Mock()
    monkeypatch.setattr(quiet_hours, "_RuntimeQuietHoursManager", saved_manager)

    original_state = hass.state
    hass.set_state(CoreState.stopped)
    try:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        recovery.assert_not_awaited()

        # A previously queued recovery can reach the same boundary after stop.
        await quiet_hours.async_restore_saved_quiet_hours(hass)
        saved_manager.assert_not_called()
    finally:
        hass.set_state(original_state)


@pytest.mark.parametrize("departure", ["disable", "setup_failure"])
async def test_last_entry_unavailable_after_reload_restores_effect(
    hass, monkeypatch, departure
):
    from homeassistant.config_entries import ConfigEntryDisabler
    from homeassistant.exceptions import ConfigEntryAuthFailed

    entry = _make_entry("Last provider", include_ai_task=False)
    await _setup_entry(hass, entry)
    _, media, _ = _install_satellite_entities(hass, volume=0.8)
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
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    if departure == "disable":
        assert await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
    else:
        monkeypatch.setattr(
            integration, "async_setup_entry", AsyncMock(side_effect=ConfigEntryAuthFailed)
        )
        assert not await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(media).attributes["volume_level"] == 0.8
    assert calls == [("volume_set", media), ("volume_set", media)]
    assert hass.states.get(manager._state_entity_id()) is None
    assert not hass.data[LOADED_ENTRIES]


@pytest.mark.parametrize("offline", [False, True])
async def test_crash_startup_restores_without_successful_provider_setup(
    hass, monkeypatch, offline
):
    import httpx
    from openai import AuthenticationError

    from custom_components.extended_openai_conversation_responses.const import (
        CONF_SKIP_AUTHENTICATION,
    )

    _, media, _ = _install_satellite_entities(hass, volume=0.8)
    _install_control_services(hass)
    old = await async_get_quiet_hours(hass)
    now = dt_util.now()
    await old.async_update_config(
        {
            "enabled": True,
            "start": (now - timedelta(hours=1)).strftime("%H:%M"),
            "end": (now + timedelta(hours=1)).strftime("%H:%M"),
            "max_volume": 0.2,
            "wake_sound": "unchanged",
        }
    )
    identity = old._state_entity_id()
    registry = er.async_get(hass)
    registry.async_update_entity(identity, name="Preserved startup identity")
    # Simulate an abrupt process loss: retire callbacks without restoring devices.
    old._stopping = True
    old._cancel_scheduled_callbacks()
    for attribute in ["_registry_unsubscribe", "_timezone_unsubscribe"]:
        callback = getattr(old, attribute)
        if callback is not None:
            callback()
            setattr(old, attribute, None)
    hass.data[integration.DOMAIN].pop("quiet_hours_manager")
    hass.states.async_remove(identity)
    if offline:
        hass.states.async_set(media, "unavailable", {"volume_level": 0.2})
    entry = _make_entry(
        "Failed after crash",
        include_ai_task=False,
        data={CONF_SKIP_AUTHENTICATION: False},
    )
    entry.add_to_hass(hass)
    error = AuthenticationError(
        "invalid",
        response=httpx.Response(
            401, request=httpx.Request("GET", "https://example.invalid")
        ),
        body=None,
    )
    with monkeypatch.context() as scoped:
        auth = AsyncMock(side_effect=error)
        scoped.setattr(integration, "get_authenticated_client", auth)
        assert not await hass.config_entries.async_setup(entry.entry_id)
        auth.assert_awaited_once()
    await hass.async_block_till_done()
    assert entry.state is not ConfigEntryState.LOADED
    assert hass.data[LOADED_ENTRIES] == set()
    assert "quiet_hours_manager" not in hass.data[integration.DOMAIN]
    assert hass.states.get(identity) is None
    assert registry.async_get(identity).name == "Preserved startup identity"
    saved = await old._store.async_load()
    if offline:
        control = saved["active"]["controls"][media]
        assert control["original_value"] == 0.8 and control["restoration_pending"]
        hass.states.async_set(media, "idle", {"volume_level": 0.2})
    else:
        assert saved["active"] is None
        assert hass.states.get(media).attributes["volume_level"] == 0.8
    for getter in [async_get_quiet_hours, async_get_intercom]:
        with pytest.raises(HomeAssistantError):
            await getter(hass)
    # A later successful enable uses the true original volume again.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SKIP_AUTHENTICATION: True}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    resumed = await async_get_quiet_hours(hass)
    assert resumed.active["controls"][media]["original_value"] == 0.8
    assert hass.states.get(media).attributes["volume_level"] == 0.2
    assert await hass.config_entries.async_unload(entry.entry_id)
