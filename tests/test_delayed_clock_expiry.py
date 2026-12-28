"""Wall-clock correctness and transactional expiry for durable Function Tools."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import delayed_tools
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    execute_backend,
    execution_completed,
    execution_refused,
    execution_started,
    owns_read_only_execution_receipts,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    ExecutionFailure,
)
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests.test_delayed_tools import _entity, _record, _valid_tool


class Store:
    def __init__(self, calls=()):
        self.payload = {"calls": [call.as_dict() for call in calls]}
        self.fail = None
        self.writes = []

    async def async_load(self):
        return deepcopy(self.payload)

    async def async_save(self, payload):
        self.writes.append(deepcopy(payload))
        if self.fail == "before":
            raise OSError("write failed")
        self.payload = deepcopy(payload)
        if self.fail == "after":
            raise OSError("acknowledgement failed")


def _manager(hass, monkeypatch, record):
    manager = delayed_tools.DelayedToolManager(hass)
    manager._setup_complete = True
    manager._records = {record.call_id: record}
    manager._store = Store([record])
    tool = _valid_tool()
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        disabled_by=None,
        subentries={"agent": SimpleNamespace(subentry_type="conversation", data={})},
    )
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    monkeypatch.setattr(
        delayed_tools, "configured_function_tools_from_data", lambda _: [tool]
    )
    monkeypatch.setattr(delayed_tools, "get_exposed_entities", lambda _: [])
    execute = AsyncMock()
    monkeypatch.setattr(
        manager,
        "_resolve_agent",
        lambda *_: SimpleNamespace(_execute_function_tool=execute),
    )
    return manager, execute


@pytest.mark.parametrize("catch_up", [False, True])
async def test_new_policy_round_trips_and_does_not_change_fingerprint(
    hass, monkeypatch, catch_up
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    tool = _valid_tool()
    fingerprint = delayed_tools.tool_definition_fingerprint(tool)
    tool["delay_catch_up"] = catch_up
    assert delayed_tools.tool_definition_fingerprint(tool) == fingerprint
    first = delayed_tools.DelayedToolManager(hass)
    first._setup_complete = True
    first._store = Store()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.functions.native.NativeFunction.async_authorize_scheduled_services",
        AsyncMock(),
    )
    record = await first.async_schedule(
        _entity(hass),
        "control_light",
        {},
        None,
        function_tool=tool,
        execution_delay={"seconds": 5},
    )
    assert record.expires_at == (
        None if catch_up else (now + timedelta(seconds=905)).isoformat()
    )
    assert first._store.payload["calls"][0]["expires_at"] == record.expires_at
    # Recovery retains the selected semantics rather than applying today's default.
    second = delayed_tools.DelayedToolManager(hass)
    second._store = first._store
    hass.state = CoreState.not_running
    await second.async_setup()
    assert second._records[record.call_id] == record
    now += timedelta(hours=1)
    due_manager, execute = _manager(hass, monkeypatch, second._records[record.call_id])
    assert await due_manager._async_execute_due(record.call_id) is False
    assert execute.await_count == int(catch_up)


@pytest.mark.parametrize("recovered", [False, True])
@pytest.mark.parametrize(
    "offset,executes", [(-0.001, True), (0, False), (0.001, False)]
)
async def test_expiry_boundary_fresh_and_recovered(
    hass, monkeypatch, recovered, offset, executes
):
    now = dt_util.utcnow()
    expiry = now - timedelta(seconds=offset)
    record = replace(
        _record(),
        due_at=(now - timedelta(seconds=900)).isoformat(),
        expires_at=expiry.isoformat(),
    )
    manager, execute = _manager(hass, monkeypatch, record)
    if recovered:
        manager._records.clear()
        manager._setup_complete = False
        hass.state = CoreState.not_running
        await manager.async_setup()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    assert await manager._async_execute_due(record.call_id) is False
    assert execute.await_count == int(executes)
    assert manager._store.payload == {"calls": []}
    statuses = [
        raw["status"] for write in manager._store.writes for raw in write["calls"]
    ]
    assert ("executing" in statuses) is executes


async def test_legacy_jobs_keep_eventual_execution(hass, monkeypatch):
    record = replace(
        _record(), due_at=(dt_util.utcnow() - timedelta(days=7)).isoformat()
    )
    legacy = record.as_dict()
    legacy.pop("expires_at")
    record = delayed_tools.DelayedToolCall.from_dict(legacy)
    manager, execute = _manager(hass, monkeypatch, record)
    assert await manager._async_execute_due(record.call_id) is False
    execute.assert_awaited_once()


@pytest.mark.parametrize("failure", ["before", "after"])
async def test_failed_expiry_removal_never_executes_and_reconciles(
    hass, monkeypatch, failure
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    record = replace(_record(), expires_at=now.isoformat())
    manager, execute = _manager(hass, monkeypatch, record)
    manager._store.fail = failure
    assert await manager._async_execute_due(record.call_id) is True
    execute.assert_not_awaited()
    assert (record.call_id in manager._records) is (failure == "before")
    assert record.call_id in manager._cleanup
    assert len(manager._store.writes) == (1 if failure == "before" else 2)
    # Readback can show removal before it is durable. A later rollback and
    # backward clock correction must never restore execution eligibility.
    manager._store.payload = {"calls": [record.as_dict()]}
    await manager._async_reconcile_failed_save()
    now -= timedelta(milliseconds=500)
    manager._store.fail = None
    assert await manager._async_execute_due(record.call_id) is False
    assert manager._store.payload == {"calls": []}
    assert not manager._cleanup
    execute.assert_not_awaited()


async def test_rejection_remains_terminal_when_originating_user_recovers(hass, monkeypatch):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)
    hass.auth.async_get_user.return_value = None
    manager._store.fail = "before"

    assert await manager._async_execute_due(record.call_id)
    assert manager._store.payload == {"calls": [record.as_dict()]}
    assert await manager._async_claim_due(record.call_id) == "finished"

    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    manager._store.fail = None
    hass.auth.async_get_user.reset_mock()
    assert not await manager._async_execute_due(record.call_id)
    assert manager._store.payload == {"calls": []}
    assert not manager._cleanup
    hass.auth.async_get_user.assert_not_awaited()
    execute.assert_not_awaited()


@pytest.mark.parametrize("failure", ["before", "after"])
async def test_failed_finalization_remains_accounted_for_until_assistant_removal(
    hass, monkeypatch, failure
):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)

    async def perform_effect(*_args):
        manager._store.fail = failure

    execute.side_effect = perform_effect
    assert await manager._async_execute_due(record.call_id)
    assert record.call_id in manager._cleanup
    assert await manager._async_claim_due(record.call_id) == "finished"

    manager._store.fail = None
    await manager.async_remove_agent(record.entry_id, record.subentry_id)
    assert manager._store.payload == {"calls": []}
    assert not manager._cleanup
    assert not manager._records
    execute.assert_awaited_once()


async def test_unexpected_claim_failure_exhausts_only_pre_execution_budget(hass, monkeypatch):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)
    error = AsyncMock(side_effect=TypeError("unsupported storage API"))
    monkeypatch.setattr(manager, "_async_claim_due", error)
    monkeypatch.setattr(delayed_tools, "_AGENT_RETRY_SECONDS", 0)
    manager._started = True
    manager._arm(record.call_id)
    await manager._tasks[record.call_id]

    assert error.await_count == delayed_tools._MAX_UNEXPECTED_DUE_FAILURES
    execute.assert_not_awaited()
    assert manager._store.payload == {"calls": []}
    assert not manager._tasks and not manager._cleanup


async def test_unconfirmed_cleanup_debt_cannot_grow_with_new_admissions(hass, monkeypatch):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)
    monkeypatch.setattr(delayed_tools, "MAX_DELAYED_CALLS", 1)
    hass.auth.async_get_user.return_value = None
    manager._store.fail = "after"
    assert await manager._async_execute_due(record.call_id)
    assert not manager._records and record.call_id in manager._cleanup

    with pytest.raises(HomeAssistantError, match="cleanup could not be confirmed"):
        await manager.async_schedule(
            _entity(hass), "test", {}, None, execution_delay={"seconds": 1}
        )
    assert manager._store.payload == {"calls": []}

    manager._store.fail = None
    new = await manager.async_schedule(
        _entity(hass), "test", {}, None, execution_delay={"seconds": 1}
    )
    assert not manager._cleanup
    assert manager._store.payload == {"calls": [new.as_dict()]}
    execute.assert_not_awaited()


@pytest.mark.parametrize("phase", ["waiting", "claim", "confirmation", "execution", "finalization"])
async def test_stop_settles_workers_without_dispatching_new_effects(hass, monkeypatch, phase):
    record = _record()
    if phase == "waiting":
        record = replace(record, due_at=(dt_util.utcnow() + timedelta(hours=1)).isoformat())
    manager, execute = _manager(hass, monkeypatch, record)
    manager._started = True
    blocked, release = asyncio.Event(), asyncio.Event()
    real_save = manager._store.async_save
    claimed_writes = 0
    effects = []

    async def save(payload):
        nonlocal claimed_writes
        if payload["calls"] and payload["calls"][0]["status"] == "executing":
            claimed_writes += 1
            if phase == "confirmation" and claimed_writes == 1:
                await real_save(payload)
                raise OSError("rename visible before acknowledgement")
            if phase in {"claim", "confirmation"}:
                blocked.set()
                await release.wait()
        if phase == "finalization" and not payload["calls"]:
            blocked.set()
            await release.wait()
        await real_save(payload)

    async def effect(*_args):
        if phase == "execution":
            blocked.set()
            await release.wait()
        effects.append("state changed")

    manager._store.async_save = save
    execute.side_effect = effect
    manager._arm(record.call_id)
    waiter = manager._tasks[record.call_id]
    if phase != "waiting":
        await blocked.wait()
    stopping = asyncio.create_task(manager._async_stop(None))
    await asyncio.sleep(0)
    if phase != "waiting":
        assert not stopping.done()
    release.set()
    await stopping
    assert waiter.done() and not manager._tasks and not manager._started
    assert effects == (["state changed"] if phase in {"execution", "finalization"} else [])
    saved = manager._store.payload["calls"]
    if phase == "waiting":
        assert saved == [record.as_dict()]
    elif phase == "claim":
        assert [item["status"] for item in saved] == ["executing"]
    else:
        assert not saved


async def test_shutdown_window_does_not_cancel_or_wait_indefinitely_for_claimed_work(
    hass, monkeypatch
):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)
    manager._started = True
    active, release = asyncio.Event(), asyncio.Event()

    async def effect(*_args):
        active.set()
        await release.wait()

    execute.side_effect = effect
    monkeypatch.setattr(delayed_tools, "_STOP_SETTLEMENT_SECONDS", 0)
    manager._arm(record.call_id)
    waiter = manager._tasks[record.call_id]
    await active.wait()
    await manager._async_stop(None)
    assert not waiter.done() and not waiter.cancelling()
    assert manager._store.payload["calls"][0]["status"] == "executing"
    release.set()
    await waiter
    assert not manager._store.payload["calls"]


@pytest.mark.parametrize(
    "case,expected",
    [
        ("business-fields", "successful"),
        ("producer-marker", "rejected"),
        ("earlier-producer-marker", "partial"),
        ("refused", "rejected"),
        ("mixed", "partial"),
        ("unknown-dispatch", "indeterminate"),
    ],
)
async def test_detached_outcomes_use_owned_evidence_and_sanitize_errors(
    hass, monkeypatch, caplog, case, expected
):
    record = replace(_record(), arguments={"private": "do-not-log-this-payload"})
    manager, execute = _manager(hass, monkeypatch, record)
    caplog.set_level("INFO", logger=delayed_tools.__name__)
    effects = []

    @owns_read_only_execution_receipts
    async def read_only_failure(*_args):
        return ExecutionFailure({"error": "do-not-log-this-payload"})

    async def execute_action(*_args):
        if case == "earlier-producer-marker":
            await execute_backend(
                SimpleNamespace(execute=read_only_failure), hass, {}, {}, None, []
            )
        if case in {
            "business-fields",
            "mixed",
            "unknown-dispatch",
            "earlier-producer-marker",
        }:
            receipt = execution_started(kind="ha_service")
            effects.append("service applied")
            if case == "unknown-dispatch":
                raise RuntimeError("do-not-log-this-payload")
            execution_completed(receipt)
        if case in {"refused", "mixed"}:
            execution_refused()
        payload = {
            "status": "error",
            "success": False,
            "error": "do-not-log-this-payload",
        }
        if case == "producer-marker":
            payload = ExecutionFailure(payload)
        return SimpleNamespace(tool_result={"result": payload})

    execute.side_effect = execute_action
    assert not await manager._async_execute_due(record.call_id)
    assert effects == (
        ["service applied"]
        if case
        in {"business-fields", "mixed", "unknown-dispatch", "earlier-producer-marker"}
        else []
    )
    assert f"outcome={expected}" in caplog.text
    assert "do-not-log-this-payload" not in caplog.text
    assert not manager._active_executions
    assert manager._store.payload == {"calls": []}


@pytest.mark.parametrize("phase", ["gate", "auth", "storage", "claim_authorization"])
@pytest.mark.parametrize("jump", ["backward", "expire"])
async def test_time_rechecked_after_every_authorization_wait(
    hass, monkeypatch, phase, jump
):
    now = dt_util.utcnow()
    clock = [now]
    record = replace(
        _record(),
        due_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
    )
    manager, execute = _manager(hass, monkeypatch, record)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])

    def adjust():
        clock[0] = now + timedelta(seconds=-60 if jump == "backward" else 900)

    if phase == "gate":

        class Gate:
            @asynccontextmanager
            async def shared(self):
                adjust()
                yield

        monkeypatch.setattr(
            delayed_tools, "get_agent_maintenance_gate", lambda *_: Gate()
        )
    elif phase in {"auth", "claim_authorization"}:

        async def user(_):
            if phase == "auth" or manager._records[record.call_id].status == "executing":
                adjust()
            return SimpleNamespace(is_active=True)

        hass.auth.async_get_user.side_effect = user
    else:
        await manager._lock.acquire()
        task = asyncio.create_task(manager._async_execute_due(record.call_id))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        adjust()
        manager._lock.release()
        assert await task is (jump == "backward")
        execute.assert_not_awaited()
        return
    assert await manager._async_execute_due(record.call_id) is (jump == "backward")
    execute.assert_not_awaited()
    if jump == "expire":
        assert manager._store.payload == {"calls": []}
    else:
        assert manager._store.payload["calls"][0]["status"] == "pending"


async def test_waiter_bounds_sleeps_and_resamples_both_clock_jumps(hass, monkeypatch):
    now = dt_util.utcnow()
    clock = [now]
    record = replace(_record(), due_at=(now + timedelta(hours=1)).isoformat())
    manager, execute = _manager(hass, monkeypatch, record)
    manager._started = True
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 1:
            clock[0] -= timedelta(hours=1)
        elif len(sleeps) == 2:
            clock[0] += timedelta(hours=2)

    monkeypatch.setattr(delayed_tools.asyncio, "sleep", sleep)
    await manager._async_wait_and_execute(record.call_id)
    assert sleeps == [30, 30, 0]
    execute.assert_awaited_once()


async def test_expiry_after_agent_retry_and_failed_claim(hass, monkeypatch):
    now = dt_util.utcnow()
    clock = [now]
    record = replace(_record(), expires_at=(now + timedelta(seconds=1)).isoformat())
    manager, execute = _manager(hass, monkeypatch, record)
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])
    original_resolve = manager._resolve_agent
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: None)
    assert await manager._async_execute_due(record.call_id) is True
    assert manager._records[record.call_id].retry_count == 1
    monkeypatch.setattr(manager, "_resolve_agent", original_resolve)
    manager._store.fail = "before"
    assert await manager._async_execute_due(record.call_id) is True
    clock[0] += timedelta(seconds=1)
    assert await manager._async_execute_due(record.call_id) is True
    execute.assert_not_awaited()
    manager._store.fail = None
    assert await manager._async_execute_due(record.call_id) is False
    execute.assert_not_awaited()


async def test_cancelled_waiter_and_deleted_call_cannot_claim_execution(
    hass, monkeypatch
):
    record = _record()
    manager, execute = _manager(hass, monkeypatch, record)
    await manager._lock.acquire()
    task = asyncio.create_task(manager._async_execute_due(record.call_id))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # Simulate deletion winning the serialized storage generation.
    manager._records.clear()
    manager._store.payload = {"calls": []}
    manager._lock.release()
    assert await task is False
    execute.assert_not_awaited()
    assert not manager._store.writes


@pytest.mark.parametrize("expiry", [False, 4, "invalid", "2000-01-01T00:00:00+00:00"])
def test_invalid_expiry_metadata_is_rejected(expiry):
    raw = _record().as_dict()
    raw["expires_at"] = expiry
    with pytest.raises(ValueError, match="expires_at"):
        delayed_tools.DelayedToolCall.from_dict(raw)


@pytest.mark.usefixtures("hass")
def test_catch_up_configuration_requires_boolean():
    tool = {
        "spec": {"name": "wait"},
        "function": {"type": "template", "value_template": "ready"},
        "delay_catch_up": "true",
    }
    with pytest.raises(AgentConfigError, match="delay_catch_up"):
        validate_function_tools([tool])
    tool["delay_catch_up"] = True
    assert validate_function_tools([tool])[0]["delay_catch_up"] is True


async def test_cancel_during_expiry_write_settles_removal_without_execution(
    hass, monkeypatch
):
    record = replace(_record(), expires_at=dt_util.utcnow().isoformat())
    manager, execute = _manager(hass, monkeypatch, record)
    entered, release = asyncio.Event(), asyncio.Event()
    save = manager._store.async_save

    async def blocking_save(payload):
        entered.set()
        await release.wait()
        await save(payload)

    manager._store.async_save = blocking_save
    task = asyncio.create_task(manager._async_execute_due(record.call_id))
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert manager._store.payload == {"calls": []}
    assert manager._records == {}
    execute.assert_not_awaited()


@pytest.mark.parametrize("metadata", ["absent", "catch_up", "finite"])
def test_loaded_expiry_metadata_retains_its_wire_shape_across_updates(metadata):
    raw = _record().as_dict()
    if metadata == "absent":
        raw.pop("expires_at")
    elif metadata == "finite":
        raw["expires_at"] = (dt_util.utcnow() + timedelta(minutes=15)).isoformat()
    record = delayed_tools.DelayedToolCall.from_dict(raw)
    assert record.as_dict() == raw
    assert replace(record, retry_count=1).as_dict() == {**raw, "retry_count": 1}
    assert "_expiry_metadata_present" not in record.as_dict()
