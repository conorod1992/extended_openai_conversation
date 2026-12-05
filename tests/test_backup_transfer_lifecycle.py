"""Lifecycle coverage for bounded full-backup transfers."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import hashlib
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer,
    transfer,
    transfer_staging,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    _async_run_exclusive_operation,
)


@pytest.mark.parametrize("fully_removed", [True, False])
async def test_shutdown_waits_for_retired_upload_reader_and_keeps_unremoved_paths(
    hass, tmp_path, monkeypatch, caplog, fully_removed
):
    retired = tmp_path / "retired-upload"
    scan = tmp_path / "retired-scan"
    retired.write_bytes(b"fixture")
    scan.write_bytes(b"fixture")
    reader_started, finish_reader = asyncio.Event(), asyncio.Event()

    async def read_archive():
        reader_started.set()
        await finish_reader.wait()
        assert retired.read_bytes() == b"fixture"

    reader = asyncio.create_task(read_archive())
    backup_transfer._pending(hass)[str(retired)] = backup_transfer.PendingDeletion(
        7, reader=reader
    )
    backup_transfer._pending_scans(hass)[str(scan)] = backup_transfer.PendingDeletion(7)
    individual = AsyncMock(side_effect=OSError("individual unlink failed"))
    monkeypatch.setattr(backup_transfer, "_async_delete_sessions", individual)

    async def close_staging(_hass):
        assert reader.done()
        retired.unlink()
        if fully_removed:
            scan.unlink()

    owner_cleanup = AsyncMock(side_effect=close_staging)
    monkeypatch.setattr(transfer_staging, "async_close_transfer_staging", owner_cleanup)
    await asyncio.wait_for(reader_started.wait(), 5)
    shutdown = asyncio.create_task(backup_transfer._async_cleanup_all(hass))
    try:
        await asyncio.sleep(0)
        assert not shutdown.done()
        owner_cleanup.assert_not_awaited()
        finish_reader.set()
        if fully_removed:
            await asyncio.wait_for(shutdown, 5)
        else:
            with pytest.raises(OSError, match="cleanup remains pending"):
                await asyncio.wait_for(shutdown, 5)
        assert backup_transfer._pending(hass) == {}
        assert set(backup_transfer._pending_scans(hass)) == (
            set() if fully_removed else {str(scan)}
        )
        individual.assert_awaited_once()
        owner_cleanup.assert_awaited_once_with(hass)
        assert "attempting owner-wide cleanup" in caplog.text
    finally:
        finish_reader.set()
        await asyncio.gather(reader, shutdown, return_exceptions=True)


def test_preview_revision_excludes_generated_export_timestamp() -> None:
    """A second snapshot read stays valid until actual target state changes."""

    from tests.test_restore_recovery import _states

    original = replace(
        _states()[0], config={"prompt": "before"}, created_at="first-read"
    )
    reread = replace(original, created_at="second-read")
    changed = replace(reread, config={"prompt": "after"})
    assert backup_transfer._snapshot_revision(
        original
    ) == backup_transfer._snapshot_revision(reread)
    assert backup_transfer._snapshot_revision(
        original
    ) != backup_transfer._snapshot_revision(changed)


async def test_export_chunk_streams_archive_and_enforces_agent_identity(
    hass, tmp_path, monkeypatch
) -> None:
    """A staged export is streamed in bounded chunks only to its owning agent."""
    monkeypatch.setattr(backup_transfer, "BACKUP_CHUNK_BYTES", 4)
    payload = b"abcdefgh"
    path = tmp_path / "export.zip"
    path.write_bytes(payload)
    session = backup_transfer.ExportSession(
        session_id="export-1",
        entry_id="entry-1",
        subentry_id="agent-1",
        path=str(path),
        filename="agent.zip",
        size=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
        expires_at=10**12,
    )
    backup_transfer._exports(hass)[session.session_id] = session

    try:
        first = await backup_transfer._export_chunk(
            hass,
            "entry-1",
            "agent-1",
            {"session_id": session.session_id, "index": 0},
        )
        second = await backup_transfer._export_chunk(
            hass,
            "entry-1",
            "agent-1",
            {"session_id": session.session_id, "index": 1},
        )

        assert base64.b64decode(first["data"]) == b"abcd"
        assert first["offset"] == 0
        assert first["bytes"] == 4
        assert first["final"] is False
        assert base64.b64decode(second["data"]) == b"efgh"
        assert second["offset"] == 4
        assert second["bytes"] == 4
        assert second["final"] is True

        with pytest.raises(backup.BackupError, match="does not belong to this agent"):
            await backup_transfer._export_chunk(
                hass,
                "entry-1",
                "agent-other",
                {"session_id": session.session_id, "index": 0},
            )
    finally:
        await backup_transfer._discard_export(hass, session.session_id)


@pytest.mark.parametrize(
    ("shortens_retention", "cleanup_fails"),
    [(False, False), (True, False), (False, True)],
    ids=["basic", "confirmation", "cleanup-failure"],
)
async def test_import_can_be_inspected_then_restored_and_consumes_staging_file(
    hass, monkeypatch, shortens_retention, cleanup_fails
) -> None:
    """An upload is consumed only after preview and any required confirmation."""
    section = (
        transfer.SECTION_CONFIGURATION
        if shortens_retention
        else transfer.SECTION_PERSISTENT_MEMORY
    )
    monkeypatch.setattr(backup_transfer, "BACKUP_CHUNK_BYTES", 4)
    started = await backup_transfer._start_import(
        hass,
        "entry-1",
        "agent-1",
        {"filename": "backup.json", "size": 8},
    )
    session_id = started["session_id"]
    staged_path = backup_transfer._imports(hass)[session_id].path

    for index, chunk in enumerate((b"abcd", b"efgh")):
        await backup_transfer._import_chunk(
            hass,
            "entry-1",
            "agent-1",
            {
                "session_id": session_id,
                "index": index,
                "data": base64.b64encode(chunk).decode(),
            },
        )

    prepared = SimpleNamespace(available_sections=frozenset({section}))
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    load_calls = 0
    applied = []

    async def load_prepared(_hass, path, kind, target_subentry_id, **_kwargs):
        nonlocal load_calls
        load_calls += 1
        assert path == staged_path
        assert kind == "legacy_json"
        assert target_subentry_id == "agent-1"
        return prepared

    async def current_snapshot(*_args, include_usage, capture_usage_revision, sections):
        assert not include_usage
        assert capture_usage_revision
        assert sections == (
            frozenset({"request_rules"})
            if shortens_retention
            else frozenset({"memories"})
        )
        return object()

    async def materialize(
        _hass,
        actual_entry,
        actual_subentry,
        actual_prepared,
        *,
        sections,
        current_snapshot,
        archive_retention_at,
    ):
        assert actual_entry is entry
        assert actual_subentry is subentry
        assert actual_prepared is prepared
        assert sections == frozenset({section})
        assert current_snapshot is not None
        assert (archive_retention_at is not None) is shortens_retention
        preview = {"changes": 1, "selected_sections": [section]}
        if shortens_retention:
            preview["shortened_usage_retention"] = {"usage_request_retention_days": 7}
        return object(), preview

    async def restore(
        _hass, actual_entry, actual_subentry, actual_prepared, *, sections, precondition,
        confirm_retention, provider_connection, expected_provider_data, archive_retention_at,
        confirm_destination_references, expected_destination_reference_revision,
        require_existing_owners,
    ):
        assert actual_entry is entry
        assert actual_subentry is subentry
        assert actual_prepared is prepared
        assert sections == [section]
        assert provider_connection is expected_provider_data is None
        assert (archive_retention_at is not None) is shortens_retention
        assert confirm_destination_references is False
        assert expected_destination_reference_revision == ""
        assert require_existing_owners is True
        await precondition()
        if shortens_retention and not confirm_retention:
            raise backup.BackupError(transfer.CONFIRM_SHORTER_USAGE_RETENTION)
        applied.append(confirm_retention)
        return {"restored": True}

    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", load_prepared)
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    monkeypatch.setattr(transfer, "async_materialize_restore", materialize)
    monkeypatch.setattr(
        transfer,
        "async_user_scope_mapping_plan",
        AsyncMock(
            return_value={
                "required_source_user_ids": [],
                "missing_source_user_ids": [],
                "destination_users": [],
                "resolved": {},
            }
        ),
    )
    monkeypatch.setattr(
        transfer,
        "async_apply_user_scope_mappings",
        AsyncMock(side_effect=lambda value, *_args: value),
    )
    monkeypatch.setattr(transfer, "_current_snapshot", current_snapshot)
    monkeypatch.setattr(
        backup_transfer, "_snapshot_revision", lambda *_args: "revision"
    )
    monkeypatch.setattr(
        transfer,
        "inspection_for_frontend",
        lambda actual_prepared: {"prepared": actual_prepared is prepared},
    )
    monkeypatch.setattr(transfer, "async_restore_transfer", restore)

    inspection = await backup_transfer._inspect_import(
        hass,
        "entry-1",
        "agent-1",
        {"session_id": session_id, "sections": [section]},
    )
    assert inspection["prepared"] is True
    assert inspection["preview"]["changes"] == 1
    assert inspection["preview"]["selected_sections"] == [section]
    assert inspection["preview"]["user_scope_mapping"]["missing_source_user_ids"] == []
    assert isinstance(inspection["preview_token"], str)
    assert session_id in backup_transfer._imports(hass)
    assert os.path.exists(staged_path)

    request = {
        "session_id": session_id,
        "sections": [section],
        "preview_token": inspection["preview_token"],
    }
    with pytest.raises(backup.BackupError, match="preview is stale"):
        await backup_transfer._restore_import(
            hass, entry, subentry, {**request, "preview_token": "superseded"}
        )
    assert applied == []
    assert session_id in backup_transfer._imports(hass)

    if shortens_retention:
        with pytest.raises(backup.BackupError, match="Confirm applying shorter Usage"):
            await backup_transfer._restore_import(hass, entry, subentry, request)
        assert session_id in backup_transfer._imports(hass)
        assert os.path.exists(staged_path)
        assert applied == []
        request["confirm_retention"] = True

    with monkeypatch.context() as fault:
        if cleanup_fails:

            def busy_upload(path):
                assert path == staged_path
                raise OSError("upload cannot be deleted yet")

            fault.setattr(backup_transfer, "_remove_file", busy_upload)
        restored = await backup_transfer._restore_import(hass, entry, subentry, request)

    if cleanup_fails:
        assert restored == {"restored": True, "cleanup_pending": True}
        assert os.path.exists(staged_path)
        pending = backup_transfer._pending(hass)[staged_path]
        assert pending.attempts == 1
        assert pending.size == 8
        pending.retry_at = 0
        await backup_transfer._async_cleanup_expired(hass)
        assert staged_path not in backup_transfer._pending(hass)
    else:
        assert restored == {"restored": True}
    assert applied == [shortens_retention]
    assert load_calls == 2 + shortens_retention
    assert session_id not in backup_transfer._imports(hass)
    assert not os.path.exists(staged_path)


async def test_expiry_retries_private_upload_deletion_without_reviving_session(
    hass, tmp_path, monkeypatch, caplog
):
    path = tmp_path / "expired-private"
    path.write_bytes(b"data")
    session = _completed_import_session(str(path), expires_at=101)
    backup_transfer._imports(hass)[session.session_id] = session
    now = 100
    monkeypatch.setattr(backup_transfer, "time", SimpleNamespace(monotonic=lambda: now))
    callbacks = []

    def schedule(_hass, delay, expire):
        callbacks.append((delay, expire))
        return lambda: None

    monkeypatch.setattr(backup_transfer, "async_call_later", schedule)
    backup_transfer._schedule_expiry(hass)
    assert callbacks[-1][0] == 1
    now = 101
    with monkeypatch.context() as faults:
        remove = MagicMock(side_effect=OSError("busy"))
        faults.setattr(backup_transfer, "_remove_file", remove)
        await callbacks[-1][1](None)
        pending = backup_transfer._pending(hass)[str(path)]
        assert pending.size == 4
        assert pending.attempts == 1 and pending.retry_at > now
        assert session.session_id not in backup_transfer._imports(hass)
        assert path.exists()
        assert "ownership and accounting are retained" in caplog.text
        await backup_transfer._async_cleanup_expired(hass)
        assert remove.call_count == 1
        now = pending.retry_at
        await callbacks[-1][1](None)
        assert pending.attempts == 2
        assert "cleanup remains pending" in caplog.text
    now = pending.retry_at
    await callbacks[-1][1](None)
    assert not path.exists()
    assert not backup_transfer._pending(hass)
    assert session.session_id not in backup_transfer._imports(hass)


async def test_restore_cannot_apply_upload_deleted_during_archive_preparation(
    hass, tmp_path, monkeypatch
):
    path = tmp_path / "pending-restore"
    path.write_bytes(b"data")
    section = transfer.SECTION_CONFIGURATION
    session = _completed_import_session(
        str(path), preview_token="current-preview", preview_sections=[section]
    )
    backup_transfer._imports(hass)[session.session_id] = session
    entry = SimpleNamespace(entry_id=session.entry_id)
    subentry = SimpleNamespace(subentry_id=session.subentry_id)
    entered, release, detached = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read(_hass, source_path, _kind, _agent, *, sections, inspect_only):
        assert source_path == str(path) and sections == (section,) and not inspect_only
        entered.set()
        await release.wait()
        assert path.is_file()
        return transfer.PreparedTransfer(
            source_kind="full_backup",
            mode="full",
            title="Cancelled transfer",
            available_sections=frozenset({section}),
            created_at=None,
            integration_version=None,
        )

    delete = backup_transfer._async_delete_session_file

    async def observe_detached(*args):
        assert session.session_id not in backup_transfer._imports(hass)
        detached.set()
        await delete(*args)

    apply = AsyncMock()
    monkeypatch.setattr(transfer, "async_restore_transfer", apply)
    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", read)
    monkeypatch.setattr(backup_transfer, "_async_delete_session_file", observe_detached)
    restore = asyncio.create_task(
        backup_transfer._restore_import(
            hass,
            entry,
            subentry,
            {"session_id": session.session_id, "preview_token": session.preview_token},
        )
    )
    cleanup = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        cleanup = asyncio.create_task(
            backup_transfer.async_remove_agent_transfers(
                hass, entry.entry_id, subentry.subentry_id
            )
        )
        await asyncio.wait_for(detached.wait(), timeout=5)
        assert not cleanup.done()
        assert path.is_file()
        release.set()
        with pytest.raises(backup.BackupError, match="expired or was cancelled"):
            await restore
        await cleanup
        assert not path.exists()
        assert str(path) not in backup_transfer._pending(hass)
        apply.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(
            *(task for task in (restore, cleanup) if task is not None),
            return_exceptions=True,
        )


async def test_inspection_with_missing_user_mapping_requires_selection_before_preview(
    hass, monkeypatch
) -> None:
    """Missing source owners produce an actionable preview without a restore token."""
    started = await backup_transfer._start_import(
        hass,
        "entry-1",
        "agent-1",
        {"filename": "backup.json", "size": 4},
    )
    session_id = started["session_id"]
    await backup_transfer._import_chunk(
        hass,
        "entry-1",
        "agent-1",
        {
            "session_id": session_id,
            "index": 0,
            "data": base64.b64encode(b"data").decode(),
        },
    )
    selected_section = transfer.SECTION_PERSISTENT_MEMORY
    prepared = SimpleNamespace(
        available_sections=frozenset({selected_section}),
        summary=lambda: {"available_sections": [selected_section]},
    )
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    mapping = {
        "required_source_user_ids": ["old-user"],
        "missing_source_user_ids": ["old-user"],
        "destination_users": [],
        "resolved": {},
    }
    materialize = AsyncMock()
    monkeypatch.setattr(
        backup_transfer,
        "_async_load_prepared_restore",
        AsyncMock(return_value=prepared),
    )
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    monkeypatch.setattr(
        transfer, "async_user_scope_mapping_plan", AsyncMock(return_value=mapping)
    )
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=object()))
    monkeypatch.setattr(transfer, "async_materialize_restore", materialize)
    monkeypatch.setattr(
        transfer,
        "inspection_for_frontend",
        lambda _prepared: {"available_sections": [selected_section]},
    )

    inspection = await backup_transfer._inspect_import(
        hass,
        "entry-1",
        "agent-1",
        {"session_id": session_id, "sections": [selected_section]},
    )

    assert inspection["preview_token"] is None
    assert inspection["preview"]["user_scope_mapping"] == mapping
    assert inspection["preview"]["selected_sections"] == [selected_section]
    materialize.assert_not_awaited()
    session = backup_transfer._imports(hass)[session_id]
    assert session.preview_sections == (selected_section,)
    assert session.preview_user_scope_mappings is None


async def test_expired_archive_owner_does_not_block_restore_preview(hass, monkeypatch):
    from tests.test_restore_recovery import _states
    from tests.test_transfer_user_mapping import _prepared

    selected = transfer.SECTION_CONVERSATION_ARCHIVE
    prepared = _prepared()
    now = datetime(2026, 11, 20, tzinfo=UTC)
    original = prepared.archive_sessions[0]
    stamp = (now - timedelta(days=2)).isoformat()
    prepared.archive_sessions.append(
        replace(
            original,
            session_id="recent",
            home_assistant_conversation_id="recent-conversation",
            scope_id="user:current-user",
            started_at=stamp,
            last_message_at=stamp,
            last_activity_at=stamp,
        )
    )
    prepared.archive_turns = []
    entry = SimpleNamespace(entry_id="entry-1", data={})
    subentry = SimpleNamespace(subentry_id="agent-1")
    hass.auth.async_get_users = AsyncMock(
        return_value=[SimpleNamespace(id="current-user", name="Current user")]
    )
    monkeypatch.setattr(backup_transfer.dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(backup_transfer, "_resolve_agent", lambda *_: (entry, subentry))
    monkeypatch.setattr(
        backup_transfer, "_async_load_prepared_restore", AsyncMock(return_value=prepared)
    )
    current = replace(_states()[0], config={"archive_retention_days": 30})
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=current))

    started = await backup_transfer._start_import(
        hass, entry.entry_id, subentry.subentry_id, {"filename": "backup.json", "size": 4}
    )
    session_id = started["session_id"]
    await backup_transfer._import_chunk(
        hass, entry.entry_id, subentry.subentry_id,
        {"session_id": session_id, "index": 0, "data": base64.b64encode(b"data").decode()},
    )
    result = await backup_transfer._inspect_import(
        hass, entry.entry_id, subentry.subentry_id,
        {"session_id": session_id, "sections": [selected]},
    )
    assert result["preview_token"]
    assert result["preview"]["archive_sessions"] == 1
    assert result["preview"]["archive_retention"]["expired_sessions"] == 1
    assert result["preview"]["user_scope_mapping"]["resolved"] == {
        "current-user": "current-user"
    }

    # A backwards wall-clock correction between preview and confirmation
    # must not make a session with no approved owner mapping eligible again.
    async def commit(hass, entry, subentry, imported, *, precondition, sections,
                     archive_retention_at, **kwargs):
        await precondition()
        target, _ = await transfer.async_materialize_restore(
            hass, entry, subentry, imported, sections=sections,
            archive_retention_at=archive_retention_at,
        )
        return {"owners": [session.scope_id for session in target.archive_sessions]}

    monkeypatch.setattr(transfer, "async_restore_transfer", commit)
    monkeypatch.setattr(backup_transfer.dt_util, "utcnow", lambda: now - timedelta(days=30))
    restored = await backup_transfer._restore_import(
        hass, entry, subentry, {
            "session_id": session_id, "preview_token": result["preview_token"],
        }
    )
    assert restored == {"owners": ["user:current-user"]}


async def test_restore_failure_still_consumes_and_deletes_completed_upload(
    hass, monkeypatch
) -> None:
    """A failed restore cannot leave a reusable completed upload behind."""
    started = await backup_transfer._start_import(
        hass,
        "entry-1",
        "agent-1",
        {"filename": "backup.json", "size": 4},
    )
    session_id = started["session_id"]
    staged_path = backup_transfer._imports(hass)[session_id].path
    await backup_transfer._import_chunk(
        hass,
        "entry-1",
        "agent-1",
        {
            "session_id": session_id,
            "index": 0,
            "data": base64.b64encode(b"abcd").decode(),
        },
    )

    async def load_prepared(*_args, **_kwargs):
        return object()

    async def fail_restore(*_args, precondition, **_kwargs):
        await precondition()
        raise RuntimeError("restore failed")

    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", load_prepared)
    monkeypatch.setattr(transfer, "async_restore_transfer", fail_restore)
    monkeypatch.setattr(
        transfer,
        "async_apply_user_scope_mappings",
        AsyncMock(side_effect=lambda value, *_args: value),
    )
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        backup_transfer, "_snapshot_revision", lambda *_args: "revision"
    )
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    session = backup_transfer._imports(hass)[session_id]
    session.preview_token = "preview"
    session.preview_revision = "revision"
    session.preview_sections = ("memory",)
    session.preview_user_scope_mappings = ()
    backup_transfer._latest_previews(hass)[("entry-1", "agent-1")] = (
        session_id,
        "preview",
    )

    with pytest.raises(RuntimeError, match="restore failed"):
        await backup_transfer._restore_import(
            hass,
            entry,
            subentry,
            {"session_id": session_id, "preview_token": "preview"},
        )

    assert session_id not in backup_transfer._imports(hass)
    assert not os.path.exists(staged_path)


async def test_expired_export_and_import_sessions_are_detached_and_deleted(
    hass, tmp_path
) -> None:
    """Lazy expiry cleanup removes both registry state and staged files."""
    export_path = tmp_path / "expired-export.zip"
    import_path = tmp_path / "expired-import.json"
    export_path.write_bytes(b"export")
    import_path.write_bytes(b"import")

    export_session = backup_transfer.ExportSession(
        session_id="expired-export",
        entry_id="entry-1",
        subentry_id="agent-1",
        path=str(export_path),
        filename="backup.zip",
        size=export_path.stat().st_size,
        sha256="0" * 64,
        expires_at=0,
    )
    import_session = backup_transfer.ImportSession(
        session_id="expired-import",
        entry_id="entry-1",
        subentry_id="agent-1",
        path=str(import_path),
        filename="backup.json",
        expected_size=import_path.stat().st_size,
        kind="legacy_json",
        expires_at=0,
    )
    backup_transfer._exports(hass)[export_session.session_id] = export_session
    backup_transfer._imports(hass)[import_session.session_id] = import_session

    await backup_transfer._async_cleanup_expired(hass)

    assert backup_transfer._exports(hass) == {}
    assert backup_transfer._imports(hass) == {}
    assert not export_path.exists()
    assert not import_path.exists()


def _session_path(tmp_path, name: str = "session.tmp") -> str:
    path = tmp_path / name
    path.write_bytes(b"")
    return str(path)


def _empty_import_session(tmp_path, **overrides) -> backup_transfer.ImportSession:
    values = {
        "session_id": "import-1",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": _session_path(tmp_path),
        "filename": "backup.json",
        "expected_size": 1,
        "kind": "legacy_json",
        "expires_at": backup_transfer.time.monotonic() + 60,
    }
    values.update(overrides)
    return backup_transfer.ImportSession(**values)


def _empty_export_session(tmp_path, **overrides) -> backup_transfer.ExportSession:
    values = {
        "session_id": "export-1",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": _session_path(tmp_path, "export.tmp"),
        "filename": "backup.zip",
        "size": 1,
        "sha256": "0" * 64,
        "expires_at": backup_transfer.time.monotonic() + 60,
    }
    values.update(overrides)
    return backup_transfer.ExportSession(**values)


async def test_discard_missing_sessions_is_false(hass) -> None:
    assert await backup_transfer._discard_export(hass, "missing") is False
    assert await backup_transfer._discard_import(hass, "missing") is False


async def test_start_import_wraps_temp_file_creation_error(hass, monkeypatch) -> None:
    async def fail_create(_hass):
        raise OSError("disk unavailable")

    monkeypatch.setattr(backup_transfer, "_async_create_upload_file", fail_create)

    with pytest.raises(backup.BackupError, match="temporary backup upload file"):
        await backup_transfer._start_import(
            hass,
            "entry-1",
            "agent-1",
            {"filename": "backup.json", "size": 1},
        )


async def test_import_chunk_storage_error_discards_session(
    hass, tmp_path, monkeypatch
) -> None:
    session = _empty_import_session(tmp_path)
    backup_transfer._imports(hass)[session.session_id] = session

    async def fail_append(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(backup_transfer, "_async_append_file", fail_append)

    with pytest.raises(backup.BackupError, match="could not be stored safely"):
        await backup_transfer._import_chunk(
            hass,
            "entry-1",
            "agent-1",
            {"session_id": session.session_id, "index": 0, "data": "YQ=="},
        )

    assert session.session_id not in backup_transfer._imports(hass)
    assert not os.path.exists(session.path)


@pytest.mark.parametrize(
    ("action", "data", "expected"),
    [
        ("export_cancel", {}, False),
        ("export_cancel", {"session_id": "missing"}, False),
        ("import_cancel", {}, False),
        ("import_cancel", {"session_id": "missing"}, False),
    ],
)
async def test_command_cancel_missing_sessions(
    hass, monkeypatch, action, data, expected
) -> None:
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )

    result = await backup_transfer.async_backup_transfer_command(
        hass,
        {
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "action": action,
            "data": data,
        },
    )

    assert result == {"cancelled": expected}


async def test_command_rejects_non_object_data_and_unknown_action(
    hass, monkeypatch
) -> None:
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    message = {
        "entry_id": entry.entry_id,
        "subentry_id": subentry.subentry_id,
        "action": "unknown",
    }

    with pytest.raises(backup.BackupError, match="data must be an object"):
        await backup_transfer.async_backup_transfer_command(
            hass, {**message, "data": "not-a-dict"}
        )

    with pytest.raises(backup.BackupError, match="Unsupported"):
        await backup_transfer.async_backup_transfer_command(hass, message)


def _hass() -> SimpleNamespace:
    return SimpleNamespace(data={})


def _completed_import_session(path: str, **overrides) -> backup_transfer.ImportSession:
    values = {
        "session_id": "import-remaining",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": path,
        "filename": "backup.json",
        "expected_size": 4,
        "kind": "legacy_json",
        "expires_at": 10**12,
        "received": 4,
        "next_index": 1,
    }
    values.update(overrides)
    return backup_transfer.ImportSession(**values)


async def test_changing_preview_selection_does_not_start_a_second_archive_reader(
    hass, tmp_path, monkeypatch
):
    path = tmp_path / "partial-upload.json"
    path.write_bytes(b"data")
    session = _completed_import_session(str(path))
    backup_transfer._imports(hass)[session.session_id] = session
    entered, release = asyncio.Event(), asyncio.Event()
    selections = []

    async def load(_hass, _path, _kind, _agent, *, sections, inspect_only):
        assert inspect_only
        selections.append(sections)
        entered.set()
        if len(selections) == 1:
            await release.wait()
        return transfer.PreparedTransfer(
            source_kind="full_backup",
            mode="full",
            title="Retained archive",
            available_sections=frozenset(sections),
            created_at=None,
            integration_version=None,
        )

    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", load)

    async def inspect(sections):
        return await backup_transfer._inspect_import(
            hass,
            session.entry_id,
            session.subentry_id,
            {"session_id": session.session_id, "inspect_only": True, "sections": sections},
        )

    first_sections = [transfer.SECTION_CONFIGURATION]
    next_sections = [transfer.SECTION_KNOWLEDGE]
    try:
        with monkeypatch.context() as timeout:
            timeout.setattr(backup_transfer, "IMPORT_INSPECTION_TIMEOUT_SECONDS", 0)
            with pytest.raises(backup.BackupError, match="inspection is still running"):
                await inspect(first_sections)
            await asyncio.wait_for(entered.wait(), timeout=5)
        reader = session.preparation
        with pytest.raises(backup.BackupError, match="imports are in progress"):
            await inspect(next_sections)
        assert session.preparation is reader and not reader.done()
        assert selections == [tuple(first_sections)]
        release.set()
        await reader
        preview = await inspect(next_sections)
        assert preview["valid"] and preview["preview_token"] is None
        assert preview["available_sections"] == next_sections
        assert selections == [tuple(first_sections), tuple(next_sections)]
    finally:
        release.set()
        await asyncio.gather(*session.inspection_tasks, return_exceptions=True)


@pytest.mark.parametrize("termination", ["cancel", "timeout"])
async def test_stalled_full_inspection_holds_import_slot_until_reader_settles(
    hass, tmp_path, monkeypatch, termination
):
    """A timed-out or cancelled preview keeps the slot until its reader exits."""
    sessions = []
    if termination == "timeout":
        monkeypatch.setattr(backup_transfer, "IMPORT_INSPECTION_TIMEOUT_SECONDS", 0.05)
    for name in ("A", "B"):
        path = tmp_path / name
        path.write_bytes(b"data")
        session = _completed_import_session(str(path), session_id=name)
        backup_transfer._imports(hass)[name] = session
        sessions.append(session)
    started = asyncio.Event()
    release = asyncio.Event()
    prepared = SimpleNamespace(available_sections=["memory"])

    async def load(_hass, path, *_args, **_kwargs):
        if path == sessions[0].path:
            started.set()
            await release.wait()
        return prepared

    monkeypatch.setattr(backup_transfer, "_async_load_prepared_restore", load)
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_: (object(), object())
    )
    monkeypatch.setattr(backup_transfer, "_snapshot_revision", lambda *_args: "current")
    monkeypatch.setattr(
        transfer, "validate_section_selection", lambda *_a, **_k: frozenset({"memory"})
    )
    monkeypatch.setattr(
        transfer,
        "async_user_scope_mapping_plan",
        AsyncMock(return_value={"missing_source_user_ids": [], "resolved": {}}),
    )
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        transfer,
        "async_apply_user_scope_mappings",
        AsyncMock(side_effect=lambda value, *_: value),
    )
    monkeypatch.setattr(
        transfer,
        "async_materialize_restore",
        AsyncMock(return_value=(object(), {"selected_sections": ["memory"]})),
    )
    monkeypatch.setattr(transfer, "inspection_for_frontend", lambda _: {})

    old = asyncio.create_task(
        backup_transfer._inspect_import(hass, "entry-1", "agent-1", {"session_id": "A"})
    )
    cancel = None
    try:
        await started.wait()
        if termination == "cancel":
            cancel = asyncio.create_task(backup_transfer._discard_import(hass, "A"))
        expected = (
            "inspection was cancelled"
            if termination == "cancel"
            else "inspection is still running"
        )
        with pytest.raises(backup.BackupError, match=expected):
            await old
        monkeypatch.setattr(backup_transfer, "IMPORT_INSPECTION_TIMEOUT_SECONDS", 1)
        with pytest.raises(backup.BackupError, match="Other backup imports"):
            await backup_transfer._inspect_import(
                hass, "entry-1", "agent-1", {"session_id": "B"}
            )
        assert os.path.exists(sessions[0].path)
        if cancel is None:
            cancel = asyncio.create_task(backup_transfer._discard_import(hass, "A"))
            await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(cancel, timeout=1)
        result = await backup_transfer._inspect_import(
            hass, "entry-1", "agent-1", {"session_id": "B"}
        )
        assert result["preview_token"]
        assert backup_transfer._latest_previews(hass)[("entry-1", "agent-1")][0] == "B"
        assert not sessions[0].inspection_tasks
        assert not os.path.exists(sessions[0].path)
    finally:
        release.set()
        if cancel is not None:
            await asyncio.gather(cancel, return_exceptions=True)
        await backup_transfer._discard_import(hass, "A")
        await backup_transfer._discard_import(hass, "B")
        await asyncio.gather(old, return_exceptions=True)


def _staged_export_session(path: str, **overrides) -> backup_transfer.ExportSession:
    values = {
        "session_id": "export-remaining",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": path,
        "filename": "backup.zip",
        "size": 4,
        "sha256": "0" * 64,
        "expires_at": 10**12,
    }
    values.update(overrides)
    return backup_transfer.ExportSession(**values)


async def test_native_upload_worker_survives_timeout_without_blocking_agent(hass, tmp_path, monkeypatch):
    path = tmp_path / "upload.json"
    path.write_bytes(b"data")
    session = _completed_import_session(str(path))
    backup_transfer._imports(hass)[session.session_id] = session
    entered, release = Event(), Event()
    calls = []

    def load(path, kind):
        calls.append((path, kind))
        entered.set()
        assert release.wait(5)
        return {}

    monkeypatch.setattr(hass, "async_add_executor_job", asyncio.to_thread)
    monkeypatch.setattr(backup_transfer, "_load_uploaded_document", load)
    monkeypatch.setattr(transfer, "async_inspect_decoded_transfer", AsyncMock(return_value=object()))
    monkeypatch.setattr(transfer, "inspection_for_frontend", lambda _: {"valid": True})
    monkeypatch.setattr(backup_transfer, "IMPORT_INSPECTION_TIMEOUT_SECONDS", 0.05)
    request = {"session_id": session.session_id, "inspect_only": True}
    gate = backup_transfer.get_agent_maintenance_gate(hass, session.entry_id, session.subentry_id)
    try:
        for _ in range(3):
            with pytest.raises(backup.BackupError, match="inspection is still running"):
                await backup_transfer._inspect_import(hass, session.entry_id, session.subentry_id, request)
            assert entered.is_set()
            assert len(calls) == 1
            async with asyncio.timeout(0.5), gate.shared():
                assert not gate._writer_active
        # Let validation finish without any waiting caller. A later retry
        # retrieves the inspection result and never reparses the upload.
        inspection = session.inspection
        assert inspection is not None
        release.set()
        await asyncio.wait_for(asyncio.shield(inspection), timeout=1)
        assert session.preparation is None
        assert not session.inspection_tasks
        assert await backup_transfer._inspect_import(
            hass, session.entry_id, session.subentry_id, request
        ) == {"valid": True, "preview_token": None}
        assert session.inspection is None
        assert len(calls) == 1
        assert session.preparation is None

        # A worker that finishes after its final waiter times out also releases
        # the parsed document while keeping the upload available for another try.
        release.clear()
        monkeypatch.setattr(backup_transfer, "IMPORT_INSPECTION_TIMEOUT_SECONDS", 0.05)
        with pytest.raises(backup.BackupError, match="inspection is still running"):
            await backup_transfer._inspect_import(hass, session.entry_id, session.subentry_id, request)
        abandoned = session.preparation
        assert abandoned is not None
        release.set()
        await asyncio.wait_for(asyncio.shield(abandoned), timeout=1)
        assert session.preparation is None
        assert path.exists() and len(calls) == 2
    finally:
        release.set()
        await backup_transfer._discard_import(hass, session.session_id)
    assert not path.exists()


@pytest.mark.parametrize(
    "retirement", ["restore", "cancelled-restore", "cancelled-commit", "expiry"]
)
async def test_retired_upload_keeps_file_and_quota_until_native_reader_settles(
    hass, tmp_path, monkeypatch, retirement
):
    """Exercise upload retirement with an intentionally overlapping reader."""
    monkeypatch.setattr(backup, "_MAX_ACTIVE_IMPORTS", 2)
    path = tmp_path / "overlapping-upload.json"
    path.write_bytes(b"data")
    session = _completed_import_session(
        str(path),
        preview_token="preview",
        preview_revision="current",
        preview_sections=(transfer.SECTION_CONFIGURATION,),
    )
    backup_transfer._imports(hass)[session.session_id] = session
    backup_transfer._latest_previews(hass)[(session.entry_id, session.subentry_id)] = (
        session.session_id,
        "preview",
    )
    gate = backup_transfer.get_agent_maintenance_gate(
        hass, session.entry_id, session.subentry_id
    )
    loop = asyncio.get_running_loop()
    restore_ready, commit_release = asyncio.Event(), asyncio.Event()
    commit_started, finish_commit = asyncio.Event(), asyncio.Event()
    reader_started, reader_draining = asyncio.Event(), asyncio.Event()
    reader_release = Event()
    reads = []
    loaded = []

    def read_upload(filename, kind):
        reads.append((filename, kind))
        if len(reads) == 2:
            loop.call_soon_threadsafe(reader_started.set)
            assert reader_release.wait(10)
        loaded.append(Path(filename).read_bytes())
        return {}

    async def commit_restore(*_args, precondition, **_kwargs):
        restore_ready.set()
        await commit_release.wait()

        async def commit():
            await precondition()
            if retirement == "cancelled-commit":
                commit_started.set()
                await finish_commit.wait()
            return {"status": "restored"}

        return await _async_run_exclusive_operation(gate, commit)

    wait_owned_cleanup = backup_transfer.async_wait_owned_cleanup

    async def observe_reader_wait(task):
        if task is session.preparation:
            reader_draining.set()
        return await wait_owned_cleanup(task)

    monkeypatch.setattr(hass, "async_add_executor_job", asyncio.to_thread)
    monkeypatch.setattr(backup_transfer, "_load_uploaded_document", read_upload)
    monkeypatch.setattr(
        transfer, "async_inspect_decoded_transfer", AsyncMock(return_value=object())
    )
    monkeypatch.setattr(backup_transfer, "_snapshot_revision", lambda *_: "current")
    monkeypatch.setattr(transfer, "_current_snapshot", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        transfer,
        "async_apply_user_scope_mappings",
        AsyncMock(side_effect=lambda value, *_: value),
    )
    monkeypatch.setattr(transfer, "async_restore_transfer", commit_restore)
    monkeypatch.setattr(
        backup_transfer, "async_wait_owned_cleanup", observe_reader_wait
    )

    restore = asyncio.create_task(
        backup_transfer._restore_import(
            hass,
            SimpleNamespace(entry_id=session.entry_id),
            SimpleNamespace(subentry_id=session.subentry_id),
            {"session_id": session.session_id, "preview_token": "preview"},
        )
    )
    tasks = [restore]
    request = {"session_id": session.session_id, "inspect_only": True}
    try:
        await asyncio.wait_for(restore_ready.wait(), timeout=5)
        inspect = asyncio.create_task(
            backup_transfer._inspect_import(
                hass, session.entry_id, session.subentry_id, request
            )
        )
        tasks.append(inspect)
        await asyncio.wait_for(reader_started.wait(), timeout=5)
        preparation = session.preparation
        assert preparation is not None

        owner = restore
        if retirement == "expiry":
            session.expires_at = 0
            owner = asyncio.create_task(backup_transfer._async_cleanup_expired(hass))
            tasks.append(owner)
        else:
            commit_release.set()
        if retirement == "cancelled-commit":
            await asyncio.wait_for(commit_started.wait(), timeout=5)
            restore.cancel("first cancellation")
            await asyncio.sleep(0)
            finish_commit.set()
        waiting = asyncio.create_task(reader_draining.wait())
        tasks.append(waiting)
        done, _ = await asyncio.wait(
            {owner, waiting}, timeout=5, return_when=asyncio.FIRST_COMPLETED
        )
        assert waiting in done and owner not in done
        assert session.session_id not in backup_transfer._imports(hass)
        assert path.read_bytes() == b"data"
        assert backup_transfer._temporary_bytes(hass) == session.expected_size
        assert backup_transfer._pending(hass)[session.path].reader is preparation
        async with asyncio.timeout(5), gate.shared():
            assert not preparation.done()

        if retirement == "expiry":
            with pytest.raises(backup.BackupError, match="expired or does not exist"):
                await backup_transfer._inspect_import(
                    hass, session.entry_id, session.subentry_id, request
                )
        elif retirement in {"cancelled-restore", "cancelled-commit"}:
            if retirement == "cancelled-restore":
                restore.cancel("first cancellation")
                await asyncio.sleep(0)
            restore.cancel("second cancellation")
            await asyncio.sleep(0)
            assert not restore.done()
            assert path.exists()

        reader_release.set()
        if retirement == "expiry":
            await asyncio.wait_for(owner, timeout=5)
            commit_release.set()
            with pytest.raises(backup.BackupError, match="expired or was cancelled"):
                await asyncio.wait_for(restore, timeout=5)
        elif retirement in {"cancelled-restore", "cancelled-commit"}:
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                await asyncio.wait_for(restore, timeout=5)
        else:
            assert await asyncio.wait_for(restore, timeout=5) == {"status": "restored"}
        with pytest.raises(backup.BackupError, match="inspection was cancelled"):
            await asyncio.wait_for(inspect, timeout=5)
        assert len(reads) == 2
        assert loaded == [b"data", b"data"]
        assert not path.exists()
        assert backup_transfer._temporary_bytes(hass) == 0
    finally:
        commit_release.set()
        finish_commit.set()
        reader_release.set()
        reader_draining.set()
        await asyncio.gather(*tasks, return_exceptions=True)


class _Exclusive:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_args):
        return False


async def test_start_export_preserves_expected_backup_error(monkeypatch):
    """Known archive validation errors are not replaced by the generic wrapper."""
    hass = _hass()
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    gate = SimpleNamespace(exclusive=lambda: _Exclusive())
    expected = backup.BackupError("specific archive failure")

    monkeypatch.setattr(
        backup_transfer, "get_agent_maintenance_gate", lambda *_args: gate
    )
    monkeypatch.setattr(
        backup, "async_collect_backup_snapshot", AsyncMock(return_value={"ok": True})
    )
    monkeypatch.setattr(
        backup_transfer,
        "_async_build_archive_file",
        AsyncMock(side_effect=expected),
    )

    with pytest.raises(backup.BackupError) as raised:
        await backup_transfer._start_export(hass, entry, subentry)

    assert raised.value is expected


async def test_start_export_registry_failure_removes_built_archive(monkeypatch):
    """A finished archive cannot be orphaned if session registration fails."""
    hass = _hass()
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    gate = SimpleNamespace(exclusive=lambda: _Exclusive())
    remove = AsyncMock()
    monkeypatch.setattr(backup_transfer, "_async_cleanup_expired", AsyncMock())
    monkeypatch.setattr(
        backup_transfer, "_ensure_session_capacity", lambda *_args: None
    )
    monkeypatch.setattr(
        backup_transfer, "get_agent_maintenance_gate", lambda *_args: gate
    )
    monkeypatch.setattr(
        backup, "async_collect_backup_snapshot", AsyncMock(return_value={"ok": True})
    )
    monkeypatch.setattr(
        backup_transfer,
        "_async_build_archive_file",
        AsyncMock(
            return_value={
                "path": "/tmp/built-backup.zip",
                "filename": "backup.zip",
                "size": 4,
                "sha256": "0" * 64,
                "crc32": 0,
                "uncompressed_size": 8,
            }
        ),
    )
    monkeypatch.setattr(backup_transfer, "_async_remove_path", remove)

    calls = 0

    class FailingRegistration:
        async def __aenter__(self):
            raise RuntimeError("registry failed")

        async def __aexit__(self, *_args):
            return False

    def registry_lock(_hass):
        nonlocal calls
        calls += 1
        return asyncio.Lock() if calls == 1 else FailingRegistration()

    monkeypatch.setattr(backup_transfer, "_registry_lock", registry_lock)

    with pytest.raises(RuntimeError, match="registry failed"):
        await backup_transfer._start_export(hass, entry, subentry)

    remove.assert_awaited_once_with(hass, "/tmp/built-backup.zip")


async def test_export_chunk_wraps_staged_file_oserror(monkeypatch):
    """A disappearing staged archive is reported as a bounded backup error."""
    hass = _hass()
    session = _staged_export_session("/missing/archive.zip")
    backup_transfer._exports(hass)[session.session_id] = session
    hass.async_add_executor_job = AsyncMock(side_effect=OSError("gone"))
    monkeypatch.setattr(backup_transfer, "_async_cleanup_expired", AsyncMock())
    monkeypatch.setattr(backup_transfer, "async_call_later", lambda *args: lambda: None)

    with pytest.raises(
        backup.BackupError, match="staged backup archive is unavailable"
    ):
        await backup_transfer._export_chunk(
            hass,
            "entry-1",
            "agent-1",
            {"session_id": session.session_id, "index": 0},
        )


async def test_start_import_registry_failure_removes_upload_file(monkeypatch):
    """A newly-created upload file is removed if its session cannot be registered."""
    hass = _hass()
    remove = AsyncMock()
    monkeypatch.setattr(backup_transfer, "_async_cleanup_expired", AsyncMock())
    monkeypatch.setattr(
        backup_transfer, "_ensure_session_capacity", lambda *_args: None
    )
    monkeypatch.setattr(
        backup_transfer,
        "_async_create_upload_file",
        AsyncMock(return_value="/tmp/new-upload"),
    )
    monkeypatch.setattr(backup_transfer, "_async_remove_path", remove)

    calls = 0

    class FailingRegistration:
        async def __aenter__(self):
            raise RuntimeError("registry failed")

        async def __aexit__(self, *_args):
            return False

    def registry_lock(_hass):
        nonlocal calls
        calls += 1
        return asyncio.Lock() if calls == 1 else FailingRegistration()

    monkeypatch.setattr(backup_transfer, "_registry_lock", registry_lock)

    with pytest.raises(RuntimeError, match="registry failed"):
        await backup_transfer._start_import(
            hass,
            "entry-1",
            "agent-1",
            {"filename": "backup.json", "size": 4},
        )

    remove.assert_awaited_once_with(hass, "/tmp/new-upload")


async def test_inspect_import_rejects_session_removed_while_waiting_for_lock(
    monkeypatch,
):
    """Inspection re-checks ownership of the session after acquiring its lock."""
    hass = _hass()
    session = _completed_import_session("/tmp/upload")
    backup_transfer._imports(hass)[session.session_id] = session
    monkeypatch.setattr(backup_transfer, "_async_cleanup_expired", AsyncMock())

    class RemovingLock:
        async def __aenter__(self):
            backup_transfer._imports(hass).pop(session.session_id, None)

        async def __aexit__(self, *_args):
            return False

    session.lock = RemovingLock()

    with pytest.raises(backup.BackupError, match="expired or was cancelled"):
        await backup_transfer._inspect_import(
            hass,
            "entry-1",
            "agent-1",
            {"session_id": session.session_id},
        )


async def test_import_cancel_checks_identity_and_non_string_is_noop(monkeypatch):
    """Import cancellation cannot delete another agent's session."""
    hass = _hass()
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    monkeypatch.setattr(backup_transfer, "_async_cleanup_expired", AsyncMock())
    session = _completed_import_session("/tmp/upload", subentry_id="agent-other")
    backup_transfer._imports(hass)[session.session_id] = session

    with pytest.raises(backup.BackupError, match="does not belong to this agent"):
        await backup_transfer.async_backup_transfer_command(
            hass,
            {
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
                "action": "import_cancel",
                "data": {"session_id": session.session_id},
            },
        )

    result = await backup_transfer.async_backup_transfer_command(
        hass,
        {
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "action": "import_cancel",
            "data": {"session_id": None},
        },
    )
    assert result == {"cancelled": False}
    assert session.session_id in backup_transfer._imports(hass)


