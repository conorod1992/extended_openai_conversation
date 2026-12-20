"""Concurrency regressions for per-agent backup restore quiescence."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import agent_maintenance
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    AgentMaintenanceGate,
    _async_run_exclusive_operation,
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.backup import BackupError


async def test_deletion_retires_readers_after_owned_cancellation_cleanup() -> None:
    """Deletion cannot purge while a cancelled request still owns native work."""
    gate = AgentMaintenanceGate()
    sibling = AgentMaintenanceGate()
    entered, cancelled, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def reader():
        async with gate.shared():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                # A shielded cleanup child inherits the admitted logical lease.
                async def cleanup():
                    async with gate.shared():
                        await settled.wait()

                await asyncio.shield(cleanup())
                raise

    request = asyncio.create_task(reader())
    await asyncio.wait_for(entered.wait(), 1)
    retirement = asyncio.create_task(gate.async_retire_readers())
    try:
        await asyncio.wait_for(cancelled.wait(), 1)
        assert not retirement.done()
        with pytest.raises(agent_maintenance.HomeAssistantError, match="deleted"):
            async with gate.shared():
                pytest.fail("Deletion admitted a new request")
        async with sibling.shared():
            pass
        settled.set()
        await asyncio.wait_for(retirement, 1)
        assert request.cancelled()
        async with gate.exclusive():
            assert gate._active_readers == 0
            assert not gate._reader_tasks
    finally:
        settled.set()
        await asyncio.gather(request, retirement, return_exceptions=True)


async def test_writer_waits_for_reader_and_blocks_late_reader() -> None:
    """A pending restore drains current work without allowing reader starvation."""
    gate = AgentMaintenanceGate()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    writer_entered = asyncio.Event()
    release_writer = asyncio.Event()
    late_entered = asyncio.Event()

    async def first_reader() -> None:
        async with gate.shared():
            first_entered.set()
            await release_first.wait()

    async def writer() -> None:
        async with gate.exclusive():
            writer_entered.set()
            await release_writer.wait()

    async def late_reader() -> None:
        async with gate.shared():
            late_entered.set()

    first = asyncio.create_task(first_reader())
    await asyncio.wait_for(first_entered.wait(), timeout=1)
    restore = asyncio.create_task(writer())
    await asyncio.sleep(0)
    late = asyncio.create_task(late_reader())
    await asyncio.sleep(0)

    assert not writer_entered.is_set()
    assert not late_entered.is_set()

    release_first.set()
    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    assert not late_entered.is_set()

    release_writer.set()
    await asyncio.wait_for(late_entered.wait(), timeout=1)
    await asyncio.gather(first, restore, late)


async def test_same_task_reader_can_reenter_while_writer_is_waiting() -> None:
    """Nested management work cannot deadlock its own already-active read lease."""
    gate = AgentMaintenanceGate()
    writer_entered = asyncio.Event()

    async with gate.shared():
        writer = asyncio.create_task(_enter_writer(gate, writer_entered), context=Context())
        await asyncio.sleep(0)
        async with gate.shared():
            pass
        assert not writer_entered.is_set()

    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    await writer


async def test_child_task_reader_reenters_parent_lease_while_writer_waits() -> None:
    """HA Script child work inherits the logical reader instead of deadlocking."""
    gate = AgentMaintenanceGate()
    writer_entered = asyncio.Event()
    child_entered = asyncio.Event()

    async with gate.shared():
        writer = asyncio.create_task(_enter_writer(gate, writer_entered), context=Context())
        await asyncio.sleep(0)

        async def child_reader() -> None:
            async with gate.shared():
                child_entered.set()

        child = asyncio.create_task(child_reader())
        await asyncio.wait_for(child_entered.wait(), timeout=1)
        await child
        assert not writer_entered.is_set()

    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    await writer


async def _enter_writer(gate: AgentMaintenanceGate, entered: asyncio.Event) -> None:
    async with gate.exclusive():
        entered.set()


async def test_cancelled_writer_wait_does_not_strand_readers() -> None:
    """Cancelling a restore before exclusivity removes its writer-preference bit."""
    gate = AgentMaintenanceGate()
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    late_entered = asyncio.Event()

    async def first_reader() -> None:
        async with gate.shared():
            first_entered.set()
            await release_first.wait()

    async def late_reader() -> None:
        async with gate.shared():
            late_entered.set()

    first = asyncio.create_task(first_reader())
    await asyncio.wait_for(first_entered.wait(), timeout=1)
    writer = asyncio.create_task(_enter_writer(gate, asyncio.Event()))
    await asyncio.sleep(0)
    late = asyncio.create_task(late_reader())
    await asyncio.sleep(0)
    assert not late_entered.is_set()

    writer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await writer
    # Readers are mutually compatible, so the late reader should no longer be
    # blocked merely because the cancelled writer had once been queued.
    await asyncio.wait_for(late_entered.wait(), timeout=1)

    release_first.set()
    await asyncio.gather(first, late)


async def test_cancelled_restore_finishes_before_reader_sees_state() -> None:
    """Cancellation cannot expose a half-applied multi-category restore."""
    gate = AgentMaintenanceGate()
    first_step_done = asyncio.Event()
    release_restore = asyncio.Event()
    state = ["old-memory", "old-rules"]
    observed: list[tuple[str, str]] = []

    async def restore_operation() -> str:
        state[0] = "new-memory"
        first_step_done.set()
        await release_restore.wait()
        state[1] = "new-rules"
        return "restored"

    async def observer() -> None:
        async with gate.shared():
            observed.append((state[0], state[1]))

    restore = asyncio.create_task(
        _async_run_exclusive_operation(gate, restore_operation)
    )
    await asyncio.wait_for(first_step_done.wait(), timeout=1)
    reader = asyncio.create_task(observer())
    await asyncio.sleep(0)
    assert not reader.done()

    restore.cancel()
    await asyncio.sleep(0)
    assert not restore.done()
    restore.cancel()
    await asyncio.sleep(0)
    assert not restore.done()

    release_restore.set()
    with pytest.raises(asyncio.CancelledError):
        await restore
    await reader

    assert state == ["new-memory", "new-rules"]
    assert observed == [("new-memory", "new-rules")]


async def test_restore_error_wins_over_deferred_cancellation() -> None:
    """A deterministic severe restore failure is not hidden by caller cancellation."""
    gate = AgentMaintenanceGate()
    started = asyncio.Event()
    release = asyncio.Event()

    async def failed_restore() -> None:
        started.set()
        await release.wait()
        raise BackupError(
            "Restore failed and the previous state could not be fully recovered"
        )

    restore = asyncio.create_task(_async_run_exclusive_operation(gate, failed_restore))
    await asyncio.wait_for(started.wait(), timeout=1)
    restore.cancel()
    await asyncio.sleep(0)
    assert not restore.done()
    release.set()

    with pytest.raises(BackupError, match="could not be fully recovered"):
        await restore


async def test_different_agents_do_not_share_maintenance_barrier(hass) -> None:
    """Maintenance for one agent must not serialize an unrelated agent."""
    first = get_agent_maintenance_gate(hass, "entry-1", "agent-1")
    second = get_agent_maintenance_gate(hass, "entry-1", "agent-2")
    second_entered = asyncio.Event()

    async def second_reader() -> None:
        async with second.shared():
            second_entered.set()

    async with first.exclusive():
        reader = asyncio.create_task(second_reader())
        await asyncio.wait_for(second_entered.wait(), timeout=1)
        await reader


@pytest.mark.parametrize("child_task", [False, True])
async def test_mutual_delegation_with_two_pending_backups(hass, monkeypatch, child_task):
    """Both conversations must unwind without either backup bypassing readers."""
    from custom_components.extended_openai_conversation_responses import backup

    entry = SimpleNamespace(entry_id="entry")
    agents = [
        SimpleNamespace(hass=hass, entry=entry, subentry=SimpleNamespace(subentry_id=name))
        for name in ("a", "b")
    ]
    gates = [get_agent_maintenance_gate(hass, "entry", name) for name in ("a", "b")]
    ready = asyncio.Barrier(3)
    delegate = asyncio.Event()
    attempted = asyncio.Barrier(2)

    async def collect(_hass, _entry, subentry):
        gate = get_agent_maintenance_gate(hass, "entry", subentry.subentry_id)
        assert gate.owns_exclusive() and not gate._active_readers
        return {"agent": subentry.subentry_id}

    monkeypatch.setattr(backup, "async_collect_backup_snapshot", collect)
    monkeypatch.setattr(backup, "finalize_backup_snapshot", dict)

    async def request(agent):
        async with agent_maintenance.conversation_request_lease(agent):
            pytest.fail("Delegation bypassed a pending backup")

    async def conversation(index):
        async with agent_maintenance.conversation_request_lease(agents[index]):
            await ready.wait()
            await delegate.wait()
            with pytest.raises(agent_maintenance.HomeAssistantError, match="maintenance"):
                call = request(agents[1 - index])
                await (asyncio.create_task(call) if child_task else call)
            # Keep both readers alive until both attempts have observed contention.
            await attempted.wait()

    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
        for index in range(2):
            group.create_task(conversation(index))
        await ready.wait()
        backups = [
            group.create_task(backup.async_create_backup(hass, entry, agent.subentry))
            for agent in agents
        ]
        while not all(gate._waiting_writers for gate in gates):
            await asyncio.sleep(0)
        delegate.set()

    assert [task.result() for task in backups] == [{"agent": "a"}, {"agent": "b"}]
    for gate in gates:
        assert gate._active_readers == gate._waiting_writers == 0
        assert not gate._writer_active and not gate._reader_tasks
        async with gate.shared():
            assert gate._active_readers == 1


async def test_delegation_checks_live_leases_only():
    """Free peers accept delegation; expired child contexts queue normally."""
    source, target = AgentMaintenanceGate(), AgentMaintenanceGate()
    entered = asyncio.Event()

    async def delegated():
        async with target.shared():
            entered.set()

    async with source.shared():
        await asyncio.create_task(delegated())
        assert entered.is_set()
        entered.clear()
        inherited = copy_context()

    async with target.exclusive(), source.shared():
        with pytest.raises(agent_maintenance.HomeAssistantError, match="maintenance"):
            await asyncio.wait_for(delegated(), 2)
        # A different reader is now active on the same source. The old
        # context owns neither that lease nor any other live reader.
        late = asyncio.create_task(delegated(), context=inherited)
        await asyncio.sleep(0)
        assert not late.done() and not entered.is_set()
    await asyncio.wait_for(late, 2)
    assert entered.is_set()


async def test_service_lease_waits_behind_exclusive_restore() -> None:
    """Direct service manager methods participate in the same reader boundary."""
    gate = AgentMaintenanceGate()
    called = asyncio.Event()

    class Manager:
        async def async_mutate(self) -> str:
            called.set()
            return "done"

    manager = Manager()

    async def service_operation():
        async with gate.shared():
            return await manager.async_mutate()

    async with gate.exclusive():
        mutation = asyncio.create_task(service_operation())
        await asyncio.sleep(0)
        assert not called.is_set()

    assert await mutation == "done"
    assert called.is_set()


class RecordingGate:
    """Small gate stand-in that records shared/exclusive leases."""

    def __init__(self) -> None:
        self.shared_entries = 0
        self.exclusive_entries = 0
        self._writer_active = False

    @asynccontextmanager
    async def shared(self):
        self.shared_entries += 1
        yield

    @asynccontextmanager
    async def exclusive(self):
        self.exclusive_entries += 1
        self._writer_active = True
        try:
            yield
        finally:
            self._writer_active = False


async def test_exclusive_operation_propagates_operation_cancellation_and_releases_gate() -> (
    None
):
    gate = agent_maintenance.AgentMaintenanceGate()

    async def cancelled_operation() -> None:
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await agent_maintenance._async_run_exclusive_operation(
            gate, cancelled_operation
        )

    async with asyncio.timeout(1):
        async with gate.shared():
            pass


def test_gate_registry_reuses_exact_agent_gate(hass) -> None:
    first = agent_maintenance.get_agent_maintenance_gate(hass, "entry", "agent")
    second = agent_maintenance.get_agent_maintenance_gate(hass, "entry", "agent")
    other = agent_maintenance.get_agent_maintenance_gate(hass, "entry", "other")

    assert first is second
    assert other is not first


@pytest.mark.parametrize(
    ("message", "owns_gate"),
    [
        ({"section": "backup", "action": "create"}, True),
        ({"section": "request_rules", "action": "test"}, True),
        ({"section": "diagnostics", "action": "test_agent"}, True),
        ({"section": "request_rules", "action": "list"}, False),
        ({"action": "overview"}, False),
    ],
)
def test_management_operation_gate_ownership_matrix(message, owns_gate) -> None:
    assert agent_maintenance._management_operation_owns_its_gate(message) is owns_gate


async def test_conversation_lease_bypasses_partial_entities_and_gates_real_identity(
    monkeypatch,
) -> None:
    gate = RecordingGate()
    monkeypatch.setattr(
        agent_maintenance, "get_agent_maintenance_gate", lambda *_: gate
    )
    async with agent_maintenance.conversation_request_lease(SimpleNamespace()):
        assert gate.shared_entries == 0
    complete = SimpleNamespace(
        hass=SimpleNamespace(data={}),
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )
    async with agent_maintenance.conversation_request_lease(complete):
        assert gate.shared_entries == 1


async def test_backup_guards_use_exclusive_gate_and_update_management_aliases(
    monkeypatch,
) -> None:
    from custom_components.extended_openai_conversation_responses import (
        backup,
        management_ui,
        restore_recovery,
    )

    gate = RecordingGate()
    events: list[str] = []

    async def original_create(_hass, _entry, _subentry):
        raise AssertionError("guarded create should use collect/finalize path")

    async def collect(_hass, _entry, _subentry):
        events.append("collect")
        return {"snapshot": True}

    def finalize(snapshot):
        events.append("finalize")
        return {"finalized": snapshot}

    async def original_restore(_hass, _entry, _subentry, value):
        events.append("restore")
        return {"restored": value}

    async def finish_reload(_hass, _entry, _subentry):
        assert not gate._writer_active
        events.append("reload")

    monkeypatch.setattr(backup, "async_collect_backup_snapshot", collect)
    monkeypatch.setattr(backup, "finalize_backup_snapshot", finalize)
    monkeypatch.setattr(
        restore_recovery, "async_restore_backup_recoverably", original_restore
    )
    monkeypatch.setattr(backup, "get_agent_maintenance_gate", lambda *_args: gate)
    monkeypatch.setattr(restore_recovery, "async_finish_restore_reload", finish_reload)

    entry = SimpleNamespace(entry_id="entry")
    subentry = SimpleNamespace(subentry_id="agent")

    created = await backup.async_create_backup(object(), entry, subentry)
    restored = await backup.async_restore_backup(object(), entry, subentry, {"x": 1})

    assert created == {"finalized": {"snapshot": True}}
    assert restored == {"restored": {"x": 1}}
    assert events == ["collect", "finalize", "restore", "reload"]
    assert gate.exclusive_entries == 2
    assert management_ui.async_create_backup is backup.async_create_backup
    assert management_ui.async_restore_backup is backup.async_restore_backup


async def test_management_lease_bypasses_owned_paths_and_gates_agent_commands(
    monkeypatch,
):
    gate = RecordingGate()
    monkeypatch.setattr(
        agent_maintenance, "get_agent_maintenance_gate", lambda *_: gate
    )
    for message in (
        {"action": "agents"},
        {"section": "backup", "action": "create"},
        {"section": "request_rules", "action": "test"},
        {"section": "diagnostics", "action": "test_agent"},
        {"section": "overview", "action": "get"},
    ):
        async with agent_maintenance.management_command_lease(object(), message):
            assert gate.shared_entries == 0
    async with agent_maintenance.management_command_lease(
        object(),
        {
            "section": "memories",
            "action": "list",
            "entry_id": "entry",
            "subentry_id": "agent",
        },
    ):
        assert gate.shared_entries == 1


async def test_pending_recovery_rejects_queued_reader_after_writer_releases():
    """A reader queued before failure cannot slip into the mixed generation."""
    from homeassistant.exceptions import HomeAssistantError

    gate = AgentMaintenanceGate()
    entered = asyncio.Event()

    async def reader():
        async with gate.shared():
            entered.set()

    async with gate.exclusive():
        task = asyncio.create_task(reader())
        await asyncio.sleep(0)
        assert not entered.is_set() and not task.done()
        gate.recovery_required = True
    with pytest.raises(HomeAssistantError, match="recovery"):
        await task
    assert not entered.is_set()
    gate.recovery_required = False
    await reader()
    assert entered.is_set()


async def test_recovery_store_access_requires_current_exclusive_owner():
    """A propagated child context loses its recovery privilege at release."""
    from homeassistant.exceptions import HomeAssistantError

    gate = AgentMaintenanceGate()
    release = asyncio.Event()

    async def stale_child():
        await release.wait()
        async with gate.shared(maintenance=True):
            pytest.fail("stale recovery owner bypassed quarantine")

    async with gate.exclusive():
        gate.recovery_required = True
        with gate.recovery_work():
            async with gate.shared(maintenance=True):
                assert gate.owns_exclusive()
            task = asyncio.create_task(stale_child())
        with pytest.raises(HomeAssistantError, match="recovery"):
            gate.require_available()
    release.set()
    with pytest.raises(HomeAssistantError, match="recovery"):
        await task
    assert not gate.owns_exclusive()
    with pytest.raises(RuntimeError, match="exclusive"), gate.recovery_work():
        pytest.fail("unowned recovery was admitted")


async def test_shared_owner_cannot_upgrade_from_a_child_task():
    """Reject inherited reader ownership without stranding later requests."""
    from homeassistant.exceptions import HomeAssistantError

    gate = AgentMaintenanceGate()
    entered = asyncio.Event()

    async def rebuild():
        async with gate.exclusive():
            entered.set()

    async with gate.shared():
        with pytest.raises(HomeAssistantError, match="outside the active conversation"):
            await asyncio.wait_for(asyncio.create_task(rebuild()), timeout=1)
        assert not entered.is_set()
        assert gate._waiting_writers == 0
    await asyncio.wait_for(rebuild(), timeout=1)
    async with asyncio.timeout(1), gate.shared():
        assert entered.is_set()


async def test_cancelled_queued_restore_never_consumes_the_preview_or_reloads():
    gate = AgentMaintenanceGate()
    calls = []

    async def work():
        calls.append("applied")

    async def reload():
        calls.append("reloaded")

    async with gate.shared():
        task = asyncio.create_task(
            _async_run_exclusive_operation(gate, work, after_release=reload),
            context=Context(),
        )
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with gate.shared():
        assert calls == []


@pytest.mark.parametrize("fail_reload", [False, True])
async def test_admitted_restore_settles_reload_outside_lease_despite_cancellation(
    fail_reload,
):
    gate = AgentMaintenanceGate()
    applying, applied = asyncio.Event(), asyncio.Event()
    started, finish = asyncio.Event(), asyncio.Event()
    events = []

    async def work():
        assert gate.owns_exclusive()
        applying.set()
        await applied.wait()
        events.append("committed")

    async def reload():
        assert not gate.owns_exclusive()
        async with gate.shared():
            started.set()
            await finish.wait()
            events.append("reload")
            if fail_reload:
                raise BackupError("reload failed")

    task = asyncio.create_task(
        _async_run_exclusive_operation(gate, work, after_release=reload)
    )
    try:
        await asyncio.wait_for(applying.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        applied.set()
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish.set()
        with pytest.raises(BackupError if fail_reload else asyncio.CancelledError):
            await task
        assert events == ["committed", "reload"]
    finally:
        applied.set()
        finish.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    ("section", "action", "options"),
    [
        (
            "function_repair",
            "configuration_save",
            {"config": {"shortcut_creation": "anyone"}},
        ),
        ("configuration", "save", {"config": {"shortcut_creation": "anyone"}}),
        ("configuration", "import", {}),
        ("tools", "upgrade_timing", {}),
    ],
)
async def test_exclusive_management_operations_cannot_bypass_quarantine(
    hass, section, action, options
):
    gate = get_agent_maintenance_gate(hass, "entry", "agent")
    message = dict(
        entry_id="entry", subentry_id="agent", section=section, action=action, **options
    )
    gate.recovery_required = True
    with pytest.raises(agent_maintenance.AgentRestoreRecoveryRequired):
        async with agent_maintenance.management_command_lease(hass, message):
            pytest.fail("Only a recovery owner can work through quarantine")
    gate.recovery_required = False
    async with agent_maintenance.management_command_lease(hass, message):
        assert gate.owns_exclusive()


async def test_dependency_reader_cannot_queue_behind_a_waiting_peer_writer():
    """A pending writer can itself be waiting for our current reader to drain."""
    gate = AgentMaintenanceGate()
    writer_entered = asyncio.Event()

    async def dependency_check():
        async with gate.shared(wait_for_writer=False):
            return True

    async with gate.shared():
        writer = asyncio.create_task(
            _enter_writer(gate, writer_entered), context=Context()
        )
        try:
            await asyncio.sleep(0)
            assert not writer_entered.is_set()
            peer = asyncio.create_task(dependency_check(), context=Context())
            with pytest.raises(
                agent_maintenance.HomeAssistantError, match="maintenance"
            ):
                await asyncio.wait_for(peer, 2)
            # Work already covered by this reader may finish, as usual.
            assert await asyncio.wait_for(dependency_check(), 2)
        except BaseException:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            raise
    await asyncio.wait_for(writer, 2)
    assert writer_entered.is_set()
    assert await dependency_check()


async def test_busy_peer_exclusive_rejects_live_reader_only():
    source, target = AgentMaintenanceGate(), AgentMaintenanceGate()
    release = asyncio.Event()
    entered = asyncio.Event()

    async def delayed():
        await release.wait()
        await _enter_writer(target, entered)

    async with asyncio.timeout(3), asyncio.TaskGroup() as tasks, target.exclusive():
        async with source.shared():
            with pytest.raises(agent_maintenance.HomeAssistantError, match="busy"):
                await asyncio.create_task(_enter_writer(target, entered))
            assert not target._waiting_writers
            tasks.create_task(delayed())
        release.set()
        while not target._waiting_writers:
            await asyncio.sleep(0)
        assert not entered.is_set()
    assert entered.is_set()
