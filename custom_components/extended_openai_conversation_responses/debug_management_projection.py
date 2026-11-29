"""Bounded management projection for volatile request-debug captures."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .management_result_limits import (
    MANAGEMENT_DEBUG_PAGE_CHARACTERS,
    MANAGEMENT_DEBUG_PROVIDER_PAGE_DEFAULT,
    MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX,
    MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS,
    MANAGEMENT_DEBUG_TEXT_CHARACTERS,
    MANAGEMENT_DEBUG_VALUE_CHARACTERS,
    page_metadata,
)
from .request_diagnostics import (
    first_text_latency,
    provider_diagnostics,
    summary_diagnostics,
    trace_diagnostics,
)
from .usage import add_usage_counts

_TRUNCATED_TEXT = "<management debug value truncated>"
_MAX_CONTAINER_ITEMS = 256
_MAX_DEPTH = 16


@dataclass(slots=True)
class _ProjectionBudget:
    remaining: int
    truncated: bool = False

    def consume(self, amount: int) -> bool:
        amount = max(0, int(amount))
        if amount <= self.remaining:
            self.remaining -= amount
            return True
        self.remaining = 0
        self.truncated = True
        return False


def _bounded_text(
    value: Any,
    limit: int,
    page_budget: _ProjectionBudget | None = None,
) -> tuple[str | None, dict[str, Any]]:
    if value is None:
        return None, {"truncated": False, "limit_characters": limit}
    text = str(value)
    allowance = min(limit, page_budget.remaining if page_budget is not None else limit)
    kept = min(len(text), max(0, allowance))
    if page_budget is not None:
        page_budget.remaining = max(0, page_budget.remaining - kept)
    truncated = kept < len(text)
    if truncated and page_budget is not None and allowance < limit:
        page_budget.truncated = True
    if not truncated:
        return text, {"truncated": False, "limit_characters": limit}
    return (
        text[:kept] + "\n<management debug text truncated>",
        {
            "truncated": True,
            "limit_characters": limit,
            "original_characters": len(text),
        },
    )


def _project_value(value: Any, budget: _ProjectionBudget, depth: int = 0) -> Any:
    """Preserve JSON-like structure while respecting one character budget."""
    if depth > _MAX_DEPTH:
        budget.truncated = True
        return "<management debug depth limit reached>"
    if value is None or isinstance(value, bool | int | float):
        budget.consume(len(str(value)))
        return value
    if isinstance(value, str):
        allowance = min(len(value), budget.remaining)
        if allowance < len(value):
            budget.truncated = True
            text = value[:allowance]
            budget.remaining = 0
            return text + _TRUNCATED_TEXT
        budget.remaining -= allowance
        return value
    if isinstance(value, dict):
        dict_result: dict[str, Any] = {}
        for index, (raw_key, item) in enumerate(value.items()):
            if index >= _MAX_CONTAINER_ITEMS or budget.remaining <= 0:
                budget.truncated = True
                break
            key = str(raw_key)
            if not budget.consume(len(key)):
                break
            dict_result[key] = _project_value(item, budget, depth + 1)
        if len(dict_result) < len(value):
            dict_result["__management_truncated__"] = True
        return dict_result
    if isinstance(value, (list, tuple)):
        list_result: list[Any] = []
        for index, item in enumerate(value):
            if index >= _MAX_CONTAINER_ITEMS or budget.remaining <= 0:
                budget.truncated = True
                break
            list_result.append(_project_value(item, budget, depth + 1))
        if len(list_result) < len(value):
            list_result.append(_TRUNCATED_TEXT)
        return list_result
    return _project_value(str(value), budget, depth + 1)


def _bounded_value(
    value: Any,
    limit: int,
    page_budget: _ProjectionBudget | None = None,
) -> tuple[Any, dict[str, Any]]:
    allowance = min(limit, page_budget.remaining if page_budget is not None else limit)
    budget = _ProjectionBudget(max(0, allowance))
    projected = _project_value(value, budget)
    consumed = max(0, allowance - budget.remaining)
    if page_budget is not None:
        page_budget.remaining = max(0, page_budget.remaining - consumed)
        if budget.truncated and allowance < limit:
            page_budget.truncated = True
    return projected, {
        "truncated": budget.truncated,
        "limit_characters": limit,
    }


def _summary(trace: Any) -> dict[str, Any]:
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_input_tokens": 0,
        "reasoning_tokens": 0,
    }
    for request in trace.provider_requests:
        for key in usage:
            usage[key] = add_usage_counts(usage[key], int(request.usage.get(key, 0)))
    error, error_meta = _bounded_value(
        trace.error, MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS
    )
    return summary_diagnostics(
        trace,
        {
            "debug_id": trace.debug_id,
            "started_at": trace.started_at,
            "completed_at": trace.completed_at,
            "duration_ms": trace.duration_ms,
            "successful": trace.successful,
            "error_type": trace.error_type,
            "error": error,
            "error_meta": error_meta,
            "usage_run_id": trace.usage_run_id,
            "incoming_conversation_id": trace.incoming_conversation_id,
            "resolved_conversation_id": trace.continuity.get(
                "resolved_conversation_id"
            ),
            "continuity_resumed": trace.continuity.get("resumed"),
            "continuity_mode": trace.continuity.get("mode"),
            "provider_request_count": len(trace.provider_requests),
            "provider_requests_omitted": trace.provider_requests_omitted,
            "first_text_ms": first_text_latency(trace.provider_requests),
            "capture_incomplete": trace.is_capture_incomplete,
            **usage,
        },
    )


def debug_run_summaries(manager: Any) -> list[dict[str, Any]]:
    """Return bounded summary rows without serializing complete run errors."""
    return [_summary(trace) for trace in reversed(manager._runs)]


def _provider_request(request: Any, page_budget: _ProjectionBudget) -> dict[str, Any]:
    diagnostics = provider_diagnostics(request, {"metrics": request.metrics})
    diagnostics["metrics"], metrics_meta = _bounded_value(
        diagnostics["metrics"], MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
    )
    request_value, request_meta = _bounded_value(
        request.request, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
    )
    response_value, response_meta = _bounded_value(
        request.response_events, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
    )
    error_value, error_meta = _bounded_value(
        request.error, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
    )
    return {
        **diagnostics,
        "request_id": request.request_id,
        "api_surface": request.api_surface,
        "purpose": request.purpose,
        "started_at": request.started_at,
        "started_offset_ms": request.started_offset_ms,
        "request": request_value,
        "request_meta": {
            **request_meta,
            "captured": request.metrics.get("request_captured", True),
            "capture_truncated": bool(request.metrics.get("request_capture_truncated")),
            "redacted": bool(request.metrics.get("request_capture_redacted")),
            "captured_characters": request.metrics.get(
                "captured_request_characters",
                request.metrics.get("request_characters"),
            ),
        },
        "metrics_meta": metrics_meta,
        "stream_open_ms": request.stream_open_ms,
        "first_event_ms": request.first_event_ms,
        "first_text_ms": request.first_text_ms,
        "first_action_ms": request.first_action_ms,
        "duration_ms": request.duration_ms,
        "successful": request.successful,
        "error_type": request.error_type,
        "capture_incomplete": request.is_capture_incomplete,
        "error": error_value,
        "error_meta": error_meta,
        "usage": dict(request.usage),
        "response_events": response_value,
        "response_events_meta": {
            **response_meta,
            "captured": bool(request.response_events),
            "capture_truncated": bool(request.response_events_truncated),
            "redacted": request.response_events_redacted,
            "captured_characters": request._event_characters,
            "captured_bytes": request._event_bytes,
        },
    }


def _derived_diagnostics(trace: Any) -> dict[str, Any]:
    """Reuse derived calculations on bounded metadata, never complete captures."""
    first_model = next(
        (
            request
            for request in trace.provider_requests
            if request.api_surface in {"responses", "chat.completions"}
        ),
        None,
    )
    source: dict[str, Any] = {"memory": {}, "provider_requests": []}
    source_truncated = False

    def metadata(value: Any) -> Any:
        nonlocal source_truncated
        projected, meta = _bounded_value(
            value, MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS
        )
        source_truncated |= meta["truncated"]
        return projected

    for key in (
        "_payload_preparation",
        "_payload_tool_calls",
        "_payload_prompt_metrics",
    ):
        if key in trace.memory:
            source["memory"][key] = metadata(trace.memory[key])
    source["phases_ms"] = metadata(trace.phases_ms)
    source["prompt_metrics"] = metadata(trace.prompt_metrics)
    if first_model is not None:
        source["provider_requests"] = [
            {
                "api_surface": first_model.api_surface,
                "metrics": metadata(first_model.metrics),
            }
        ]
    data = trace_diagnostics(trace, source)
    derived = data.get("payload_latency_diagnostics", {})
    derived["metadata_truncated"] = source_truncated
    # Counts describe the whole run even on subsequent provider pages.
    derived["model_request_count"] = sum(
        request.api_surface in {"responses", "chat.completions"}
        for request in trace.provider_requests
    )
    derived["embedding_request_count"] = sum(
        request.api_surface == "embeddings" for request in trace.provider_requests
    )
    summary = summary_diagnostics(trace, {})
    derived["provider_reported_model_cache_ratio"] = summary.get(
        "provider_reported_model_cache_ratio"
    )
    if summary.get("diagnostics_error"):
        derived.setdefault("diagnostics_error", summary["diagnostics_error"])
    return {
        "payload_latency_diagnostics": derived,
        "prompt_metrics": data.get("prompt_metrics", {}),
    }


def debug_trace_page(
    manager: Any,
    debug_id: str,
    *,
    provider_offset: int = 0,
    provider_limit: int = MANAGEMENT_DEBUG_PROVIDER_PAGE_DEFAULT,
) -> dict[str, Any] | None:
    """Project one debug run with a hard aggregate budget and paged provider traces."""
    trace = next((item for item in manager._runs if item.debug_id == debug_id), None)
    if trace is None:
        return None
    safe_offset = max(0, int(provider_offset))
    safe_limit = max(1, min(int(provider_limit), MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX))
    provider_page = trace.provider_requests[safe_offset : safe_offset + safe_limit]
    page_budget = _ProjectionBudget(MANAGEMENT_DEBUG_PAGE_CHARACTERS)

    derived = _derived_diagnostics(trace)
    # Reserve a bounded slice for summaries before large opt-in payloads.
    diagnostic_values: dict[str, Any] = {}
    diagnostic_meta: dict[str, Any] = {}
    for name, value in derived.items():
        diagnostic_values[name], diagnostic_meta[name] = _bounded_value(
            value, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
        )
    if derived["payload_latency_diagnostics"].get("metadata_truncated"):
        diagnostic_meta["payload_latency_diagnostics"]["truncated"] = True
    if error := derived["payload_latency_diagnostics"].get("diagnostics_error"):
        diagnostic_meta["payload_latency_diagnostics"]["diagnostics_error"] = error

    system_prompt, system_prompt_meta = _bounded_text(
        trace.system_prompt, MANAGEMENT_DEBUG_TEXT_CHARACTERS, page_budget
    )
    field_values: dict[str, Any] = diagnostic_values
    field_meta: dict[str, Any] = diagnostic_meta

    # Project the small request-context fields before provider data so a large
    # memory/result object cannot consume the page before the provider trace.
    for name, value in (
        ("error", trace.error),
        ("user_input", trace.user_input),
        ("continuity", trace.continuity),
        ("phases_ms", trace.phases_ms),
    ):
        field_values[name], field_meta[name] = _bounded_value(
            value, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
        )

    providers = [_provider_request(request, page_budget) for request in provider_page]

    for name, value in (
        (
            "memory",
            {
                key: value
                for key, value in trace.memory.items()
                if not key.startswith("_payload_")
            },
        ),
        ("result", trace.result),
        ("notes", trace.notes),
    ):
        field_values[name], field_meta[name] = _bounded_value(
            value, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
        )

    provider_meta = page_metadata(
        offset=safe_offset,
        limit=safe_limit,
        returned=len(providers),
        has_more=len(trace.provider_requests) > safe_offset + len(providers),
        total=len(trace.provider_requests),
    )
    field_truncated = any(meta.get("truncated") for meta in field_meta.values())
    presentation_truncated = (
        page_budget.truncated
        or system_prompt_meta["truncated"]
        or field_truncated
        or any(
            request[field].get("truncated")
            for request in providers
            for field in (
                "request_meta",
                "response_events_meta",
                "error_meta",
                "metrics_meta",
            )
        )
    )
    provider_capture_truncated = any(
        request["request_meta"].get("capture_truncated")
        or request["response_events_meta"].get("capture_truncated")
        for request in providers
    )
    trace_result = {
        "debug_id": trace.debug_id,
        "entry_id": trace.entry_id,
        "subentry_id": trace.subentry_id,
        "started_at": trace.started_at,
        "completed_at": trace.completed_at,
        "duration_ms": trace.duration_ms,
        "successful": trace.successful,
        "error_type": trace.error_type,
        "capture_incomplete": trace.is_capture_incomplete,
        "capture_fields": trace.capture_fields.copy(),
        "provider_requests_omitted": trace.provider_requests_omitted,
        "usage_run_id": trace.usage_run_id,
        "incoming_conversation_id": trace.incoming_conversation_id,
        "system_prompt": system_prompt,
        "provider_requests": providers,
        **field_values,
        "management_projection": {
            "page": {
                "limit_characters": MANAGEMENT_DEBUG_PAGE_CHARACTERS,
                "remaining_characters": page_budget.remaining,
                "truncated": page_budget.truncated,
            },
            "system_prompt": system_prompt_meta,
            "fields": field_meta,
            "provider_requests": provider_meta,
            "presentation_truncated": presentation_truncated,
            "diagnostics_incomplete": bool(
                diagnostic_meta["payload_latency_diagnostics"].get("diagnostics_error")
                or any(request.get("diagnostics_error") for request in providers)
            ),
            "truncated": bool(
                presentation_truncated
                or provider_capture_truncated
                or provider_meta["has_more"]
            ),
        },
    }
    return trace_result
