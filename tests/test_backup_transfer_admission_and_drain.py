"""Exercise backup transfer format failures and cancellation after staged reads."""

import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer as transfers,
    transfer,
)
from tests.test_backup_transfer_ownership import _preview
from tests.test_backup_transfer_validation import _write_raw_manifest_archive


def test_import_drains_payload_after_early_json_error_without_echoing_it(tmp_path):
    upload = tmp_path / "broken.zip"
    payload = b'{"value": bad-fixture-marker}' + b" " * (256 * 1024)
    _write_raw_manifest_archive(upload, payload)
    with pytest.raises(backup.BackupError, match="payload is not valid JSON") as error:
        transfers._load_archive_document(str(upload))
    assert "bad-fixture-marker" not in str(error.value)


async def test_public_upload_cannot_be_restored_with_provider_credentials(
    hass, monkeypatch
):
    hass.auth.async_get_users = AsyncMock(return_value=[])
    entry = SimpleNamespace(entry_id="entry")
    agent = SimpleNamespace(subentry_id="agent")
    started = await transfers._start_import(
        hass, "entry", "agent", {"filename": "backup.json", "size": 2}
    )
    session_id = started["session_id"]
    await transfers._import_chunk(
        hass,
        "entry",
        "agent",
        {
            "session_id": session_id,
            "index": 0,
            "data": base64.b64encode(b"{}").decode(),
        },
    )
    prepared = _preview()
    monkeypatch.setattr(
        transfers, "_async_load_prepared_restore", AsyncMock(return_value=prepared)
    )
    monkeypatch.setattr(transfers, "_resolve_agent", lambda *_: (entry, agent))
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=object()))
    monkeypatch.setattr(transfers, "_snapshot_revision", lambda *_: "current")
    monkeypatch.setattr(
        transfer, "async_apply_user_scope_mappings", AsyncMock(return_value=prepared)
    )
    restore = AsyncMock()
    monkeypatch.setattr(transfer, "async_restore_transfer", restore)

    monkeypatch.setattr(
        transfer,
        "async_materialize_restore",
        AsyncMock(
            return_value=(
                object(),
                {"selected_sections": [transfer.SECTION_CONFIGURATION]},
            )
        ),
    )
    preview = await transfers._inspect_import(
        hass, "entry", "agent", {"session_id": session_id}
    )
    token = preview["preview_token"]
    try:
        with pytest.raises(backup.BackupError, match="Select private configuration"):
            await transfers._restore_import(
                hass,
                entry,
                agent,
                {
                    "session_id": session_id,
                    "preview_token": token,
                    "restore_provider_connection": True,
                },
            )
        restore.assert_not_awaited()
        assert session_id in transfers._imports(hass)
    finally:
        await transfers._discard_import(hass, session_id)


async def test_cancelled_staging_cleanup_keeps_file_until_owned_reader_finishes(
    hass, monkeypatch
):
    upload = await transfers._start_import(
        hass, "entry", "agent", {"filename": "backup.json", "size": 2}
    )
    session_id = upload["session_id"]
    await transfers._import_chunk(
        hass,
        "entry",
        "agent",
        {
            "session_id": session_id,
            "index": 0,
            "data": base64.b64encode(b"{}").decode(),
        },
    )
    session = transfers._imports(hass)[session_id]
    path = Path(session.path)
    reading, finish, draining = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read(*_args, **_kwargs):
        reading.set()
        await finish.wait()
        assert path.read_bytes() == b"{}"
        return _preview()

    monkeypatch.setattr(transfers, "_async_load_prepared_restore", read)
    wait_for_cleanup = transfers.async_wait_owned_cleanup

    async def observe(task):
        if task is session.preparation:
            draining.set()
        return await wait_for_cleanup(task)

    monkeypatch.setattr(transfers, "async_wait_owned_cleanup", observe)
    async with backup.async_backup_import_admission(hass) as permit:
        preparation = asyncio.create_task(
            transfers._async_prepare_import(
                hass, session, None, inspect_only=True, permit=permit
            )
        )
        removal = None
        try:
            await asyncio.wait_for(reading.wait(), 5)
            removal = asyncio.create_task(transfers._discard_import(hass, session_id))
            await asyncio.wait_for(draining.wait(), 5)
            removal.cancel()
            await asyncio.sleep(0)
            assert path.exists()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await removal
            assert not path.exists()
            assert session_id not in transfers._imports(hass)
        finally:
            finish.set()
            await asyncio.gather(
                preparation, *([removal] if removal else []), return_exceptions=True
            )
