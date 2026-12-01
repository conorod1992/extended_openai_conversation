"""Tests for bounded management projection of volatile request debug captures."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    debug,
    debug_management_projection as projection,
    request_diagnostics,
)
from custom_components.extended_openai_conversation_responses.debug import DebugManager
from custom_components.extended_openai_conversation_responses.debug_management_projection import (
    debug_run_summaries,
    debug_trace_page,
)
from custom_components.extended_openai_conversation_responses.management_result_limits import (
    MANAGEMENT_DEBUG_PAGE_CHARACTERS,
    MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS,
)


def _captured_manager() -> tuple[DebugManager, str]:
    manager = DebugManager()
    manager.configure(enabled=True, limit=10)
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={"text": "hello"},
        incoming_conversation_id="conversation",
    )
    trace.system_prompt = "system " + ("s" * 100_000)
    trace.memory = {"retrieved": "m" * 100_000}
    trace.result = {"speech": "r" * 100_000}
    trace.error = {"message": "e" * 10_000}
    trace.continuity = {
        "resolved_conversation_id": "resolved",
        "resumed": True,
        "mode": "device",
    }
    for index in range(7):
        request = trace.start_provider_request(
            "responses",
            (),
            {
                "model": "gpt-test",
                "input": "i" * 100_000,
                "tools": [{"name": f"tool-{index}", "description": "t" * 5_000}],
            },
        )
        request.response_events = [{"type": "delta", "delta": "o" * 100_000}]
        request._event_bytes = 100_000
        request.successful = True
    manager.finish(trace, successful=True)
    return manager, trace.debug_id


@pytest.mark.parametrize(
    ("value", "budget", "expected"),
    [
        ([], 47, None),
        ({}, 47, None),
        (42, 9, None),
        (float("nan"), 128, "<invalid retained value>"),
        (
            {42: "invalid key", "next": "unreachable"},
            128,
            {"__management_truncated__": True},
        ),
        ({"short": "value"}, 59, {"__management_truncated__": True}),
        ({"🚀": "value"}, 63, {"__management_truncated__": True}),
    ],
)
def test_debug_value_projection_charges_before_emitting_structure(
    value, budget, expected
):
    projected, meta = projection._bounded_value(value, budget)
    assert projected == expected
    assert meta == {"truncated": True, "limit_characters": budget}
    json.dumps(projected, allow_nan=False)


def test_debug_value_projection_bounds_deep_and_wide_retained_values():
    nested = "not visible"
    for _ in range(32):
        nested = [nested]
    projected, meta = projection._bounded_value(nested, 100_000)
    assert meta["truncated"]
    for _ in range(17):
        [projected] = projected
    assert projected == "<management debug depth limit reached>"

    projected, meta = projection._bounded_value([False] * 500, 100_000)
    assert meta["truncated"]
    assert projected[:-1] == [False] * 256
    assert "truncated" in projected[-1]


def test_debug_trace_provider_requests_are_paged_and_aggregate_bounded() -> None:
    manager, debug_id = _captured_manager()

    first = debug_trace_page(manager, debug_id, provider_offset=0, provider_limit=2)
    assert first is not None
    provider_meta = first["management_projection"]["provider_requests"]
    assert len(first["provider_requests"]) == 2
    assert provider_meta == {
        "offset": 0,
        "limit": 2,
        "returned": 2,
        "has_more": True,
        "next_offset": 2,
        "total": 7,
    }
    assert first["management_projection"]["truncated"] is True
    assert first["management_projection"]["page"]["limit_characters"] == (
        MANAGEMENT_DEBUG_PAGE_CHARACTERS
    )
    assert first["management_projection"]["page"]["remaining_characters"] >= 0
    assert first["management_projection"]["system_prompt"]["truncated"] is True
    # The hard content budget deliberately leaves only modest JSON-structure overhead.
    assert len(json.dumps(first)) < MANAGEMENT_DEBUG_PAGE_CHARACTERS + 100_000

    second = debug_trace_page(manager, debug_id, provider_offset=2, provider_limit=2)
    assert second is not None
    second_meta = second["management_projection"]["provider_requests"]
    assert second_meta["offset"] == 2
    assert second_meta["next_offset"] == 4
    assert second_meta["total"] == 7
    assert [item["request_id"] for item in first["provider_requests"]] != [
        item["request_id"] for item in second["provider_requests"]
    ]


def test_capture_only_truncation_marks_management_trace() -> None:
    manager = DebugManager()
    manager.configure(enabled=True, limit=10)
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={"text": "hello"},
        incoming_conversation_id=None,
    )
    request = trace.start_provider_request("responses", (), {"input": "retained"})
    request.metrics["request_capture_truncated"] = True
    manager.finish(trace, successful=True)
    page = debug_trace_page(manager, trace.debug_id)
    [provider] = page["provider_requests"]
    assert provider["request_meta"]["truncated"] is False
    assert provider["request_meta"]["capture_truncated"] is True
    assert page["management_projection"]["truncated"] is True
    assert page["management_projection"]["presentation_truncated"] is False
    assert page["capture_incomplete"] is True
    assert debug_run_summaries(manager)[0]["capture_incomplete"] is True


def test_capture_fields_distinguish_loss_redaction_and_unattempted_fields(monkeypatch):
    monkeypatch.setattr(debug, "DEBUG_MAX_STRING_CHARACTERS", 64)
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={"text": "hello", "authorization": "SYNTHETIC_SECRET"},
        incoming_conversation_id=None,
    )
    agent = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )
    prompt = "s" * 100
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        debug.record_system_prompt(agent, prompt, time.monotonic())
        debug.record_memory_retrieval(
            "persistent", time.monotonic(), [{"content": "m" * 100}]
        )
    manager.finish(trace, successful=True, result={"nested": {"text": "r" * 100}})

    page = debug_trace_page(manager, trace.debug_id)
    fields = page["capture_fields"]
    assert fields["user_input"] == {
        "captured": True,
        "truncated": False,
        "redacted": True,
    }
    assert "SYNTHETIC_SECRET" not in json.dumps(page)
    for name in ("system_prompt", "memory.persistent_records", "result"):
        assert fields[name] == {"captured": True, "truncated": True, "redacted": False}
    assert "memory.temporary_records" not in fields
    assert page["prompt_metrics"]["characters"] == len(prompt)
    assert page["capture_incomplete"] is True
    assert page["management_projection"]["presentation_truncated"] is False
    [summary] = debug_run_summaries(manager)
    assert summary["successful"] is page["successful"] is True
    assert summary["capture_incomplete"] is True


def test_capture_budget_exhaustion_and_payload_metric_failure_are_independent(
    monkeypatch,
):
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
    )
    monkeypatch.setattr(debug, "_MAX_METRIC_CHARACTERS", 10)
    request = trace.start_provider_request(
        "responses", (), {"input": "available payload"}
    )
    assert request.request["kwargs"]["input"] == "available payload"
    assert request.metrics["payload_metrics_partial"] is True
    assert request.metrics["request_capture_truncated"] is False
    assert request.metrics["request_sha256"] is None
    assert request.metrics["approx_input_tokens"] is None
    trace._budget.remaining = 0
    request.add_event(
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 4, "output_tokens": 2}},
        }
    )
    request.finish(successful=True)
    manager.finish(trace, successful=True, result={"text": "completed"})

    page = debug_trace_page(manager, trace.debug_id)
    [provider] = page["provider_requests"]
    assert page["capture_fields"]["result"] == {
        "captured": True,
        "truncated": False,
        "redacted": False,
    }
    assert provider["response_events_meta"]["captured"] is False
    assert provider["response_events_meta"]["capture_truncated"] is True
    assert provider["usage"]["total_tokens"] == 6
    assert provider["successful"] is page["successful"] is True


def test_lossy_provider_normalization_withholds_exact_metrics_and_keeps_later_events():
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
    )
    key = "SYNTHETIC_KEY"
    request = trace.start_provider_request(
        "responses",
        (),
        {"input": SimpleNamespace(content=b"binary", api_key=key)},
    )
    assert request.metrics["input_characters"] is None
    assert request.metrics["input_sha256"] is None
    assert request.metrics["payload_breakdown_partial"] is True
    request.add_event({"nested": {"number": float("inf"), "authorization": key}})
    request.add_event({"type": "response.output_text.delta", "delta": "é"})
    request.finish(successful=True)
    manager.finish(trace, successful=True)

    page = debug_trace_page(manager, trace.debug_id)
    [provider] = page["provider_requests"]
    assert key not in json.dumps(page)
    assert provider["request_meta"]["capture_truncated"] is True
    assert provider["request_meta"]["redacted"] is True
    assert provider["response_events_meta"]["capture_truncated"] is True
    assert provider["response_events_meta"]["redacted"] is True
    assert (
        provider["response_events_meta"]["captured_bytes"]
        > provider["response_events_meta"]["captured_characters"]
    )
    assert provider["response_events"][-1]["delta"] == "é"


def test_management_projection_loss_does_not_change_capture_or_outcome(monkeypatch):
    manager, debug_id = _captured_manager()
    trace = manager._runs[0]

    def fail(**_kwargs):
        raise RuntimeError("SYNTHETIC_PRIVATE_METRICS_ERROR")

    monkeypatch.setattr(request_diagnostics, "largest_contributors", fail)
    page = debug_trace_page(manager, debug_id, provider_limit=1)
    assert page["management_projection"]["system_prompt"]["truncated"] is True
    assert page["management_projection"]["presentation_truncated"] is True
    assert page["management_projection"]["diagnostics_incomplete"] is True
    assert page["management_projection"]["provider_requests"]["has_more"] is True
    assert "SYNTHETIC_PRIVATE_METRICS_ERROR" not in json.dumps(page)
    assert not trace.is_capture_incomplete
    [summary] = debug_run_summaries(manager)
    assert summary["capture_incomplete"] is page["capture_incomplete"] is False
    assert summary["successful"] is page["successful"] is True


def test_tool_diagnostic_limit_marks_capture_loss_without_failing_the_run():
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
    )
    for _ in range(257):
        request_diagnostics.record_tool_execution(
            trace,
            {"spec": {"name": "read_status"}},
            None,
            time.monotonic(),
            True,
            {"result": "on"},
        )
    manager.finish(trace, successful=True)

    assert len(trace.memory[request_diagnostics._INTERNAL_TOOL_CALLS]) == 256
    page = debug_trace_page(manager, trace.debug_id)
    assert page["capture_fields"]["function_tool_calls"]["truncated"] is True
    assert page["successful"] is page["capture_incomplete"] is True


def test_debug_run_summary_cannot_return_an_unbounded_error_object() -> None:
    manager, _debug_id = _captured_manager()

    summary = debug_run_summaries(manager)[0]

    assert summary["error_meta"]["limit_characters"] == (
        MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS
    )
    assert summary["error_meta"]["truncated"] is True
    assert (
        len(json.dumps(summary["error"]))
        < MANAGEMENT_DEBUG_SUMMARY_VALUE_CHARACTERS + 500
    )
    assert summary["provider_request_count"] == 7
    assert summary["continuity_mode"] == "device"


def test_projection_depth_container_and_budget_limits_fail_closed() -> None:
    deep: object = "leaf"
    for _ in range(projection._MAX_DEPTH + 2):
        deep = {"next": deep}

    budget = projection._ProjectionBudget(10_000)
    projected = projection._project_value(deep, budget)
    serialized = json.dumps(projected)
    assert "management debug depth limit reached" in serialized
    assert budget.truncated is True

    many = {f"k{index}": index for index in range(projection._MAX_CONTAINER_ITEMS + 20)}
    budget = projection._ProjectionBudget(100_000)
    projected_many = projection._project_value(many, budget)
    assert projected_many["__management_truncated__"] is True
    assert len(
        [key for key in projected_many if key != "__management_truncated__"]
    ) == (projection._MAX_CONTAINER_ITEMS)
    assert budget.truncated is True

    budget = projection._ProjectionBudget(4)
    projected_small = projection._project_value({"abcdef": "value"}, budget)
    assert projected_small is None
    assert budget.remaining == 0
    assert budget.truncated is True


def test_bounded_value_and_text_share_page_budget_and_handle_non_json_values() -> None:
    page = projection._ProjectionBudget(5)
    text, meta = projection._bounded_text("abcdefgh", 100, page)
    assert text is None
    assert meta["truncated"] is True
    assert page.remaining == 0
    assert page.truncated is True

    class Custom:
        def __str__(self) -> str:
            return "custom-value"

    page = projection._ProjectionBudget(6)
    value, value_meta = projection._bounded_value({"custom": Custom()}, 100, page)
    assert value_meta["truncated"] is True
    assert page.remaining == 0
    assert page.truncated is True
    assert value is None


def test_debug_trace_page_clamps_provider_window_and_missing_id() -> None:
    manager, debug_id = _captured_manager()

    assert projection.debug_trace_page(manager, "missing") is None

    page = projection.debug_trace_page(
        manager,
        debug_id,
        provider_offset=-50,
        provider_limit=10_000,
    )
    assert page is not None
    provider = page["management_projection"]["provider_requests"]
    assert provider["offset"] == 0
    assert provider["limit"] == projection.MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX
    assert provider["returned"] == min(7, projection.MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX)


def test_debug_summary_saturates_counts_before_home_assistant_serialization():
    import orjson

    manager, _ = _captured_manager()
    maximum = (1 << 64) - 1
    for request in manager._runs[0].provider_requests:
        request.usage = {"input_tokens": maximum, "total_tokens": maximum}
    [summary] = debug_run_summaries(manager)
    assert summary["input_tokens"] == summary["total_tokens"] == maximum
    assert orjson.loads(orjson.dumps(summary))["total_tokens"] == maximum
