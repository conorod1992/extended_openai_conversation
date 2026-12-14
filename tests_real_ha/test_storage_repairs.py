"""Exercise native storage, agent barriers and Home Assistant's Repairs registry."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    conversation_archive as archive,
    memory,
    restore_recovery as recovery,
    storage_repairs,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    AgentRestoreRecoveryRequired,
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    mutation_failure,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from tests_real_ha.test_backup_restore_atomicity import _entry
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401

pytestmark = pytest.mark.usefixtures("real_store_io")


@pytest.fixture
def owner(hass):
    entry = _entry()
    entry.add_to_hass(hass)
    return entry, next(iter(entry.subentries.values()))


def issue(hass, owner, kind):
    entry, agent = owner
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"storage_repair_{kind}_{entry.entry_id}_{agent.subentry_id}"
    )


def native_store(hass, owner, kind):
    entry, agent = owner
    identity = (hass, entry.entry_id, agent.subentry_id)
    if kind == "archive":
        return archive.HomeAssistantArchiveStorage(*identity)._metadata
    return memory.HomeAssistantMemoryStorage(*identity)._store


async def open_store(hass, owner, kind):
    entry, agent = owner
    get = archive.async_get_archive if kind == "archive" else memory.async_get_memory
    return await get(hass, entry.entry_id, agent.subentry_id)


async def write_damage(hass, owner, kind):
    store = native_store(hass, owner, kind)
    field = "sessions" if kind == "archive" else "memories"
    await store.async_save(
        {field: [{"broken": True}], **({"partitions": []} if kind == "archive" else {})}
    )
    return Path(store.path)


@pytest.mark.parametrize("kind", ["archive", "memory"])
async def test_repairs_outage_cannot_abort_reads_or_a_durable_replacement(
    hass, owner, kind, monkeypatch, caplog
):
    """Cold management reads work without an active conversation entity."""
    path = await write_damage(hass, owner, kind)
    damaged = await hass.async_add_executor_job(path.read_bytes)
    private = "PRIVATE-NOTIFICATION-DETAIL"
    with monkeypatch.context() as fault:
        fault.setattr(ir, "async_create_issue", Mock(side_effect=RuntimeError(private)))
        manager = await open_store(hass, owner, kind)
        assert manager.needs_storage_repair
        assert issue(hass, owner, kind) is None
        with pytest.raises(StorageRepairRequired):
            await manager.async_backup_data()
    assert await open_store(hass, owner, kind) is manager
    assert issue(hass, owner, kind) is not None
    assert await hass.async_add_executor_job(path.read_bytes) == damaged

    with monkeypatch.context() as fault:
        fault.setattr(ir, "async_delete_issue", Mock(side_effect=RuntimeError(private)))
        if kind == "memory":
            await manager.async_replace_backup([])
        else:
            await manager.async_replace_backup([], [])
        assert manager.initialized and not manager.needs_storage_repair
        assert issue(hass, owner, kind) is not None
    saved = await hass.async_add_executor_job(path.read_bytes)
    assert saved != damaged
    assert await open_store(hass, owner, kind) is manager
    assert issue(hass, owner, kind) is None
    assert await hass.async_add_executor_job(path.read_bytes) == saved
    assert private not in caplog.text


@pytest.mark.parametrize("kind", ["archive", "memory"])
async def test_unreadable_data_requires_repair_until_a_verified_load(hass, owner, kind):
    store = native_store(hass, owner, kind)
    await store.async_save({})
    path = Path(store.path)
    envelope = json.loads(await hass.async_add_executor_job(path.read_bytes))
    envelope["data"] = None
    damaged = json.dumps(envelope).encode()
    await hass.async_add_executor_job(path.write_bytes, damaged)
    with pytest.raises(StorageRepairRequired):
        await open_store(hass, owner, kind)
    assert issue(hass, owner, kind) is not None
    assert await hass.async_add_executor_job(path.read_bytes) == damaged

    await store.async_save(
        {"memories": []}
        if kind == "memory"
        else {"sessions": [], "partitions": [], "active": {}}
    )
    assert not (await open_store(hass, owner, kind)).needs_storage_repair
    assert issue(hass, owner, kind) is None


@pytest.mark.parametrize("kind", ["archive", "memory"])
async def test_emergency_empty_load_is_not_evidence_of_repair(
    hass, owner, kind, monkeypatch
):
    entry, agent = owner
    path = await write_damage(hass, owner, kind)
    damaged = await hass.async_add_executor_job(path.read_bytes)
    storage_repairs.set_storage_repair(
        hass, entry.entry_id, agent.subentry_id, kind, True
    )
    init = Store.__init__

    def emergency_load(self, *args, **kwargs):
        init(self, *args, **kwargs)
        if Path(self.path) == path:
            self.set_load_empty()

    monkeypatch.setattr(Store, "__init__", emergency_load)
    manager = await open_store(hass, owner, kind)
    assert manager.initialized
    assert issue(hass, owner, kind) is not None
    assert await hass.async_add_executor_job(path.read_bytes) == damaged


async def test_failed_registry_updates_preserve_restore_quarantine_and_recovery(
    hass, owner, caplog, monkeypatch
):
    """The journal and gate decide the outcome even if issue creation/deletion fails."""
    entry, agent = owner
    key = (entry.entry_id, agent.subentry_id)
    gate = get_agent_maintenance_gate(hass, *key)
    store = recovery._journal_store(hass, *key)
    await store.async_save({"damaged": True})
    private = "PRIVATE-REPAIR-REGISTRY"
    with monkeypatch.context() as fault:
        fault.setattr(ir, "async_create_issue", Mock(side_effect=RuntimeError(private)))
        with pytest.raises(backup.BackupError, match="scope") as raised:
            await recovery.async_recover_pending_restore(hass, entry, agent)
    assert mutation_failure(raised.value).recovery_pending
    assert gate.recovery_required
    with pytest.raises(AgentRestoreRecoveryRequired):
        await open_store(hass, owner, "memory")
    status = hass.data[recovery.SUBSYSTEM_STATUS_KEY][key]
    assert status["restore_recovery"]["status"] == "recovery_required"
    assert issue(hass, owner, "restore") is None
    with pytest.raises(backup.BackupError):
        await recovery.async_recover_pending_restore(hass, entry, agent)
    assert issue(hass, owner, "restore") is not None

    await store.async_remove()
    with monkeypatch.context() as fault:
        fault.setattr(ir, "async_delete_issue", Mock(side_effect=RuntimeError(private)))
        assert await recovery.async_recover_pending_restore(hass, entry, agent) is False
    assert not gate.recovery_required
    assert "restore_recovery" not in status
    assert (await open_store(hass, owner, "memory")).initialized
    assert await recovery.async_recover_pending_restore(hass, entry, agent) is False
    assert issue(hass, owner, "restore") is None
    assert private not in caplog.text


@pytest.mark.parametrize("kind", ["archive", "memory"])
@pytest.mark.parametrize(
    "fault", ["before_write", "lost_ack", "cancel", "failed_readback"]
)
async def test_repair_issue_follows_verified_generation_through_interruption(
    hass, owner, monkeypatch, kind, fault
):
    """Distinguish a confirmed replacement from a write with unknown effects."""
    path = await write_damage(hass, owner, kind)
    manager = await open_store(hass, owner, kind)
    assert manager.needs_storage_repair and issue(hass, owner, kind) is not None
    original = await hass.async_add_executor_job(path.read_bytes)
    write = Store._async_write_data
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = 0

    async def interrupt(store, *args, **kwargs):
        nonlocal calls
        if Path(store.path) != path:
            return await write(store, *args, **kwargs)
        calls += 1
        if fault == "before_write":
            raise OSError("write failed")
        # Archive persists a replayable intent before completing metadata.
        if kind == "archive" and calls == 1:
            return await write(store, *args, **kwargs)
        if fault == "cancel":
            entered.set()
            await finish.wait()
        await write(store, *args, **kwargs)
        if fault == "failed_readback":

            async def no_readback():
                raise OSError("readback unavailable")

            patch.setattr(store, "async_load", no_readback)
        if fault != "cancel":
            raise OSError("lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_async_write_data", interrupt)
        operation = manager.async_replace_backup(
            *([[], []] if kind == "archive" else [[]])
        )
        if fault == "cancel":
            task = asyncio.create_task(operation)
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                await asyncio.sleep(0)
                assert not task.done()
                assert issue(hass, owner, kind) is not None
                finish.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                finish.set()
                await asyncio.gather(task, return_exceptions=True)
        else:
            with pytest.raises(OSError, match=r"write failed|lost acknowledgement"):
                await operation
    disk = await hass.async_add_executor_job(path.read_bytes)
    assert (disk == original) is (fault == "before_write")
    assert (issue(hass, owner, kind) is not None) is (
        fault in {"before_write", "failed_readback"}
    )
    if fault == "failed_readback":
        assert not manager.initialized
    reloaded = await open_store(hass, owner, kind)
    assert reloaded.initialized
    assert reloaded.needs_storage_repair is (fault == "before_write")
    assert (issue(hass, owner, kind) is not None) is reloaded.needs_storage_repair


@pytest.mark.parametrize("route", ["backup", "transfer", "recoverable"])
async def test_cancellation_after_restore_commit_settles_required_reload(
    hass, owner, monkeypatch, route
):
    """Do not abandon setup-owned metadata between commit and release of the gate."""
    from custom_components.extended_openai_conversation_responses import transfer
    from homeassistant.components import conversation
    from homeassistant.config_entries import ConfigEntryState

    entry, agent = owner
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    original = conversation.async_get_agent(hass, entry.entry_id)
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, agent)
    snapshot["agent"]["title"] = "Restored assistant"
    document = backup.finalize_backup_snapshot(snapshot)["document"]
    committed, finish = asyncio.Event(), asyncio.Event()
    persist = recovery._async_persist_config_entries

    async def pause(*args, **kwargs):
        await persist(*args, **kwargs)
        committed.set()
        await finish.wait()

    monkeypatch.setattr(recovery, "_async_persist_config_entries", pause)
    if route == "backup":
        operation = backup.async_restore_backup(hass, entry, agent, document)
    elif route == "transfer":
        operation = transfer.async_restore_transfer(
            hass, entry, agent, document, sections=[transfer.SECTION_CONFIGURATION]
        )
    else:
        operation = recovery.async_restore_backup_recoverably(
            hass, entry, agent, document
        )
    task = asyncio.create_task(operation)
    try:
        await asyncio.wait_for(committed.wait(), 5)
        assert entry.entry_id in hass.data[recovery.RESTORE_RELOAD_PENDING]
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)
    await hass.async_block_till_done()
    assert entry.entry_id not in hass.data[recovery.RESTORE_RELOAD_PENDING]
    assert entry.state is ConfigEntryState.LOADED
    current = conversation.async_get_agent(hass, entry.entry_id)
    assert current is not None and current is not original
    assert current.subentry.title == "Restored assistant"
    assert not get_agent_maintenance_gate(
        hass, entry.entry_id, agent.subentry_id
    ).recovery_required
    assert issue(hass, owner, "restore") is None


@pytest.mark.parametrize("phase", ["applying", "committed"])
async def test_competing_recovery_calls_publish_one_verified_provider_generation(
    hass, owner, phase, monkeypatch
):
    """Startup and provider setup can discover the same journal concurrently."""
    from copy import deepcopy

    from custom_components.extended_openai_conversation_responses.provider_credentials import (
        ProviderChangeConflict,
        require_provider_restore_complete,
    )

    entry, agent = owner
    key = entry.entry_id, agent.subentry_id
    gate = get_agent_maintenance_gate(hass, *key)
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, agent)
    before = backup.inspect_backup(
        backup.finalize_backup_snapshot(snapshot)["document"], agent.subentry_id
    )
    target = deepcopy(before)
    target.title = "Restored configuration"
    target.config = {**before.config, "prompt": "Imported prompt"}
    connections = {
        "target": {**entry.data, "api_key": "incoming-fixture"},
        "rollback": dict(entry.data),
    }
    journal = recovery._new_journal(
        *key,
        target,
        before,
        target_provider="openai",
        rollback_provider="openai",
        provider_connections=connections,
    )
    journal["phase"] = phase
    store = recovery._journal_store(hass, *key)
    await store.async_save(journal)
    storage_repairs.set_storage_repair(hass, *key, "restore", True)
    applied = []
    entered, finish = asyncio.Event(), asyncio.Event()
    apply = recovery._apply_prepared

    async def pause(managers, selected):
        applied.append(selected.title)
        await apply(managers, selected)
        entered.set()
        await finish.wait()

    monkeypatch.setattr(recovery, "_apply_prepared", pause)
    first = asyncio.create_task(
        recovery.async_recover_pending_restore(hass, entry, agent)
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        first.cancel()
        retry = asyncio.create_task(
            recovery.async_recover_pending_provider_restore(hass, entry)
        )
        try:
            await asyncio.sleep(0)
            assert not retry.done() and not first.done()
            assert gate.recovery_required and issue(hass, owner, "restore") is not None
            with pytest.raises(AgentRestoreRecoveryRequired):
                await open_store(hass, owner, "archive")
            with pytest.raises(ProviderChangeConflict):
                require_provider_restore_complete(hass, entry.entry_id)
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await first
            await retry
        finally:
            finish.set()
            await asyncio.gather(retry, return_exceptions=True)
    finally:
        finish.set()
        await asyncio.gather(first, return_exceptions=True)
    expected = before if phase == "applying" else target
    assert applied == [expected.title]
    assert agent.title == expected.title and agent.data == expected.config
    assert entry.data == connections["rollback" if phase == "applying" else "target"]
    assert not gate.recovery_required and issue(hass, owner, "restore") is None
    require_provider_restore_complete(hass, entry.entry_id)
    assert await store.async_load() is None
    core = hass.config_entries._store
    disk = await Store(
        hass, core.version, core.key, minor_version=core.minor_version
    ).async_load()
    assert recovery.persisted_subentry_matches(
        disk, *key, expected.title, expected.config, provider_data=entry.data
    )


async def test_repairs_cleanup_outage_does_not_skip_other_deleted_assistants(
    hass, monkeypatch, caplog
):
    """Erasing private files remains independent of removing a stale HA issue."""
    from custom_components.extended_openai_conversation_responses import agent_deletion
    from tests_real_ha.test_live_subentry_removal import (
        _entry as multiple_agents,
        _setup_entry,
    )

    entry = multiple_agents()
    await _setup_entry(hass, entry)
    agents = [
        agent
        for agent in entry.subentries.values()
        if agent.subentry_type == "conversation"
    ]
    paths = []
    for agent in agents:
        store = native_store(hass, (entry, agent), "memory")
        await store.async_save({"memories": []})
        paths.append(Path(store.path))
        storage_repairs.set_storage_repair(
            hass, entry.entry_id, agent.subentry_id, "memory", True
        )
    assert len(paths) == 2 and all(path.exists() for path in paths)
    delete = ir.async_delete_issue
    affected = {
        f"storage_repair_memory_{entry.entry_id}_{agent.subentry_id}"
        for agent in agents
    }

    def fail(*args, **kwargs):
        if args[1] == DOMAIN and args[2] in affected:
            raise RuntimeError("PRIVATE-REPAIR-CLEANUP")
        return delete(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(ir, "async_delete_issue", fail)
        await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert all(not path.exists() for path in paths)
        assert all(issue(hass, (entry, agent), "memory") for agent in agents)
        assert hass.data[agent_deletion.KNOWN_AGENTS][entry.entry_id] == {
            agent.subentry_id for agent in agents
        }
        assert agent_deletion._RETRY in hass.data
    await agent_deletion.async_reconcile_with_retry(hass)
    assert all(issue(hass, (entry, agent), "memory") is None for agent in agents)
    assert entry.entry_id not in hass.data[agent_deletion.KNOWN_AGENTS]
    assert "PRIVATE-REPAIR-CLEANUP" not in caplog.text
