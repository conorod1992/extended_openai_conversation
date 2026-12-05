"""Conversation delay normalization must preserve synchronous results."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    entity as entity_module,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    split_legacy_execution_delay,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    ToolSnapshot,
    tool_snapshot_scope,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util


def _tool(hass, *, failure=False):
    return {
        "spec": {
            "name": "read_value",
            "parameters": {
                "type": "object",
                "properties": {
                    "value": {"type": "integer"},
                    "delay": {
                        "type": ["object", "null"],
                        "properties": {
                            unit: {"type": ["number", "null"], "minimum": 0}
                            for unit in ("hours", "minutes", "seconds")
                        },
                        "additionalProperties": False,
                    },
                },
            },
        },
        "function": {
            "type": "template",
            "value_template": Template(
                "{{ 1 / 0 }}" if failure else "{{ value + 1 }}", hass
            ),
            "parse_result": True,
        },
    }


def _agent(hass, tool, monkeypatch):
    subentry = SimpleNamespace(
        subentry_id="agent",
        subentry_type="conversation",
        title="Agent",
        data={"functions": [tool], "function_groups": []},
    )
    entry = SimpleNamespace(
        entry_id="entry", disabled_by=None, data={}, subentries={"agent": subentry}
    )
    hass.config_entries.async_get_entry.return_value = entry
    agent = ExtendedOpenAIAgentEntity(entry, subentry)
    agent.hass = hass
    agent.entity_id = "conversation.agent"
    monkeypatch.setattr(agent, "_configured_function_tools_from_data", lambda _: [tool])
    monkeypatch.setattr(
        agent, "_resolve_live_guest_policy", GuestCapabilityPolicy.unrestricted
    )
    return agent


@pytest.mark.parametrize(
    "delay",
    [None, {}, {"seconds": 0}, {"seconds": "0"}, {"hours": 0, "minutes": None, "seconds": 0.0}],
)
@pytest.mark.parametrize("failure", [False, True])
async def test_zero_delay_returns_actual_result_or_error(
    hass, monkeypatch, delay, failure
):
    tool = _tool(hass, failure=failure)
    entity = _agent(hass, tool, monkeypatch)
    # Use the real conversation executor, validator, splitter and template backend.
    result = await entity._execute_function_tool(
        tool,
        llm.ToolInput(
            id="call",
            tool_name="read_value",
            tool_args={"value": 6, "delay": delay},
            external=True,
        ),
        None,
        [],
    )
    data = tool_result_data(result)["result"]
    if failure:
        assert data["status"] == "error"
        assert (
            data["error"]
            == "Template rendering failed. Check the tool template and argument types."
        )
    else:
        assert data == "7"
    assert DATA_DELAYED_TOOL_MANAGER not in hass.data.get(DOMAIN, {})


@pytest.mark.parametrize(
    ("strict", "seconds", "now", "zone", "local"),
    [
        (
            False,
            5,
            "2026-10-25T00:29:55+00:00",
            "Europe/Dublin",
            "2026-10-25T01:30:00+01:00",
        ),
        (
            True,
            5,
            "2026-10-25T01:29:55+00:00",
            "Europe/Dublin",
            "2026-10-25T01:30:00+00:00",
        ),
        (
            True,
            0.000001,
            "2026-10-25T01:29:59.999999+00:00",
            "Europe/Dublin",
            "2026-10-25T01:30:00+00:00",
        ),
        (False, 5, "9999-12-31T12:00:00+00:00", "Pacific/Kiritimati", None),
    ],
)
async def test_positive_delay_remains_durably_scheduled(
    hass, monkeypatch, strict, seconds, now, zone, local
):
    hass.config.time_zone = zone
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime.fromisoformat(now))
    tool = _tool(hass)
    tool["function"]["value_template"] = "{{ value + 1 }}"
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    entity = _agent(hass, tool, monkeypatch)
    with tool_snapshot_scope(ToolSnapshot(require_positive_delay=strict)):
        result = await entity._execute_function_tool(
            tool,
            llm.ToolInput(
                id="call",
                tool_name="read_value",
                tool_args={"value": 6, "delay": {"seconds": seconds}},
                external=True,
            ),
            None,
            [],
        )
    record = next(iter(manager._records.values()))
    assert tool_result_data(result) == {
        "result": "Scheduled",
        "action_id": record.call_id,
        "scheduled_at": record.due_at,
        "scheduled_at_local": local,
    }
    assert datetime.fromisoformat(record.due_at) - datetime.fromisoformat(
        record.created_at
    ) == timedelta(seconds=seconds)
    assert manager._store.async_save.await_args.args[0] == {"calls": [record.as_dict()]}


@pytest.mark.parametrize(
    ("delay", "error", "read_only"),
    [
        ({"seconds": 0}, "requires a positive", False),
        ({"hours": 1, "minutes": -60}, "rounds to zero", False),
        ({"seconds": 0.0000001}, "rounds to zero", False),
        ({"seconds": 0.0000001}, "rounds to zero", True),
        ({"hours": 1, "minutes": -61}, "cannot be negative", False),
        ({"hours": 10**20}, "Invalid Function Tool delay", False),
    ],
)
async def test_strict_delayed_command_rejects_before_execution_or_scheduling(
    hass, monkeypatch, delay, error, read_only
):
    tool = _tool(hass)
    if read_only:
        tool["function"] = {"type": "native", "name": "get_user_from_user_id"}
    # Permissive legacy schemas can specify signed units; total duration still
    # has to pass Home Assistant's time-period normalization.
    for unit in tool["spec"]["parameters"]["properties"]["delay"][
        "properties"
    ].values():
        unit.pop("minimum")
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    arm = Mock()
    monkeypatch.setattr(manager, "_arm", arm)
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    entity = _agent(hass, tool, monkeypatch)
    execute = AsyncMock()
    monkeypatch.setattr(
        entity_module, "get_function", lambda _: SimpleNamespace(execute=execute)
    )

    with (
        tool_snapshot_scope(ToolSnapshot(require_positive_delay=True)),
        pytest.raises(HomeAssistantError, match=error),
    ):
        await entity._execute_function_tool(
            tool,
            llm.ToolInput(
                id="call",
                tool_name="read_value",
                tool_args={"value": 6, "delay": delay},
                external=True,
            ),
            None,
            [],
        )

    execute.assert_not_awaited()
    manager._store.async_save.assert_not_awaited()
    arm.assert_not_called()
    assert not manager._records


async def test_immediate_read_only_tool_is_available_during_strict_delayed_turn(
    hass, monkeypatch
):
    tool = _tool(hass)
    tool["function"] = {"type": "native", "name": "get_user_from_user_id"}
    entity = _agent(hass, tool, monkeypatch)
    execute = AsyncMock(return_value="done")
    monkeypatch.setattr(
        entity_module, "get_function", lambda _: SimpleNamespace(execute=execute)
    )

    with tool_snapshot_scope(ToolSnapshot(require_positive_delay=True)):
        result = await entity._execute_function_tool(
            tool,
            llm.ToolInput(
                id="call", tool_name="read_value", tool_args={}, external=True
            ),
            None,
            [],
        )

    execute.assert_awaited_once()
    assert tool_result_data(result) == {"result": "done"}


@pytest.mark.parametrize(
    "delay",
    [
        {"minutes": 1, "seconds": -60},
        {"seconds": -1},
        {"seconds": "0"},
        {"seconds": False},
        {"seconds": float("nan")},
    ],
)
def test_only_individually_numeric_zero_duration_fields_are_normalized(hass, delay):
    assert split_legacy_execution_delay(_tool(hass)["spec"], {"delay": delay}) == (
        {},
        delay,
    )


@pytest.mark.parametrize("unit", ["other", "days", "milliseconds"])
@pytest.mark.parametrize("value", [0, None])
def test_legacy_scheduler_rejects_unsupported_units_even_when_empty(hass, unit, value):
    with pytest.raises(HomeAssistantError, match="unsupported time period units"):
        split_legacy_execution_delay(_tool(hass)["spec"], {"delay": {unit: value}})


async def test_unrelated_delay_parameter_remains_backend_input(hass, monkeypatch):
    tool = _tool(hass)
    tool["spec"]["parameters"]["properties"]["delay"] = {"type": "integer"}
    tool["function"]["value_template"] = Template("{{ delay }}", hass)
    entity = _agent(hass, tool, monkeypatch)
    result = await entity._execute_function_tool(
        tool,
        llm.ToolInput(
            id="call", tool_name="read_value", tool_args={"delay": 0}, external=True
        ),
        None,
        [],
    )
    assert tool_result_data(result) == {"result": "0"}


@pytest.mark.parametrize(
    "delay",
    [
        {"seconds": -1},
        {"minutes": 1, "seconds": -60},
        {"seconds": "invalid"},
        {"seconds": False},
        {"seconds": 0.0000001},
        {"seconds": "1e-999"},
        {"seconds": "1e-9999999999999999999999999999999"},
        {"seconds": "-1e-9999999999999999999999999999999"},
        {"seconds": "0e-9999999999999999999999999999999"},
        {"unknown": 0},
    ],
)
async def test_invalid_delay_still_fails_conversation_validation(
    hass, monkeypatch, delay
):
    tool = _tool(hass)
    entity = _agent(hass, tool, monkeypatch)
    with pytest.raises(HomeAssistantError):
        await entity._execute_function_tool(
            tool,
            llm.ToolInput(
                id="call",
                tool_name="read_value",
                tool_args={"value": 6, "delay": delay},
                external=True,
            ),
            None,
            [],
        )
    assert DATA_DELAYED_TOOL_MANAGER not in hass.data.get(DOMAIN, {})
