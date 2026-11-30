"""Additional persistence-state tests for durable delayed Function Tools."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from json import JSONDecodeError
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import delayed_tools
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolManager,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_delayed_tools import _entity, _record


def test_storage_error_cause_distinguishes_io_from_failed_corruption_handling():
    read_error = HomeAssistantError("native read error")
    read_error.__cause__ = OSError("filesystem unavailable")
    assert delayed_tools._is_recoverable_storage_failure(read_error)

    corrupt_error = HomeAssistantError("native JSON error")
    corrupt_error.__cause__ = JSONDecodeError("invalid", "{", 1)
    rename_error = PermissionError("could not move corrupt file")
    rename_error.__context__ = corrupt_error
    assert not delayed_tools._is_recoverable_storage_failure(rename_error)


async def test_initial_store_load_failure_quarantines_until_fresh_manager(hass) -> None:
    """An unreadable queue cannot be silently retried in the same runtime."""
    manager = DelayedToolManager(hass)
    store = SimpleNamespace(
        async_load=AsyncMock(
            side_effect=[OSError("storage unavailable"), {"calls": []}]
        ),
        async_save=AsyncMock(),
    )
    manager._store = store

    await manager.async_setup()
    assert manager._setup_complete is True
    assert manager._quarantined is True
    assert manager._records == {}
    await manager.async_setup()
    store.async_load.assert_awaited_once()
    store.async_save.assert_not_awaited()

    # After an administrator repairs the store and restarts Home Assistant,
    # a new manager may load the now-authoritative queue.
    restarted = DelayedToolManager(hass)
    restarted._store = store
    await restarted.async_setup()
    assert restarted._setup_complete is True
    assert restarted._quarantined is False
    assert restarted._records == {}
    assert store.async_load.await_count == 2


async def test_invalidated_scheduler_quarantines_on_unreadable_setup(hass) -> None:
    """A failed runtime readback permits retry, but not an unsafe setup load."""
    manager = DelayedToolManager(hass)
    pending = _record()
    manager._records[pending.call_id] = pending
    manager._setup_complete = True
    manager._started = True
    manager._invalidate_after_unreadable_store()
    assert not manager._setup_complete and not manager._started
    assert not manager._records and not manager._quarantined

    store = SimpleNamespace(
        async_load=AsyncMock(side_effect=ValueError("malformed storage")),
        async_save=AsyncMock(),
    )
    manager._store = store
    await manager.async_setup()
    assert manager._setup_complete and manager._quarantined
    assert not manager._records and not manager._tasks
    await manager.async_setup()
    store.async_load.assert_awaited_once()
    store.async_save.assert_not_awaited()


async def test_runtime_storage_recovery_confirms_disk_without_resubmitting(hass, monkeypatch):
    manager = DelayedToolManager(hass)
    existing = _record()
    saved = {"calls": [existing.as_dict()]}
    manager._store = SimpleNamespace(
        async_load=AsyncMock(side_effect=[saved, OSError("readback unavailable"), saved]),
        async_save=AsyncMock(side_effect=[OSError("initial write failed"), None]),
    )
    hass.state = CoreState.starting
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)
    monkeypatch.setattr(delayed_tools, "_STORAGE_RECOVERY_DELAYS", (0,))
    await manager.async_setup()
    register = hass.bus.async_listen_once
    assert [call.args[0] for call in register.call_args_list] == [
        EVENT_HOMEASSISTANT_STOP, EVENT_HOMEASSISTANT_STARTED
    ]
    arm.assert_not_called()
    hass.state = CoreState.running
    manager._handle_started(object())
    arm.assert_called_once_with(existing.call_id)

    with pytest.raises(OSError, match="initial write failed"):
        await manager.async_schedule(
            _entity(hass), "test", {}, None, execution_delay={"seconds": 1}
        )
    assert not manager.available
    await manager._recovery_task
    assert manager.available and manager._started
    assert manager._records == {existing.call_id: existing}
    writes = manager._store.async_save.await_args_list
    assert len(writes[0].args[0]["calls"]) == 2
    assert writes[1].args[0] == saved
    assert len(writes) == 2
    assert arm.call_count == 2
    await manager.async_setup()
    assert register.call_count == 2


@pytest.mark.parametrize("fault", ["bad-readback", "malformed", "oversized", "unconfirmed"])
async def test_runtime_storage_recovery_refuses_unverified_generations(
    hass, monkeypatch, fault
):
    manager = DelayedToolManager(hass)
    existing = _record()
    saved = {"calls": [existing.as_dict()]}
    malformed = {"calls": [existing.as_dict(), {"call_id": "invalid"}]}
    oversized = {"calls": [existing.as_dict(), replace(existing, call_id="sibling").as_dict()]}
    monkeypatch.setattr(delayed_tools, "_STORAGE_RECOVERY_DELAYS", (0, 0, 0))
    monkeypatch.setattr(delayed_tools, "MAX_DELAYED_CALLS", 1)
    readback = malformed if fault == "bad-readback" else OSError("readback unavailable")
    candidate = {"malformed": malformed, "oversized": oversized}.get(fault, saved)
    manager._store = SimpleNamespace(
        async_load=AsyncMock(side_effect=[None, readback, candidate, candidate, candidate]),
        async_save=AsyncMock(side_effect=OSError("write failed")),
    )
    hass.state = CoreState.running
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)
    await manager.async_setup()
    with pytest.raises(OSError, match="write failed"):
        await manager.async_schedule(
            _entity(hass), "test", {}, None, execution_delay={"seconds": 1}
        )
    if fault == "bad-readback":
        assert manager._recovery_task is None
    else:
        await manager._recovery_task
    assert not manager.available and not manager._started
    assert not manager._records and not manager._tasks
    assert manager._quarantined is (fault != "unconfirmed")
    assert manager._store.async_load.await_count == {
        "bad-readback": 2, "malformed": 3, "oversized": 3, "unconfirmed": 5
    }[fault]
    assert manager._store.async_save.await_count == (4 if fault == "unconfirmed" else 1)
    arm.assert_not_called()


@pytest.mark.parametrize("before_first_turn", [False, True])
async def test_unexpected_waiter_cancellation_rearms_pending_work_once(
    hass, before_first_turn
):
    record = replace(_record(), due_at=(dt_util.utcnow() + timedelta(hours=1)).isoformat())
    manager = DelayedToolManager(hass)
    manager._records = {record.call_id: record}
    manager._started = manager._setup_complete = True
    manager._arm(record.call_id)
    first = manager._tasks[record.call_id]
    if not before_first_turn:
        await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    replacement = manager._tasks[record.call_id]
    assert replacement is not first
    replacement.cancel()
    with pytest.raises(asyncio.CancelledError):
        await replacement
    assert manager._tasks == {}
    assert manager._records == {record.call_id: record}


@pytest.mark.parametrize("stop", [False, True])
async def test_automatic_recovery_waits_for_claimed_worker_before_using_budget(
    hass, monkeypatch, stop
):
    manager = DelayedToolManager(hass)
    record = _record()
    manager._store = SimpleNamespace(
        async_load=AsyncMock(return_value={"calls": []}),
        async_save=AsyncMock(),
    )
    hass.state = CoreState.running
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)
    monkeypatch.setattr(delayed_tools, "_STORAGE_RECOVERY_DELAYS", (0, 0, 0))
    monkeypatch.setattr(delayed_tools, "_STOP_SETTLEMENT_SECONDS", 0)
    await manager.async_setup()
    manager._records = {record.call_id: replace(record, status="executing")}
    active, release = asyncio.Event(), asyncio.Event()

    async def claimed_worker() -> None:
        active.set()
        await release.wait()

    worker = asyncio.create_task(claimed_worker())
    manager._tasks[record.call_id] = worker
    await active.wait()
    manager._invalidate_after_unreadable_store()
    manager._store.async_load.reset_mock()
    manager._store.async_load.side_effect = [
        OSError("first recovery read unavailable"),
        {"calls": [record.as_dict()]},
    ]
    recovery = manager._recovery_task
    assert recovery is not None
    try:
        # Outlast all three zero-delay retry intervals, then request recovery
        # again while the old generation still owns the effect.
        for _ in range(6):
            await asyncio.sleep(0)
        assert not recovery.done()
        manager._request_storage_recovery()
        assert manager._recovery_task is recovery
        manager._store.async_load.assert_not_awaited()
        assert not worker.cancelling() and not manager.available
        if stop:
            await manager._async_stop(None)
            with pytest.raises(asyncio.CancelledError):
                await recovery
            assert not worker.cancelling() and not worker.done()
            manager._store.async_load.assert_not_awaited()
            manager._store.async_save.assert_not_awaited()
    finally:
        release.set()
        await worker
    if stop:
        assert not manager.available
        arm.assert_not_called()
        return
    await asyncio.wait_for(recovery, timeout=1)
    assert manager._store.async_load.await_count == 2
    manager._store.async_save.assert_awaited_once_with({"calls": []})
    assert manager.available and not manager._records and not manager._cleanup
    arm.assert_not_called()


async def test_failed_cancellation_keeps_due_call_retryable(hass, monkeypatch) -> None:
    """A Store failure cannot orphan a forbidden call without a live retry path."""
    manager = DelayedToolManager(hass)
    record = _record()
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(
        async_save=AsyncMock(side_effect=OSError("storage unavailable")),
        async_load=AsyncMock(return_value={"calls": [record.as_dict()]}),
    )
    hass.config_entries.async_get_entry = MagicMock(
        return_value=SimpleNamespace(
            disabled_by=None,
            subentries={
                "agent": SimpleNamespace(subentry_type="conversation", data={})
            },
        )
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [
            {
                "enabled": False,
                "spec": {"name": "control_light"},
                "function": {"type": "native", "name": "execute_service_single"},
            }
        ],
    )

    assert await manager._async_execute_due(record.call_id) is True
    assert manager._records[record.call_id] == record
