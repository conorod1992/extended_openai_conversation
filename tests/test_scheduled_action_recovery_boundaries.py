"""Verify ownership changes while Scheduled Actions are starting or recovering."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import delayed_tools
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolManager,
    ScheduledActionOwner,
)
from tests.test_delayed_tools import _record


@pytest.mark.parametrize(
    "loader_error", [KeyError("data"), NotImplementedError("version")]
)
async def test_malformed_native_store_envelope_cannot_arm_a_queue(hass, loader_error):
    manager = DelayedToolManager(hass)
    manager._store.async_load = AsyncMock(side_effect=loader_error)
    manager._store.async_save = AsyncMock()
    await manager.async_setup()
    assert not manager.available
    status = await manager.async_list_scheduled_actions(
        ScheduledActionOwner("entry", "agent", administrator=True)
    )
    assert status == {"status": "unavailable", "health": {"state": "quarantined"}}
    manager._store.async_save.assert_not_awaited()
    assert not manager._tasks


async def test_runtime_readback_preserves_invalid_queue_for_repair(hass):
    manager = DelayedToolManager(hass)
    bad = {**_record().as_dict(), "retry_count": -1}
    manager._store.async_load = AsyncMock(return_value={"calls": [bad]})
    manager._store.async_save = AsyncMock()
    manager._runtime_invalidated = True
    await manager.async_setup()
    assert manager._quarantined and not manager.available
    assert not manager._records
    manager._store.async_save.assert_not_awaited()


async def test_shutdown_while_setup_waits_for_the_queue_lock_prevents_loading(hass):
    manager = DelayedToolManager(hass)
    manager._store.async_load = AsyncMock()
    settling = asyncio.Event()

    async def workers_settled():
        settling.set()

    manager._async_wait_for_invalidated_workers = workers_settled
    async with manager._lock:
        setup = asyncio.create_task(manager.async_setup())
        await asyncio.wait_for(settling.wait(), 5)
        unsubscribe = Mock()
        manager._remove_start = unsubscribe
        manager._handle_stop()
        assert not setup.done()
    await asyncio.wait_for(setup, 5)
    unsubscribe.assert_called_once_with()
    assert manager._remove_start is None
    manager._store.async_load.assert_not_awaited()


def test_started_snapshot_requests_storage_recovery_before_arming_any_waiter(hass):
    manager = DelayedToolManager(hass)
    manager._runtime_invalidated = True
    manager._request_storage_recovery = Mock()
    manager._arm = Mock()
    manager._records = {"retained": _record()}
    manager._handle_started()
    manager._request_storage_recovery.assert_called_once_with()
    manager._arm.assert_not_called()
    assert not manager._started


@pytest.mark.parametrize("disk_state", [None, {}])
async def test_empty_authoritative_readback_drops_speculative_records(hass, disk_state):
    manager = DelayedToolManager(hass)
    record = _record()
    manager._records[record.call_id] = record
    manager._store.async_load = AsyncMock(return_value=disk_state)
    await manager._async_reconcile_failed_save()
    assert manager._records == {}


@pytest.mark.parametrize("result", ["exception", "record_removed", "cleanup_owned"])
async def test_finished_waiter_cannot_rearm_removed_or_cleanup_only_record(
    hass, caplog, result
):
    manager = DelayedToolManager(hass)
    manager._setup_complete = manager._started = True
    record = _record()
    waiter = asyncio.get_running_loop().create_future()
    manager._tasks[record.call_id] = waiter
    manager._arm = Mock()
    if result == "exception":
        waiter.set_exception(OSError("worker failed"))
    else:
        waiter.cancel()
        if result == "cleanup_owned":
            manager._records[record.call_id] = record
            manager._mark_terminal(record, "superseded")
    manager._handle_waiter_done(record.call_id, waiter)
    assert record.call_id not in manager._tasks
    manager._arm.assert_not_called()
    assert ("waiter stopped unexpectedly" in caplog.text) is (result == "exception")


async def test_cleanup_waiter_retries_write_without_dispatch(hass, monkeypatch):
    manager = DelayedToolManager(hass)
    manager._setup_complete = manager._started = True
    record = _record()
    manager._mark_terminal(record, "superseded")
    manager._async_cleanup_locked = AsyncMock(side_effect=[False, True])
    manager._async_execute_due = AsyncMock()
    monkeypatch.setattr(delayed_tools, "_AGENT_RETRY_SECONDS", 0)
    await manager._async_wait_and_execute(record.call_id)
    assert manager._async_cleanup_locked.await_count == 2
    manager._async_execute_due.assert_not_awaited()
    await manager._async_wait_and_execute("removed-before-start")
    manager._async_execute_due.assert_not_awaited()


async def test_stale_retry_or_corrupt_due_claim_never_writes_storage(hass):
    manager = DelayedToolManager(hass)
    record = _record()
    actual = replace(record, due_at="invalid")
    manager._records[record.call_id] = actual
    manager._store.async_save = AsyncMock()
    assert not await manager._async_retry_agent(record)
    with pytest.raises(ValueError, match="invalid due timestamp"):
        await manager._async_claim_due(record.call_id)
    manager._store.async_save.assert_not_awaited()
    assert manager._records[record.call_id] is actual


async def test_cleanup_with_no_authoritative_generation_retains_pending_evidence(hass):
    manager = DelayedToolManager(hass)
    record = _record()
    manager._mark_terminal(record, "unconfirmed")
    manager._store.async_save = AsyncMock()
    assert not await manager._async_cleanup_locked(record.call_id)
    assert manager._cleanup[record.call_id] is record
    manager._store.async_save.assert_not_awaited()


def test_scheduled_summary_omits_target_names_without_exposure_index(hass):
    manager = DelayedToolManager(hass)
    caller = ScheduledActionOwner("entry", "agent", user_id="request-owner")
    admin = ScheduledActionOwner("entry", "agent", administrator=True)
    targets = ["light.living_room"]
    assert manager._visible_summary_entities(targets, caller) == []
    assert manager._visible_summary_entities(targets, admin) == targets


def test_missing_assistant_has_no_retained_dispatch_description(hass):
    manager = DelayedToolManager(hass)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(subentries={})
    assert manager._summary_tools(ScheduledActionOwner("entry", "agent")) == {}


def test_unexpected_executor_error_marks_outcome_indeterminate():
    assert (
        delayed_tools._execution_outcome(None, None, OSError("no receipt"))
        == "indeterminate"
    )
