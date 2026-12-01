"""Verify backup transport and restore preserve validation and acknowledgement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_input,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.yaml_serialization import (
    SerializedDocumentLimit,
)


def test_stream_budget_leaves_invalid_unicode_escape_to_the_json_parser():
    scanner = backup_input.JSONInputBudget()
    scanner.feed(b'{"name":"\\u0')
    scanner.feed(b'g00"}')
    assert scanner.depth == 0
    with pytest.raises(backup.BackupError, match="incomplete or corrupted"):
        backup._decode_backup_document(r'{"name":"\u0g00"}', 4096)


def test_decoded_backup_object_rejects_an_oversized_string_token(monkeypatch):
    monkeypatch.setattr(backup_input, "MAX_TOKEN_BYTES", 32)
    with pytest.raises(backup_input.BackupInputLimit, match="oversized JSON token"):
        backup_input.check_decoded_structure({"data": "a" * 64})


def test_backup_object_rejects_malformed_unicode_before_import():
    with pytest.raises(backup.BackupError, match="malformed Unicode"):
        backup._decode_backup_document({"name": "unpaired\ud800"}, 4096)


def test_private_export_reports_yaml_budget_failure(monkeypatch):
    def invalid(_snapshot):
        raise SerializedDocumentLimit("fixture depth")

    monkeypatch.setattr(backup, "encode_document", invalid)
    with pytest.raises(backup.BackupError, match="YAML safety limit"):
        backup._encode_private_export({"version": backup.PRIVATE_BACKUP_VERSION})


def test_finalized_export_reports_transport_scan_failure(monkeypatch):
    def invalid(_serialized):
        raise backup_input.BackupInputLimit("oversized JSON token")

    monkeypatch.setattr(backup, "check_json_structure", invalid)
    with pytest.raises(backup.BackupError, match="oversized JSON token"):
        backup.finalize_backup_snapshot(
            {"version": 5, "agent": {"config": {}}, "request_rules": {}}
        )


async def test_restore_forwards_confirmed_destination_references(hass, monkeypatch):
    restore = AsyncMock(return_value={"restored": True})
    reload = AsyncMock()
    monkeypatch.setattr(restore_recovery, "async_restore_backup_recoverably", restore)
    monkeypatch.setattr(restore_recovery, "async_finish_restore_reload", reload)
    entry, subentry = (
        SimpleNamespace(entry_id="entry"),
        SimpleNamespace(subentry_id="agent"),
    )
    document = {"version": 6}
    assert await backup.async_restore_backup(
        hass,
        entry,
        subentry,
        document,
        require_existing_owners=True,
        confirm_destination_references=True,
    ) == {"restored": True}
    restore.assert_awaited_once_with(
        hass,
        entry,
        subentry,
        document,
        require_existing_owners=True,
        confirm_destination_references=True,
    )
    reload.assert_awaited_once_with(hass, entry, subentry)


async def test_usage_rollback_snapshot_requires_a_durable_manager():
    with pytest.raises(RuntimeError, match="requires a durable manager"):
        await backup._snapshot_for_restore(SimpleNamespace(usage=None), object())
