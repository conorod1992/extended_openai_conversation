"""Verify that backup readers cannot outlive or replace the preview they own."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer,
    transfer,
)
from tests.test_backup_transfer_lifecycle import _completed_import_session


@pytest.fixture
def imported_session(hass, tmp_path):
    path = tmp_path / "completed-upload.json"
    path.write_bytes(b"data")
    session = _completed_import_session(str(path), preview_token="original")
    backup_transfer._imports(hass)[session.session_id] = session
    return session


def _preview():
    return transfer.PreparedTransfer(
        source_kind="full_backup",
        mode="full",
        title="Snapshot",
        available_sections=frozenset({transfer.SECTION_CONFIGURATION}),
        created_at=None,
        integration_version=None,
    )


@pytest.mark.parametrize("sections", ["configuration", ["configuration", 1]])
async def test_invalid_backup_section_list_is_rejected_before_starting_reader(
    hass, imported_session, monkeypatch, sections
):
    load = AsyncMock()
    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", load)
    async with backup.async_backup_import_admission(hass) as permit:
        with pytest.raises(
            backup.BackupError, match="sections must be a list of names"
        ):
            await backup_transfer._async_prepare_import(
                hass, imported_session, sections, inspect_only=True, permit=permit
            )
    load.assert_not_awaited()
    assert imported_session.preparation is None


async def test_preparation_shares_identical_scope_and_rejects_a_competing_scope(
    hass, imported_session, monkeypatch
):
    entered, finish = asyncio.Event(), asyncio.Event()

    async def load(*_args, **_kwargs):
        entered.set()
        await finish.wait()
        return _preview()

    loader = AsyncMock(side_effect=load)
    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", loader)
    async with backup.async_backup_import_admission(hass) as permit:

        def prepare(sections):
            return backup_transfer._async_prepare_import(
                hass, imported_session, sections, inspect_only=True, permit=permit
            )

        one = asyncio.create_task(prepare([transfer.SECTION_CONFIGURATION]))
        two = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            two = asyncio.create_task(prepare([transfer.SECTION_CONFIGURATION]))
            with pytest.raises(backup.BackupError, match="validation is still pending"):
                await prepare([transfer.SECTION_KNOWLEDGE])
            finish.set()
            first, second = await asyncio.wait_for(asyncio.gather(one, two), 5)
            assert first is second
            loader.assert_awaited_once()
            assert imported_session.preparation is None
        finally:
            finish.set()
            await asyncio.gather(
                one, *([two] if two is not None else []), return_exceptions=True
            )


@pytest.mark.parametrize("inspect_only", [True, False])
async def test_inspection_rechecks_session_after_owned_read(
    hass, imported_session, monkeypatch, inspect_only
):
    async def retired(*_args, **_kwargs):
        backup_transfer._imports(hass).pop(imported_session.session_id)
        return _preview()

    monkeypatch.setattr(backup_transfer, "_async_prepare_import", retired)
    resolve = AsyncMock()
    monkeypatch.setattr(backup_transfer, "_resolve_agent", resolve)
    async with backup.async_backup_import_admission(hass) as permit:
        with pytest.raises(backup.BackupError, match="expired or was cancelled"):
            await backup_transfer._inspect_import_admitted(
                hass, imported_session, {"inspect_only": inspect_only}, permit
            )
    resolve.assert_not_called()
    assert not backup_transfer._latest_previews(hass)


async def test_public_backup_cannot_preview_shared_provider_restore(
    hass, imported_session, monkeypatch
):
    entry = SimpleNamespace(entry_id=imported_session.entry_id)
    agent = SimpleNamespace(subentry_id=imported_session.subentry_id)
    monkeypatch.setattr(backup_transfer, "_resolve_agent", lambda *_: (entry, agent))
    monkeypatch.setattr(
        backup_transfer, "_async_prepare_import", AsyncMock(return_value=_preview())
    )
    snapshot = AsyncMock()
    monkeypatch.setattr(transfer, "_current_snapshot", snapshot)
    async with backup.async_backup_import_admission(hass) as permit:
        with pytest.raises(backup.BackupError, match="requires private configuration"):
            await backup_transfer._inspect_import_admitted(
                hass, imported_session, {"restore_provider_connection": True}, permit
            )
    snapshot.assert_not_awaited()
    assert imported_session.preview_token == "original"


async def test_restore_cannot_commit_after_another_preview_takes_ownership(
    hass, imported_session, monkeypatch
):
    entry = SimpleNamespace(entry_id=imported_session.entry_id)
    agent = SimpleNamespace(subentry_id=imported_session.subentry_id)

    async def superseded(*_args, **_kwargs):
        imported_session.preview_token = "newer-preview"
        return _preview()

    monkeypatch.setattr(backup_transfer, "_async_prepare_import", superseded)
    restore = AsyncMock()
    monkeypatch.setattr(transfer, "async_restore_transfer", restore)
    async with backup.async_backup_import_admission(hass) as permit:
        with pytest.raises(backup.BackupError, match="preview is stale"):
            await backup_transfer._restore_import_admitted(
                hass,
                entry,
                agent,
                {
                    "session_id": imported_session.session_id,
                    "preview_token": "original",
                },
                permit,
            )
    restore.assert_not_awaited()
    assert imported_session.preview_token == "newer-preview"
