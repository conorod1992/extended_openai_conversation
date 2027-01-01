"""Regression coverage for bounded, completion-aware native HA actions."""

from __future__ import annotations

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses.functions import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.model_payload import (
    prepare_model_function_tools,
)
from custom_components.extended_openai_conversation_responses.resource_limits import (
    MAX_NATIVE_SERVICE_ACTIONS,
)
from homeassistant.exceptions import HomeAssistantError


def _service_action() -> dict[str, object]:
    return {
        "domain": "light",
        "service": "turn_on",
        "service_data": {"entity_id": ["light.living_room"]},
    }


async def test_native_service_waits_for_home_assistant_completion(
    hass, exposed_entities, llm_context
) -> None:
    """Native execute_service must not report success before HA finishes the call."""
    function = NativeFunction()

    result = await function.execute(
        hass,
        {"name": "execute_service"},
        {"list": [_service_action()]},
        llm_context,
        exposed_entities,
    )

    assert result == [{"success": True}]
    hass.services.async_call.assert_awaited_once()
    assert hass.services.async_call.await_args.kwargs["blocking"] is True


async def test_native_service_batch_limit_rejects_before_execution(
    hass, exposed_entities, llm_context
) -> None:
    """One model tool call cannot hide an unbounded number of HA actions."""
    function = NativeFunction()
    actions = [_service_action() for _ in range(MAX_NATIVE_SERVICE_ACTIONS + 1)]

    with pytest.raises(
        HomeAssistantError,
        match=rf"at most {MAX_NATIVE_SERVICE_ACTIONS} actions",
    ):
        await function.execute(
            hass,
            {"name": "execute_service"},
            {"list": actions},
            llm_context,
            exposed_entities,
        )

    hass.services.async_call.assert_not_called()


def test_provider_schema_does_not_invent_native_batch_limit() -> None:
    """Provider preparation must leave an authored native schema unchanged."""
    tool = {
        "spec": {
            "name": "execute_service",
            "description": "Execute Home Assistant services.",
            "parameters": {
                "type": "object",
                "properties": {
                    "list": {
                        "type": "array",
                        "items": {"type": "object"},
                    }
                },
                "required": ["list"],
            },
        },
        "function": {"type": "native", "name": "execute_service"},
    }
    original = deepcopy(tool)

    prepared = prepare_model_function_tools([tool])[0]

    assert tool == original
    assert "maxItems" not in tool["spec"]["parameters"]["properties"]["list"]
    assert prepared["spec"] == original["spec"]


def test_provider_schema_preserves_stricter_native_batch_limit() -> None:
    """Provider preparation must never widen a user's stricter saved constraint."""
    tool = {
        "spec": {
            "name": "execute_service",
            "parameters": {
                "type": "object",
                "properties": {
                    "list": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {"type": "object"},
                    }
                },
            },
        },
        "function": {"type": "native", "name": "execute_service"},
    }

    prepared = prepare_model_function_tools([tool])[0]

    assert prepared["spec"]["parameters"]["properties"]["list"]["maxItems"] == 5


@pytest.mark.parametrize("as_tuple", [False, True])
async def test_native_service_checks_batch_shape_before_normalizing(
    hass, exposed_entities, llm_context, as_tuple
):
    actions = [_service_action()]
    if as_tuple:
        actions = tuple(actions)
    else:
        actions = actions * (MAX_NATIVE_SERVICE_ACTIONS + 1)
        actions[0] = None  # Batch count takes precedence over inspecting a child.
    with pytest.raises(
        HomeAssistantError, match="must be an array" if as_tuple else "at most"
    ):
        await NativeFunction().execute(
            hass,
            {"type": "native", "name": "execute_service"},
            {"list": actions},
            llm_context,
            exposed_entities,
        )
    hass.services.async_call.assert_not_called()


