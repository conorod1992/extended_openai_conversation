"""Backup transfer races must reject cancelled sessions and stale previews."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer as bt,
    transfer,
)
from tests.test_restore_recovery import _states


def _Snapshot(config):
    return replace(_states()[0], config=config)


def _import(hass, tmp_path):
    path = tmp_path / "backup.json"
    path.write_bytes(b"{}")
    session = bt.ImportSession(
        "session",
        "entry",
        "agent",
        str(path),
        "backup.json",
        2,
        "legacy_json",
        10**12,
        received=2,
        preview_token="preview",
        preview_revision=bt._snapshot_revision(
            _Snapshot({"prompt": "original"}), (transfer.SECTION_CONFIGURATION,), {}
        ),
        preview_sections=(transfer.SECTION_CONFIGURATION,),
        preview_user_scope_mappings=(),
    )
    bt._imports(hass)[session.session_id] = session
    bt._latest_previews(hass)[("entry", "agent")] = (session.session_id, "preview")
    return session


@pytest.mark.parametrize("operation", ["export", "upload", "restore"])
async def test_transfer_cancellation_while_waiting_for_session_lock(
    hass, tmp_path, monkeypatch, operation
):
    if operation == "export":
        path = tmp_path / "export.zip"
        path.write_bytes(b"ab")
        session = bt.ExportSession(
            "session", "entry", "agent", str(path), "export.zip", 2, "0" * 64, 10**12
        )
        registry = bt._exports(hass)
        registry["session"] = session

        async def run():
            return await bt._export_chunk(
                hass, "entry", "agent", {"session_id": "session", "index": 0}
            )
    else:
        session = _import(hass, tmp_path)
        registry = bt._imports(hass)
        if operation == "upload":
            session.received = 0

            async def run():
                return await bt._import_chunk(
                    hass,
                    "entry",
                    "agent",
                    {"session_id": "session", "index": 0, "data": "e30="},
                )
        else:

            async def run():
                return await bt._restore_import(
                    hass,
                    SimpleNamespace(entry_id="entry"),
                    SimpleNamespace(subentry_id="agent"),
                    {"session_id": "session", "preview_token": "preview"},
                )

    reached = asyncio.Event()
    original = bt._require_session_identity

    def identity(*args):
        original(*args)
        reached.set()

    monkeypatch.setattr(bt, "_require_session_identity", identity)
    load = AsyncMock()
    monkeypatch.setattr(bt, "_async_load_prepared_restore", load)
    await session.lock.acquire()
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(reached.wait(), 2)
        registry.pop("session")
    finally:
        session.lock.release()
    with pytest.raises(backup.BackupError, match="expired or was cancelled"):
        await task
    load.assert_not_awaited()
    assert (
        tmp_path / ("export.zip" if operation == "export" else "backup.json")
    ).read_bytes() == (b"ab" if operation == "export" else b"{}")


async def test_export_preserves_bounded_read_error(hass, tmp_path, monkeypatch):
    session = bt.ExportSession(
        "session",
        "entry",
        "agent",
        str(tmp_path / "export.zip"),
        "export.zip",
        2,
        "0" * 64,
        10**12,
    )
    bt._exports(hass)["session"] = session
    error = backup.BackupError("staged archive changed during read")
    monkeypatch.setattr(bt, "_read_file_chunk_base64", Mock(side_effect=error))
    with pytest.raises(backup.BackupError) as caught:
        await bt._export_chunk(
            hass, "entry", "agent", {"session_id": "session", "index": 0}
        )
    assert caught.value is error


@pytest.mark.parametrize(
    "change,message",
    [
        ("sections", "restore sections changed"),
        ("section-type", "restore sections changed"),
        ("cancel-before-validation", "expired or was cancelled"),
        ("token", "preview is stale"),
        ("revision", "preview is stale"),
        ("latest", "preview is stale"),
        ("target", "target changed after preview"),
        ("cancel-during-snapshot", "expired or was cancelled"),
        ("superseded-during-snapshot", "preview is stale"),
    ],
)
async def test_restore_revalidates_preview_before_writing(
    hass, tmp_path, monkeypatch, change, message
):
    session = _import(hass, tmp_path)
    prepared = object()
    monkeypatch.setattr(
        bt, "_async_load_prepared_restore", AsyncMock(return_value=prepared)
    )
    monkeypatch.setattr(
        transfer,
        "async_apply_user_scope_mappings",
        AsyncMock(side_effect=lambda value, *_: value),
    )

    async def snapshot(*_, **_kwargs):
        if change == "cancel-during-snapshot":
            bt._imports(hass).pop("session")
        elif change == "superseded-during-snapshot":
            bt._latest_previews(hass)[("entry", "agent")] = ("other", "new-preview")
        return _Snapshot({"prompt": "changed" if change == "target" else "original"})

    monkeypatch.setattr(transfer, "_current_snapshot", snapshot)
    writes = Mock()

    async def restore(*_args, precondition, **_kwargs):
        if change == "cancel-before-validation":
            bt._imports(hass).pop("session")
        elif change == "token":
            session.preview_token = "new"
        elif change == "revision":
            session.preview_revision = None
        elif change == "latest":
            bt._latest_previews(hass)[("entry", "agent")] = (
                "new-session",
                "new-preview",
            )
        await precondition()
        writes()

    monkeypatch.setattr(transfer, "async_restore_transfer", restore)
    data = {"session_id": "session", "preview_token": "preview"}
    if change == "sections":
        data["sections"] = [transfer.SECTION_PERSISTENT_MEMORY]
    if change == "section-type":
        data["sections"] = [1]
    with pytest.raises(backup.BackupError, match=message):
        await bt._restore_import(
            hass,
            SimpleNamespace(entry_id="entry"),
            SimpleNamespace(subentry_id="agent"),
            data,
        )
    writes.assert_not_called()
    if change == "superseded-during-snapshot":
        assert bt._latest_previews(hass)[("entry", "agent")] == ("other", "new-preview")
    if change.startswith("cancel-"):
        assert not (tmp_path / "backup.json").exists()
    else:
        assert (tmp_path / "backup.json").read_bytes() == b"{}"


@pytest.mark.parametrize("missing_mapping", [False, True])
async def test_cancelled_import_cannot_publish_new_preview(
    hass, tmp_path, monkeypatch, missing_mapping
):
    session = _import(hass, tmp_path)
    prepared = SimpleNamespace(
        available_sections=(transfer.SECTION_CONFIGURATION,),
        summary=lambda: {"summary": "prepared"},
    )
    entry, subentry = (
        SimpleNamespace(entry_id="entry"),
        SimpleNamespace(subentry_id="agent"),
    )
    monkeypatch.setattr(bt, "_resolve_agent", lambda *_: (entry, subentry))
    monkeypatch.setattr(
        bt, "_async_load_prepared_restore", AsyncMock(return_value=prepared)
    )
    monkeypatch.setattr(
        transfer,
        "async_user_scope_mapping_plan",
        AsyncMock(
            return_value={
                "missing_source_user_ids": ["missing"] if missing_mapping else [],
                "resolved": {},
            }
        ),
    )
    monkeypatch.setattr(
        transfer, "async_apply_user_scope_mappings", AsyncMock(return_value=prepared)
    )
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

    async def snapshot(*_, **_kwargs):
        bt._imports(hass).pop("session")
        return _Snapshot({"prompt": "original"})

    monkeypatch.setattr(transfer, "_current_snapshot", snapshot)
    with pytest.raises(backup.BackupError, match="expired or was cancelled"):
        await bt._inspect_import(hass, "entry", "agent", {"session_id": "session"})
    assert session.preview_token == "preview"
    assert bt._latest_previews(hass)[("entry", "agent")] == ("session", "preview")


@pytest.mark.parametrize("committed", [True, False])
async def test_restore_with_failed_cleanup_never_reopens_consumed_upload(
    hass, tmp_path, monkeypatch, caplog, committed
):
    """The cleanup retry must preserve the outcome and only retry file removal."""
    session = _import(hass, tmp_path)
    source = object()
    monkeypatch.setattr(
        bt, "_async_load_prepared_restore", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(
        transfer, "async_apply_user_scope_mappings", AsyncMock(return_value=source)
    )
    monkeypatch.setattr(
        transfer,
        "_current_snapshot",
        AsyncMock(return_value=_Snapshot({"prompt": "original"})),
    )
    failure = backup.BackupError("destination refused")

    async def restore(*args, precondition, **kwargs):
        await precondition()
        if not committed:
            raise failure
        return {"status": "restored"}

    attempt = AsyncMock(side_effect=restore)
    monkeypatch.setattr(transfer, "async_restore_transfer", attempt)
    args = (
        hass,
        SimpleNamespace(entry_id="entry"),
        SimpleNamespace(subentry_id="agent"),
        {"session_id": "session", "preview_token": "preview"},
    )
    with monkeypatch.context() as fault:
        fault.setattr(
            bt, "_remove_file", Mock(side_effect=OSError("PRIVATE-STAGING-PATH"))
        )
        if committed:
            assert await bt._restore_import(*args) == {
                "status": "restored",
                "cleanup_pending": True,
            }
        else:
            with pytest.raises(backup.BackupError) as caught:
                await bt._restore_import(*args)
            assert caught.value is failure
    assert "PRIVATE-STAGING-PATH" not in caplog.text
    assert session.session_id not in bt._imports(hass)
    assert ("entry", "agent") not in bt._latest_previews(hass)
    assert session.path in bt._pending(hass)
    assert (tmp_path / "backup.json").exists()
    with pytest.raises(backup.BackupError, match="expired"):
        await bt._restore_import(*args)
    bt._pending(hass)[session.path].retry_at = 0
    await bt._async_cleanup_expired(hass)
    assert session.path not in bt._pending(hass)
    assert not (tmp_path / "backup.json").exists()
    attempt.assert_awaited_once()


async def test_replaced_inspection_cannot_erase_the_new_waiter(
    hass, tmp_path, monkeypatch
):
    """A changed choice cancels old planning while another caller awaits its replacement."""
    session = _import(hass, tmp_path)
    first, second, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def inspect(_hass, _session, data):
        calls.append(data["sections"])
        (first if len(calls) == 1 else second).set()
        await finish.wait()
        return {"selected": data["sections"]}

    monkeypatch.setattr(bt, "_inspect_import_owned", inspect)

    async def request(section):
        return await bt._inspect_import(
            hass,
            "entry",
            "agent",
            {"session_id": session.session_id, "sections": [section]},
        )

    old = asyncio.create_task(request("knowledge"))
    tasks = [old]
    try:
        await asyncio.wait_for(first.wait(), 3)
        latest = asyncio.create_task(request("configuration"))
        tasks.append(latest)
        await asyncio.wait_for(second.wait(), 3)
        with pytest.raises(backup.BackupError, match="inspection was cancelled"):
            await old
        assert session.inspection is not None and not session.inspection.done()
        matching = asyncio.create_task(request("configuration"))
        tasks.append(matching)
        await asyncio.sleep(0)
        finish.set()
        assert await latest == await matching == {"selected": ["configuration"]}
        assert calls == [["knowledge"], ["configuration"]]
        assert session.inspection is session.inspection_data is None
    finally:
        finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bt._discard_import(hass, session.session_id)


async def test_delayed_staging_scan_reclaims_only_unregistered_uploads(hass, tmp_path):
    """Retry a failed scan without removing a newly registered owner's file."""
    path = tmp_path / "extended-openai-backup-orphan.zip"
    active = tmp_path / "extended-openai-backup-active.zip"
    session = _import(hass, tmp_path)
    session.path = str(active)
    active.write_bytes(b"{}")
    path.write_bytes(b"abandoned")
    pending = bt.PendingDeletion(bt.MAX_TRANSFER_TEMP_BYTES, retry_at=10**12)
    bt._pending_scans(hass)[str(tmp_path)] = pending
    try:
        await bt._async_cleanup_expired(hass)
        assert bt._pending_scans(hass)[str(tmp_path)] is pending
        assert path.exists()
        pending.retry_at = 0
        await bt._async_cleanup_expired(hass)
        assert not path.exists()
        assert str(tmp_path) not in bt._pending_scans(hass)
        assert active.read_bytes() == b"{}"
        assert bt._imports(hass)[session.session_id] is session
    finally:
        await bt._discard_import(hass, session.session_id)
