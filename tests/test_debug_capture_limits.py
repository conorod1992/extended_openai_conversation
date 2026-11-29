"""Resource, lifecycle, and privacy invariants for opt-in debug captures."""

import json
from types import SimpleNamespace

from custom_components.extended_openai_conversation_responses import debug


def _begin(manager, agent="assistant", **kwargs):
    return manager.begin(
        entry_id="connection",
        subentry_id=agent,
        user_input={"text": "hello"},
        incoming_conversation_id=None,
        **kwargs,
    )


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
