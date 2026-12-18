"""Verify recovery against racing owners and incomplete storage acknowledgements."""

from io import BytesIO
import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    restore_disk,
    restore_recovery,
    skill_transactions,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    PROVIDER_RESTORE_OWNERS,
)
from tests.restore_participants import participants
from tests.test_skill_transactions import _legacy_download


@pytest.mark.parametrize("split", range(1, 7))
@pytest.mark.parametrize("valid", [False, True])
def test_multiblock_journal_escape_survives_every_split(split, valid):
    """Retain the strict decoder past the block that detected a surrogate."""
    prefix = b'{"value":"'
    padding = b"a" * (256 * 1024 - len(prefix) - split)
    escape = b"\\ud83d\\udfe2" if valid else b"\\ud83d"
    payload = prefix + padding + escape + b"b" * (256 * 1024) + b'"}'
    if valid:
        assert restore_disk.read_large_journal(BytesIO(payload)) == json.loads(payload)
    else:
        with pytest.raises(ValueError, match="Invalid"):
            restore_disk.read_large_journal(BytesIO(payload))


@pytest.mark.skipif(os.name != "posix", reason="Directory fsync needs POSIX")
def test_failed_directory_sync_after_replace_preserves_the_visible_generation(
    tmp_path, monkeypatch
):
    """A missing durability acknowledgement is not proof of rollback."""
    path = tmp_path / "archive"
    store = SimpleNamespace(
        path=str(path),
        key=path.name,
        version=1,
        minor_version=1,
        _read_only=False,
        _load_empty=False,
    )
    before, after = {"turns": ["old"]}, {"turns": ["new"]}
    restore_disk.write_verified_store(store, before, max_bytes=1024)
    fsync = os.fsync

    def reject_directory(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("Unconfirmed directory sync")
        fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", reject_directory)
        with pytest.raises(OSError, match="Unconfirmed directory sync"):
            restore_disk.write_verified_store(store, after, max_bytes=1024)
    assert json.loads(path.read_bytes())["data"] == after
    assert not path.with_name(path.name + restore_disk.RESTORE_STAGING_SUFFIX).exists()
    restore_disk.write_verified_store(store, after, max_bytes=1024)
    assert json.loads(path.read_bytes())["data"] == after


def test_disappearing_download_record_never_authorizes_removing_staging(
    tmp_path, monkeypatch
):
    root, installed = tmp_path / ".staging", tmp_path / "installed"
    directory, record = _legacy_download(root)
    partial = directory / "unfinished"
    partial.write_bytes(b"partial")
    original_open = os.open

    def lose_record(path, flags, *args, **kwargs):
        if path == record:
            record.unlink()
        return original_open(path, flags, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", lose_record)
        skill_transactions.recover_transactions(root, installed)
    assert not record.exists()
    skill_transactions.recover_transactions(root, installed)
    assert partial.read_bytes() == b"partial"


@pytest.mark.parametrize("state", ["deleted", "replacement", "same", "failed"])
async def test_deleted_provider_recovery_can_only_release_its_own_claim(
    hass, monkeypatch, state
):
    entry = SimpleNamespace(entry_id="entry", subentries={})
    gate = get_agent_maintenance_gate(hass, "entry", "agent")
    owners = hass.data[PROVIDER_RESTORE_OWNERS] = {"entry": "agent", "other": "sibling"}
    if state == "deleted":
        gate.deleted = True
        owners.pop("entry")

    async def settle(*_args):
        assert gate.owns_exclusive()
        if state == "replacement":
            owners["entry"] = "next"
        if state == "failed":
            raise OSError("Cannot verify recovery")

    repair = AsyncMock(side_effect=settle)
    monkeypatch.setattr(restore_recovery, "async_settle_deleted_agent_provider", repair)
    operation = restore_recovery._async_recover_deleted_provider_owner(
        hass, entry, "agent"
    )
    if state == "failed":
        with pytest.raises(OSError, match="Cannot verify recovery"):
            await operation
    else:
        await operation
    assert repair.await_count == int(state != "deleted")
    expected = {"other": "sibling"}
    if state in ("replacement", "failed"):
        expected["entry"] = "next" if state == "replacement" else "agent"
    assert owners == expected
    assert not gate.owns_exclusive()


@pytest.mark.parametrize("health_update_fails", [False, True])
def test_restored_manager_health_clears_only_the_recovered_warning(
    hass, monkeypatch, health_update_fails, caplog
):
    key = ("entry", "agent")
    archive = SimpleNamespace(
        initialized=True, needs_storage_repair=False, read_available=True
    )
    warnings = {"archive": "archive failure", "knowledge": "unrelated"}
    hass.data[restore_recovery.SUBSYSTEM_STATUS_KEY] = {
        key: {"archive": {"status": "failed"}}
    }
    setter = Mock(side_effect=OSError("private body") if health_update_fails else None)
    agent = SimpleNamespace(
        _archive=archive,
        _set_subsystem_status=setter,
        _eoai_optional_failure_logs=warnings,
    )
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: agent)
    prepared = SimpleNamespace(
        config={"archive_enabled": True, "archive_model_search_enabled": False},
        restores=lambda section: section == "archive",
    )
    restore_recovery._reconcile_restored_subsystem_health(
        hass, *key, participants(archive=archive), prepared
    )
    setter.assert_called_once_with("archive", True, healthy=True)
    assert ("archive" in warnings) is health_update_fails
    assert warnings["knowledge"] == "unrelated"
    assert "private body" not in caplog.text
