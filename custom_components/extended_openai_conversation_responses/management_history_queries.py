"""Bounded management-only queries over retained Usage and Conversation history."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from heapq import heappush, heapreplace
from itertools import dropwhile, islice
import json
from typing import Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .conversation_archive import (
    MAX_EXCERPT_LENGTH,
    MAX_SEARCH_OFFSET,
    ArchiveSession,
    ArchiveTurn,
    ConversationArchive,
    _archive_scorer,
    _excerpt_with_match,
    _local_date_bounds,
    _parse_time,
    _search_result_date,
    _turn_payload,
)
from .management_result_limits import (
    MANAGEMENT_ARCHIVE_LIST_PAGE_MAX,
    MANAGEMENT_ARCHIVE_SEARCH_PAGE_MAX,
    MANAGEMENT_ARCHIVE_TURN_PAGE_MAX,
    MANAGEMENT_DAILY_PAGE_MAX,
    MANAGEMENT_USAGE_BREAKDOWN_KEYS,
    MANAGEMENT_USAGE_PAGE_MAX,
    page_from_iterable,
    page_metadata,
)
from .retrieval_text import (
    browse_spelling,
    browse_terms,
    browse_variants,
    lexical_tokens,
)
from .runtime_hardening import MAX_MODEL_TOOL_RESULT_CHARACTERS
from .usage import (
    OMITTED_PROVIDER_USAGE_DETAILS,
    add_usage_counts,
    is_usage_count,
    is_usage_day_key,
    usage_request_fields,
    usage_run_fields,
)

MAX_MANAGEMENT_HISTORY_OFFSET = MAX_SEARCH_OFFSET


def _bounded_mapping(
    value: Any, *, max_keys: int, omitted_key: str | None = None
) -> tuple[dict[str, int], dict[str, Any]]:
    """Project one counter mapping without constructing another unbounded mapping."""
    if not isinstance(value, dict):
        return {}, {
            "returned": 0,
            "has_more": False,
            "omitted_contributions": 0,
            "omitted_total": 0,
        }
    result: dict[str, int] = {}
    omitted_contributions = 0
    omitted_total = 0
    for raw_key, raw_amount in value.items():
        if omitted_key is not None and raw_key == omitted_key:
            continue
        key = str(raw_key)
        amount = raw_amount if is_usage_count(raw_amount) else 0
        if key in result:
            result[key] = add_usage_counts(result[key], amount)
        elif len(result) < max_keys:
            result[key] = amount
        else:
            omitted_contributions += 1
            omitted_total = add_usage_counts(omitted_total, amount)
    return result, {
        "returned": len(result),
        "has_more": omitted_contributions > 0,
        "omitted_contributions": omitted_contributions,
        "omitted_total": omitted_total,
    }


def _bounded_usage_day(day: dict[str, Any]) -> dict[str, Any]:
    result = dict(day)
    metadata: dict[str, Any] = {}
    for field in ("provider_breakdown", "model_breakdown", "api_mode_breakdown"):
        bounded, field_meta = _bounded_mapping(
            day.get(field, {}), max_keys=MANAGEMENT_USAGE_BREAKDOWN_KEYS
        )
        result[field] = bounded
        metadata[field] = field_meta
    result["breakdown_meta"] = metadata
    return result


def usage_summary(manager: Any) -> dict[str, Any]:
    """Return bounded aggregate Usage data for management rendering."""
    lifetime = manager.as_dict()
    details, details_meta = _bounded_mapping(
        lifetime.get("details", {}), max_keys=MANAGEMENT_USAGE_BREAKDOWN_KEYS
    )
    lifetime["details"] = details
    if getattr(manager, "provider_details_omitted", False) is True:
        details_meta["has_more"] = True
        details_meta["collection_omitted"] = True
    lifetime["details_meta"] = details_meta
    latest = manager.latest_run
    return {
        "lifetime": lifetime,
        "today": _bounded_usage_day(manager.today_summary()),
        "month": _bounded_usage_day(manager.month_summary()),
        "latest": asdict(latest) if latest is not None else None,
        **_usage_storage_warning(manager),
        **_usage_accounting_generation(manager),
    }


def _usage_storage_warning(manager: Any) -> dict[str, str]:
    warning = getattr(manager, "dashboard_storage_warning", None)
    return {"storage_warning": warning} if isinstance(warning, str) else {}


def _usage_accounting_generation(manager: Any) -> dict[str, str]:
    generation = getattr(manager, "accounting_generation", None)
    return {"accounting_generation": generation} if isinstance(generation, str) else {}


async def usage_daily_page(
    manager: Any,
    *,
    start_date: str,
    end_date: str,
    limit: int = MANAGEMENT_DAILY_PAGE_MAX,
    offset: int = 0,
) -> dict[str, Any]:
    """Return one bounded page of daily aggregate history."""
    _validate_usage_range(start_date, end_date)
    safe_limit = max(1, min(int(limit), MANAGEMENT_DAILY_PAGE_MAX))
    safe_offset = max(0, int(offset))
    matching_dates = iter(
        sorted(date for date in manager.daily if start_date <= date <= end_date)
    )
    page, has_more = page_from_iterable(
        matching_dates, offset=safe_offset, limit=safe_limit
    )
    days = [_bounded_usage_day(manager.daily[date]) for date in page]
    retention = manager.run_retention_days
    result = {
        "days": days,
        **_usage_storage_warning(manager),
        **_usage_accounting_generation(manager),
        **page_metadata(
            offset=safe_offset,
            limit=safe_limit,
            returned=len(days),
            has_more=has_more,
        ),
    }
    count = await manager.async_count_local_runs(start_date, end_date)
    result["local_run_summary"] = (
        {
            "count": count,
            "start_date": start_date,
            "end_date": end_date,
            "retention_days": retention,
        }
        if count is not None
        else None
    )
    return result


def usage_runs_page(
    manager: Any,
    *,
    limit: int = 50,
    offset: int = 0,
    successful: bool | None = None,
) -> dict[str, Any]:
    """Page recent runs without first copying every retained matching run."""
    safe_limit = max(1, min(int(limit), MANAGEMENT_USAGE_PAGE_MAX))
    safe_offset = max(0, int(offset))
    matching = (
        run
        for run in reversed(manager.runs)
        if manager.detail_is_current(run.started_at)
        and (successful is None or run.successful == successful)
    )
    page, has_more = page_from_iterable(matching, offset=safe_offset, limit=safe_limit)
    runs = [usage_run_fields(run) for run in page]
    return {
        "runs": runs,
        **page_metadata(
            offset=safe_offset,
            limit=safe_limit,
            returned=len(runs),
            has_more=has_more,
        ),
    }


def usage_requests_page(
    manager: Any,
    run_id: str | None,
    *,
    limit: int = MANAGEMENT_USAGE_PAGE_MAX,
    offset: int = 0,
    request_anchor: str | None = None,
) -> dict[str, Any]:
    """Page one run chronologically, or all retained requests newest first."""
    safe_limit = max(1, min(int(limit), MANAGEMENT_USAGE_PAGE_MAX))
    safe_offset = max(0, int(offset))
    matching = (
        request
        for request in (
            manager.requests if run_id is not None else reversed(manager.requests)
        )
        if (run_id is None or request.run_id == run_id)
        and manager.detail_is_current(request.timestamp, request=True)
    )
    # Anchor each page to its first visible record. New requests at the
    # front cannot displace it. Old clients can still page by offset.
    if request_anchor is not None:
        anchored = dropwhile(lambda item: item.request_id != request_anchor, matching)
        page = list(islice(anchored, safe_limit + 1))
    else:
        page = list(islice(matching, safe_offset, safe_offset + safe_limit + 1))
    if request_anchor is not None and not page:
        raise HomeAssistantError(
            "These requests are no longer available. Close and reopen the request list."
        )
    next_anchor = page.pop().request_id if len(page) > safe_limit else None
    requests: list[dict[str, Any]] = []
    for request in page:
        item = usage_request_fields(request)
        collection_omitted = bool(request.details.get(OMITTED_PROVIDER_USAGE_DETAILS))
        details, details_meta = _bounded_mapping(
            request.details,
            max_keys=MANAGEMENT_USAGE_BREAKDOWN_KEYS,
            omitted_key=OMITTED_PROVIDER_USAGE_DETAILS,
        )
        item["details"] = details
        if collection_omitted:
            details_meta["has_more"] = True
            details_meta["collection_omitted"] = True
        item["details_meta"] = details_meta
        requests.append(item)
    return {
        "requests": requests,
        "next_request_anchor": next_anchor,
        **page_metadata(
            offset=safe_offset,
            limit=safe_limit,
            returned=len(requests),
            has_more=next_anchor is not None,
        ),
    }


def usage_breakdowns(
    manager: Any,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Aggregate breakdowns with an independent bound on distinct dimensions."""
    _validate_usage_range(start_date, end_date)
    output_fields = {
        "providers": "provider_breakdown",
        "models": "model_breakdown",
        "api_modes": "api_mode_breakdown",
    }
    result: dict[str, dict[str, int]] = {key: {} for key in output_fields}
    metadata: dict[str, dict[str, Any]] = {
        key: {
            "returned": 0,
            "has_more": False,
            "omitted_contributions": 0,
            "omitted_total": 0,
        }
        for key in output_fields
    }
    for date, day in manager.daily.items():
        if (start_date and date < start_date) or (end_date and date > end_date):
            continue
        for output_key, day_key in output_fields.items():
            values = day.get(day_key, {})
            if not isinstance(values, dict):
                continue
            bucket = result[output_key]
            field_meta = metadata[output_key]
            for raw_key, raw_amount in values.items():
                key = str(raw_key)
                amount = raw_amount if is_usage_count(raw_amount) else 0
                if key in bucket:
                    bucket[key] = add_usage_counts(bucket[key], amount)
                elif len(bucket) < MANAGEMENT_USAGE_BREAKDOWN_KEYS:
                    bucket[key] = amount
                else:
                    field_meta["has_more"] = True
                    field_meta["omitted_contributions"] += 1
                    field_meta["omitted_total"] = add_usage_counts(
                        field_meta["omitted_total"], amount
                    )
    for key, bucket in result.items():
        metadata[key]["returned"] = len(bucket)
    return {**result, "breakdown_meta": metadata}


