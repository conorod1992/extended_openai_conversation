"""Verify the documented satellite action on HA with native ESPHome timer lists."""

from datetime import timedelta
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed
import yaml

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_RESPONSES,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.util import dt as dt_util
from tests_real_ha.test_delayed_tool_due_reauthorization import _execute_now
from tests_real_ha.test_exact_action_timing import _converse, _timed_agent
from tests_real_ha.test_provider_wire_e2e import (
    _install_wire,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
)


async def test_documented_alarm_starts_native_esphome_timer(hass, freezer, monkeypatch):
    """Run the published YAML through EOAI and the real 2026.12 timer services."""
    timer_list = pytest.importorskip("homeassistant.components.timer_list")
    esphome = pytest.importorskip("homeassistant.components.esphome.timer_list")
    from aioesphomeapi import VoiceAssistantTimerEventType

    guide = (
        Path(__file__).resolve().parents[1] / "docs/features/delayed-function-tools.md"
    ).read_text(encoding="utf-8")
    tool, action, *_ = (
        yaml.safe_load(block) for block in re.findall(r"```yaml\n(.*?)```", guide, re.S)
    )
    target = action["target"]["entity_id"]
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, API_MODE_RESPONSES, tool=tool)
    client = Mock()
    timer = esphome.EsphomeTimerList(
        SimpleNamespace(available=True, client=client), "00:00:00:00:00:01"
    )
    timer.entity_id = target
    assert await timer_list.async_setup(hass, {})
    await hass.data[timer_list.DATA_COMPONENT].async_add_entities([timer])
    async_expose_entity(hass, conversation.DOMAIN, target, True)

    domain, service = action["action"].split(".")
    _install_wire(
        monkeypatch,
        agent,
        [
            _responses_sse_tool_call(
                name=tool["spec"]["name"],
                tool_arguments={
                    "list": [
                        {
                            "domain": domain,
                            "service": service,
                            "service_data": {**action["target"], **action["data"]},
                        }
                    ],
                    "timing": {"mode": "at", "local_time": "2026-12-02T22:02:00"},
                },
            ),
            _responses_sse_text("Scheduled."),
        ],
    )
    result = await _converse(
        hass, agent, f"Start the Wake-up timer at 10:02 pm on {target}"
    )
    assert _speech(result) == "Scheduled."
    client.send_voice_assistant_timer_event.assert_not_called()
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    await _execute_now(hass, manager, record.call_id, freezer)
    client.send_voice_assistant_timer_event.assert_called_once()
    start, timer_id, name, duration, remaining, active = (
        client.send_voice_assistant_timer_event.call_args.args
    )
    assert start == VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_STARTED
    assert (name, duration, remaining, active) == ("Wake-up", 5, 5, True)
    freezer.tick(timedelta(seconds=5))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert client.send_voice_assistant_timer_event.call_args.args == (
        VoiceAssistantTimerEventType.VOICE_ASSISTANT_TIMER_FINISHED,
        timer_id,
        "Wake-up",
        5,
        0,
        False,
    )
