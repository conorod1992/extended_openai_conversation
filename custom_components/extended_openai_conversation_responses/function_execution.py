"""Shared configured-function argument validation."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import logging
import math
import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

from .exceptions import (
    EffectOutcomeUnknown,
    EffectReplayBlocked,
    FunctionValidationInfrastructureError,
)
from .function_tool_recovery import strict_execution_failures_enabled
from .ha_tool_result_compat import BackendExecutionFailure
from .schema_references import local_pointer_parts, resolve_pointer

if TYPE_CHECKING:
    from .action_timing import ActionTiming
    from .native_action_plan import NativePreparation

_LOGGER = logging.getLogger(__name__)

_PROPAGATE_EXECUTION_ERRORS: ContextVar[bool] = ContextVar(
    "extended_openai_propagate_function_execution_errors", default=False
)


@contextmanager
def propagate_function_execution_errors() -> Iterator[None]:
    """Keep execution failures separate from returned business data in scripts."""
    token = _PROPAGATE_EXECUTION_ERRORS.set(True)
    try:
        yield
    finally:
        _PROPAGATE_EXECUTION_ERRORS.reset(token)


def function_execution_errors_propagate() -> bool:
    """Return whether this caller requires execution errors to remain exceptions."""
    return _PROPAGATE_EXECUTION_ERRORS.get()


def backend_failure(
    message: str, cause: Exception | None = None
) -> BackendExecutionFailure:
    """Report a backend-owned failure without interpreting returned business data."""
    if isinstance(cause, (EffectOutcomeUnknown, EffectReplayBlocked)):
        raise cause
    if function_execution_errors_propagate() or strict_execution_failures_enabled():
        if isinstance(cause, HomeAssistantError):
            raise cause
        raise HomeAssistantError(message) from cause
    return BackendExecutionFailure(error=message)


_JSON_TYPES = {"array", "boolean", "integer", "null", "number", "object", "string"}
_OBJECT_KEYWORDS = {
    "properties",
    "required",
    "additionalProperties",
    "minProperties",
    "maxProperties",
}
_ARRAY_KEYWORDS = {"items", "minItems", "maxItems", "uniqueItems"}
_STRING_KEYWORDS = {"minLength", "maxLength", "pattern"}
_NUMBER_KEYWORDS = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"}
_COMMON_ASSERTION_KEYWORDS = {"type", "enum", "const"}
_SAFE_SCHEMA_ANNOTATIONS = {
    # JSON Schema 2020-12 metadata / annotation vocabularies.
    "title",
    "description",
    "default",
    "deprecated",
    "readOnly",
    "writeOnly",
    "examples",
    "format",
    "contentEncoding",
    "contentMediaType",
    "contentSchema",
    "$comment",
    # Widely used UI-only compatibility metadata seen in older Function Tools.
    "example",
    "enumNames",
    "enumDescriptions",
    "markdownDescription",
    "markdownEnumDescriptions",
}
_UNSUPPORTED_SEMANTIC_SCHEMA_KEYWORDS = {
    # Composition / conditional application.
    "allOf",
    "anyOf",
    "oneOf",
    "not",
    "if",
    "then",
    "else",
    # Object/array assertions or applicators not enforced locally.
    "dependentRequired",
    "dependentSchemas",
    "dependencies",
    "propertyNames",
    "patternProperties",
    "unevaluatedProperties",
    "prefixItems",
    "additionalItems",
    "contains",
    "minContains",
    "maxContains",
    "unevaluatedItems",
    "multipleOf",
    # Reference/dialect semantics would require full schema resolution.
    "$ref",
    "$dynamicRef",
    "$recursiveRef",
    "$defs",
    "definitions",
    "$schema",
    "$vocabulary",
    "$id",
    "id",
    "$anchor",
    "$dynamicAnchor",
    "$recursiveAnchor",
}
_SUPPORTED_SCHEMA_KEYWORDS = (
    _COMMON_ASSERTION_KEYWORDS
    | _OBJECT_KEYWORDS
    | _ARRAY_KEYWORDS
    | _STRING_KEYWORDS
    | _NUMBER_KEYWORDS
    | _SAFE_SCHEMA_ANNOTATIONS
)
_LEGACY_DELAY_FIELDS = frozenset({"hours", "minutes", "seconds"})


def validate_provider_spec(spec: Mapping[str, Any], path: str = "spec") -> None:
    """Require JSON values in provider metadata, independently of schema vocabulary.

    YAML dates/sets and non-finite numbers are useful in backend payloads, but
    cannot travel in a provider's JSON schema. Inspect annotations and unknown
    keywords too, without coercing them or echoing their potentially large values.
    """
    ancestors: set[int] = set()

    def visit(value: Any, location: str) -> None:
        if isinstance(value, (dict, list)):
            if id(value) in ancestors:
                raise _schema_error(f"{location} contains a cyclic value")
            ancestors.add(id(value))
            try:
                if isinstance(value, dict):
                    for key, child in value.items():
                        if not isinstance(key, str):
                            raise _schema_error(f"{location} must have string keys")
                        visit(key, f"{location} [key]")
                        visit(child, f"{location}.{key}")
                else:
                    for index, child in enumerate(value):
                        visit(child, f"{location}[{index}]")
            finally:
                ancestors.remove(id(value))
        elif isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError as err:
                raise _schema_error(f"{location} must be valid Unicode") from err
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise _schema_error(f"{location} must be a finite JSON number")
        elif value is not None and not isinstance(value, (bool, int)):
            raise _schema_error(
                f"{location} must be a JSON value (got {type(value).__name__})"
            )

    visit(spec, path)


def validate_function_schema(schema: Mapping[str, Any]) -> tuple[str, ...]:
    """Validate enforceable schema structure and report compatibility warnings.

    Extended OpenAI treats local schema validation as defence in depth rather than a
    requirement to reproduce the provider's complete JSON Schema implementation.
    Assertions understood locally are validated and enforced. Annotation metadata is
    accepted silently. Unknown or unsupported semantic vocabulary is preserved and
    reported as a warning instead of making an otherwise usable Function Tool invalid.
    """
    if not isinstance(schema, Mapping):
        raise _schema_error("parameters must be an object schema")
    warnings: list[str] = []
    _validate_schema_node("parameters", schema, warnings)
    root_type = schema.get("type")
    if root_type is not None and root_type != "object":
        raise _schema_error("function parameters must describe an object")
    for warning in warnings:
        _LOGGER.warning(
            "Function Tool schema uses a feature Extended OpenAI cannot validate "
            "locally. Review the tool schema in Extended OpenAI > Capabilities > Function Tools. "
            "Compatibility detail: %s",
            warning,
        )
    return tuple(warnings)


def validate_strict_function_schema(schema: Mapping[str, Any]) -> None:
    """Reject provider-invalid strict object schemas at configuration time."""
    if schema.get("type") != "object":
        raise _schema_error("strict parameters.type must be object")
    if "anyOf" in schema:
        raise _schema_error("strict parameters must not use anyOf at the root")
    unsupported = _UNSUPPORTED_SEMANTIC_SCHEMA_KEYWORDS - {
        "anyOf",
        "$ref",
        "$defs",
        "definitions",
        "$schema",
        "multipleOf",
    }
    property_count = enum_count = string_size = 0
    definitions: list[Mapping[str, Any]] = []

    def visit(node: Any, path: str, depth: int = 0) -> None:
        nonlocal property_count, enum_count, string_size
        if not isinstance(node, Mapping):
            raise _schema_error(f"strict schema at `{path}` must be an object")
        if depth > 64:
            raise _schema_error(f"strict schema at `{path}` is too deeply nested")
        choices = node.get("enum", [])
        if not isinstance(choices, list):
            raise _schema_error(f"strict `{path}.enum` must be a list")
        enum_count += len(choices)
        enum_size = sum(len(item) for item in choices if isinstance(item, str))
        string_size += enum_size
        if len(choices) > 250 and enum_size > 15_000:
            raise _schema_error(f"strict `{path}.enum` exceeds 15000 characters")
        if isinstance(node.get("const"), str):
            string_size += len(node["const"])
        rejected = unsupported.intersection(node)
        if rejected:
            keyword = sorted(rejected)[0]
            raise _schema_error(f"strict `{path}.{keyword}` is not supported")
        types = node.get("type", [])
        types = [types] if isinstance(types, str) else types
        if not isinstance(types, list) or not all(
            isinstance(item, str) and item in _JSON_TYPES for item in types
        ):
            raise _schema_error(f"strict `{path}.type` must name valid JSON types")
        if "object" in types or "properties" in node:
            if node.get("additionalProperties") is not False:
                raise _schema_error(
                    f"strict `{path}.additionalProperties` must be false"
                )
            properties = node.get("properties", {})
            required = node.get("required", [])
            if not isinstance(properties, Mapping):
                raise _schema_error(f"strict `{path}.properties` must be an object")
            if not isinstance(required, list) or not all(
                isinstance(item, str) for item in required
            ):
                raise _schema_error(
                    f"strict `{path}.required` must be a list of property names"
                )
            if set(required) != set(properties):
                raise _schema_error(
                    f"strict `{path}.required` must include every property"
                )
        if "array" in types and "items" not in node:
            raise _schema_error(f"strict `{path}.items` is required")
        for keyword in ("properties", "$defs", "definitions"):
            children = node.get(keyword, {})
            if not isinstance(children, Mapping):
                raise _schema_error(f"strict `{path}.{keyword}` must be an object")
            for name, child in children.items():
                if not isinstance(name, str):
                    raise _schema_error(
                        f"strict `{path}.{keyword}` names must be strings"
                    )
                string_size += len(name)
                if keyword == "properties":
                    property_count += 1
                else:
                    definitions.append(child)
                visit(child, f"{path}.{keyword}.{name}", depth + 1)
        if "items" in node:
            visit(node["items"], f"{path}.items", depth + 1)
        _validate_schema_node(path, node, [], descend=False)
        if "anyOf" in node:
            children = node["anyOf"]
            if not isinstance(children, list) or not children:
                raise _schema_error(
                    f"strict `{path}.anyOf` must be a non-empty list of schemas"
                )
            for index, child in enumerate(children):
                visit(child, f"{path}.anyOf[{index}]", depth + 1)

    visit(schema, "parameters")
    if property_count > 5000:
        raise _schema_error("strict schema exceeds 5000 object properties")
    if enum_count > 1000:
        raise _schema_error("strict schema exceeds 1000 enum values")
    if string_size > 120_000:
        raise _schema_error(
            "strict schema exceeds 120000 characters in names and values"
        )

    def resolve_reference(reference: Any) -> Mapping[str, Any]:
        try:
            parts = local_pointer_parts(reference)
        except ValueError as err:
            raise _schema_error("strict $ref must be a local schema reference") from err
        try:
            target = resolve_pointer(schema, parts)
        except KeyError, IndexError, TypeError, ValueError:
            target = None
        if not isinstance(target, Mapping):
            raise _schema_error(
                f"strict $ref `{reference}` does not resolve to a schema"
            )
        return target

    seen_depth: dict[int, int] = {}

    def check_nesting(
        node: Mapping[str, Any], level: int, ancestors: frozenset[int]
    ) -> None:
        identity = id(node)
        # Recursive schemas are supported. Check finite paths, not repeated
        # expansion of a back-reference; count shared definitions only once above.
        if identity in ancestors or seen_depth.get(identity, -1) >= level:
            return
        seen_depth[identity] = level
        types = node.get("type", [])
        types = [types] if isinstance(types, str) else types
        level += int(
            bool({"object", "array"}.intersection(types)) or "properties" in node
        )
        if level > 10:
            raise _schema_error("strict schema exceeds 10 levels of nesting")
        ancestors = ancestors | {identity}
        if "$ref" in node:
            check_nesting(resolve_reference(node["$ref"]), level, ancestors)
        for child in node.get("properties", {}).values():
            check_nesting(child, level, ancestors)
        if "items" in node:
            check_nesting(node["items"], level, ancestors)
        for child in node.get("anyOf", []):
            check_nesting(child, level, ancestors)

    check_nesting(schema, 0, frozenset())
    for definition in definitions:
        check_nesting(definition, 0, frozenset())


def _validate_schema_node(
    path: str, schema: Mapping[str, Any], warnings: list[str], *, descend: bool = True
) -> None:
    """Validate one schema node recursively without validating a concrete value."""
    unknown = {
        keyword
        for keyword in schema
        if keyword not in _SUPPORTED_SCHEMA_KEYWORDS
        and not (isinstance(keyword, str) and keyword.startswith("x-"))
    }
    unsupported_semantic = unknown.intersection(_UNSUPPORTED_SEMANTIC_SCHEMA_KEYWORDS)
    if unsupported_semantic:
        warnings.append(
            "Extended OpenAI does not validate "
            f"{', '.join(sorted(unsupported_semantic))} locally at `{path}`; "
            "the schema is preserved and passed to the model/provider unchanged"
        )
    unrecognized = unknown - unsupported_semantic
    if unrecognized:
        warnings.append(
            "Extended OpenAI does not recognize "
            f"{', '.join(sorted(unrecognized))} at `{path}`; the schema is preserved "
            "and passed to the model/provider unchanged"
        )

    description = schema.get("description")
    if description is not None and not isinstance(description, str):
        raise _schema_error(f"description at `{path}` must be a string")

    expected = schema.get("type")
    if "type" not in schema:
        object_hint = bool(_OBJECT_KEYWORDS.intersection(schema))
        array_hint = bool(_ARRAY_KEYWORDS.intersection(schema))
        if object_hint and array_hint:
            raise _schema_error(f"schema at `{path}` mixes object and array keywords")
        expected_types = (
            {"object"} if object_hint else {"array"} if array_hint else set()
        )
    elif isinstance(expected, str):
        if expected not in _JSON_TYPES:
            raise _schema_error(f"unsupported type `{expected}` at `{path}`")
        expected_types = {expected}
    elif (
        isinstance(expected, list)
        and expected
        and all(isinstance(item, str) and item in _JSON_TYPES for item in expected)
    ):
        expected_types = set(expected)
    else:
        raise _schema_error(
            f"type at `{path}` must be a JSON type or non-empty list of JSON types"
        )

    for keywords, supported_types, label in (
        (_OBJECT_KEYWORDS, {"object"}, "object"),
        (_ARRAY_KEYWORDS, {"array"}, "array"),
        (_STRING_KEYWORDS, {"string"}, "string"),
        (_NUMBER_KEYWORDS, {"number", "integer"}, "numeric"),
    ):
        used = keywords.intersection(schema)
        if used and not expected_types.intersection(supported_types):
            raise _schema_error(
                f"{', '.join(sorted(used))} at `{path}` requires a {label} schema"
            )

    choices = schema.get("enum")
    if "enum" in schema and not isinstance(choices, list):
        raise _schema_error(f"enum at `{path}` must be a list")

    if "object" in expected_types:
        properties = schema.get("properties", {})
        if not isinstance(properties, Mapping):
            raise _schema_error(f"properties at `{path}` must be an object")
        for name, child_schema in properties.items():
            if not isinstance(name, str):
                raise _schema_error(f"property names at `{path}` must be strings")
            if not isinstance(child_schema, Mapping):
                raise _schema_error(
                    f"schema for `{_field_name(path, name)}` must be an object"
                )
            if descend:
                _validate_schema_node(_field_name(path, name), child_schema, warnings)

        required = schema.get("required", [])
        if not isinstance(required, list) or not all(
            isinstance(item, str) for item in required
        ):
            raise _schema_error(
                f"required at `{path}` must be a list of property names"
            )
        if len(required) != len(set(required)):
            raise _schema_error(f"required at `{path}` contains duplicate names")

        additional = schema.get("additionalProperties", True)
        if not isinstance(additional, (bool, Mapping)):
            raise _schema_error(
                f"additionalProperties at `{path}` must be boolean or an object schema"
            )
        if descend and isinstance(additional, Mapping):
            _validate_schema_node(f"{path}.additionalProperties", additional, warnings)
        _validate_schema_length_bounds(schema, path, "minProperties", "maxProperties")
        if (
            additional is False
            and not schema.get("patternProperties")
            and set(required) - properties.keys()
        ):
            raise _schema_error(
                f"required names at `{path}` must be declared when additionalProperties is false"
            )
        if "maxProperties" in schema and len(required) > schema["maxProperties"]:
            raise _schema_error(f"required names at `{path}` exceed maxProperties")

    if "array" in expected_types:
        items = schema.get("items")
        if "items" in schema:
            if not isinstance(items, Mapping):
                raise _schema_error(f"items at `{path}` must be an object schema")
            if descend:
                _validate_schema_node(f"{path}.items", items, warnings)
        if "uniqueItems" in schema and not isinstance(schema["uniqueItems"], bool):
            raise _schema_error(f"uniqueItems at `{path}` must be boolean")
        _validate_schema_length_bounds(schema, path, "minItems", "maxItems")

    if "string" in expected_types:
        _validate_schema_length_bounds(schema, path, "minLength", "maxLength")
        pattern = schema.get("pattern")
        if "pattern" in schema:
            if not isinstance(pattern, str):
                raise _schema_error(f"pattern at `{path}` must be a string")
            try:
                re.compile(pattern)
            except (re.error, OverflowError, RecursionError) as err:
                raise _schema_error(f"invalid pattern at `{path}`: {err}") from err

    if expected_types.intersection({"number", "integer"}):
        for keyword in _NUMBER_KEYWORDS:
            if keyword not in schema:
                continue
            limit = schema[keyword]
            try:
                finite = (
                    not isinstance(limit, bool)
                    and isinstance(limit, (int, float))
                    and math.isfinite(limit)
                )
            except OverflowError:
                finite = False
            if not finite:
                raise _schema_error(f"{keyword} at `{path}` must be a finite number")
        _validate_numeric_bound_order(
            schema, path, integer_only="number" not in expected_types
        )


def _validate_schema_length_bounds(
    schema: Mapping[str, Any], path: str, minimum_key: str, maximum_key: str
) -> None:
    """Validate non-negative integer schema bounds and their ordering."""
    minimum = schema.get(minimum_key)
    maximum = schema.get(maximum_key)
    for keyword, limit in ((minimum_key, minimum), (maximum_key, maximum)):
        if keyword in schema and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise _schema_error(f"{keyword} at `{path}` must be a non-negative integer")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise _schema_error(f"{minimum_key} at `{path}` cannot exceed {maximum_key}")


def _validate_numeric_bound_order(
    schema: Mapping[str, Any], path: str, *, integer_only: bool
) -> None:
    """Use the tightest bounds, including exclusions at equal endpoints."""
    lower, lower_exclusive = max(
        (
            (schema[key], key == "exclusiveMinimum")
            for key in ("minimum", "exclusiveMinimum")
            if key in schema
        ),
        default=(-math.inf, False),
    )
    upper, upper_inclusive = min(
        (
            (schema[key], key == "maximum")
            for key in ("maximum", "exclusiveMaximum")
            if key in schema
        ),
        default=(math.inf, True),
    )
    if lower == -math.inf or upper == math.inf:
        return
    if lower > upper:
        raise _schema_error(f"numeric lower bound at `{path}` exceeds upper bound")
    if integer_only:
        lower = math.floor(lower) + 1 if lower_exclusive else math.ceil(lower)
        upper = math.floor(upper) if upper_inclusive else math.ceil(upper) - 1
        lower_exclusive, upper_inclusive = False, True
    if lower > upper or (lower == upper and (lower_exclusive or not upper_inclusive)):
        raise _schema_error(f"numeric bounds at `{path}` allow no values")


def validate_function_arguments(
    spec: Mapping[str, Any], arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Validate configured-function arguments against their JSON schema."""
    schema = spec.get("parameters", {})
    if not isinstance(schema, Mapping):
        raise HomeAssistantError("Function input schema is invalid")
    if not isinstance(arguments, Mapping):
        raise HomeAssistantError("Function input must be an object")

    result = _validate_value("", dict(arguments), schema)
    if not isinstance(result, Mapping):
        raise HomeAssistantError("Function input schema must describe an object")
    if (
        isinstance(original_delay := arguments.get("delay"), Mapping)
        and isinstance(validated_delay := result.get("delay"), Mapping)
        and supports_function_tool_delay(spec)
    ):
        try:
            rounded_to_zero = any(
                unit in _LEGACY_DELAY_FIELDS
                and isinstance(value, str)
                and validated_delay.get(unit) == 0
                and Decimal(value)
                for unit, value in original_delay.items()
            )
        except InvalidOperation:
            raise HomeAssistantError(
                "Invalid Function Tool delay: expected a supported duration"
            ) from None
        if rounded_to_zero:
            raise HomeAssistantError(
                "Invalid Function Tool delay: duration rounds to zero"
            )
    return dict(result)


