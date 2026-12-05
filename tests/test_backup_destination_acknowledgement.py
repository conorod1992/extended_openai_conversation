"""Verify unresolved destination references fence both legacy and selective restore."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    restore_recovery,
    restore_references,
    transfer,
)
from tests.test_backup import _document
from tests.test_selective_restore_concurrency import RestoreHarness


@pytest.mark.parametrize("route", ["full", "selective"])
async def test_unresolved_guest_exclusion_requires_ack_before_any_restore_write(
    route, monkeypatch
):
    transaction = RestoreHarness(monkeypatch)
    hass, entry, agent = transaction.hass, transaction.entry, transaction.subentry
    document = _document()
    document["agent"]["config"].update(
        guest_policy_version=2, guest_excluded_entities=["light.missing"]
    )
    hass.states = SimpleNamespace(async_entity_ids=lambda: [])
    monkeypatch.setattr(
        restore_references.er, "async_get", lambda _hass: SimpleNamespace(entities={})
    )
    hass.auth.async_get_users = AsyncMock(return_value=[])
    original = deepcopy(agent.data)

    with pytest.raises(
        backup.BackupError, match="Acknowledge the unresolved destination references"
    ):
        if route == "full":
            await backup.async_restore_backup(hass, entry, agent, document)
        else:
            await transfer.async_restore_transfer(
                hass, entry, agent, document, sections=[transfer.SECTION_CONFIGURATION]
            )

    assert transaction.writes == []
    assert transaction.journal.data is None
    assert agent.data == original


async def test_absent_restore_journal_remains_absent_if_staging_cleanup_fails(
    hass, monkeypatch, caplog
):
    entry = SimpleNamespace(entry_id="entry")
    agent = SimpleNamespace(subentry_id="agent")
    store = restore_recovery._journal_store(hass, "entry", "agent")
    monkeypatch.setattr(store, "async_load", AsyncMock(return_value=None))
    monkeypatch.setattr(restore_recovery, "_journal_store", lambda *_: store)

    def deferred(_path):
        raise PermissionError("staging directory is temporarily locked")

    monkeypatch.setattr(restore_recovery, "remove_restore_staging", deferred)
    assert not await restore_recovery.async_recover_pending_restore(hass, entry, agent)
    assert "Unable to remove unpublished restore staging" in caplog.text
