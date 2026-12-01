"""Verify optional global effects follow the lifetime of loaded provider entries."""

from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import extended_openai_conversation_responses as integration
from custom_components.extended_openai_conversation_responses.global_runtime import (
    initialize_global_runtime,
)


@pytest.mark.parametrize("configured_entries", [False, True])
@pytest.mark.parametrize("setup_fails", [False, True])
async def test_quiet_hours_startup_restore_tracks_configured_owner_and_setup_outcome(
    hass, monkeypatch, configured_entries, setup_fails
):
    hass.config_entries.async_entries.return_value = (
        [object()] if configured_entries else []
    )
    restore = AsyncMock()
    catalogue = AsyncMock()
    error = OSError("integration setup failure")
    setup = AsyncMock(side_effect=error if setup_fails else None)
    when_loaded = Mock()
    monkeypatch.setattr(integration, "async_restore_saved_quiet_hours", restore)
    monkeypatch.setattr(integration, "async_setup_model_catalog", catalogue)
    monkeypatch.setattr(integration, "_async_setup_integration", setup)
    monkeypatch.setattr(integration, "async_when_setup", when_loaded)
    if setup_fails:
        with pytest.raises(OSError) as caught:
            await integration.async_setup(hass, {})
        assert caught.value is error
    else:
        assert await integration.async_setup(hass, {})
    assert restore.await_count == int(not configured_entries or setup_fails)
    assert when_loaded.call_count == int(configured_entries and not setup_fails)
    if when_loaded.called:
        callback = when_loaded.call_args.args[2]
        await callback(hass, integration.DOMAIN)
        restore.assert_awaited_once_with(hass)
    catalogue.assert_awaited_once_with(hass)
    setup.assert_awaited_once_with(hass, {})


@pytest.mark.parametrize("existing_owner", [False, True])
async def test_failed_broadcast_activation_retires_only_the_failed_entry(
    hass, monkeypatch, existing_owner
):
    owners = initialize_global_runtime(hass)
    if existing_owner:
        owners.add("existing")
    suspend = AsyncMock()
    error = OSError("registration failed")
    monkeypatch.setattr(integration, "async_get_quiet_hours", AsyncMock())
    monkeypatch.setattr(
        integration, "async_setup_intercom_services", AsyncMock(side_effect=error)
    )
    monkeypatch.setattr(integration, "_async_suspend_global_effects", suspend)
    with pytest.raises(OSError) as caught:
        await integration._async_activate_global_effects(hass, "new")
    assert caught.value is error
    assert owners == ({"existing"} if existing_owner else set())
    assert suspend.await_count == int(not existing_owner)


async def test_quiet_hours_initialization_failure_does_not_disable_broadcast(
    hass, monkeypatch, caplog
):
    monkeypatch.setattr(
        integration,
        "async_get_quiet_hours",
        AsyncMock(side_effect=OSError("store not ready")),
    )
    broadcast = AsyncMock()
    monkeypatch.setattr(integration, "async_setup_intercom_services", broadcast)
    await integration._async_activate_global_effects(hass, "new")
    assert initialize_global_runtime(hass) == {"new"}
    broadcast.assert_awaited_once_with(hass)
    assert "Quiet Hours initialization deferred" in caplog.text
