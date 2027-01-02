"""Tests for scoped archive search, privacy, deletion, and session stability."""

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from functools import partial
import gc
import sys
from threading import get_ident
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive_module,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    MAX_SEARCH_LIMIT,
    MAX_SEARCH_OFFSET,
    MAX_TEXT_LENGTH,
    ArchiveSession,
    ArchiveTurn,
    ConversationArchive,
    HomeAssistantArchiveStorage,
    _clean_text,
    _excerpt,
    _parse_time,
    _search_archive_snapshot,
    _stem,
    _title,
    _tokens,
    archive_session_inactive,
    archive_tools,
    async_get_archive,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    archive_search_page,
)
from custom_components.extended_openai_conversation_responses.scope import (
    shared_scope,
    unretained_scope,
    user_scope,
)
from homeassistant.util import dt as dt_util


UTC_OVERFLOW_TIMESTAMPS = (
    "0001-01-01T00:00:00+01:00",
    "9999-12-31T23:59:59-01:00",
)


class FakeArchiveStorage:
    def __init__(self):
        self.metadata = None
        self.partitions = {}
        self.metadata_save_count = 0
        self.fail_metadata_on = None
        self.partition_save_count = 0
        self.fail_partition_on = None

    async def async_load_metadata(self):
        return deepcopy(self.metadata)

    async def async_save_metadata(self, data):
        self.metadata_save_count += 1
        if self.metadata_save_count == self.fail_metadata_on:
            raise OSError("metadata write failed")
        self.metadata = deepcopy(data)

    async def async_load_partition(self, partition):
        return deepcopy(self.partitions.get(partition))

    async def async_save_partition(self, partition, data):
        self.partition_save_count += 1
        if self.partition_save_count == self.fail_partition_on:
            raise OSError("partition write failed")
        self.partitions[partition] = deepcopy(data)


async def _archive():
    archive = ConversationArchive(FakeArchiveStorage(), "agent-1")
    await archive.async_initialize()
    return archive


@pytest.mark.parametrize("acknowledged", [True, False])
async def test_cancelled_session_write_notifies_only_after_durable_acknowledgement(
    acknowledged,
):
    archive = await _archive()
    saving, finish = asyncio.Event(), asyncio.Event()
    notified = []
    original_save = archive._storage.async_save_metadata

    async def save(data):
        saving.set()
        await finish.wait()
        await original_save(data)
        if not acknowledged:
            raise OSError("acknowledgement lost")

    archive._storage.async_save_metadata = save
    task = asyncio.create_task(
        archive.async_begin_session(
            "session-key",
            user_scope("alice", source="test"),
            "conversation",
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
            on_durable_write=lambda: notified.append(archive._active["session-key"]),
        )
    )
    try:
        await asyncio.wait_for(saving.wait(), 2)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)

    assert len(archive._active) == 1
    assert notified == (list(archive._active.values()) if acknowledged else [])


async def test_expiry_hides_transcripts_before_prune_and_uses_latest_turn_after_restart(
    monkeypatch,
):
    now = datetime(2026, 7, 1, tzinfo=dt_util.UTC)
    newest = now
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    storage = FakeArchiveStorage()
    days = 365
    archive = ConversationArchive(storage, "agent-1", retention_days=lambda: days)
    await archive.async_initialize()
    scope = user_scope("alice", source="authenticated_user")

    async def begin(manager):
        return await manager.async_begin_session(
            "logical-chat", scope, "ha-chat", archive_enabled=True,
            shared_archive_enabled=False, inactivity_minutes=60 * 24 * 365,
        )

    saved = await begin(archive)
    for now in (newest, newest - timedelta(hours=2)):
        await archive.async_record_turn(
            saved.session_id, run_id=None, user_text="retained transcript",
            assistant_text="stored response", successful=True,
        )

    archive = ConversationArchive(storage, "agent-1", retention_days=lambda: days)
    await archive.async_initialize()
    days = 30
    now = newest + timedelta(days=30)
    assert (await archive.async_prune(days))["deleted_sessions"] == 0
    assert len((await archive.async_get(scope.scope_id, saved.session_id))["turns"]) == 2
    with pytest.raises(ValueError, match="text_offset exceeds"):
        await archive.async_get(scope.scope_id, saved.session_id, text_offset=1000)
    with pytest.raises(ValueError, match="Invalid archive backward cursor"):
        await archive.async_get_before(scope.scope_id, saved.session_id, before_turn=3)
    with pytest.raises(ValueError, match="Invalid archive backward text offset"):
        await archive.async_get_before(
            scope.scope_id, saved.session_id, before_turn=1, before_text_offset=1000
        )
    with monkeypatch.context() as limited:
        limited.setattr(archive_module, "MAX_MODEL_TOOL_RESULT_CHARACTERS", 1025)
        with pytest.raises(ValueError, match="archive page metadata exceeds result limit"):
            await archive.async_get(scope.scope_id, saved.session_id)
        with pytest.raises(ValueError, match="archive page metadata exceeds result limit"):
            await archive.async_get_before(scope.scope_id, saved.session_id, before_turn=2)

    now += timedelta(seconds=1)
    with pytest.raises(ValueError, match="conversation session not found"):
        await archive.async_get(scope.scope_id, saved.session_id)
    with pytest.raises(ValueError, match="conversation session not found"):
        await archive.async_get_before(scope.scope_id, saved.session_id, before_turn=2)
    assert (await archive.async_list_sessions(scope.scope_id))["sessions"] == []
    assert (await archive.async_search(scope.scope_id, "retained transcript"))["results"] == []
    assert archive.scope_counts() == {}
    assert (await archive.async_backup_data())["turns"] == []
    assert len((await archive.async_recovery_data())["turns"]) == 2
    assert (await begin(archive)).session_id != saved.session_id
    assert await archive.async_prune(days) == {"deleted_sessions": 1, "deleted_turns": 2}


async def test_date_delete_previews_earlier_turns_in_home_assistants_timezone(
    monkeypatch,
):
    zone = ZoneInfo("Europe/Dublin")
    # Both turns fall on the same UTC date, but opposite sides of local midnight.
    timestamps = [
        datetime.fromisoformat(value)
        for value in ("2026-07-12T22:59:00+00:00", "2026-07-12T23:01:00+00:00")
    ]
    archive = await _archive()
    scope = user_scope("alice", source="authenticated_user")
    monkeypatch.setattr(dt_util, "utcnow", lambda: timestamps[0])
    session = await archive.async_begin_session(
        "midnight",
        scope,
        "chat",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    for timestamp in timestamps:
        monkeypatch.setattr(dt_util, "utcnow", lambda timestamp=timestamp: timestamp)
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text="Midnight transcript",
            assistant_text="Okay",
            successful=True,
        )
    scope_id = scope.scope_id
    with monkeypatch.context() as local:
        local.setattr(dt_util, "DEFAULT_TIME_ZONE", zone)
        preview = await archive.async_preview_delete_date_range(
            scope_id, "2026-07-13", "2026-07-13"
        )
        assert preview["session_count"] == 1
        assert preview["turn_count"] == 2
        assert preview["earlier_turn_count"] == 1
        assert preview["sessions"][0]["session_id"] == session.session_id
        assert len((await archive.async_backup_data())["turns"]) == 2
        assert await archive.async_delete_date_range(
            scope_id, "2026-07-13", "2026-07-13", confirm=True
        ) == {"deleted_sessions": 1, "deleted_turns": 2}


async def test_live_archive_writes_build_payloads_off_loop_for_only_changed_months(
    monkeypatch,
):
    archive = await _archive()
    scope = user_scope("alice", source="authenticated_user")
    times = iter([
        datetime.fromisoformat("2026-09-01T00:00:00+00:00"),
        datetime.fromisoformat("2026-09-01T00:00:00+00:00"),
        datetime.fromisoformat("2026-10-01T00:00:00+00:00"),
        datetime.fromisoformat("2026-10-01T00:00:00+00:00"),
    ])
    monkeypatch.setattr(archive_module.dt_util, "utcnow", lambda: next(times))
    loop = get_ident()
    metadata_threads = []
    months = []
    metadata = archive._metadata_payload_for_state
    turn_payload = archive_module._turn_payload

    def observe_metadata(*args):
        metadata_threads.append(get_ident())
        return metadata(*args)

    def observe_turn(turn):
        assert get_ident() != loop
        months.append(turn.timestamp[:7])
        return turn_payload(turn)

    monkeypatch.setattr(archive, "_metadata_payload_for_state", observe_metadata)
    monkeypatch.setattr(archive_module, "_turn_payload", observe_turn)
    for key in ("september", "october"):
        session = await archive.async_begin_session(
            key, scope, key, archive_enabled=True, shared_archive_enabled=False,
            inactivity_minutes=30,
        )
        await archive.async_record_turn(
            session.session_id, run_id=None, user_text=key, assistant_text="OK",
            successful=True,
        )
    assert len(metadata_threads) == 4 and loop not in metadata_threads
    assert months == ["2026-09", "2026-10"]
    assert archive._storage.metadata["partitions"] == ["2026-09", "2026-10"]
    assert "pending_partitions" not in archive._storage.metadata


