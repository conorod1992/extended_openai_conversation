"""Archive export cleans staging after a token exceeds its serialized budget."""

from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_input,
    backup_transfer,
)
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    mark_mutation_failure,
)
from tests.test_backup import _document


def test_wire_token_rejection_removes_partly_written_archive(tmp_path, monkeypatch):
    snapshot = _document()
    token_limit = 16_384
    snapshot["agent"]["config"]["prompt"] = "Practice line\n" * 10 + "\t" * 9000
    monkeypatch.setattr(backup_input, "MAX_TOKEN_BYTES", token_limit)
    created = []
    mkstemp = backup_transfer.tempfile.mkstemp

    def observe(*args, **kwargs):
        fd, path = mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(backup_transfer.tempfile, "mkstemp", observe)
    with pytest.raises(backup.BackupError, match="oversized JSON token"):
        backup_transfer._build_archive_file(snapshot, str(tmp_path))
    assert len(created) == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("outcome_reported", [False, True])
async def test_backup_websocket_only_translates_io_errors_with_known_outcome(
    hass, monkeypatch, outcome_reported
):
    fault = OSError("storage temporarily unavailable at /private/backup/alex.json")
    if outcome_reported:
        mark_mutation_failure(fault, "rejected")
    command = AsyncMock(side_effect=fault)
    monkeypatch.setattr(backup_transfer, "async_backup_transfer_command", command)
    connection = SimpleNamespace(
        user=SimpleNamespace(id="admin", is_admin=True),
        send_error=Mock(),
        send_result=Mock(),
    )
    message = {"id": 13, "action": "import_restore"}
    handler = unwrap(backup_transfer.websocket_backup_transfer)
    if outcome_reported:
        await handler(hass, connection, message)
        connection.send_error.assert_called_once_with(
            13,
            "eoai_mutation_rejected",
            "Storage operation failed. Reload and check what was saved before retrying.",
        )
        assert "/private/" not in str(connection.send_error.call_args)
    else:
        with pytest.raises(OSError) as error:
            await handler(hass, connection, message)
        assert error.value is fault
        connection.send_error.assert_not_called()
    command.assert_awaited_once_with(hass, message)
    connection.send_result.assert_not_called()
