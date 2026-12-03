"""Legacy aliases cannot turn a failed future action into immediate dispatch."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    _LEGACY_DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    ToolSnapshot,
    tool_snapshot_scope,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from tests.test_action_timing import _preset
from tests.test_function_tool_error_recovery import (
    _call,
    _chat_log,
    _entity,
    _result,
    _results,
)
from tests.test_timed_tool_validation_edges import _exchange


@pytest.mark.parametrize("legacy_delay", [None, {"seconds": 60}])
async def test_timing_required_by_live_policy_follows_action_across_tool_alias(
    hass, monkeypatch, legacy_delay
):
    monkeypatch.setattr(
        NativeFunction, "async_authorize_scheduled_services", AsyncMock()
    )
    hass.config.time_zone = "Europe/Dublin"
    timed = _preset()
    legacy = deepcopy(_LEGACY_DEFAULT_CONF_FUNCTION_TOOLS[0])
    legacy["spec"]["name"] = "older_service_alias"
    actions = {
        "list": [
            {
                "domain": "light",
                "service": "turn_off",
                "service_data": {"entity_id": "light.kitchen"},
            }
        ]
    }
    tools = [timed, legacy]
    state, budget = ToolRecoveryState(enabled=True), FunctionCallBudget(2)
    entity, log = _entity(hass), _chat_log(hass)
    entity._execute_function_tool.side_effect = lambda _, call, *_args: _result(
        entity, call
    )
    call = _call("missing_timing", timed["spec"]["name"], actions)

    with tool_snapshot_scope(ToolSnapshot(require_positive_delay=True)):
        await _exchange(entity, log, [call], tools, budget, state)

    retry = _call(
        "alias_retry",
        legacy["spec"]["name"],
        {**actions, **({"delay": legacy_delay} if legacy_delay else {})},
    )
    await _exchange(entity, log, [retry], tools, budget, state)
    first, second = [tool_result_data(result)["result"] for result in _results(log)]
    assert first["reason"] == "correctable_tool_error"
    if legacy_delay is None:
        assert second["reason"] == "correctable_tool_error"
        assert budget.used == 0
        entity._execute_function_tool.assert_not_awaited()
    else:
        assert second == "ok"
        assert budget.used == 1
        entity._execute_function_tool.assert_awaited_once()