def _import_session(path: str, **overrides) -> backup_transfer.ImportSession:
    values = {
        "session_id": "import-1",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": path,
        "filename": "backup.json",
        "expected_size": 4,
        "kind": "legacy_json",
        "expires_at": 10**12,
        "received": 4,
        "next_index": 1,
    }
    values.update(overrides)
    return backup_transfer.ImportSession(**values)


def _export_session(path: str, **overrides) -> backup_transfer.ExportSession:
    values = {
        "session_id": "export-1",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "path": path,
        "filename": "backup.zip",
        "size": 4,
        "sha256": "0" * 64,
        "expires_at": 10**12,
    }
    values.update(overrides)
    return backup_transfer.ExportSession(**values)


async def test_start_export_wraps_unexpected_archive_builder_error(hass, monkeypatch):
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    gate = SimpleNamespace(exclusive=MagicMock())

    class Exclusive:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *_args):
            return False

    gate.exclusive.return_value = Exclusive()
    monkeypatch.setattr(
        backup_transfer, "get_agent_maintenance_gate", lambda *_args: gate
    )
    monkeypatch.setattr(
        backup,
        "async_collect_backup_snapshot",
        AsyncMock(return_value={"snapshot": True}),
    )
    monkeypatch.setattr(
        backup_transfer,
        "_async_build_archive_file",
        AsyncMock(side_effect=RuntimeError("builder failed")),
    )

    with pytest.raises(backup.BackupError, match="could not be created safely"):
        await backup_transfer._start_export(hass, entry, subentry)


