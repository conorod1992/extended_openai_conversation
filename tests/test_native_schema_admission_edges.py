"""Check persisted Function and structured AI Task schema boundaries."""

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    ai_task,
    function_execution,
)
from homeassistant.exceptions import HomeAssistantError


def test_strict_provider_requires_an_object_at_the_schema_root():
    with pytest.raises(
        HomeAssistantError, match=r"strict parameters\.type must be object"
    ):
        function_execution.validate_strict_function_schema(
            {"type": "array", "items": {"type": "string"}}
        )


def test_explicit_null_type_is_invalid_an_implicit_type_is_inferred():
    with pytest.raises(HomeAssistantError, match="type must name a JSON type"):
        function_execution.inferred_schema_type({"type": None})
    assert (
        function_execution.inferred_schema_type({"properties": {"a": {}}}) == "object"
    )


@pytest.mark.parametrize(
    ("parameters", "message"),
    [
        (
            {"properties": [], "patternProperties": {"^count$": {"type": "integer"}}},
            "properties must be an object",
        ),
        (
            {"patternProperties": {1: {}}},
            "patternProperties must be an object with string keys",
        ),
    ],
)
def test_malformed_object_key_schema_cannot_describe_replay_identity(
    parameters, message
):
    with pytest.raises(HomeAssistantError, match=message):
        function_execution.patterned_object_keys(
            {"count": 2},
            {"type": "object", "additionalProperties": False, **parameters},
        )


def test_standalone_structured_response_omits_null_for_optional_nonnullable_field():
    schema = {"type": "object", "properties": {"label": {"type": "string"}}}
    assert (
        ai_task.parse_ai_task_structured_response(
            '{"label":null}', original_schema=schema
        )
        == {}
    )
    assert ai_task.parse_ai_task_structured_response(
        '{"label":"fixture"}', original_schema=schema
    ) == {"label": "fixture"}


def test_caller_null_plan_ignores_nonliteral_property_markers():
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    caller = vol.Schema({vol.Optional("name"): str, int: str})
    assert (
        ai_task.parse_ai_task_structured_response(
            '{"name":null}', caller, original_schema=schema
        )
        == {}
    )
