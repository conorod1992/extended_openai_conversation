"""Archive replay must preserve retention choices and authoritative storage."""

import asyncio
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive_runtime,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.scope import shared_scope
from tests.test_conversation_archive import _archive, _session, _turn


@pytest.mark.parametrize(
    "damage", ["invalid-month", "duplicate-month", "invalid-envelope"]
)
async def test_archive_replay_rejects_invalid_partition_index_before_writing(
    hass, damage
):
    store = archive_runtime.HomeAssistantArchiveStorage(hass, "entry", "agent")
    original_partition = {"turns": [asdict(_turn(user_text="Original turn"))]}
    await store.async_save_partition("2026-09", original_partition)
    months = {
        "invalid-month": ["2026-09", "2026-13"],
        "duplicate-month": ["2026-09", "2026-09"],
        "invalid-envelope": ["2026-09", "2026-10"],
    }[damage]
    if damage == "invalid-envelope":
        await store._partition_store("2026-10").async_save({"turns": "not a list"})
    journal = {
        "sessions": [asdict(_session())],
        "partitions": months,
        "pending_partitions": {"2026-09": {"turns": [asdict(_turn())]}},
    }
    await store.async_save_metadata(journal)
    for _ in range(2):
        archive = archive_runtime.ConversationArchive(store, "agent")
        with pytest.raises(ValueError, match="transaction is corrupted"):
            await archive.async_initialize()
        assert not archive.initialized
        assert await store.async_load_metadata() == journal
        assert await store.async_load_partition("2026-09") == original_partition


async def test_outer_archive_restore_survives_failure_to_unlink_obsolete_partition(
    hass, monkeypatch, caplog
):
    store = archive_runtime.HomeAssistantArchiveStorage(hass, "entry", "agent")
    await store.async_save_metadata(
        {
            "sessions": [asdict(_session())],
            "partitions": ["2026-09"],
        }
    )
    await store.async_save_partition("2026-09", {"turns": [asdict(_turn())]})
    obsolete = Path(store._partition_store("2026-09").path)
    archive = archive_runtime.ConversationArchive(store, "agent")
    await archive.async_initialize()
    unlink = AsyncMock(side_effect=OSError("filesystem temporarily busy"))
    monkeypatch.setattr(store, "async_remove_partition", unlink)

    async with get_agent_maintenance_gate(hass, "entry", "agent").exclusive():
        await archive.async_replace_backup([], [], disk_backed=True)
    unlink.assert_awaited_once_with("2026-09")
    assert "Unable to remove obsolete conversation archive partition" in caplog.text
    assert obsolete.exists()
    assert await store.async_load_partition("2026-09") == {"turns": []}
    restarted = archive_runtime.ConversationArchive(
        archive_runtime.HomeAssistantArchiveStorage(hass, "entry", "agent"), "agent"
    )
    await restarted.async_initialize()
    assert restarted.stats()["turn_count"] == 0
    assert await restarted.async_backup_data() == {"sessions": [], "turns": []}


async def test_restore_id_collision_cannot_attach_private_live_chat_to_imported_turns():
    archive = await _archive()
    scope = shared_scope(source="device_mapping")
    options = {
        "archive_enabled": True,
        "shared_archive_enabled": False,
        "inactivity_minutes": 30,
    }
    live = await archive.async_begin_session("active", scope, "live-chat", **options)
    await archive.async_make_private(live.session_id)
    imported = _session(session_id=live.session_id)
    imported_turn = _turn(session_id=live.session_id, user_text="Imported answer")

    await archive.async_replace_backup([imported], [imported_turn])
    active = await archive.async_begin_session("active", scope, "live-chat", **options)
    assert active.retention_state == "unretained_private"
    assert active.session_id != imported.session_id
    assert (
        await archive.async_record_turn(
            active.session_id,
            run_id="private",
            user_text="Private live turn",
            assistant_text="Private live answer",
            successful=True,
        )
        is None
    )
    backup = await archive.async_backup_data()
    assert [row["session_id"] for row in backup["sessions"]] == [imported.session_id]
    assert [row["user_text"] for row in backup["turns"]] == ["Imported answer"]


async def test_archive_retention_skips_duplicate_work_and_shutdown_drains_owned_prune(
    monkeypatch,
):
    subentry = SimpleNamespace(
        subentry_id="agent", subentry_type="conversation", data={}
    )
    entry = SimpleNamespace(entry_id="provider", subentries={"agent": subentry})
    tasks = []

    def start_task(coro, _name, *, eager_start):
        assert not eager_start
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(
            async_entries=lambda _: [entry],
            async_get_entry=lambda _: entry,
        ),
        bus=SimpleNamespace(async_listen_once=Mock(return_value=Mock())),
        async_create_background_task=start_task,
    )
    timer = Mock(return_value=Mock())
    monkeypatch.setattr(archive_runtime, "async_track_time_interval", timer)
    from custom_components.extended_openai_conversation_responses import (
        temporary_memory,
    )

    monkeypatch.setattr(
        temporary_memory, "async_expire_existing_temporary_memory", AsyncMock()
    )
    started, drained = asyncio.Event(), asyncio.Event()

    async def prune(_days):
        started.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    manager = SimpleNamespace(async_prune=AsyncMock(side_effect=prune))
    monkeypatch.setattr(
        archive_runtime, "async_get_archive", AsyncMock(return_value=manager)
    )
    archive_runtime.async_start_archive_retention(hass)
    stop = hass.bus.async_listen_once.call_args.args[1]
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        tick = timer.call_args.args[1]
        await tick(datetime.now(UTC))
        manager.async_prune.assert_awaited_once()
        stop(None)
        await asyncio.wait_for(drained.wait(), timeout=5)
        stop(None)
        timer.return_value.assert_called_once_with()
        assert archive_runtime._ARCHIVE_RETENTION not in hass.data
    finally:
        stop(None)
        await asyncio.gather(*tasks, return_exceptions=True)
