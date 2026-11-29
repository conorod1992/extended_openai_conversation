"""Resource, lifecycle, and privacy invariants for opt-in debug captures."""

import json
import time
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import debug
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
    _capture_provider_usage,
)
from custom_components.extended_openai_conversation_responses.debug_management_projection import (
    debug_run_summaries,
)
from custom_components.extended_openai_conversation_responses.request_diagnostics import (
    _effective_prompt_sections,
    record_tool_execution,
)
from homeassistant.core import Context


def _begin(manager, agent="assistant", **kwargs):
    return manager.begin(
        entry_id="connection",
        subentry_id=agent,
        user_input={"text": "hello"},
        incoming_conversation_id=None,
        **kwargs,
    )


def test_home_assistant_context_capture_uses_bounded_identity_fields():
    manager = debug.DebugManager()
    context = Context(id="context", user_id="user", parent_id="parent")
    trace = manager.begin(
        entry_id="connection",
        subentry_id="assistant",
        user_input={"text": "hello", "context": context},
        incoming_conversation_id=None,
    )
    manager.finish(trace, successful=True)
    assert not trace.is_capture_incomplete
    assert trace.user_input["context"] == {
        "id": "context",
        "parent_id": "parent",
        "user_id": "user",
    }


def test_shared_active_admission_clear_and_global_eviction(monkeypatch):
    monkeypatch.setattr(debug, "DEBUG_MAX_ACTIVE_RUNS", 2)
    monkeypatch.setattr(debug, "DEBUG_MAX_ACTIVE_PER_ASSISTANT", 1)
    monkeypatch.setattr(debug, "DEBUG_MAX_TOTAL_RETAINED_RUNS", 1)
    hass = SimpleNamespace(data={})
    first, second, third = (
        debug.get_debug_manager(hass, "connection", agent)
        for agent in ("first", "second", "third")
    )
    active = _begin(first)
    assert _begin(first) is None
    other = _begin(second)
    assert _begin(third) is None
    request = active.start_provider_request("responses", (), {"input": "private"})

    with debug._ACTIVE_DEBUG_TRACE.set(active):
        assert first.clear() == 0
        assert debug.current_debug_trace() is None
        request.add_event({"new": "must not record"})
        first.finish(active, successful=True, result="must not record")
        fresh = _begin(first)

    assert first.status()["count"] == 0
    assert request.response_events == [] and request.request == {}
    second.finish(other, successful=True)
    first.finish(fresh, successful=True)
    assert second.status()["count"] == 0
    resources = first.status()["resources"]
    assert resources["integration_retained_runs"] == 1
    assert resources["integration_active_runs"] == 0
    assert resources["integration_evictions"] == {"integration_count": 1}
    assert resources["integration_omissions"] == {
        "assistant_active_limit": 1,
        "integration_active_limit": 1,
        "active_runs_cleared": 1,
    }


def test_essential_metadata_survives_detail_exhaustion(monkeypatch):
    manager = debug.DebugManager()
    trace = _begin(manager)
    trace._budget.remaining = 0
    monkeypatch.setattr(debug, "_original_payload_metrics", lambda *a, **kw: 1 / 0)
    request = trace.start_provider_request(
        "responses",
        (),
        {
            "input": object(),
            "text": {"format": {"schema": "x" * 10000}},
            "model": "example",
            "parallel_tool_calls": False,
            "tools": [{"type": "function", "name": "lookup"}],
        },
    )
    request.add_event(
        {"type": "response.completed", "response": {"status": "completed"}}
    )
    manager.finish(trace, successful=True, result={"speech": "Done"})

    assert request.metrics["request_capture_truncated"]
    assert request.metrics["effective_settings"]["model"] == "example"
    assert request.metrics["effective_settings"]["parallel_tool_calls"] is False
    assert request.metrics["available_tools"] == ["lookup"]
    assert request.terminal_event["type"] == "response.completed"
    assert manager.get(trace.debug_id)["result"] == {"speech": "Done"}


