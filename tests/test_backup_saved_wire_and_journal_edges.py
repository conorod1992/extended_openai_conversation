"""Check backup wire admission and journal limits before accepting persisted data."""

from io import BytesIO

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer,
    restore_disk,
    transfer,
)
from tests.test_backup import _document


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ({"opaque"}, "Sets are not JSON values"),
        ("damaged\ud800text", "malformed Unicode"),
        (b"opaque", "cannot be encoded as JSON"),
    ],
)
def test_archive_export_rejects_non_wire_values_before_staging(
    tmp_path, value, message
):
    document = _document()
    document["unexpected_legacy_metadata"] = value
    with pytest.raises(backup.BackupError, match=message):
        backup_transfer._build_archive_file(document, str(tmp_path))
    assert list(tmp_path.iterdir()) == []


async def test_legacy_full_backup_import_rejects_a_configuration_document():
    with pytest.raises(
        backup.BackupError,
        match="This file is not an Extended OpenAI Conversation backup",
    ):
        await transfer.async_inspect_legacy_management_backup(
            {"format": "extended_openai_conversation.configuration"}, "assistant"
        )


@pytest.mark.parametrize("leading_record", [None, "old record", 42])
def test_large_journal_estimator_leaves_malformed_rows_for_validation(
    monkeypatch, leading_record
):
    monkeypatch.setattr(restore_disk, "ARCHIVE_DISK_THRESHOLD", 550)
    archive = {
        "target": {"archive": {"turns": [leading_record, {"user_text": "🌳" * 24}]}},
        "rollback": None,
    }
    assert not restore_disk.large_archive_document(archive)
    archive["target"]["archive"]["turns"][1]["user_text"] += "🌳" * 72
    assert restore_disk.large_archive_document(archive)


def test_large_journal_reader_rejects_wire_bytes_before_decoding(monkeypatch):
    payload = b'{"a":"safe"}'
    monkeypatch.setattr(restore_disk, "MAX_JOURNAL_WIRE_BYTES", len(payload))
    assert restore_disk.read_large_journal(BytesIO(payload)) == {"a": "safe"}
    with pytest.raises(ValueError, match="journal exceeds the size safety limit"):
        restore_disk.read_large_journal(BytesIO(payload + b" "))
