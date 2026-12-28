"""Opt-in metadata diagnostics layered onto the existing request debugger."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from itertools import islice
import time
from typing import TYPE_CHECKING, Any

from .function_groups import get_function_group_runtime
from .ha_tool_result_compat import (
    ScheduledExecution,
    tool_result_data,
    tool_result_has_execution_error,
)
from .payload_diagnostics import (
    approximate_tokens,
    cache_usage_metrics,
    largest_contributors,
    prompt_metrics,
    provider_payload_metrics,
)

if TYPE_CHECKING:
    from .debug import DebugProviderRequest, DebugTrace

_INTERNAL_PROMPT_METRICS = "_payload_prompt_metrics"
_INTERNAL_PREPARATION = "_payload_preparation"
_INTERNAL_TOOL_CALLS = "_payload_tool_calls"
_MODEL_API_SURFACES = {"responses", "chat.completions"}


def _debug_trace() -> DebugTrace | None:
    from .debug import current_debug_trace

    return current_debug_trace()


def _capture(trace: DebugTrace | DebugProviderRequest) -> AbstractContextManager[None]:
    from .debug import debug_capture

    return debug_capture(trace)


def _record_preparation(
    trace: DebugTrace, name: str, duration_ms: int, *, count: int | None = None
) -> None:
    preparation = trace.memory.setdefault(_INTERNAL_PREPARATION, {})
    bucket = preparation.setdefault(
        name, {"calls": 0, "total_ms": 0, "max_ms": 0, "last_count": None}
    )
    bucket["calls"] += 1
    bucket["total_ms"] += duration_ms
    bucket["max_ms"] = max(bucket["max_ms"], duration_ms)
    if count is not None:
        bucket["last_count"] = count


def _result_characters(result: Any) -> int | None:
    tool_result = tool_result_data(result)
    if not isinstance(tool_result, dict):
        return None
    value = tool_result.get("result")
    return len(value) if isinstance(value, str) else None


def _slowest_phases(phases: dict[str, Any], limit: int = 10) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [
        {"name": name, "duration_ms": int(duration)}
        for name, duration in phases.items()
        if isinstance(duration, (int, float))
    ]
    return sorted(items, key=lambda item: item["duration_ms"], reverse=True)[:limit]


def _model_requests(trace: DebugTrace) -> list[DebugProviderRequest]:
    return [
        request
        for request in trace.provider_requests
        if request.api_surface in _MODEL_API_SURFACES
    ]


@dataclass(slots=True)
class ModelCacheMeasurements:
    """Fixed-size totals, with the ratio restricted to comparable requests."""

    reported: int = 0
    comparable: int = 0
    cached: int = 0
    comparable_cached: int = 0
    comparable_input: int = 0

    def add(self, usage: dict[str, int], headlines: int, cache_reported: bool) -> None:
        from .usage import add_usage_counts

        cached = usage.get("cached_input_tokens", 0)
        if not cache_reported and not cached:
            return
        self.reported += 1
        self.cached = add_usage_counts(self.cached, cached)
        input_tokens = usage.get("input_tokens", 0)
        if headlines & 1 or input_tokens:
            self.comparable += 1
            self.comparable_cached = add_usage_counts(self.comparable_cached, cached)
            self.comparable_input = add_usage_counts(
                self.comparable_input, input_tokens
            )


def _model_cache_metrics(
    trace: DebugTrace, requests: list[DebugProviderRequest], count: int
) -> dict[str, Any]:
    totals = replace(trace._omitted_model_cache)
    for request in requests:
        totals.add(request.usage, request.usage_headlines, request.usage_cache_reported)
    return {
        "provider_reported_model_cached_input_tokens": totals.cached
        if totals.reported
        else None,
        "provider_reported_model_cache_ratio": (
            round(totals.comparable_cached / totals.comparable_input, 4)
            if totals.comparable_input
            else None
        ),
        "model_cache_status": (
            "unavailable"
            if not totals.reported
            else "reported"
            if totals.comparable == count
            else "partial"
        ),
        "model_cache_comparable_requests": totals.comparable,
    }


def record_tool_execution(
    trace: DebugTrace | None,
    function_tool: Any,
    tool_input: Any,
    started: float,
    successful: bool,
    result: Any,
    *,
    result_characters: int | None = None,
    execution: Any = None,
    reason: str | None = None,
    handler_returned: bool | None = None,
) -> None:
    """Record a completed or interrupted tool attempt without affecting execution."""
    if trace is None or trace._invalidated:
        return
    with _capture(trace):
        from .debug import _CaptureBudget, _jsonable

        duration_ms = int((time.monotonic() - started) * 1000)
        spec = function_tool.get("spec", {}) if isinstance(function_tool, dict) else {}
        implementation = (
            function_tool.get("function", {}) if isinstance(function_tool, dict) else {}
        )
        payload = tool_result_data(result)
        value = payload.get("result") if isinstance(payload, dict) else None
        outcome = "returned" if successful else "failed"
        if tool_result_has_execution_error(result):
            outcome = (
                "denied"
                if isinstance(value, dict) and value.get("status") == "denied"
                else "failed"
            )
        if reason == "skipped":
            outcome = "skipped"
        elif reason == "recovery_requested":
            outcome = "recovery_requested"
        elif reason == "result_preparation_cancelled":
            outcome = "cancelled"
        elif reason == "result_preparation_failed":
            outcome = "failed"
        calls = trace.memory.setdefault(_INTERNAL_TOOL_CALLS, [])
        if len(calls) >= 256:
            trace.capture_incomplete = True
            trace.capture_fields["function_tool_calls"] = {
                "captured": True,
                "truncated": True,
                "redacted": False,
            }
            return
        if successful and result_characters is None:
            result_characters = _result_characters(result)
        budget = _CaptureBudget(2_048, credentials=trace._budget.credentials)
        identity = _jsonable(
            {
                "call_id": getattr(tool_input, "id", None),
                "name": spec.get("name") or getattr(tool_input, "tool_name", "unknown"),
                "implementation_type": implementation.get("type") or "unknown",
            },
            budget=budget,
        )
        details = {}
        for key, detail in (
            ("arguments", getattr(tool_input, "tool_args", None)),
            ("result", payload),
        ):
            limit = min(trace._budget.remaining, 8_192)
            content_budget = _CaptureBudget(
                limit, credentials=trace._budget.credentials
            )
            try:
                details[key] = _jsonable(detail, budget=content_budget)
            finally:
                trace._budget.take(limit - content_budget.remaining)
            details[f"{key}_truncated"] = content_budget.truncated
            details[f"{key}_redacted"] = content_budget.redacted
            trace.capture_incomplete |= content_budget.truncated
        effect = (
            "scheduled"
            if isinstance(payload, ScheduledExecution)
            else execution.outcome
            if execution is not None and execution.receipts
            else None
        )
        calls.append(
            {
                **identity,
                "duration_ms": duration_ms,
                "handler_returned": successful
                if handler_returned is None
                else handler_returned,
                "outcome": outcome,
                "reason": reason,
                "effect_outcome": effect,
                "effect_receipt_count": len(execution.receipts)
                if execution is not None
                else 0,
                "successful": successful and outcome not in {"failed", "denied"},
                "result_characters": result_characters if successful else 0,
                **details,
            }
        )


def record_tool_decision(tool_input: Any, reason: str) -> None:
    """Correlate an existing pre-dispatch decision without executing the call."""
    trace = _debug_trace()
    if trace is not None:
        record_tool_execution(
            trace, {}, tool_input, time.monotonic(), False, None, reason=reason
        )


def record_provider_metrics(
    trace: DebugTrace,
    request: DebugProviderRequest,
    api_surface: str,
    provider_kwargs: dict[str, Any],
    *,
    prompt_lengths: tuple[int, int] | None = None,
) -> None:
    with _capture(request):
        safe_kwargs = request.request.get("kwargs", {})
        if not isinstance(safe_kwargs, dict):
            safe_kwargs = {}
        input_value = safe_kwargs.get("input", safe_kwargs.get("messages"))
        tools = safe_kwargs.get("tools")
        request.metrics.update(provider_payload_metrics(input_value, tools))
        request.metrics["payload_breakdown_redacted"] = bool(
            request.metrics.get("request_capture_redacted")
        )
        request.metrics["request_index"] = len(trace.provider_requests)
        characters = request.metrics.get("request_characters")
        request.metrics["approx_request_tokens"] = (
            approximate_tokens(characters) if isinstance(characters, int) else None
        )
        for size_key, estimate_key in (
            ("input_characters", "approx_input_tokens"),
            ("tool_characters", "approx_tool_tokens"),
        ):
            size = request.metrics.get(size_key)
            request.metrics[estimate_key] = (
                approximate_tokens(size) if isinstance(size, int) else None
            )
        if provider_kwargs.get("tools") is None:
            request.metrics["approx_tool_tokens"] = 0
        is_model = api_surface in _MODEL_API_SURFACES
        request.metrics["model_request"] = is_model
        purpose = request.purpose
        if is_model and purpose == "context_summary":
            # The call site constructs exactly one user message. Measure its
            # prepared text independently of capture redaction and size limits.
            messages = provider_kwargs.get("input", provider_kwargs.get("messages"))
            if isinstance(messages, list) and len(messages) == 1:
                characters = len(messages[0]["content"])
                request.metrics["prompt_sections"] = [
                    {
                        "key": "context_summary",
                        "label": "Context summary prompt",
                        "volatility": "dynamic",
                        "characters": characters,
                        "approx_tokens": approximate_tokens(characters),
                    }
                ]
        elif is_model and purpose in {None, "conversation"}:
            sections = trace.memory.get(_INTERNAL_PROMPT_METRICS, {}).get(
                "sections", []
            )
            if prompt_lengths is not None:
                sections, partial = _effective_prompt_sections(
                    provider_kwargs, sections, prompt_lengths
                )
                request.metrics["prompt_attribution_partial"] = partial
            request.metrics["prompt_sections"] = sections
        request.metrics["explicit_prompt_cache"]["request_cache_key_present"] = bool(
            provider_kwargs.get("prompt_cache_key")
        )
        previous = next(
            (
                candidate
                for candidate in reversed(trace.provider_requests[:-1])
                if candidate.api_surface == api_surface
            ),
            None,
        )
        current_digest = request.metrics.get("tools_sha256")
        previous_digest = (
            previous.metrics.get("tools_sha256") if previous is not None else None
        )
        request.metrics["tools_same_as_previous_request"] = (
            current_digest == previous_digest
            if is_model and current_digest is not None and previous_digest is not None
            else None
        )
        request.metrics["model_request_index"] = (
            len(_model_requests(trace)) if is_model else None
        )
        request.metrics["payload_breakdown_partial"] = bool(
            request.metrics.get("request_capture_truncated")
        )


def _effective_prompt_sections(
    kwargs: dict[str, Any], rendered: list[dict[str, Any]], lengths: tuple[int, int]
) -> tuple[list[dict[str, Any]], bool]:
    """Attribute effective system text without another traversal of large strings."""
    items = kwargs.get("input", kwargs.get("messages"))
    if not isinstance(items, list):
        return [], True
    sections: list[dict[str, Any]] = []
    primary, ha_tools = lengths
    known_primary = primary + ha_tools + bool(primary and ha_tools)
    partial = len(items) > 512

    def add(key: str, label: str, chars: int) -> None:
        if chars > 0:
            sections.append(
                {
                    "key": key,
                    "label": label,
                    "volatility": "dynamic",
                    "characters": chars,
                    "approx_tokens": approximate_tokens(chars),
                }
            )

    summary = other = unattributed = 0
    for index, item in enumerate(islice(items, 512)):
        if not isinstance(item, dict) or item.get("role") not in (
            "system",
            "developer",
        ):
            continue
        content = item.get("content")
        if not isinstance(content, str):
            # Some routes use explicit cache blocks for the primary prompt.
            if not isinstance(content, list) or len(content) > 64:
                partial = True
                continue
            size = sum(
                len(text)
                for block in content
                if isinstance(block, dict)
                and isinstance(text := block.get("text"), str)
            )
        else:
            size = len(content)
        if index == 0 and known_primary and size == known_primary:
            represented = sum(entry.get("characters", 0) for entry in rendered)
            if 0 < represented <= primary:
                sections.extend(rendered)
                unattributed += primary - represented
            else:
                add("integration_prompt", "Integration prompt", primary)
            add("ha_tool_instructions", "HA LLM Tool instructions", ha_tools)
            unattributed += bool(primary and ha_tools)
        elif isinstance(content, str) and content.startswith("Conversation summary:\n"):
            summary += size
        else:
            other += size
    add("conversation_summary", "Conversation summaries", summary)
    add("other_system_messages", "Other system and developer messages", other)
    add("unattributed_system_text", "Unattributed system text", unattributed)
    return sections, partial


def provider_diagnostics(
    request: DebugProviderRequest, data: dict[str, Any]
) -> dict[str, Any]:
    try:
        metrics = dict(data.get("metrics", {}))
        metrics["cache_usage"] = cache_usage_metrics(
            request.usage, cache_reported=request.usage_cache_reported
        )
        data["metrics"] = metrics
    except Exception:
        data["diagnostics_error"] = "provider_diagnostics_failed"
    return data


_SUPPORT_PHASES = (
    "identity_resolution",
    "guest_policy",
    "continuity_resolution",
    "request_rules",
    "request_rule_matched",
    "local_repeat",
    "local_routing",
    "memory_retrieval",
    "prompt_preparation",
    "provider_dispatch",
    "provider_response",
    "function_tool_execution",
    "function_tool_exchange",
    "camera_acquisition",
    "camera_continuation",
    "conditional_finalizer_accepted",
    "conditional_finalizer_retry",
    "speech_processing",
)


def support_capture_status(trace: DebugTrace) -> dict[str, Any]:
    """Project fixed categories only, without serializing any request content."""
    # "completed" closes unsuccessful runs too. Report the last recorded
    # processing step separately from the request result and tool effect.
    phase = next(
        (
            event.get("phase")
            for event in reversed(trace.timeline)
            if event.get("phase") not in ("completed", "cancelled")
        ),
        None,
    )
    effect = next(
        (
            call["effect_outcome"]
            for call in reversed(trace.memory.get(_INTERNAL_TOOL_CALLS, []))
            if call.get("effect_outcome") is not None
        ),
        None,
    )
    return {
        "incomplete": trace.is_capture_incomplete,
        "result": "cancelled"
        if trace.phase == "cancelled"
        else "succeeded"
        if trace.successful
        else "failed",
        "phase": phase if phase in _SUPPORT_PHASES else None,
        "effect": effect
        if effect in ("completed", "rejected", "uncertain", "partial", "scheduled")
        else None,
    }


def trace_diagnostics(trace: DebugTrace, data: dict[str, Any]) -> dict[str, Any]:
    try:
        memory = dict(data.get("memory", {}))
        rich_prompt = memory.pop(_INTERNAL_PROMPT_METRICS, None)
        preparation = memory.pop(_INTERNAL_PREPARATION, {})
        tool_calls = memory.pop(_INTERNAL_TOOL_CALLS, [])
        data["memory"] = memory
        if isinstance(rich_prompt, dict):
            data["prompt_metrics"] = {
                **data.get("prompt_metrics", {}),
                **rich_prompt,
            }

        model_requests = _model_requests(trace)
        first_model = model_requests[0] if model_requests else None
        first_metrics = first_model.metrics if first_model is not None else {}
        input_breakdown = first_metrics.get("input_breakdown", {})
        input_kinds = (
            input_breakdown.get("by_kind", {})
            if isinstance(input_breakdown, dict)
            else {}
        )
        prompt_sections = [
            item
            for item in (first_metrics.get("prompt_sections") or [])
            if isinstance(item, dict)
        ]
        prompt_kinds = {"system", "developer"}
        if any(section.get("key") == "context_summary" for section in prompt_sections):
            prompt_kinds.add("user")
        non_prompt_input_kinds = {
            key: value
            for key, value in input_kinds.items()
            if key not in prompt_kinds and isinstance(value, dict)
        }
        model_count = sum(
            trace.provider_counts.get(surface, 0) for surface in _MODEL_API_SURFACES
        )
        data["payload_latency_diagnostics"] = {
            "approximation_notice": (
                "Approximate token counts use characters / 4 and are not provider "
                "billing tokens. Cache ratios use provider-reported token counts only."
            ),
            "model_request_count": model_count,
            **_model_cache_metrics(trace, model_requests, model_count),
            "embedding_request_count": trace.provider_counts.get("embeddings", 0),
            "preparation": preparation,
            "function_tool_calls": tool_calls,
            "slowest_phases": _slowest_phases(data.get("phases_ms", {})),
            "first_model_request_breakdown_partial": bool(
                first_metrics.get("payload_breakdown_partial")
            ),
            "largest_first_model_request_contributors": largest_contributors(
                prompt_sections=prompt_sections,
                tools=[
                    item
                    for item in (first_metrics.get("tool_breakdown") or [])
                    if isinstance(item, dict)
                ],
                input_kinds=non_prompt_input_kinds,
            ),
        }
    except Exception:
        data["payload_latency_diagnostics"] = {
            "diagnostics_error": "payload_diagnostics_failed"
        }
    return data


def summary_diagnostics(trace: DebugTrace, data: dict[str, Any]) -> dict[str, Any]:
    try:
        model_requests = _model_requests(trace)
        first_model = model_requests[0] if model_requests else None
        data["model_request_count"] = sum(
            trace.provider_counts.get(surface, 0) for surface in _MODEL_API_SURFACES
        )
        data["first_model_request_characters"] = (
            first_model.metrics.get("request_characters")
            if first_model is not None
            else None
        )
        data["first_model_request_approx_input_tokens"] = (
            first_model.metrics.get("approx_input_tokens")
            if first_model is not None
            else None
        )
        data.update(
            _model_cache_metrics(trace, model_requests, data["model_request_count"])
        )
        slowest = _slowest_phases(trace.phases_ms, limit=1)
        data["slowest_phase"] = slowest[0] if slowest else None
    except Exception:
        data["diagnostics_error"] = "summary_diagnostics_failed"
    return data


def record_prompt_render(effective: Any, started: float) -> None:
    trace = _debug_trace()
    if trace is not None:
        with _capture(trace):
            work = len(effective.text) * 4 + len(effective.sections) * 128
            if len(effective.sections) <= 512 and trace._analysis.take(work):
                trace.memory[_INTERNAL_PROMPT_METRICS] = prompt_metrics(effective)
            else:
                trace.memory[_INTERNAL_PROMPT_METRICS] = {
                    "section_analysis_unavailable": True
                }
            _record_preparation(
                trace, "prompt_render_core", int((time.monotonic() - started) * 1000)
            )


def record_exposed_entities(result: Any, started: float) -> None:
    trace = _debug_trace()
    if trace is not None:
        with _capture(trace):
            _record_preparation(
                trace,
                "exposed_entity_context",
                int((time.monotonic() - started) * 1000),
                count=len(result) if isinstance(result, list) else None,
            )


def record_tool_assembly(agent: Any, result: Any, started: float) -> None:
    trace = _debug_trace()
    if trace is not None:
        with _capture(trace):
            _record_preparation(
                trace,
                "function_tool_assembly",
                int((time.monotonic() - started) * 1000),
                count=len(result) if isinstance(result, list) else None,
            )
            runtime = get_function_group_runtime(
                agent.hass, agent.entry.entry_id, agent.subentry.subentry_id
            )
            if runtime is not None:
                trace.memory[_INTERNAL_PREPARATION]["function_groups"] = runtime.stats()


def first_text_latency(requests: Iterable[DebugProviderRequest]) -> dict[str, Any]:
    """Do not promote a later round when an earlier round had unscanned events."""
    request = next(
        (
            request
            for request in requests
            if request.api_surface in _MODEL_API_SURFACES
            and request.purpose in (None, "conversation")
            and request.first_text_status != "unavailable"
        ),
        None,
    )
    return {
        "first_text_ms": request.first_text_ms if request is not None else None,
        "first_text_estimate_ms": request.first_text_estimate_ms
        if request is not None
        else None,
        "first_text_status": request.first_text_status
        if request is not None
        else "unavailable",
    }