@pytest.mark.parametrize("oversized", [False, True])
def test_continuity_scope_uses_its_own_capture_limit(oversized):
    manager = debug.DebugManager()
    trace = _begin(manager)
    trace._budget.remaining = 0
    scope = {"kind": "personal"}
    if oversized:
        scope["details"] = "x" * debug._MAX_CONTEXT_BYTES
    resolution = SimpleNamespace(
        conversation_id="resolved", key="continuity", resumed=True, history=[]
    )
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        debug.record_continuity_resolution(
            resolution, time.monotonic(), "device", scope, None, None, 30, None
        )
    manager.finish(trace, successful=True)

    recorded = manager.get(trace.debug_id)
    assert recorded["continuity"]["scope"]["kind"] == "personal"
    assert (recorded["continuity"]["scope"] == scope) is (not oversized)
    assert recorded["continuity"]["resolved_conversation_id"] == "resolved"
    assert recorded["capture_fields"]["continuity.scope"] == {
        "captured": True,
        "truncated": oversized,
        "redacted": False,
    }
    [summary] = debug_run_summaries(manager)
    assert recorded["capture_incomplete"] is summary["capture_incomplete"] is oversized
    assert recorded["successful"] is summary["successful"] is True


def test_capture_and_hash_share_credential_policy_and_keep_schema():
    manager = debug.DebugManager()
    trace = _begin(manager, credential="known-provider-key")
    first, second = (
        trace.start_provider_request(
            "responses",
            (),
            {
                "input": [
                    f"See https://user:{secret}@example.com/path?token={secret}&count=2",
                    "A known-provider-key in prose",
                    f"Authorization: Bearer {secret}",
                ],
                "extra_headers": {
                    "Cookie": secret,
                    "Ocp-Apim-Subscription-Key": secret,
                },
                "tools": [
                    {"parameters": {"properties": {"password": {"type": "string"}}}}
                ],
            },
        )
        for secret in ("first-private-42", "second-private-71")
    )
    assert first.metrics["request_sha256"] == second.metrics["request_sha256"]
    rendered = json.dumps(first.as_dict())
    assert "first-private" not in rendered and "known-provider-key" not in rendered
    assert "example.com/path?token=[redacted]&count=2" in rendered
    assert '"password": {"type": "string"}' in rendered
    assert "count" in rendered and first.metrics["request_capture_redacted"]


def test_embedding_capture_records_dimensions_without_vector_storage():
    manager = debug.DebugManager()
    trace = _begin(manager)
    request = trace.start_provider_request("embeddings", (), {"model": "an-embedding"})
    request.add_event(
        {"data": [{"embedding": [1.1] * 100_000, "index": 0}], "model": "an-embedding"},
        completed=True,
    )
    manager.finish(trace, successful=True)
    assert request.response_events[0]["data"] == [
        {
            "embedding": {"omitted": "embedding_vector", "dimensions": 100_000},
            "index": 0,
        }
    ]
    assert not request.is_capture_incomplete
    assert manager.status()["resources"]["omissions"]["embedding_vectors"] == 1
    assert manager.status()["resources"]["retained_bytes"] < 20_000


def test_capture_removes_signed_home_assistant_link_and_header_pairs():
    trace = _begin(debug.DebugManager())
    request = trace.start_provider_request(
        "responses",
        (),
        {
            "input": "Download /api/image/serve/image?authSig=private-signed-value",
            "extra_headers": [("Authorization", "private-explicit-header-value")],
        },
    )
    captured = request.request["kwargs"]
    assert captured["input"] == "<redacted credential>"
    assert captured["extra_headers"] == [["Authorization", "<redacted credential>"]]
    assert request.metrics["request_capture_redacted"] is True


