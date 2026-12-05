"""Shutdown during native authorization cannot publish a Scheduled Action."""

import pytest

from custom_components.extended_openai_conversation_responses.action_timing import (
    model_timing_spec,
    parse_action_timing,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_action_timing import _preset
from tests.test_delayed_tools import _entity


@pytest.mark.parametrize("mode", ["at", "delay"])
async def test_timed_queue_rechecks_shutdown_after_native_authorization(
    hass, freezer, monkeypatch, mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    zone = hass.config.time_zone = "Europe/Dublin"
    tool = _preset()
    timing = parse_action_timing(
        {
            "timing": (
                {"mode": "at", "local_time": "2026-12-02T22:01:00"}
                if mode == "at"
                else {"mode": "delay", "delay_seconds": 60}
            )
        },
        model_timing_spec(tool["spec"]),
        zone,
    )
    entity, manager = _entity(hass), DelayedToolManager(hass)
    hass.config_entries.async_get_entry.return_value = None
    await manager.async_setup()

    async def authorize(*_args, **_kwargs):
        await manager._async_stop(None)

    monkeypatch.setattr(NativeFunction, "async_authorize_scheduled_services", authorize)
    with pytest.raises(HomeAssistantError, match="scheduler is unavailable"):
        await manager.async_schedule(
            entity,
            tool["spec"]["name"],
            {"list": [{"domain": "light", "service": "turn_off"}]},
            None,
            function_tool=tool,
            action_timing=timing,
            execution_delay=timing.delay,
        )
    assert not manager._records
    assert await manager._store.async_load() is None
