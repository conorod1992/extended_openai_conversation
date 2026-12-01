"""Verify debug capture remains bounded and transparent during late provider activity."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.extended_openai_conversation_responses import debug
from custom_components.extended_openai_conversation_responses.usage import RequestUsage
from homeassistant.helpers.intent import IntentResponse
from tests.test_debug_recorder_contracts import _begin


def test_debug_provider_settings_use_effective_body_and_ignore_non_tool_rows():
    trace = _begin(debug.DebugManager())
    request = trace.start_provider_request(
        "responses",
        (),
        {
            "temperature": 0.1,
            "extra_body": {"temperature": 0.75},
            "tools": [None, {"type": "function", "name": "lookup"}, "unsupported"],
        },
    )
    assert request.metrics["effective_settings"]["temperature"] == 0.75
    assert request.metrics["available_tools"] == ["lookup"]


def test_debug_retains_only_safe_structured_provider_metadata():
    metadata = debug._debug_provider_metadata(
        {
            "code": "context_length_exceeded",
            "param": "temperature",
            "request_id": "req_fixture123",
        },
        (),
    )
    assert metadata == {
        "code": "context_length_exceeded",
        "parameter": "temperature",
        "request_id": "req_fixture123",
    }


def test_unreadable_provider_request_does_not_break_complete_trace(monkeypatch):
    trace = _begin(debug.DebugManager())
    broken = trace.start_provider_request("responses", (), {"model": "bad"})
    healthy = trace.start_provider_request("responses", (), {"model": "good"})
    original = debug.DebugProviderRequest.as_dict

    def as_dict(request):
        if request is broken:
            raise OSError("private capture detail")
        return original(request)

    monkeypatch.setattr(debug.DebugProviderRequest, "as_dict", as_dict)
    result = trace.as_dict()
    assert result["provider_requests"] == [
        {"diagnostics_error": "provider_capture_unreadable"},
        healthy.as_dict(),
    ]
    assert "private capture detail" not in str(result)


def test_no_intent_speech_does_not_create_spurious_first_answer_timing():
    trace = _begin(debug.DebugManager())
    response = IntentResponse(language="en")
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        debug.record_debug_answer(SimpleNamespace(response=response))
    assert trace.first_answer_ms is None


def test_validated_response_marks_consumed_once_and_ignores_usage_after_invalidation():
    manager = debug.DebugManager()
    trace = _begin(manager)
    attempt = debug.DebugProviderAttempt()
    attempt.request = trace.start_provider_request("responses", (), {})
    assert attempt.request.response_consumed_ms is None
    attempt.consumed()
    first = attempt.request.response_consumed_ms
    assert isinstance(first, int)
    attempt.consumed()
    assert attempt.request.response_consumed_ms == first
    manager.clear()
    attempt.request.set_accounted_usage(RequestUsage(input_tokens=42))
    assert attempt.request.usage == {}


async def test_cleared_capture_leaves_active_provider_stream_unchanged():
    manager = debug.DebugManager()
    trace = _begin(manager)
    event = {"type": "response.output_text.delta", "delta": "live reply"}

    async def stream():
        yield event

    endpoint = debug._DebugEndpointProxy(
        SimpleNamespace(create=AsyncMock(return_value=stream())), "responses"
    )
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        provider_stream = await endpoint.create(model="fixture")
        [request] = trace.provider_requests
        manager.clear()
        assert [item async for item in provider_stream] == [event]
        assert request.response_events == []
