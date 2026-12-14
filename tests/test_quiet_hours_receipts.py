"""Persisted Quiet Hours receipts retain only attributable effects."""

from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    quiet_hours_runtime as runtime,
)


@pytest.mark.parametrize("pending", [[], {"switch.missing": {}}])
def test_normalization_cannot_silently_discard_saved_controls(hass, pending):
    manager = runtime.QuietHoursManager(hass)
    with pytest.raises(ValueError, match="invalid or overlapping saved controls"):
        manager._validate_persisted_active(
            {"pending_controls": pending}, {"pending_controls": {}}
        )


@pytest.mark.parametrize("pending_id", [None, "new"])
def test_switch_retarget_drops_old_attainment_and_keeps_last_known_context(
    hass, pending_id
):
    manager = runtime.QuietHoursManager(hass)
    control = {
        "kind": "switch",
        "quiet_value": True,
        "attained_value": True,
        "pending_quiet_value": False,
        "application_context_id": "previous",
        "pending_retarget_state": "dispatching",
        "retarget_reapply": True,
    }
    if pending_id:
        control["pending_application_context_id"] = pending_id
    manager._commit_pending_quiet("switch.wake", control)
    assert control == {
        "kind": "switch",
        "quiet_value": False,
        "application_context_id": pending_id or "previous",
    }


def test_prior_receipts_never_evict_live_feedback_to_make_room(hass):
    manager = runtime.QuietHoursManager(hass)
    now = runtime.dt_util.utcnow()
    receipts = {
        str(i): (now + timedelta(minutes=1)).isoformat()
        for i in range(runtime._MAX_PRIOR_RETARGET_RECEIPTS)
    }
    control = {"prior_retarget_receipts": dict(receipts)}
    assert not manager._remember_prior_retarget(control, "next")
    assert control["prior_retarget_receipts"] == receipts
    control["prior_retarget_receipts"]["0"] = (now - timedelta(seconds=1)).isoformat()
    assert manager._remember_prior_retarget(control, "next")
    assert set(control["prior_retarget_receipts"]) == (set(receipts) - {"0"}) | {"next"}


@pytest.mark.parametrize("retry", [False, True])
async def test_superseded_initial_dispatch_preserves_any_earlier_uncertainty(
    hass, monkeypatch, retry
):
    manager = runtime.QuietHoursManager(hass)
    control = {
        "kind": "volume",
        "quiet_value": 0.2,
        "application_state": "awaiting_feedback" if retry else "prepared",
    }
    monkeypatch.setattr(manager, "_async_save_control_state_locked", AsyncMock())
    monkeypatch.setattr(
        manager, "_async_revalidate_control_locked", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        manager, "_observe_initial_application", Mock(return_value=False)
    )
    monkeypatch.setattr(
        manager,
        "_async_set_volume",
        AsyncMock(side_effect=runtime._ObsoleteQuietHoursCallback),
    )
    monkeypatch.setattr(manager, "_log_control_failure", Mock())
    with pytest.raises(runtime._ObsoleteQuietHoursCallback):
        await manager._async_dispatch_initial_control_locked(
            "media_player.hall", {"media_player.hall": control}, control
        )
    assert control["application_state"] == (
        "awaiting_feedback" if retry else "prepared"
    )
    manager._log_control_failure.assert_not_called()
