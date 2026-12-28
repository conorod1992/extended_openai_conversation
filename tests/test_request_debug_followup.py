"""Regression coverage for private capture boundaries and settled diagnostics."""

import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import quote

from openai.types.responses.response_usage import InputTokensDetails, ResponseUsage
import pytest

from custom_components.extended_openai_conversation_responses import (
    debug,
    execution_outcomes,
    model_tool_results,
)
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
    _capture_provider_usage,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.debug_inspection import (
    export_chunks,
)
from custom_components.extended_openai_conversation_responses.debug_management_projection import (
    debug_trace_page,
)
from custom_components.extended_openai_conversation_responses.secret_redaction import (
    DEBUG_REDACTED_CREDENTIAL,
    redact_debug_text,
)


def _begin(manager, **kwargs):
    return manager.begin(
        entry_id="connection",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
        **kwargs,
    )


def test_schema_exemptions_are_limited_to_provider_schema_paths(monkeypatch):
    monkeypatch.setattr(debug, "_MAX_SETTINGS_BYTES", 100_000)
    trace = _begin(debug.DebugManager())
    schema = {
        "properties": {
            "password": {"type": "string", "default": "opaque-default"},
            "authorization": False,
            "api_key": "opaque-malformed",
            "container": {
                "items": {"properties": {"password": {"type": "number"}}},
                "examples": [{"properties": {"password": "opaque-example"}}],
            },
        },
        "dependentRequired": {"password": ["authorization"]},
    }
    payload = {
        key: {"password": "opaque-data"}
        for key in (
            "properties",
            "patternProperties",
            "definitions",
            "$defs",
            "dependentRequired",
        )
    }
    tools = [{"function": {"parameters": schema}}]
    kwargs = {
        "tools": tools,
        "input": [payload, {"tools": tools}],
        "text": {
            "format": {"schema": {"dependentRequired": {"password": ["authorization"]}}}
        },
    }
    request = trace.start_provider_request("responses", (), kwargs)
    request.add_event({"payload": payload})
    assert (
        request.response_events[0]["payload"]["properties"]["password"]
        == DEBUG_REDACTED_CREDENTIAL
    )
    safe = request.request["kwargs"]
    assert (
        safe["input"][1]["tools"][0]["function"]["parameters"]["properties"]["password"]
        == DEBUG_REDACTED_CREDENTIAL
    )
    names = safe["tools"][0]["function"]["parameters"]["properties"]
    assert names["authorization"] is False
    assert names["api_key"] == DEBUG_REDACTED_CREDENTIAL
    assert names["password"] == {"type": "string", "default": DEBUG_REDACTED_CREDENTIAL}
    assert names["container"]["items"]["properties"]["password"] == {"type": "number"}
    assert "opaque-" not in json.dumps(request.as_dict())
    assert request.metrics["effective_settings"]["text"]["format"]["schema"][
        "dependentRequired"
    ] == {"password": ["authorization"]}
    monkeypatch.setattr(debug, "DEBUG_MAX_REQUEST_BYTES", 600)
    truncated = trace.start_provider_request("responses", (), kwargs)
    assert truncated.metrics["request_capture_truncated"]
    assert truncated.metrics["request_sha256"] == request.metrics["request_sha256"]
    assert truncated.metrics["tools_sha256"] == request.metrics["tools_sha256"]


@pytest.mark.parametrize(
    "text",
    [
        "Some basic information about the assistant",
        "Basic configuration and troubleshooting",
        "Basic understanding is useful before starting.",
    ],
)
def test_basic_in_prose_is_not_an_authentication_scheme(text):
    assert redact_debug_text(text, ()) == text


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Basic opaque-nonstandard-value",
        "Authorization: Bearer tiny",
        "Bearer actual-opaque-value",
        "Basic " + base64.b64encode(b"alice:actual-password").decode().rstrip("="),
        "Basic " + base64.b64encode(b"alice:" + b"c" * 2000).decode(),
    ],
)
def test_basic_and_bearer_credentials_remain_redacted(value):
    assert redact_debug_text(value, ()) == DEBUG_REDACTED_CREDENTIAL