async def test_omitted_attempts_preserve_settled_usage_and_explicit_zero(monkeypatch):
    monkeypatch.setattr(debug, "DEBUG_MAX_PROVIDER_REQUESTS", 1)
    replies = iter(
        (
            {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            {"input_tokens": 12, "output_tokens": 3},
            {"output_tokens": 4},
            None,
        )
    )

    async def create():
        return {"usage": next(replies)}

    endpoint = debug._DebugEndpointProxy(SimpleNamespace(create=create), "responses")
    manager = debug.DebugManager()
    trace = _begin(manager)
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        for _ in range(4):
            attempt = debug.DebugProviderAttempt(purpose="conversation")
            reply = await attempt.create(endpoint)
            measurements = RequestTokenMeasurements()
            _capture_provider_usage(measurements, reply["usage"])
            attempt.finish(measurements=measurements)
    manager.finish(trace, successful=True)

    [request] = trace.provider_requests
    assert request.usage_status == "reported" and request.usage["total_tokens"] == 0
    [summary] = debug_run_summaries(manager)
    assert summary["provider_request_count"] == summary["model_request_count"] == 4
    assert summary["provider_requests_omitted"] == 3
    assert summary["usage_status"] == "partial"
    assert summary["usage_requests_reported"] == 2
    assert (
        summary["usage_requests_partial"] == summary["usage_requests_unavailable"] == 1
    )
    assert (
        summary["input_tokens"],
        summary["output_tokens"],
        summary["total_tokens"],
    ) == (12, 7, 19)


def test_active_timeline_and_auxiliary_text_are_independent_of_reply():
    manager = debug.DebugManager()
    trace = _begin(manager)
    with debug._ACTIVE_DEBUG_TRACE.set(trace):
        debug.record_debug_phase("memory_retrieval")
        assert manager.status()["active_runs"][0]["phase"] == "memory_retrieval"
        auxiliary = trace.start_provider_request(
            "responses", (), {}, purpose="context_summary"
        )
        auxiliary.add_event({"type": "response.output_text.delta", "delta": "summary"})
        main = trace.start_provider_request("responses", (), {}, purpose="conversation")
        main.add_event(
            {"type": "response.output_text.delta", "delta": {"malformed": True}}
        )
        assert trace.summary()["first_text_ms"] is None
        assert trace.first_answer_ms is None
    manager.finish(trace, successful=False, error=ValueError())
    assert manager.status()["active_runs"] == []
    assert trace.timeline[-1]["phase"] == "completed"


@pytest.mark.parametrize("effect", ["completed", "partial", "uncertain", "rejected"])
def test_function_diagnostics_reuse_receipt_outcome(effect):
    trace = _begin(debug.DebugManager(), credential="private-key-for-tool")
    record_tool_execution(
        trace,
        {"spec": {"name": "call_home"}},
        SimpleNamespace(id="call_123", tool_args={"secret": "private-key-for-tool"}),
        time.monotonic(),
        True,
        None,
        execution=SimpleNamespace(outcome=effect, receipts=[object()]),
    )
    [item] = trace.memory["_payload_tool_calls"]
    assert item["call_id"] == "call_123"
    assert item["handler_returned"] is True
    assert item["effect_outcome"] == effect
    assert item["arguments_redacted"]
    assert "private-key-for-tool" not in str(item)


def test_effective_prompt_contributors_include_ha_and_other_system_text():
    sections, partial = _effective_prompt_sections(
        {
            "input": [
                {"role": "system", "content": "base\nmore"},
                {"role": "system", "content": "Conversation summary:\nold"},
                {"role": "developer", "content": "small"},
            ]
        },
        [{"key": "base", "characters": 3}],
        (4, 4),
    )
    assert not partial
    sizes = {item["key"]: item["characters"] for item in sections}
    assert sizes == {
        "base": 3,
        "ha_tool_instructions": 4,
        "conversation_summary": len("Conversation summary:\nold"),
        "other_system_messages": 5,
        "unattributed_system_text": 2,
    }
