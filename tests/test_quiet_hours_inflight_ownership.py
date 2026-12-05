"""Verify that Quiet Hours preserves device ownership across partial transitions."""

import asyncio
from copy import deepcopy
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as qh,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests.test_quiet_hours_discovery import (
    MEDIA,
    MID,
    SAT,
    WAKE,
    setup_controls as _setup_controls,
)

setup_controls = _setup_controls


async def test_quiet_hours_cannot_run_startup_restoration_on_live_manager(
    setup_controls,
):
    s = setup_controls
    with pytest.raises(RuntimeError, match="requires a fresh Quiet Hours manager"):
        await s.manager.async_restore_saved_controls()
    assert s.calls == []


def test_saved_identity_already_bound_to_other_selection_reports_rename_conflict(
    setup_controls,
):
    s = setup_controls
    s.manager._selection_identities = {
        MEDIA: ["media_player", "esphome", "original"],
        "media_player.moved": ["media_player", "esphome", MEDIA],
    }
    assert s.manager._selection_issue(MEDIA) == {"status": "rename_conflict"}


@pytest.mark.parametrize("fails", [False, True])
async def test_cancelled_policy_save_waits_for_reconciliation(
    setup_controls, monkeypatch, fails
):
    s = setup_controls
    entered, finish = asyncio.Event(), asyncio.Event()
    error = OSError("follow-up failed")

    async def reconcile():
        entered.set()
        await finish.wait()
        if fails:
            raise error

    monkeypatch.setattr(s.manager, "async_reconcile", reconcile)
    task = asyncio.create_task(
        s.manager.async_update_config({**s.manager.config.as_dict(), "max_volume": 0.1})
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert s.stored["config"]["max_volume"] == 0.1
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError) as caught:
            await asyncio.wait_for(task, 5)
        assert caught.value.__cause__ is (error if fails else None)
        assert s.manager.config.max_volume == 0.1
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)


async def test_invalid_reload_keeps_in_memory_baseline_available_for_retry(
    setup_controls,
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    before = deepcopy(s.manager.active)
    s.manager._store.async_load.side_effect = None
    s.manager._store.async_load.return_value = ["not a persisted generation"]
    with pytest.raises(ValueError, match="configuration storage is invalid"):
        await s.manager._async_reload_generation_locked()
    assert s.manager.active == before


async def test_inflight_control_blocks_duplicate_retarget_and_initial_apply(
    setup_controls,
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    before = deepcopy(s.manager.active["controls"][MEDIA])
    key = s.manager._control_dispatch_key(MEDIA, before)
    running = asyncio.get_running_loop().create_future()
    s.manager._pending_service_calls[key] = running
    try:
        s.manager._config = qh._config_from_data(
            {**s.manager.config.as_dict(), "max_volume": 0.1}
        )
        await s.manager.async_reconcile(now=MID)
        assert s.manager.active["controls"][MEDIA] == before
        assert [call for call in s.calls if call[0] == MEDIA] == [(MEDIA, 0.2)]
    finally:
        s.manager._pending_service_calls.pop(key, None)
        running.cancel()


@pytest.mark.parametrize("receipt", ["prepared", "restore_inflight"])
async def test_user_change_releases_observe_only_control_without_writing_device(
    setup_controls, receipt
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    control = s.manager._active["controls"][MEDIA]
    if receipt == "prepared":
        control["application_state"] = "prepared"
    else:
        control["restoration_awaiting_feedback"] = True
        control["restoration_context_id"] = Context().id
        control["restore_before_apply"] = True
    s.report(MEDIA, 0.6, Context(user_id="fixture-user"))
    await s.manager._async_reconcile_controls_locked([], {}, temporarily_absent={MEDIA})
    assert MEDIA not in s.manager.active["controls"]
    assert [call for call in s.calls if call[0] == MEDIA] == [(MEDIA, 0.2)]
    assert s.states[MEDIA].attributes["volume_level"] == 0.6


async def test_retarget_restores_prepared_intent_when_dispatch_checkpoint_loses_eligibility(
    setup_controls, monkeypatch
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    control = s.manager._active["controls"][MEDIA]
    save = s.manager._async_save_control_state_locked

    async def checkpoint():
        await save()
        if control.get("pending_retarget_state") == "dispatching":
            s.states[MEDIA].state = "unavailable"

    monkeypatch.setattr(s.manager, "_async_save_control_state_locked", checkpoint)
    desired = {MEDIA: qh._DesiredControl("volume", 0.1, {SAT})}
    await s.manager._async_reconcile_controls_locked([], desired)
    assert control["pending_retarget_state"] == "prepared"
    assert s.stored["active"]["controls"][MEDIA]["pending_retarget_state"] == "prepared"
    assert [call for call in s.calls if call[0] == MEDIA] == [(MEDIA, 0.2)]


def test_obsolete_reconciliation_cannot_continue_after_shutdown(setup_controls):
    manager = setup_controls.manager
    manager._reconciling = manager._stopping = True
    with pytest.raises(qh._ObsoleteQuietHoursCallback):
        manager._require_current_callback_schedule()


@pytest.mark.parametrize("stopping", [False, True])
def test_timer_failure_does_not_restore_authority_to_invalid_generation(
    setup_controls, caplog, stopping
):
    manager = setup_controls.manager
    manager._stopping = stopping
    manager._reschedule = Mock(side_effect=OSError("timer unavailable"))
    manager._invalidate_generation()
    assert manager._config_recovery_pending and not manager._initialized
    assert manager._publish_state.call_count == int(not stopping)
    assert "could not publish recovery or schedule a retry" in caplog.text


async def test_restoration_excludes_control_still_owned_by_current_period(
    setup_controls,
):
    s = setup_controls
    await s.manager.async_reconcile(now=MID)
    before = deepcopy(s.manager.active["controls"][MEDIA])
    await s.manager._async_restore_locked(exclude={MEDIA})
    assert s.manager.active["controls"][MEDIA] == before
    assert s.calls[-1] == (WAKE, "turn_on")
    assert all(call != (MEDIA, 0.8) for call in s.calls)


def test_quiet_hours_requires_a_live_reconciliation_timer(setup_controls, monkeypatch):
    manager = setup_controls.manager
    monkeypatch.setattr(
        qh,
        "async_track_time_interval",
        Mock(side_effect=OSError("interval unavailable")),
    )
    monkeypatch.setattr(
        qh,
        "async_track_time_change",
        Mock(side_effect=OSError("time listener unavailable")),
    )
    monkeypatch.setattr(manager, "_schedule_exact_transitions", Mock())
    with pytest.raises(
        HomeAssistantError, match="could not register any reconciliation timers"
    ):
        qh.QuietHoursManager._reschedule(manager)
    assert not manager._unsubscribers
