"""Timing validation preserves independent calls and prevents ambiguous retries."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses.action_timing import (
    ActionTimingError,
    action_timing_prompt,
    model_timing_spec,
    parse_action_timing,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import (
    _LEGACY_DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.tool_exchange import (
    async_execute_tool_exchange,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_action_timing import _preset
from tests.test_function_tool_error_recovery import (
    _call,
    _chat_log,
    _entity,
    _result,
    _results,
    _retain_calls,
    _tool,
)

ZONE = "Europe/Dublin"


def test_action_timing_finds_nested_references_to_removed_delay():
    tool = deepcopy(_LEGACY_DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["action_timing"] = True
    tool["spec"]["parameters"]["properties"]["duration"] = {
        "anyOf": [{"type": "string"}, {"$ref": "#/properties/delay"}]
    }
    with pytest.raises(AgentConfigError, match=r"action_timing.*references.*'delay'"):
        validate_function_tools([tool])


def test_non_boolean_timing_setting_is_rejected():
    with pytest.raises(AgentConfigError, match=r"action_timing.*must be a boolean"):
        validate_function_tools([{**_preset(), "action_timing": "true"}])


def test_timing_parser_requires_object_and_available_clock(freezer):
    freezer.move_to("2026-12-02T22:00:00Z")
    spec = model_timing_spec(_preset()["spec"])
    with pytest.raises(ActionTimingError, match="input must be an object"):
        parse_action_timing([], spec, ZONE)
    with pytest.raises(ActionTimingError, match="time zone is unavailable"):
        parse_action_timing(
            {"timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"}},
            spec,
            "Missing/Zone",
        )
    prompt = action_timing_prompt(ZONE, future_only=False)
    assert "2026-12-02T22:00:00+00:00 (Europe/Dublin)" in prompt
    assert "timing.mode" in prompt
    prompt = action_timing_prompt("Missing/Zone", future_only=True)
    assert "Do not schedule exact times" in prompt
    assert "requires a future action" in prompt.lower()


async def _exchange(entity, log, calls, tools, budget, state, **kwargs):
    _retain_calls(log, calls)
    await async_execute_tool_exchange(
        entity,
        log,
        calls,
        tools,
        budget,
        None,
        [],
        recovery_state=state,
        timing_specs={
            tool["spec"]["name"]: model_timing_spec(tool["spec"])
            for tool in tools
            if tool.get("action_timing")
        },
        timing_zone=ZONE,
        **kwargs,
    )


@pytest.mark.parametrize("bad_input", ["json", "native-action", "native-batch"])
async def test_unidentifiable_timed_call_settles_without_skipping_read_only_sibling(
    hass, bad_input
):
    timed = _preset()
    sibling = _tool("independent", function={"type": "native", "name": "get_history"})
    state, budget = ToolRecoveryState(enabled=True), FunctionCallBudget(2)
    if bad_input == "json":
        state.remember_malformed("unmatched", '{"list":')
        arguments = {}
    else:
        arguments = {
            "list": [{"domain": "light", "service": "turn_on", "service_data": []}],
            "timing": {"mode": "at"},
        }
    if bad_input == "native-batch":
        arguments["list"] = []
    unknown = _call("unmatched", timed["spec"]["name"], arguments)
    independent = _call("independent", sibling["spec"]["name"])
    entity, log = _entity(hass), _chat_log(hass)
    entity._execute_function_tool.return_value = _result(entity, independent)
    with pytest.raises(
        HomeAssistantError, match="confirm which action should run and when"
    ):
        await _exchange(
            entity, log, [unknown, independent], [timed, sibling], budget, state
        )

    failed, successful = _results(log)
    assert (failed.tool_call_id, successful.tool_call_id) == (
        "unmatched",
        "independent",
    )
    assert tool_result_data(failed)["result"]["status"] == "error"
    assert tool_result_data(successful) == {"result": "ok"}
    assert state.used == 0
    assert budget.used == 1
    entity._execute_function_tool.assert_awaited_once()


@pytest.mark.parametrize("conflicting", [False, True])
async def test_timing_correction_for_a_script_does_not_block_a_read_only_tool(
    hass, conflicting
):
    timed = {
        **_tool(
            "announce", function={"type": "script", "sequence": [{"stop": "Done"}]}
        ),
        "action_timing": True,
    }
    sibling = _tool("independent", function={"type": "native", "name": "get_history"})
    state, budget = ToolRecoveryState(enabled=True), FunctionCallBudget(2)
    entity, log = _entity(hass), _chat_log(hass)
    entity._execute_function_tool.side_effect = lambda _, call, *_args: _result(
        entity, call
    )
    first = (
        [{"timing": {"mode": "delay"}}, {"timing": {"mode": "at"}}]
        if conflicting
        else [{}]
    )
    initial = [
        _call(f"rejected-{number}", "announce", args)
        for number, args in enumerate(first)
    ]
    await _exchange(entity, log, initial, [timed, sibling], budget, state)
    independent = _call("independent", "independent")
    retry = _call("unclear-retry", "announce", {"timing": {"mode": "now"}})
    if conflicting:
        with pytest.raises(
            ActionTimingError, match="confirm which action should run and when"
        ):
            await _exchange(
                entity, log, [independent, retry], [timed, sibling], budget, state
            )
        successful, rejected = _results(log)[-2:]
        assert tool_result_data(rejected)["result"]["status"] == "error"
    else:
        await _exchange(
            entity, log, [retry, independent], [timed, sibling], budget, state
        )
        rejected, successful = _results(log)[-2:]
        assert (
            tool_result_data(rejected)["result"]["reason"] == "correctable_tool_error"
        )

    assert rejected.tool_call_id == retry.id
    assert successful.tool_call_id == independent.id
    assert tool_result_data(successful) == {"result": "ok"}
    assert budget.used == 1
    entity._execute_function_tool.assert_awaited_once()
