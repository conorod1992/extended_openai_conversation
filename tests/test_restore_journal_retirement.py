"""Journal absence cannot release quarantine before directory durability settles."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_deletion,
    backup,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    PROVIDER_RESTORE_OWNERS,
)
from homeassistant.exceptions import HomeAssistantError
from tests.restore_participants import participants
from tests.test_restore_recovery import MemoryJournalStore, _identity, _states


@pytest.mark.parametrize("sync_fails", [False, True])
def test_directory_sync_closes_descriptor_even_on_failure(
    tmp_path, monkeypatch, sync_fails
):
    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=1,
        open=Mock(return_value=81),
        fsync=Mock(side_effect=OSError("sync failed") if sync_fails else None),
        close=Mock(),
    )
    monkeypatch.setattr(restore_recovery, "os", fake_os)
    path = tmp_path / ".storage" / "journal"
    if sync_fails:
        with pytest.raises(OSError, match="sync failed"):
            restore_recovery._sync_journal_directory(str(path))
    else:
        restore_recovery._sync_journal_directory(str(path))
    fake_os.open.assert_called_once_with(path.parent, 1)
    fake_os.fsync.assert_called_once_with(81)
    fake_os.close.assert_called_once_with(81)


def test_new_storage_directory_absence_syncs_config_parent(tmp_path, monkeypatch):
    fake_os = SimpleNamespace(
        name="posix",
        O_RDONLY=0,
        O_DIRECTORY=1,
        open=Mock(side_effect=[FileNotFoundError(), 82]),
        fsync=Mock(),
        close=Mock(),
    )
    monkeypatch.setattr(restore_recovery, "os", fake_os)
    restore_recovery._sync_journal_directory(str(tmp_path / ".storage" / "journal"))
    assert fake_os.open.call_args_list[1].args == (tmp_path, 1)
    fake_os.fsync.assert_called_once_with(82)
    fake_os.close.assert_called_once_with(82)


def test_non_posix_does_not_claim_directory_fsync_support(tmp_path, monkeypatch):
    fake_os = SimpleNamespace(name="nt", open=Mock())
    monkeypatch.setattr(restore_recovery, "os", fake_os)
    restore_recovery._sync_journal_directory(str(tmp_path / "journal"))
    fake_os.open.assert_not_called()


@pytest.mark.parametrize("phase", ["applying", "committed"])
@pytest.mark.parametrize("persistent_failure", [False, True])
async def test_deleted_journal_requires_durable_absence_before_releasing_quarantine(
    hass, monkeypatch, persistent_failure, phase
):
    entry, subentry = _identity()
    target, rollback = _states()
    journal = restore_recovery._new_journal(
        entry.entry_id, subentry.subentry_id, target, rollback
    )
    journal["phase"] = phase
    store = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
    await store.async_save(journal)
    path = Path(store.path)
    apply = AsyncMock()
    monkeypatch.setattr(
        restore_recovery, "_durable_managers", AsyncMock(return_value=participants())
    )
    monkeypatch.setattr(restore_recovery, "_apply_prepared", apply)
    monkeypatch.setattr(restore_recovery, "reset_restored_runtime", Mock())
    monkeypatch.setattr(restore_recovery, "_update_configuration", AsyncMock())
    native_sync = restore_recovery._sync_journal_directory
    failures = 0

    def fail_after_unlink(name):
        nonlocal failures
        if not path.exists() and (persistent_failure or failures == 0):
            failures += 1
            raise OSError("directory sync failed")
        native_sync(name)

    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    with monkeypatch.context() as fault:
        fault.setattr(restore_recovery, "_sync_journal_directory", fail_after_unlink)
        if persistent_failure:
            with pytest.raises(
                backup.BackupError, match="journal absence could not be verified"
            ):
                await restore_recovery.async_recover_pending_restore(
                    hass, entry, subentry
                )
        else:
            assert await restore_recovery.async_recover_pending_restore(
                hass, entry, subentry
            )
        assert not path.exists()
        assert gate.recovery_required is persistent_failure
        if persistent_failure:
            with pytest.raises(HomeAssistantError):
                gate.require_available()
    # A later successful directory sync settles absence. It must not replay an
    # already completed transaction just because the unlink acknowledgement failed.
    assert not await restore_recovery.async_recover_pending_restore(
        hass, entry, subentry
    )
    assert not gate.recovery_required
    assert apply.await_count == 1
    assert (
        apply.await_args.args[1].title
        == (target if phase == "committed" else rollback).title
    )


@pytest.mark.parametrize("failure", ["unlink", "absence", "transient"])
async def test_deleted_provider_owner_releases_barrier_only_after_durable_absence(
    hass, monkeypatch, failure
):
    from custom_components.extended_openai_conversation_responses.provider_credentials import (
        require_provider_restore_complete,
    )

    entry, subentry = _identity()
    entry.subentries.clear()
    target, rollback = _states()
    connections = {"target": {"api_key": "new-key"}, "rollback": {"api_key": "old-key"}}
    entry.data = connections["rollback"]
    journal = restore_recovery._new_journal(
        entry.entry_id,
        subentry.subentry_id,
        target,
        rollback,
        target_provider="openai",
        rollback_provider="openai",
        provider_connections=connections,
    )
    journal["phase"] = "committed"
    store = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
    await store.async_save(journal)
    persist = AsyncMock()
    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", persist)
    native_remove = type(store).async_remove
    native_sync = restore_recovery._sync_journal_directory

    async def fail_unlink(self):
        if self.key == store.key:
            raise OSError("unlink failed")
        await native_remove(self)

    failed = False

    def fail_sync(name):
        nonlocal failed
        if (
            name == store.path
            and not Path(name).exists()
            and (failure == "absence" or not failed)
        ):
            failed = True
            raise OSError("directory sync failed")
        native_sync(name)

    with monkeypatch.context() as fault:
        if failure == "unlink":
            fault.setattr(type(store), "async_remove", fail_unlink)
        else:
            fault.setattr(restore_recovery, "_sync_journal_directory", fail_sync)
        if failure == "transient":
            await restore_recovery.async_recover_pending_provider_restore(hass, entry)
            require_provider_restore_complete(hass, entry.entry_id)
        else:
            with pytest.raises(
                backup.BackupError, match=r"could not be (retired|durably verified)"
            ):
                await restore_recovery.async_recover_pending_provider_restore(
                    hass, entry
                )
            with pytest.raises(HomeAssistantError, match="shared provider connection"):
                require_provider_restore_complete(hass, entry.entry_id)
        assert Path(store.path).exists() is (failure == "unlink")
    await restore_recovery.async_recover_pending_provider_restore(hass, entry)
    require_provider_restore_complete(hass, entry.entry_id)
    assert await store.async_load() is None
    assert persist.await_count == (2 if failure == "unlink" else 1)


async def test_deleted_shared_journal_is_discovered_when_orphan_scan_fails(
    hass, monkeypatch
):
    entry, subentry = _identity()
    entry.subentries.clear()
    entry.data = {}
    store = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
    await store.async_save({"provider_connections": "invalid"})

    retry = Mock()
    monkeypatch.setattr(agent_deletion, "_schedule_cleanup_retry", retry)
    monkeypatch.setattr(
        agent_deletion, "_storage_names", Mock(side_effect=OSError("scan failed"))
    )
    await agent_deletion.async_reconcile_with_retry(hass, entry)
    retry.assert_called_once_with(hass)

    unrelated = SimpleNamespace(entry_id="entry-other", subentries={})
    await restore_recovery.async_recover_pending_provider_restore(hass, unrelated)
    with pytest.raises(backup.BackupError):
        await restore_recovery.async_recover_pending_provider_restore(hass, entry)
    assert hass.data[PROVIDER_RESTORE_OWNERS][entry.entry_id] == subentry.subentry_id
    assert await store.async_load() == {"provider_connections": "invalid"}


async def test_deleted_owner_discovery_ignores_journal_backup_copies(hass):
    entry, subentry = _identity()
    store = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
    backup_copy = Path(f"{store.path}.bak")
    backup_copy.parent.mkdir(parents=True, exist_ok=True)
    backup_copy.write_text("unreadable backup copy", encoding="utf-8")

    await restore_recovery.async_recover_pending_provider_restore(hass, entry)
    assert backup_copy.is_file()


@pytest.mark.parametrize("phase", ["applying", "committed", "unrelated"])
async def test_deleted_assistant_recovers_only_a_known_provider_generation(
    hass, monkeypatch, phase
):
    entry, subentry = _identity()
    entry.subentries.clear()
    target, rollback = _states()
    connections = {
        "target": {"api_provider": "openai", "api_key": "local-new-key"},
        "rollback": {"api_provider": "openai", "api_key": "local-old-key"},
    }
    entry.data = deepcopy(
        {"api_provider": "openai", "api_key": "local-different-key"}
        if phase == "unrelated"
        else connections["target"]
    )
    original = deepcopy(entry.data)
    journal = restore_recovery._new_journal(
        entry.entry_id,
        subentry.subentry_id,
        target,
        rollback,
        target_provider="openai",
        rollback_provider="openai",
        provider_connections=connections,
    )
    if phase == "committed":
        journal["phase"] = phase
    store = MemoryJournalStore(journal)
    hass.data[PROVIDER_RESTORE_OWNERS] = {entry.entry_id: subentry.subentry_id}
    monkeypatch.setattr(restore_recovery, "_journal_store", lambda *_args: store)
    monkeypatch.setattr(
        restore_recovery, "_stored_restore_owners", lambda *_args: set()
    )
    client = object()
    prepare = AsyncMock(return_value=client)
    publish = Mock()
    monkeypatch.setattr(restore_recovery, "_async_prepare_provider_runtime", prepare)
    monkeypatch.setattr(restore_recovery, "_publish_provider_runtime", publish)
    expected = connections["target" if phase == "committed" else "rollback"]

    async def persist(actual_hass, matches, _message):
        assert actual_hass is hass
        assert matches({"entries": [{"entry_id": entry.entry_id, "data": expected}]})
        assert not matches({"entries": [{"entry_id": "other", "data": expected}]})
        assert not matches({"entries": [{"entry_id": entry.entry_id, "data": {}}]})
        publish.assert_not_called()
        assert store.data == journal

    committed = AsyncMock(side_effect=persist)
    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", committed)
    if phase == "unrelated":
        with pytest.raises(
            backup.BackupError, match="cannot establish the provider connection"
        ):
            await restore_recovery.async_recover_pending_provider_restore(hass, entry)
        assert entry.data == original
        assert store.data == journal
        assert (
            hass.data[PROVIDER_RESTORE_OWNERS][entry.entry_id] == subentry.subentry_id
        )
        prepare.assert_not_called()
        committed.assert_not_called()
        publish.assert_not_called()
    else:
        await restore_recovery.async_recover_pending_provider_restore(hass, entry)
        prepare.assert_awaited_once_with(hass, entry, expected)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, data=expected
        )
        committed.assert_awaited_once()
        publish.assert_called_once_with(entry, client)
        assert store.removed == 1 and store.data is None
        assert entry.entry_id not in hass.data[PROVIDER_RESTORE_OWNERS]


async def test_agent_only_restore_failure_does_not_block_provider_or_healthy_sibling(
    hass, monkeypatch, caplog
):
    entry, subentry = _identity()
    sibling = SimpleNamespace(subentry_id="z-healthy")
    entry.subentries[sibling.subentry_id] = sibling
    recovered = []

    async def recover(actual_hass, actual_entry, child):
        assert actual_hass is hass and actual_entry is entry
        recovered.append(child.subentry_id)
        if child is subentry:
            get_agent_maintenance_gate(
                hass, entry.entry_id, child.subentry_id
            ).recovery_required = True
            raise OSError("isolated assistant store unavailable")
        return True

    monkeypatch.setattr(restore_recovery, "async_recover_pending_restore", recover)
    monkeypatch.setattr(
        restore_recovery, "_stored_restore_owners", lambda *_: set(entry.subentries)
    )
    await restore_recovery.async_recover_pending_provider_restore(hass, entry)
    assert recovered == [subentry.subentry_id, sibling.subentry_id]
    assert "Assistant restore recovery is still pending" in caplog.text
    assert get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    ).recovery_required
    assert not get_agent_maintenance_gate(
        hass, entry.entry_id, sibling.subentry_id
    ).recovery_required
    assert not hass.data.get(PROVIDER_RESTORE_OWNERS)