@pytest.mark.parametrize("invalid", [None, [["domain", "light"]], {1: "not a field"}])
async def test_native_service_rejects_malformed_action_at_its_slot(
    hass, exposed_entities, llm_context, invalid
):
    with pytest.raises(
        HomeAssistantError, match="action must be an object with string keys"
    ):
        await NativeFunction().execute(
            hass,
            {"type": "native", "name": "execute_service"},
            {"list": [_service_action(), invalid, _service_action()]},
            llm_context,
            exposed_entities,
        )
    hass.services.async_call.assert_awaited_once()


@pytest.mark.parametrize("field", ["service_data", "data"])
async def test_native_service_rejects_pair_sequences_at_their_action_slot(
    hass, exposed_entities, llm_context, field
):
    invalid = {
        "domain": "light",
        "service": "turn_on",
        field: [["entity_id", ["light.living_room"]]],
    }
    with pytest.raises(HomeAssistantError, match=rf"{field} must be an object"):
        await NativeFunction().execute(
            hass,
            {"type": "native", "name": "execute_service"},
            {"list": [_service_action(), invalid, _service_action()]},
            llm_context,
            exposed_entities,
        )
    hass.services.async_call.assert_awaited_once()


@pytest.mark.parametrize(
    "arguments",
    [
        {"message": "Dinner", "whole_home": "false"},
        {"message": "Dinner", "whole_home": 1},
        {"message": ["Dinner"], "whole_home": True},
        {"message": "Dinner", "destination": ["Kitchen"]},
        {"message": "Dinner", "destination": "  "},
        {"message": "Dinner", "whole_home": True, "destination": "Kitchen"},
    ],
)
async def test_native_broadcast_rejects_malformed_input_before_manager(
    hass, monkeypatch, arguments
):
    from unittest.mock import AsyncMock

    from custom_components.extended_openai_conversation_responses.functions import (
        native,
    )

    manager = AsyncMock()
    monkeypatch.setattr(native, "async_get_intercom", manager)
    with pytest.raises(HomeAssistantError, match="Broadcast"):
        await NativeFunction().execute(
            hass, {"type": "native", "name": "send_broadcast"}, arguments, None, []
        )
    manager.assert_not_awaited()


@pytest.mark.parametrize("replay", [False, True])
def test_native_batch_envelope_is_required_for_dispatch_and_replay(replay):
    from custom_components.extended_openai_conversation_responses.execution_arguments import (
        prepare_execution_arguments,
    )

    config = {"type": "native", "name": "execute_service"}
    actions = [_service_action()]
    # A list of actions must not be interpreted as the enclosing tool arguments.
    with pytest.raises(HomeAssistantError, match="input must be an object"):
        prepare_execution_arguments(config, actions, replay=replay)
    prepared = prepare_execution_arguments(config, {"list": actions}, replay=replay)
    assert len(prepared["list"]) == 1
    assert prepared["list"][0]["domain"] == actions[0]["domain"]


@pytest.mark.asyncio
async def test_native_object_shortcut_requires_unrestricted_schema_and_no_projection(
    hass, monkeypatch
):
    from custom_components.extended_openai_conversation_responses import (
        native_action_plan as plan,
    )

    calls = []

    def check(schema, instance, queries):
        calls.append((schema, queries))
        raise OSError("validation unavailable")

    monkeypatch.setattr(plan, "match_native_schema_keys", check)
    schema = {"type": "object", "additionalProperties": True}
    action = _service_action()

    async def prepare(parameters, arguments):
        return await plan._async_without_authored_inputs(
            hass, "execute_service_single", arguments, parameters, arguments
        )

    assert await prepare(schema, action) is action
    assert not calls
    for parameters, arguments in (
        ({**schema, "required": ["confirmation"]}, action),
        ({**schema, "additionalProperties": False}, action),
        (schema, {**action, "extra": 1}),
    ):
        with pytest.raises(plan.FunctionValidationInfrastructureError):
            await prepare(parameters, arguments)
    with pytest.raises(plan.FunctionValidationInfrastructureError):
        await plan._async_without_authored_inputs(
            hass, "execute_service_single", action, schema, None
        )
    assert len(calls) == 4
    assert calls[2][1] == {(): {"extra"}}
