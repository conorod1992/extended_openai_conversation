"""Backward-compatibility coverage for configured Function Tool schemas."""

from __future__ import annotations

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    validate_function_arguments,
    validate_function_schema,
    validate_strict_function_schema,
)
from custom_components.extended_openai_conversation_responses.model_payload import (
    prepare_model_function_tools,
)
from homeassistant.exceptions import HomeAssistantError


def _native_tool(parameters: dict) -> dict:
    return {
        "spec": {
            "name": "legacy_schema_tool",
            "description": "Tool created by an older integration release",
            "parameters": parameters,
        },
        "function": {"type": "native", "name": "execute_service"},
    }


def _configured(parameters: dict) -> dict:
    return validate_function_tools([_native_tool(parameters)])[0]


def test_strict_schema_rejects_an_explicit_empty_nested_any_of() -> None:
    parameters = {
        "type": "object",
        "properties": {"choice": {"anyOf": []}},
        "required": ["choice"],
        "additionalProperties": False,
    }
    with pytest.raises(HomeAssistantError, match=r"anyOf.*non-empty"):
        validate_strict_function_schema(parameters)


@pytest.mark.parametrize(
    ("child", "reason"),
    [
        (False, "must be an object"),
        ({"type": "string", "enum": "tea"}, r"enum.*must be a list"),
        ({"type": "array"}, r"items.*is required"),
        (
            {"type": "object", "additionalProperties": False, "properties": []},
            r"properties.*must be an object",
        ),
        (
            {"type": "object", "additionalProperties": False, "required": "name"},
            r"required.*property names",
        ),
        ({"$defs": []}, r"\$defs.*must be an object"),
        ({"$defs": {1: {"type": "string"}}}, r"names must be strings"),
        ({"$ref": "https://schema.example/reference"}, r"\$ref must be a local"),
        ({"$ref": "#/$defs/missing"}, r"does not resolve to a schema"),
    ],
)
def test_strict_provider_preflight_rejects_invalid_saved_property_contract(
    child, reason
):
    root = {
        "type": "object",
        "properties": {"filter": child},
        "required": ["filter"],
        "additionalProperties": False,
    }
    with pytest.raises(HomeAssistantError, match=reason):
        validate_strict_function_schema(root)


def test_strict_provider_preflight_bounds_schema_walk_before_reference_expansion():
    child = {"type": "string"}
    for _ in range(65):
        child = {"anyOf": [child]}
    schema = {
        "type": "object",
        "properties": {"filter": child},
        "required": ["filter"],
        "additionalProperties": False,
    }
    with pytest.raises(HomeAssistantError, match=r"strict schema.*deeply nested"):
        validate_strict_function_schema(schema)


def test_schema_numeric_bound_too_large_for_float_is_reported_as_invalid_schema():
    parameters = {
        "type": "object",
        "properties": {"quantity": {"type": "integer", "minimum": 10**400}},
    }
    with pytest.raises(HomeAssistantError, match="minimum.*must be a finite number"):
        validate_function_schema(parameters)


def test_enum_names_annotation_is_accepted_preserved_and_non_semantic() -> None:
    """Previously accepted enumNames metadata must not invalidate a saved tool."""
    parameters = {
        "type": "object",
        "properties": {
            "phone": {
                "type": "string",
                "enum": ["mobile", "home"],
                "enumNames": ["Mobile phone", "Home phone"],
            }
        },
        "required": ["phone"],
        "additionalProperties": False,
    }

    configured = _configured(parameters)

    assert configured["spec"]["parameters"] == parameters
    assert prepare_model_function_tools([configured])[0]["spec"]["parameters"] == parameters
    assert validate_function_arguments(configured["spec"], {"phone": "mobile"}) == {
        "phone": "mobile"
    }

    with pytest.raises(HomeAssistantError, match="must be one of its choices"):
        validate_function_arguments(configured["spec"], {"phone": "work"})


