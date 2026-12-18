"""Exercise native storage, agent barriers and Home Assistant's Repairs registry."""

import asyncio
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    conversation_archive as archive,
    knowledge,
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
    if kind == "knowledge":
        return knowledge.HomeAssistantKnowledgeStorage(*identity)._store
    return memory.HomeAssistantMemoryStorage(*identity)._store


async def open_store(hass, owner, kind):
    entry, agent = owner
    get = {
        "archive": archive.async_get_archive,
        "knowledge": knowledge.async_get_knowledge,
        "memory": memory.async_get_memory,
    }[kind]
    return await get(hass, entry.entry_id, agent.subentry_id)


async def write_damage(hass, owner, kind):
    store = native_store(hass, owner, kind)
    field = {"archive": "sessions", "knowledge": "sources", "memory": "memories"}[kind]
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


@pytest.mark.parametrize(
    ("fault", "kind"),
    [
        (fault, kind)
        for fault in ("before_write", "lost_ack", "cancel", "failed_readback")
        for kind in ("archive", "memory")
    ]
    # The other Knowledge cases use a retained source in
    # test_corrupt_subsystem_store_startup_isolation.
    + [("before_write", "knowledge"), ("failed_readback", "knowledge")],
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


async def test_failed_provider_reload_scheduling_reports_committed_restore(
    hass, owner, monkeypatch
):
    """An unloaded entry still has a durable new provider if HA cannot schedule setup."""
    from custom_components.extended_openai_conversation_responses import transfer
    from homeassistant.exceptions import HomeAssistantError

    entry, agent = owner
    before = dict(entry.data)
    connection = {**before, "api_key": "test-provider-replacement"}
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, agent)
    snapshot["provider_connection"] = connection
    document = backup.finalize_backup_snapshot(snapshot)["document"]
    schedule = Mock(side_effect=RuntimeError("PRIVATE-SCHEDULER-DETAIL"))
    monkeypatch.setattr(hass.config_entries, "async_schedule_reload", schedule)
    with pytest.raises(HomeAssistantError) as error:
        await transfer.async_restore_transfer(
            hass,
            entry,
            agent,
            document,
            sections=[transfer.SECTION_CONFIGURATION],
            provider_connection=connection,
            expected_provider_data=before,
        )
    schedule.assert_called_once_with(entry.entry_id)
    assert mutation_failure(error.value).outcome == "committed"
    assert "PRIVATE-SCHEDULER-DETAIL" not in str(error.value)
    assert entry.data == connection
    journal = recovery._journal_store(hass, entry.entry_id, agent.subentry_id)
    assert await journal.async_load() is None
    store = hass.config_entries._store
    fresh = await Store(
        hass, store.version, store.key, minor_version=store.minor_version
    ).async_load()
    persisted = next(
        item for item in fresh["entries"] if item["entry_id"] == entry.entry_id
    )
    assert persisted["data"] == connection


