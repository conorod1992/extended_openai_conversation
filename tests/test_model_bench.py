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
        call_id="call_test",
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


@pytest.mark.parametrize(
    ("call_id", "passed"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("abc\n", False),
        ("c" * 1025, False),
        ("c" * 1024, True),
        ("call_123", True),
    ],
    ids=("missing", "empty", "spaces", "control", "oversize", "limit", "valid"),
)
async def test_bench_requires_usable_call_id_over_sdk(bench, call_id, passed):
    """Match the production check even when every other field is correct."""
    requests = []

    def provider(request):
        requests.append(request)
        call = {**vars(bench.call), "id": "fc_not_a_call_id"}
        if call_id is None:
            del call["call_id"]
        else:
            call["call_id"] = call_id
        return httpx.Response(
            200,
            json={
                "id": "resp_test",
                "object": "response",
                "model": "gpt-6-luna",
                "status": "completed",
                "output": [
                    {"type": "reasoning", "id": "rs_test", "summary": []},
                    call,
                ],
            },
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://api.openai.com/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ) as client:
        bench.entry.runtime_data = debug.DebugOpenAIClientProxy(client)
        result = await bench.command(name="gpt-6-luna")
    assert result["passed"] is passed
    assert [r.url.path for r in requests] == ["/v1/responses"]
    bench.usage.async_record_request.assert_awaited_once()
    bench.hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize(
    "fault",
    ["wrong_type", "null", "long", "invalid_json", "not_list", "wrong_type_output"],
)
async def test_bench_rejects_malformed_content(bench, fault):
    if fault == "wrong_type":
        bench.call.call_id = 123
    elif fault == "null":
        bench.call.call_id = None
    elif fault == "long":
        bench.call.arguments += " " * 1024
    elif fault == "invalid_json":
        bench.call.arguments = {}
    elif fault == "not_list":
        bench.response.output = None
    elif fault == "wrong_type_output":
        bench.call.type = "message"
    assert not (await bench.command(name="gpt-6-luna"))["passed"]


@pytest.mark.parametrize("changed", ["credentials", "client", "agent", "catalogue"])
async def test_bench_after_reply_accounts_usage_and_discards_stale_score(
    bench, changed, monkeypatch
):
    async def record(**kwargs):
        assert kwargs["successful"] is True
        if changed == "credentials":
            bench.entry.data["api_key"] = "replacement"
        elif changed == "client":
            bench.entry.runtime_data = None
        elif changed == "agent":
            bench.entry.subentries = {}
        else:
            monkeypatch.setattr(model_bench, "catalog_generation", lambda: -1)

    bench.usage.async_record_request.side_effect = record
    with pytest.raises(HomeAssistantError, match="Refresh Diagnostics"):
        await bench.command(name="gpt-6-luna")
    bench.usage.async_record_request.assert_awaited_once()
    bench.create.assert_awaited_once()


async def test_bench_stops_when_model_data_cannot_honor_selection(bench, monkeypatch):
    assert not model_bench._tiers("not-a-catalogue-model")
    build = model_bench.build_provider_request_snapshot

    def downgrade(*args, **kwargs):
        result = build(*args, **kwargs)
        result.api_kwargs.pop("service_tier", None)
        return result

    monkeypatch.setattr(model_bench, "build_provider_request_snapshot", downgrade)
    with pytest.raises(HomeAssistantError, match="tier could not be applied"):
        await bench.command(name="gpt-6-luna")
    bench.create.assert_not_awaited()


async def test_bench_client_disappears_during_model_refresh(bench, monkeypatch):
    def models():
        bench.entry.runtime_data = None
        return [{"id": "gpt-6-luna"}]

    monkeypatch.setattr(model_bench, "catalog_picker_models", models)
    with pytest.raises(HomeAssistantError, match="client is unavailable"):
        await bench.command(name="gpt-6-luna")
    bench.create.assert_not_awaited()


async def test_bench_stale_provider_failure_cannot_prompt_for_new_key(
    bench, monkeypatch
):
    from openai import OpenAIError

    def stale(**kwargs):
        bench.entry.data["api_key"] = "replacement"
        raise OpenAIError("untrusted response text")

    recover = Mock()
    monkeypatch.setattr(model_bench, "request_reauthentication", recover)
    bench.create.side_effect = stale
    with pytest.raises(HomeAssistantError) as err:
        await bench.command(name="gpt-6-luna")
    assert "untrusted response text" not in str(err.value)
    recover.assert_not_called()
    bench.usage.async_record_request.assert_awaited_once()


async def test_bench_missing_status_is_not_a_completed_call(bench):
    del bench.response.status
    with pytest.raises(HomeAssistantError, match="did not complete"):
        await bench.command(name="gpt-6-luna")
    assert not bench.usage.async_record_request.await_args.kwargs["successful"]


async def test_bench_deadline_reports_possible_charge(bench, monkeypatch):
    import asyncio

    monkeypatch.setattr(
        model_bench, "asyncio", SimpleNamespace(timeout=lambda _: asyncio.timeout(0))
    )

    async def hold(**kwargs):
        await asyncio.Event().wait()

    bench.create.side_effect = hold
    with pytest.raises(HomeAssistantError, match="may still be billed"):
        await bench.command(name="gpt-6-luna")
    assert not bench.usage.async_record_request.await_args.kwargs["successful"]

    async def late(**kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return bench.response

    bench.create.side_effect = late
    with pytest.raises(HomeAssistantError, match="may still be billed"):
        await bench.command(name="gpt-6-luna")
    assert bench.create.await_count == 2
    assert bench.usage.async_record_request.await_count == 2
    assert not bench.usage.async_record_request.await_args.kwargs["successful"]


async def test_bench_protects_custom_header_on_sdk_copy(
    bench, hass, monkeypatch, caplog
):
    import logging

    from custom_components.extended_openai_conversation_responses import (
        custom_headers as ch,
        helpers,
    )

    marker = "synthetic-bench-header"
    origin = "https://api.openai.com"
    seen = []
    logger = logging.getLogger("openai._base_client")
    caplog.set_level(logging.DEBUG, logger=logger.name)

    def reply(request):
        seen.append(request.headers["X-Bench"])
        return httpx.Response(
            403,
            headers={"x-request-id": seen[-1]},
            json={"error": {"message": "denied"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as shared:
        monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
        client = await helpers.get_authenticated_client(
            hass,
            "synthetic",
            origin + "/v1",
            None,
            None,
            "openai",
            True,
            custom_headers={"origin": origin, "headers": {"X-Bench": marker}},
        )
        async with client:
            bench.entry.runtime_data = debug.DebugOpenAIClientProxy(client)
            with pytest.raises(HomeAssistantError):
                await bench.command(name="gpt-6-luna")
    assert seen == [marker]
    assert marker not in caplog.text
    logger.debug("Outside benchmark")
    assert "Outside benchmark" in caplog.text


@pytest.mark.parametrize("concurrent", [False, True])
async def test_bench_only_retires_observed_auth_failure(bench, concurrent):
    from openai import OpenAIError

    from custom_components.extended_openai_conversation_responses import provider_errors

    bench.entry.async_start_reauth = Mock()
    rejected = OpenAIError("denied")
    rejected.status_code = 401
    assert provider_errors.request_reauthentication(bench.hass, bench.entry, rejected)

    async def success(**kwargs):
        if concurrent:
            assert provider_errors.request_reauthentication(bench.hass, bench.entry, rejected)
        return bench.response

    bench.create.side_effect = success
    await bench.command(name="gpt-6-luna")
    assert provider_errors.provider_authentication_rejected(bench.hass, bench.entry) is concurrent