def inferred_schema_type(schema: Mapping[str, Any]) -> Any:
    """Resolve explicit or keyword-inferred types for the supported schema subset."""
    expected = schema.get("type")
    if "type" in schema and expected is None:
        raise _schema_error("type must name a JSON type")
    if "type" not in schema:
        if _OBJECT_KEYWORDS.intersection(schema):
            return "object"
        if _ARRAY_KEYWORDS.intersection(schema):
            return "array"
    return expected


def _schema_contains_pattern(schema: Mapping[str, Any]) -> bool:
    """Return whether a schema tree contains a configured string pattern."""
    if "pattern" in schema:
        return True
    properties = schema.get("properties")
    if isinstance(properties, Mapping) and any(
        isinstance(child, Mapping) and _schema_contains_pattern(child)
        for child in properties.values()
    ):
        return True
    additional = schema.get("additionalProperties")
    if isinstance(additional, Mapping) and _schema_contains_pattern(additional):
        return True
    items = schema.get("items")
    return isinstance(items, Mapping) and _schema_contains_pattern(items)


def _schema_without_patterns(value: Any) -> Any:
    """Copy a JSON-schema tree while removing only runtime pattern constraints."""
    if isinstance(value, Mapping):
        result = {}
        for key, item in value.items():
            if key == "pattern":
                continue
            if key == "properties" and isinstance(item, Mapping):
                # These keys are argument names, including legal names such as
                # "pattern". Only their values are schemas.
                result[key] = {
                    name: _schema_without_patterns(child)
                    for name, child in item.items()
                }
            elif key in {"items", "additionalProperties"} and isinstance(item, Mapping):
                result[key] = _schema_without_patterns(item)
            else:
                # const/enum/default/examples and other annotations contain data,
                # not recursively applicable schema keywords.
                result[key] = deepcopy(item)
        return result
    return deepcopy(value)