async def test_two_assistants_removing_functions_do_not_wait_on_each_other(
    hass, monkeypatch
):
    """Both saves need an exclusive local write and a peer Rule dependency check."""
    from custom_components.extended_openai_conversation_responses import (
        management_ui as ui,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests_real_ha.test_live_subentry_removal import _entry as multiple_agents

    entry = multiple_agents()
    entry.add_to_hass(hass)
    agents = [
        item
        for item in entry.subentries.values()
        if item.subentry_type == "conversation"
    ]
    initial = [dict(agent.data) for agent in agents]
    admin = await hass.auth.async_create_user("Admin", group_ids=["system-admin"])
    dependencies = ui._async_validate_configuration_dependencies
    readers = asyncio.Barrier(2)
    admitted = set()

    async def overlap(hass, entry, agent, *args, **kwargs):
        gate = get_agent_maintenance_gate(hass, entry.entry_id, agent.subentry_id)
        assert gate.owns_exclusive()
        admitted.add(agent.subentry_id)
        await readers.wait()
        await dependencies(hass, entry, agent, *args, **kwargs)

    async def save(agent):
        return await ui.async_management_command(
            hass,
            admin.id,
            True,
            {
                "entry_id": entry.entry_id,
                "subentry_id": agent.subentry_id,
                "section": "configuration",
                "action": "save",
                "revision": ui.persisted_config_projection(agent).revision,
                "config": {
                    "functions": "[]",
                    "function_groups": [],
                    "shortcut_creation": "off",
                },
            },
        )

    with monkeypatch.context() as barrier:
        barrier.setattr(ui, "_async_validate_configuration_dependencies", overlap)
        results = await asyncio.wait_for(
            asyncio.gather(*(save(agent) for agent in agents), return_exceptions=True),
            5,
        )
    assert admitted == {agent.subentry_id for agent in agents}
    assert any(isinstance(result, HomeAssistantError) for result in results)
    for agent, original, result in zip(agents, initial, results, strict=True):
        get_agent_maintenance_gate(
            hass, entry.entry_id, agent.subentry_id
        ).require_idle()
        if isinstance(result, HomeAssistantError):
            assert "maintenance" in str(result).lower()
            assert agent.data == original
            result = await save(agent)
        assert result["valid"]
        assert result["config"]["functions"] == []


async def test_restart_reclaims_only_orphaned_assistant_repairs(hass, monkeypatch):
    """The last private file can disappear before HA records issue removal."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.extended_openai_conversation_responses import agent_deletion
    from homeassistant.config_entries import ConfigEntryDisabler
    from tests_real_ha.test_live_subentry_removal import _subentry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Disabled provider",
        disabled_by=ConfigEntryDisabler.USER,
        subentries_data=[
            _subentry("conversation", "A"),
            _subentry("conversation", "B"),
        ],
    )
    entry.add_to_hass(hass)
    removed, kept = entry.subentries.values()
    # Construct inside real_store_io so the registry uses the native adapter.
    registry = ir.IssueRegistry(hass)
    monkeypatch.setattr(ir, "async_get", lambda _hass: registry)
    for agent in (removed, kept):
        storage_repairs.set_storage_repair(
            hass, entry.entry_id, agent.subentry_id, "archive", True
        )
    unrelated = (
        f"storage_repair_archive_external_{entry.entry_id}_{removed.subentry_id}"
    )
    ir.async_create_issue(
        hass,
        DOMAIN,
        unrelated,
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="future_check",
    )
    retired = f"retired_model_{entry.entry_id}_{removed.subentry_id}"
    for domain in (DOMAIN, "unrelated_integration"):
        ir.async_create_issue(
            hass,
            domain,
            retired,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="retired_model",
        )
    await registry._store.async_save(registry._data_to_save())
    assert hass.config_entries.async_remove_subentry(entry, removed.subentry_id)
    await hass.async_block_till_done()
    hass.data.pop(agent_deletion.KNOWN_AGENTS, None)
    # Reopen the last saved registry, without EOAI's in-memory retry list.
    fresh = ir.IssueRegistry(hass)
    await fresh.async_load(load_empty=False)
    monkeypatch.setattr(ir, "async_get", lambda _hass: fresh)
    assert fresh.async_get_issue(DOMAIN, unrelated) is not None
    assert issue(hass, (entry, removed), "archive") is not None
    await agent_deletion.async_reconcile_agent_storage(hass)
    assert issue(hass, (entry, removed), "archive") is None
    assert issue(hass, (entry, kept), "archive") is not None
    assert fresh.async_get_issue(DOMAIN, unrelated) is not None
    assert fresh.async_get_issue(DOMAIN, retired) is None
    assert fresh.async_get_issue("unrelated_integration", retired) is not None

    await fresh._store.async_save(fresh._data_to_save())
    reopened = ir.IssueRegistry(hass)
    await reopened.async_load(load_empty=False)
    assert set(reopened.issues) == set(fresh.issues)


async def test_deleted_owner_retains_repair_until_shared_provider_is_settled(hass):
    """Removing a subentry cannot prove its shared restore journal is safe to retire."""
    from custom_components.extended_openai_conversation_responses import agent_deletion
    from custom_components.extended_openai_conversation_responses.provider_credentials import (
        require_provider_restore_complete,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests_real_ha.test_live_subentry_removal import _entry as multiple_agents

    entry = multiple_agents()
    entry.add_to_hass(hass)
    agent = next(iter(entry.subentries.values()))
    key = entry.entry_id, agent.subentry_id
    store = recovery._journal_store(hass, *key)
    await store.async_save({"damaged": True})
    with pytest.raises(backup.BackupError, match="scope"):
        await recovery.async_recover_pending_restore(hass, entry, agent)
    assert issue(hass, (entry, agent), "restore") is not None

    assert hass.config_entries.async_remove_subentry(entry, agent.subentry_id)
    await hass.async_block_till_done()
    await agent_deletion.async_reconcile_with_retry(hass)
    with pytest.raises(HomeAssistantError, match="shared provider connection"):
        require_provider_restore_complete(hass, entry.entry_id)
    assert agent.subentry_id in hass.data[agent_deletion.KNOWN_AGENTS][entry.entry_id]
    assert await store.async_load() == {"damaged": True}
    pending_warning = issue(hass, (entry, agent), "restore")

    # Simulate the operator moving the unreadable journal out of HA storage.
    await store.async_remove()
    await agent_deletion.async_reconcile_with_retry(hass)
    require_provider_restore_complete(hass, entry.entry_id)
    assert get_agent_maintenance_gate(hass, *key).deleted
    assert pending_warning is not None
    assert issue(hass, (entry, agent), "restore") is None
