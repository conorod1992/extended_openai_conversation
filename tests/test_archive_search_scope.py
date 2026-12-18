"""Management archive results must respect both scope and retention."""

from datetime import UTC

from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    _archive_search_sync,
)


def test_only_retained_conversations_from_requested_scope_reach_results_or_counts():
    stamp = "2026-01-03T12:00:00+00:00"
    sessions = {}
    turns = {}
    for key, scope, state in [
        ("mine", "user:a", "retained"),
        ("other", "user:b", "retained"),
        ("gone", "user:a", "deleted"),
    ]:
        sessions[key] = ArchiveSession(
            session_id=key,
            home_assistant_conversation_id=None,
            agent_subentry_id="agent",
            scope_id=scope,
            scope_type="user",
            scope_source="user",
            source_device_id=None,
            started_at=stamp,
            last_message_at=stamp,
            title=key,
            turn_count=1,
            retention_state=state,
        )
        turns[key] = [
            ArchiveTurn(key, key, None, stamp, "Where are the keys?", key, True)
        ]
    result = _archive_search_sync(
        sessions, turns, "user:a", "keys", None, None, 0, 10, UTC
    )
    assert [item["session_id"] for item in result["results"]] == ["mine"]
    assert result["total"] == 1
