"""Guest Mode and timed Function Tools validate input before dispatch."""

from datetime import UTC, datetime

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestModeManager,
    guest_mode_restrict_tool,
    validate_guest_activation_arguments,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    new_reference_tool,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from tests.test_function_tool_error_recovery import (
    _call,
    _chat_log,
    _entity,
    _result,
    _results,
    _tool,
)
from tests.test_ha_llm_tools import reference
from tests.test_timed_tool_validation_edges import _exchange


def test_strict_local_tool_projects_a_valid_timing_schema():
    tool = _tool(
        "scheduled_script", function={"type": "script", "sequence": [{"stop": "Done"}]}
    )
    tool["action_timing"] = True
    tool["spec"]["strict"] = True
    assert validate_function_tools([tool]) == [tool]


def test_external_ha_tool_cannot_opt_in_to_local_scheduler():
    tool = new_reference_tool(reference(), set())
    with pytest.raises(AgentConfigError, match="requires an EOAI Function Tool"):
        validate_function_tools([{**tool, "action_timing": True}])


@pytest.mark.parametrize("arguments", [[], "start_now"])
def test_guest_activation_requires_an_object(arguments):
    with pytest.raises(ValueError, match="arguments must be an object"):
        validate_guest_activation_arguments(arguments)


async def test_guest_activation_exchange_preserves_exact_boolean_and_saves_restriction(
    hass,
    freezer,
):
    manager = GuestModeManager(hass, "entry", "agent")
    await manager.async_initialize()
    tool = guest_mode_restrict_tool()
    name = tool["spec"]["name"]
    entity, log = _entity(hass), _chat_log(hass)
    state, budget = ToolRecoveryState(enabled=True), FunctionCallBudget(1)
    now = datetime(2026, 12, 2, 22, tzinfo=UTC)
    freezer.move_to(now)

    async def execute(_tool, call, *_args):
        await manager.async_restrict(**call.tool_args, now=now)
        return _result(entity, call, "Restricted")

    entity._execute_function_tool.side_effect = execute
    with pytest.raises(ValueError, match="make_indefinite must be a boolean"):
        await manager.async_restrict(make_indefinite="true", now=now)
    assert not manager.is_active(now=now)

    await _exchange(
        entity, log, [_call("bad", name, {"start_now": "true"})], [tool], budget, state
    )
    assert budget.used == 0
    entity._execute_function_tool.assert_not_awaited()
    await _exchange(
        entity, log, [_call("good", name, {"start_now": True})], [tool], budget, state
    )
    invalid, valid = _results(log)
    assert tool_result_data(invalid)["result"]["reason"] == "correctable_tool_error"
    assert tool_result_data(valid) == {"result": "Restricted"}
    assert budget.used == 1
    assert manager.is_active(now=now)
    assert manager.schedule.active_until is None
    assert (await manager._store.async_load())["schedule"]["active_until"] is None
