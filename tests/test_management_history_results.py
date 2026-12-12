"""Tests for bounded management Usage and Conversation history results."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from threading import Event
from zoneinfo import ZoneInfo
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from custom_components.extended_openai_conversation_responses import (
    management_history_queries,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
    ConversationArchive,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    MAX_MANAGEMENT_HISTORY_OFFSET,
    archive_get_page,
    archive_list_page,
    archive_search_page,
    usage_breakdowns,
    usage_daily_page,
    usage_requests_page,
    usage_runs_page,
    usage_summary,
)
from custom_components.extended_openai_conversation_responses.management_result_limits import (
    MANAGEMENT_ARCHIVE_TURN_PAGE_MAX,
    MANAGEMENT_USAGE_BREAKDOWN_KEYS,
)
from custom_components.extended_openai_conversation_responses.usage import (
    UsageManager,
    UsageRequest,
    UsageRun,
)


class _Storage:
    async def async_load_metadata(self):
        return None

    async def async_save_metadata(self, data):
        return None

    async def async_load_partition(self, partition):
        return None

    async def async_save_partition(self, partition, data):
        return None


class _TrackedRuns:
    """Sequence that records how far reversed paging actually consumes."""

    def __init__(self, items):
        self.items = list(items)
        self.consumed = 0

    def __reversed__(self):
        for item in reversed(self.items):
            self.consumed += 1
            yield item


class _Usage:
    request_retention_days = run_retention_days = 30
    detail_is_current = UsageManager.detail_is_current
    async_count_local_runs = UsageManager.async_count_local_runs
    def __init__(self, *, runs=None, daily=None, details=None):
        self._local_run_count = None
        self.runs = runs if runs is not None else []
        self.requests = []
        self.daily = daily or {}
        self._details = details or {}

    @property
    def latest_run(self):
        try:
            return self.runs.items[-1]
        except AttributeError:
            return self.runs[-1] if self.runs else None

    def as_dict(self):
        return {
            "conversation_count": 1,
            "api_request_count": 1,
            "successful_request_count": 1,
            "failed_request_count": 0,
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
            "details": dict(self._details),
        }

    def today_summary(self):
        return dict(next(iter(self.daily.values()), _day("2026-01-01")))

    def month_summary(self):
        return dict(next(iter(self.daily.values()), _day("2026-01")))


def _day(date: str, *, providers=None, models=None, modes=None):
    return {
        "date": date,
        "run_count": 1,
        "successful_run_count": 1,
        "failed_run_count": 0,
        "api_request_count": 1,
        "successful_request_count": 1,
        "failed_request_count": 0,
        "input_tokens": 1,
        "output_tokens": 1,
        "total_tokens": 2,
        "cached_input_tokens": 0,
        "reasoning_tokens": 0,
        "tool_call_count": 0,
        "web_search_run_count": 0,
        "total_run_duration_ms": 1,
        "average_requests_per_completed_run": 1,
        "average_duration_ms_per_completed_run": 1,
        "provider_breakdown": providers or {},
        "model_breakdown": models or {},
        "api_mode_breakdown": modes or {},
    }


def _run(index: int) -> UsageRun:
    timestamp = (dt_util.utcnow() + timedelta(minutes=index)).isoformat()
    return UsageRun(
        run_id=f"run-{index}",
        started_at=timestamp,
        completed_at=timestamp,
        duration_ms=index,
        agent_subentry_id="agent",
        home_assistant_conversation_id=None,
        source_device_id=None,
    )


def _timestamp(index: int) -> str:
    return (datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index)).isoformat()


def _session(index: int, *, turn_count: int = 0) -> ArchiveSession:
    stamp = _timestamp(index)
    return ArchiveSession(
        session_id=f"session-{index}",
        home_assistant_conversation_id=None,
        agent_subentry_id="agent",
        scope_id="user:alice",
        scope_type="user",
        scope_source="test",
        source_device_id=None,
        started_at=stamp,
        last_message_at=stamp,
        title=f"Conversation {index}",
        turn_count=turn_count,
        retention_state="retained",
    )


def _turn(session_id: str, index: int, text: str = "alpha") -> ArchiveTurn:
    return ArchiveTurn(
        turn_id=f"turn-{index}",
        session_id=session_id,
        run_id=None,
        timestamp=_timestamp(index),
        user_text=f"{text} user {index}",
        assistant_text=f"{text} assistant {index}",
        successful=True,
    )


@pytest.mark.asyncio
async def test_usage_run_page_consumes_only_offset_page_and_sentinel() -> None:
    tracked = _TrackedRuns([_run(index) for index in range(30)])
    result = usage_runs_page(_Usage(runs=tracked), offset=5, limit=3)

    assert [item["run_id"] for item in result["runs"]] == [
        "run-24",
        "run-23",
        "run-22",
    ]
    assert tracked.consumed == 9
    assert result == {
        "runs": result["runs"],
        "offset": 5,
        "limit": 3,
        "returned": 3,
        "has_more": True,
        "next_offset": 8,
    }


async def test_usage_daily_and_breakdown_dimensions_are_explicitly_bounded() -> None:
    providers = {f"provider-{index}": index + 1 for index in range(105)}
    days = {
        "2025-12-31": _day("2025-12-31"),
        "2026-01-04": _day("2026-01-04"),
        "2026-01-02": _day("2026-01-02"),
        "2026-01-01": _day("2026-01-01", providers=providers),
        "2026-01-03": _day("2026-01-03"),
        "2026-01-05": _day("2026-01-05"),
    }
    usage = _Usage(daily=days, details=providers)

    daily = await usage_daily_page(
        usage,
        start_date="2026-01-01",
        end_date="2026-01-04",
        offset=1,
        limit=2,
    )
    assert [item["date"] for item in daily["days"]] == [
        "2026-01-02",
        "2026-01-03",
    ]
    assert daily["has_more"] is True
    assert daily["next_offset"] == 3

    summary = usage_summary(usage)
    assert len(summary["lifetime"]["details"]) == 100
    assert summary["lifetime"]["details_meta"]["has_more"] is True
    assert summary["lifetime"]["details_meta"]["omitted_contributions"] == 5

    breakdowns = usage_breakdowns(usage)
    assert len(breakdowns["providers"]) == 100
    assert breakdowns["breakdown_meta"]["providers"]["has_more"] is True
    assert breakdowns["breakdown_meta"]["providers"]["omitted_contributions"] == 5


@pytest.mark.asyncio
async def test_archive_list_search_and_turn_reads_return_real_pages() -> None:
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    archive._sessions = {
        item.session_id: item for item in (_session(index, turn_count=1) for index in range(70))
    }

    listed = await archive_list_page(archive, "user:alice", offset=40, limit=20)
    assert listed["total"] == 70
    assert listed["returned"] == 20
    assert listed["has_more"] is True
    assert listed["next_offset"] == 60
    assert listed["sessions"][0]["session_id"] == "session-29"
    assert listed["sessions"][-1]["session_id"] == "session-10"

    searchable = _session(100, turn_count=30)
    archive._sessions = {searchable.session_id: searchable}
    archive._turns = defaultdict(
        list,
        {
            searchable.session_id: [
                _turn(searchable.session_id, index) for index in range(30)
            ]
        },
    )
    found = await archive_search_page(
        archive,
        "user:alice",
        "alpha",
        offset=10,
        limit=5,
    )
    assert found["total"] == 30
    assert found["returned"] == 5
    assert found["has_more"] is True
    assert found["next_offset"] == 15
    assert [item["turn_id"] for item in found["results"]] == [
        "turn-19",
        "turn-18",
        "turn-17",
        "turn-16",
        "turn-15",
    ]

    long_session = _session(200, turn_count=45)
    archive._sessions = {long_session.session_id: long_session}
    archive._turns = defaultdict(
        list,
        {
            long_session.session_id: [
                _turn(long_session.session_id, index) for index in range(45)
            ]
        },
    )
    turns = await archive_get_page(
        archive,
        "user:alice",
        long_session.session_id,
        start_turn=0,
        limit=999,
    )
    assert turns["limit"] == 20
    assert turns["returned"] == 20
    assert turns["total"] == 45
    assert turns["has_more"] is True
    assert turns["next_offset"] == 20


async def test_optimized_overview_usage_is_bounded_at_source(
    hass, management_agent, monkeypatch
):
    from custom_components.extended_openai_conversation_responses import (
        management_loading_performance as loading,
        management_ui,
    )

    providers = {f"provider-{index}": index + 1 for index in range(105)}
    usage = _Usage(
        daily={"2026-01-01": _day("2026-01-01", providers=providers)}, details=providers
    )
    get_usage = AsyncMock(return_value=usage)
    monkeypatch.setattr(loading, "async_get_usage", get_usage)
    for name in ("async_get_memory", "async_get_knowledge", "async_get_guest_mode"):
        monkeypatch.setattr(
            loading, name, AsyncMock(side_effect=RuntimeError("unavailable"))
        )

    result = await management_ui.async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "overview",
            "action": "summary",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
        },
    )
    assert len(result["usage"]["lifetime"]["details"]) == 100
    assert result["usage"]["lifetime"]["details_meta"]["has_more"] is True
    get_usage.assert_awaited_once()


class _EdgeSummaryUsage:
    def __init__(self, details):
        self._details = details
        self.latest_run = None

    def as_dict(self):
        return {"details": self._details}

    def today_summary(self):
        return {"provider_breakdown": {}, "model_breakdown": {}, "api_mode_breakdown": {}}

    def month_summary(self):
        return {"provider_breakdown": {}, "model_breakdown": {}, "api_mode_breakdown": {}}


def _edge_day(*, providers=None, models=None, modes=None):
    return {
        "provider_breakdown": providers if providers is not None else {},
        "model_breakdown": models if models is not None else {},
        "api_mode_breakdown": modes if modes is not None else {},
    }


def _edge_stamp(index: int) -> str:
    return (
        datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=index)
    ).isoformat()


def _edge_session(
    index: int,
    *,
    scope_id: str = "user:alice",
    retention_state: str = "retained",
    turn_count: int = 0,
) -> ArchiveSession:
    stamp = _edge_stamp(index)
    return ArchiveSession(
        session_id=f"session-{index}",
        home_assistant_conversation_id=None,
        agent_subentry_id="agent",
        scope_id=scope_id,
        scope_type="user",
        scope_source="test",
        source_device_id=None,
        started_at=stamp,
        last_message_at=stamp,
        title=f"Conversation {index}",
        turn_count=turn_count,
        retention_state=retention_state,
    )


def _edge_turn(session_id: str, index: int, text: str) -> ArchiveTurn:
    return ArchiveTurn(
        turn_id=f"turn-{index}",
        session_id=session_id,
        run_id=None,
        timestamp=_edge_stamp(index),
        user_text=text,
        assistant_text=f"assistant {text}",
        successful=True,
    )


def _edge_request(request_id: str, run_id: str, details: dict[object, object]) -> UsageRequest:
    return UsageRequest(
        request_id=request_id,
        run_id=run_id,
        timestamp=dt_util.utcnow().isoformat(),
        agent_subentry_id="agent",
        provider="openai",
        model="test-model",
        api_mode="responses",
        successful=True,
        duration_ms=10,
        details=details,  # type: ignore[arg-type]
    )


def test_usage_summary_salvages_non_mapping_and_colliding_detail_keys() -> None:
    """Management projection remains bounded and deterministic for malformed counters."""
    malformed = usage_summary(_EdgeSummaryUsage(["not", "a", "mapping"]))
    assert malformed["lifetime"]["details"] == {}
    assert malformed["lifetime"]["details_meta"] == {
        "returned": 0,
        "has_more": False,
        "omitted_contributions": 0,
        "omitted_total": 0,
    }

    colliding = usage_summary(
        _EdgeSummaryUsage({1: 3, "1": 4, "negative": -5, "boolean": True})
    )
    assert colliding["lifetime"]["details"] == {
        "1": 7,
        "negative": 0,
        "boolean": 0,
    }


def test_usage_requests_page_filters_and_bounds_request_details() -> None:
    """Only the requested run is returned and oversized detail maps are capped."""
    details = {f"detail-{index}": index + 1 for index in range(MANAGEMENT_USAGE_BREAKDOWN_KEYS + 2)}
    manager = SimpleNamespace(
        requests=[
            _edge_request("other", "other-run", {"ignored": 99}),
            _edge_request("wanted", "run-1", details),
        ]
    )

    manager.request_retention_days = manager.run_retention_days = 30
    manager.detail_is_current = UsageManager.detail_is_current.__get__(manager)
    result = usage_requests_page(manager, "run-1", limit=50, offset=0)

    assert [item["request_id"] for item in result["requests"]] == ["wanted"]
    projected = result["requests"][0]
    assert len(projected["details"]) == MANAGEMENT_USAGE_BREAKDOWN_KEYS
    assert projected["details_meta"]["has_more"] is True
    assert projected["details_meta"]["omitted_contributions"] == 2
    assert projected["details_meta"]["omitted_total"] == sum(
        range(MANAGEMENT_USAGE_BREAKDOWN_KEYS + 1, MANAGEMENT_USAGE_BREAKDOWN_KEYS + 3)
    )
    assert result["has_more"] is False


def test_retained_request_pages_stay_anchored_during_new_activity():
    manager = SimpleNamespace(
        requests=[_edge_request(str(i), "run", {}) for i in range(1, 151)],
        request_retention_days=30,
    )
    manager.detail_is_current = UsageManager.detail_is_current.__get__(manager)
    first = usage_requests_page(manager, None)
    anchor = first["next_request_anchor"]
    assert anchor == "50"
    for start, stop in ((151, 152), (152, 251)):
        manager.requests.extend(_edge_request(str(i), "run", {}) for i in range(start, stop))
        second = usage_requests_page(manager, None, offset=100, request_anchor=anchor)
        assert [row["request_id"] for row in second["requests"]] == [
            str(i) for i in range(50, 0, -1)
        ]
        assert second["next_request_anchor"] is None and not second["has_more"]
        assert usage_requests_page(manager, None, request_anchor="150") == first
    with pytest.raises(HomeAssistantError, match="reopen"):
        usage_requests_page(manager, "other-run", request_anchor=anchor)
    manager.requests[49] = replace(manager.requests[49], timestamp="2000-01-01T00:00:00Z")
    with pytest.raises(HomeAssistantError, match="reopen"):
        usage_requests_page(manager, None, offset=100, request_anchor=anchor)


def test_all_usage_requests_include_detached_and_expired_parent_runs() -> None:
    manager = SimpleNamespace(
        runs=[],
        requests=[
            _edge_request("expired", "old", {}),
            _edge_request("former-run", "missing-run", {}),
            _edge_request("detached", None, {}),
        ],
    )
    expired = manager.requests[0].timestamp
    manager.requests[0] = replace(
        manager.requests[0], timestamp="2000-01-01T00:00:00+00:00"
    )
    assert expired != manager.requests[0].timestamp
    manager.request_retention_days = 30
    manager.detail_is_current = UsageManager.detail_is_current.__get__(manager)
    first = usage_requests_page(manager, None, limit=1)
    second = usage_requests_page(manager, None, limit=1, offset=first["next_offset"])
    assert [request["request_id"] for request in first["requests"]] == ["detached"]
    assert [request["request_id"] for request in second["requests"]] == ["former-run"]
    assert second["has_more"] is False



def test_usage_breakdowns_filter_dates_and_salvage_malformed_dimensions() -> None:
    """Breakdown aggregation skips out-of-window/corrupt data and accounts for overflow."""
    overflowing = {
        f"provider-{index}": index + 1
        for index in range(MANAGEMENT_USAGE_BREAKDOWN_KEYS + 1)
    }
    manager = SimpleNamespace(
        daily={
            "2026-01-01": _edge_day(providers={"outside-before": 100}),
            "2026-01-02": _edge_day(
                providers={1: 3, "1": 4, "negative": -5, "boolean": True},
                models=["corrupt"],
            ),
            "2026-01-03": _edge_day(providers=overflowing),
            "2026-01-04": _edge_day(providers={"outside-after": 100}),
        }
    )

    result = usage_breakdowns(
        manager, start_date="2026-01-02", end_date="2026-01-03"
    )

    assert "outside-before" not in result["providers"]
    assert "outside-after" not in result["providers"]
    assert result["providers"]["1"] == 7
    assert result["providers"]["negative"] == 0
    assert result["providers"]["boolean"] == 0
    assert result["models"] == {}
    assert result["breakdown_meta"]["providers"]["returned"] == MANAGEMENT_USAGE_BREAKDOWN_KEYS
    assert result["breakdown_meta"]["providers"]["has_more"] is True
    assert result["breakdown_meta"]["providers"]["omitted_contributions"] == 4
    assert result["breakdown_meta"]["providers"]["omitted_total"] > 0


@pytest.mark.asyncio
async def test_archive_page_validation_rejects_blank_search_and_extreme_offset() -> None:
    """Invalid management searches fail before retained archive state is touched."""
    archive = ConversationArchive(_Storage(), "agent")

    with pytest.raises(HomeAssistantError, match="query must not be blank"):
        await archive_search_page(archive, "user:alice", "   ")

    with pytest.raises(HomeAssistantError, match="offset must not exceed"):
        await archive_list_page(
            archive,
            "user:alice",
            offset=MAX_MANAGEMENT_HISTORY_OFFSET + 1,
        )


async def test_archive_list_and_search_report_the_last_browsable_page(monkeypatch) -> None:
    monkeypatch.setattr(management_history_queries, "MAX_MANAGEMENT_HISTORY_OFFSET", 2)
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    for index in range(5):
        session = _edge_session(index, turn_count=1)
        archive._sessions[session.session_id] = session
        archive._turns[session.session_id].append(
            _edge_turn(session.session_id, index, "Kitchen project")
        )

    assert (await archive_list_page(archive, "user:alice", limit=2))["next_offset"] == 2
    for final_page in (
        await archive_list_page(archive, "user:alice", offset=2, limit=2),
        await archive_search_page(archive, "user:alice", "kitchen", offset=2, limit=2),
    ):
        assert final_page["total"] == 5
        assert final_page["returned"] == 2
        assert final_page["next_offset"] is None
        assert final_page["has_more"] is False
        assert final_page["browse_limit_reached"] is True


@pytest.mark.asyncio
async def test_archive_list_filters_scope_and_retention_without_displacing_newest() -> None:
    """Bounded ranking ignores inaccessible sessions and does not admit older tail rows."""
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    newest = _edge_session(30, turn_count=1)
    second = _edge_session(20, turn_count=1)
    older = _edge_session(10, turn_count=1)
    foreign = _edge_session(40, scope_id="user:bob", turn_count=1)
    expired = _edge_session(50, retention_state="expired", turn_count=1)
    empty = _edge_session(60)
    archive._sessions = {
        item.session_id: item
        for item in (newest, second, older, foreign, expired, empty)
    }

    result = await archive_list_page(archive, "user:alice", limit=2)

    assert result["total"] == 3
    assert [item["session_id"] for item in result["sessions"]] == [
        newest.session_id,
        second.session_id,
    ]
    assert result["has_more"] is True


@pytest.mark.asyncio
async def test_archive_search_applies_access_date_and_text_filters_with_bounded_ranking() -> None:
    """Search excludes inaccessible/out-of-window/nonmatching turns before ranking."""
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    session = _edge_session(100, turn_count=6)
    foreign = _edge_session(101, scope_id="user:bob", turn_count=1)
    expired = _edge_session(102, retention_state="expired", turn_count=1)
    archive._sessions = {
        session.session_id: session,
        foreign.session_id: foreign,
        expired.session_id: expired,
    }
    archive._turns = defaultdict(
        list,
        {
            session.session_id: [
                _edge_turn(session.session_id, 4, "alpha newest"),
                _edge_turn(session.session_id, 3, "alpha second"),
                _edge_turn(session.session_id, 2, "alpha older"),
                _edge_turn(session.session_id, 1, "unrelated text"),
            ],
            foreign.session_id: [_edge_turn(foreign.session_id, 3, "alpha foreign")],
            expired.session_id: [_edge_turn(expired.session_id, 3, "alpha expired")],
        },
    )

    result = await archive_search_page(
        archive,
        "user:alice",
        "alpha",
        start_date="2026-01-01",
        end_date="2026-01-01",
        limit=2,
    )

    assert result["total"] == 3
    assert [item["turn_id"] for item in result["results"]] == ["turn-4", "turn-3"]
    assert result["has_more"] is True

    outside = await archive_search_page(
        archive,
        "user:alice",
        "alpha",
        start_date="2026-01-02",
        end_date="2026-01-03",
        limit=2,
    )
    assert outside["results"] == []
    assert outside["total"] == 0


@pytest.mark.asyncio
async def test_management_archive_search_zero_token_queries_do_not_match_all() -> None:
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    session = _edge_session(100, turn_count=3)
    archive._sessions = {session.session_id: session}
    archive._turns = defaultdict(
        list,
        {
            session.session_id: [
                _edge_turn(session.session_id, 1, "the kitchen"),
                _edge_turn(session.session_id, 2, "weather forecast"),
                _edge_turn(session.session_id, 3, "Oscar walk"),
            ]
        },
    )

    stop_word = await archive_search_page(
        archive, "user:alice", "the", limit=10
    )
    punctuation = await archive_search_page(
        archive, "user:alice", "!!!", limit=10
    )

    assert [item["turn_id"] for item in stop_word["results"]] == ["turn-1"]
    assert stop_word["total"] == 1
    assert punctuation["results"] == []
    assert punctuation["total"] == 0


@pytest.mark.asyncio
async def test_management_archive_search_uses_home_assistant_local_calendar_dates() -> None:
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    session = _edge_session(100, turn_count=2)
    archive._sessions = {session.session_id: session}
    archive._turns = defaultdict(
        list,
        {
            session.session_id: [
                ArchiveTurn(
                    turn_id="local-june-2",
                    session_id=session.session_id,
                    run_id=None,
                    timestamp="2026-06-01T23:30:00+00:00",
                    user_text="alpha first",
                    assistant_text="alpha reply",
                    successful=True,
                ),
                ArchiveTurn(
                    turn_id="local-june-3",
                    session_id=session.session_id,
                    run_id=None,
                    timestamp="2026-06-02T23:30:00+00:00",
                    user_text="alpha second",
                    assistant_text="alpha reply",
                    successful=True,
                ),
            ]
        },
    )

    result = await archive.async_query_snapshot(
        "user:alice",
        management_history_queries._archive_search_sync,
        "alpha",
        "2026-06-02",
        "2026-06-02",
        0,
        10,
        ZoneInfo("Europe/Dublin"),
        include_turns=True,
    )

    assert [item["turn_id"] for item in result["results"]] == ["local-june-2"]
    assert result["results"][0]["date"] == "2026-06-02"
    assert result["total"] == 1


@pytest.mark.asyncio
async def test_async_archive_query_cancellation_releases_snapshot_without_waiting() -> None:
    """A read-only snapshot worker never owns the mutation lock while cancelled."""
    started = Event()
    release = Event()

    class _Archive(ConversationArchive):
        def __init__(self):
            super().__init__(_Storage(), "agent")
            self.initialized_checks = 0

        def _ensure_initialized(self):
            self.initialized_checks += 1

    archive = _Archive()

    def query(*_args):
        started.set()
        assert release.wait(timeout=5)
        return "done"

    task = asyncio.create_task(archive.async_query_snapshot("user:alice", query))
    for _ in range(100):
        if started.is_set():
            break
        await asyncio.sleep(0)
    assert started.is_set()

    try:
        assert not archive._lock.locked()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        assert not release.is_set()
        assert archive.initialized_checks == 1
        assert archive._lock.locked() is False
    finally:
        release.set()


@pytest.mark.asyncio
async def test_archive_get_page_clamps_inputs_and_recovers_missing_total_metadata() -> None:
    """Turn pages use safe limits and a returned-count fallback for legacy-shaped results."""
    async_get = pytest.importorskip("unittest.mock").AsyncMock(
        return_value={"turns": [{"turn_id": "turn-1"}], "has_more": False}
    )
    archive = SimpleNamespace(async_get=async_get)

    result = await archive_get_page(
        archive,
        "user:alice",
        "session-1",
        start_turn=-5,
        limit=999,
    )

    async_get.assert_awaited_once_with(
        "user:alice", "session-1", 0, MANAGEMENT_ARCHIVE_TURN_PAGE_MAX, text_offset=0
    )
    assert result["start_turn"] == 0
    assert result["limit"] == MANAGEMENT_ARCHIVE_TURN_PAGE_MAX
    assert result["returned"] == 1
    assert result["total"] == 1
    assert result["has_more"] is False


async def test_search_hit_opens_its_actual_later_transcript_page():
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    session = _session(1, turn_count=45)
    turns = [_turn(session.session_id, i, "needle" if i == 25 else "ordinary") for i in range(45)]
    archive._sessions = {session.session_id: session}
    archive._turns = {session.session_id: turns}
    result = await archive_search_page(archive, "user:alice", "needle")
    hit = result["results"][0]
    assert hit["turn_index"] == 25
    assert "needle" in hit["excerpt"]
    page = await archive_get_page(archive, "user:alice", session.session_id,
                                  start_turn=hit["turn_index"] // 20 * 20)
    assert hit["turn_id"] in {turn["turn_id"] for turn in page["turns"]}
    direct = await archive.async_search("user:alice", "needle")
    assert direct["results"][0]["turn_index"] == 25


async def test_local_run_summary_counts_selected_period_beyond_latest_thirty(monkeypatch):
    from dataclasses import replace
    now = datetime(2026, 10, 10, 12, tzinfo=UTC)
    with monkeypatch.context() as clock_patch:
        clock_patch.setattr(dt_util, "utcnow", lambda: now)
        clock_patch.setattr(dt_util, "DEFAULT_TIME_ZONE", ZoneInfo("Europe/Dublin"))
        def run(i, stamp, *, accounting_date=None, **extra):
            return replace(
                _run(i), started_at=stamp, completed_at=stamp,
                accounting_date=accounting_date or stamp[:10], **extra,
            )
        runs = [run(i, "2026-10-09T12:00:00Z") for i in range(45)]
        runs += [run(100, "2026-09-20T12:00:00Z"), run(101, "2026-08-01T12:00:00Z"),
                 run(102, "2026-10-09T12:00:00Z", request_count=1),
                 run(103, "2026-10-08T23:30:00Z", accounting_date="2026-10-09")]
        manager = _Usage(runs=runs)
        selected = await usage_daily_page(manager, start_date="2026-10-09", end_date="2026-10-09")
        assert selected["local_run_summary"]["count"] == 46  # includes local midnight crossover
        wider = await usage_daily_page(manager, start_date="2026-09-01", end_date="2026-10-10")
        assert wider["local_run_summary"]["count"] == 47  # expired details excluded
        assert wider["local_run_summary"]["retention_days"] == 30
        manager.run_retention_days = 0
        assert (await usage_daily_page(manager, start_date="0000-01-01", end_date="9999-12-31"))["local_run_summary"]["count"] == 0


@pytest.mark.parametrize(
    ("start_date", "end_date", "count"),
    [
        ("2026-10-09", "2026-10-09", None),
        ("2026-10-08", "2026-10-10", 1),
        ("2026-10-14", "2026-10-16", 1),
        ("0000-01-01", "2026-10-16", 2),
    ],
)
async def test_local_run_summary_only_uses_legacy_details_with_known_period_membership(
    monkeypatch, start_date, end_date, count
):
    from dataclasses import replace

    now = datetime(2026, 10, 16, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    old = "2026-10-09T02:00:00Z"
    new = "2026-10-15T02:00:00Z"
    runs = [
        replace(_run(1), started_at=old, completed_at=old),
        replace(_run(2), started_at=new, completed_at=new, request_count=1),
        replace(
            _run(3), started_at=new, completed_at=new, accounting_date="2026-10-15"
        ),
    ]
    summary = (await usage_daily_page(
        _Usage(runs=runs), start_date=start_date, end_date=end_date,
    ))["local_run_summary"]
    if count is None:
        assert summary is None
    else:
        assert summary == {
            "count": count,
            "start_date": start_date,
            "end_date": end_date,
            "retention_days": 30,
        }


async def test_restored_archive_lists_and_searches_by_instant():
    archive = ConversationArchive(_Storage(), "agent")
    await archive.async_initialize()
    instances = [
        _edge_session(1, turn_count=1),
        _edge_session(2, turn_count=1),
        _edge_session(3, turn_count=1),
    ]
    stamps = ["2026-01-01T12:00:00+02:00", "2026-01-01T11:00:00Z", "2026-01-01T10:30:00"]
    sessions = [
        replace(session, started_at=stamp, last_message_at=stamp)
        for session, stamp in zip(instances, stamps, strict=True)
    ]
    turns = [
        replace(_edge_turn(session.session_id, index, "garden"), timestamp=stamp)
        for index, (session, stamp) in enumerate(zip(sessions, stamps, strict=True))
    ]
    validated_sessions, validated_turns = archive.validate_backup_data(
        {"sessions": [asdict(session) for session in sessions], "turns": [asdict(turn) for turn in turns]},
        "agent",
    )
    await archive.async_replace_backup(validated_sessions, validated_turns)

    for offset, expected in enumerate(["session-2", "session-3", "session-1"]):
        management_list = await archive_list_page(archive, "user:alice", offset=offset, limit=1)
        model_list = await archive.async_list_sessions("user:alice", offset=offset, limit=1)
        management_search = await archive_search_page(archive, "user:alice", "garden", offset=offset, limit=1)
        model_search = await archive.async_search("user:alice", "garden", offset=offset, limit=1)
        assert management_list["sessions"][0]["session_id"] == expected
        assert model_list["sessions"][0]["session_id"] == expected
        assert management_search["results"][0]["session_id"] == expected
        assert model_search["results"][0]["session_id"] == expected
