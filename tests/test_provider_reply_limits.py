"""Reply limits are typed, per-origin and bound to one monotonic clock."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_config,
    provider_loop,
    request,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderDeadlineExceeded,
    provider_user_message,
)
from custom_components.extended_openai_conversation_responses.request_origin import (
    bind_request_satellite,
)


@pytest.mark.parametrize("key", ["provider_timeout", "satellite_provider_timeout"])
async def test_reply_limits_round_trip_as_owned_settings(hass, key):
    default = agent_config.agent_config_snapshot({"functions": []})
    assert default["provider_timeout"] == 180
    assert default["satellite_provider_timeout"] == 90
    for value, expected in ((5, 5), (3600, 3600), ("17.0", 17), (25.0, 25)):
        raw = {key: value, "functions": []}
        assert agent_config.normalize_agent_config(raw)[key] == expected
        assert agent_config.agent_config_model_repair_snapshot(raw)[key] == expected
        assert agent_config.merge_agent_config(default, raw)[key] == expected
        assert raw == {key: value, "functions": []}
        assert type(raw[key]) is type(value)
    for value in (True, None, "180s", 4, 3601, 5.2, 2**65):
        raw = {key: value, "functions": []}
        with pytest.raises(agent_config.AgentConfigError, match=key):
            agent_config.normalize_agent_config(raw)
        with pytest.raises(agent_config.AgentConfigError, match=key):
            request.build_provider_request_snapshot(raw, {}, tools_required=False)
        repaired = agent_config.agent_config_model_repair_snapshot(raw)
        assert key in repaired and repaired[key] != default[key]
        assert agent_config.normalize_agent_config({**repaired, key: 82})[key] == 82


async def test_satellite_cannot_override_nested_task_limit(hass):
    select = provider_loop.reply_timeout
    options = {"provider_timeout": 32, "satellite_provider_timeout": 17}
    assert select({}, "conversation") == 180
    assert select(options, "conversation") == 32
    with bind_request_satellite(hass, "assist_satellite.bedroom"):
        assert select(options, "conversation") == 17
        assert select({}, "conversation") == 90
        assert select({}, "ai_task") == 600
        assert select(options, "ai_task") == 32
        with bind_request_satellite(hass, None):
            assert select(options, "conversation") == 32
        assert select(options, "conversation") == 17
    assert select(options, "conversation") == 32


async def test_absolute_deadline_after_tools_and_synchronous_provider(monkeypatch):
    loop = asyncio.get_running_loop()
    now = loop.time()
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(
        provider_loop,
        "asyncio",
        SimpleNamespace(get_running_loop=lambda: clock, timeout_at=asyncio.timeout_at),
    )
    deadline = provider_loop.ProviderDeadline({"provider_timeout": 10}, "conversation")
    async with deadline.limit():
        assert deadline.http_timeout().connect == 5
        now += 1
    now += 7
    assert deadline.http_timeout().as_dict() == dict(connect=2, pool=2, read=2, write=2)
    with pytest.raises(ProviderDeadlineExceeded):
        async with deadline.limit():
            now += 2
    with pytest.raises(ProviderDeadlineExceeded) as error:
        async with deadline.limit():
            pytest.fail("A new model call must not start after expiry")
    assert provider_user_message(error.value) == "The model reply timed out."


async def test_external_timeout_and_cancellation_keep_their_origin():
    deadline = provider_loop.ProviderDeadline({}, "conversation")
    with pytest.raises(TimeoutError, match="network"):
        async with deadline.limit():
            raise TimeoutError("network")
    with pytest.raises(asyncio.CancelledError):
        async with deadline.limit():
            raise asyncio.CancelledError

    # The same guard can still be entered after either exception.
    async with deadline.limit():
        assert deadline.remaining() > 0