def test_safe_annotations_are_accepted_recursively_and_preserved() -> None:
    """Descriptive JSON Schema metadata must not make an otherwise safe tool invalid."""
    parameters = {
        "type": "object",
        "title": "Date range",
        "description": "Query one inclusive date range",
        "examples": [{"start": "2026-09-01", "end": "2026-09-30"}],
        "deprecated": False,
        "readOnly": False,
        "writeOnly": False,
        "$comment": "Metadata only",
        "properties": {
            "start": {
                "type": "string",
                "title": "Start date",
                "format": "date",
                "default": "2026-09-01",
                "example": "2026-09-01",
                "markdownDescription": "Inclusive **start** date",
                "x-ui-order": 1,
            },
            "end": {
                "type": "string",
                "format": "date",
                "contentEncoding": "identity",
                "contentMediaType": "text/plain",
                "contentSchema": {"type": "string"},
                "enumDescriptions": ["End of the range"],
                "markdownEnumDescriptions": ["End of the **range**"],
                "x-home-assistant-hint": {"kind": "date"},
            },
        },
        "required": ["start", "end"],
        "additionalProperties": False,
    }

    configured = _configured(parameters)

    assert configured["spec"]["parameters"] == parameters
    assert prepare_model_function_tools([configured])[0]["spec"]["parameters"] == parameters
    assert validate_function_schema(parameters) == ()


def test_format_is_annotation_only_for_local_argument_validation() -> None:
    """format must be preserved without pretending the local validator asserts it."""
    parameters = {
        "type": "object",
        "properties": {
            "start": {"type": "string", "format": "date"},
            "end": {"type": "string", "format": "date"},
        },
        "required": ["start", "end"],
    }
    configured = _configured(parameters)

    assert validate_function_arguments(
        configured["spec"], {"start": "not-a-date", "end": "also-not-a-date"}
    ) == {"start": "not-a-date", "end": "also-not-a-date"}


def test_enum_names_is_allowed_recursively() -> None:
    """Compatibility annotations remain valid at nested schema nodes."""
    parameters = {
        "type": "object",
        "properties": {
            "contacts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "phone": {
                            "type": "string",
                            "enum": ["mobile", "home"],
                            "enumNames": ["Mobile phone", "Home phone"],
                        }
                    },
                    "required": ["phone"],
                    "additionalProperties": False,
                },
            }
        },
        "additionalProperties": False,
    }

    assert _configured(parameters)["spec"]["parameters"] == parameters


def test_x_prefixed_extension_metadata_is_annotation_only() -> None:
    """Explicitly namespaced extension metadata may coexist with enforced constraints."""
    parameters = {
        "type": "object",
        "x-editor": {"collapsed": False},
        "properties": {
            "phone": {
                "type": "string",
                "x-display-names": ["Mobile phone", "Home phone"],
                "minLength": 2,
            }
        },
    }
    configured = _configured(parameters)

    assert configured["spec"]["parameters"] == parameters
    assert validate_function_schema(parameters) == ()
    with pytest.raises(HomeAssistantError, match="at least 2 characters"):
        validate_function_arguments(configured["spec"], {"phone": "x"})


def test_unrecognized_unscoped_keyword_warns_but_remains_usable() -> None:
    """Unknown vocabulary should not brick an otherwise usable Function Tool."""
    parameters = {
        "type": "object",
        "properties": {
            "phone": {"type": "string", "mysteryConstraint": True},
        },
    }

    warnings = validate_function_schema(parameters)
    configured = _configured(parameters)

    assert len(warnings) == 1
    assert "mysteryConstraint" in warnings[0]
    assert "does not recognize" in warnings[0]
    assert configured["spec"]["parameters"] == parameters
    assert prepare_model_function_tools([configured])[0]["spec"]["parameters"] == parameters
    assert validate_function_arguments(configured["spec"], {"phone": "work"}) == {
        "phone": "work"
    }