async def test_take_completed_import_rejects_session_removed_during_lock(
    hass, tmp_path, monkeypatch
):
    path = tmp_path / "upload"
    path.write_bytes(b"data")
    session = _import_session(str(path))
    backup_transfer._imports(hass)[session.session_id] = session

    class RemovingLock:
        async def __aenter__(self):
            backup_transfer._imports(hass).pop(session.session_id, None)

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(backup_transfer, "_registry_lock", lambda _hass: RemovingLock())
    with pytest.raises(backup.BackupError, match="expired or was cancelled"):
        await backup_transfer._take_completed_import(
            hass, session.session_id, "entry-1", "agent-1"
        )


async def test_take_completed_import_rechecks_completion_under_lock(
    hass, tmp_path, monkeypatch
):
    path = tmp_path / "upload"
    path.write_bytes(b"data")
    session = _import_session(str(path))
    backup_transfer._imports(hass)[session.session_id] = session

    class MutatingLock:
        async def __aenter__(self):
            session.received = 3

        async def __aexit__(self, *_args):
            return False

    monkeypatch.setattr(backup_transfer, "_registry_lock", lambda _hass: MutatingLock())
    with pytest.raises(backup.BackupError, match="upload is incomplete"):
        await backup_transfer._take_completed_import(
            hass, session.session_id, "entry-1", "agent-1"
        )


