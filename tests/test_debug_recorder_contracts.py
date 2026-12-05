"""Contract tests for volatile request-debug recording and export."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import debug
from custom_components.extended_openai_conversation_responses.debug import DebugManager
from custom_components.extended_openai_conversation_responses.usage import RequestUsage
from homeassistant.helpers.intent import IntentResponse


def _begin(manager: DebugManager, index: int = 0):
    return manager.begin(
        entry_id="entry-1",
        subentry_id="agent-1",
        user_input={"text": f"hello {index}"},
        incoming_conversation_id=f"conversation-{index}",
    )


@pytest.mark.parametrize("scope", ["run", "assistant", "integration"])
def test_debug_retention_keeps_budget_and_evicts_the_right_capture(monkeypatch, scope):
    pool = debug._DebugPool()
    first = DebugManager(pool)
    second = DebugManager(pool) if scope == "integration" else first
    sizes = iter((60, 60))
    monkeypatch.setattr(debug, "_retained_bytes", lambda _: next(sizes))
    monkeypatch.setattr(
        debug, "DEBUG_MAX_RETAINED_BYTES", 100 if scope == "assistant" else 200
    )
    monkeypatch.setattr(
        debug,
        "DEBUG_MAX_TOTAL_RETAINED_BYTES",
        50 if scope == "run" else 100 if scope == "integration" else 200,
    )
    one = _begin(first)
    first.finish(one, successful=True)
    two = _begin(second, 1)
    second.finish(two, successful=True)
    state = second.status()["resources"]
    assert first.get_capture(one.debug_id) is None
    if scope == "run":
        assert second.get_capture(two.debug_id) is None
        assert state["integration_retained_bytes"] == 0
        assert state["omissions"]["run_too_large_to_retain"] == 2
    else:
        assert second.get_capture(two.debug_id) is two
        assert state["integration_retained_bytes"] == 60
        assert state["integration_evictions"] == {f"{scope}_bytes": 1}


@pytest.mark.parametrize("error_code", [None, "no_intent_match"])
def test_settled_intent_response_controls_trace_outcome(error_code):
    manager = DebugManager()
    trace = _begin(manager)
    trace.error_type = "IntermediateFailure" if error_code is None else None
    trace.error = {"internal": "previous error"} if error_code is None else {}
    response = IntentResponse(language="en")
    response.error_code = error_code
    result = SimpleNamespace(response=response)
    manager.finish(trace, successful=error_code is not None, result=result)
    assert trace.successful is (error_code is None)
    assert trace.error_type == (None if error_code is None else "IntentError")
    assert trace.error == {}


def test_recorder_marks_timeline_overflow_and_refuses_phases_after_release(monkeypatch):
    monkeypatch.setattr(debug, "_MAX_TIMELINE_ENTRIES", 1)
    manager = DebugManager()
    trace = _begin(manager)
    trace.timeline.clear()
    trace.record_phase("before", {"wide": "x" * 10_000})
    trace.record_phase("after")
    [first] = trace.timeline
    assert first["phase"] == "before"
    assert first["details_truncated"]
    assert trace.timeline_omitted >= 1
    assert trace.capture_incomplete
    manager.clear()
    baseline = trace.phase
    trace.record_phase("invalidated")
    assert trace.phase == baseline
    assert trace.capture_value("system_prompt", "private") is None
    assert trace.start_provider_request("responses", (), {}) is None


def test_unencodable_provider_event_stops_capture_without_raising(monkeypatch):
    trace = _begin(DebugManager())
    request = trace.start_provider_request("responses", (), {})
    monkeypatch.setattr(debug, "_jsonable", lambda *_args, **_kwargs: "\ud800")
    request.add_event({"type": "response.output_text.delta", "delta": "live"})
    assert request.response_events == []
    assert request.response_events_truncated


async def test_stream_redactor_setup_failure_preserves_provider_iterator(monkeypatch):
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
        credential="fixture-private-token",
    )
    event = {"type": "response.output_text.delta", "delta": "Live reply"}

    async def stream():
        yield event

    iterator = stream()
    redact = Mock(side_effect=RuntimeError("recorder setup failed"))
    monkeypatch.setattr(debug, "StreamCredentialRedactor", redact)
    endpoint = debug._DebugEndpointProxy(
        SimpleNamespace(create=AsyncMock(return_value=iterator)), "responses"
    )
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        returned = await endpoint.create(model="fixture")
        assert [item async for item in returned] == [event]
    redact.assert_called_once()
    [request] = trace.provider_requests
    assert request.response_events == []
    assert request._event_capture_stopped


def test_prompt_analysis_reports_size_without_claiming_unavailable_hash():
    trace = _begin(DebugManager())
    agent = SimpleNamespace(
        entry=SimpleNamespace(entry_id=trace.entry_id),
        subentry=SimpleNamespace(subentry_id=trace.subentry_id),
    )
    trace._analysis.remaining = 0
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        debug.record_system_prompt(agent, "Private system prompt", time.monotonic())
    assert trace.prompt_metrics == {
        "characters": len("Private system prompt"),
        "sha256": None,
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"unattainable": "private-value"}, {"__debug_truncated__": True}),
        (["private-value"], ["<debug capture budget exhausted>"]),
    ],
)
def test_debug_snapshot_stays_bounded_after_allocating_its_top_level_container(
    value, expected
):
    assert debug._jsonable(value, budget=debug._CaptureBudget(128)) == expected


@pytest.mark.parametrize(
    "payload", [{"nested": {"large": "0123456789" * 16}}, [["0123456789" * 16]]]
)
def test_debug_fingerprints_are_omitted_instead_of_claiming_partial_hashes(
    monkeypatch, payload
):
    monkeypatch.setattr(debug, "_MAX_METRIC_CHARACTERS", 80)
    assert debug._original_payload_metrics(payload) == (None, None)


def test_debug_uninspectable_payload_is_not_guessed():
    class FailingKey:
        def __str__(self):
            raise ValueError("private data")

    assert debug._original_payload_metrics({FailingKey(): "ignored"}) == (None, None)


def test_debug_manager_status_configure_and_clear() -> None:
    manager = DebugManager()

    assert manager.status()["enabled"] is False
    assert manager.status()["count"] == 0
    assert manager.status()["volatile"] is True

    manager.configure(enabled=True, limit=5)
    trace = _begin(manager)
    manager.finish(trace, successful=True, result={"response": "done"})

    assert manager.status()["enabled"] is True
    assert manager.status()["limit"] == 5
    assert manager.status()["count"] == 1
    assert manager.get(trace.debug_id)["result"] == {"response": "done"}
    assert manager.summaries()[0]["debug_id"] == trace.debug_id

    assert manager.clear() == 1
    assert manager.status()["count"] == 0
    assert manager.get(trace.debug_id) is None


def test_debug_manager_rejects_unknown_retention_limit() -> None:
    manager = DebugManager()

    with pytest.raises(ValueError, match="Debug run limit must be one of"):
        manager.configure(limit=7)


def test_debug_manager_retention_evicts_oldest_run() -> None:
    manager = DebugManager()
    manager.configure(enabled=True, limit=5)
    traces = []

    for index in range(6):
        trace = _begin(manager, index)
        manager.finish(trace, successful=True)
        traces.append(trace)

    summaries = manager.summaries()

    assert len(summaries) == 5
    assert manager.get(traces[0].debug_id) is None
    assert [item["debug_id"] for item in summaries] == [
        trace.debug_id for trace in reversed(traces[1:])
    ]


def test_provider_request_success_serializes_usage_and_redacts_credentials() -> None:
    manager = DebugManager()
    trace = _begin(manager)
    request = trace.start_provider_request(
        "responses",
        (),
        {
            "input": [{"role": "user", "content": "hello"}],
            "headers": {
                "Authorization": "Bearer CANARY_AUTH",
                "x-api-key": "CANARY_NESTED_KEY",
            },
        },
    )
    request.add_event(
        {
            "type": "response.completed",
            "response": {
                "usage": {
                    "input_tokens": 12,
                    "output_tokens": 4,
                    "total_tokens": 16,
                    "input_tokens_details": {"cached_tokens": 3},
                    "output_tokens_details": {"reasoning_tokens": 2},
                }
            },
        }
    )
    request.finish(successful=True)
    manager.finish(trace, successful=True)

    exported = manager.get(trace.debug_id)
    assert exported is not None
    provider = exported["provider_requests"][0]

    assert provider["successful"] is True
    assert provider["usage"] == {
        "input_tokens": 12,
        "output_tokens": 4,
        "total_tokens": 16,
        "cached_input_tokens": 3,
        "reasoning_tokens": 2,
    }
    serialized = json.dumps(exported, sort_keys=True)
    assert "CANARY_AUTH" not in serialized
    assert "CANARY_NESTED_KEY" not in serialized
    assert "<redacted credential>" in serialized


def test_provider_request_error_export_redacts_credentials() -> None:
    manager = DebugManager()
    trace = _begin(manager)
    request = trace.start_provider_request(
        "responses",
        (),
        {"input": [{"role": "user", "content": "hello"}]},
    )
    error = RuntimeError(
        "provider failed at https://alice:secret-password@example.invalid/ "
        "with Authorization: Bearer super-secret-token and api_key=super-secret-key"
    )

    request.finish(successful=False, error=error)
    manager.finish(trace, successful=False, error=error)

    exported = manager.get(trace.debug_id)
    assert exported is not None
    serialized = json.dumps(exported, sort_keys=True)

    assert exported["provider_requests"][0]["error_type"] == "RuntimeError"
    assert "secret-password" not in serialized
    assert "super-secret-token" not in serialized
    assert "super-secret-key" not in serialized
    assert exported["error"]["message"] == "Provider request failed"


def test_debug_export_handles_non_json_native_values() -> None:
    manager = DebugManager()
    trace = manager.begin(
        entry_id="entry-1",
        subentry_id="agent-1",
        user_input={
            "when": datetime(2026, 9, 11, 12, 30, tzinfo=UTC),
            "binary": b"abc",
            "set": {"one", "two"},
        },
        incoming_conversation_id=None,
    )
    manager.finish(trace, successful=True, result={"values": {1, 2, 3}})

    exported = manager.get(trace.debug_id)
    assert exported is not None

    assert exported["user_input"]["when"] == "2026-09-11T12:30:00+00:00"
    assert exported["user_input"]["binary"] == "<binary payload: 3 bytes>"
    assert sorted(exported["user_input"]["set"]) == ["one", "two"]
    json.dumps(exported)


@dataclass
class _Payload:
    value: str
    authorization: str


class _ModelDump:
    def model_dump(self, *, exclude_none: bool):
        assert exclude_none is True
        return {"value": "model", "api_key": "secret"}


class _AsDict:
    def as_dict(self):
        return {"value": "as-dict"}


class _ToDict:
    def to_dict(self):
        return {"value": "to-dict"}


class _AdapterFallback:
    def model_dump(self, **_kwargs):
        raise RuntimeError("model dump failed")

    def as_dict(self):
        raise RuntimeError("as dict failed")

    def to_dict(self):
        return {"value": "to-dict-after-errors"}


class _VarsPayload:
    def __init__(self) -> None:
        self.value = "vars"


class _ReprOnly:
    __slots__ = ()

    def __repr__(self) -> str:
        return "<fallback>"


def _trace() -> debug.DebugTrace:
    return debug.DebugTrace(
        debug_id="debug-1",
        entry_id="entry-1",
        subentry_id="agent-1",
        started_at="2026-09-13T10:00:00+00:00",
        user_input={"text": "hello"},
        incoming_conversation_id="conversation-1",
        _started_monotonic=debug.time.monotonic(),
    )


def test_jsonable_bounds_and_redacts_arbitrary_sdk_values(monkeypatch) -> None:
    monkeypatch.setattr(debug, "DEBUG_MAX_STRING_CHARACTERS", 4)

    value = {
        "Authorization": "Bearer secret",
        "x-api-key": "secret",
        "text": "abcdefgh",
        "binary": b"abc",
        "when": datetime(2026, 1, 2, tzinfo=UTC),
        "items": (1, {2, 3}),
        "data": _Payload("ok", "secret"),
        "model": _ModelDump(),
        "as_dict": _AsDict(),
        "to_dict": _ToDict(),
        "vars": _VarsPayload(),
    }

    serialized = debug._jsonable(value)

    assert serialized["Authorization"] == "<redacted credential>"
    assert serialized["x-api-key"] == "<redacted credential>"
    assert serialized["text"].startswith("abcd\n<truncated 4")
    assert serialized["binary"] == "<binary payload: 3 bytes>"
    assert serialized["when"].startswith("2026-01-02")
    assert serialized["data"]["authorization"] == "<redacted credential>"
    for adapter in ("model", "as_dict", "to_dict"):
        assert serialized[adapter] == "<unsupported debug value>"
    assert serialized["vars"] == {"value": "vars"}
    assert sorted(serialized["items"][1]) == [2, 3]


def test_jsonable_adapter_failures_fall_through_without_breaking_capture() -> None:
    assert debug._jsonable(_AdapterFallback()) == "<unsupported debug value>"
    assert debug._jsonable(_ReprOnly()) == "<unsupported debug value>"

    nested: object = "leaf"
    for _ in range(22):
        nested = [nested]
    assert "maximum debug serialization depth" in str(debug._jsonable(nested))


def test_usage_text_and_action_detection_support_provider_variants() -> None:
    assert debug._extract_usage("not-a-dict") is None
    assert debug._extract_usage({"response": {"usage": "bad"}}) is None
    assert debug._extract_usage(
        {
            "response": {
                "usage": {
                    "prompt_tokens": 3,
                    "completion_tokens": 4,
                    "prompt_tokens_details": {"cached_tokens": 2},
                    "completion_tokens_details": {"reasoning_tokens": 1},
                }
            }
        }
    ) == {
        "input_tokens": 3,
        "output_tokens": 4,
        "total_tokens": 7,
        "cached_input_tokens": 2,
        "reasoning_tokens": 1,
    }
    usage = debug._extract_usage(
        {"usage": {"input_tokens": -1, "output_tokens": "4", "total_tokens": 9}}
    )
    assert usage is not None
    assert usage["total_tokens"] == 9

    assert debug._event_has_text({"type": "response.output_text.delta", "delta": "x"})
    assert debug._event_has_text({"choices": [{"delta": {"content": "x"}}]})
    assert not debug._event_has_text({"choices": [None, {"delta": {}}]})
    assert debug._event_has_action({"type": "response.function_call_arguments.delta"})
    assert debug._event_has_action({"item": {"type": "web_search_call"}})
    assert not debug._event_has_action({"item": {"type": "message"}})


def test_sdk_event_capture_does_not_materialize_an_unbounded_model_dump(monkeypatch):
    class Event(debug.OpenAIModel):
        type: str
        delta: str

    def reject_unbounded_dump(*args, **kwargs):
        raise AssertionError("the SDK model must be read under the capture budget")

    monkeypatch.setattr(Event, "model_dump", reject_unbounded_dump)
    request = _request()
    request.add_event(Event(type="response.output_text.delta", delta="reply"))
    assert request.response_events == [
        {"type": "response.output_text.delta", "delta": "reply"}
    ]
    assert request.first_text_ms is not None


@pytest.mark.parametrize(
    ("surface", "event"),
    [
        ("responses", {"type": "response.refusal.delta", "delta": "Cannot help"}),
        ("chat_completions", {"choices": [{"delta": {"refusal": "Cannot help"}}]}),
    ],
)
def test_refusal_delta_records_first_text_before_completion(
    surface, event, monkeypatch
):
    request = debug.DebugProviderRequest(
        request_id="refusal",
        api_surface=surface,
        started_at="now",
        started_offset_ms=0,
        request={},
        metrics={},
        _started_monotonic=10.0,
    )
    monkeypatch.setattr(debug.time, "monotonic", lambda: 10.25)
    request.add_event(event)
    assert request.first_text_ms == 250


def test_provider_request_records_timings_usage_and_truncates(monkeypatch) -> None:
    request = debug.DebugProviderRequest(
        request_id="req-1",
        api_surface="responses",
        started_at="now",
        started_offset_ms=0,
        request={},
        metrics={},
        _started_monotonic=debug.time.monotonic(),
    )
    monkeypatch.setattr(debug, "DEBUG_MAX_EVENT_BYTES", 100)

    request.add_event(
        {
            "type": "response.output_text.delta",
            "delta": "hello",
            "usage": {"input_tokens": 2, "output_tokens": 3},
        }
    )
    assert request.first_event_ms is not None
    assert request.first_text_ms is not None
    assert request.usage["total_tokens"] == 5

    request.add_event(
        {"type": "response.function_call_arguments.delta", "payload": "x" * 200}
    )
    assert request.first_action_ms is not None
    assert request.response_events_truncated is True
    retained = list(request.response_events)
    request.add_event({"type": "ignored"})
    assert request.response_events == retained

    error = RuntimeError("provider failed")
    monkeypatch.setattr(
        debug, "provider_error_metadata", lambda err: {"message": str(err)}
    )
    request.finish(successful=False, error=error)
    duration = request.duration_ms
    request.finish(successful=True)
    assert request.duration_ms == duration
    assert request.successful is True
    assert request.error_type is None
    assert request.as_dict()["request_id"] == "req-1"


@pytest.mark.parametrize("malformed", [False, True])
def test_provider_event_byte_ceiling_and_terminal_metadata(monkeypatch, malformed):
    request = _begin(DebugManager()).start_provider_request("responses", (), {})
    first = {"type": "response.output_text.delta", "delta": "é😀"}
    size = len(
        json.dumps(first, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    # A valid event exactly at the byte ceiling fits. An event with the same
    # character count but a smaller byte allowance must truncate.
    monkeypatch.setattr(debug, "DEBUG_MAX_EVENT_BYTES", size)
    request.add_event(first)
    assert request.response_events == [first]
    assert request.first_text_ms is not None

    if malformed:
        monkeypatch.setattr(debug, "DEBUG_MAX_EVENT_BYTES", 1000)
        request.add_event({"type": "response.output_text.delta", "delta": "\ud800"})
        normalized = {"type": "response.output_text.delta", "delta": r"\ud800"}
        assert request.response_events == [first, normalized]
        monkeypatch.setattr(debug, "DEBUG_MAX_EVENT_BYTES", size)
        request.add_event(first)
    else:
        request = _begin(DebugManager()).start_provider_request("responses", (), {})
        monkeypatch.setattr(debug, "DEBUG_MAX_EVENT_BYTES", size - 1)
        request.add_event(first)
        assert request.first_text_ms is not None
    assert request.response_events == ([first, normalized] if malformed else [])
    assert request.response_events_truncated

    request.add_event({"type": "response.function_call_arguments.delta"})
    request.add_event(
        {
            "type": "response.incomplete",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "usage": {"input_tokens": 2, "output_tokens": 3},
            },
        }
    )
    request.finish(successful=True)
    assert request.response_events == ([first, normalized] if malformed else [])
    assert request.first_action_ms is not None
    assert request.usage["total_tokens"] == 5
    assert request.successful is False
    assert request.error_type == "TokenLengthExceededError"


def test_trace_request_metrics_summary_and_manager_lifecycle() -> None:
    trace = _trace()
    first = trace.start_provider_request(
        "responses", ("arg",), {"input": "hello", "tools": [{"type": "function"}]}
    )
    second = trace.start_provider_request("embeddings", (), {"input": "world"})
    first.usage = {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}
    second.usage = {"input_tokens": 4, "cached_input_tokens": 2}
    first.first_text_ms = 12
    trace.continuity = {"resolved_conversation_id": "resolved", "resumed": True}

    summary = trace.summary()
    assert summary["provider_request_count"] == 2
    assert summary["first_text_ms"] == 12
    assert summary["input_tokens"] == 7
    assert summary["output_tokens"] == 2
    assert summary["total_tokens"] == 5
    assert summary["cached_input_tokens"] == 2
    assert summary["resolved_conversation_id"] == "resolved"
    assert first.metrics["tool_count"] == 1
    assert len(first.metrics["request_sha256"]) == 64

    manager = debug.DebugManager()
    with pytest.raises(ValueError, match="Debug run limit"):
        manager.configure(limit=7)
    manager.configure(enabled=True, limit=5)
    assert manager.status()["enabled"] is True
    assert manager.status()["limit"] == 5

    for index in range(6):
        run = manager.begin(
            entry_id="entry-1",
            subentry_id="agent-1",
            user_input={"index": index},
            incoming_conversation_id=None,
        )
        manager.finish(run, successful=True, result={"index": index})
    assert manager.status()["count"] == 5
    newest = manager.summaries()[0]["debug_id"]
    assert manager.get(newest) is not None
    assert manager.get("missing") is None
    assert manager.clear() == 5
    assert manager.clear() == 0


def test_debug_manager_is_scoped_per_agent() -> None:
    hass = SimpleNamespace(data={})
    first = debug.get_debug_manager(hass, "entry", "one")
    assert debug.get_debug_manager(hass, "entry", "one") is first
    assert debug.get_debug_manager(hass, "entry", "two") is not first


def test_record_current_provider_failure_leaves_unrelated_request_outcome_alone(
    monkeypatch,
) -> None:
    error = RuntimeError("boom")
    monkeypatch.setattr(
        debug, "provider_error_metadata", lambda err: {"message": str(err)}
    )

    debug.record_current_provider_failure(error)

    trace = _trace()
    request = trace.start_provider_request("responses", (), {})
    request.finish(successful=True)
    token = debug._ACTIVE_DEBUG_TRACE.set(trace)
    try:
        debug.record_current_provider_failure(error)
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)

    assert trace.error_type == "RuntimeError"
    assert trace.error == {"message": "boom"}
    assert request.successful is True
    assert request.error_type is None


class _Stream:
    def __init__(self, events, *, error: BaseException | None = None) -> None:
        self.events = list(events)
        self.error = error
        self.closed = False
        self.exited = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.events:
            return self.events.pop(0)
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        raise StopAsyncIteration

    async def __aexit__(self, _exc_type, _exc, _tb):
        self.exited = True

    async def close(self):
        self.closed = True
        return "closed"


async def test_debug_async_stream_records_success_error_context_and_close() -> None:
    request = debug.DebugProviderRequest(
        "req", "responses", "now", 0, {}, {}, _started_monotonic=debug.time.monotonic()
    )
    delegate = _Stream([{"type": "response.output_text.delta", "delta": "hi"}])
    wrapped = debug._DebugAsyncStream(delegate, request)
    assert wrapped.__aiter__() is wrapped
    assert await wrapped.__anext__() == {
        "type": "response.output_text.delta",
        "delta": "hi",
    }
    with pytest.raises(StopAsyncIteration):
        await wrapped.__anext__()
    assert request.successful is True

    failed_request = debug.DebugProviderRequest(
        "req2", "responses", "now", 0, {}, {}, _started_monotonic=debug.time.monotonic()
    )
    failed = debug._DebugAsyncStream(
        _Stream([], error=RuntimeError("stream failed")), failed_request
    )
    with pytest.raises(RuntimeError, match="stream failed"):
        await failed.__anext__()
    assert failed_request.successful is False

    context_request = debug.DebugProviderRequest(
        "req3", "responses", "now", 0, {}, {}, _started_monotonic=debug.time.monotonic()
    )
    context_delegate = _Stream([])
    context = debug._DebugAsyncStream(context_delegate, context_request)
    assert await context.__aenter__() is context
    await context.__aexit__(None, None, None)
    assert context_delegate.exited is True
    assert context_request.successful is True

    close_request = debug.DebugProviderRequest(
        "req4", "responses", "now", 0, {}, {}, _started_monotonic=debug.time.monotonic()
    )
    close_delegate = _Stream([])
    closing = debug._DebugAsyncStream(close_delegate, close_request)
    assert await closing.close() == "closed"
    assert close_delegate.closed is True
    assert close_request.successful is True


class _Endpoint:
    def __init__(self, result=None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.extra = "endpoint-extra"

    async def create(self, *_args, **_kwargs):
        if self.error is not None:
            raise self.error
        return self.result


async def test_endpoint_proxy_is_transparent_without_trace_and_records_calls_with_trace() -> (
    None
):
    plain_result = {"id": "response", "usage": {"input_tokens": 1}}
    plain = debug._DebugEndpointProxy(_Endpoint(plain_result), "responses")
    assert await plain.create(model="gpt-test") is plain_result
    assert plain.extra == "endpoint-extra"

    trace = _trace()
    token = debug._ACTIVE_DEBUG_TRACE.set(trace)
    try:
        result = await debug._DebugEndpointProxy(
            _Endpoint(plain_result), "responses"
        ).create(model="gpt-test", input="hello")
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)
    assert result is plain_result
    assert len(trace.provider_requests) == 1
    request = trace.provider_requests[0]
    assert request.successful is True
    assert request.stream_open_ms is None
    assert request.response_received_ms is not None
    assert request.usage["input_tokens"] == 1

    failed_trace = _trace()
    token = debug._ACTIVE_DEBUG_TRACE.set(failed_trace)
    try:
        with pytest.raises(RuntimeError, match="provider failed"):
            await debug._DebugEndpointProxy(
                _Endpoint(error=RuntimeError("provider failed")), "responses"
            ).create(input="hello")
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)
    assert failed_trace.provider_requests[0].successful is False

    stream_trace = _trace()
    token = debug._ACTIVE_DEBUG_TRACE.set(stream_trace)
    try:
        stream = await debug._DebugEndpointProxy(
            _Endpoint(_Stream([{"type": "event"}])), "responses"
        ).create(input="hello")
        assert isinstance(stream, debug._DebugAsyncStream)
        assert await stream.__anext__() == {"type": "event"}
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)


def test_openai_client_proxy_wraps_supported_resources_and_delegates_other_attrs() -> (
    None
):
    delegate = SimpleNamespace(
        responses=_Endpoint(),
        chat=SimpleNamespace(completions=_Endpoint(), other="chat-extra"),
        embeddings=_Endpoint(),
        api_key="secret",
    )
    proxy = debug.DebugOpenAIClientProxy(delegate)

    assert isinstance(proxy.responses, debug._DebugEndpointProxy)
    assert isinstance(proxy.chat.completions, debug._DebugEndpointProxy)
    assert isinstance(proxy.embeddings, debug._DebugEndpointProxy)
    assert proxy.chat.other == "chat-extra"
    assert proxy.api_key == "secret"


async def test_owned_request_records_failure_and_resets_context(
    monkeypatch, entry_agent, entry_input
) -> None:
    from custom_components.extended_openai_conversation_responses.continuity import (
        ConversationContinuity,
    )
    from custom_components.extended_openai_conversation_responses.conversation import (
        ExtendedOpenAIAgentEntity,
    )

    async def fail(_self, _user_input):
        raise RuntimeError("pipeline failed")

    async def no_result(_self, *_args, **_kwargs):
        return []

    def empty_prompt(_self, *_args, **_kwargs):
        return ""

    async def no_resolve(
        _self,
        _mode,
        _scope,
        _device_id,
        _incoming_conversation_id,
        _timeout_minutes,
        *,
        namespace=None,
    ):
        return None

    entry_agent._async_process_with_continuity = lambda request: fail(
        entry_agent, request
    )
    monkeypatch.setattr(ExtendedOpenAIAgentEntity, "_async_handle_message", no_result)
    monkeypatch.setattr(
        ExtendedOpenAIAgentEntity, "_async_retrieve_memories", no_result
    )
    monkeypatch.setattr(
        ExtendedOpenAIAgentEntity,
        "_async_retrieve_temporary_memories",
        no_result,
    )
    monkeypatch.setattr(ExtendedOpenAIAgentEntity, "_build_system_prompt", empty_prompt)
    monkeypatch.setattr(ConversationContinuity, "async_resolve", no_resolve)
    monkeypatch.setattr(
        debug, "provider_error_metadata", lambda err: {"message": str(err)}
    )

    hass = entry_agent.hass
    manager = debug.get_debug_manager(hass, "entry", "agent")
    manager.configure(enabled=True)
    with pytest.raises(RuntimeError, match="pipeline failed"):
        await entry_agent.async_process(entry_input)

    assert debug.current_debug_trace() is None
    summary = manager.summaries()[0]
    assert summary["successful"] is False
    assert summary["error_type"] == "RuntimeError"


class _ToDictFailure:
    __slots__ = ()

    def to_dict(self):
        raise RuntimeError("to_dict failed")

    def __repr__(self) -> str:
        return "<to-dict-fallback>"


class _FlakyVars:
    def __init__(self) -> None:
        self._dict_reads = 0
        self.value = "present"

    def __getattribute__(self, name: str):
        if name == "__dict__":
            reads = object.__getattribute__(self, "_dict_reads")
            object.__setattr__(self, "_dict_reads", reads + 1)
            if reads >= 1:
                raise RuntimeError("vars failed")
        return object.__getattribute__(self, name)

    def __repr__(self) -> str:
        return "<vars-fallback>"


def _request(name: str = "request") -> debug.DebugProviderRequest:
    return debug.DebugProviderRequest(
        request_id=name,
        api_surface="responses",
        started_at="now",
        started_offset_ms=0,
        request={},
        metrics={},
        _started_monotonic=debug.time.monotonic(),
    )


def _residual_trace() -> debug.DebugTrace:
    return debug.DebugTrace(
        debug_id="debug-residual",
        entry_id="entry",
        subentry_id="agent",
        started_at="now",
        user_input={"text": "hello"},
        incoming_conversation_id=None,
        _started_monotonic=debug.time.monotonic(),
    )


def test_jsonable_adapter_failures_and_non_mapping_event_inputs() -> None:
    """Opaque debug objects and malformed events remain safe to inspect."""
    assert debug._jsonable(_ToDictFailure()) == "<unsupported debug value>"
    assert debug._jsonable(_FlakyVars())["value"] == "present"

    assert debug._event_has_text("not-an-event") is False
    assert debug._event_has_action(42) is False


def test_record_provider_failure_without_provider_request(monkeypatch) -> None:
    """A turn-level provider error is still recorded before any request object exists."""
    trace = _residual_trace()
    error = RuntimeError("provider failed before request")
    monkeypatch.setattr(
        debug, "provider_error_metadata", lambda err: {"message": str(err)}
    )

    token = debug._ACTIVE_DEBUG_TRACE.set(trace)
    try:
        debug.record_current_provider_failure(error)
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)

    assert trace.error_type == "RuntimeError"
    assert trace.error == {"message": "provider failed before request"}
    assert trace.provider_requests == []


class _BareStream:
    def __init__(self) -> None:
        self.extra = "delegate-extra"

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class _SyncCloseStream(_BareStream):
    def close(self):
        return "sync-closed"


async def test_debug_stream_optional_context_and_close_paths() -> None:
    """Stream wrapping tolerates delegates without context/close hooks and sync close."""
    bare_request = _request("bare")
    bare = debug._DebugAsyncStream(_BareStream(), bare_request)
    await bare.__aexit__(None, None, None)
    assert bare_request.successful is True
    assert bare.extra == "delegate-extra"

    no_close_request = _request("no-close")
    no_close = debug._DebugAsyncStream(_BareStream(), no_close_request)
    assert await no_close.close() is None
    assert no_close_request.successful is True

    sync_request = _request("sync-close")
    sync_close = debug._DebugAsyncStream(_SyncCloseStream(), sync_request)
    assert await sync_close.close() == "sync-closed"
    assert sync_request.successful is True


@pytest.mark.parametrize("hook", ["__aiter__", "__aenter__", "__aexit__", "close"])
async def test_debug_stream_records_delegate_hook_failure_once(monkeypatch, hook):
    failure = RuntimeError("provider stream hook failed")

    class Delegate(_SyncCloseStream):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    def raise_failure(*_args):
        raise failure

    async def raise_async_failure(*_args):
        raise failure

    request = _request("hook-failure")
    wrapped = debug._DebugAsyncStream(Delegate(), request)
    replacement = raise_failure if hook == "__aiter__" else raise_async_failure
    with monkeypatch.context() as faults:
        faults.setattr(Delegate, hook, replacement)
        with pytest.raises(RuntimeError) as caught:
            if hook == "__aiter__":
                aiter(wrapped)
            elif hook == "__aexit__":
                async with wrapped:
                    pass
            else:
                await getattr(wrapped, hook)()
        assert caught.value is failure

    assert request.successful is False
    assert request.error_type == "RuntimeError"
    public_error = {"code": "provider_error", "message": "Provider request failed"}
    assert request.error == public_error
    assert await wrapped.close() == "sync-closed"
    assert request.successful is False
    assert request.error == public_error


async def test_debug_stream_context_returns_delegate_metadata_unchanged():
    session = object()

    class Delegate(_BareStream):
        async def __aenter__(self):
            return session

        async def __aexit__(self, *_args):
            return True

    request = _request("metadata-context")
    async with debug._DebugAsyncStream(Delegate(), request) as entered:
        assert entered is session
        raise ValueError("delegate suppresses the caller error")
    assert request.successful is False
    assert request.error_type == "ValueError"
    assert request.error == {
        "code": "provider_error",
        "message": "Provider request failed",
    }


class _ResidualEndpoint:
    def __init__(self, result) -> None:
        self.result = result

    async def create(self, *_args, **_kwargs):
        return self.result


async def test_endpoint_proxy_leaves_stream_untouched_without_active_trace() -> None:
    """Instrumentation stays inert when capture is disabled, including streaming calls."""
    stream = _BareStream()
    proxy = debug._DebugEndpointProxy(_ResidualEndpoint(stream), "responses")

    assert await proxy.create(input="hello") is stream


@pytest.mark.parametrize(
    "snapshot",
    [
        {"type": "response.output_text.done", "text": "answer"},
        {"type": "response.refusal.done", "refusal": "answer"},
        {
            "type": "response.content_part.done",
            "part": {"type": "output_text", "text": "answer"},
        },
        {
            "type": "response.output_item.done",
            "item": {
                "type": "message",
                "content": [{"type": "refusal", "refusal": "answer"}],
            },
        },
    ],
)
def test_first_text_tracks_responses_snapshots_before_the_terminal_event(snapshot):
    manager = DebugManager()
    manager.configure(enabled=True, limit=5)
    provider = _begin(manager).start_provider_request("responses", (), {})
    provider.add_event({"type": "response.output_text.done", "text": ""})
    assert provider.first_text_ms is None
    provider.add_event(snapshot)
    assert provider.first_text_ms is not None


async def test_debug_capture_limit_does_not_intercept_uncaptured_provider_calls(
    monkeypatch,
):
    monkeypatch.setattr(debug, "DEBUG_MAX_PROVIDER_REQUESTS", 1)
    manager = DebugManager()
    manager.configure(enabled=True, limit=5)
    trace = _begin(manager)
    response = _BareStream()
    endpoint = debug._DebugEndpointProxy(_ResidualEndpoint(response), "responses")
    token = debug._ACTIVE_DEBUG_TRACE.set(trace)
    try:
        captured = await endpoint.create(input="first", stream=True)
        assert isinstance(captured, debug._DebugAsyncStream)
        await captured.close()
        for query in ("second", "third"):
            attempt = debug.DebugProviderAttempt()
            assert await attempt.create(endpoint, input=query, stream=True) is response
            assert attempt.request is None
            attempt.finish()
        assert len(trace.provider_requests) == 1
        assert trace.provider_requests_omitted == 2
        assert trace.provider_requests[0].successful is True
        assert trace.capture_incomplete
        assert (
            trace.notes.count("Additional provider calls were omitted from capture.")
            == 1
        )
    finally:
        debug._ACTIVE_DEBUG_TRACE.reset(token)


def test_debug_payload_fingerprint_hashes_redacted_dataclass_content():
    @dataclass
    class Request:
        api_key: str
        text: str

    data = '{"api_key":"<redacted credential>","text":"café"}'
    expected = (len(data), hashlib.sha256(data.encode()).hexdigest())
    assert debug._original_payload_metrics(Request("first key", "café")) == expected
    assert debug._original_payload_metrics(Request("second key", "café")) == expected
    assert debug._original_payload_metrics(Request("first key", "changed")) != expected


@pytest.mark.parametrize("kind", ["mapping", "sequence"])
def test_debug_fingerprint_exits_when_opening_delimiter_exceeds_budget(
    monkeypatch, kind
):
    class Uninspectable:
        def __repr__(self):
            pytest.fail("metric writer inspected a value after exhausting its budget")

    monkeypatch.setattr(debug, "_MAX_METRIC_CHARACTERS", 0)
    item = Uninspectable()
    payload = {"private": item} if kind == "mapping" else [item]
    assert debug._original_payload_metrics(payload) == (None, None)


def test_debug_already_accounted_usage_is_immune_to_late_reported_totals():
    request = _request("usage")
    request.set_accounted_usage(RequestUsage(input_tokens=9, output_tokens=4))
    request.add_event(
        {
            "type": "response.completed",
            "response": {"usage": {"input_tokens": 900, "output_tokens": 400}},
        }
    )
    assert request.usage["input_tokens"] == 9
    assert request.usage["output_tokens"] == 4
    assert len(request.response_events) == 1


@pytest.mark.parametrize("visible_part", ["output_text", "refusal", None])
def test_completed_responses_debug_counts_tools_and_only_visible_output(visible_part):
    message = {
        "type": "message",
        "content": [
            {"type": "output_text", "text": ""},
            {"type": "refusal", "refusal": ""},
            {"type": "reasoning", "text": "not presented"},
        ],
    }
    if visible_part is not None:
        key = "text" if visible_part == "output_text" else "refusal"
        message["content"].append({"type": visible_part, key: "presented"})
    request = _request("completed")
    request.add_event(
        {"output": [message, {"type": "web_search_call"}]}, completed=True
    )
    assert (request.first_text_ms is not None) == (visible_part is not None)
    assert request.first_action_ms is not None
