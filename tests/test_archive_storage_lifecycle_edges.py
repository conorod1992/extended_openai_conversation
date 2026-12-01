"""Verify malformed Archive journals and failed background startup operations."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
    temporary_memory,
)
from tests.test_conversation_archive import FakeArchiveStorage


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        (
            "pending_partitions",
            {"not-a-month": {"turns": []}},
            "transaction is corrupted",
        ),
        (
            "pending_partitions",
            {"2026-11": {"turns": None}},
            "transaction is corrupted",
        ),
        (
            "pending_append",
            {"turn": {}, "partition_existed": 1},
            "transaction is corrupted",
        ),
        ("pending_append", [], "transaction is corrupted"),
    ],
)
async def test_corrupt_archive_journal_preserves_saved_data(field, value, message):
    storage = FakeArchiveStorage()
    storage.metadata = {field: value, "sessions": [], "partitions": [], "active": {}}
    manager = archive.ConversationArchive(storage, "agent")
    with pytest.raises(ValueError, match=message):
        await manager.async_initialize()
    assert storage.metadata[field] == value
    assert storage.metadata_save_count == storage.partition_save_count == 0


async def test_failed_after_commit_notification_does_not_undo_archive_metadata(caplog):
    storage = FakeArchiveStorage()
    manager = archive.ConversationArchive(storage, "agent")
    await manager.async_initialize()
    publish = Mock()
    notify = Mock(side_effect=OSError("private hook detail"))
    value = {"sessions": [], "partitions": []}
    await manager._async_commit_metadata(value, publish, on_durable_write=notify)
    assert storage.metadata == value
    publish.assert_called_once_with()
    notify.assert_called_once_with()
    assert "Conversation Archive write notification failed" in caplog.text
    assert "private hook detail" not in caplog.text


@pytest.mark.parametrize("agent_present", [True, False])
async def test_archive_startup_still_prunes_after_temporary_memory_failure(
    hass, monkeypatch, caplog, agent_present
):
    agent = SimpleNamespace(subentry_id="agent", subentry_type="conversation", data={})
    entry = SimpleNamespace(entry_id="entry", subentries={"agent": agent})
    hass.config_entries.async_entries.return_value = [entry]
    hass.config_entries.async_get_entry.return_value = entry if agent_present else None
    cancel_timer = Mock()
    monkeypatch.setattr(
        archive, "async_track_time_interval", Mock(return_value=cancel_timer)
    )
    expiry = AsyncMock(side_effect=OSError("expiry failed"))
    monkeypatch.setattr(
        temporary_memory, "async_expire_existing_temporary_memory", expiry
    )
    prune = AsyncMock()
    get_archive = AsyncMock(return_value=SimpleNamespace(async_prune=prune))
    monkeypatch.setattr(archive, "async_get_archive", get_archive)
    tasks = []

    def background(coro, name, **_kwargs):
        task = asyncio.create_task(coro, name=name)
        tasks.append(task)
        return task

    hass.async_create_background_task.side_effect = background
    archive.async_start_archive_retention(hass)
    try:
        await asyncio.wait_for(tasks[0], 5)
        assert (
            expiry.await_count
            == get_archive.await_count
            == prune.await_count
            == int(agent_present)
        )
        assert (
            "Startup Temporary Memory expiry failed" in caplog.text
        ) is agent_present
    finally:
        archive.async_stop_archive_retention(hass)
        await asyncio.gather(*tasks, return_exceptions=True)
    cancel_timer.assert_called_once_with()


async def test_rejected_archive_metadata_cannot_supply_a_partition_inventory(hass):
    storage = archive.HomeAssistantArchiveStorage(hass, "entry", "agent")
    storage._metadata._load_empty = True
    assert await storage.async_stored_partitions() == set()
