"""Request-level invariants when opt-in debugging is unavailable or fails."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from openai import AuthenticationError
import pytest

from custom_components.extended_openai_conversation_responses import debug
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
    async_recover_trailing_usage,
    normalized_responses_stream,
)
from custom_components.extended_openai_conversation_responses.usage import RequestUsage


def _agent(agent_id="agent", *, enabled=False, hass=None):
    agent = SimpleNamespace(
        hass=hass or SimpleNamespace(data={}),
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id=agent_id),
    )
    manager = debug.get_debug_manager(agent.hass, "entry", agent_id)
    manager.configure(enabled=enabled)
    return agent, manager


class _Stream:
    def __init__(self, events, calls, *, error=None):
        self.events = iter(events)
        self.calls = calls
        self.error = error

    def __aiter__(self):
        self.calls.append("iterate")
        return self._iterate()

    async def _iterate(self):
        try:
            for event in self.events:
                self.calls.append(event.type)
                yield event
            if self.error is not None:
                raise self.error
        finally:
            self.calls.append("iterator_closed")

    async def close(self):
        self.calls.append("stream_closed")

    async def __aenter__(self):
        self.calls.append("enter")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.calls.append("exit")
        return exc is self.error


class _Endpoint:
    def __init__(self, result, calls, *, error=None):
        self.result = result
        self.calls = calls
        self.error = error

    async def create(self, **kwargs):
        self.calls.append(("create", kwargs))
        if self.error is not None:
            raise self.error
        return self.result


@pytest.mark.parametrize(
    "fault",
    [
        "begin",
        "user_input",
        "request",
        "metrics",
        "event",
        "event_cancel",
        "result",
        "finish",
    ],
)
async def test_capture_faults_leave_provider_parser_and_usage_unchanged(
    monkeypatch, fault
):
    user_input = {"text": "test"}
    output = {"speech": "answer"}
    usage = {"input_tokens": 10, "output_tokens": 2}

    def failing(*args, **kwargs):
        if fault == "event_cancel":
            raise asyncio.CancelledError("injected recorder cancellation")
        raise RuntimeError("injected recorder fault")

    async def process(enabled):
        agent, manager = _agent(enabled=enabled)
        calls = []
        history = []
        measurements = RequestTokenMeasurements()
        events = [
            SimpleNamespace(type="response.output_text.delta", delta="answer"),
            SimpleNamespace(
                type="response.completed", response=SimpleNamespace(usage=usage)
            ),
        ]
        endpoint = debug._DebugEndpointProxy(
            _Endpoint(_Stream(events, calls), calls), "responses"
        )
        with debug.request_debug_trace(agent, user_input, "conversation") as trace:
            attempt = debug.DebugProviderAttempt(purpose="conversation")
            stream = await attempt.create(endpoint, input="test", stream=True)
            try:
                chat_log = SimpleNamespace(async_trace=Mock())
                async for event in normalized_responses_stream(
                    chat_log, stream, measurements
                ):
                    history.append(event.type)
            finally:
                await stream.close()
            attempt.finish(usage=measurements.reported)
            if trace is not None:
                trace.result = output
        assert debug.current_debug_trace() is None
        return (calls, history, measurements.reported, output), trace, manager

    baseline, _, _ = await process(False)
    if fault in {"user_input", "result"}:
        original = debug._jsonable
        bad_value = user_input if fault == "user_input" else output

        def jsonable(value, **kwargs):
            if value is bad_value:
                failing()
            return original(value, **kwargs)

        monkeypatch.setattr(debug, "_jsonable", jsonable)
    else:
        target, attribute = {
            "begin": (debug.DebugManager, "begin"),
            "request": (debug.DebugTrace, "start_provider_request"),
            "metrics": (debug, "record_provider_metrics"),
            "event": (debug.DebugProviderRequest, "_retain_event"),
            "event_cancel": (debug.DebugProviderRequest, "_retain_event"),
            "finish": (debug.DebugManager, "finish"),
        }[fault]
        monkeypatch.setattr(target, attribute, failing)

    observed, trace, manager = await process(True)

    assert observed == baseline
    assert observed[2] == RequestUsage(10, 2, 12)
    if fault == "begin":
        assert trace is None
        assert manager.summaries() == []
    else:
        assert trace.is_capture_incomplete
        if fault != "finish":
            assert manager.get(trace.debug_id)["capture_incomplete"] is True
            assert manager.summaries()[0]["successful"] is True


@pytest.mark.parametrize("enabled", [False, True])
async def test_recorder_failure_preserves_provider_error_identity_and_auth_snapshot(
    monkeypatch, enabled
):
    agent, manager = _agent(enabled=enabled)
    snapshot = ("provider", "credential revision")
    provider_error = AuthenticationError(
        "invalid credentials",
        response=httpx.Response(
            401, request=httpx.Request("GET", "https://example.test")
        ),
        body=None,
    )
    calls = []
    endpoint = debug._DebugEndpointProxy(
        _Endpoint(None, calls, error=provider_error), "responses", snapshot
    )

    def failed_error_metadata(_error):
        raise ValueError("recorder error metadata failed")

    monkeypatch.setattr(debug, "provider_error_metadata", failed_error_metadata)
    with (
        pytest.raises(AuthenticationError) as caught,
        debug.request_debug_trace(agent, {}, None),
    ):
        await endpoint.create(input="probe")

    assert caught.value is provider_error
    assert provider_error._eoai_authentication_snapshot == snapshot
    assert calls == [("create", {"input": "probe"})]
    assert debug.current_debug_trace() is None
    if enabled:
        summary = manager.summaries()[0]
        assert summary["error_type"] == "AuthenticationError"
        assert summary["capture_incomplete"] is True


@pytest.mark.parametrize("enabled", [False, True])
async def test_cancellation_and_stream_context_remain_owned_by_delegate(
    monkeypatch, enabled
):
    agent, manager = _agent(enabled=enabled)
    calls = []
    started = asyncio.Event()
    blocked = asyncio.Event()

    class BlockingStream(_Stream):
        async def _iterate(self):
            try:
                started.set()
                await blocked.wait()
                yield None
            finally:
                self.calls.append("iterator_closed")

    stream = BlockingStream([], calls)
    endpoint = debug._DebugEndpointProxy(_Endpoint(stream, calls), "responses")

    async def run():
        with debug.request_debug_trace(agent, {}, None):
            result = await endpoint.create(stream=True)
            assert calls == [("create", {"stream": True})]
            async with result as raw:
                await anext(aiter(raw))

    def fail_finish(*args, **kwargs):
        raise RuntimeError("recorder finish failed")

    monkeypatch.setattr(debug.DebugProviderRequest, "finish", fail_finish)
    task = asyncio.create_task(run())
    await started.wait()
    task.cancel("caller cancelled")
    with pytest.raises(asyncio.CancelledError, match="caller cancelled"):
        await task
    assert calls == [
        ("create", {"stream": True}),
        "enter",
        "iterate",
        "iterator_closed",
        "exit",
    ]
    if enabled:
        assert manager.summaries()[0]["error_type"] == "CancelledError"
        assert manager.summaries()[0]["capture_incomplete"] is True


async def test_nested_initialization_failure_does_not_touch_parent_attempt(monkeypatch):
    agent, _ = _agent(enabled=True)
    child, child_manager = _agent("child", enabled=True, hass=agent.hass)
    child_endpoint = debug._DebugEndpointProxy(_Endpoint({}, []), "responses")

    def fail_begin(*args, **kwargs):
        raise ValueError("child initialization failed")

    class ParentEndpoint:
        async def create(self, **kwargs):
            with debug.request_debug_trace(child, {}, None) as child_trace:
                assert child_trace is None
                return await child_endpoint.create(input="child request")

    parent_endpoint = debug._DebugEndpointProxy(ParentEndpoint(), "responses")
    with debug.request_debug_trace(agent, {}, None) as trace:
        monkeypatch.setattr(child_manager, "begin", fail_begin)
        attempt = debug.DebugProviderAttempt(purpose="conversation")
        await attempt.create(parent_endpoint, input="parent request")
        assert debug.current_debug_trace() is trace
        assert trace.provider_requests == [attempt.request]
        assert attempt.request.request["kwargs"]["input"] == "parent request"
        attempt.finish()


async def test_provider_close_failure_cannot_replace_the_consumer_outcome():
    agent, _ = _agent(enabled=True)
    close_error = RuntimeError("provider close failed")

    class FailingCloseStream(_Stream):
        async def close(self):
            raise close_error

    endpoint = debug._DebugEndpointProxy(
        _Endpoint(FailingCloseStream([], []), []), "responses"
    )
    with debug.request_debug_trace(agent, {}, None):
        attempt = debug.DebugProviderAttempt(purpose="conversation")
        stream = await attempt.create(endpoint, stream=True)
        attempt.finish(ValueError("malformed output"), usage=RequestUsage(10, 2, 12))
        with pytest.raises(RuntimeError) as caught:
            await stream.close()
        assert caught.value is close_error
        assert attempt.request.error_type == "ValueError"
        assert attempt.request.usage["total_tokens"] == 12


async def test_trailing_capture_happens_after_accounting_and_cannot_replace_settled_usage(
    monkeypatch,
):
    agent, _ = _agent(enabled=True)
    calls = []
    events = [
        SimpleNamespace(
            type="response.first", usage={"input_tokens": 10, "output_tokens": 2}
        ),
        SimpleNamespace(
            type="response.details",
            usage={"input_tokens_details": {"cached_tokens": 2}},
        ),
        SimpleNamespace(
            type="response.completed",
            response=SimpleNamespace(
                usage=SimpleNamespace(
                    model_fields_set={"output_tokens", "input_tokens_details"},
                    input_tokens=500,
                    output_tokens=3,
                    input_tokens_details={"cached_tokens": 0},
                )
            ),
        ),
    ]
    stream = _Stream(events, calls)
    endpoint = debug._DebugEndpointProxy(_Endpoint(stream, calls), "responses")
    original = debug.DebugProviderRequest.add_event

    def observe(request, event, **kwargs):
        assert "iterator_closed" in calls
        return original(request, event, **kwargs)

    monkeypatch.setattr(debug.DebugProviderRequest, "add_event", observe)
    with debug.request_debug_trace(agent, {}, None) as trace:
        attempt = debug.DebugProviderAttempt(purpose="conversation")
        wrapped = await attempt.create(endpoint, stream=True)
        measurement = RequestTokenMeasurements()
        await async_recover_trailing_usage(wrapped, measurement)
        expected = RequestUsage(10, 3, 13)
        assert measurement.reported == expected
        request = trace.provider_requests[0]
        assert request.capture_incomplete
        assert [event["type"] for event in request.response_events] == [events[-1].type]
        attempt.finish(ValueError("output failed"), usage=measurement.reported)
        assert request.usage == debug._debug_usage(expected)
        original(
            request, SimpleNamespace(usage={"input_tokens": 99, "output_tokens": 1})
        )
        assert request.usage == debug._debug_usage(expected)
