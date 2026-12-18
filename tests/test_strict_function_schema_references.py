"""Verify strict Function Tool references in both provider shapes."""

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    validate_strict_function_schema,
)
from custom_components.extended_openai_conversation_responses.request import (
    format_function_tools,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    ("reference", "valid"),
    [
        ("#/$defs/room%20name", True),
        ("#/properties/either/anyOf/1", True),
        ("#/$defs/room%2Gname", False),
        ("#/$defs/room~2name", False),
        ("#/properties/either/anyOf/2", False),
        ("#/properties/either/anyOf/01", False),
        ("#/$defs/missing", False),
        ("other.json#/$defs/room%20name", False),
    ],
)
def test_strict_schema_resolves_only_valid_local_pointers(reference, valid):
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "either": {"anyOf": [{"type": "integer"}, {"type": "string"}]},
            "target": {"$ref": reference},
        },
        "required": ["either", "target"],
        "$defs": {"room name": {"type": "string"}, "room~2name": {"type": "string"}},
    }
    if not valid:
        with pytest.raises(HomeAssistantError, match=r"strict \$ref"):
            validate_strict_function_schema(schema)
        return
    validate_strict_function_schema(schema)
    for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS):
        (wire,) = format_function_tools(
            [
                {
                    "spec": {
                        "name": "lookup",
                        "description": "Look up a room",
                        "strict": True,
                        "parameters": schema,
                    },
                }
            ],
            api,
        )
        if api == API_MODE_CHAT_COMPLETIONS:
            wire = wire["function"]
        assert wire["strict"] is True
        assert wire["parameters"] == schema


def test_timing_field_discovery_respects_resource_scope_and_reference_cycles():
    from custom_components.extended_openai_conversation_responses.schema_references import (
        unconditional_schema_nodes,
    )

    nested = {
        "$id": "device",
        "$defs": {"fields": {"properties": {"delay": {}}}},
        "allOf": [{"$ref": "#/$defs/fields"}, {"$ref": "#"}],
    }
    schema = {
        "$defs": {
            "fields": {"properties": {"schedule_at": {}}},
            "elsewhere": {"$id": "other", "properties": {"local_time": {}}},
            "opaque": True,
        },
        "allOf": [
            nested,
            {"$ref": "#/$defs/elsewhere"},
            {"$ref": "#/$defs/opaque"},
            {"$ref": "#/$defs/missing"},
        ],
    }
    nodes = list(unconditional_schema_nodes(schema))
    # A pointer crossing an $id boundary cannot prove the caller owns the field.
    assert [key for node in nodes for key in node.get("properties", {})] == ["delay"]
    assert sum(node is nested for node in nodes) == 1


def test_timing_field_discovery_stops_at_its_work_limit():
    from custom_components.extended_openai_conversation_responses.schema_references import (
        unconditional_schema_nodes,
    )

    node = {"required": ["delay"]}
    for _ in range(1024):
        node = {"allOf": [node]}
    # Unexamined descendants must not be used as evidence of a business field.
    assert not any("required" in part for part in unconditional_schema_nodes(node))