def _collect_pattern_checks(
    name: str,
    value: Any,
    schema: Mapping[str, Any],
    checks: list[tuple[str, str, str, int]],
) -> None:
    """Collect configured regex checks from already type-validated arguments."""
    expected = inferred_schema_type(schema)
    expected_types = {expected} if isinstance(expected, str) else set(expected or [])

    if "object" in expected_types and isinstance(value, Mapping):
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        patterned_keys = patterned_object_keys(value, schema)
        if isinstance(properties, Mapping):
            for key, item in value.items():
                child = properties.get(key)
                if (
                    child is None
                    and key not in patterned_keys
                    and isinstance(additional, Mapping)
                ):
                    child = additional
                if isinstance(child, Mapping):
                    _collect_pattern_checks(
                        _field_name(name, str(key)), item, child, checks
                    )
    elif "array" in expected_types and isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, item in enumerate(value):
                _collect_pattern_checks(
                    f"{name or 'input'}[{index}]", item, items, checks
                )
    elif "string" in expected_types and isinstance(value, str):
        pattern = schema.get("pattern")
        if pattern is not None:
            if not isinstance(pattern, str):
                raise _schema_error("pattern must be a string")
            checks.append((name or "input", pattern, value, 0))


async def async_validate_function_arguments(
    hass: HomeAssistant,
    spec: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    distinguish_infrastructure: bool = False,
) -> dict[str, Any]:
    """Validate Function Tool arguments with bounded configurable regex matching."""
    schema = spec.get("parameters", {})
    if not isinstance(schema, Mapping) or not _schema_contains_pattern(schema):
        return await hass.async_add_executor_job(
            validate_function_arguments, spec, arguments
        )

    stripped_spec = dict(spec)
    stripped_spec["parameters"] = _schema_without_patterns(schema)
    validated = await hass.async_add_executor_job(
        validate_function_arguments, stripped_spec, arguments
    )

    checks: list[tuple[str, str, str, int]] = []
    await hass.async_add_executor_job(
        _collect_pattern_checks, "", validated, schema, checks
    )
    if not checks:
        return validated

    from .regex_execution import async_search_configured_patterns

    try:
        matches = await async_search_configured_patterns(
            hass, [(pattern, value, flags) for _, pattern, value, flags in checks]
        )
    except HomeAssistantError as err:
        if not distinguish_infrastructure:
            raise
        raise FunctionValidationInfrastructureError(str(err)) from err
    for (name, _pattern, _value, _flags), matches_pattern in zip(
        checks, matches, strict=True
    ):
        if not matches_pattern:
            raise HomeAssistantError(
                f"Function input `{name}` does not match its required pattern"
            )
    return validated


