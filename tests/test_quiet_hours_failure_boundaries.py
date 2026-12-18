"""Quiet Hours owns only its listeners, publications, and dispatched controls."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours,
    quiet_hours_runtime as runtime,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.global_runtime import (
    initialize_global_runtime,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from tests.test_quiet_hours_restoration_regressions import _active
from tests.test_quiet_hours_runtime import _stateful_public_manager


async def test_orphaned_quiet_hours_waits_for_in_progress_provider_setup(
    hass, monkeypatch
):
    initialize_global_runtime(hass)
    hass.config_entries.async_entries.return_value = [
        SimpleNamespace(state=ConfigEntryState.SETUP_IN_PROGRESS)
    ]
    unsubscribe = Mock()
    track = Mock(return_value=unsubscribe)
    monkeypatch.setattr(quiet_hours, "_track_restoration_retry", track)
    restore = AsyncMock(return_value=False)
    factory = Mock(return_value=SimpleNamespace(async_restore_saved_controls=restore))
    factory._unsubscribe_callback.side_effect = (
        runtime.QuietHoursManager._unsubscribe_callback
    )
    monkeypatch.setattr(quiet_hours, "_RuntimeQuietHoursManager", factory)
    await quiet_hours.async_restore_saved_quiet_hours(hass)
    await quiet_hours.async_restore_saved_quiet_hours(hass)
    factory.assert_not_called()
    track.assert_called_once()

    hass.config_entries.async_entries.return_value = []
    _, retry = track.call_args.args
    await retry(None)
    restore.assert_awaited_once()
    unsubscribe.assert_called_once()
    assert quiet_hours._RESTORATION_RETRY not in hass.data


@pytest.mark.parametrize("target_replaced", [False, True])
def test_suspended_quiet_hours_publication_remains_retryable_after_remove_error(
    hass, caplog, target_replaced
):
    published = SimpleNamespace(entity_id="binary_sensor.quiet_hours")
    hass.data[quiet_hours._SUSPENDED_PUBLICATION] = published
    current = (
        SimpleNamespace(entity_id=published.entity_id) if target_replaced else published
    )
    hass.states.get.return_value = current
    hass.states.async_remove.side_effect = OSError("private state error")
    quiet_hours._remove_suspended_publication(hass)
    if target_replaced:
        hass.states.async_remove.assert_not_called()
    else:
        assert hass.data[quiet_hours._SUSPENDED_PUBLICATION] is published
        assert (
            "Unable to remove the suspended Quiet Hours state publication"
            in caplog.text
        )
        hass.states.async_remove.side_effect = None
        quiet_hours._remove_suspended_publication(hass)
        assert hass.states.async_remove.call_count == 2
    assert quiet_hours._SUSPENDED_PUBLICATION not in hass.data


@pytest.mark.parametrize("ha_stopping", [False, True])
async def test_quiet_hours_only_retries_failed_startup_restoration_on_live_shutdown(
    hass, monkeypatch, ha_stopping
):
    manager = _stateful_public_manager(hass)
    manager._startup_restoration_pending = True
    hass.is_stopping = ha_stopping
    settle = AsyncMock()
    retry = AsyncMock()
    monkeypatch.setattr(runtime.QuietHoursManager, "_async_finish_shutdown", settle)
    monkeypatch.setattr(manager, "_async_restore_after_setup_failure", retry)
    await manager._async_finish_shutdown(restore=True)
    settle.assert_awaited_once_with(restore=True)
    assert retry.await_count == int(not ha_stopping)


@pytest.mark.parametrize("publication", ["ours", "replaced", "unremovable"])
async def test_quiet_hours_partial_setup_detaches_only_its_resources(
    hass, monkeypatch, caplog, publication
):
    manager = _stateful_public_manager(hass)
    entity_id = "binary_sensor.extended_openai_quiet_hours"
    owned = SimpleNamespace(entity_id=entity_id)
    current = (
        SimpleNamespace(entity_id=entity_id) if publication == "replaced" else owned
    )
    manager._published_state = owned
    hass.states.get.side_effect = lambda name: current if name == entity_id else None
    if publication == "unremovable":
        hass.states.async_remove.side_effect = OSError("registry unavailable")
    unsubscribe_schedule = Mock()
    unsubscribe_timezone = Mock()
    unsubscribe_registry = Mock()
    cancel_schedule = Mock(side_effect=unsubscribe_schedule)
    detach_timezone = Mock(side_effect=unsubscribe_timezone)
    monkeypatch.setattr(manager, "_cancel_scheduled_callbacks", cancel_schedule)
    monkeypatch.setattr(manager, "_detach_timezone_listener", detach_timezone)
    manager._registry_unsubscribe = unsubscribe_registry
    monkeypatch.setattr(
        manager,
        "_async_setup_and_listen",
        AsyncMock(side_effect=OSError("listener could not be installed")),
    )

    await manager.async_setup()
    assert manager.startup_unavailable
    assert "Saved restoration data is retained" in caplog.text
    assert manager._published_state is None and manager._registry_unsubscribe is None
    unsubscribe_schedule.assert_called_once_with()
    unsubscribe_timezone.assert_called_once_with()
    unsubscribe_registry.assert_called_once_with()
    hass.services.async_call.assert_not_awaited()
    if publication == "replaced":
        hass.states.async_remove.assert_not_called()
    else:
        hass.states.async_remove.assert_called_once_with(entity_id)
    assert ("Unable to remove the Quiet Hours state publication" in caplog.text) == (
        publication == "unremovable"
    )


async def test_orphaned_quiet_hours_recovery_remains_retryable(
    hass, monkeypatch, caplog
):
    loaded = initialize_global_runtime(hass)
    restore = AsyncMock(side_effect=[OSError("reader unavailable"), None])
    factory = Mock(return_value=SimpleNamespace(async_restore_saved_controls=restore))
    monkeypatch.setattr(quiet_hours, "_RuntimeQuietHoursManager", factory)
    await quiet_hours.async_restore_saved_quiet_hours(hass)
    assert "Quiet Hours restoration deferred" in caplog.text
    assert quiet_hours._RUNTIME_KEY not in hass.data.get(DOMAIN, {})
    assert restore.await_count == 1

    await quiet_hours.async_restore_saved_quiet_hours(hass)
    assert restore.await_count == 2
    assert quiet_hours._RUNTIME_KEY not in hass.data.get(DOMAIN, {})
    loaded.add("provider")
    await quiet_hours.async_restore_saved_quiet_hours(hass)
    assert restore.await_count == 2
    hass.services.async_register.assert_not_called()


async def test_quiet_hours_public_access_checks_manager_identity_after_setup(
    hass, monkeypatch
):
    original = _stateful_public_manager(hass)
    replacement = _stateful_public_manager(hass)
    hass.data[DOMAIN] = {quiet_hours._RUNTIME_KEY: original}
    entered, release = asyncio.Event(), asyncio.Event()

    async def setup():
        entered.set()
        await release.wait()

    monkeypatch.setattr(original, "async_setup", setup)
    register = Mock()
    monkeypatch.setattr(quiet_hours, "_register_quiet_hours_actions", register)
    getter = asyncio.create_task(quiet_hours.async_get_quiet_hours(hass))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        hass.data[DOMAIN][quiet_hours._RUNTIME_KEY] = replacement
        release.set()
        with pytest.raises(HomeAssistantError, match="shutting down"):
            await getter
        register.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(getter, return_exceptions=True)


async def test_quiet_hours_failed_action_registration_does_not_replace_manager(
    hass, monkeypatch, caplog
):
    existing = _stateful_public_manager(hass)
    hass.data[DOMAIN] = {quiet_hours._RUNTIME_KEY: existing}
    monkeypatch.setattr(existing, "async_setup", AsyncMock())
    register = Mock(side_effect=[OSError("service registry busy"), None])
    monkeypatch.setattr(quiet_hours, "_register_quiet_hours_actions", register)
    assert await quiet_hours.async_get_quiet_hours(hass) is existing
    assert "Unable to register Quiet Hours actions" in caplog.text
    assert await quiet_hours.async_get_quiet_hours(hass) is existing
    assert register.call_count == 2


@pytest.mark.parametrize(
    "state_after_write", ["unavailable", "manual-volume", "restore-feedback"]
)
async def test_quiet_hours_revalidates_ownership_after_persisting_retarget(
    hass, monkeypatch, state_after_write
):
    manager = _stateful_public_manager(hass)
    entity_id = "media_player.bedroom"
    manager._active = _active(entity_id, "volume")
    control = manager._active["controls"][entity_id]
    control["application_context_id"] = "quiet"
    state = SimpleNamespace(
        state="idle",
        attributes={"volume_level": 0.2},
        context=SimpleNamespace(id="quiet", user_id=None),
    )
    hass.states.get.side_effect = lambda _entity: state
    set_volume = AsyncMock()
    monkeypatch.setattr(manager, "_async_set_volume", set_volume)
    save = manager._async_save_control_state_locked

    async def checkpoint():
        await save()
        if "pending_quiet_value" not in control:
            return
        if state_after_write == "unavailable":
            state.state = "unavailable"
        elif state_after_write == "manual-volume":
            state.attributes["volume_level"] = 0.4
            state.context = SimpleNamespace(id="manual", user_id="user")
        else:
            state.attributes["volume_level"] = 0.8
            state.context.id = "restore"
            control["restoration_context_id"] = "restore"
            control["restoration_awaiting_feedback"] = True

    monkeypatch.setattr(manager, "_async_save_control_state_locked", checkpoint)
    desired = {
        entity_id: runtime._DesiredControl("volume", 0.1, {"assist_satellite.bedroom"})
    }
    await manager._async_reconcile_controls_locked([], desired)
    set_volume.assert_not_awaited()
    if state_after_write == "unavailable":
        assert manager.active["controls"][entity_id]["original_value"] == 0.8
        assert manager.active["controls"][entity_id]["pending_quiet_value"] == 0.1
    else:
        assert not manager.active["controls"]


@pytest.mark.parametrize("receipt_capacity", ["available", "full"])
async def test_new_quiet_period_preserves_receipt_for_late_initial_feedback(
    hass, monkeypatch, receipt_capacity
):
    manager = _stateful_public_manager(hass)
    entity_id, satellite = "media_player.bedroom", "assist_satellite.bedroom"
    manager._active = _active(entity_id, "volume")
    control = manager._active["controls"][entity_id]
    control.update(
        application_state="awaiting_feedback",
        application_context_id="previous-attempt",
        baseline_context_id="baseline",
        initial_dispatch_period="2026-10-02T22:00:00+00:00",
        restoration_pending=True,
        restore_before_apply=True,
    )
    now = datetime(2026, 10, 3, 22, tzinfo=UTC)
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: now)
    if receipt_capacity == "full":
        deadline = (now + timedelta(minutes=1)).isoformat()
        control["prior_retarget_receipts"] = {
            f"owned-{i}": deadline for i in range(runtime._MAX_PRIOR_RETARGET_RECEIPTS)
        }
    state = SimpleNamespace(
        state="idle",
        attributes={"volume_level": 0.8},
        context=SimpleNamespace(id="baseline", user_id=None),
    )
    hass.states.get.side_effect = lambda _entity: state
    set_volume = AsyncMock()
    monkeypatch.setattr(manager, "_async_set_volume", set_volume)
    save = manager._async_save_control_state_locked

    async def checkpoint():
        await save()
        if control["application_context_id"] != "previous-attempt":
            state.attributes["volume_level"] = 0.2
            state.context.id = "previous-attempt"

    monkeypatch.setattr(manager, "_async_save_control_state_locked", checkpoint)
    desired = {entity_id: runtime._DesiredControl("volume", 0.1, {satellite})}
    await manager._async_reconcile_controls_locked([], desired)
    set_volume.assert_not_awaited()
    if receipt_capacity == "full":
        assert control["application_context_id"] == "previous-attempt"
        assert control["quiet_value"] == 0.2
        assert "previous-attempt" not in control["prior_retarget_receipts"]
        assert (
            len(control["prior_retarget_receipts"])
            == runtime._MAX_PRIOR_RETARGET_RECEIPTS
        )
    else:
        assert "previous-attempt" in control["prior_retarget_receipts"]
        assert control["application_context_id"] != "previous-attempt"
        assert control["quiet_value"] == 0.1
        assert control["application_state"] == "applied"
        assert control["attained_context_id"] == "previous-attempt"
        assert control["attained_value"] == 0.2
        assert control["retarget_reapply"] is True
        assert "restore_before_apply" not in control
        assert "restoration_pending" not in control


async def test_late_switch_retarget_feedback_is_owned_during_restoration(
    hass, monkeypatch
):
    manager = _stateful_public_manager(hass)
    entity_id = "switch.wake_sound"
    manager._active = _active(entity_id, "switch")
    control = manager._active["controls"][entity_id]
    control["prior_retarget_receipts"] = {"prior-retarget": "2026-10-04T07:00:05+00:00"}
    state = SimpleNamespace(
        state="on", context=SimpleNamespace(id="prior-retarget", user_id=None)
    )
    hass.states.get.side_effect = lambda _entity: state
    now = datetime(2026, 10, 4, 7, tzinfo=UTC)
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: now)
    set_switch = AsyncMock()
    monkeypatch.setattr(manager, "_async_set_switch", set_switch)

    await manager._async_restore_locked()
    assert manager.active is None
    set_switch.assert_not_awaited()


async def test_timed_out_quiet_service_keeps_dispatch_ownership_until_settled(
    hass, monkeypatch
):
    manager = _stateful_public_manager(hass)
    entity_id = "media_player.bedroom"
    monkeypatch.setattr(runtime, "_CONTROL_SERVICE_TIMEOUT", 0)
    cancelled, release = asyncio.Event(), asyncio.Event()

    async def call(*_args, **_kwargs):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()

    hass.services.async_call.side_effect = call
    try:
        with pytest.raises(TimeoutError, match="Quiet Hours service timed out"):
            await manager._async_set_volume(entity_id, 0.2)
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        key = manager._control_dispatch_key(entity_id, {})
        outstanding = manager._pending_service_calls[key]
        with pytest.raises(
            runtime._ControlDispatchRejected,
            match="earlier Quiet Hours service is still running",
        ):
            await manager._async_set_volume(entity_id, 0.8)
        hass.services.async_call.assert_awaited_once()
        release.set()
        await outstanding
        assert key not in manager._pending_service_calls
    finally:
        release.set()
        await asyncio.gather(
            *manager._pending_service_calls.values(), return_exceptions=True
        )


def test_unexpected_registry_failure_cannot_publish_or_claim_entity_is_enabled(
    hass, monkeypatch
):
    manager = _stateful_public_manager(hass)
    entity_id = manager._registered_state_entity_id
    registry = Mock()
    registry.async_get_entity_id.return_value = entity_id
    monkeypatch.setattr(quiet_hours.er, "async_get", lambda _: registry)
    registry.async_get.side_effect = AttributeError(name="broken_lookup")
    with pytest.raises(AttributeError) as publish:
        manager._publish_state(None)
    assert publish.value.name == "broken_lookup"
    assert hass.states.get(entity_id) is None
    with pytest.raises(AttributeError) as snapshot:
        manager.snapshot()
    assert snapshot.value.name == "broken_lookup"

    registry.async_get.side_effect = None
    registry.async_get.return_value = SimpleNamespace(disabled_by="user")
    manager._publish_state(None)
    assert hass.states.get(entity_id) is None
    assert manager.snapshot()["state_entity_enabled"] is False


def test_failed_retry_registration_is_recoverable(hass, monkeypatch):
    unsubscribe = Mock()
    track = Mock(side_effect=[RuntimeError("scheduler unavailable"), unsubscribe])
    monkeypatch.setattr(quiet_hours, "async_track_time_interval", track)
    quiet_hours._schedule_restoration_retry(hass)
    assert quiet_hours._RESTORATION_RETRY not in hass.data
    quiet_hours._schedule_restoration_retry(hass)
    quiet_hours._schedule_restoration_retry(hass)
    assert track.call_count == 2
    quiet_hours.async_cancel_quiet_hours_restoration_retry(hass)
    unsubscribe.assert_called_once_with()