@pytest.mark.asyncio
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("header", [False, True])
async def test_long_credential_echo_stops_only_private_event_capture(header, split):
    prefix = "example-" * 16
    suffix = "private-tail-after-prefix"
    value = prefix + suffix
    options = (
        {
            "header_secrets": debug._header_secrets(
                {debug.CONF_CUSTOM_HTTP_HEADERS: {"headers": {"X-Private": value}}}
            )
        }
        if header
        else {"credential": value}
    )
    manager = debug.DebugManager()
    trace = _begin(manager, **options)
    fragments = [prefix[:70], prefix[70:]] if split else [prefix]
    events = [
        {"type": "response.output_text.delta", "delta": part}
        for part in ["safe", *fragments, suffix]
    ]
    events.append({"type": "response.completed", "response": {"status": "completed"}})
    delivered = await _stream(events, trace, "responses")
    assert delivered[-2]["delta"] == suffix
    manager.finish(trace, successful=True)
    (request,) = trace.provider_requests
    assert request.response_events[0]["delta"] == "safe"
    assert suffix not in json.dumps(request.response_events)
    assert request.response_events_redacted and request.response_events_truncated
    assert request.response_events_omitted == 2
    assert request.terminal_event["status"] == "completed"


async def _stream(events, trace, surface):
    async def wire():
        for event in events:
            yield event

    async def create():
        return wire()

    endpoint = debug._DebugEndpointProxy(SimpleNamespace(create=create), surface)
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        return [item async for item in await endpoint.create()]


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["responses", "chat.completions"])
@pytest.mark.parametrize("escaped", [False, True])
async def test_interleaved_fragments_are_removed_only_from_private_capture(
    surface, escaped
):
    manager = debug.DebugManager()
    secret = "my_private!connection+credential"
    trace = _begin(manager, credential=secret)
    value = quote(secret, safe="") if escaped else secret
    fragments = [value[:8], value[8:21], value[21:]]
    if surface == "responses":

        def event(lane, chunk):
            return {
                "type": "response.output_text.delta",
                "output_index": lane,
                "delta": chunk,
            }

        def contents(e):
            return e["delta"]
    else:

        def event(lane, chunk):
            return {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {"index": lane, "function": {"arguments": chunk}},
                            ]
                        },
                    }
                ]
            }

        def contents(e):
            return e["choices"][0]["delta"]["tool_calls"][0]["function"]["arguments"]

    originals = [
        event(0, fragments[0]),
        event(1, "basic information"),
        event(0, fragments[1]),
        event(0, fragments[2]),
    ]
    off = await _stream(originals, None, surface)
    on = await _stream(originals, trace, surface)
    assert all(
        left is right is original
        for left, right, original in zip(off, on, originals, strict=True)
    )
    assert "".join(contents(e) for index, e in enumerate(on) if index != 1) == value
    manager.finish(trace, successful=True)
    (request,) = trace.provider_requests
    kept = [contents(e) for e in request.response_events]
    assert kept[1] == "basic information"
    assert all(kept[i] != chunk for i, chunk in zip((0, 2, 3), fragments, strict=True))
    assert request.response_events_redacted and request._stream_redaction is None
    encoded = [
        json.dumps(e, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for e in request.response_events
    ]
    assert request._event_characters == sum(map(len, encoded))
    assert request._event_bytes == sum(len(e.encode()) for e in encoded)


@pytest.mark.asyncio
@pytest.mark.parametrize("secret", ["output", "type"])
async def test_fragment_redaction_survives_sanitized_response_event_type(secret):
    trace = _begin(debug.DebugManager(), credential=secret)
    originals = [
        {"type": "response.output_text.delta", "delta": text}
        for text in (secret[:2], secret[2:])
    ]
    assert await _stream(originals, trace, "responses") == originals
    (request,) = trace.provider_requests
    assert request.response_events[0].get("type") != originals[0]["type"]
    assert all(event["delta"] == "*" for event in request.response_events)
    assert request.response_events_redacted


@pytest.mark.asyncio
async def test_fragment_tracking_pressure_and_faults_fail_closed(monkeypatch):
    manager = debug.DebugManager()
    secret = "long-secret-prefix-and-suffix"
    trace = _begin(manager, credential=secret)
    monkeypatch.setattr(debug.StreamCredentialRedactor.__module__ + "._MAX_LANES", 1)
    monkeypatch.setattr(debug.StreamCredentialRedactor.__module__ + "._MAX_SPANS", 2)
    cut = ["long-", "secret-", "prefix-and-suffix"]
    events = [
        {"type": "response.output_text.delta", "output_index": lane, "delta": text}
        for lane, text in (
            (0, cut[0]),
            (1, cut[0]),
            (0, cut[1]),
            (1, cut[1]),
            (0, cut[2]),
            (1, cut[2]),
        )
    ]
    assert await _stream(events, trace, "responses") == events
    (first,) = trace.provider_requests
    assert first.response_events_redacted and not first.response_events_truncated
    for lane in (0, 1):
        assert secret not in "".join(
            e["delta"] for e in first.response_events if e["output_index"] == lane
        )

    def broken(*args):
        raise RuntimeError("recorder fault")

    monkeypatch.setattr(debug.StreamCredentialRedactor, "redact", broken)
    assert await _stream(events, trace, "responses") == events
    failed = trace.provider_requests[-1]
    assert not failed.response_events and failed.response_events_omitted == len(events)
    assert failed.capture_incomplete


@pytest.mark.asyncio
async def test_omitted_model_rounds_contribute_to_cache_without_guessing_zero(
    monkeypatch,
):
    manager = debug.DebugManager()
    trace = _begin(manager)
    monkeypatch.setattr(debug, "DEBUG_MAX_PROVIDER_REQUESTS", 2)
    retained_missing = trace.start_provider_request("responses", (), {})
    retained_missing.add_event(
        {"usage": {"input_tokens": 100, "output_tokens": 1}}, completed=True
    )
    assert (
        retained_missing.as_dict()["metrics"]["cache_usage"][
            "provider_reported_cached_input_tokens"
        ]
        is None
    )
    assert trace.summary()["model_cache_status"] == "unavailable"
    retained_zero = trace.start_provider_request("chat.completions", (), {})
    retained_zero.add_event(
        {"usage": {"prompt_tokens": 50, "prompt_tokens_details": {"cached_tokens": 0}}},
        completed=True,
    )
    assert (
        retained_zero.as_dict()["metrics"]["cache_usage"][
            "provider_reported_cache_ratio"
        ]
        == 0
    )
    assert trace.summary()["model_cache_status"] == "partial"

    async def reply(**kwargs):
        return {
            "usage": {
                "input_tokens": 150,
                "input_tokens_details": {"cached_tokens": 120},
            }
        }

    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        for surface, owned in (
            ("responses", True),
            ("chat.completions", False),
            ("embeddings", False),
        ):
            endpoint = debug._DebugEndpointProxy(SimpleNamespace(create=reply), surface)
            if owned:
                attempt = debug.DebugProviderAttempt()
                data = await attempt.create(endpoint)
                measurements = RequestTokenMeasurements()
                _capture_provider_usage(measurements, data["usage"])
                attempt.finish(measurements=measurements)
                attempt.finish(measurements=measurements)
            else:
                await endpoint.create()
    manager.finish(trace, successful=True)
    summary = trace.summary()
    assert summary["model_request_count"] == 4
    assert summary["model_cache_comparable_requests"] == 3
    assert summary["provider_reported_model_cached_input_tokens"] == 240
    assert summary["provider_reported_model_cache_ratio"] == pytest.approx(
        240 / 350, abs=0.00005
    )
    projected = debug_trace_page(manager, trace.debug_id)["payload_latency_diagnostics"]
    assert projected["model_cache_status"] == "partial"


@pytest.mark.parametrize("fields", [{}, {"cached_tokens": 0}])
def test_cache_presence_respects_sdk_supplied_fields(fields):
    trace = _begin(debug.DebugManager())
    request = trace.start_provider_request("responses", (), {})
    usage = ResponseUsage.model_construct(
        input_tokens=8,
        input_tokens_details=InputTokensDetails.model_construct(**fields),
    )
    request.add_event({"usage": usage}, completed=True)
    assert request.usage_cache_reported is bool(fields)
    assert trace.summary()["provider_reported_model_cache_ratio"] == (
        0 if fields else None
    )


@pytest.mark.parametrize("terminal_text", [False, True])
def test_first_text_scan_exhaustion_never_selects_a_later_exact_sample(
    monkeypatch, terminal_text
):
    manager = debug.DebugManager()
    trace = _begin(manager)
    monkeypatch.setattr(debug, "_MAX_EVENT_SIGNAL_SCANS", 2)
    provider = trace.start_provider_request("responses", (), {})
    for _ in range(2):
        provider.add_event({"type": "response.created"})
    assert provider.first_text_status == "unavailable"
    provider.add_event({"type": "response.output_text.delta", "delta": "first"})
    provider.add_event(
        {
            "type": "response.completed",
            "response": {
                "output": [
                    {
                        "type": "message",
                        "content": [{"type": "output_text", "text": "first"}],
                    },
                ]
                if terminal_text
                else []
            },
        }
    )
    expected = "terminal_estimate" if terminal_text else "scan_limited"
    assert provider._event_signal_scans == 2
    assert provider.first_text_status == expected
    assert (provider.first_text_estimate_ms is not None) is terminal_text
    later = trace.start_provider_request("chat.completions", (), {})
    later.add_event({"choices": [{"delta": {"content": "later"}}]})
    assert later.first_text_status == "observed"
    assert trace.summary()["first_text_status"] == expected
    assert trace.summary()["first_text_ms"] is None


@pytest.mark.parametrize("surface", ["responses", "chat.completions"])
@pytest.mark.parametrize(
    ("early_action", "skipped", "terminal_action", "status", "observed", "estimate"),
    [
        (False, False, False, "unavailable", None, None),
        (False, True, False, "scan_limited", None, None),
        (False, True, True, "terminal_estimate", None, 250),
        (False, False, True, "observed", 250, None),
        (True, True, True, "observed", 0, None),
    ],
)
def test_first_action_status_survives_projection_and_export(
    monkeypatch,
    surface,
    early_action,
    skipped,
    terminal_action,
    status,
    observed,
    estimate,
):
    manager = debug.DebugManager()
    trace = _begin(manager)
    provider = trace.start_provider_request(surface, (), {})
    monkeypatch.setattr(debug, "_MAX_EVENT_SIGNAL_SCANS", 1)
    provider._started_monotonic = 10.0
    clock = [10.0]
    monkeypatch.setattr(debug.time, "monotonic", lambda: clock[0])

    calls = [{"index": 0, "function": {"name": "lookup"}}]
    if surface == "responses":
        initial = (
            {"type": "response.web_search_call.in_progress"}
            if early_action
            else {"type": "response.output_text.delta", "delta": "hello"}
        )
        action = {"type": "response.function_call_arguments.delta", "delta": "{}"}
        terminal = {
            "type": "response.completed",
            "response": {
                "output": [{"type": "function_call"}] if terminal_action else []
            },
        }
    else:
        # A truthy scalar in malformed Chat metadata is not an action signal.
        initial = {
            "choices": [
                {
                    "delta": {
                        "content": "hello",
                        "tool_calls": calls if early_action else "broken",
                    }
                }
            ]
        }
        action = {"choices": [{"delta": {"tool_calls": calls}}]}
        terminal = {
            "choices": [
                {"message": {"tool_calls": calls if terminal_action else [None]}}
            ]
        }

    provider.add_event(initial)
    assert provider.first_action_status == (
        "observed" if early_action else "unavailable"
    )
    if skipped:
        clock[0] = 10.125
        provider.add_event(action)
        assert provider.first_action_status == (
            "observed" if early_action else "scan_limited"
        )
    clock[0] = 10.25
    provider.add_event(terminal, completed=surface == "chat.completions")
    assert provider._event_signal_scans == 1
    if not early_action:
        assert provider.first_text_status == "observed"
        assert provider.first_text_ms == 0
    manager.finish(trace, successful=True)

    projected = debug_trace_page(manager, trace.debug_id, providers_only=True)
    exported = json.loads(b"".join(export_chunks(trace)))
    for data in (projected["provider_requests"][0], exported["provider_requests"][0]):
        assert data["first_action_status"] == status
        assert data["first_action_ms"] == observed
        assert data["first_action_estimate_ms"] == estimate


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_result_processing_failure_preserves_handler_and_receipt_outcomes(
    monkeypatch, cancel
):
    manager = debug.DebugManager()
    trace = _begin(manager)
    effects = []
    error = ValueError("bad projection")
    preparing = asyncio.Event()

    async def handler(*args):
        receipt = execution_outcomes.execution_started(
            kind="native", prepared={"service": "test"}
        )
        effects.append("completed")
        execution_outcomes.execution_completed(receipt)
        return {"result": "handler returned"}

    async def project(result):
        assert result == {"result": "handler returned"}
        if cancel:
            preparing.set()
            await asyncio.Future()
        raise error

    monkeypatch.setattr(model_tool_results, "project_tool_result_with_size", project)
    entity = SimpleNamespace(_async_dispatch_function_tool=handler)
    tool = {"spec": {"name": "probe"}, "function": {"type": "native"}}
    call = SimpleNamespace(id="call_1", tool_name="probe", tool_args={})
    for capture in (None, trace):
        preparing.clear()
        with debug._ACTIVE_DEBUG_TRACE.set(capture):
            task = asyncio.create_task(
                ExtendedOpenAIAgentEntity._execute_function_tool(
                    entity, tool, call, None, []
                )
            )
        if cancel:
            await asyncio.wait_for(preparing.wait(), 1)
            task.cancel("cancelled")
            with pytest.raises(asyncio.CancelledError, match="cancelled"):
                await task
            assert task.cancelled()
        else:
            with pytest.raises(ValueError) as raised:
                await task
            assert raised.value is error
    assert effects == ["completed", "completed"]
    (call,) = trace.run_dict()["payload_latency_diagnostics"]["function_tool_calls"]
    assert call["handler_returned"] and not call["successful"]
    assert call["effect_outcome"] == "completed" and call["effect_receipt_count"] == 1
    assert call["reason"] == (
        "result_preparation_cancelled" if cancel else "result_preparation_failed"
    )
