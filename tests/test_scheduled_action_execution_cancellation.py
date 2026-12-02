"""An interrupted, durably claimed Scheduled Action must never run twice."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import delayed_tools
from homeassistant.core import CoreState
from tests.test_delayed_tools import _coverage_record, _live_entry, _valid_tool


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_cancelled_execution_settles_durable_claim_before_restart(
    hass, monkeypatch, cleanup_fails
):
    hass.state = CoreState.not_running
    manager = delayed_tools.DelayedToolManager(hass)
    record = _coverage_record(user_id=None)
    await manager._store.async_save({"calls": [record.as_dict()]})
    await manager.async_setup()
    hass.config_entries.async_get_entry.return_value = _live_entry()
    monkeypatch.setattr(
        delayed_tools, "configured_function_tools_from_data", lambda _: [_valid_tool()]
    )
    monkeypatch.setattr(delayed_tools, "get_exposed_entities", lambda _: [])
    executing = asyncio.Event()
    parked = asyncio.Event()

    async def execute(*_args):
        executing.set()
        await parked.wait()

    backend = AsyncMock(side_effect=execute)
    agent = SimpleNamespace(_execute_function_tool=backend)
    monkeypatch.setattr(
        delayed_tools.DelayedToolManager, "_resolve_agent", lambda *_: agent
    )
    task = asyncio.create_task(manager._async_execute_due(record.call_id))
    try:
        await asyncio.wait_for(executing.wait(), timeout=5)
        [claimed] = (await manager._store.async_load())["calls"]
        assert claimed["call_id"] == record.call_id
        assert claimed["status"] == "executing"

        if cleanup_fails:

            async def fail_cleanup(_payload):
                raise OSError("queue storage unavailable")

            monkeypatch.setattr(manager._store, "async_save", fail_cleanup)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        parked.set()
        await asyncio.gather(task, return_exceptions=True)

    remaining = (await manager._store.async_load())["calls"]
    assert remaining == ([claimed] if cleanup_fails else [])
    restarted = delayed_tools.DelayedToolManager(hass)
    await restarted.async_setup()
    assert (await restarted._store.async_load())["calls"] == []
    assert await restarted._async_execute_due(record.call_id) is False
    backend.assert_awaited_once()
