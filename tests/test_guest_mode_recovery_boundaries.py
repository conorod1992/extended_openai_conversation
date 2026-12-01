"""Verify Guest Mode preserves policy ownership through timer and Store failures."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import guest_mode as guest
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)


async def test_malformed_guest_store_envelope_requires_repair_and_can_retry(hass):
    manager = guest.GuestModeManager(hass, "provider", "agent")
    timer = Mock()
    manager._cancel_transition = timer
    manager._store = SimpleNamespace(
        async_load=AsyncMock(side_effect=[KeyError("data"), None])
    )

    with pytest.raises(StorageRepairRequired, match="Guest Mode") as raised:
        await manager.async_initialize()
    assert isinstance(raised.value.__cause__, KeyError)
    assert not manager.authoritative_available
    timer.assert_called_once_with()

    await manager.async_initialize()
    assert manager.authoritative_available
    assert manager.schedule is None


async def test_expired_guest_callback_does_not_notify_after_ownership_is_lost(
    hass, monkeypatch
):
    manager = guest.GuestModeManager(hass, "provider", "agent")
    manager._initialized = True
    now = datetime(2026, 6, 1, tzinfo=UTC)
    monkeypatch.setattr(guest.dt_util, "utcnow", lambda: now)
    manager._schedule = manager._schedule_value(
        now + timedelta(minutes=5), None, "test"
    )
    listener = Mock()
    manager._listeners.add(listener)
    track = Mock(return_value=Mock())
    monkeypatch.setattr(guest, "async_track_point_in_utc_time", track)
    manager._reschedule_transition()
    transition = track.call_args.args[1]

    manager._persistence_unavailable = True
    transition(now + timedelta(minutes=5))

    listener.assert_not_called()
    assert manager._transition_token is None
    assert manager._cancel_transition is None
    manager._cancel_transition_timer()


@pytest.mark.parametrize("authoritative_readback", [False, True])
async def test_failed_write_preserves_original_error_when_policy_notification_fails(
    hass, monkeypatch, authoritative_readback
):
    manager = guest.GuestModeManager(hass, "provider", "agent")
    manager._initialized = True
    now = datetime(2026, 6, 1, tzinfo=UTC)
    manager._schedule = original = manager._schedule_value(now, None, "original")
    failure = OSError("write failed")
    readback = (
        {
            "schedule": {
                "active_from": original.active_from,
                "active_until": None,
                "source": original.source,
                "updated_at": original.updated_at,
            }
        }
        if authoritative_readback
        else OSError("readback failed")
    )
    manager._store = SimpleNamespace(
        async_save=AsyncMock(side_effect=failure),
        async_load=AsyncMock(side_effect=[readback]),
    )
    notify = Mock(side_effect=RuntimeError("notification failed"))
    monkeypatch.setattr(manager, "_notify", notify)

    with pytest.raises(OSError) as raised:
        await manager._async_commit_schedule(None)

    assert raised.value is failure
    assert manager.schedule == original
    assert manager.authoritative_available is authoritative_readback
    assert notify.call_count == int(not authoritative_readback)


def test_authored_guest_start_resolves_single_local_time(hass):
    hass.config.time_zone = "Europe/Dublin"
    assert guest._parse_timestamp(
        hass, "2026-06-01T10:30:00", "active_from", authored=True
    ) == datetime(2026, 6, 1, 9, 30, tzinfo=UTC)