@pytest.mark.parametrize(
    ("action", "target"),
    [
        ("export_start", "export_start"),
        ("export_chunk", "export_chunk"),
        ("import_start", "import_start"),
        ("import_chunk", "import_chunk"),
        ("import_inspect", "import_inspect"),
        ("import_restore", "import_restore"),
    ],
)
async def test_command_dispatches_each_transfer_action(
    hass, monkeypatch, action, target
):
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    result = {"target": target}

    name = {
        "export_start": "_start_export",
        "export_chunk": "_export_chunk",
        "import_start": "_start_import",
        "import_chunk": "_import_chunk",
        "import_inspect": "_inspect_import",
        "import_restore": "_restore_import",
    }[action]
    mocked = AsyncMock(return_value=result)
    monkeypatch.setattr(backup_transfer, name, mocked)

    actual = await backup_transfer.async_backup_transfer_command(
        hass,
        {
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "action": action,
            "data": {"marker": True},
        },
    )
    assert actual == result
    mocked.assert_awaited_once()


async def test_command_cancel_enforces_owner_before_deleting(
    hass, tmp_path, monkeypatch
):
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    monkeypatch.setattr(
        backup_transfer, "_resolve_agent", lambda *_args: (entry, subentry)
    )
    path = tmp_path / "export"
    path.write_bytes(b"data")
    session = _export_session(str(path), subentry_id="agent-other")
    backup_transfer._exports(hass)[session.session_id] = session

    with pytest.raises(backup.BackupError, match="does not belong to this agent"):
        await backup_transfer.async_backup_transfer_command(
            hass,
            {
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
                "action": "export_cancel",
                "data": {"session_id": session.session_id},
            },
        )
    assert session.session_id in backup_transfer._exports(hass)


