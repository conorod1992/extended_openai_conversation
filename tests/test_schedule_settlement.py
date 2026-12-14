"""Only accepted queue writes may outlive their caller."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolCall,
    DelayedToolManager,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_delayed_tools import _entity, _record


@pytest.mark.parametrize(
    "change", ["disabled", "removed", "wrong_type", "replaced", "unready", "guest"]
)
def test_scheduled_workflow_keeps_the_same_live_grant(hass, change):
    from custom_components.extended_openai_conversation_responses.agent_configuration import (
        AgentRegistration,
    )
    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        _scheduled_access_check,
    )

    agent = _entity(hass)
    agent._agent_registration = AgentRegistration()
    agent.ready_for_scheduled_actions = True
    agent.subentry.data = {}
    agent.subentry.subentry_type = "conversation"
    agent.entry.disabled_by = None
    agent.entry.subentries = {"agent": agent.subentry}
    hass.config_entries.async_get_entry.return_value = agent.entry
    active = False
    reads = []
    agent._guest_mode = SimpleNamespace(is_active=lambda: active)

    def policy():
        reads.append(active)
        return SimpleNamespace(guest_active=active)

    agent._effective_guest_policy = policy
    check = _scheduled_access_check(
        hass, "entry", "agent", agent, executing_tool={"function": {"type": "script"}}
    )
    check()
    check()
    assert reads == [False]
    if change == "disabled":
        agent.entry.disabled_by = "user"
    elif change == "removed":
        agent.entry.subentries.clear()
    elif change == "wrong_type":
        agent.subentry.subentry_type = "ai_task"
    elif change == "replaced":
        hass.config_entries.async_get_entry.return_value = SimpleNamespace(
            **vars(agent.entry)
        )
    elif change == "unready":
        agent.ready_for_scheduled_actions = False
    else:
        active = True
    with pytest.raises(HomeAssistantError, match=r"changed|no longer"):
        check()
    if change == "guest":
        active = False
        # A Script can continue after a refused step, even in a new child task.
        with pytest.raises(HomeAssistantError, match="changed"):
            check()


@pytest.mark.parametrize("when", ["authorization", "save", "confirmation"])
async def test_cancellation_respects_submission_boundary(hass, monkeypatch, when):
    """Interrupt before or after a real Store replacement and read the survivor."""
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    entering, release = asyncio.Event(), asyncio.Event()
    persist = manager._store.async_save
    writes = []

    async def pause():
        entering.set()
        await release.wait()

    async def authorize(_user):
        if when == "authorization":
            await pause()
        return SimpleNamespace(is_active=True)

    async def save(data):
        writes.append(data)
        if when == "save":
            await pause()
        await persist(data)
        if when == "confirmation" and len(writes) == 1:
            await pause()
            raise OSError("Lost acknowledgement after replacement")

    monkeypatch.setattr(manager._store, "async_save", save)
    monkeypatch.setattr(hass.auth, "async_get_user", authorize)
    request = asyncio.create_task(
        manager.async_schedule(
            _entity(hass),
            "test",
            {"delay": {"hours": 1}},
            SimpleNamespace(context=Context(user_id="caller")),
        )
    )
    try:
        await asyncio.wait_for(entering.wait(), timeout=5)
        request.cancel()
        await asyncio.sleep(0)
        request.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    recovered = DelayedToolManager(hass)
    await recovered.async_setup()
    assert recovered._records == manager._records
    if when == "authorization":
        assert writes == [] and not recovered._records
    else:
        (record,) = recovered._records.values()
        assert record.user_id == "caller" and record.status == "pending"
        assert len(writes) == (2 if when == "confirmation" else 1)
        assert all(data == {"calls": [record.as_dict()]} for data in writes)


@pytest.mark.parametrize(
    "status", ["pending", "executing", None, True, 1, [], {}, "retry"]
)
def test_only_durable_queue_states_round_trip(status):
    raw = _record().as_dict() | {"status": status}
    if status in ("pending", "executing"):
        assert DelayedToolCall.from_dict(raw).as_dict() == raw
    else:
        with pytest.raises(ValueError, match="invalid status"):
            DelayedToolCall.from_dict(raw)


@pytest.mark.parametrize(
    "change,outcome",
    [
        ("ok", "claimed"),
        ("clock_back", "retry"),
        ("expired", "finished"),
        ("removed", "finished"),
        ("cleanup_failed", "retry"),
        ("inactive", "finished"),
        ("inactive_cleanup_failed", "retry"),
    ],
)
async def test_claim_outcomes_cannot_confuse_cleanup_with_execution(
    hass, monkeypatch, change, outcome
):
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    record = _record()
    now = dt_util.utcnow()
    if change == "clock_back":
        record = replace(record, due_at=(now + timedelta(minutes=5)).isoformat())
    if change in {"expired", "cleanup_failed"}:
        record = replace(record, expires_at=now.isoformat())
    if change != "removed":
        await manager._async_save_records_transactionally({record.call_id: record})
    hass.auth.async_get_user.return_value = SimpleNamespace(
        is_active=not change.startswith("inactive")
    )
    if change.endswith("cleanup_failed"):
        monkeypatch.setattr(
            manager, "_async_cleanup_locked", AsyncMock(return_value=False)
        )
    result = await manager._async_claim_due(record.call_id)
    assert result == outcome
    if change.endswith("cleanup_failed"):
        assert record.call_id in manager._cleanup
        assert await manager._async_claim_due(record.call_id) == "finished"
    elif result == "claimed":
        assert manager._records[record.call_id].status == "executing"
        assert await manager._async_claim_due(record.call_id) == "finished"
    elif result == "retry":
        assert manager._records == {record.call_id: record}
    else:
        assert not manager._records
