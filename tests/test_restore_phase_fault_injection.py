"""Fault-injection coverage for live restore transaction phase boundaries."""

from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    MutationFailure,
    mutation_failure,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    PROVIDER_RESTORE_OWNERS,
    PROVIDER_RESTORE_UNREADABLE,
)
from homeassistant.exceptions import HomeAssistantError
from tests.restore_participants import participants
from tests.test_backup import _document
from tests.test_restore_recovery import FakeHass, MemoryJournalStore, _identity, _states


async def _prepare_live_restore(monkeypatch):
    """Install the common durable-store fakes for a live restore attempt."""
    hass = FakeHass()
    entry, subentry = _identity()
    _target, rollback = _states()
    store = MemoryJournalStore()
    managers = participants()

    monkeypatch.setattr(restore_recovery, "_journal_store", lambda *_args: store)
    monkeypatch.setattr(
        restore_recovery, "_durable_managers", AsyncMock(return_value=managers)
    )
    monkeypatch.setattr(
        backup, "_snapshot_for_restore", AsyncMock(return_value=rollback)
    )
    monkeypatch.setattr(restore_recovery, "_async_persist_config_entries", AsyncMock())
    monkeypatch.setattr(restore_recovery, "reset_restored_runtime", MagicMock())
    return hass, entry, subentry, store, managers, rollback


async def test_apply_failure_rolls_back_before_returning_error(monkeypatch) -> None:
    """A live failure during apply restores the pre-restore state atomically."""
    hass, entry, subentry, store, _managers, rollback = await _prepare_live_restore(
        monkeypatch
    )
    applied: list[str] = []

    async def fail_target_then_restore(_managers, prepared):
        applied.append(prepared.title)
        if len(applied) == 1:
            raise OSError("target category write failed")

    monkeypatch.setattr(restore_recovery, "_apply_prepared", fail_target_then_restore)

    with pytest.raises(backup.BackupError, match="previous agent state was recovered"):
        await restore_recovery.async_restore_backup_recoverably(
            hass, entry, subentry, _document()
        )

    assert applied == ["Jarvis", "Before restore"]
    assert subentry.title == rollback.title
    assert subentry.data == rollback.config
    assert store.data is None
    assert store.removed == 1


async def test_apply_and_immediate_rollback_failure_leave_retryable_journal(
    monkeypatch,
) -> None:
    """If live rollback also fails, the applying journal survives for restart recovery."""
    hass, entry, subentry, store, _managers, _rollback = await _prepare_live_restore(
        monkeypatch
    )
    applied: list[str] = []

    async def fail_live_apply_and_rollback(_managers, prepared):
        applied.append(prepared.title)
        if len(applied) <= 2:
            raise OSError(f"phase write failed: {prepared.title}")

    monkeypatch.setattr(
        restore_recovery, "_apply_prepared", fail_live_apply_and_rollback
    )

    with pytest.raises(backup.BackupError, match="recovery is still pending"):
        await restore_recovery.async_restore_backup_recoverably(
            hass, entry, subentry, _document()
        )

    assert applied == ["Jarvis", "Before restore"]
    assert store.data is not None
    assert store.data["phase"] == restore_recovery._PHASE_APPLYING
    assert store.removed == 0

    assert (
        await restore_recovery.async_recover_pending_restore(hass, entry, subentry)
        is True
    )
    assert applied == ["Jarvis", "Before restore", "Before restore"]
    assert subentry.title == "Before restore"
    assert store.data is None
    assert store.removed == 1


