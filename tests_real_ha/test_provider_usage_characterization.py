"""Usage policies through public HA processing, SDK SSE and native Stores."""

from copy import deepcopy
import json

import pytest

from custom_components.extended_openai_conversation_responses import (
    entity,
    request,
    usage,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
)
from custom_components.extended_openai_conversation_responses.debug import (
    get_debug_manager,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    usage_requests_page,
    usage_summary,
)
from tests.test_provider_usage_characterization import _provider_expected, _reported
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _install_wire,
    _response_object,
    _response_text_item,
    _responses_sse_text,
    _say,
)
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401


def _observe_measurements(monkeypatch):
    """Observe request-local context state without mixing accounting payloads."""
    captured = []
    original = entity.RequestTokenMeasurements

    def create(*args, **kwargs):
        measurement = original(*args, **kwargs)
        captured.append((measurement, measurement.context_estimate))
        return measurement

    monkeypatch.setattr(entity, "RequestTokenMeasurements", create)
    return captured


def _assert_context(measurement, original_estimate, kind):
    assert original_estimate > 0
    if kind in {"full", "input"}:
        assert measurement.context_estimate is None
        assert measurement.context_tokens == 120
    else:
        assert measurement.context_estimate == original_estimate
        assert measurement.context_tokens == original_estimate