async def test_archive_is_unretained_when_disabled_or_scope_is_unresolved() -> None:
    archive = await _archive()
    disabled = await archive.async_begin_session(
        "one",
        user_scope("alice", source="authenticated_user"),
        "conversation-1",
        archive_enabled=False,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    unresolved = await archive.async_begin_session(
        "two",
        unretained_scope(device_id="satellite"),
        "conversation-2",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    assert disabled is None
    assert unresolved.retention_state == "unretained"
    assert (
        await archive.async_record_turn(
            unresolved.session_id,
            run_id="run",
            user_text="secret",
            assistant_text="reply",
            successful=True,
        )
        is None
    )
    assert archive.stats()["turn_count"] == 0


async def test_scope_is_stable_and_different_sessions_are_not_joined() -> None:
    archive = await _archive()
    alice = user_scope("alice", source="device_mapping", device_id="kitchen")
    first = await archive.async_begin_session(
        "key",
        alice,
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    same = await archive.async_begin_session(
        "key",
        alice,
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    changed = await archive.async_begin_session(
        "key",
        user_scope("bob", source="device_mapping", device_id="kitchen"),
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    assert same.session_id == first.session_id
    assert changed.session_id != first.session_id
    assert changed.scope_id == "user:bob"


@pytest.mark.parametrize("shared", [False, True])
async def test_making_an_unretained_session_private_does_not_persist_metadata(shared):
    scope = (
        shared_scope(source="device_mapping", device_id="satellite")
        if shared
        else unretained_scope(device_id="satellite")
    )
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "conversation:one",
        scope,
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    assert session.retention_state == "unretained"
    assert await archive.async_make_private(session.session_id) == {
        "private_mode_enabled": True,
        "session_id": session.session_id,
        "deleted_turns": 0,
        "future_turns_retained": False,
    }
    assert storage.metadata_save_count == 0
    assert (await archive.async_backup_data())["sessions"] == []
    assert (await archive.async_recovery_data())["sessions"] == []
    fresh = ConversationArchive(storage, "agent-1")
    await fresh.async_initialize()
    assert fresh.active_session("conversation:one") is None


async def test_archive_scope_counts_include_only_retained_sessions() -> None:
    archive = await _archive()
    alice = user_scope("alice", source="authenticated_user")
    first = await archive.async_begin_session(
        "a",
        alice,
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    second = await archive.async_begin_session(
        "b",
        alice,
        "two",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_begin_session(
        "private",
        unretained_scope(),
        "three",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )

    assert archive.scope_counts() == {}
    for session in (first, second):
        await archive.async_record_turn(
            session.session_id, run_id=None, user_text="Question",
            assistant_text="Reply", successful=True,
        )
    assert archive.scope_counts() == {"user:alice": 2}


async def test_private_mode_deletes_only_active_session_and_resume_is_new_boundary() -> (
    None
):
    archive = await _archive()
    scope = user_scope("alice", source="authenticated_user")
    active = await archive.async_begin_session(
        "browser",
        scope,
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    other = await archive.async_begin_session(
        "satellite",
        scope,
        "two",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        active.session_id,
        run_id="run-1",
        user_text="medical appointment",
        assistant_text="call on Tuesday",
        successful=True,
    )
    await archive.async_record_turn(
        other.session_id,
        run_id="run-2",
        user_text="weather",
        assistant_text="sunny",
        successful=True,
    )
    result = await archive.async_make_private(active.session_id)
    assert result["deleted_turns"] == 1
    assert archive.stats()["turn_count"] == 1
    assert (
        await archive.async_record_turn(
            active.session_id,
            run_id="run-3",
            user_text="private",
            assistant_text="private",
            successful=True,
        )
        is None
    )
    resumed = await archive.async_resume_saving(
        "browser", active.session_id, scope, shared_archive_enabled=False
    )
    assert resumed.session_id != active.session_id
    assert resumed.retention_state == "retained"
    assert archive.stats()["turn_count"] == 1


async def test_search_and_get_cannot_cross_scope_or_return_whole_archive() -> None:
    archive = await _archive()
    alice = await archive.async_begin_session(
        "a",
        user_scope("alice", source="authenticated_user"),
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        alice.session_id,
        run_id="run-1",
        user_text="Which restaurant was it?",
        assistant_text="The locally owned Cedar House.",
        successful=True,
    )
    found = await archive.async_search("user:alice", "restaurant cedar", limit=1)
    assert len(found["results"]) == 1
    assert len(found["results"][0]["excerpt"]) <= 502
    assert (await archive.async_search("user:bob", "restaurant cedar"))["results"] == []
    with pytest.raises(ValueError, match="not found"):
        await archive.async_get("user:bob", alice.session_id)


async def test_shared_archive_requires_explicit_agent_permission() -> None:
    archive = await _archive()
    blocked = await archive.async_begin_session(
        "shared-1",
        shared_scope(source="shared_voice_policy"),
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    allowed = await archive.async_begin_session(
        "shared-2",
        shared_scope(source="shared_voice_policy"),
        "two",
        archive_enabled=True,
        shared_archive_enabled=True,
        inactivity_minutes=30,
    )
    assert blocked.retention_state == "unretained"
    assert allowed.retention_state == "retained"


async def test_interrupted_turn_commit_is_completed_on_restart() -> None:
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "key",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    # Staging metadata succeeds, then the final metadata cleanup fails.
    storage.fail_metadata_on = storage.metadata_save_count + 2
    with pytest.raises(OSError, match="metadata write failed"):
        await archive.async_record_turn(
            session.session_id,
            run_id="run",
            user_text="hello",
            assistant_text="hi",
            successful=True,
        )

    storage.fail_metadata_on = None
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    result = await restarted.async_get("user:alice", session.session_id)
    assert [turn["user_text"] for turn in result["turns"]] == ["hello"]
    assert "pending_partitions" not in storage.metadata


async def test_interrupted_private_commit_cannot_resurrect_content() -> None:
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "key",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="secret",
        assistant_text="reply",
        successful=True,
    )
    storage.fail_metadata_on = storage.metadata_save_count + 2
    result = await archive.async_make_private(session.session_id)
    assert result["private_mode_enabled"] is True
    assert result["cleanup_pending"] is True

    storage.fail_metadata_on = None
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    assert restarted.stats()["turn_count"] == 0
    with pytest.raises(ValueError, match="not found"):
        await restarted.async_get("user:alice", session.session_id)


async def test_partition_write_failure_recovers_private_state_on_restart() -> None:
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "key",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="secret",
        assistant_text="reply",
        successful=True,
    )
    storage.fail_partition_on = storage.partition_save_count + 1

    assert await archive.async_make_private(session.session_id) == {
        "private_mode_enabled": True,
        "session_id": session.session_id,
        "deleted_turns": 1,
        "future_turns_retained": False,
        "cleanup_pending": True,
    }
    with pytest.raises(ValueError, match="not found"):
        await archive.async_get("user:alice", session.session_id)

    assert "pending_partitions" in storage.metadata
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()

    assert restarted.stats()["turn_count"] == 0
    with pytest.raises(ValueError, match="not found"):
        await restarted.async_get("user:alice", session.session_id)
    assert "pending_partitions" not in storage.metadata


@pytest.mark.parametrize(
    "operation", ["delete", "clear", "selected", "date_range", "prune"]
)
async def test_interrupted_deletion_commits_recover_deterministically(
    operation: str, monkeypatch,
) -> None:
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "key",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="remove me",
        assistant_text="removed",
        successful=True,
    )
    if operation == "prune":
        now = dt_util.utcnow() + timedelta(days=2)
        monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    storage.fail_metadata_on = storage.metadata_save_count + 2
    with pytest.raises(OSError, match="metadata write failed"):
        if operation == "delete":
            await archive.async_delete_session("user:alice", session.session_id)
        elif operation == "clear":
            await archive.async_clear_scope("user:alice", confirm=True)
        elif operation == "selected":
            await archive.async_delete_selected(
                "user:alice", [session.session_id], confirm=True
            )
        elif operation == "date_range":
            await archive.async_delete_date_range(
                "user:alice", "2000-01-01", "2100-01-01", confirm=True
            )
        else:
            await archive.async_prune(1)

    storage.fail_metadata_on = None
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    assert restarted.stats()["session_count"] == 0
    assert restarted.stats()["turn_count"] == 0


@pytest.mark.parametrize("explicit_delete", [False, True])
async def test_failed_prune_masks_both_paging_directions(monkeypatch, explicit_delete):
    from custom_components.extended_openai_conversation_responses.management_history_queries import (
        archive_get_before_page,
    )

    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    scope = user_scope("alice", source="test")
    recent_time = dt_util.utcnow()
    sessions = []
    for age, key in [(2, "expired"), (0, "recent")]:
        now = recent_time - timedelta(days=age)
        monkeypatch.setattr(dt_util, "utcnow", lambda now=now: now)
        session = await archive.async_begin_session(
            key,
            scope,
            key,
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text=f"{key} transcript",
            assistant_text="answer",
            successful=True,
        )
        sessions.append(session.session_id)
    expired, recent = sessions
    storage.fail_metadata_on = storage.metadata_save_count + 1
    with pytest.raises(OSError, match="metadata write failed"):
        await archive.async_prune(1)
    read_before = partial(archive_get_before_page, archive, before_turn=1)
    for read in (archive.async_get, read_before):
        with pytest.raises(ValueError, match="conversation session not found"):
            await read(scope.scope_id, expired)
        current = await read(scope.scope_id, recent)
        assert current["turns"][0]["user_text"] == "recent transcript"
    assert archive.scope_counts() == {scope.scope_id: 1}
    assert (await archive.async_search(scope.scope_id, "expired"))["results"] == []
    assert (await archive.async_list_sessions(scope.scope_id))["sessions"][0][
        "session_id"
    ] == recent
    expired_date = dt_util.as_local(recent_time - timedelta(days=2)).date().isoformat()
    assert (
        await archive.async_preview_delete_date_range(
            scope.scope_id, expired_date, expired_date
        )
    )["session_count"] == 0
    assert await archive.async_delete_date_range(
        scope.scope_id,
        expired_date,
        expired_date,
        confirm=True,
        allow_outside_range=False,
    ) == {"deleted_sessions": 0, "deleted_turns": 0}
    if explicit_delete:
        removed = await archive.async_delete_session(scope.scope_id, expired)
    else:
        removed = await archive.async_prune(1)
    assert removed == {"deleted_sessions": 1, "deleted_turns": 1}
    with pytest.raises(ValueError, match="conversation session not found"):
        await read_before(scope.scope_id, expired)


async def test_interrupted_backup_replacement_recovers_exact_target() -> None:
    storage = FakeArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "key",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="old",
        assistant_text="content",
        successful=True,
    )
    storage.fail_metadata_on = storage.metadata_save_count + 2
    with pytest.raises(OSError, match="metadata write failed"):
        await archive.async_replace_backup([], [])

    storage.fail_metadata_on = None
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    assert restarted.stats()["session_count"] == 0
    assert restarted.stats()["turn_count"] == 0


class _RecoveringArchiveStorage:
    """In-memory archive storage with a one-shot partition failure."""

    def __init__(self) -> None:
        self.metadata = None
        self.partitions: dict[str, dict] = {}
        self.fail_next_partition = False

    async def async_load_metadata(self):
        return deepcopy(self.metadata)

    async def async_save_metadata(self, data):
        self.metadata = deepcopy(data)

    async def async_load_partition(self, partition):
        return deepcopy(self.partitions.get(partition))

    async def async_save_partition(self, partition, data):
        if self.fail_next_partition:
            self.fail_next_partition = False
            raise OSError("partition write failed")
        self.partitions[partition] = deepcopy(data)


async def _archive_with_failed_turn():
    storage = _RecoveringArchiveStorage()
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    session = await archive.async_begin_session(
        "browser",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )

    storage.fail_next_partition = True
    with pytest.raises(OSError, match="partition write failed"):
        await archive.async_record_turn(
            session.session_id,
            run_id="run-1",
            user_text="first turn",
            assistant_text="first reply",
            successful=True,
        )

    assert archive._pending_partitions
    assert "pending_append" in storage.metadata
    return archive, storage, session


async def test_loaded_archive_converges_after_partition_failure_without_restart() -> None:
    """A later successful commit must absorb and clear an earlier pending journal."""
    archive, storage, session = await _archive_with_failed_turn()

    second = await archive.async_record_turn(
        session.session_id,
        run_id="run-2",
        user_text="second turn",
        assistant_text="second reply",
        successful=True,
    )
    assert second is not None
    assert archive._pending_partitions == set()
    assert "pending_partitions" not in storage.metadata
    assert "pending_append" not in storage.metadata

    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    result = await restarted.async_get("user:alice", session.session_id)
    assert [turn["user_text"] for turn in result["turns"]] == [
        "first turn",
        "second turn",
    ]
    assert result["session"]["turn_count"] == 2


async def test_prune_retries_committed_deletion_without_new_expirations(monkeypatch):
    archive, storage, _session = await _archive_with_failed_turn()
    assert await archive.async_prune(30) == {"deleted_sessions": 0, "deleted_turns": 0}
    assert "first turn" in str(storage.partitions)
    future = dt_util.utcnow() + timedelta(days=31)
    monkeypatch.setattr(dt_util, "utcnow", lambda: future)
    storage.fail_next_partition = True
    with pytest.raises(OSError, match="partition write failed"):
        await archive.async_prune(30)
    assert "pending_partitions" in storage.metadata
    assert "first turn" in str(storage.partitions)

    assert await archive.async_prune(30) == {"deleted_sessions": 0, "deleted_turns": 0}
    assert "pending_partitions" not in storage.metadata
    assert "first turn" not in str(storage.partitions)


async def test_later_session_publish_preserves_pending_transaction_for_restart() -> None:
    """Unrelated metadata writes cannot erase an unfinished partition journal."""
    archive, storage, failed_session = await _archive_with_failed_turn()

    intent = deepcopy(storage.metadata["pending_append"])
    later_session = await archive.async_begin_session(
        "kitchen",
        user_scope("bob", source="test"),
        "conversation-2",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )

    assert later_session is not None
    assert storage.metadata["pending_append"] == intent
    persisted_ids = {item["session_id"] for item in storage.metadata["sessions"]}
    assert failed_session.session_id in persisted_ids
    assert later_session.session_id in persisted_ids

    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()

    failed = await restarted.async_get("user:alice", failed_session.session_id)
    assert [turn["user_text"] for turn in failed["turns"]] == ["first turn"]
    listed = await restarted.async_list_sessions("user:bob")
    assert listed["sessions"] == []
    assert (await restarted.async_get("user:bob", later_session.session_id))["turns"] == []
    assert "pending_partitions" not in storage.metadata
    assert "pending_append" not in storage.metadata


async def test_making_session_private_discards_failed_append_intent() -> None:
    archive, storage, failed_session = await _archive_with_failed_turn()

    await archive.async_make_private(failed_session.session_id)

    assert "pending_append" not in storage.metadata
    assert "pending_partitions" not in storage.metadata
    assert "first turn" not in str((storage.metadata, storage.partitions))
    restarted = ConversationArchive(storage, "agent-1")
    await restarted.async_initialize()
    assert restarted.stats()["turn_count"] == 0
    with pytest.raises(ValueError, match="not found"):
        await restarted.async_get("user:alice", failed_session.session_id)


class CoverageArchiveStorage:
    """Small in-memory persistence boundary for archive tests."""

    def __init__(self) -> None:
        self.metadata = None
        self.partitions: dict[str, dict] = {}
        self.metadata_writes: list[dict] = []
        self.partition_writes: list[tuple[str, dict]] = []

    async def async_load_metadata(self):
        return deepcopy(self.metadata)

    async def async_save_metadata(self, data):
        self.metadata = deepcopy(data)
        self.metadata_writes.append(deepcopy(data))

    async def async_load_partition(self, partition):
        return deepcopy(self.partitions.get(partition))

    async def async_save_partition(self, partition, data):
        self.partitions[partition] = deepcopy(data)
        self.partition_writes.append((partition, deepcopy(data)))


async def _coverage_archive(storage: CoverageArchiveStorage | None = None) -> ConversationArchive:
    archive = ConversationArchive(storage or CoverageArchiveStorage(), "agent-1")
    await archive.async_initialize()
    return archive


async def test_empty_session_is_hidden_after_reload_and_can_still_resume():
    from homeassistant.util import dt as dt_util

    from custom_components.extended_openai_conversation_responses.management_history_queries import (
        archive_list_page,
    )

    storage = CoverageArchiveStorage()
    archive = await _coverage_archive(storage)
    scope = user_scope("alice", source="authenticated_user")

    async def begin(manager):
        return await manager.async_begin_session(
            "native-session", scope, "id", archive_enabled=True,
            shared_archive_enabled=False, inactivity_minutes=30,
        )

    original = await begin(archive)
    restarted = await _coverage_archive(storage)
    day = dt_util.now().date().isoformat()
    assert (await restarted.async_list_sessions(scope.scope_id))["sessions"] == []
    assert (await archive_list_page(restarted, scope.scope_id))["sessions"] == []
    preview = await restarted.async_preview_delete_date_range(scope.scope_id, day, day)
    assert preview["session_count"] == 0
    resumed = await begin(restarted)
    assert resumed.session_id == original.session_id
    await restarted.async_record_turn(
        resumed.session_id, run_id=None, user_text="Question",
        assistant_text="Reply", successful=True,
    )
    page = await archive_list_page(restarted, scope.scope_id)
    assert [session["session_id"] for session in page["sessions"]] == [original.session_id]


def _session(
    session_id: str = "session-1",
    *,
    scope_id: str = "user:alice",
    turn_count: int = 1,
    retention_state: str = "retained",
) -> ArchiveSession:
    return ArchiveSession(
        session_id=session_id,
        home_assistant_conversation_id="conversation-1",
        agent_subentry_id="source-agent",
        scope_id=scope_id,
        scope_type="user",
        scope_source="authenticated_user",
        source_device_id=None,
        started_at="2026-09-01T10:00:00+00:00",
        last_message_at="2026-09-01T10:01:00+00:00",
        title="Archive title",
        turn_count=turn_count,
        retention_state=retention_state,
    )


def test_date_range_preview_orders_different_offsets_by_absolute_instant():
    older = replace(_session("older"), last_message_at="2026-10-25T01:45:00+01:00")
    newer = replace(_session("newer"), last_message_at="2026-10-25T01:15:00+00:00")
    preview = archive_module._describe_date_range_deletion(
        [older, newer],
        {},
        _parse_time("2026-10-25T00:00:00+00:00"),
        _parse_time("2026-10-26T00:00:00+00:00"),
    )
    assert [session["session_id"] for session in preview["sessions"]] == [
        "newer",
        "older",
    ]


def _turn(
    session_id: str = "session-1",
    *,
    turn_id: str = "turn-1",
    timestamp: str = "2026-09-01T10:01:00+00:00",
    user_text: str = "Remember the running shoes",
    assistant_text: str = "You chose the blue pair",
    sequence: int | None = None,
) -> ArchiveTurn:
    return ArchiveTurn(
        turn_id=turn_id,
        session_id=session_id,
        run_id="run-1",
        timestamp=timestamp,
        user_text=user_text,
        assistant_text=assistant_text,
        successful=True,
        sequence=sequence,
    )


@pytest.mark.parametrize("cap", ["count", "base_size", "token_size"])
def test_archive_lexical_cache_skips_entries_that_exceed_admission_budget(
    monkeypatch, cap
):
    features = {}
    monkeypatch.setattr(archive_module, "_SEARCH_FEATURES", features)
    monkeypatch.setattr(archive_module, "_SEARCH_FEATURE_BYTES", 0)
    turn = _turn(user_text="Find the blue running shoes", assistant_text="Hall closet")
    combined = "find the blue running shoes hall closet"
    expected = frozenset(archive_module._tokens(combined))
    if cap == "count":
        monkeypatch.setattr(archive_module, "_SEARCH_CACHE_TURNS", 0)
    else:
        base_size = sys.getsizeof(combined) + sys.getsizeof(expected) + 640
        monkeypatch.setattr(
            archive_module,
            "_SEARCH_CACHE_BYTES",
            1 if cap == "base_size" else base_size,
        )
    assert archive_module._search_features(turn) == (combined, expected)
    assert not features
    assert archive_module._SEARCH_FEATURE_BYTES == 0


def test_archive_lexical_cache_releases_budget_with_the_turn(monkeypatch):
    features = {}
    monkeypatch.setattr(archive_module, "_SEARCH_FEATURES", features)
    monkeypatch.setattr(archive_module, "_SEARCH_FEATURE_BYTES", 0)
    turn = _turn()
    key = id(turn)
    normalized, tokens = archive_module._search_features(turn)
    assert features[key][0]() is turn
    assert archive_module._search_features(turn) == (normalized, tokens)
    assert archive_module._SEARCH_FEATURE_BYTES > 0
    del turn
    gc.collect()
    assert key not in features
    assert archive_module._SEARCH_FEATURE_BYTES == 0


async def test_initialize_salvages_valid_state_around_malformed_records() -> None:
    storage = CoverageArchiveStorage()
    valid = _session()
    storage.metadata = {
        "sessions": [asdict(valid), {"session_id": "broken"}, "not-an-object"],
        "active": {"browser": valid.session_id, "stale": "missing", "bad": 4},
        "partitions": ["2026-09", "2026-13", 12],
    }
    storage.partitions["2026-09"] = {
        "turns": [asdict(_turn()), {"turn_id": "broken"}, "not-an-object"]
    }

    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    await archive.async_initialize()

    assert archive.active_session("browser") == valid
    assert archive.active_session("stale") is None
    assert archive.stats()["session_count"] == 1
    assert archive.stats()["turn_count"] == 1
    assert archive.stats()["partition_count"] == 1
    assert (await archive.async_get("user:alice", valid.session_id))["turns"][0][
        "turn_id"
    ] == "turn-1"


@pytest.mark.parametrize(
    "pending",
    [
        [],
        {"bad": {"turns": []}},
        {"2026-09": []},
        {"2026-09": {}},
    ],
)
async def test_initialize_rejects_corrupted_pending_transaction(pending) -> None:
    storage = CoverageArchiveStorage()
    storage.metadata = {"pending_partitions": pending}

    with pytest.raises(ValueError, match="transaction is corrupted"):
        await ConversationArchive(storage, "agent-1").async_initialize()


async def test_initialize_completes_pending_transaction_before_loading() -> None:
    storage = CoverageArchiveStorage()
    session = _session()
    payload = {"turns": [asdict(_turn())]}
    storage.metadata = {
        "sessions": [asdict(session)],
        "active": {"browser": session.session_id},
        "partitions": ["2026-09"],
        "pending_partitions": {"2026-09": payload},
    }

    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()

    assert storage.partitions["2026-09"] == payload
    assert "pending_partitions" not in storage.metadata
    assert archive.stats()["turn_count"] == 1


async def test_begin_session_expires_old_active_session() -> None:
    archive = await _coverage_archive()
    scope = user_scope("alice", source="authenticated_user")
    first = await archive.async_begin_session(
        "browser",
        scope,
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    archive._sessions[first.session_id] = replace(
        first, last_message_at="2000-01-01T00:00:00+00:00",
        last_activity_at="2000-01-01T00:00:00+00:00"
    )

    second = await archive.async_begin_session(
        "browser",
        scope,
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=0,
    )

    assert second.session_id != first.session_id
    assert archive.active_session("browser") == second


async def test_record_turn_bounds_text_and_get_paginates() -> None:
    archive = await _coverage_archive()
    session = await archive.async_begin_session(
        "browser",
        user_scope("alice", source="authenticated_user"),
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )

    with pytest.raises(ValueError, match="archive text must be a string"):
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text=None,
            assistant_text="reply",
            successful=True,
        )

    first = await archive.async_record_turn(
        session.session_id,
        run_id=None,
        user_text="x" * (MAX_TEXT_LENGTH + 10),
        assistant_text=" first reply ",
        successful=True,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run-2",
        user_text="second",
        assistant_text="reply",
        successful=False,
    )

    assert len(first.user_text) == MAX_TEXT_LENGTH
    assert first.assistant_text == "first reply"
    page = await archive.async_get("user:alice", session.session_id, -4, 1)
    assert page["start_turn"] == 0
    assert page["limit"] == 1
    assert page["has_more"] is True
    assert page["session"]["title"] == "x" * 80


async def test_list_sessions_clamps_orders_and_reports_more() -> None:
    archive = await _coverage_archive()
    scope = user_scope("alice", source="authenticated_user")
    first = await archive.async_begin_session(
        "first",
        scope,
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    second = await archive.async_begin_session(
        "second",
        scope,
        "two",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    for session in (first, second):
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text="Question",
            assistant_text="Reply",
            successful=True,
        )
    archive._sessions[first.session_id] = replace(
        archive._sessions[first.session_id], last_message_at="2026-01-01T00:00:00+00:00"
    )
    archive._sessions[second.session_id] = replace(
        archive._sessions[second.session_id], last_message_at="2026-02-01T00:00:00+00:00"
    )

    page = await archive.async_list_sessions("user:alice", limit=1, offset=-3)

    assert page["offset"] == 0
    assert page["limit"] == 1
    assert page["has_more"] is True
    assert page["sessions"][0]["session_id"] == second.session_id


async def test_bulk_delete_validation_is_atomic_and_date_range_can_noop() -> None:
    archive = await _coverage_archive()
    alice = await archive.async_begin_session(
        "alice",
        user_scope("alice", source="authenticated_user"),
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    bob = await archive.async_begin_session(
        "bob",
        user_scope("bob", source="authenticated_user"),
        "two",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )

    with pytest.raises(ValueError, match="Explicit confirmation"):
        await archive.async_clear_scope("user:alice", confirm=False)
    with pytest.raises(ValueError, match="Explicit confirmation"):
        await archive.async_delete_selected("user:alice", [alice.session_id], confirm=False)
    with pytest.raises(ValueError, match="session_ids must contain"):
        await archive.async_delete_selected("user:alice", [], confirm=True)
    with pytest.raises(ValueError, match="session_ids must contain"):
        await archive.async_delete_selected(
            "user:alice",
            [str(index) for index in range(MAX_SEARCH_LIMIT + 1)],
            confirm=True,
        )
    with pytest.raises(ValueError, match="not found"):
        await archive.async_delete_selected(
            "user:alice", [alice.session_id, bob.session_id], confirm=True
        )
    assert archive.stats()["session_count"] == 2

    with pytest.raises(ValueError, match="Explicit confirmation"):
        await archive.async_delete_date_range(
            "user:alice", "2026-01-01", "2026-12-31", confirm=False
        )
    for start, end in (
        ("bad", "2026-12-31"),
        ("2026-01-01", "bad"),
        ("2026-12-31", "2026-01-01"),
    ):
        with pytest.raises(ValueError, match="valid start_date"):
            await archive.async_delete_date_range("user:alice", start, end, confirm=True)
    assert await archive.async_delete_date_range(
        "user:alice", "1990-01-01", "1990-01-02", confirm=True
    ) == {"deleted_sessions": 0, "deleted_turns": 0}


async def test_delete_selected_deduplicates_and_clears_active_mapping() -> None:
    archive = await _coverage_archive()
    session = await archive.async_begin_session(
        "browser",
        user_scope("alice", source="authenticated_user"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="hello",
        assistant_text="reply",
        successful=True,
    )

    result = await archive.async_delete_selected(
        "user:alice", [session.session_id, session.session_id], confirm=True
    )

    assert result == {"deleted_sessions": 1, "deleted_turns": 1}
    assert archive.active_session("browser") is None


async def test_backup_data_omits_unretained_runtime_sessions() -> None:
    archive = await _coverage_archive()
    retained = await archive.async_begin_session(
        "retained",
        user_scope("alice", source="authenticated_user"),
        "one",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    bob = await archive.async_begin_session(
        "unretained",
        user_scope("bob", source="authenticated_user"),
        "two",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    archive._sessions[bob.session_id] = replace(bob, retention_state="unretained")
    await archive.async_record_turn(
        retained.session_id,
        run_id="run",
        user_text="hello",
        assistant_text="reply",
        successful=True,
    )

    backup = await archive.async_backup_data()

    assert [item["session_id"] for item in backup["sessions"]] == [retained.session_id]
    assert [item["session_id"] for item in backup["turns"]] == [retained.session_id]
    assert "active" not in backup


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (None, "incomplete or corrupted"),
        ({"sessions": []}, "incomplete or corrupted"),
        ({"sessions": {}, "turns": []}, "sessions and turns must be lists"),
        ({"sessions": ["bad"], "turns": []}, "session must be an object"),
        ({"sessions": [{"session_id": "only"}], "turns": []}, "session is invalid"),
    ],
)
def test_validate_backup_rejects_structural_corruption(data, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ConversationArchive.validate_backup_data(data, "target-agent")


@pytest.mark.parametrize(
    "mutator",
    [
        lambda raw: {**raw, "session_id": ""},
        lambda raw: {**raw, "session_id": "x" * 129},
        lambda raw: {**raw, "retention_state": "unretained"},
        lambda raw: {**raw, "turn_count": True},
        lambda raw: {**raw, "turn_count": -1},
        lambda raw: {**raw, "title": "x" * 81},
        lambda raw: {**raw, "started_at": "not-a-time"},
        lambda raw: {**raw, "last_message_at": "not-a-time"},
        lambda raw: {**raw, "scope_id": 7},
        lambda raw: {**raw, "source_device_id": 7},
    ],
)
def test_validate_backup_rejects_invalid_session_metadata(mutator) -> None:
    data = {"sessions": [mutator(asdict(_session(turn_count=0)))], "turns": []}

    with pytest.raises(
        ValueError, match="session metadata is invalid|fields have invalid types"
    ):
        ConversationArchive.validate_backup_data(data, "target-agent")


@pytest.mark.parametrize(
    "timestamp", UTC_OVERFLOW_TIMESTAMPS, ids=["before-utc-min", "after-utc-max"]
)
@pytest.mark.parametrize("field", ["started_at", "last_message_at", "last_activity_at"])
def test_validate_backup_rejects_session_timestamp_outside_utc(field, timestamp):
    data = {
        "sessions": [asdict(_session(turn_count=0)) | {field: timestamp}],
        "turns": [],
    }

    with pytest.raises(ValueError, match="session metadata is invalid"):
        ConversationArchive.validate_backup_data(data, "target-agent")


def test_validate_backup_rebinds_agent_and_rejects_duplicate_sessions() -> None:
    session = _session(turn_count=0)
    sessions, turns = ConversationArchive.validate_backup_data(
        {"sessions": [asdict(session)], "turns": []}, "target-agent"
    )
    assert sessions[0].agent_subentry_id == "target-agent"
    assert turns == []

    with pytest.raises(ValueError, match="session metadata is invalid"):
        ConversationArchive.validate_backup_data(
            {"sessions": [asdict(session), asdict(session)], "turns": []},
            "target-agent",
        )


@pytest.mark.parametrize(
    "turn_data",
    [
        "bad",
        {"turn_id": "only"},
        {**asdict(_turn()), "turn_id": ""},
        {**asdict(_turn()), "turn_id": "x" * 129},
        {**asdict(_turn()), "session_id": "missing"},
        {**asdict(_turn()), "run_id": 7},
        {**asdict(_turn()), "successful": 1},
        {**asdict(_turn()), "timestamp": "bad"},
        {**asdict(_turn()), "user_text": "x" * (MAX_TEXT_LENGTH + 1)},
        {**asdict(_turn()), "assistant_text": "x" * (MAX_TEXT_LENGTH + 1)},
        pytest.param(
            asdict(_turn(timestamp=UTC_OVERFLOW_TIMESTAMPS[0])), id="before-utc-min"
        ),
        pytest.param(
            asdict(_turn(timestamp=UTC_OVERFLOW_TIMESTAMPS[1])), id="after-utc-max"
        ),
    ],
)
def test_validate_backup_rejects_invalid_turn_metadata(turn_data) -> None:
    data = {"sessions": [asdict(_session())], "turns": [turn_data]}

    with pytest.raises(
        ValueError, match="turn must be an object|turn is invalid|turn metadata is invalid"
    ):
        ConversationArchive.validate_backup_data(data, "target-agent")


def test_validate_backup_rejects_duplicate_turns_and_count_mismatch() -> None:
    session = _session(turn_count=2)
    turn = _turn()
    with pytest.raises(ValueError, match="turn metadata is invalid"):
        ConversationArchive.validate_backup_data(
            {"sessions": [asdict(session)], "turns": [asdict(turn), asdict(turn)]},
            "target-agent",
        )

    with pytest.raises(ValueError, match="turn counts do not match"):
        ConversationArchive.validate_backup_data(
            {"sessions": [asdict(session)], "turns": [asdict(turn)]},
            "target-agent",
        )


async def test_replace_backup_rebuilds_partitions_and_clears_active() -> None:
    storage = CoverageArchiveStorage()
    archive = await _coverage_archive(storage)
    original = await archive.async_begin_session(
        "browser",
        user_scope("alice", source="authenticated_user"),
        "old",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        original.session_id,
        run_id="old",
        user_text="old",
        assistant_text="old",
        successful=True,
    )
    replacement = _session("replacement", turn_count=2)
    turns = [
        _turn("replacement", turn_id="jan", timestamp="2026-01-02T00:00:00+00:00"),
        _turn("replacement", turn_id="feb", timestamp="2026-02-02T00:00:00+00:00"),
    ]

    await archive.async_replace_backup([replacement], turns)

    assert archive.active_session("browser") is None
    assert archive.stats()["partition_count"] == 2
    assert set(storage.partitions) >= {"2026-01", "2026-02"}
    result = await archive.async_get("user:alice", "replacement")
    assert [turn["turn_id"] for turn in result["turns"]] == ["jan", "feb"]


async def test_replace_backup_rejects_utc_overflow_before_writing() -> None:
    storage = CoverageArchiveStorage()
    archive = await _coverage_archive(storage)

    with pytest.raises(ValueError, match="turn metadata is invalid"):
        await archive.async_replace_backup(
            [_session()], [_turn(timestamp=UTC_OVERFLOW_TIMESTAMPS[1])]
        )

    assert not storage.metadata_writes
    assert not storage.partition_writes


@pytest.mark.parametrize(
    ("timestamp", "local_zone", "expected_date"),
    [
        ("0001-01-01T00:01:00+00:00", "Etc/GMT+1", "0001-01-01"),
        ("9999-12-31T23:59:59+00:00", "Etc/GMT-1", "9999-12-31"),
    ],
    ids=["local-underflow", "local-overflow"],
)
async def test_search_after_restore_and_timezone_change_keeps_boundary_turn(
    monkeypatch, timestamp, local_zone, expected_date
) -> None:
    archive = await _archive()
    session = _session(turn_count=3)
    foreign_session = _session("foreign", scope_id="user:bob")
    mixed_offset = "2026-09-02T00:30:00+02:00"
    await archive.async_replace_backup(
        [session, foreign_session],
        [
            _turn(turn_id="boundary", timestamp=timestamp),
            _turn(turn_id="mixed", timestamp=mixed_offset),
            _turn(turn_id="legacy", timestamp="2026-09-03T10:00:00"),
            _turn("foreign", turn_id="foreign", timestamp=timestamp),
        ],
    )
    with monkeypatch.context() as local:
        local.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo(local_zone))
        pages = (
            await archive.async_search(session.scope_id, "running shoes"),
            await archive_search_page(archive, session.scope_id, "running shoes"),
        )

    for page in pages:
        results = {item["turn_id"]: item for item in page["results"]}
        assert set(results) == {"boundary", "mixed", "legacy"}
        assert results["boundary"]["date"] == expected_date
        assert results["boundary"]["timestamp"] == timestamp
        assert results["mixed"]["date"] == "2026-09-01"
        assert results["mixed"]["timestamp"] == mixed_offset
        assert results["legacy"]["timestamp"] == "2026-09-03T10:00:00+00:00"


def test_archive_inactivity_uses_elapsed_time_at_both_expiry_and_calendar_limits():
    session = replace(_session(), last_activity_at="2026-09-01T12:00:00+02:00")
    deadline = datetime(2026, 9, 1, 10, 30, tzinfo=dt_util.UTC)

    assert not archive_session_inactive(session, deadline, 30)
    assert archive_session_inactive(session, deadline + timedelta(microseconds=1), 30)

    future = replace(
        session, last_activity_at=None, last_message_at="9999-12-31T23:59:59+00:00"
    )
    assert not archive_session_inactive(future, deadline, 30)


async def test_uninitialized_operations_fail_fast() -> None:
    archive = ConversationArchive(CoverageArchiveStorage(), "agent-1")

    with pytest.raises(RuntimeError, match="has not been initialized"):
        await archive.async_begin_session(
            "browser",
            user_scope("alice", source="authenticated_user"),
            "conversation",
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
    with pytest.raises(RuntimeError, match="has not been initialized"):
        await archive.async_backup_data()
    with pytest.raises(RuntimeError, match="has not been initialized"):
        await archive.async_replace_backup([], [])


async def test_async_get_archive_reuses_one_manager_per_agent(monkeypatch) -> None:
    storages = []

    def fake_storage(hass, entry_id: str, subentry_id: str):
        storage = CoverageArchiveStorage()
        storages.append((entry_id, subentry_id, storage))
        return storage

    monkeypatch.setattr(archive_module, "HomeAssistantArchiveStorage", fake_storage)
    hass = SimpleNamespace(
        data={}, config_entries=SimpleNamespace(async_get_entry=lambda _: None)
    )

    first = await async_get_archive(hass, "entry-1", "agent-1")
    second = await async_get_archive(hass, "entry-1", "agent-1")
    other = await async_get_archive(hass, "entry-1", "agent-2")

    assert first is second
    assert other is not first
    assert first.scope_counts() == {}
    assert [(entry_id, subentry_id) for entry_id, subentry_id, _ in storages] == [
        ("entry-1", "agent-1"),
        ("entry-1", "agent-2"),
    ]


async def test_home_assistant_storage_delegates_to_private_atomic_stores(monkeypatch) -> None:
    created = []

    class FakeStore:
        @classmethod
        def __class_getitem__(cls, item):
            return cls

        def bind_agent(self, entry_id, subentry_id):
            self.agent_identity = (entry_id, subentry_id)
            return self

        def __init__(self, hass, version, key, **kwargs):
            created.append((hass, version, key, kwargs))
            self.loaded = {"key": key}
            self.saved = []

        async def async_load(self):
            return self.loaded

        async def async_save(self, data):
            self.saved.append(data)

        def require_migrated(self):
            pass

    monkeypatch.setattr(archive_module, "PropagatingWriteStore", FakeStore)
    monkeypatch.setattr(archive_module, "_ArchiveMetadataStore", FakeStore)
    hass = object()
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")

    assert await storage.async_load_metadata() == {
        "key": f"{archive_module.STORAGE_KEY_PREFIX}.entry.agent.metadata"
    }
    await storage.async_save_metadata({"sessions": []})
    assert storage._metadata.saved == [{"sessions": []}]
    assert storage._metadata.agent_identity == ("entry", "agent")
    assert await storage.async_load_partition("2026-09") == {
        "key": f"{archive_module.STORAGE_KEY_PREFIX}.entry.agent.turns.2026-09"
    }
    await storage.async_save_partition("2026-09", {"turns": []})

    assert len(created) == 3
    assert [version for _, version, _, _ in created] == [2, 1, 1]
    assert created[0][3]["private"] is True
    assert created[0][3]["atomic_writes"] is True
    assert created[0][3]["serialize_in_event_loop"] is False
    assert created[1][3]["serialize_in_event_loop"] is False


def test_archive_tools_are_bounded_and_map_to_expected_operations() -> None:
    tools = archive_tools()

    assert [tool["function"]["operation"] for tool in tools] == [
        "search",
        "get",
        "private",
        "resume",
        "delete_current",
        "delete_selected",
        "delete_range",
    ]
    assert tools[0]["spec"]["parameters"]["additionalProperties"] is False
    assert tools[0]["spec"]["parameters"]["properties"]["limit"]["maximum"] == 10
    selected = tools[5]["spec"]["parameters"]["properties"]["session_ids"]
    assert selected["maxItems"] == 50


def test_search_snapshot_filters_dates_ranks_phrase_and_paginates() -> None:
    session = _session(turn_count=3)
    turns = (
        _turn(
            turn_id="older",
            timestamp="2026-08-01T10:00:00+00:00",
            user_text="Where are the running shoes?",
            assistant_text="By the door",
        ),
        _turn(
            turn_id="phrase",
            timestamp="2026-09-02T10:00:00+00:00",
            user_text="The blue running shoes",
            assistant_text="were selected",
        ),
        _turn(
            turn_id="unrelated",
            timestamp="2026-09-03T10:00:00+00:00",
            user_text="weather forecast",
            assistant_text="sunny",
        ),
    )

    phrase = _search_archive_snapshot(
        ((session, turns),), "blue running shoes", "2026-09-01", None, 1, 0
    )
    assert [item["turn_id"] for item in phrase["results"]] == ["phrase"]
    assert phrase["has_more"] is False

    first = _search_archive_snapshot(((session, turns),), "shoes", None, None, 1, 0)
    second = _search_archive_snapshot(((session, turns),), "shoes", None, None, 1, 1)
    assert first["has_more"] is True
    assert first["results"][0]["turn_id"] != second["results"][0]["turn_id"]


async def test_model_archive_search_distinguishes_browse_limit_from_exhaustion():
    archive = await _archive()
    turns = [
        _turn(turn_id=f"match-{index}", user_text="Trailhead", sequence=index)
        for index in range(MAX_SEARCH_OFFSET + 3)
    ]
    await archive.async_replace_backup([_session(turn_count=len(turns))], turns)

    capped = await archive.async_search("user:alice", "Trailhead", offset=MAX_SEARCH_OFFSET, limit=1)
    assert len(capped["results"]) == 1
    assert capped["has_more"] is False
    assert capped["next_offset"] is None
    assert capped["browse_limit_reached"] is True

    before = await archive.async_search("user:alice", "Trailhead", offset=MAX_SEARCH_OFFSET - 1, limit=1)
    assert before["next_offset"] == MAX_SEARCH_OFFSET
    assert before["has_more"] is True

    exhausted = await archive.async_search("user:alice", "Trailhead", offset=MAX_SEARCH_OFFSET, limit=5)
    assert len(exhausted["results"]) == 3
    assert exhausted["next_offset"] is None
    assert exhausted["has_more"] is False
    assert not exhausted.get("browse_limit_reached")


def test_archive_search_discards_question_filler_without_losing_literal_queries() -> None:
    session = _session(turn_count=3)
    turns = (
        _turn(
            turn_id="topic",
            timestamp="2026-09-01T10:00:00+00:00",
            user_text="The boiler needs servicing",
            assistant_text="Book a plumber",
        ),
        _turn(
            turn_id="filler",
            timestamp="2026-09-03T10:00:00+00:00",
            user_text="What did I say?",
            assistant_text="I said something",
        ),
        _turn(
            turn_id="other",
            timestamp="2026-09-04T10:00:00+00:00",
            user_text="Weather forecast",
            assistant_text="Clear",
        ),
    )
    snapshot = ((session, turns),)
    result = _search_archive_snapshot(
        snapshot, "what did I say about the boiler", None, None, 1, 0
    )
    assert [item["turn_id"] for item in result["results"]] == ["topic"]
    assert result["has_more"] is False
    # A deliberately literal stopword-only search is still supported, and
    # punctuation cannot become a match-all request.
    literal = _search_archive_snapshot(snapshot, "what", None, None, 3, 0)
    assert [item["turn_id"] for item in literal["results"]] == ["filler"]
    assert _search_archive_snapshot(snapshot, "?!", None, None, 3, 0)["results"] == []


def test_search_snapshot_does_not_turn_zero_token_queries_into_match_all() -> None:
    session = _session(turn_count=3)
    turns = (
        _turn(
            turn_id="contains-stop-word",
            timestamp="2026-09-01T10:00:00+00:00",
            user_text="The kitchen light is on",
            assistant_text="Confirmed",
        ),
        _turn(
            turn_id="unrelated",
            timestamp="2026-09-02T10:00:00+00:00",
            user_text="Weather forecast",
            assistant_text="Sunny",
        ),
        _turn(
            turn_id="newest-unrelated",
            timestamp="2026-09-03T10:00:00+00:00",
            user_text="Oscar went for a walk",
            assistant_text="Noted",
        ),
    )

    stop_word = _search_archive_snapshot(
        ((session, turns),), "the", None, None, 10, 0
    )
    punctuation = _search_archive_snapshot(
        ((session, turns),), "!!!", None, None, 10, 0
    )

    assert [item["turn_id"] for item in stop_word["results"]] == [
        "contains-stop-word"
    ]
    assert punctuation["results"] == []
    assert punctuation["has_more"] is False


def test_text_search_and_time_helpers_cover_edge_forms() -> None:
    assert _clean_text("  hello  ") == "hello"
    assert _clean_text("x" * (MAX_TEXT_LENGTH + 4)) == "x" * MAX_TEXT_LENGTH
    with pytest.raises(ValueError, match="must be a string"):
        _clean_text(3)

    assert _title("  many\n  spaces  ") == "many spaces"
    assert _stem("stories") == "story"
    assert _stem("running") == "run"
    assert _stem("cars") == "cars"
    assert _stem("glass") == "glass"
    assert _stem("cat") == "cat"
    assert _tokens("The stories and running cars") == {"story", "run", "cars"}

    value = "prefix " * 100 + "needle phrase" + " suffix" * 100
    excerpt = _excerpt(value, "needle phrase")
    assert excerpt.startswith("…")
    assert "needle phrase" in excerpt
    assert excerpt.endswith("…")
    assert _excerpt("short text", "missing") == "short text"

    aware = _parse_time("2026-09-13T10:00:00+01:00")
    naive = _parse_time("2026-09-13T10:00:00")
    invalid = _parse_time("not-a-time")
    assert aware.utcoffset() is not None
    assert naive.tzinfo is not None
    assert invalid == datetime.min.replace(tzinfo=archive_module.dt_util.UTC)


@pytest.mark.parametrize("partition", ["2026-07", "2026-08", "2026-09"])
@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_partial_initialize_retry_publishes_one_complete_generation(
    partition, failure
):
    storage = FakeArchiveStorage()
    sessions = [_session(f"session-{month}") for month in ("07", "08", "09")]
    storage.metadata = {
        "sessions": [asdict(session) for session in sessions],
        "active": {"browser": sessions[0].session_id},
        "partitions": ["2026-07", "2026-08", "2026-09"],
    }
    for month, session in zip(("07", "08", "09"), sessions, strict=True):
        storage.partitions[f"2026-{month}"] = {
            "turns": [
                asdict(
                    _turn(
                        session.session_id,
                        turn_id=f"turn-{month}",
                        timestamp=f"2026-{month}-01T10:01:00+00:00",
                    )
                )
            ]
        }
    load = storage.async_load_partition
    failed = False

    async def fail_once(month):
        nonlocal failed
        if month == partition and not failed:
            failed = True
            raise failure()
        return await load(month)

    storage.async_load_partition = fail_once
    archive = ConversationArchive(storage, "agent-1")
    if failure is OSError:
        await archive.async_initialize()
        assert archive.initialized
        assert archive._repair_required
        assert sum(len(turns) for turns in archive._turns.values()) == 2
        with pytest.raises(ValueError, match="storage needs repair"):
            await archive.async_backup_data()
        assert len(storage.partitions) == 3
        fresh = ConversationArchive(storage, "agent-1")
        await fresh.async_initialize()
        assert len((await fresh.async_backup_data())["turns"]) == 3
        return
    with pytest.raises(failure):
        await archive.async_initialize()
    assert not archive._initialized
    assert (
        not archive._sessions
        and not archive._turns
        and not archive._active
        and not archive._partitions
    )
    await archive.async_initialize()
    fresh = ConversationArchive(storage, "agent-1")
    await fresh.async_initialize()
    assert await archive.async_backup_data() == await fresh.async_backup_data()
    result = await archive.async_backup_data()
    assert (
        len({turn["turn_id"] for turn in result["turns"]}) == len(result["turns"]) == 3
    )
    ConversationArchive.validate_backup_data(result, "agent-1")


async def test_private_titles_are_cleared_migrated_and_not_reimported():
    archive = await _archive()
    storage = archive._storage
    session = await archive.async_begin_session(
        "browser",
        user_scope("alice", source="authenticated_user"),
        "ha-private",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text="PRIVATE_TITLE_MARKER",
        assistant_text="Answer",
        successful=True,
    )
    await archive.async_make_private(session.session_id)
    assert "PRIVATE_TITLE_MARKER" not in str(storage.metadata)
    assert "PRIVATE_TITLE_MARKER" not in str(await archive.async_backup_data())
    storage.metadata["sessions"][0]["title"] = "LEGACY_PRIVATE_TITLE"
    legacy = ConversationArchive(storage, "agent-1")
    await legacy.async_initialize()
    assert legacy._sessions[session.session_id].title == ""
    assert "LEGACY_PRIVATE_TITLE" not in str(storage.metadata)
    old_backup = await legacy.async_backup_data()
    old_backup["sessions"][0]["title"] = "OLD_EXPORTED_TITLE"
    sessions, turns = ConversationArchive.validate_backup_data(old_backup, "agent-1")
    await legacy.async_replace_backup(sessions, turns)
    assert "OLD_EXPORTED_TITLE" not in str(await legacy.async_backup_data())


@pytest.mark.parametrize("count", [49, 50, 51, 200])
async def test_date_range_deletes_more_than_selected_limit_in_one_transaction(count):
    storage = FakeArchiveStorage()
    sessions = [_session(f"selected-{index}") for index in range(count)]
    controls = [
        _session("other", scope_id="user:bob"),
        _session("private", turn_count=0, retention_state="private"),
        replace(_session("outside"), last_message_at="2026-10-01T10:01:00+00:00"),
    ]
    storage.metadata = {
        "sessions": [asdict(session) for session in sessions + controls],
        "partitions": ["2026-09"],
        "active": {"browser": sessions[0].session_id},
    }
    storage.partitions["2026-09"] = {
        "turns": [
            asdict(_turn(session.session_id, turn_id=f"turn-{session.session_id}"))
            for session in sessions + [controls[0], controls[2]]
        ]
    }
    archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    before_writes = storage.metadata_save_count
    result = await archive.async_delete_date_range(
        "user:alice", "2026-09-01", "2026-09-30", confirm=True
    )
    assert result == {"deleted_sessions": count, "deleted_turns": count}
    assert set(archive._sessions) == {session.session_id for session in controls}
    assert not archive._active
    assert (
        storage.metadata_save_count - before_writes == 2
    )  # One intent and one final write.
    fresh = ConversationArchive(storage, "agent-1")
    await fresh.async_initialize()
    assert await archive.async_backup_data() == await fresh.async_backup_data()


@pytest.mark.parametrize("committed", [False, True])
async def test_legacy_private_title_cleanup_failure_retries_without_publication(
    committed,
):
    class MigrationStorage(FakeArchiveStorage):
        async def async_save_metadata(self, data):
            if self.metadata_save_count == 0:
                self.metadata_save_count += 1
                if committed:
                    self.metadata = deepcopy(data)
                raise OSError("Migration acknowledgement failed")
            await super().async_save_metadata(data)

    storage = MigrationStorage()
    private = replace(
        _session("private", turn_count=0, retention_state="private"),
        title="LEGACY_PRIVATE_MARKER",
    )
    retained = _session("retained", turn_count=0)
    storage.metadata = {
        "sessions": [asdict(private), asdict(retained)],
        "active": {},
        "partitions": [],
    }
    archive = ConversationArchive(storage, "agent-1")
    with pytest.raises(OSError):
        await archive.async_initialize()
    assert not archive._initialized and not archive._sessions and not archive._turns
    assert ("LEGACY_PRIVATE_MARKER" not in str(storage.metadata)) is committed
    await archive.async_initialize()
    assert archive._sessions["private"].title == ""
    assert archive._sessions["retained"].title == retained.title
    assert "LEGACY_PRIVATE_MARKER" not in str(storage.metadata)


@pytest.mark.parametrize("field,value", [
    ("session_id", []), ("title", {}), ("turn_count", "1"), ("turn_count", True),
    ("started_at", None), ("last_message_at", "not-a-date"),
    ("last_activity_at", 8), ("retention_state", "unknown"),
])
async def test_complete_invalid_session_does_not_poison_healthy_records(field, value):
    storage = CoverageArchiveStorage()
    malformed = asdict(_session("invalid")) | {field: value}
    storage.metadata = {"sessions": [malformed, asdict(_session())], "active": {"browser": "session-1"}, "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn())]}
    archive = await _coverage_archive(storage)
    assert archive.stats()["session_count"] == 1
    assert (await archive.async_search("user:alice", "running shoes"))["results"][0]["turn_id"] == "turn-1"
    original = deepcopy((storage.metadata, storage.partitions))
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_backup_data()
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_delete_session("user:alice", "session-1")
    assert (storage.metadata, storage.partitions) == original
    fresh = await _coverage_archive(storage)
    assert fresh.stats()["turn_count"] == 1


@pytest.mark.parametrize("field,value", [
    ("turn_id", []), ("session_id", {}), ("user_text", 42), ("assistant_text", []),
    ("successful", "yes"), ("run_id", {}), ("timestamp", None),
    ("timestamp", "2026-08-01T00:00:00+00:00"), ("session_id", "unknown"),
])
async def test_invalid_turns_counts_and_duplicates_preserve_original_generation(field, value):
    storage = CoverageArchiveStorage()
    storage.metadata = {"sessions": [asdict(_session(turn_count=99)), asdict(_session()) | {"title": "Duplicate loses"}], "active": {"browser": "session-1"}, "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn(turn_id="invalid")) | {field:value}, asdict(_turn()), asdict(_turn()) | {"user_text":"Duplicate loses"}]}
    archive = await _coverage_archive(storage)
    session = archive.active_session("browser")
    assert session.turn_count == 1 and session.title == "Archive title"
    assert archive.stats()["turn_count"] == 1
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_backup_data()
    assert len(storage.partitions["2026-09"]["turns"]) == 3
    assert len(storage.metadata["sessions"]) == 2
    assert (await _coverage_archive(storage)).stats()["turn_count"] == 1
    assert (await archive.async_search("user:alice", "Duplicate loses"))["results"] == []


@pytest.mark.parametrize("conflict", ["owner", "privacy"])
async def test_archive_quarantines_conflicting_session_id_without_purging(conflict):
    storage = CoverageArchiveStorage()
    original = asdict(_session(retention_state="private" if conflict == "privacy" else "retained"))
    duplicate = asdict(_session())
    if conflict == "owner":
        duplicate["scope_id"] = "user:bob"
    storage.metadata = {"sessions": [original, duplicate], "active": {"browser": "session-1"}, "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn())]}
    saved = deepcopy((storage.metadata, storage.partitions))
    archive = await _coverage_archive(storage)
    assert archive.active_session("browser") is None
    assert archive.needs_storage_repair
    assert archive.stats()["session_count"] == 0
    assert (storage.metadata, storage.partitions) == saved


@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("conflict", ["privacy", "ownership"])
async def test_archive_quarantines_conflicting_identity_in_malformed_duplicate(
    reverse_order, conflict
):
    storage = CoverageArchiveStorage()
    first = asdict(_session(retention_state="retained" if conflict == "privacy" else "private"))
    if conflict == "privacy":
        broken = {**first, "retention_state": "private", "started_at": "malformed"}
    else:
        broken = {**first, "scope_id": "user:bob", "title": 42}
    records = [broken, first] if reverse_order else [first, broken]
    storage.metadata = {
        "sessions": [*records, asdict(_session("healthy"))],
        "active": {"browser": "session-1"},
        "partitions": ["2026-09"],
    }
    storage.partitions["2026-09"] = {
        "turns": [asdict(_turn()), asdict(_turn(turn_id="healthy-turn", session_id="healthy"))],
    }
    saved = deepcopy((storage.metadata, storage.partitions))

    archive = await _coverage_archive(storage)

    assert archive.needs_storage_repair
    assert archive.active_session("browser") is None
    assert archive.stats()["session_count"] == 1
    assert archive.stats()["turn_count"] == 1
    for scope in ("user:alice", "user:bob"):
        with pytest.raises(ValueError, match="session not found"):
            await archive.async_get(scope, "session-1")
    assert (storage.metadata, storage.partitions) == saved
    assert storage.metadata_writes == []
    assert storage.partition_writes == []


async def test_archive_existing_metadata_requires_sessions_collection():
    storage = CoverageArchiveStorage()
    assert not (await _coverage_archive(storage)).needs_storage_repair
    storage.metadata = {"partitions": [], "active": {}}
    assert (await _coverage_archive(storage)).needs_storage_repair


@pytest.mark.parametrize("form", ["NFC", "NFD"])
async def test_archive_canonical_unicode_search_preserves_original_content(form):
    import unicodedata
    storage = CoverageArchiveStorage()
    content = unicodedata.normalize(form, "Café résumé at the station")
    storage.metadata = {"sessions": [asdict(_session())], "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn(user_text=content, assistant_text="Saved"))]}
    archive = await _coverage_archive(storage)
    first = await archive.async_search("user:alice", "café résumé")
    second = await archive.async_search("user:alice", unicodedata.normalize("NFD", "café résumé"))
    assert [row["turn_id"] for row in first["results"]] == [row["turn_id"] for row in second["results"]] == ["turn-1"]
    assert not (await archive.async_search("user:alice", "cafe resume"))["results"]
    assert (await archive.async_backup_data())["turns"][0]["user_text"] == content
    fresh = await _coverage_archive(storage)
    assert (await fresh.async_search("user:alice", "café résumé"))["results"]


async def test_archive_search_keeps_combining_marks_in_matches_and_excerpts():
    storage = CoverageArchiveStorage()
    storage.metadata = {"sessions": [asdict(_session())], "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {
        "turns": [
            asdict(_turn(user_text="खोलो ☀️", assistant_text="Saved")),
            asdict(
                _turn(
                    turn_id="turn-2", user_text="Request " * 100 + "खेलो",
                    assistant_text="Saved",
                )
            ),
        ]
    }
    archive = await _coverage_archive(storage)
    rows = (await archive.async_search("user:alice", "खेलो"))["results"]
    assert [row["turn_id"] for row in rows] == ["turn-2"]
    assert "खेलो" in rows[0]["excerpt"]
    assert (await archive.async_search("user:alice", "❤️"))["results"] == []


async def test_record_repair_partition_failure_replays_durable_journal_without_partial_publication():
    storage = _RecoveringArchiveStorage()
    storage.metadata = {"sessions": [asdict(_session(turn_count=5))], "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn())]}
    storage.fail_next_partition = True
    archive = ConversationArchive(storage, "agent-1")
    with pytest.raises(OSError):
        await archive.async_initialize()
    assert not archive._initialized and not archive._sessions
    assert "pending_partitions" in storage.metadata
    await archive.async_initialize()
    assert archive.stats()["turn_count"] == 1
    assert "pending_partitions" not in storage.metadata
    assert len(storage.partitions["2026-09"]["turns"]) == 1


async def test_loaded_private_session_cannot_retain_or_back_up_inconsistent_turns():
    storage = CoverageArchiveStorage()
    storage.metadata = {"sessions": [asdict(_session(retention_state="private"))], "partitions": ["2026-09"]}
    storage.partitions["2026-09"] = {"turns": [asdict(_turn(user_text="PRIVATE_RECORD_MARKER"))]}
    archive = await _coverage_archive(storage)
    assert archive.stats()["turn_count"] == 0
    assert "PRIVATE_RECORD_MARKER" not in str(await archive.async_backup_data())
    assert "PRIVATE_RECORD_MARKER" not in str(storage.partitions)
    assert (await _coverage_archive(storage)).stats()["turn_count"] == 0


@pytest.mark.parametrize("private", [False, True])
async def test_enabling_household_retention_starts_future_boundary(private):
    archive = await _archive()
    storage = archive._storage
    options = dict(
        archive_enabled=True, shared_archive_enabled=False, inactivity_minutes=30
    )
    scope = shared_scope(source="device_mapping")
    first = await archive.async_begin_session("key", scope, "chat", **options)
    assert (
        await archive.async_record_turn(
            first.session_id,
            run_id=None,
            user_text="private old content",
            assistant_text="old reply",
            successful=True,
        )
        is None
    )
    if private:
        await archive.async_make_private(first.session_id)
    options["shared_archive_enabled"] = True
    second = await archive.async_begin_session("key", scope, "chat", **options)
    if private:
        assert second.session_id == first.session_id
        assert second.retention_state == "unretained_private"
        assert storage.metadata is None
        assert await archive.async_record_turn(
            second.session_id,
            run_id=None,
            user_text="another private turn",
            assistant_text="another reply",
            successful=True,
        ) is None
        resumed = await archive.async_resume_saving(
            "key", second.session_id, scope, shared_archive_enabled=True
        )
        assert resumed.retention_state == "retained"
        assert resumed.session_id != second.session_id
    else:
        assert second.session_id != first.session_id
        assert second.retention_state == "retained"
        await archive.async_record_turn(
            second.session_id,
            run_id=None,
            user_text="future content",
            assistant_text="future reply",
            successful=True,
        )
        assert archive.stats()["turn_count"] == 1
    assert "private old content" not in str(storage.metadata) + str(storage.partitions)


async def test_archive_turn_sequence_stays_within_native_storage_range():
    from homeassistant.helpers.json import json_bytes
    from homeassistant.util.json import json_loads

    largest = (1 << 64) - 1
    session = _session()
    turn = replace(_turn(), sequence=largest)
    raw = json_loads(json_bytes({"sessions": [asdict(session)], "turns": [asdict(turn)]}))
    sessions, turns = ConversationArchive.validate_backup_data(raw, "agent-1")
    assert turns[0].sequence == largest
    raw["turns"][0]["sequence"] = largest + 1
    with pytest.raises(ValueError):
        ConversationArchive.validate_backup_data(raw, "agent-1")

    archive = await _archive()
    await archive.async_replace_backup(sessions, turns)
    before = await archive.async_backup_data()
    with pytest.raises(ValueError, match="sequence exceeds storage capacity"):
        await archive.async_record_turn(
            session.session_id, run_id=None, user_text="input",
            assistant_text="output", successful=True,
        )
    assert await archive.async_backup_data() == before


@pytest.mark.parametrize(("day", "hours"), [("2026-03-29", 23), ("2026-10-25", 25)])
def test_whole_session_date_preview_includes_both_sides_of_dst_day(day, hours):
    start, end = archive_module._local_date_bounds(day, day, ZoneInfo("Europe/Dublin"))
    assert end - start == timedelta(hours=hours)
    before, last = start - timedelta(seconds=1), end - timedelta(seconds=1)
    sessions = {
        "ends_today": replace(
            _session("ends_today"),
            started_at=before.isoformat(),
            last_message_at=start.isoformat(),
        ),
        "continues": replace(
            _session("continues"),
            started_at=last.isoformat(),
            last_message_at=end.isoformat(),
        ),
    }
    turns = {
        "ends_today": tuple(
            _turn("ends_today", timestamp=t.isoformat()) for t in (before, start)
        ),
        "continues": tuple(
            _turn("continues", timestamp=t.isoformat()) for t in (last, end)
        ),
    }
    preview = archive_module._preview_delete_range(
        sessions, turns, "user:alice", start, end
    )
    assert [row["session_id"] for row in preview["sessions"]] == ["ends_today"]
    assert preview["turn_count"] == 2 and preview["earlier_turn_count"] == 1
    assert "Home Assistant local dates" in preview["confirmation"]
    assert "stay intact" in preview["confirmation"]
    assert "including earlier" in preview["date_selection"]
    empty = archive_module._preview_delete_range(
        {"continues": sessions["continues"]}, turns, "user:alice", start, end
    )
    assert empty["session_count"] == 0
    assert "stay intact" in empty["date_selection"]
    assert (
        preview["remaining_in_range_turn_count"]
        == empty["remaining_in_range_turn_count"]
        == 1
    )
    assert (
        archive_module._preview_delete_range(sessions, turns, "user:bob", start, end)[
            "remaining_in_range_turn_count"
        ]
        == 0
    )