def _non_null_schema_types(schema: Mapping[str, Any]) -> set[str]:
    """Normalize supported JSON Schema type declarations without hashing lists."""
    value = schema.get("type")
    if isinstance(value, str):
        return {value} - {"null"}
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return set(value) - {"null"}
    return set()


def _is_legacy_delay_schema(schema: object) -> bool:
    """Recognize the documented delay contract, including nullable declarations."""
    if not isinstance(schema, Mapping) or _non_null_schema_types(schema) != {"object"}:
        return False
    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or not properties:
        return False
    if not set(properties).issubset(_LEGACY_DELAY_FIELDS):
        return False
    return all(
        isinstance(child, Mapping)
        and bool(types := _non_null_schema_types(child))
        and types <= {"integer", "number"}
        for child in properties.values()
    )


def supports_function_tool_delay(spec: Mapping[str, Any]) -> bool:
    """Check the same scheduling contract used at Function Tool execution."""
    parameters = spec.get("parameters")
    properties = (
        parameters.get("properties") if isinstance(parameters, Mapping) else None
    )
    return isinstance(properties, Mapping) and _is_legacy_delay_schema(
        properties.get("delay")
    )


def split_legacy_execution_delay(
    spec: Mapping[str, Any], arguments: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Separate documented legacy scheduling metadata from real function arguments.

    Historically any argument named ``delay`` was consumed as integration scheduling
    metadata. Preserve that behavior only for the documented object-shaped delay
    schema (hours/minutes/seconds). Other parameters literally named ``delay`` remain
    part of the configured Function Tool's argument namespace.
    """
    execution_arguments = dict(arguments)
    delay_value = execution_arguments.get("delay")
    if not supports_function_tool_delay(spec):
        return execution_arguments, None
    if delay_value is not None and not isinstance(delay_value, Mapping):
        return execution_arguments, None
    if delay_value and delay_value.keys() - _LEGACY_DELAY_FIELDS:
        raise HomeAssistantError(
            "Invalid Function Tool delay: unsupported time period units"
        )

    execution_arguments.pop("delay", None)
    # Nullable units mean omitted scheduling metadata, not zero-valued invalid HA
    # time periods. Actual positive/negative durations still use scheduler checks.
    delay = {
        key: value for key, value in (delay_value or {}).items() if value is not None
    }
    # Only an explicit numeric zero is treated as immediate here. The caller
    # validates mixed or malformed units and checks the normalized duration.
    if all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and value == 0
        for value in delay.values()
    ):
        return execution_arguments, None
    return execution_arguments, delay or None


def _field_name(parent: str, child: str) -> str:
    """Build a readable dotted input path."""
    return f"{parent}.{child}" if parent else child


def _schema_error(message: str) -> HomeAssistantError:
    """Return a consistent invalid-schema error."""
    return HomeAssistantError(f"Function input schema is invalid: {message}")


def _type_error(name: str, expected: str | list[str] | None) -> HomeAssistantError:
    """Return a consistent input type error."""
    if isinstance(expected, list):
        expected_text = " or ".join(expected)
    else:
        expected_text = expected or "valid"
    label = name or "input"
    return HomeAssistantError(f"Function input `{label}` must be {expected_text}")


def _validate_expected_type(name: str, value: Any, expected: str) -> Any:
    """Validate and preserve the integration's safe scalar coercions."""
    try:
        if expected == "string":
            if not isinstance(value, str):
                raise ValueError
        elif expected == "number":
            if isinstance(value, str):
                value = float(value.strip())
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError
            if not math.isfinite(float(value)):
                raise ValueError
        elif expected == "integer":
            if isinstance(value, str):
                value = int(value.strip())
            elif isinstance(value, float):
                if not math.isfinite(value) or not value.is_integer():
                    raise ValueError
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError
        elif expected == "boolean":
            if isinstance(value, str) and value.casefold() in {"true", "false"}:
                value = value.casefold() == "true"
            if not isinstance(value, bool):
                raise ValueError
        elif expected == "array":
            if isinstance(value, str):
                value = [item.strip() for item in value.split(",") if item.strip()]
            if not isinstance(value, list):
                raise ValueError
        elif expected == "object":
            if not isinstance(value, Mapping):
                raise ValueError
            value = dict(value)
        elif expected == "null":
            if value is not None:
                raise ValueError
        else:
            raise _schema_error(f"unsupported type `{expected}`")
    except (OverflowError, TypeError, ValueError) as err:
        raise _type_error(name, expected) from err
    return value


def _matches_json_type(value: Any, expected: str) -> bool:
    """Check original JSON types without applying compatibility conversions."""
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and math.isfinite(value) and value.is_integer()
        )
    if expected == "number":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and math.isfinite(value)
        )
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    return isinstance(value, Mapping)