def _validate_usage_range(start_date: str | None, end_date: str | None) -> None:
    if start_date and start_date != "0000-01-01" and not is_usage_day_key(start_date):
        raise HomeAssistantError("Usage start date must be YYYY-MM-DD")
    if end_date and not is_usage_day_key(end_date):
        raise HomeAssistantError("Usage end date must be YYYY-MM-DD")


def _validate_archive_page(offset: int, limit: int, maximum: int) -> tuple[int, int]:
    safe_offset = max(0, int(offset))
    if safe_offset > MAX_MANAGEMENT_HISTORY_OFFSET:
        raise HomeAssistantError(
            f"offset must not exceed {MAX_MANAGEMENT_HISTORY_OFFSET}; narrow the query before paging further"
        )
    return safe_offset, max(1, min(int(limit), maximum))


def _archive_page_metadata(
    offset: int, limit: int, returned: int, total: int
) -> dict[str, Any]:
    next_offset = offset + returned
    more_results = total > next_offset
    at_limit = more_results and next_offset > MAX_MANAGEMENT_HISTORY_OFFSET
    metadata = page_metadata(
        offset=offset,
        limit=limit,
        returned=returned,
        has_more=more_results and not at_limit,
        total=total,
    )
    if at_limit:
        metadata["browse_limit_reached"] = True
    return metadata


