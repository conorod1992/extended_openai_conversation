"""Bounded management projection for volatile request-debug captures."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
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
from .request_diagnostics import provider_diagnostics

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


def _encoded_cost(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=True))


def _project_text(value: str, budget: _ProjectionBudget, mark: str) -> str | None:
    allowance = budget.remaining
    if allowance < 2:
        budget.consume(2)
        return None
    prefix = value[: max(0, allowance - 2)]
    if len(prefix) == len(value) and _encoded_cost(prefix) <= allowance:
        budget.consume(_encoded_cost(prefix))
        return prefix
    budget.truncated = True
    if _encoded_cost(mark) > allowance:
        budget.remaining = 0
        return None
    prefix = prefix[: allowance - _encoded_cost(mark)]
    if _encoded_cost(prefix + mark) > allowance:
        # Any retained Unicode character consumes at most two escaped surrogates.
        prefix = prefix[: (allowance - _encoded_cost(mark)) // 12]
    projected = prefix + mark
    budget.consume(_encoded_cost(projected))
    return projected


def _bounded_text(
    value: Any,
    limit: int,
    page_budget: _ProjectionBudget | None = None,
) -> tuple[str | None, dict[str, Any]]:
    if value is None:
        return None, {"truncated": False, "limit_characters": limit}
    allowance = min(limit, page_budget.remaining if page_budget is not None else limit)
    budget = _ProjectionBudget(allowance)
    result = (
        _project_text(value, budget, "\n<management debug text truncated>")
        if isinstance(value, str)
        else None
    )
    if page_budget is not None:
        page_budget.consume(allowance - budget.remaining)
        page_budget.truncated |= budget.truncated and allowance < limit
    return result, {
        "truncated": budget.truncated or result is None,
        "limit_characters": limit,
        **(
            {"original_characters": len(value)}
            if budget.truncated and isinstance(value, str)
            else {}
        ),
    }


def _project_value(value: Any, budget: _ProjectionBudget, depth: int = 0) -> Any:
    """Charge JSON structure, delimiters and escaped text before projecting them."""
    if not budget.consume(8):
        return None
    if depth > _MAX_DEPTH:
        budget.truncated = True
        return _project_text("<management debug depth limit reached>", budget, "")
    if value is None or type(value) is bool:
        return value
    if (type(value) is int and -(1 << 63) <= value < (1 << 64)) or (
        type(value) is float and math.isfinite(value)
    ):
        return value if budget.consume(len(str(value))) else None
    if isinstance(value, str):
        return _project_text(value, budget, _TRUNCATED_TEXT)
    if isinstance(value, dict):
        # Prepay for delimiters and the marker if any entries must be omitted.
        if not budget.consume(40):
            return None
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_CONTAINER_ITEMS or budget.remaining < 12:
                break
            if not isinstance(key, str) or len(key) > budget.remaining:
                break
            if not budget.consume(_encoded_cost(key) + 4):
                break
            result[key] = _project_value(item, budget, depth + 1)
        if len(result) < len(value):
            result["__management_truncated__"] = True
            budget.truncated = True
        return result
    if isinstance(value, (list, tuple)):
        if not budget.consume(40):
            return None
        result_list = []
        for index, item in enumerate(value):
            if index >= _MAX_CONTAINER_ITEMS or budget.remaining < 12:
                break
            result_list.append(_project_value(item, budget, depth + 1))
        if len(result_list) < len(value):
            result_list.append(_TRUNCATED_TEXT)
            budget.truncated = True
        return result_list
    budget.truncated = True
    return _project_text("<invalid retained value>", budget, "")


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
    data: dict[str, Any] = trace.summary()
    data["error"], data["error_meta"] = _bounded_value(
        trace.error, MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS
    )
    return data


def debug_run_summaries(manager: Any) -> list[dict[str, Any]]:
    """Return bounded summary rows without serializing complete run errors."""
    results = []
    for trace in reversed(manager._runs):
        try:
            results.append(_summary(trace))
        except Exception:
            results.append(
                {
                    "debug_id": trace.debug_id,
                    "diagnostics_error": "run_summary_unreadable",
                    "capture_incomplete": True,
                }
            )
    return results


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
        "dispatch_offset_ms": request.dispatch_offset_ms,
        "diagnostic_preparation_ms": request.diagnostic_preparation_ms,
        "response_received_ms": request.response_received_ms,
        "sdk_submissions": request.sdk_submissions,
        "remaining_reply_ms": request.remaining_reply_ms,
        "after_tool": request.after_tool,
        "response_consumed_ms": request.response_consumed_ms,
        "response_validated_ms": request.response_validated_ms,
        "usage_status": request.usage_status,
        "terminal_event": request.terminal_event,
        "provider_correlation": request.provider_correlation,
        "embedding_vectors_omitted": request.embedding_vectors_omitted,
        "first_event_ms": request.first_event_ms,
        "first_text_ms": request.first_text_ms,
        "first_text_estimate_ms": request.first_text_estimate_ms,
        "first_text_status": request.first_text_status,
        "usage_cache_reported": request.usage_cache_reported,
        "first_action_ms": request.first_action_ms,
        "first_action_estimate_ms": request.first_action_estimate_ms,
        "first_action_status": request.first_action_status,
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
    """Rank contributors against retained metadata before preview truncation."""
    data = trace.run_dict()
    return {
        "payload_latency_diagnostics": data.get("payload_latency_diagnostics", {}),
        "prompt_metrics": data.get("prompt_metrics", {}),
    }


def _provider_page(
    requests: list[Any], budget: _ProjectionBudget
) -> list[dict[str, Any]]:
    results = []
    for request in requests:
        try:
            results.append(_provider_request(request, budget))
        except Exception:
            results.append(
                {
                    "diagnostics_error": "provider_capture_unreadable",
                    "request_meta": {},
                    "response_events_meta": {},
                    "error_meta": {},
                    "metrics_meta": {},
                }
            )
    return results


def debug_trace_page(
    manager: Any,
    debug_id: str,
    *,
    provider_offset: int = 0,
    provider_limit: int = MANAGEMENT_DEBUG_PROVIDER_PAGE_DEFAULT,
    providers_only: bool = False,
) -> dict[str, Any] | None:
    """Project one debug run with a hard aggregate budget and paged provider traces."""
    trace = manager.get_capture(debug_id)
    if trace is None:
        return None
    safe_offset = max(0, min(int(provider_offset), len(trace.provider_requests)))
    safe_limit = max(1, min(int(provider_limit), MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX))
    provider_page = trace.provider_requests[safe_offset : safe_offset + safe_limit]
    # Envelope, fixed metadata, and projection markers are charged separately
    # from the variable subtrees. The charge also leaves room for the WS wrapper.
    page_budget = _ProjectionBudget(MANAGEMENT_DEBUG_PAGE_CHARACTERS)
    page_budget.consume(8_192 + 2_048 * len(provider_page))
    if providers_only:
        providers = _provider_page(provider_page, page_budget)
        return {
            "debug_id": trace.debug_id,
            "capture_incomplete": trace.is_capture_incomplete,
            "provider_requests": providers,
            "management_projection": {
                "provider_requests": page_metadata(
                    offset=safe_offset,
                    limit=safe_limit,
                    returned=len(providers),
                    has_more=len(trace.provider_requests)
                    > safe_offset + len(providers),
                    total=len(trace.provider_requests),
                ),
                "presentation_truncated": page_budget.truncated
                or any(
                    request[field].get("truncated")
                    for request in providers
                    for field in (
                        "request_meta",
                        "response_events_meta",
                        "error_meta",
                        "metrics_meta",
                    )
                ),
                "diagnostics_incomplete": any(
                    request.get("diagnostics_error") for request in providers
                ),
            },
        }

    derived = _derived_diagnostics(trace)
    # Reserve a bounded slice for summaries before large opt-in payloads.
    diagnostic_values: dict[str, Any] = {}
    diagnostic_meta: dict[str, Any] = {}
    for name, value in derived.items():
        diagnostic_values[name], diagnostic_meta[name] = _bounded_value(
            value, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
        )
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
        ("timeline", trace.timeline),
    ):
        field_values[name], field_meta[name] = _bounded_value(
            value, MANAGEMENT_DEBUG_VALUE_CHARACTERS, page_budget
        )

    providers = _provider_page(provider_page, page_budget)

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
        "provider_request_count": len(trace.provider_requests)
        + trace.provider_requests_omitted,
        "timeline_omitted": trace.timeline_omitted,
        "first_answer_ms": trace.first_answer_ms,
        "first_answer_source": trace.first_answer_source,
        **trace.usage_summary(),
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
