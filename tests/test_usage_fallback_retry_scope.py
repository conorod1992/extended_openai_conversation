"""Verify provider reload retries only its unused volatile Usage managers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from custom_components.extended_openai_conversation_responses import usage


async def test_usage_reload_preserves_unavailable_and_other_provider_fallbacks(
    hass, monkeypatch
):
    durable = AsyncMock(side_effect=OSError("store not ready"))
    monkeypatch.setattr(usage, "async_get_durable_usage", durable)
    first = await usage.async_get_usage(hass, "provider-a", "one")
    second = await usage.async_get_usage(hass, "provider-b", "two")
    degraded = SimpleNamespace(lifetime_available=True, daily_available=False)
    recovered = SimpleNamespace(lifetime_available=True, daily_available=True)
    durable.reset_mock()
    durable.side_effect = [degraded, recovered, recovered]

    await usage.async_retry_unused_volatile_usage(hass, "provider-a")
    durable.assert_awaited_once_with(hass, "provider-a", "one")
    assert await usage.async_get_usage(hass, "provider-a", "one") is first
    assert await usage.async_get_usage(hass, "provider-b", "two") is second

    await usage.async_retry_unused_volatile_usage(hass, "provider-a")
    assert await usage.async_get_usage(hass, "provider-a", "one") is recovered
    assert await usage.async_get_usage(hass, "provider-b", "two") is second
    assert [call.args[1] for call in durable.await_args_list] == ["provider-a"] * 3
