"""Catch provider edits at the restore journal boundary and during recovery."""

import asyncio
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    PROVIDER_RESTORE_OWNERS,
)
from tests.restore_participants import participants
from tests.test_restore_recovery import _identity, _states


async def test_provider_edit_during_restore_preflight_leaves_no_journal(
    hass, monkeypatch
):
    entry, agent = _identity()
    target, rollback = _states()
    entry.data = {"api_key": "original-fixture"}
    incoming = {"api_key": "incoming-fixture"}
    edited = {"api_key": "edited-fixture"}
    store = restore_recovery._journal_store(hass, entry.entry_id, agent.subentry_id)
    apply = AsyncMock()
    monkeypatch.setattr(restore_recovery, "_apply_prepared", apply)
    monkeypatch.setattr(
        restore_recovery, "_durable_managers", AsyncMock(return_value=participants())
    )
    monkeypatch.setattr(
        backup, "_snapshot_for_restore", AsyncMock(return_value=rollback)
    )

    preparing = asyncio.Event()
    release = asyncio.Event()

    async def construct_client(actual_hass, connection):
        assert actual_hass is hass
        assert connection == incoming
        preparing.set()
        await release.wait()
        return object()

    monkeypatch.setattr(
        restore_recovery, "_async_construct_provider_client", construct_client
    )
    restore = asyncio.create_task(
        restore_recovery.async_restore_backup_recoverably(
            hass, entry, agent, target, provider_data=incoming
        )
    )
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)
        entry.data = edited
        release.set()
        with pytest.raises(
            backup.BackupError, match="provider connection changed after preview"
        ):
            await restore
    finally:
        release.set()
        await asyncio.gather(restore, return_exceptions=True)

    assert entry.data == edited
    assert agent.title == "Before restore"
    assert not Path(store.path).exists()
    assert entry.entry_id not in hass.data.get(PROVIDER_RESTORE_OWNERS, {})
    apply.assert_not_awaited()
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("phase", ["applying", "committed"])
async def test_live_assistant_recovery_refuses_unknown_provider_generation(
    hass, monkeypatch, phase
):
    entry, agent = _identity()
    target, rollback = _states()
    connections = {
        "target": {"api_key": "incoming-fixture"},
        "rollback": {"api_key": "original-fixture"},
    }
    entry.data = {"api_key": "edited-fixture"}
    journal = restore_recovery._new_journal(
        entry.entry_id,
        agent.subentry_id,
        target,
        rollback,
        target_provider="openai",
        rollback_provider="openai",
        provider_connections=connections,
    )
    journal["phase"] = phase
    store = restore_recovery._journal_store(hass, entry.entry_id, agent.subentry_id)
    await store.async_save(journal)
    evidence = Path(store.path).read_bytes()
    before = deepcopy(agent.data)
    apply = AsyncMock()
    monkeypatch.setattr(restore_recovery, "_apply_prepared", apply)

    with pytest.raises(
        backup.BackupError, match="cannot establish the provider connection generation"
    ):
        await restore_recovery.async_recover_pending_restore(hass, entry, agent)

    assert Path(store.path).read_bytes() == evidence
    assert agent.data == before
    assert entry.data == {"api_key": "edited-fixture"}
    assert get_agent_maintenance_gate(
        hass, entry.entry_id, agent.subentry_id
    ).recovery_required
    apply.assert_not_awaited()
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_update_subentry.assert_not_called()
