"""Verify Archive privacy changes and history reads at storage boundaries."""

from pathlib import Path

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from tests.test_conversation_archive import FakeArchiveStorage


async def test_failed_privacy_journal_write_keeps_the_authoritative_transcript():
    storage = FakeArchiveStorage()
    manager = archive.ConversationArchive(storage, "agent")
    await manager.async_initialize()
    session = await manager.async_begin_session(
        "satellite",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await manager.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="retained question",
        assistant_text="retained response",
        successful=True,
    )
    storage.fail_metadata_on = storage.metadata_save_count + 1
    with pytest.raises(OSError, match="metadata write failed"):
        await manager.async_make_private(session.session_id)

    restarted = archive.ConversationArchive(storage, "agent")
    await restarted.async_initialize()
    for current in (manager, restarted):
        history = await current.async_get("user:alice", session.session_id)
        assert [turn["user_text"] for turn in history["turns"]] == ["retained question"]


def test_unindexed_partition_disappearing_during_scan_is_benign(tmp_path, monkeypatch):
    partition = tmp_path / "archive.entry.agent.turns.2026-11"
    partition.write_text('{"data":{"turns":[]}}')
    original = Path.open

    def open_after_prune(path, *args, **kwargs):
        if path == partition:
            path.unlink()
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_after_prune)
    assert not archive._has_unindexed_partition_data(
        str(tmp_path / "archive.entry.agent"), "archive.entry.agent", set()
    )
    assert not partition.exists()