async def test_post_commit_completion_failure_recovers_forward_only(
    monkeypatch,
) -> None:
    """After durable commit, a live completion fault must never roll back target data."""
    hass, entry, subentry, store, _managers, _rollback = await _prepare_live_restore(
        monkeypatch
    )
    applied: list[str] = []

    async def record_apply(_managers, prepared):
        applied.append(prepared.title)

    update_calls = 0

    async def fail_first_configuration_update(
        _hass, actual_entry, actual_subentry, prepared
    ):
        nonlocal update_calls
        update_calls += 1
        if update_calls == 1:
            raise OSError("config persistence interrupted")
        actual_subentry.data = deepcopy(prepared.config)
        actual_subentry.title = prepared.title

    monkeypatch.setattr(restore_recovery, "_apply_prepared", record_apply)
    monkeypatch.setattr(
        restore_recovery, "_update_configuration", fail_first_configuration_update
    )

    with pytest.raises(backup.BackupError, match="completion is pending"):
        await restore_recovery.async_restore_backup_recoverably(
            hass, entry, subentry, _document()
        )

    assert applied == ["Jarvis"]
    assert store.data is not None
    assert store.data["phase"] == restore_recovery._PHASE_COMMITTED
    assert store.removed == 0

    assert (
        await restore_recovery.async_recover_pending_restore(hass, entry, subentry)
        is True
    )
    assert applied == ["Jarvis", "Jarvis"]
    assert subentry.title == "Jarvis"
    assert store.data is None
    assert store.removed == 1


@pytest.mark.parametrize("outcome", ["committed", "rejected"])
async def test_final_journal_read_failure_cannot_return_a_success_receipt(
    monkeypatch, outcome
):
    hass, entry, subentry, store, _managers, _rollback = await _prepare_live_restore(
        monkeypatch
    )
    apply = AsyncMock(
        side_effect=[OSError("apply failed"), None] if outcome == "rejected" else None
    )
    monkeypatch.setattr(restore_recovery, "_apply_prepared", apply)
    native_load = store.async_load
    final_read_failed = False

    async def fail_final_read_once():
        nonlocal final_read_failed
        if store.removed and not final_read_failed:
            final_read_failed = True
            raise restore_recovery._UnreadableRestoreJournal("absence unavailable")
        return await native_load()

    monkeypatch.setattr(store, "async_load", fail_final_read_once)
    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    with pytest.raises(backup.BackupError) as failure:
        await backup.async_restore_backup(hass, entry, subentry, _document())
    assert mutation_failure(failure.value) == MutationFailure(outcome, True)
    assert gate.recovery_required
    assert subentry.title == ("Jarvis" if outcome == "committed" else "Before restore")
    assert hass.data[PROVIDER_RESTORE_UNREADABLE][entry.entry_id] == {
        subentry.subentry_id
    }

    assert not await restore_recovery.async_recover_pending_restore(
        hass, entry, subentry
    )
    assert not gate.recovery_required
    assert entry.entry_id not in hass.data[PROVIDER_RESTORE_UNREADABLE]
    assert apply.await_count == (1 if outcome == "committed" else 2)


@pytest.mark.parametrize("removed", [False, True])
async def test_live_restore_honors_final_absence_after_lost_removal_receipt(
    monkeypatch, removed
):
    hass, entry, subentry, store, _managers, _rollback = await _prepare_live_restore(
        monkeypatch
    )
    monkeypatch.setattr(restore_recovery, "_apply_prepared", AsyncMock())
    native_remove = store.async_remove

    async def lose_receipt():
        if removed:
            await native_remove()
        raise OSError("retirement not acknowledged")

    monkeypatch.setattr(store, "async_remove", lose_receipt)
    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    if removed:
        result = await backup.async_restore_backup(hass, entry, subentry, _document())
        assert result["status"] == "restored"
    else:
        with pytest.raises(backup.BackupError, match="Restore committed") as failure:
            await backup.async_restore_backup(hass, entry, subentry, _document())
        assert mutation_failure(failure.value) == MutationFailure("committed", True)
    assert gate.recovery_required is not removed


@pytest.mark.parametrize(
    ("registry", "owner"),
    [(PROVIDER_RESTORE_OWNERS, "sibling"), (PROVIDER_RESTORE_UNREADABLE, {"sibling"})],
)
async def test_legacy_restore_honors_shared_provider_recovery(
    monkeypatch, registry, owner
):
    hass, entry, subentry, store, _managers, _rollback = await _prepare_live_restore(
        monkeypatch
    )
    hass.data[registry] = {entry.entry_id: owner}
    apply = AsyncMock()
    monkeypatch.setattr(restore_recovery, "_apply_prepared", apply)
    with pytest.raises(
        HomeAssistantError, match="shared provider connection is unavailable"
    ):
        await backup.async_restore_backup(hass, entry, subentry, _document())
    assert store.data is None
    apply.assert_not_awaited()
    assert hass.data[registry][entry.entry_id] == owner