def _archive_list_sync(
    sessions: dict[str, Any], scope_id: str, offset: int, limit: int
) -> dict[str, Any]:
    keep = offset + limit
    heap: list[tuple[datetime, str, Any]] = []
    total = 0
    for session in sessions.values():
        if session.scope_id != scope_id or not session.has_saved_history:
            continue
        total += 1
        candidate = (_parse_time(session.last_message_at), session.session_id, session)
        if len(heap) < keep:
            heappush(heap, candidate)
        elif candidate[:2] > heap[0][:2]:
            heapreplace(heap, candidate)
    ranked = sorted(heap, key=lambda item: item[:2], reverse=True)
    page = ranked[offset : offset + limit]
    records = [asdict(item[2]) for item in page]
    return {
        "sessions": records,
        **_archive_page_metadata(offset, limit, len(records), total),
    }


async def archive_list_page(
    archive: ConversationArchive, scope_id: str, *, limit: int = 50, offset: int = 0
) -> dict[str, Any]:
    """List retained sessions with bounded ranking work memory."""
    safe_offset, safe_limit = _validate_archive_page(
        offset, limit, MANAGEMENT_ARCHIVE_LIST_PAGE_MAX
    )
    return await archive.async_query_snapshot(
        scope_id,
        _archive_list_sync,
        safe_offset,
        safe_limit,
    )