def _validate_type(name: str, value: Any, expected: Any) -> Any:
    """Validate a JSON-schema type declaration, including nullable unions."""
    if expected is None:
        return value
    if isinstance(expected, str):
        if expected not in _JSON_TYPES:
            raise _schema_error(f"unsupported type `{expected}`")
        return _validate_expected_type(name, value, expected)
    if (
        not isinstance(expected, list)
        or not expected
        or not all(isinstance(item, str) and item in _JSON_TYPES for item in expected)
    ):
        raise _schema_error("type must be a JSON type or non-empty list of JSON types")

    if any(_matches_json_type(value, candidate) for candidate in expected):
        return value
    for candidate in expected:
        try:
            return _validate_expected_type(name, value, candidate)
        except HomeAssistantError as err:
            if str(err).startswith("Function input schema is invalid"):
                raise
    raise _type_error(name, expected)


def _validate_number_constraints(
    name: str, value: int | float, schema: Mapping[str, Any]
) -> None:
    """Validate numeric JSON-schema bounds."""
    checks: tuple[tuple[str, Callable[[int | float, int | float], bool], str], ...] = (
        ("minimum", lambda actual, limit: actual >= limit, "at least"),
        ("maximum", lambda actual, limit: actual <= limit, "at most"),
        ("exclusiveMinimum", lambda actual, limit: actual > limit, "greater than"),
        ("exclusiveMaximum", lambda actual, limit: actual < limit, "less than"),
    )
    for keyword, predicate, wording in checks:
        if keyword not in schema:
            continue
        limit = schema[keyword]
        if isinstance(limit, bool) or not isinstance(limit, (int, float)):
            raise _schema_error(f"{keyword} must be numeric")
        if not predicate(value, limit):
            raise HomeAssistantError(
                f"Function input `{name or 'input'}` must be {wording} {limit}"
            )