async def test_websocket_translates_expected_error_and_returns_success(
    hass, monkeypatch
):
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=True, id="admin"),
        send_error=MagicMock(),
        send_result=MagicMock(),
    )
    message = {
        "id": 7,
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "action": "noop",
    }
    scheduled: list[asyncio.Task] = []

    def create_background_task(coro, *_args, **_kwargs):
        task = asyncio.create_task(coro)
        scheduled.append(task)
        return task

    hass.async_create_background_task.side_effect = create_background_task

    monkeypatch.setattr(
        backup_transfer,
        "async_backup_transfer_command",
        AsyncMock(side_effect=backup.BackupError("bad request")),
    )
    backup_transfer.websocket_backup_transfer(hass, connection, message)
    await scheduled.pop()
    connection.send_error.assert_called_once_with(7, "invalid_request", "bad request")
    connection.send_result.assert_not_called()

    connection.send_error.reset_mock()
    monkeypatch.setattr(
        backup_transfer,
        "async_backup_transfer_command",
        AsyncMock(
            side_effect=backup_transfer._InspectionPending("reader is still active")
        ),
    )
    backup_transfer.websocket_backup_transfer(hass, connection, message)
    await scheduled.pop()
    connection.send_error.assert_called_once_with(
        7, "inspection_pending", "reader is still active"
    )
    connection.send_result.assert_not_called()

    connection.send_error.reset_mock()
    monkeypatch.setattr(
        backup_transfer,
        "async_backup_transfer_command",
        AsyncMock(return_value={"ok": True}),
    )
    backup_transfer.websocket_backup_transfer(hass, connection, message)
    await scheduled.pop()
    connection.send_result.assert_called_once_with(7, {"ok": True})
    connection.send_error.assert_not_called()


async def test_cleanup_all_detaches_and_deletes_export_and_import(hass, tmp_path):
    export_path = tmp_path / "export"
    import_path = tmp_path / "import"
    export_path.write_bytes(b"data")
    import_path.write_bytes(b"data")
    export = _export_session(str(export_path))
    imported = _import_session(str(import_path))
    backup_transfer._exports(hass)[export.session_id] = export
    backup_transfer._imports(hass)[imported.session_id] = imported

    await backup_transfer._async_cleanup_all(hass)

    assert backup_transfer._exports(hass) == {}
    assert backup_transfer._imports(hass) == {}
    assert not export_path.exists()
    assert not import_path.exists()
