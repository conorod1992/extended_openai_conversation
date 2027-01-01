"""Conversation-level orchestration tests for retained-data tools."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.extended_openai_conversation_responses import conversation
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_MEMORY_MODE,
    CONF_SHARED_ARCHIVE_ENABLED,
    CONF_TEMPORARY_MEMORY,
    MEMORY_MODE_MANUAL,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ConversationArchive,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.memory import MemoryRecord, memory_revision
from custom_components.extended_openai_conversation_responses.scope import user_scope
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemoryRecord,
)
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from tests.test_conversation_archive import _RecoveringArchiveStorage, _archive
from tests.test_persistence_compatibility_fixtures import ArchiveFixtureStorage, _fixture


def _agent(options: dict | None = None) -> ExtendedOpenAIAgentEntity:
    """Build the narrow entity surface needed by the tool dispatchers."""
    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    retained_data_options = {
        CONF_MEMORY_MODE: MEMORY_MODE_MANUAL,
        CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
    }
    retained_data_options.update(options or {})
    entity.subentry = SimpleNamespace(data=retained_data_options)
    entity._effective_guest_policy = lambda: SimpleNamespace(
        guest_active=False,
        shared_memory_read=True,
        shared_memory_write=True,
        temporary_memory=True,
    )
    return entity


def _llm_context(user_id: str = "user-1") -> SimpleNamespace:
    return SimpleNamespace(context=SimpleNamespace(user_id=user_id))


def _memory_record() -> MemoryRecord:
    return MemoryRecord(
        memory_id="memory-1",
        user_id="user-1",
        content="Oscar is the user's dog.",
        category="pets",
        source="explicit",
        created_at="2026-09-11T12:00:00+00:00",
        updated_at="2026-09-11T12:00:00+00:00",
    )


def _temporary_record() -> TemporaryMemoryRecord:
    return TemporaryMemoryRecord(
        memory_id="temporary-1",
        scope_id="conversation:test",
        content="The oven is preheating.",
        category="activity",
        source="automatic",
        expires_at="2026-09-11T22:00:00+00:00",
        created_at="2026-09-11T20:00:00+00:00",
        updated_at="2026-09-11T20:05:00+00:00",
        owner_scope_id="user:user-1",
    )


async def test_persistent_memory_dispatcher_routes_read_and_write_operations() -> None:
    """The conversation boundary preserves scopes, options, and serialized results."""
    entity = _agent()
    record = _memory_record()
    entity._memory = SimpleNamespace(
        async_list_page=AsyncMock(return_value=([record], False)),
        async_update=AsyncMock(return_value=record),
        async_delete=AsyncMock(return_value=1),
    )
    entity._async_search_memories = AsyncMock(return_value=([record], "lexical"))
    llm_context = _llm_context()

    searched = await entity._async_execute_memory_tool(
        "search",
        {"query": "dog", "category": "pets", "limit": 3},
        llm_context,
    )
    listed = await entity._async_execute_memory_tool(
        "list",
        {"category": "pets", "limit": 4, "offset": 2},
        llm_context,
    )
    updated = await entity._async_execute_memory_tool(
        "update",
        {
            "memory_id": "memory-1",
            "intent": "user_request",
            "expected_revision": memory_revision(record),
            "content": "Oscar is a Cavachon.",
            "clear_fields": ["subject"],
        },
        llm_context,
    )
    deleted = await entity._async_execute_memory_tool(
        "delete", {"intent": "user_request", "targets": [{"memory_id": "memory-1", "expected_revision": memory_revision(record)}]}, llm_context
    )

    entity._async_search_memories.assert_awaited_once_with(
        ["user-1"], "dog", 4, "pets", offset=0, ranking=None
    )
    entity._memory.async_list_page.assert_awaited_once_with(
        ["user-1"], "pets", 4, 2
    )
    entity._memory.async_update.assert_awaited_once_with(
        "user-1",
        "memory-1",
        "Oscar is a Cavachon.",
        None,
        clear_fields=["subject"],
        expected_revision=memory_revision(record),
        allow_explicit_edit=True,
        model_origin=True,
    )
    entity._memory.async_delete.assert_awaited_once_with(
        "user-1", ["memory-1"],
        expected_revisions={"memory-1": memory_revision(record)},
        allow_explicit_delete=True,
    )
    assert searched["memories"][0]["memory_id"] == "memory-1"
    assert listed["memories"][0]["memory_id"] == "memory-1"
    assert updated["status"] == "updated"
    assert updated["memory"]["memory_id"] == "memory-1"
    assert deleted == {"status": "deleted", "deleted": 1}


async def test_temporary_memory_dispatcher_uses_request_scope_for_all_mutations() -> None:
    """Temporary-memory tools cannot silently escape the request-derived scope."""
    entity = _agent()
    record = _temporary_record()
    entity._temporary_memory = SimpleNamespace(
        async_add=AsyncMock(
            return_value={"status": "created", "memory": {"memory_id": "temporary-1"}}
        ),
        async_update=AsyncMock(return_value=record),
        async_delete=AsyncMock(return_value=1),
    )
    scope_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), scope=user_scope("user-1", source="test"))
    )
    temporary_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), temporary_scope="conversation:test")
    )
    try:
        created = await entity._async_execute_temporary_memory_tool(
            "add",
            {
                "content": "The oven is preheating.",
                "expires_at": "2026-09-11T22:00:00+00:00",
                "category": "activity",
            },
        )
        updated = await entity._async_execute_temporary_memory_tool(
            "update",
            {
                "memory_id": "temporary-1",
                "content": "The oven is ready.",
                "expires_at": "2026-09-11T22:30:00+00:00",
                "category": "activity",
                "expected_revision": "reviewed-revision",
            },
        )
        deleted = await entity._async_execute_temporary_memory_tool(
            "delete", {"memory_ids": ["temporary-1"]}
        )
    finally:
        conversation._ACTIVE_TURN.reset(temporary_token)
        conversation._ACTIVE_TURN.reset(scope_token)

    entity._temporary_memory.async_add.assert_awaited_once_with(
        "conversation:test",
        "The oven is preheating.",
        "2026-09-11T22:00:00+00:00",
        "activity",
    )
    entity._temporary_memory.async_update.assert_awaited_once_with(
        "conversation:test",
        "temporary-1",
        "The oven is ready.",
        "2026-09-11T22:30:00+00:00",
        "activity",
        source="automatic",
        expected_revision="reviewed-revision",
    )
    entity._temporary_memory.async_delete.assert_awaited_once_with(
        "conversation:test", ["temporary-1"]
    )
    assert created["status"] == "created"
    assert updated["status"] == "updated"
    assert updated["memory"]["memory_id"] == "temporary-1"
    assert deleted == {"status": "deleted", "deleted": 1}


@pytest.mark.parametrize(
    "preview_first", [False, True], ids=["direct", "same-turn-preview"]
)
async def test_model_date_range_cannot_delete_turns_outside_requested_dates(
    monkeypatch,
    preview_first,
):
    archive = await _archive()
    entity = _agent({CONF_ARCHIVE_ENABLED: True})
    entity._archive = archive
    scope = user_scope("alice", source="test")
    # Both turns are on 12 July UTC and on different dates in Home Assistant.
    before = datetime.fromisoformat("2026-07-12T22:58:00+00:00")
    after = datetime.fromisoformat("2026-07-12T23:02:00+00:00")
    with monkeypatch.context() as clock:
        clock.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("Europe/Dublin"))
        clock.setattr(dt_util, "utcnow", lambda: before)
        session = await archive.async_begin_session(
            "test-session",
            scope,
            "test-conversation",
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text="Yesterday's turn",
            assistant_text="Answer",
            successful=True,
        )
        clock.setattr(dt_util, "utcnow", lambda: after)
        await archive.async_record_turn(
            session.session_id,
            run_id=None,
            user_text="Today's turn",
            assistant_text="Answer",
            successful=True,
        )
        token = conversation._ACTIVE_TURN.set(
            replace(
                conversation._ACTIVE_TURN.get(),
                scope=scope,
                archive=("test-session", session.session_id),
            )
        )
        try:
            dates = {"start_date": "2026-07-13", "end_date": "2026-07-13"}
            if preview_first:
                preview = await entity._async_execute_archive_tool(
                    "delete_range", {**dates, "confirm": False}
                )
                assert preview["status"] == "user_confirmation_required"
            denied = await entity._async_execute_archive_tool(
                "delete_range", {**dates, "confirm": True}
            )
            assert denied["status"] == "user_confirmation_required"
            assert denied["earlier_turn_count"] == 1
            assert denied["turn_count"] == 2
            assert "Conversation history" in denied["confirmation"]
            assert len((await archive.async_backup_data())["turns"]) == 2

            allowed = await entity._async_execute_archive_tool(
                "delete_range", {**dates, "start_date": "2026-07-12", "confirm": True}
            )
            assert allowed == {"deleted_sessions": 1, "deleted_turns": 2}
        finally:
            conversation._ACTIVE_TURN.reset(token)


async def test_reused_archive_session_can_go_private_after_a_failed_append(hass):
    entity = _agent({CONF_ARCHIVE_ENABLED: True})
    entity.hass = hass
    entity.entry = SimpleNamespace(entry_id="entry")
    entity.subentry.subentry_id = "agent-1"
    policy = GuestCapabilityPolicy.unrestricted()
    entity._effective_guest_policy = lambda: policy
    storage = _RecoveringArchiveStorage()
    entity._archive = archive = ConversationArchive(storage, "agent-1")
    await archive.async_initialize()
    scope = user_scope("alice", source="authenticated_user")
    key = "conversation:open"
    session = await entity._async_begin_archive_session(key, scope, "open", policy)
    assert session is not None
    storage.fail_next_partition = True
    await entity._async_archive_turn(
        session,
        None,
        SimpleNamespace(text="previous turn"),
        None,
        successful=False,
        public_reply="Reply",
    )
    status = hass.data[SUBSYSTEM_STATUS_KEY][("entry", "agent-1")]["archive"]
    assert status["status"] == "failed"
    assert status["write_available"] is True

    current = await entity._async_begin_archive_session(key, scope, "open", policy)
    assert current is not None and current.session_id == session.session_id
    token = conversation._ACTIVE_TURN.set(
        conversation.ConversationTurnContext(
            scope=scope, archive=(key, current.session_id)
        )
    )
    try:
        assert entity._archive_session_available
        await entity._async_execute_archive_tool("private", {})
        await entity._async_archive_turn(
            current,
            None,
            SimpleNamespace(text="Stop saving this conversation"),
            None,
            successful=False,
            public_reply="Now private",
        )
    finally:
        conversation._ACTIVE_TURN.reset(token)
    assert archive.active_session(key).retention_state == "private"
    assert archive.stats()["turn_count"] == 0
    assert "Stop saving this conversation" not in str(storage.partitions)


@pytest.mark.parametrize("include_expired", [False, True])
async def test_archive_read_tools_survive_unavailable_session_storage(
    hass, monkeypatch, include_expired
) -> None:
    entity = _agent(
        {CONF_ARCHIVE_ENABLED: True, CONF_ARCHIVE_MODEL_SEARCH_ENABLED: True}
    )
    entity.hass = hass
    entity.entry = SimpleNamespace(entry_id="entry")
    entity.subentry.subentry_id = "agent-1"
    payload = _fixture("archive_mixed_corrupt.json")
    session = payload["metadata"]["sessions"][0]
    turn = payload["partitions"]["2026-09"]["turns"][0]
    now = dt_util.utcnow()
    expired = now - timedelta(days=90)
    old_session, old_turn = deepcopy(session), deepcopy(turn)
    session.update(started_at=now.isoformat(), last_message_at=now.isoformat())
    turn["timestamp"] = now.isoformat()
    old_session.update(
        session_id="session-expired",
        started_at=expired.isoformat(),
        last_message_at=expired.isoformat(),
    )
    old_turn.update(
        turn_id="turn-expired",
        session_id="session-expired",
        timestamp=expired.isoformat(),
    )
    payload["partitions"] = {
        now.strftime("%Y-%m"): {"turns": [turn, "broken-turn"]},
    }
    if include_expired:
        payload["metadata"]["sessions"].append(old_session)
        payload["partitions"][expired.strftime("%Y-%m")] = {"turns": [old_turn]}
    payload["metadata"]["partitions"] = list(payload["partitions"])
    archive = ConversationArchive(ArchiveFixtureStorage(payload), "agent-1")
    await archive.async_initialize()
    monkeypatch.setattr(conversation, "async_get_archive", AsyncMock(return_value=archive))
    await entity._async_initialize_archive(True)
    assert entity._archive is archive
    assert archive.scope_counts() == {"user:alice": 1}
    statuses = hass.data[SUBSYSTEM_STATUS_KEY][("entry", "agent-1")]
    assert statuses["archive"] == {
        "configured": True,
        "status": "failed",
        "error_type": "StorageRepairRequired",
        "read_available": True,
    }
    scope = user_scope("alice", source="authenticated_user")
    session = await entity._async_begin_archive_session(
        "conversation:new-chat", scope, "new-chat", SimpleNamespace(archive_retention=True)
    )
    assert session is None
    assert entity._archive.stats()["storage_repair_required"]
    status = hass.data[SUBSYSTEM_STATUS_KEY][("entry", "agent-1")]["archive"]
    assert status["status"] == "failed"
    assert status["read_available"] is True

    token = conversation._ACTIVE_TURN.set(conversation.ConversationTurnContext(scope=scope))
    try:
        fetched = await entity._async_execute_archive_tool("get", {"session_id": "session-good"})
        assert fetched["turns"][0]["turn_id"] == "turn-good"
        searched = await entity._async_execute_archive_tool("search", {"query": "Hello"})
        assert [match["session_id"] for match in searched["results"]] == ["session-good"]
        with pytest.raises(ValueError, match="conversation session not found"):
            await entity._async_execute_archive_tool("get", {"session_id": "session-expired"})
        with pytest.raises(RuntimeError, match="active conversation session is unavailable"):
            await entity._async_execute_archive_tool("private", {})
    finally:
        conversation._ACTIVE_TURN.reset(token)

    other_scope = user_scope("bob", source="authenticated_user")
    token = conversation._ACTIVE_TURN.set(conversation.ConversationTurnContext(scope=other_scope))
    try:
        with pytest.raises(ValueError, match="conversation session not found"):
            await entity._async_execute_archive_tool("get", {"session_id": "session-good"})
        searched = await entity._async_execute_archive_tool("search", {"query": "Hello"})
        assert searched["results"] == []
    finally:
        conversation._ACTIVE_TURN.reset(token)


async def test_archive_dispatcher_routes_session_operations_and_resume_boundary() -> None:
    """Archive tools use the active owner/session and publish a resumed session."""
    entity = _agent(
        {
            CONF_ARCHIVE_MODEL_SEARCH_ENABLED: True,
            CONF_SHARED_ARCHIVE_ENABLED: True,
        }
    )
    resumed_session = SimpleNamespace(
        session_id="session-2", retention_state="retained"
    )
    entity._archive = SimpleNamespace(
        async_search=AsyncMock(return_value={"results": []}),
        async_get=AsyncMock(return_value={"session_id": "selected"}),
        async_make_private=AsyncMock(return_value={"deleted_turns": 2}),
        async_resume_saving=AsyncMock(return_value=resumed_session),
        async_delete_session=AsyncMock(return_value={"deleted_turns": 1}),
        async_delete_selected=AsyncMock(return_value={"deleted_sessions": 2}),
        async_preview_delete_date_range=AsyncMock(
            return_value={"earlier_turn_count": 1}
        ),
        async_delete_date_range=AsyncMock(return_value={"deleted_sessions": 3}),
    )
    scope = user_scope("alice", source="test")
    scope_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), scope=scope)
    )
    archive_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), archive=("session-key", "session-1"))
    )
    try:
        searched = await entity._async_execute_archive_tool(
            "search",
            {
                "query": "restaurant",
                "start_date": "2026-09-01",
                "end_date": "2026-09-11",
                "limit": 3,
            },
        )
        fetched = await entity._async_execute_archive_tool(
            "get", {"session_id": "selected", "start_turn": 2, "limit": 4}
        )
        private = await entity._async_execute_archive_tool("private", {})
        resumed = await entity._async_execute_archive_tool("resume", {})
        assert conversation._ACTIVE_TURN.get().archive == ("session-key", "session-2")
        current_deleted = await entity._async_execute_archive_tool(
            "delete_current", {}
        )
        selected_deleted = await entity._async_execute_archive_tool(
            "delete_selected",
            {"session_ids": ["session-2", "selected"], "confirm": True},
        )
        range_preview = await entity._async_execute_archive_tool(
            "delete_range",
            {"start_date": "2026-09-01", "end_date": "2026-09-11", "confirm": False},
        )
        entity._archive.async_delete_date_range.assert_not_awaited()
        range_deleted = await entity._async_execute_archive_tool(
            "delete_range",
            {
                "start_date": "2026-09-01",
                "end_date": "2026-09-11",
                "confirm": True,
            },
        )
    finally:
        conversation._ACTIVE_TURN.reset(archive_token)
        conversation._ACTIVE_TURN.reset(scope_token)

    entity._archive.async_search.assert_awaited_once_with(
        "user:alice",
        "restaurant",
        start_date="2026-09-01",
        end_date="2026-09-11",
        limit=3,
        offset=0,
    )
    entity._archive.async_get.assert_awaited_once_with(
        "user:alice", "selected", 2, 4, text_offset=0
    )
    entity._archive.async_make_private.assert_awaited_once_with("session-1")
    entity._archive.async_resume_saving.assert_awaited_once_with(
        "session-key", "session-1", scope, shared_archive_enabled=True
    )
    entity._archive.async_delete_session.assert_awaited_once_with(
        "user:alice", "session-2"
    )
    entity._archive.async_delete_selected.assert_awaited_once_with(
        "user:alice", ["session-2", "selected"], confirm=True
    )
    entity._archive.async_delete_date_range.assert_awaited_once_with(
        "user:alice", "2026-09-01", "2026-09-11", confirm=True, allow_outside_range=False
    )
    entity._archive.async_preview_delete_date_range.assert_awaited_once_with(
        "user:alice", "2026-09-01", "2026-09-11"
    )
    assert range_preview == {"earlier_turn_count": 1}
    assert searched == {"results": []}
    assert fetched == {"session_id": "selected"}
    assert private == {"deleted_turns": 2}
    assert resumed == {
        "private_mode_enabled": False,
        "session_id": "session-2",
        "future_turns_retained": True,
        "private_content_restored": False,
    }
    assert current_deleted == {"session_id": "session-2", "deleted_turns": 1}
    assert selected_deleted == {"deleted_sessions": 2}
    assert range_deleted == {"deleted_sessions": 3}


async def test_conversation_tool_dispatchers_reject_malformed_control_arguments() -> None:
    """Malformed routing/control arguments fail before reaching retained stores."""
    entity = _agent({CONF_ARCHIVE_MODEL_SEARCH_ENABLED: True})
    entity._memory = SimpleNamespace(async_list=AsyncMock())
    entity._temporary_memory = SimpleNamespace(async_delete=AsyncMock())
    entity._archive = SimpleNamespace(async_delete_date_range=AsyncMock())

    with pytest.raises(ValueError, match="query, category, or limit"):
        await entity._async_execute_memory_tool(
            "search", {"query": "dog", "limit": True}, _llm_context()
        )

    temporary_scope_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), scope=user_scope("user-1", source="test"))
    )
    temporary_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), temporary_scope="conversation:test")
    )
    try:
        with pytest.raises(ValueError, match="memory_ids must be a list of strings"):
            await entity._async_execute_temporary_memory_tool(
                "delete", {"memory_ids": "temporary-1"}
            )
    finally:
        conversation._ACTIVE_TURN.reset(temporary_token)
        conversation._ACTIVE_TURN.reset(temporary_scope_token)

    scope_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), scope=user_scope("alice", source="test"))
    )
    archive_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), archive=("session-key", "session-1"))
    )
    try:
        with pytest.raises(ValueError, match="start_date and end_date are required"):
            await entity._async_execute_archive_tool(
                "delete_range", {"start_date": "2026-09-01", "confirm": True}
            )
    finally:
        conversation._ACTIVE_TURN.reset(archive_token)
        conversation._ACTIVE_TURN.reset(scope_token)

    entity._memory.async_list.assert_not_awaited()
    entity._temporary_memory.async_delete.assert_not_awaited()
    entity._archive.async_delete_date_range.assert_not_awaited()


@pytest.mark.parametrize(
    ("function_type", "dispatcher", "expected_args"),
    [
        ("guest_mode", "_async_execute_guest_mode_tool", ({"value": 1},)),
        ("archive", "_async_execute_archive_tool", ("operation", {"value": 1})),
        (
            "knowledge",
            "_async_execute_knowledge_tool",
            ("operation", {"value": 1}),
        ),
        (
            "temporary_memory",
            "_async_execute_temporary_memory_tool",
            ("operation", {"value": 1}),
        ),
    ],
)
async def test_integration_tool_boundary_routes_and_serializes_results(
    function_type, dispatcher, expected_args
) -> None:
    """Integration-owned tools return one provider-compatible result shape."""
    entity = _agent()
    entity._attr_entity_id = "conversation.test"
    handler = AsyncMock(return_value={"status": "ok", "type": function_type})
    setattr(entity, dispatcher, handler)
    tool_input = llm.ToolInput(
        id="call-1",
        tool_name=f"{function_type}_operation",
        tool_args={"value": 1},
        external=True,
    )
    function_tool = {
        "function": {"type": function_type, "operation": "operation"}
    }

    result = await entity._execute_function_tool(
        function_tool, tool_input, _llm_context(), []
    )

    handler.assert_awaited_once_with(*expected_args)
    assert result.tool_call_id == "call-1"
    assert result.tool_name == f"{function_type}_operation"
    assert json.loads(tool_result_data(result)["result"]) == {
        "status": "ok",
        "type": function_type,
    }


@pytest.mark.parametrize(
    ("function_type", "error", "expected"),
    [
        (
            "memory",
            RuntimeError("persistent memory is unavailable"),
            {"status": "error", "error": "persistent memory is unavailable"},
        ),
        (
            "temporary_memory",
            OSError("store offline"),
            {
                "status": "unavailable",
                "error": "Memory is temporarily unavailable",
            },
        ),
        (
            "knowledge",
            OSError("index offline"),
            {
                "status": "unavailable",
                "error": "Knowledge Library is temporarily unavailable",
            },
        ),
    ],
)
async def test_integration_tool_boundary_normalizes_expected_and_store_failures(
    function_type, error, expected
) -> None:
    """Tool failures remain structured without exposing backend exception details."""
    entity = _agent()
    entity._attr_entity_id = "conversation.test"
    dispatcher = {
        "memory": "_async_execute_memory_tool",
        "temporary_memory": "_async_execute_temporary_memory_tool",
        "knowledge": "_async_execute_knowledge_tool",
    }[function_type]
    setattr(entity, dispatcher, AsyncMock(side_effect=error))
    tool_input = llm.ToolInput(
        id="call-1",
        tool_name=f"{function_type}_operation",
        tool_args={},
        external=True,
    )

    result = await entity._execute_function_tool(
        {"function": {"type": function_type, "operation": "operation"}},
        tool_input,
        _llm_context(),
        [],
    )

    assert json.loads(tool_result_data(result)["result"]) == expected


async def test_conversation_lifecycle_tool_captures_active_session_ids() -> None:
    """A start-fresh tool result schedules cleanup for the exact active sessions."""
    entity = _agent()
    entity._attr_entity_id = "conversation.test"
    lifecycle_token = conversation.begin_conversation_lifecycle()
    group_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), function_group_session=SimpleNamespace(session_key="state-session"))
    )
    memory_token = conversation._ACTIVE_TURN.set(
        replace(conversation._ACTIVE_TURN.get(), memory_session=("memory-session", 15))
    )
    tool_input = llm.ToolInput(
        id="call-1",
        tool_name="start_fresh_conversation",
        tool_args={},
        external=True,
    )
    try:
        result = await entity._execute_function_tool(
            {
                "function": {
                    "type": "conversation_lifecycle",
                    "operation": "start_fresh",
                }
            },
            tool_input,
            _llm_context(),
            [],
        )
        reset = conversation.requested_conversation_reset()
    finally:
        conversation._ACTIVE_TURN.reset(memory_token)
        conversation._ACTIVE_TURN.reset(group_token)
        conversation.end_conversation_lifecycle(lifecycle_token)

    assert json.loads(tool_result_data(result)["result"])["status"] == "scheduled"
    assert reset is not None
    assert reset.state_session_id == "state-session"
    assert reset.memory_session_id == "memory-session"


async def test_hybrid_memory_pagination_keeps_the_first_pages_ranking():
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_MEMORY_RETRIEVAL_MODE,
        MEMORY_RETRIEVAL_HYBRID,
    )
    from custom_components.extended_openai_conversation_responses.memory import (
        EmbeddingBatch,
        PersistentMemory,
    )
    from tests.test_memory import FakeStorage
    from tests.test_memory_search_performance import _Storage, _record

    contents = ["The bin is in the kitchen", "The cat is in the kitchen"]
    contents += [f"Semaphore serial value {i}" for i in range(255)]
    records = [_record(f"m{i:03}", "user-1", text, "home") for i, text in enumerate(contents)]
    memory = PersistentMemory(_Storage(records), FakeStorage())
    await memory.async_initialize()

    async def embed(batch):
        return EmbeddingBatch(
            [[1.0, 0.0] if text == "kitchen" or "cat is" in text else [-1.0, 0.0] for text in batch],
            "fixture-model",
        )

    memory.set_embedding_provider(embed, "fixture-model")
    entity = _agent({CONF_MEMORY_RETRIEVAL_MODE: MEMORY_RETRIEVAL_HYBRID})
    entity._memory = memory
    arguments = {"query": "kitchen", "limit": 1}
    context = _llm_context()
    lexical = _agent()
    lexical._memory = memory
    with pytest.raises(ValueError, match="Hybrid ranking is unavailable"):
        await lexical._async_execute_memory_tool(
            "search", {**arguments, "ranking": "hybrid"}, context
        )
    page = await lexical._async_execute_memory_tool("search", arguments, context)
    assert page["ranking"] == "lexical"
    assert "ranking_revision" not in page
    first = await entity._async_execute_memory_tool("search", arguments, context)
    assert first["ranking"] == "lexical"
    assert first["memories"][0]["memory_id"] == "m000"

    # A separate fresh search finishes warming the same unchanged corpus.
    fresh = await entity._async_execute_memory_tool("search", arguments, context)
    assert fresh["ranking"] == "hybrid"
    assert fresh["memories"][0]["memory_id"] == "m001"
    with pytest.raises(ValueError, match="previous page"):
        await entity._async_execute_memory_tool("search", {**arguments, "offset": 1}, context)
    second = await entity._async_execute_memory_tool(
        "search", {**arguments, "offset": first["next_offset"], "ranking": first["ranking"]}, context
    )
    assert second["memories"][0]["memory_id"] == "m001"
    assert not second["has_more"]
    assert "ranking" not in second

    continuation = {
        **arguments,
        "offset": fresh["next_offset"],
        "ranking": fresh["ranking"],
        "ranking_revision": fresh["ranking_revision"],
    }
    with pytest.raises(ValueError, match="Hybrid ranking changed"):
        await entity._async_execute_memory_tool(
            "search", {**continuation, "ranking_revision": "0" * 64}, context
        )
    hybrid_second = await entity._async_execute_memory_tool("search", continuation, context)
    assert hybrid_second["memories"][0]["memory_id"] == "m000"
    with pytest.raises(ValueError, match="Hybrid ranking changed"):
        await entity._async_execute_memory_tool(
            "search", {**continuation, "query": "bin"}, context
        )
    memory.set_embedding_provider(None, "fixture-model")
    with pytest.raises(ValueError, match="Hybrid ranking is unavailable"):
        await entity._async_execute_memory_tool("search", continuation, context)