def _validate_length_constraint(
    name: str,
    value: str | list[Any] | Mapping[str, Any],
    schema: Mapping[str, Any],
    minimum_key: str,
    maximum_key: str,
    noun: str,
) -> None:
    """Validate common string/array/object length constraints."""
    minimum = schema.get(minimum_key)
    maximum = schema.get(maximum_key)
    for keyword, limit in ((minimum_key, minimum), (maximum_key, maximum)):
        if keyword in schema and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 0
        ):
            raise _schema_error(f"{keyword} must be a non-negative integer")
    if minimum is not None and len(value) < minimum:
        raise HomeAssistantError(
            f"Function input `{name or 'input'}` must contain at least {minimum} {noun}"
        )
    if maximum is not None and len(value) > maximum:
        raise HomeAssistantError(
            f"Function input `{name or 'input'}` must contain at most {maximum} {noun}"
        )


def patterned_object_keys(
    value: Mapping[str, Any], schema: Mapping[str, Any]
) -> set[str]:
    """Resolve patterned membership in an executor; value assertions stay provider-owned."""
    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    patterned_keys: set[str] = set()
    patterns = schema.get("patternProperties", {})
    if patterns and (
        additional is False or (isinstance(additional, Mapping) and bool(additional))
    ):
        if not isinstance(properties, Mapping):
            raise _schema_error("properties must be an object")
        if not isinstance(patterns, Mapping) or not all(
            isinstance(pattern, str) for pattern in patterns
        ):
            raise _schema_error("patternProperties must be an object with string keys")
        keys = [key for key in value if isinstance(key, str) and key not in properties]
        from .regex_execution import match_configured_property_keys

        try:
            matches = match_configured_property_keys(keys, list(patterns))
        except HomeAssistantError as err:
            # A missing worker proof is infrastructure failure, not invalid
            # model arguments that the recovery loop should attempt to repair.
            raise FunctionValidationInfrastructureError(str(err)) from err
        patterned_keys = {
            key for key, matched in zip(keys, matches, strict=True) if matched
        }

    return patterned_keys