def _archive_search_hit(
    session: ArchiveSession,
    turn: ArchiveTurn,
    turn_index: int,
    date: str,
    query: str,
) -> dict[str, Any]:
    excerpt, match = _excerpt_with_match(
        f"{turn.user_text}\n{turn.assistant_text}", query
    )
    # Transcript cursors index the concatenated original messages without the
    # separator the search uses to keep words in different messages distinct.
    if match > len(turn.user_text):
        match -= 1
    text_offset = max(0, match - MAX_EXCERPT_LENGTH // 3)
    if text_offset:
        payload = {"session": asdict(session), "turns": [_turn_payload(turn)]}
        # Keep ordinary turns intact. Include JSON escapes in this estimate
        # and allow room for the well-bounded pager metadata and tool wrapper.
        if len(json.dumps(payload, ensure_ascii=False)) <= (
            MAX_MODEL_TOOL_RESULT_CHARACTERS - 2048
        ):
            text_offset = 0
    return {
        "session_id": session.session_id,
        "turn_id": turn.turn_id,
        "turn_index": turn_index,
        "text_offset": text_offset,
        "date": date,
        "timestamp": turn.timestamp,
        "title": session.title,
        "excerpt": excerpt,
    }


def _archive_search_sync(
    sessions: dict[str, Any],
    turns_by_session: dict[str, list[Any]],
    scope_id: str,
    query: str,
    start_date: str | None,
    end_date: str | None,
    offset: int,
    limit: int,
    time_zone: Any,
) -> dict[str, Any]:
    score_turn = _archive_scorer(query)
    start, end = _local_date_bounds(start_date, end_date, time_zone)
    keep = offset + limit
    heap: list[tuple[float, datetime, str, str, Any, Any, int, str]] = []
    total = 0
    # Only widen an empty search. Apply the same ownership, dates, result
    # budget and pagination on both passes, using one immutable snapshot.
    variants: set[str] = set()
    while True:
        for session in sessions.values():
            if session.scope_id != scope_id or session.retention_state != "retained":
                continue
            for turn_index, turn in enumerate(
                turns_by_session.get(session.session_id, ())
            ):
                timestamp = _parse_time(turn.timestamp)
                if (start_date or end_date) and not (start <= timestamp < end):
                    continue
                anchor = query
                if variants:
                    if (
                        query.isascii()
                        and turn.user_text.isascii()
                        and turn.assistant_text.isascii()
                    ):
                        continue
                    words = lexical_tokens(f"{turn.user_text} {turn.assistant_text}")
                    matches = {browse_spelling(word): word for word in words}
                    if not variants <= matches.keys():
                        continue
                    anchor = matches[min(variants)]
                    score = 1.0
                else:
                    score = score_turn(turn)
                if not score:
                    continue
                total += 1
                candidate = (
                    score,
                    timestamp,
                    session.session_id,
                    turn.turn_id,
                    session,
                    turn,
                    turn_index,
                    anchor,
                )
                if len(heap) < keep:
                    heappush(heap, candidate)
                elif candidate[:4] > heap[0][:4]:
                    heapreplace(heap, candidate)
        if total or variants:
            break
        variants = browse_variants(browse_terms(query))
        if not variants:
            break
    ranked = sorted(heap, key=lambda item: item[:4], reverse=True)
    page = ranked[offset : offset + limit]
    records = [
        _archive_search_hit(
            session,
            turn,
            turn_index,
            _search_result_date(timestamp, time_zone),
            anchor,
        )
        for _, timestamp, _, _, session, turn, turn_index, anchor in page
    ]
    return {
        "results": records,
        **_archive_page_metadata(offset, limit, len(records), total),
    }


async def archive_search_page(
    archive: ConversationArchive,
    scope_id: str,
    query: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Search retained turns using bounded ranking memory off the event loop."""
    if not isinstance(query, str) or not query.strip():
        raise HomeAssistantError("query must not be blank")
    safe_offset, safe_limit = _validate_archive_page(
        offset, limit, MANAGEMENT_ARCHIVE_SEARCH_PAGE_MAX
    )
    return await archive.async_query_snapshot(
        scope_id,
        _archive_search_sync,
        query,
        start_date,
        end_date,
        safe_offset,
        safe_limit,
        dt_util.DEFAULT_TIME_ZONE,
        include_turns=True,
    )


async def archive_get_page(
    archive: Any,
    scope_id: str,
    session_id: str,
    *,
    start_turn: int = 0,
    text_offset: int = 0,
    limit: int = MANAGEMENT_ARCHIVE_TURN_PAGE_MAX,
) -> dict[str, Any]:
    """Return one management turn page with explicit continuation metadata."""
    safe_start = max(0, int(start_turn))
    safe_limit = max(1, min(int(limit), MANAGEMENT_ARCHIVE_TURN_PAGE_MAX))
    result: dict[str, Any] = await archive.async_get(
        scope_id,
        session_id,
        safe_start,
        safe_limit,
        text_offset=max(0, int(text_offset)),
    )
    returned = len(result.get("turns", []))
    result.update(
        page_metadata(
            offset=safe_start,
            limit=safe_limit,
            returned=returned,
            has_more=bool(result.get("has_more")),
            total=int(result.get("session", {}).get("turn_count", returned)),
        )
    )
    # Preserve the archive cursor even when this page ends within a turn.
    result["next_offset"] = result.get("next_start_turn")
    result["start_turn"] = safe_start
    return result


async def archive_get_before_page(
    archive: Any,
    scope_id: str,
    session_id: str,
    *,
    before_turn: int,
    before_text_offset: int = 0,
    limit: int = MANAGEMENT_ARCHIVE_TURN_PAGE_MAX,
) -> dict[str, Any]:
    """Read the nearest preceding page from an exclusive cursor."""
    safe_limit = max(1, min(int(limit), MANAGEMENT_ARCHIVE_TURN_PAGE_MAX))
    result: dict[str, Any] = await archive.async_get_before(
        scope_id,
        session_id,
        before_turn,
        safe_limit,
        before_text_offset=before_text_offset,
    )
    result.update(
        page_metadata(
            offset=result["start_turn"],
            limit=safe_limit,
            returned=len(result["turns"]),
            has_more=result["has_more"],
            total=int(result.get("session", {}).get("turn_count", 0)),
        )
    )
    return result
