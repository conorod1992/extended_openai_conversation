"""Opt-in metadata diagnostics layered onto the existing request debugger."""

from __future__ import annotations

from copy import deepcopy
import time
from typing import Any

from .function_groups import get_function_group_runtime
from .ha_tool_result_compat import tool_result_data, tool_result_has_execution_error
from .payload_diagnostics import (
    approximate_tokens,
    cache_usage_metrics,
    largest_contributors,
    prompt_metrics,
    provider_payload_metrics,
)

_INTERNAL_PROMPT_METRICS = "_payload_prompt_metrics"
_INTERNAL_PREPARATION = "_payload_preparation"
_INTERNAL_TOOL_CALLS = "_payload_tool_calls"
_MODEL_API_SURFACES = {"responses", "chat.completions"}


def _debug_trace() -> Any | None:
    from .debug import current_debug_trace

    return current_debug_trace()


def _capture(trace: Any):
    from .debug import debug_capture

    return debug_capture(trace)


def _record_preparation(
    trace: Any, name: str, duration_ms: int, *, count: int | None = None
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


def _model_requests(trace: Any) -> list[Any]:
    return [
        request
        for request in trace.provider_requests
        if request.api_surface in _MODEL_API_SURFACES
    ]


def record_tool_execution(
    trace: Any,
    function_tool: Any,
    tool_input: Any,
    started: float,
    successful: bool,
    result: Any,
    *,
    result_characters: int | None = None,
) -> None:
    """Record a completed or interrupted tool attempt without affecting execution."""
    if trace is None:
        return
    with _capture(trace):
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
        calls.append(
            {
                "name": str(
                    spec.get("name") or getattr(tool_input, "tool_name", "unknown")
                )[:256],
                "implementation_type": str(implementation.get("type") or "unknown")[
                    :128
                ],
                "duration_ms": int((time.monotonic() - started) * 1000),
                "handler_returned": successful,
                "outcome": outcome,
                "successful": successful and outcome not in {"failed", "denied"},
                "result_characters": result_characters if successful else 0,
            }
        )


def record_provider_metrics(
    trace: Any, request: Any, api_surface: str, provider_kwargs: dict[str, Any]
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
            request.metrics["prompt_sections"] = deepcopy(
                trace.memory.get(_INTERNAL_PROMPT_METRICS, {}).get("sections", [])
            )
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


def provider_diagnostics(request: Any, data: dict[str, Any]) -> dict[str, Any]:
    try:
        metrics = dict(data.get("metrics", {}))
        metrics["cache_usage"] = cache_usage_metrics(request.usage)
        data["metrics"] = metrics
    except Exception:
        data["diagnostics_error"] = "provider_diagnostics_failed"
    return data


def trace_diagnostics(trace: Any, data: dict[str, Any]) -> dict[str, Any]:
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

        model_requests = [
            item
            for item in data.get("provider_requests", [])
            if isinstance(item, dict) and item.get("api_surface") in _MODEL_API_SURFACES
        ]
        first_model = model_requests[0] if model_requests else {}
        first_metrics = first_model.get("metrics", {})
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
        data["payload_latency_diagnostics"] = {
            "approximation_notice": (
                "Approximate token counts use characters / 4 and are not provider "
                "billing tokens. Cache ratios use provider-reported token counts only."
            ),
            "model_request_count": len(model_requests),
            "embedding_request_count": sum(
                1
                for item in data.get("provider_requests", [])
                if isinstance(item, dict) and item.get("api_surface") == "embeddings"
            ),
            "preparation": deepcopy(preparation),
            "function_tool_calls": deepcopy(tool_calls),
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


def summary_diagnostics(trace: Any, data: dict[str, Any]) -> dict[str, Any]:
    try:
        model_requests = _model_requests(trace)
        first_model = model_requests[0] if model_requests else None
        data["model_request_count"] = len(model_requests)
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
        model_input_tokens = sum(
            int(request.usage.get("input_tokens", 0)) for request in model_requests
        )
        model_cached_tokens = sum(
            int(request.usage.get("cached_input_tokens", 0))
            for request in model_requests
        )
        data["provider_reported_model_cache_ratio"] = (
            round(model_cached_tokens / model_input_tokens, 4)
            if model_input_tokens
            else None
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
            trace.memory[_INTERNAL_PROMPT_METRICS] = prompt_metrics(effective)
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


def first_text_latency(requests: Any) -> int | None:
    """Select the first request-relative text sample, including a zero latency."""
    return next(
        (
            request.first_text_ms
            for request in requests
            if request.first_text_ms is not None
        ),
        None,
    )