def _validate_object(
    name: str, value: Mapping[str, Any], schema: Mapping[str, Any]
) -> dict[str, Any]:
    """Recursively validate an object schema."""
    properties = schema.get("properties", {})
    if not isinstance(properties, Mapping):
        raise _schema_error("properties must be an object")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(
        isinstance(item, str) for item in required
    ):
        raise _schema_error("required must be a list of property names")

    missing = [_field_name(name, field) for field in required if field not in value]
    if missing:
        raise HomeAssistantError(
            "Missing required function input: " + ", ".join(sorted(missing))
        )

    additional = schema.get("additionalProperties", True)
    if not isinstance(additional, (bool, Mapping)):
        raise _schema_error("additionalProperties must be boolean or an object schema")

    # Membership controls additionalProperties even when patterned value
    # assertions are left to the provider with the existing schema warning.
    patterned_keys = patterned_object_keys(value, schema)

    result: dict[str, Any] = {}
    unknown: list[str] = []
    for key, item in value.items():
        if not isinstance(key, str):
            raise HomeAssistantError("Function input object keys must be strings")
        child_name = _field_name(name, key)
        child_schema = properties.get(key)
        if child_schema is None:
            if key in patterned_keys:
                result[key] = item
                continue
            if additional is False:
                unknown.append(child_name)
                continue
            if isinstance(additional, Mapping):
                result[key] = _validate_value(child_name, item, additional)
            else:
                result[key] = item
            continue
        if not isinstance(child_schema, Mapping):
            raise _schema_error(f"schema for `{child_name}` must be an object")
        result[key] = _validate_value(child_name, item, child_schema)

    if unknown:
        raise HomeAssistantError(
            "Unknown function input: " + ", ".join(sorted(unknown))
        )

    _validate_length_constraint(
        name,
        result,
        schema,
        "minProperties",
        "maxProperties",
        "properties",
    )
    return result


