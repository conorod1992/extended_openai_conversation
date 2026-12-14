"""Verify backup transport and restore preserve validation and acknowledgement."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_input,
    backup_transfer,
    restore_recovery,
    transfer,
)
from custom_components.extended_openai_conversation_responses.private_backup import (
    DecodedPrivateDocument,
)
from custom_components.extended_openai_conversation_responses.yaml_serialization import (
    SerializedDocumentLimit,
)
from tests.test_private_backup_fidelity import private_document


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


@pytest.mark.parametrize("mode", ["legacy_json", "full_zip", "custom_zip"])
@pytest.mark.parametrize("embedded", [False, True])
def test_private_exports_reject_unicode_the_importer_cannot_decode(
    tmp_path, mode, embedded
):
    snapshot = private_document()
    config = snapshot["agent"]["config"]
    config["functions"] = (
        r'[{function: {value_template: "\uD800"}}]'
        if embedded
        else [{"value": chr(0xD800)}]
    )
    if mode == "custom_zip":
        snapshot["format"] = transfer.TRANSFER_FORMAT
        snapshot["version"] = transfer.PRIVATE_TRANSFER_VERSION
        snapshot["mode"] = "custom"
        snapshot["sections"] = {"configuration": snapshot["agent"].pop("config")}

    with pytest.raises(backup.BackupError, match="malformed Unicode"):
        if mode == "legacy_json":
            backup.finalize_backup_snapshot(snapshot)
        else:
            backup_transfer._build_archive_file(snapshot, str(tmp_path))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("value", [float("nan"), {"1": "one", 1: "two"}])
def test_wire_rejects_nonfinite_json_and_ambiguous_object_keys(tmp_path, value):
    snapshot = private_document()
    snapshot["knowledge"]["payload"] = value
    for export in (
        backup.finalize_backup_snapshot,
        lambda doc: backup_transfer._build_archive_file(doc, str(tmp_path)),
    ):
        with pytest.raises(backup.BackupError, match="JSON"):
            export(snapshot)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("legacy", [False, True])
async def test_live_export_rejects_invalid_backup_section_before_publication(
    hass, monkeypatch, legacy
):
    snapshot = DecodedPrivateDocument(private_document())
    snapshot["knowledge"]["sources"] = "not a source collection"
    entry, agent = (
        SimpleNamespace(entry_id="entry"),
        SimpleNamespace(subentry_id="agent"),
    )
    monkeypatch.setattr(
        backup, "async_collect_backup_snapshot", AsyncMock(return_value=snapshot)
    )
    build = AsyncMock()
    monkeypatch.setattr(backup_transfer, "_async_build_archive_file", build)
    with pytest.raises(backup.BackupError, match="incomplete or corrupted"):
        if legacy:
            await backup.async_create_backup(hass, entry, agent)
        else:
            await backup_transfer._start_export(hass, entry, agent)
    build.assert_not_awaited()
    assert not backup_transfer._exports(hass)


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


async def test_reinspection_keeps_validated_private_journal_fields_opaque():
    """Journal recovery may revisit a source with already decoded private fields."""
    source = DecodedPrivateDocument(private_document())
    prepared = await backup.async_inspect_backup(
        source, "restored", private_journal=True
    )
    again = await backup.async_inspect_backup(
        prepared, "restored", private_journal=True
    )
    assert again is prepared
    assert again.config == source["agent"]["config"]
    assert [rule["id"] for rule in again.request_rules["rules"]] == ["good-night"]


def test_incomplete_private_export_does_not_fall_back_to_unencoded_data():
    snapshot = private_document()
    del snapshot["request_rules"]
    with pytest.raises(backup.BackupError, match="could not be encoded") as error:
        backup.finalize_backup_snapshot(snapshot)
    assert "opaque" not in str(error.value)
