"""Check Quiet Hours startup restoration and teardown ownership."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import quiet_hours


async def test_startup_restore_retry_preserves_original_policy_and_leaves_when_retired(
    hass, monkeypatch
):
    manager = quiet_hours.QuietHoursManager(hass)
    domain_data = hass.data.setdefault(quiet_hours.DOMAIN, {})
    domain_data[quiet_hours._RUNTIME_KEY] = manager
    restored = AsyncMock(side_effect=[OSError("unavailable"), True])
    recovery = SimpleNamespace(
        async_restore_saved_controls=restored,
        startup_unavailable=True,
        _startup_unavailable_reason="Saved controls need a retry",
    )
    monkeypatch.setattr(
        quiet_hours, "_RuntimeQuietHoursManager", Mock(return_value=recovery)
    )
    cancel = Mock()
    manager._startup_restore_unsubscribe = cancel

    await manager._async_retry_startup_restoration(None)
    assert manager._startup_restoration_pending
    cancel.assert_not_called()

    await manager._async_retry_startup_restoration(None)
    assert manager._startup_unavailable_reason == "Saved controls need a retry"
    assert manager._startup_restoration_pending
    cancel.assert_not_called()

    domain_data.pop(quiet_hours._RUNTIME_KEY)
    await manager._async_retry_startup_restoration(None)
    assert restored.await_count == 2
    assert manager._startup_restore_unsubscribe is None
    cancel.assert_called_once_with()


async def test_failed_suspend_does_not_retain_home_assistant_stop_listener(
    hass, monkeypatch
):
    manager = quiet_hours.QuietHoursManager(hass)
    stop_listener = Mock()
    manager._stop_unsubscribe = stop_listener
    suspend = AsyncMock(side_effect=OSError("deferred"))
    monkeypatch.setattr(manager, "async_suspend", suspend)

    await manager._async_home_assistant_stop(None)

    suspend.assert_awaited_once()
    assert manager._stop_unsubscribe is None
    stop_listener.assert_not_called()


async def test_retired_registry_listener_cannot_republish_state(hass, monkeypatch):
    manager = quiet_hours.QuietHoursManager(hass)
    manager._registry_unsubscribe = Mock()
    hass.data[f"{quiet_hours.DOMAIN}.removed"] = True
    publish = Mock()
    monkeypatch.setattr(manager, "_publish_state", publish)

    await manager._async_registry_updated(None)
    publish.assert_not_called()


@pytest.mark.parametrize("registry_state", ["missing", "early", "broken"])
def test_remove_entity_only_tolerates_absence_and_early_registry_loading(
    hass, monkeypatch, registry_state
):
    registry = Mock()
    registry.async_get_entity_id.return_value = None
    if registry_state == "early":
        registry.async_get_entity_id.side_effect = AttributeError(name="entities")
    elif registry_state == "broken":
        registry.async_get_entity_id.side_effect = AttributeError(name="unexpected")
    monkeypatch.setattr(quiet_hours.er, "async_get", Mock(return_value=registry))

    if registry_state == "broken":
        with pytest.raises(AttributeError) as raised:
            quiet_hours.async_remove_quiet_hours_entity(hass)
        assert raised.value.name == "unexpected"
    else:
        quiet_hours.async_remove_quiet_hours_entity(hass)
    registry.async_remove.assert_not_called()