def _json_equal(left: Any, right: Any) -> bool:
    """Compare JSON values without Python's boolean/number equivalence."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(
            _json_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return type(left) is type(right) and left == right


def _json_hash(value: Any) -> int:
    """Bucket JSON values consistently with _json_equal; collisions are allowed."""
    if isinstance(value, bool):
        return hash(("boolean", value))
    if isinstance(value, (int, float)):
        # Python hashes equivalent ints/floats alike, including signed zero.
        return hash(("number", value))
    if isinstance(value, Mapping):
        return hash(
            (
                "object",
                frozenset((key, _json_hash(item)) for key, item in value.items()),
            )
        )
    if isinstance(value, list):
        return hash(("array", tuple(_json_hash(item) for item in value)))
    if isinstance(value, str):
        return hash((type(value), value))
    # Untyped schemas can receive non-JSON Python values from internal callers.
    # Keep their existing exact equality behavior, even if they are unhashable.
    return hash(type(value))


def _validate_value(name: str, value: Any, schema: Mapping[str, Any]) -> Any:
    """Recursively validate one JSON-schema value."""
    expected = inferred_schema_type(schema)

    value = _validate_type(name, value, expected)

    expected_types = {expected} if isinstance(expected, str) else set(expected or [])

    if "object" in expected_types and isinstance(value, Mapping):
        value = _validate_object(name, value, schema)
    elif "array" in expected_types and isinstance(value, list):
        _validate_length_constraint(
            name, value, schema, "minItems", "maxItems", "items"
        )
        items = schema.get("items")
        if "items" in schema:
            if not isinstance(items, Mapping):
                raise _schema_error(
                    f"items for `{name or 'input'}` must be an object schema"
                )
            value = [
                _validate_value(f"{name or 'input'}[{index}]", item, items)
                for index, item in enumerate(value)
            ]
        if schema.get("uniqueItems") is True:
            buckets: dict[int, list[Any]] = {}
            for item in value:
                bucket = buckets.setdefault(_json_hash(item), [])
                if any(_json_equal(item, previous) for previous in bucket):
                    raise HomeAssistantError(
                        f"Function input `{name or 'input'}` must contain unique items"
                    )
                bucket.append(item)
        elif "uniqueItems" in schema and schema.get("uniqueItems") is not False:
            raise _schema_error("uniqueItems must be boolean")
    elif "string" in expected_types and isinstance(value, str):
        _validate_length_constraint(
            name, value, schema, "minLength", "maxLength", "characters"
        )
        pattern = schema.get("pattern")
        if "pattern" in schema:
            if not isinstance(pattern, str):
                raise _schema_error("pattern must be a string")
            try:
                matches = re.search(pattern, value) is not None
            except re.error as err:
                raise _schema_error(f"invalid pattern for `{name or 'input'}`") from err
            if not matches:
                raise HomeAssistantError(
                    f"Function input `{name or 'input'}` does not match its required pattern"
                )
    elif (
        expected_types.intersection({"number", "integer"})
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        _validate_number_constraints(name, value, schema)

    choices = schema.get("enum")
    if "enum" in schema:
        if not isinstance(choices, list):
            raise _schema_error("enum must be a list")
        if not any(_json_equal(value, choice) for choice in choices):
            raise HomeAssistantError(
                f"Function input `{name or 'input'}` must be one of its choices"
            )

    if "const" in schema and not _json_equal(value, schema["const"]):
        raise HomeAssistantError(
            f"Function input `{name or 'input'}` must match its required value"
        )

    return value


@dataclass(frozen=True, slots=True)
class PreparedFunctionCall:
    """Validation snapshots and retained provenance for one prepared dispatch."""

    tool_input: llm.ToolInput
    spec_snapshot: dict[str, Any]
    arguments_snapshot: dict[str, Any]
    retained_input: llm.ToolInput | None = None
    timing: ActionTiming | None = None
    timing_business_inputs: dict[str, Any] | None = None
    native_preparation: NativePreparation | None = None


_VALIDATED_CALL: ContextVar[PreparedFunctionCall | None] = ContextVar(
    "extended_openai_validated_function_call", default=None
)


@contextmanager
def validated_function_call(
    tool_input: llm.ToolInput,
    spec: dict[str, Any],
    *,
    retained_tool_input: llm.ToolInput | None = None,
    timing: ActionTiming | None = None,
    timing_business_inputs: dict[str, Any] | None = None,
    native_preparation: NativePreparation | None = None,
) -> Iterator[None]:
    """Own prepared-call validation and its retained alias across dispatch."""
    token = _VALIDATED_CALL.set(
        PreparedFunctionCall(
            tool_input,
            deepcopy(spec),
            deepcopy(tool_input.tool_args),
            retained_tool_input,
            timing,
            deepcopy(timing_business_inputs),
            native_preparation,
        )
    )
    try:
        yield
    finally:
        _VALIDATED_CALL.reset(token)


def retained_function_input(tool_input: llm.ToolInput) -> llm.ToolInput | None:
    """Retain exact-input provenance even when changed arguments need validation."""
    prepared = _VALIDATED_CALL.get()
    if prepared is not None and prepared.tool_input is tool_input:
        return prepared.retained_input
    return None


def prepared_action_timing(tool_input: llm.ToolInput) -> ActionTiming | None:
    """Return timing only for the exact provider call prepared for dispatch."""
    prepared = _VALIDATED_CALL.get()
    if prepared is not None and prepared.tool_input is tool_input:
        return prepared.timing
    return None


def model_timing_business_inputs() -> Mapping[str, Any] | None:
    """Return model-dispatch provenance and the input values admitted as business data."""
    from .function_tool_recovery import current_tool_recovery_state

    prepared = _VALIDATED_CALL.get()
    if prepared is not None and current_tool_recovery_state() is not None:
        return prepared.timing_business_inputs
    return None


def prepared_native_action(tool_input: llm.ToolInput) -> NativePreparation | None:
    """Use the server-owned preparation result only for its validated invocation."""
    prepared = _VALIDATED_CALL.get()
    if prepared is not None and prepared.tool_input is tool_input:
        if (
            prepared.native_preparation is not None
            and prepared.arguments_snapshot != tool_input.tool_args
        ):
            raise HomeAssistantError(
                "Native action arguments changed after preparation"
            )
        return prepared.native_preparation
    return None


async def async_execution_arguments(
    hass: HomeAssistant, spec: dict[str, Any], tool_input: llm.ToolInput
) -> dict[str, Any]:
    """Reuse this exact prepared call; direct or changed calls validate locally."""
    prepared = _VALIDATED_CALL.get()
    if (
        prepared is not None
        and prepared.tool_input is tool_input
        and prepared.spec_snapshot == spec
        and prepared.arguments_snapshot == tool_input.tool_args
    ):
        return tool_input.tool_args
    return await async_validate_function_arguments(hass, spec, tool_input.tool_args)
