"""Quiet Hours restores survive temporary unavailability and save failures."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours,
    quiet_hours_runtime as runtime,
)
from tests.test_quiet_hours_runtime import _runtime_manager, _stateful_public_manager


def _active(entity_id, kind):
    return {
        "period_started_at": "2026-10-03T22:00:00+00:00",
        "period_ends_at": "2026-10-04T07:00:00+00:00",
        "controls": {
            entity_id: {
                "kind": kind,
                "satellite_entity_id": "assist_satellite.bedroom",
                "original_value": 0.8 if kind == "volume" else True,
                "quiet_value": 0.2 if kind == "volume" else False,
                "application_state": "applied",
            }
        },
        "observed_controls": [entity_id],
    }


@pytest.mark.parametrize(
    ("field", "damaged", "error"),
    [
        ("detached_controls", [], "detached controls"),
        ("detached_controls", {"wrong-identity": {}}, "detached controls"),
        (
            "detached_controls",
            {
                "wrong-identity": {
                    "kind": "volume",
                    "satellite_entity_id": "assist_satellite.bedroom",
                    "original_value": 0.8,
                    "quiet_value": 0.2,
                    "registry_identity": ["media_player", "test", "original-device"],
                }
            },
            "detached control identity",
        ),
        ("detached_observations", [], "detached observations"),
        (
            "detached_observations",
            {"wrong-identity": ["media_player", "test", "original-device"]},
            "detached observation identity",
        ),
    ],
)
def test_damaged_detached_ownership_cannot_be_used_for_restoration(
    hass, field, damaged, error
):
    manager = _stateful_public_manager(hass)
    active = {**_active("media_player.bedroom", "volume"), field: damaged}
    original = deepcopy(active)
    with pytest.raises(ValueError, match=error):
        manager._normalize_active(active)
    assert active == original
    assert manager.active is None
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    ("field", "value", "label"),
    [
        ("attained_context_id", 123, "attained context"),
        ("restoration_context_id", "", "restoration context"),
    ],
)
def test_unusable_saved_context_cannot_establish_device_ownership(hass, field, value, label):
    manager = _stateful_public_manager(hass)
    active = _active("media_player.bedroom", "volume")
    active["controls"]["media_player.bedroom"][field] = value
    with pytest.raises(ValueError, match=label):
        manager._normalize_active(active)
    assert manager.active is None
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("manager_type", ["base", "public"])
@pytest.mark.parametrize("kind", ["volume", "switch"])
async def test_unavailable_control_retains_baseline_until_return(
    hass, manager_type, kind
):
    manager = (
        _stateful_public_manager(hass)
        if manager_type == "public"
        else _runtime_manager(hass)
    )
    entity_id = "media_player.bedroom" if kind == "volume" else "switch.wake_sound"
    state = SimpleNamespace(state="unavailable", attributes={"volume_level": 0.2})
    hass.states.get.side_effect = lambda _: state
    manager._active = _active(entity_id, kind)
    manager._async_set_volume = AsyncMock()
    manager._async_set_switch = AsyncMock()
    await manager._async_restore_locked()
    assert manager.active["controls"][entity_id]["restoration_pending"] is True
    persisted = deepcopy(manager._store.async_save.call_args.args[0]["active"])
    manager._store.async_save.reset_mock()
    await manager._async_retry_pending_restores_locked()
    await manager._async_retry_pending_restores_locked()
    manager._store.async_save.assert_not_awaited()
    manager._active = manager._normalize_active(persisted)
    assert manager.active["controls"][entity_id]["original_value"] == (
        0.8 if kind == "volume" else True
    )
    manager._async_set_volume.assert_not_awaited()
    manager._async_set_switch.assert_not_awaited()
    state.state = "idle" if kind == "volume" else "off"
    await manager._async_restore_locked()
    method = (
        manager._async_set_volume if kind == "volume" else manager._async_set_switch
    )
    method.assert_awaited_once_with(
        entity_id, 0.8 if kind == "volume" else True, context_id=ANY
    )
    assert manager.active["controls"][entity_id]["restoration_awaiting_feedback"]
    state.state = "idle" if kind == "volume" else "on"
    state.attributes["volume_level"] = 0.8
    await manager._async_restore_locked()
    assert manager.active is None
    manager._store.async_save.assert_awaited()


async def test_legacy_pending_restore_persists_grace_and_accepts_late_feedback(
    hass, monkeypatch
):
    manager = _stateful_public_manager(hass)
    entity_id = "media_player.bedroom"
    active = _active(entity_id, "volume")
    active["controls"][entity_id].update(
        restoration_context_id="pending-restore",
        restoration_awaiting_feedback=True,
        restoration_pending=True,
    )
    manager._active = manager._normalize_active(active)
    manager._async_set_volume = AsyncMock()
    now = datetime(2026, 10, 4, 7, tzinfo=UTC)
    monkeypatch.setattr(runtime.dt_util, "utcnow", lambda: now)
    state = SimpleNamespace(
        state="idle",
        attributes={"volume_level": 0.2},
        context=SimpleNamespace(id="previous-quiet", user_id=None),
    )
    hass.states.get.side_effect = lambda _: state

    await manager._async_restore_locked()
    persisted = deepcopy(manager._store.async_save.call_args.args[0]["active"])
    deadline = datetime.fromisoformat(
        persisted["controls"][entity_id]["restoration_feedback_until"]
    )
    assert deadline > now
    assert persisted["controls"][entity_id]["restoration_context_id"] == "pending-restore"
    manager._active = manager._normalize_active(persisted)
    now = deadline - timedelta(milliseconds=1)
    await manager._async_restore_locked()
    assert manager.active["controls"][entity_id]["restoration_feedback_until"] == (
        deadline.isoformat()
    )
    state.attributes["volume_level"] = 0.8
    state.context.id = "pending-restore"
    await manager._async_restore_locked()
    assert manager.active is None
    manager._async_set_volume.assert_not_awaited()


async def test_pending_restore_does_not_reapply_after_user_confirms_same_volume(hass):
    manager = _stateful_public_manager(hass)
    entity_id = "media_player.bedroom"
    manager._active = _active(entity_id, "volume")
    manager._active["controls"][entity_id].update(
        restoration_awaiting_feedback=True,
        restoration_context_id="prior-restoration",
        restore_before_apply=True,
    )
    hass.states.get.side_effect = lambda _: SimpleNamespace(
        state="idle",
        attributes={"volume_level": 0.2},
        context=SimpleNamespace(id="manual-operation", user_id="manual-user"),
    )
    manager._async_set_volume = AsyncMock()
    desired = {
        entity_id: runtime._DesiredControl(
            "volume", 0.1, {"assist_satellite.bedroom"}
        )
    }
    await manager._async_reconcile_controls_locked([], desired)
    assert manager.active["controls"][entity_id]["restoration_pending"] is True
    manager._async_set_volume.assert_not_awaited()
    await manager._async_restore_locked()
    assert manager.active is None
    manager._async_set_volume.assert_not_awaited()


def test_retarget_receipts_keep_only_usable_contexts_across_restart(hass):
    manager = _stateful_public_manager(hass)
    entity_id = "media_player.bedroom"
    active = _active(entity_id, "volume")
    expires = "2026-10-04T07:00:05+00:00"
    active["controls"][entity_id].update(
        retarget_reapply=True,
        retarget_awaiting_feedback=True,
        retarget_feedback_until=expires,
        prior_retarget_receipts={"earlier-command": expires, "": expires, "bad": 42},
    )

    normalized = manager._normalize_active(active)
    control = normalized["controls"][entity_id]
    assert control["prior_retarget_receipts"] == {"earlier-command": expires}
    assert control["retarget_reapply"] is True
    assert control["retarget_awaiting_feedback"] is True
    assert control["retarget_feedback_until"] == expires
    assert manager._normalize_active(normalized) == normalized


@pytest.mark.parametrize("enabled", [True, False])
async def test_quiet_hours_services_translate_only_expected_value_errors(hass, monkeypatch, enabled):
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses.const import DOMAIN

    name = quiet_hours.SERVICE_ENABLE_QUIET_HOURS if enabled else quiet_hours.SERVICE_DISABLE_QUIET_HOURS
    manager = SimpleNamespace(async_set_enabled=AsyncMock())
    hass.services.has_service.return_value = False
    hass.async_run_hass_job = lambda job, call: job.target(call)
    monkeypatch.setattr(quiet_hours, "async_get_quiet_hours", AsyncMock(return_value=manager))
    quiet_hours._register_quiet_hours_actions(hass)
    handler = next(call.args[2] for call in hass.services.async_register.call_args_list if call.args[:2] == (DOMAIN, name))
    call = SimpleNamespace(context=SimpleNamespace(user_id=None))
    await handler(call)
    manager.async_set_enabled.assert_awaited_once_with(enabled)
    manager.async_set_enabled.side_effect = ValueError("retry reconciliation")
    with pytest.raises(HomeAssistantError, match="retry reconciliation"):
        await handler(call)
    original = HomeAssistantError("unavailable")
    manager.async_set_enabled.side_effect = original
    with pytest.raises(HomeAssistantError) as raised:
        await handler(call)
    assert raised.value is original


async def test_failed_configuration_save_leaves_devices_and_active_baseline_untouched(
    hass, monkeypatch,
):
    from tests.test_quiet_hours_runtime import _install_registry

    _install_registry(monkeypatch, "bedroom")
    manager = _stateful_public_manager(hass)
    manager._config = runtime.QuietHoursConfig(enabled=True)
    manager._active = _active("media_player.bedroom", "volume")
    manager._active["controls"]["media_player.bedroom"]["registry_identity"] = [
        "media_player", "esphome", "media_player.bedroom"
    ]
    before = deepcopy(manager.active)
    manager._store.async_load.return_value = {
        "config": manager.config.as_dict(),
        "active": deepcopy(before),
    }
    manager._store.async_save.side_effect = OSError("settings not saved")
    manager._async_set_volume = AsyncMock()
    manager._async_set_switch = AsyncMock()
    manager._reschedule = Mock()
    with pytest.raises(OSError, match="not saved"):
        await manager.async_update_config({"enabled": False})
    assert manager.config.enabled
    assert manager.active == manager._normalize_active(before)
    manager._async_set_volume.assert_not_awaited()
    manager._async_set_switch.assert_not_awaited()
    manager._reschedule.assert_not_called()


@pytest.mark.parametrize("detached", [False, True])
async def test_disabled_schedule_keeps_only_restoration_retry_timer(
    hass, monkeypatch, detached,
):
    manager = _stateful_public_manager(hass)
    manager._publish_state = Mock()
    manager._active = _active("media_player.bedroom", "volume")
    manager._active["controls"]["media_player.bedroom"]["restoration_pending"] = True
    if detached:
        control = manager._active["controls"].pop("media_player.bedroom")
        control["registry_identity"] = ["media_player", "test", "bedroom-speaker"]
        manager._active["detached_controls"] = {
            runtime._detached_control_key(control["registry_identity"]): control
        }
    interval = Mock(return_value=Mock())
    clock = Mock()
    monkeypatch.setattr(runtime, "async_track_time_interval", interval)
    monkeypatch.setattr(runtime, "async_track_time_change", clock)
    manager._reschedule()
    interval.assert_called_once()
    clock.assert_not_called()


async def test_old_period_pending_baseline_survives_next_period(hass, monkeypatch):
    manager = _stateful_public_manager(hass)
    manager._config = runtime.QuietHoursConfig(enabled=True)
    manager._publish_state = Mock()
    manager._active = _active("media_player.bedroom", "volume")
    hass.states.get.side_effect = lambda _: None
    monkeypatch.setattr(quiet_hours, "discover_satellite_capabilities", lambda *_: [])
    await manager.async_reconcile(now=datetime(2026, 10, 4, 23, tzinfo=UTC))
    assert manager.active["period_started_at"].startswith("2026-10-04")
    control = manager.active["controls"]["media_player.bedroom"]
    assert control["original_value"] == 0.8
    assert control["restoration_pending"]


@pytest.mark.parametrize("kind", ["volume", "switch"])
@pytest.mark.parametrize("failed_ack", [False, True])
async def test_initial_application_keeps_baseline_until_delayed_feedback(
    hass, kind, failed_ack
):
    manager = _runtime_manager(hass)
    entity_id = "media_player.bedroom" if kind == "volume" else "switch.wake_sound"
    state = SimpleNamespace(
        state="idle" if kind == "volume" else "on",
        attributes={"volume_level": 0.8},
        context=SimpleNamespace(id="baseline", user_id=None),
    )
    hass.states.get.side_effect = lambda _: state
    manager._active = _active(entity_id, kind)
    controls = manager._active["controls"]
    control = controls[entity_id]
    control.update(
        application_state="prepared",
        baseline_context_id="baseline",
        application_context_id="dispatch",
    )
    error = OSError("missing acknowledgement") if failed_ack else None
    manager._async_set_volume = AsyncMock(side_effect=error if kind == "volume" else None)
    manager._async_set_switch = AsyncMock(side_effect=error if kind == "switch" else None)
    await manager._async_dispatch_initial_control_locked(entity_id, controls, control)
    assert control["application_state"] == "awaiting_feedback"
    await manager._async_restore_locked(period_ended=True)
    assert manager.active["controls"][entity_id]["restoration_pending"]
    persisted = deepcopy(manager._store.async_save.call_args.args[0]["active"])
    manager._active = manager._normalize_active(persisted)

    state.state = "idle" if kind == "volume" else "off"
    state.attributes = {"volume_level": 0.2}
    state.context.id = "delayed"
    manager._async_set_volume.side_effect = None
    manager._async_set_switch.side_effect = None
    await manager._async_restore_locked(period_ended=True)
    method = manager._async_set_volume if kind == "volume" else manager._async_set_switch
    assert method.await_count == 2
    assert method.await_args.args[:2] == (entity_id, 0.8 if kind == "volume" else True)


async def test_recovering_generation_publishes_unavailable_without_revision(hass):
    manager = _runtime_manager(hass)
    manager._invalidate_generation()
    assert manager.snapshot()["recovery_pending"]
    assert "revision" not in manager.snapshot()
    assert "config" not in manager.snapshot()
    assert hass.states.async_set.call_args.args[1] == "unavailable"
