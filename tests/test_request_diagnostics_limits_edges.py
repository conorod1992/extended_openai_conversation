"""Verify diagnostics continue to report only bounded, comparable measurements."""

from types import SimpleNamespace

from custom_components.extended_openai_conversation_responses import (
    debug,
    request_diagnostics as diagnostics,
)
from homeassistant.helpers import llm
from tests.test_debug_recorder_contracts import _begin


def test_cache_count_without_input_tokens_is_reported_without_estimating_a_ratio():
    metrics = diagnostics.ModelCacheMeasurements()
    metrics.add({"cached_input_tokens": 15}, headlines=0, cache_reported=True)
    assert metrics.reported == 1
    assert metrics.cached == 15
    assert metrics.comparable == metrics.comparable_input == 0


def test_pre_dispatch_tool_decision_is_recorded_only_while_trace_is_owned():
    manager = debug.DebugManager()
    trace = _begin(manager)
    call = llm.ToolInput(tool_name="lookup", tool_args={})

    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        diagnostics.record_tool_decision(call, "execution_limit")
        calls = trace.memory[diagnostics._INTERNAL_TOOL_CALLS]
        assert [item["reason"] for item in calls] == ["execution_limit"]
        manager.clear()
        diagnostics.record_tool_execution(trace, {}, call, 0.0, False, None)
        assert len(calls) == 1
        assert diagnostics._INTERNAL_TOOL_CALLS not in trace.memory


def test_oversized_prompt_still_records_preparation_without_section_analysis():
    trace = _begin(debug.DebugManager())
    prompt = SimpleNamespace(text="prompt", sections=[None] * 513)
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        diagnostics.record_prompt_render(prompt, diagnostics.time.monotonic())

    assert trace.memory[diagnostics._INTERNAL_PROMPT_METRICS] == {
        "section_analysis_unavailable": True
    }
    assert (
        trace.memory[diagnostics._INTERNAL_PREPARATION]["prompt_render_core"]["calls"]
        == 1
    )
