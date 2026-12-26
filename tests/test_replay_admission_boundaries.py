"""Recovery must never create a second effect from incomplete dispatch evidence."""

from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    execution_outcomes as outcomes,
    native_action_plan as native,
    tool_replay_guard as replay,
)
from custom_components.extended_openai_conversation_responses.action_timing import (
    ActionTiming,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    FunctionValidationInfrastructureError,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    prepared_native_action,
    split_legacy_execution_delay,
    validated_function_call,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
)
from custom_components.extended_openai_conversation_responses.tool_exchange import (
    async_execute_tool_exchange,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests.test_function_tool_error_recovery import _call, _entity, _retain_calls, _tool
from tests.test_patterned_replay_event_loop import _first_effect


@pytest.mark.parametrize("failure", [HomeAssistantError, OSError])
@pytest.mark.parametrize("kind", ["single", "batch"])
async def test_authored_schema_validation_failure_cannot_dispatch_or_leak_data(
    hass, monkeypatch, kind, failure
):
    """The worker itself can fail before classifying a configured input."""
    single = {"domain": "light", "service": "turn_off", "label": "private"}
    args = single if kind == "single" else {"list": [single]}
    before = deepcopy(args)
    check = AsyncMock(side_effect=failure("private worker output"))
    monkeypatch.setattr(hass, "async_add_executor_job", check)
    with pytest.raises(
        FunctionValidationInfrastructureError, match="configured native"
    ) as err:
        await native.async_prepare_native_plan(
            hass,
            "execute_service_single" if kind == "single" else "execute_service",
            args,
            Context(),
            [],
            authored_spec={"parameters": {"type": "object"}},
        )
    check.assert_awaited_once()
    assert "private" not in str(err.value)
    assert args == before
    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("schema_type", [None, 42, ["object", 9], {"type": "object"}])
def test_malformed_delay_schema_cannot_consume_a_business_argument(schema_type):
    schema = {"type": schema_type, "properties": {"seconds": {"type": "integer"}}}
    spec = {"parameters": {"properties": {"delay": schema}}}
    arguments = {"delay": {"seconds": 2}}
    assert split_legacy_execution_delay(spec, arguments) == (arguments, None)


@pytest.mark.parametrize("refused", [True, False])
def test_prepared_action_or_refusal_cannot_be_rebound_to_mutated_arguments(refused):
    call = _call("id", "turn_off", {"service_data": {"entity_id": ["light.one"]}})
    preparation = (
        native.NativePreparationRefusal(
            "execute_service_single", HomeAssistantError("denied")
        )
        if refused
        else native.PreparedNativePlan(
            native.NativeActionPlan("execute_service_single", None, ()), (), None, None
        )
    )
    with validated_function_call(call, {}, native_preparation=preparation):
        assert prepared_native_action(call) is preparation
        other = deepcopy(call)
        assert prepared_native_action(other) is None
        call.tool_args["service_data"]["entity_id"].append("light.two")
        with pytest.raises(HomeAssistantError, match="arguments changed"):
            prepared_native_action(call)
    assert prepared_native_action(call) is None


async def test_unexpected_replay_validator_failure_never_redispatches(
    hass, monkeypatch
):
    agent, log, tool, effects = await _first_effect(hass, monkeypatch)
    retry = _call("retry", "effect", {"count": "3", "extra_note": "yes"})
    _retain_calls(log, [retry])
    failure = AsyncMock(side_effect=RuntimeError("validator failed"))
    monkeypatch.setattr(replay, "async_validate_function_arguments", failure)
    with pytest.raises(RuntimeError, match="validator failed"):
        await async_execute_tool_exchange(
            agent,
            log,
            [retry],
            [tool],
            FunctionCallBudget(5),
            None,
            [],
            recovery_state=ToolRecoveryState(enabled=True),
        )
    failure.assert_awaited_once()
    assert effects == [{"count": 3, "extra_note": "yes"}]
    assert (
        sum(getattr(item, "tool_call_id", None) == "retry" for item in log.content) == 1
    )


async def test_unidentifiable_composite_leaf_blocks_only_its_tool(hass):
    config = {"type": "composite", "sequence": [{"type": "rest"}]}
    call = _call("id", "send", {"opaque": object()})
    spec = {"_execution_config": config}
    signature = replay._signature(call, spec, prepared=True)
    assert json.loads(signature) == ["send", None]
    known = _call("other", "send", {"opaque": "known"})
    assert json.loads(replay._signature(known, spec, prepared=True))[1] is not None
    agent = _entity(hass)
    log = SimpleNamespace(conversation_id="pending")
    replay.replay_safety(agent).schemas["pending"] = {signature: spec}
    assert await replay.async_was_unacknowledged_equivalent(agent, log, known)
    unrelated = _call("separate", "read", {"opaque": "known"})
    assert not await replay.async_was_unacknowledged_equivalent(agent, log, unrelated)
    replay.clear_unacknowledged_calls(agent, "pending")
    assert not await replay.async_was_unacknowledged_equivalent(agent, log, known)


@pytest.mark.parametrize("prepared", [False, True])
def test_scheduled_dispatch_without_retained_alias_keeps_exact_input(hass, prepared):
    agent = _entity(hass)
    tool = _tool("later")
    call = _call("provider", "later", {"light": "room"})
    with (
        replay.bind_effect_replay_scope(agent, "thread"),
        validated_function_call(
            call,
            tool["spec"],
            timing=ActionTiming("Europe/Dublin", delay=timedelta(seconds=30)),
        ),
    ):
        replay.record_dispatch(
            agent, call, tool, prepared_arguments=call.tool_args if prepared else None
        )
    assert agent._dispatched_tool_inputs == {id(call): call}
    assert agent._dispatched_tool_signatures[id(call)][0] == replay._signature(call)
    assert call.tool_args == {"light": "room"}


def test_malformed_dispatch_cannot_acquire_a_precise_signature(hass):
    agent = _entity(hass)
    call = SimpleNamespace(id="call", tool_name="unknown", tool_args=None)
    with replay.bind_effect_replay_scope(agent, "thread"):
        replay.record_dispatch(agent, call)
    assert agent._dispatched_tool_inputs[id(call)] is call
    assert id(call) not in agent._dispatched_tool_signatures
    assert id(call) not in agent._read_only_tool_inputs


def test_receipt_overflow_retires_both_validated_aliases_without_allowing_replay(
    hass, monkeypatch
):
    agent = _entity(hass)
    call = _call("id", "action", {"number": 2})
    raw = _call("id", "action", {"number": "2"})
    monkeypatch.setattr(outcomes, "_MAX_RETAINED_EFFECT_RECEIPTS", 1)
    with (
        replay.bind_effect_replay_scope(agent, "thread"),
        validated_function_call(call, {}, retained_tool_input=raw),
        outcomes.execution_attempt(agent, call, {}),
    ):
        for index in range(2):
            outcomes.execution_started(kind="backend", prepared={"row": index})
    for item in [call, raw]:
        assert id(item) not in agent._execution_effect_receipts
        assert id(item) not in agent._execution_tool_outcomes
    with (
        replay.bind_effect_replay_scope(agent, "thread"),
        pytest.raises(HomeAssistantError, match="not acknowledged"),
    ):
        replay.check_effect_replay(agent, "different")
    with replay.bind_effect_replay_scope(agent, "separate"):
        replay.check_effect_replay(agent, "different")


@pytest.mark.parametrize("earlier", ["rejected", "uncertain"])
def test_dispatch_record_limit_never_forgets_unresolved_authority(hass, earlier):
    agent = _entity(hass)
    agent._execution_tool_outcomes = dict.fromkeys(range(4096), earlier)
    agent._dispatched_tool_conversations = {0: "first"}
    current = _call("latest", "action", {})
    with (
        replay.bind_effect_replay_scope(agent, "other"),
        outcomes.execution_attempt(agent, current, {}),
    ):
        outcomes.execution_started(kind="backend", prepared={})
    assert len(agent._execution_tool_outcomes) == 4096
    assert 0 not in agent._execution_tool_outcomes
    assert id(current) in agent._execution_tool_outcomes
    with replay.bind_effect_replay_scope(agent, "first"):
        if earlier == "rejected":
            replay.check_effect_replay(agent, "new")
        else:
            with pytest.raises(HomeAssistantError, match="not acknowledged"):
                replay.check_effect_replay(agent, "new")


@pytest.mark.parametrize("refused", [True, False])
async def test_dispatch_cannot_rebind_preparation_to_another_implementation(
    hass, refused
):
    """A changed implementation cannot consume either a prior plan or a denial."""
    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )

    arguments = {"service": "turn_off", "domain": "light"}
    preparation = (
        native.NativePreparationRefusal(
            "execute_service_single", HomeAssistantError("denied")
        )
        if refused
        else native.PreparedNativePlan(
            native.NativeActionPlan("execute_service_single", None, ()), (), None, None
        )
    )
    with (
        native.native_dispatch_plan(arguments, preparation),
        pytest.raises(HomeAssistantError, match="implementation changed"),
    ):
        await NativeFunction().execute(
            hass, {"name": "execute_service"}, arguments, None, []
        )
    hass.services.async_call.assert_not_called()