def _body(mode, kind, limited, *, prior_full=False, failed=False):
    raw = _reported(kind)
    source = (
        _chat_sse_text("Usage characterization")
        if mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("Usage characterization")
    )
    events = [
        json.loads(part.removeprefix("data: "))
        for part in source.decode().split("\n\n")
        if part and part != "data: [DONE]"
    ]
    if mode == API_MODE_CHAT_COMPLETIONS:

        def usage_chunk(value):
            value = (
                None
                if value is None
                else {
                    key.replace("input_tokens", "prompt_tokens").replace(
                        "output_tokens", "completion_tokens"
                    ): item
                    for key, item in value.items()
                }
            )
            return {**events[0], "choices": [], "usage": value}

        events[0]["choices"][0]["finish_reason"] = "length" if limited else "stop"
        if prior_full:
            events.append(usage_chunk(_reported("full")))
        events.append(usage_chunk(raw))
    else:
        terminal = events[-1]
        terminal["response"]["usage"] = raw
        if limited:
            terminal["type"] = "response.incomplete"
            terminal["response"].update(
                status="incomplete", incomplete_details={"reason": "max_output_tokens"}
            )
        if failed:
            terminal["type"] = "response.failed"
            terminal["response"].update(
                status="failed",
                error={"code": "server_error", "message": "Provider failed"},
            )
        if prior_full:
            events.insert(
                -1,
                {
                    "type": "response.usage",
                    "usage": _reported("full"),
                    "sequence_number": 3,
                },
            )
            terminal["sequence_number"] = 4
    encoded = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return (
        encoded + ("data: [DONE]\n\n" if mode == API_MODE_CHAT_COMPLETIONS else "")
    ).encode()


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
async def test_partial_and_full_usage_survive_native_shutdown_and_reload(
    hass, monkeypatch, mode, streaming
):
    agent = await _agent(hass, mode)
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request,
            "request_model_capabilities",
            lambda *args, **kwargs: {
                **capabilities(*args, **kwargs),
                "streaming": False,
            },
        )

    def reply(kind):
        if streaming:
            return _body(mode, kind, limited=False)
        reported = _reported(kind)
        if mode == API_MODE_RESPONSES:
            return 200, {
                **_response_object(
                    "response-usage", [_response_text_item("Usage test")]
                ),
                "usage": reported,
            }
        return 200, {
            "id": "chatcmpl-usage",
            "object": "chat.completion",
            "created": 0,
            "model": "gpt-5.6",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": "Usage test"},
                }
            ],
            "usage": {
                key.replace("input_tokens", "prompt_tokens").replace(
                    "output_tokens", "completion_tokens"
                ): value
                for key, value in reported.items()
            },
        }

    wire = _install_wire(monkeypatch, agent, [reply("full"), reply("cached")])
    for _ in range(2):
        result = await _say(hass, agent)
        assert result.response.error_code is None
    assert [item["body"]["stream"] for item in wire.requests] == [streaming, streaming]
    await agent._usage.async_shutdown()

    manager = usage.UsageManager(
        *usage._durable_usage_stores(
            hass, agent.entry.entry_id, agent.subentry.subentry_id
        )
    )
    await manager.async_initialize()
    view = usage_summary(manager)
    reported = view["lifetime"]
    assert (
        reported["api_request_count"],
        reported["successful_request_count"],
        reported["conversation_count"],
        reported["input_tokens"],
        reported["output_tokens"],
        reported["total_tokens"],
        reported["cached_input_tokens"],
    ) == (2, 2, 2, 120, 30, 150, 20)
    assert view["latest"]["total_tokens"] == 0
    assert view["latest"]["cached_input_tokens"] == 20
    assert [
        (row["total_tokens"], row["cached_input_tokens"])
        for row in usage_requests_page(manager, None)["requests"]
    ] == [(0, 20), (150, 0)]
    assert sum(day["run_total_tokens"] for day in manager.daily.values()) == 150
    assert sum(day["run_request_count"] for day in manager.daily.values()) == 2
    assert manager.persistence_status()["survives_restart"]


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("limited", [False, True], ids=["completed", "length"])
@pytest.mark.parametrize(
    "kind",
    ["missing", "zero", "full", "input", "output", "total", "reasoning", "cached"],
)
async def test_public_stream_usage_matches_accounting_storage_and_diagnostics(
    hass, monkeypatch, mode, limited, kind
):
    agent = await _agent(hass, mode)
    manager = agent._usage
    debug = get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True)
    captured = []
    measurements = _observe_measurements(monkeypatch)
    original = manager.async_record_request

    async def record(**kwargs):
        captured.append(deepcopy(kwargs["usage"]))
        await original(**kwargs)

    monkeypatch.setattr(manager, "async_record_request", record)
    wire = _install_wire(monkeypatch, agent, [_body(mode, kind, limited)])
    result = await _say(hass, agent)
    assert result.response.error_code is None
    if limited:
        assert "I hit the response limit" in result.response.as_dict()["speech"]["plain"]["speech"]
        assert not result.continue_conversation
    assert len(wire.requests) == len(captured) == len(manager.requests) == 1
    expected = _provider_expected(kind)
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    ):
        assert getattr(manager.requests[0], key) == getattr(expected, key)
        assert getattr(manager.totals, key) == getattr(expected, key)
        assert debug.summaries()[0][key] == getattr(expected, key)
    assert manager.requests[0].successful == (not limited)
    assert captured[0] == expected
    assert len(measurements) == 1
    context, original_estimate = measurements[0]
    assert context.reported == expected
    _assert_context(context, original_estimate, kind)

    # Read the real HA Store snapshots, rather than just the live aggregate objects.
    aggregates = await manager._daily_storage.async_load()
    details = await manager._detail_storage.async_load()
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    ):
        assert aggregates["totals"][key] == getattr(expected, key)
        assert details["requests"][0][key] == getattr(expected, key)
    assert details["requests"][0]["details"] == expected.details
    assert "__extended_openai_local_context_estimate" not in json.dumps(details)
    assert "__extended_openai_partial_provider_usage" not in json.dumps(details)


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("kind", ["missing", "zero", "output"])
@pytest.mark.parametrize("limited", [False, True], ids=["completed", "length"])
async def test_later_empty_terminal_preserves_genuine_snapshot(
    hass, monkeypatch, mode, kind, limited
):
    agent = await _agent(hass, mode)
    _install_wire(monkeypatch, agent, [_body(mode, kind, limited, prior_full=True)])
    result = await _say(hass, agent)
    assert result.response.error_code is None
    if limited:
        assert "I hit the response limit" in result.response.as_dict()["speech"]["plain"]["speech"]
        assert not result.continue_conversation
    expected = _provider_expected("full" if kind in {"missing", "zero"} else kind)
    if kind == "output":
        # The partial report supplies its own total but omits the known input.
        expected.input_tokens = 120
    totals = await agent._usage._daily_storage.async_load()
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        assert totals["totals"][key] == getattr(expected, key)


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize(
    "kind",
    ["missing", "zero", "full", "input", "output", "total", "reasoning", "cached"],
)
async def test_failed_responses_persists_provider_counts_and_next_turn_recovers(
    hass, monkeypatch, kind
):
    agent = await _agent(hass, API_MODE_RESPONSES)
    manager = agent._usage
    captured = []
    measurements = _observe_measurements(monkeypatch)
    original = manager.async_record_request

    async def record(**kwargs):
        captured.append(deepcopy(kwargs["usage"]))
        await original(**kwargs)

    monkeypatch.setattr(manager, "async_record_request", record)
    _install_wire(
        monkeypatch,
        agent,
        [
            _body(API_MODE_RESPONSES, kind, False, failed=True),
            _body(API_MODE_RESPONSES, "missing", False),
        ],
    )
    failed = await _say(hass, agent)
    assert failed.response.error_code is not None
    assert captured[0] == _provider_expected(kind)
    assert len(measurements) == 1
    _assert_context(*measurements[0], kind)
    recovered = await _say(hass, agent)
    assert recovered.response.error_code is None
    expected = _provider_expected(kind)
    assert len(captured) == len(measurements) == 2
    assert captured[1] == _provider_expected("missing")
    assert measurements[0][0].reported == expected
    assert measurements[1][0].reported == _provider_expected("missing")
    _assert_context(*measurements[1], "missing")
    aggregates = await manager._daily_storage.async_load()
    details = await manager._detail_storage.async_load()
    assert aggregates["totals"]["failed_request_count"] == 1
    assert aggregates["totals"]["successful_request_count"] == 1
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    ):
        assert aggregates["totals"][key] == getattr(expected, key)
        assert details["requests"][0][key] == getattr(expected, key)
        assert details["requests"][1][key] == 0
    assert details["requests"][0]["details"] == expected.details
    assert details["requests"][1]["details"] == {}
    assert "__extended_openai_local_context_estimate" not in json.dumps(details)
    assert "__extended_openai_partial_provider_usage" not in json.dumps(details)