@pytest.mark.parametrize(
    "keyword,value",
    [
        ("oneOf", [{"const": "mobile"}, {"const": "home"}]),
        ("anyOf", [{"type": "string"}, {"type": "null"}]),
        ("allOf", [{"type": "string"}]),
        ("not", {"const": "forbidden"}),
        ("if", {"properties": {"kind": {"const": "a"}}}),
        ("dependentRequired", {"credit_card": ["billing_address"]}),
        ("patternProperties", {"^x-": {"type": "string"}}),
        ("contains", {"type": "string"}),
        ("multipleOf", 5),
        ("$ref", "#/$defs/value"),
        ("$schema", "https://json-schema.org/draft/2020-12/schema"),
    ],
)
def test_unsupported_semantic_keywords_warn_and_are_preserved(
    keyword: str, value: object
) -> None:
    """Unsupported semantics remain provider-visible without blocking configuration."""
    child = {"type": "string", keyword: value}
    if keyword in {"dependentRequired", "patternProperties"}:
        child = {"type": "object", keyword: value}
    elif keyword == "contains":
        child = {"type": "array", keyword: value}
    elif keyword == "multipleOf":
        child = {"type": "integer", keyword: value}
    parameters = {
        "type": "object",
        "properties": {"value": child},
    }

    warnings = validate_function_schema(parameters)
    configured = _configured(parameters)

    assert len(warnings) == 1
    assert keyword in warnings[0]
    assert "does not validate" in warnings[0]
    assert configured["spec"]["parameters"] == parameters
    assert prepare_model_function_tools([configured])[0]["spec"]["parameters"] == parameters


def test_malformed_supported_schema_still_fails_closed() -> None:
    """Relaxed compatibility must not hide errors in semantics we do enforce."""
    parameters = {
        "type": "object",
        "properties": {"phone": {"type": "string", "minLength": -1}},
    }

    with pytest.raises(AgentConfigError, match="non-negative integer"):
        validate_function_tools([_native_tool(parameters)])


def test_supported_constraints_still_reject_invalid_arguments() -> None:
    """Warnings for unsupported vocabulary must not weaken supported assertions."""
    parameters = {
        "type": "object",
        "properties": {
            "amount": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "multipleOf": 2,
            }
        },
        "required": ["amount"],
    }
    configured = _configured(parameters)

    with pytest.raises(HomeAssistantError, match="at most 10"):
        validate_function_arguments(configured["spec"], {"amount": 12})


@pytest.mark.parametrize(
    ("schema", "keyword"),
    [
        ({"type": None}, "type"),
        ({"type": "array", "uniqueItems": None}, "uniqueItems"),
        ({"type": "array", "items": None}, "items"),
        ({"type": "string", "pattern": None}, "pattern"),
        ({"type": "string", "minLength": None}, "minLength"),
        ({"enum": None}, "enum"),
    ],
)
def test_explicit_null_assertions_are_invalid(schema, keyword):
    parameters = {"type": "object", "properties": {"value": schema}}
    with pytest.raises(AgentConfigError, match=keyword):
        _configured(parameters)


def test_explicit_null_strict_is_invalid_and_null_values_are_valid():
    parameters = {
        "type": "object",
        "properties": {
            "value": {
                "type": ["string", "null"],
                "enum": [None],
                "const": None,
                "default": None,
                "example": None,
            }
        },
    }
    tool = _configured(parameters)
    assert validate_function_arguments(tool["spec"], {"value": None}) == {"value": None}
    tool["spec"]["strict"] = None
    with pytest.raises(AgentConfigError, match=r"strict.*boolean"):
        validate_function_tools([tool])


@pytest.mark.parametrize("keyword", ["anyOf", "$defs", "definitions"])
def test_strict_traverses_supported_constraints_in_schema_children(keyword):
    nested = {"type": "string", "minLength": 5, "maxLength": 2}
    choice = {keyword: [nested] if keyword == "anyOf" else {"item": nested}}
    parameters = {
        "type": "object",
        "properties": {"value": choice},
        "required": ["value"],
        "additionalProperties": False,
    }
    tool = _native_tool(parameters)
    # Compatibility mode preserves provider-only vocabulary.
    validate_function_tools([tool])
    tool["spec"]["strict"] = True
    with pytest.raises(AgentConfigError, match=r"minLength.*maxLength"):
        validate_function_tools([tool])


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "minimum": 1, "exclusiveMinimum": 4, "maximum": 4},
        {"type": "integer", "minimum": 1, "exclusiveMaximum": 2, "exclusiveMinimum": 1},
        {"type": "object", "required": ["x"], "additionalProperties": False},
        {"type": "object", "required": ["x"], "maxProperties": 0},
    ],
)
def test_contradictory_supported_constraints_are_rejected(schema):
    with pytest.raises(AgentConfigError, match=r"bound|required"):
        _configured({"properties": {"value": schema}})
