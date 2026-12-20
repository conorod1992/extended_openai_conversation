"""Exercise the synthetic bench through the admin Management boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from openai import AsyncOpenAI
import pytest

from custom_components.extended_openai_conversation_responses import (
    debug,
    management_ui,
    model_bench,
    provider_credentials,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_management_ui import _entry_pair, _hass, _message


@pytest.fixture
def bench(monkeypatch):
    entry, agent = _entry_pair()
    agent.data["prompt"] = "PRIVATE HOME"
    hass = _hass(entry)
    client = entry.runtime_data = SimpleNamespace(base_url="https://api.openai.com/v1/")
    call = SimpleNamespace(
        type="function_call",
        status="completed",
        name="turn_off",
        arguments='{"entity_id":"switch.test"}',
    )
    response = SimpleNamespace(status="completed", output=[call], usage=None)
    create = AsyncMock(return_value=response)
    client.with_options = Mock(
        return_value=SimpleNamespace(responses=SimpleNamespace(create=create))
    )
    usage = SimpleNamespace(async_record_request=AsyncMock())
    monkeypatch.setattr(model_bench, "async_get_usage", AsyncMock(return_value=usage))

    async def command(action="bench_trial", admin=True, **extra):
        return await management_ui.async_management_command(
            hass, "user", admin, _message("diagnostics", action, **extra)
        )

    return SimpleNamespace(
        command=command,
        hass=hass,
        entry=entry,
        client=client,
        create=create,
        response=response,
        call=call,
        usage=usage,
    )


async def test_bench_synthetic_request(bench):
    models = (await bench.command("bench_models"))["models"]
    assert {"gpt-6-luna", "gpt-6.2-sol"} <= set(models)
    bench.create.assert_not_awaited()
    result = await bench.command(name="gpt-6-luna")
    assert result["passed"] and result["ms"] >= 0
    bench.client.with_options.assert_called_once_with(max_retries=0)
    kwargs = bench.create.await_args.kwargs
    assert "PRIVATE HOME" not in str(kwargs)
    assert kwargs["store"] is kwargs["stream"] is False
    assert kwargs["model"] == "gpt-6-luna"
    assert kwargs["service_tier"] == "default"
    assert [tool["name"] for tool in kwargs["tools"]] == ["turn_off"]
    assert "switch.test" in kwargs["input"]
    bench.hass.services.async_call.assert_not_awaited()
    bench.usage.async_record_request.assert_awaited_once()


@pytest.mark.parametrize(
    "fault",
    [
        "target",
        "name",
        "extra",
        "duplicate",
        "invalid",
        "missing",
        "multiple",
        "unfinished",
    ],
)
async def test_bench_rejects_bad_actions(bench, fault):
    if fault == "target":
        bench.call.arguments = '{"entity_id":"switch.real"}'
    elif fault == "name":
        bench.call.name = "turn_on"
    elif fault == "extra":
        bench.call.arguments = '{"entity_id":"switch.test","extra":true}'
    elif fault == "duplicate":
        bench.call.arguments = '{"entity_id":"switch.real","entity_id":"switch.test"}'
    elif fault == "invalid":
        bench.call.arguments = "{"
    elif fault == "unfinished":
        bench.call.status = "in_progress"
    else:
        bench.response.output = [] if fault == "missing" else [bench.call, bench.call]
    assert not (await bench.command(name="gpt-6-luna"))["passed"]
    bench.hass.services.async_call.assert_not_awaited()


async def test_bench_guards(bench):
    with pytest.raises(HomeAssistantError):
        await bench.command("bench_models", admin=False)
    with pytest.raises(HomeAssistantError):
        await bench.command(admin=False, name="gpt-6-luna")
    with pytest.raises(HomeAssistantError):
        await bench.command(name="unknown-model")
    bench.entry.data["base_url"] = "https://example.invalid/v1"
    with pytest.raises(HomeAssistantError):
        await bench.command(name="gpt-6-luna")
    bench.create.assert_not_awaited()


async def test_bench_timeout_does_not_retry(bench):
    bench.create.side_effect = TimeoutError
    with pytest.raises(HomeAssistantError, match=r"Could not connect|timed out"):
        await bench.command(name="gpt-6-luna")
    bench.create.assert_awaited_once()
    assert not bench.usage.async_record_request.await_args.kwargs["successful"]


@pytest.mark.parametrize(
    ("model", "requested", "reported", "actual"),
    [
        ("gpt-6-luna", "default", "default", "default"),
        ("gpt-6-luna", "fast", "priority", "fast"),
        ("gpt-6-luna", "fast", "default", "default"),
        ("gpt-6-luna", "auto", "fast", "fast"),
        ("gpt-6.2-sol", "ultrafast", "ultrafast", "ultrafast"),
        ("gpt-6.2-sol", "ultrafast", None, None),
        ("gpt-6.2-sol", "fast", "unknown", None),
    ],
)
async def test_bench_real_sdk_wire(bench, model, requested, reported, actual):
    sent = []

    def provider(request):
        assert request.url.path == "/v1/responses"
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "model": model,
                "service_tier": reported,
                "status": "completed",
                "output": [
                    {"type": "reasoning", "id": "rs_test", "summary": []},
                    {**vars(bench.call), "id": "fc_test", "call_id": "call_test"},
                ],
                "usage": {"input_tokens": 40, "output_tokens": 12, "total_tokens": 52},
            },
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ) as client:
        bench.entry.runtime_data = debug.DebugOpenAIClientProxy(client)
        result = await bench.command(
            "bench_trial", name=model, settings={"service_tier": requested}
        )
    assert result["actual_tier"] == actual
    assert result["passed"]
    (body,) = sent
    assert body["service_tier"] == requested
    assert body["stream"] is body["store"] is False
    assert body["reasoning"]["effort"] == result["effort"]
    assert body["max_output_tokens"] == 1024
    assert body["tool_choice"] == "auto"
    assert (
        body["input"]
        == "The test switch (switch.test) is on. Turn off the test switch."
    )
    assert "PRIVATE HOME" not in str(body)
    assert (
        bench.usage.async_record_request.await_args.kwargs["usage"].total_tokens == 52
    )
    bench.hass.services.async_call.assert_not_awaited()


async def test_bench_restore_started_during_usage_load(bench, monkeypatch):
    async def load(*args):
        bench.hass.data[provider_credentials.PROVIDER_RESTORE_OWNERS] = {
            bench.entry.entry_id: object()
        }
        return bench.usage

    monkeypatch.setattr(model_bench, "async_get_usage", load)
    with pytest.raises(provider_credentials.ProviderChangeConflict):
        await bench.command(name="gpt-6-luna")
    bench.create.assert_not_awaited()


async def test_bench_choices_and_invalid_tiers(bench):
    tiers = (await bench.command("bench_models"))["tiers"]
    assert tiers["gpt-6-luna"] == ["default", "auto", "fast"]
    assert tiers["gpt-6.2-sol"] == ["default", "auto", "fast", "ultrafast"]
    assert tiers["gpt-6.1-terra"] == ["default", "auto"]
    for invalid in ("ultrafast", "implicit", "flex", "priority", "", [], {}):
        with pytest.raises(HomeAssistantError, match="processing tier"):
            await bench.command(name="gpt-6-luna", settings={"service_tier": invalid})
    bench.create.assert_not_awaited()


async def test_large_home_has_one_correct_heater(bench):
    assert (await bench.command("bench_models"))["presets"] == ["simple", "large"]
    for target in (
        "switch.test",
        "switch.guest_bedroom_heater",
        "switch.west_bedroom_heater",
        "switch.loft_bedroom_heater",
        "switch.office_heater",
        "switch.north_bedroom_heater",
    ):
        bench.call.arguments = json.dumps({"entity_id": target})
        result = await bench.command(name="gpt-6-luna", settings={"preset": "large"})
        assert result["passed"] == (target == "switch.north_bedroom_heater")
        assert result["preset"] == "large"
        assert (
            result["cached_tokens"]
            is result["input_tokens"]
            is result["output_tokens"]
            is None
        )
    # Derive the answer independently from the inventory visible to the model.
    rooms = {}
    for line in model_bench._LARGE_PREFIX.splitlines():
        if " | state: " not in line:
            continue
        entity, _, floor, area, state = line.split(" | ")
        rooms.setdefault((floor, area), {})[entity.rsplit("_", 1)[1]] = (
            entity,
            state[7:],
        )
    assert len(rooms) == 28
    candidates = [
        (int(room["temperature"][1].split()[0]), room)
        for (floor, area), room in rooms.items()
        if floor == "floor: Upstairs"
        and area.endswith(" bedroom")
        and room["occupancy"][1] == "unoccupied"
    ]
    assert len(candidates) >= 3
    warmest = max(temp for temp, _ in candidates)
    (winner,) = [room for temp, room in candidates if temp == warmest]
    assert winner["window"][1] == "open"
    assert winner["heater"] == ("switch.north_bedroom_heater", "on")
    bench.response.output.append(bench.call)
    assert not (await bench.command(name="gpt-6-luna", settings={"preset": "large"}))[
        "passed"
    ]
    bench.hass.services.async_call.assert_not_awaited()


async def test_bench_rejects_bad_presets_before_spending(bench):
    for preset in ("custom", None, {}, [], False):
        with pytest.raises(HomeAssistantError, match="scenario"):
            await bench.command(name="gpt-6-luna", settings={"preset": preset})
    with pytest.raises(HomeAssistantError):
        await bench.command(
            name="gpt-6-luna", admin=False, settings={"preset": "large"}
        )
    bench.create.assert_not_awaited()


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-6.2-sol", "gpt-5.4-mini"])
async def test_large_bench_sdk_cache_and_privacy(bench, model):
    sent = []

    def provider(request):
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_bench",
                "object": "response",
                "model": model,
                "status": "completed",
                "service_tier": "default",
                "output": [
                    {
                        **vars(bench.call),
                        "id": "fc_test",
                        "call_id": "call_test",
                        "arguments": '{"entity_id":"switch.north_bedroom_heater"}',
                    }
                ],
                "usage": {
                    "input_tokens": 10040,
                    "output_tokens": 30,
                    "total_tokens": 10070,
                    "input_tokens_details": {
                        "cached_tokens": 0 if len(sent) == 1 else 9984
                    },
                },
            },
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ) as client:
        bench.entry.runtime_data = debug.DebugOpenAIClientProxy(client)
        for cached in (0, 9984):
            result = await bench.command(
                name=model, settings={"preset": "large", "prompt": "PRIVATE CUSTOM"}
            )
            assert result["passed"] and result["cached_tokens"] == cached
            assert result["input_tokens"] == 10040 and result["output_tokens"] == 30
            assert (
                bench.usage.async_record_request.await_args.kwargs[
                    "usage"
                ].cached_input_tokens
                == cached
            )
    first, second = sent
    assert first == second
    assert "PRIVATE" not in str(first)
    assert "previous_response_id" not in first
    assert first["store"] is first["stream"] is False
    assert first["prompt_cache_key"] == "eoai-bench-large-v1"
    prefix, task = first["input"]
    assert task["role"] == "user" and task["content"] == model_bench._LARGE_TASK
    if model == "gpt-5.4-mini":
        assert "prompt_cache_options" not in first
        assert prefix["content"] == model_bench._LARGE_PREFIX
    else:
        assert prefix["role"] == "developer"
        assert first["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
        assert prefix["content"] == [
            {
                "type": "input_text",
                "text": model_bench._LARGE_PREFIX,
                "prompt_cache_breakpoint": {"mode": "explicit"},
            }
        ]
    bench.hass.services.async_call.assert_not_awaited()
