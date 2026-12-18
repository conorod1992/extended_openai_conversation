"""Regression tests for bounded chunked full-backup transfer."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
from types import SimpleNamespace
import zipfile

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_maintenance,
    backup,
    backup_input,
    backup_transfer,
)
from tests.test_backup import _document


def _archive_manifest(payload: bytes) -> dict:
    return {
        "format": backup_transfer.ARCHIVE_FORMAT,
        "version": backup_transfer.ARCHIVE_VERSION,
        "payload": backup_transfer.PAYLOAD_NAME,
        "payload_bytes": len(payload),
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
    }


def _write_archive(
    path, payload: bytes, *, payload_info=None, manifest=None, extra=None
):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if payload_info is None:
            archive.writestr(backup_transfer.PAYLOAD_NAME, payload)
        else:
            archive.writestr(payload_info, payload)
        archive.writestr(
            backup_transfer.MANIFEST_NAME,
            json.dumps(
                manifest if manifest is not None else _archive_manifest(payload)
            ),
        )
        if extra is not None:
            archive.writestr(extra[0], extra[1])


@pytest.mark.parametrize(
    ("limit", "reason"),
    [
        ("compressed", "compressed safety limit"),
        ("decoded", "decoded data safety limit"),
    ],
)
def test_archive_export_removes_partial_output_on_admission_failure(
    tmp_path, monkeypatch, limit, reason
):
    if limit == "compressed":
        monkeypatch.setattr(backup_transfer, "MAX_BACKUP_ARCHIVE_BYTES", 1)
    else:
        monkeypatch.setattr(backup_input, "MAX_DECODED_BYTES", 256)
    with pytest.raises(backup.BackupError, match=reason):
        backup_transfer._build_archive_file(_document(), str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_open_archive_reader_rechecks_exact_member_count(tmp_path):
    path = tmp_path / "incomplete.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(backup_transfer.PAYLOAD_NAME, "{}")
    with (
        zipfile.ZipFile(path) as archive,
        pytest.raises(backup.BackupError, match="unexpected files"),
    ):
        backup_transfer._load_open_archive_document(archive)


async def test_archive_round_trip_uses_normal_backup_validation(hass) -> None:
    result = backup_transfer._build_archive_file(_document())
    try:
        prepared = await backup_transfer._async_load_prepared_restore(
            hass, result["path"], "archive", "agent-new"
        )
    finally:
        backup_transfer._remove_file(result["path"])

    assert prepared.title == "Jarvis"
    assert prepared.summary()["persistent_memories"] == 1
    assert prepared.summary()["usage_requests"] == 1


async def test_archive_round_trip_accepts_knowledge_above_former_limit(
    hass, tmp_path
) -> None:
    document = _document()
    original_source = document["knowledge"]["sources"][0]
    content = "文" * 100_000
    document["knowledge"]["sources"] = [
        {**original_source, "source_id": f"large-{index}", "content": content}
        for index in range(448)
    ]
    result = await asyncio.to_thread(
        backup_transfer._build_archive_file, document, str(tmp_path)
    )
    assert result["uncompressed_size"] > 128 * 1024 * 1024

    prepared = await backup_transfer._async_load_prepared_restore(
        hass, result["path"], "archive", "agent-new"
    )
    assert prepared.summary()["knowledge_sources"] == 448
    assert prepared.knowledge[-1].content == content


def test_archive_build_uses_final_writer_position(monkeypatch) -> None:
    def unexpected_getsize(_path) -> int:
        raise AssertionError("archive creation must not restat its completed output")

    monkeypatch.setattr(backup_transfer.os.path, "getsize", unexpected_getsize)
    result = backup_transfer._build_archive_file(_document())
    try:
        assert result["size"] == os.stat(result["path"]).st_size
    finally:
        backup_transfer._remove_file(result["path"])


async def test_legacy_json_import_remains_supported(hass, tmp_path) -> None:
    path = tmp_path / "old-full-backup.json"
    path.write_text(json.dumps(_document()), encoding="utf-8")

    prepared = await backup_transfer._async_load_prepared_restore(
        hass, str(path), "legacy_json", "agent-new"
    )

    assert prepared.title == "Jarvis"
    assert prepared.summary()["archive_sessions"] == 0


async def test_uploaded_template_function_tool_validates_on_event_loop(
    hass, tmp_path
) -> None:
    document = _document()
    document["agent"]["config"]["functions"] = [
        {
            "enabled": True,
            "spec": {
                "name": "render_greeting",
                "description": "Render a greeting",
                "parameters": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                },
            },
            "function": {
                "type": "template",
                "value_template": "Hello {{ name }}",
            },
        }
    ]
    document["agent"]["config"]["function_groups"] = []
    path = tmp_path / "template-tool-backup.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    prepared = await backup_transfer._async_load_prepared_restore(
        hass, str(path), "legacy_json", "agent-new"
    )

    assert prepared.title == "Jarvis"
    assert "value_template" in prepared.config["functions"]
    assert "render_greeting" in prepared.config["functions"]


@pytest.mark.parametrize("attack", ["traversal", "symlink", "extra_member"])
def test_archive_rejects_unsafe_members(tmp_path, attack) -> None:
    path = tmp_path / "unsafe.zip"
    payload = json.dumps(_document()).encode()
    if attack == "traversal":
        _write_archive(path, payload, payload_info="../backup.json")
    elif attack == "symlink":
        info = zipfile.ZipInfo(backup_transfer.PAYLOAD_NAME)
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        _write_archive(path, payload, payload_info=info)
    else:
        _write_archive(path, payload, extra=("extra.txt", b"unexpected"))

    with pytest.raises(backup.BackupError, match=r"unexpected|unsafe"):
        backup_transfer._load_archive_document(str(path))


def test_archive_rejects_invalid_manifest(tmp_path) -> None:
    path = tmp_path / "bad-manifest.zip"
    payload = json.dumps(_document()).encode()
    _write_archive(path, payload, manifest={"format": "wrong"})

    with pytest.raises(backup.BackupError, match="manifest"):
        backup_transfer._load_archive_document(str(path))


def test_archive_rejects_uncompressed_bomb_before_extraction(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "bomb.zip"
    payload = b"x" * 1024
    _write_archive(path, payload)
    monkeypatch.setattr(backup_transfer, "MAX_BACKUP_UNCOMPRESSED_BYTES", 64)

    with pytest.raises(backup.BackupError, match="uncompressed"):
        backup_transfer._load_archive_document(str(path))


async def test_import_requires_ordered_complete_chunks(hass, monkeypatch) -> None:
    monkeypatch.setattr(backup_transfer, "BACKUP_CHUNK_BYTES", 4)
    session = await backup_transfer._start_import(
        hass,
        "entry-1",
        "agent-1",
        {"filename": "backup.json", "size": 8},
    )
    session_id = session["session_id"]
    try:
        first = await backup_transfer._import_chunk(
            hass,
            "entry-1",
            "agent-1",
            {
                "session_id": session_id,
                "index": 0,
                "data": base64.b64encode(b"abcd").decode(),
            },
        )
        assert first["received"] == 4
        assert first["complete"] is False

        with pytest.raises(backup.BackupError, match="Expected backup chunk 1"):
            await backup_transfer._import_chunk(
                hass,
                "entry-1",
                "agent-1",
                {
                    "session_id": session_id,
                    "index": 2,
                    "data": base64.b64encode(b"efgh").decode(),
                },
            )
        with pytest.raises(backup.BackupError, match="incomplete"):
            backup_transfer._completed_import(hass, session_id, "entry-1", "agent-1")

        second = await backup_transfer._import_chunk(
            hass,
            "entry-1",
            "agent-1",
            {
                "session_id": session_id,
                "index": 1,
                "data": base64.b64encode(b"efgh").decode(),
            },
        )
        assert second["received"] == 8
        assert second["complete"] is True
        assert os.path.getsize(backup_transfer._imports(hass)[session_id].path) == 8
    finally:
        await backup_transfer._discard_import(hass, session_id)


async def test_cancelled_import_chunk_discards_partial_session(
    hass, monkeypatch
) -> None:
    session = await backup_transfer._start_import(
        hass,
        "entry-1",
        "agent-1",
        {"filename": "backup.json", "size": 4},
    )
    session_id = session["session_id"]
    path = backup_transfer._imports(hass)[session_id].path

    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(backup_transfer, "_async_append_file", cancelled)

    with pytest.raises(asyncio.CancelledError):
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

    assert session_id not in backup_transfer._imports(hass)
    assert not os.path.exists(path)


async def test_export_releases_snapshot_gate_before_compression(
    hass, monkeypatch, tmp_path
) -> None:
    entry = SimpleNamespace(entry_id="entry-1")
    subentry = SimpleNamespace(subentry_id="agent-1")
    gate = agent_maintenance.get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    )
    collection_started = asyncio.Event()
    finish_collection = asyncio.Event()
    shared_entered = asyncio.Event()
    compression_started = asyncio.Event()
    archive_path = tmp_path / "export.zip"
    archive_path.write_bytes(b"archive")

    async def collect(*_args, **_kwargs):
        assert gate._writer_active is True
        collection_started.set()
        await finish_collection.wait()
        return _document()

    async def build(_hass, _snapshot):
        assert gate._writer_active is False
        compression_started.set()
        return {
            "path": str(archive_path),
            "filename": "agent.zip",
            "size": archive_path.stat().st_size,
            "sha256": "0" * 64,
            "crc32": 0,
            "uncompressed_size": 100,
        }

    monkeypatch.setattr(backup, "async_collect_backup_snapshot", collect)
    monkeypatch.setattr(backup_transfer, "_async_build_archive_file", build)

    async def ordinary_mutation() -> None:
        async with gate.shared():
            shared_entered.set()

    export_task = asyncio.create_task(
        backup_transfer._start_export(hass, entry, subentry)
    )
    await collection_started.wait()
    mutation_task = asyncio.create_task(ordinary_mutation())
    await asyncio.sleep(0)
    assert not shared_entered.is_set()

    finish_collection.set()
    result = await export_task
    await mutation_task

    assert compression_started.is_set()
    assert shared_entered.is_set()
    assert result["chunk_count"] == 1
    await backup_transfer._discard_export(hass, result["session_id"])


def test_compressible_payload_still_obeys_uncompressed_admission_limit(
    tmp_path, monkeypatch
):
    path = tmp_path / "large.zip"
    _write_archive(path, b'"' + b"x" * 8192 + b'"')
    assert path.stat().st_size < 1024
    monkeypatch.setattr(backup_transfer, "MAX_BACKUP_UNCOMPRESSED_BYTES", 1024)
    with pytest.raises(backup.BackupError, match="uncompressed safety limit"):
        backup_transfer._load_archive_document(str(path))


def test_grouped_inspection_failure_releases_nested_frame_locals():
    import weakref

    class Payload:
        pass

    retained = []

    def inspect_member():
        payload = Payload()
        retained.append(weakref.ref(payload))
        raise ValueError("invalid member")

    failures = []
    for _ in range(2):
        try:
            inspect_member()
        except ValueError as error:
            failures.append(error)
    group = ExceptionGroup(
        "inspection", [failures[0], ExceptionGroup("nested", failures)]
    )
    assert all(ref() is not None for ref in retained)
    backup_transfer._release_inspection_traceback(group)
    assert all(ref() is None for ref in retained)
    assert str(failures[0]) == "invalid member"
