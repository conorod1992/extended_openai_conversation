"""Explicit scheduling contracts for authored Composite Function Tools."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar
from datetime import datetime
import json
import re
from typing import Any

from jinja2 import Environment, TemplateSyntaxError, nodes

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers.template import Template

from .native_action_plan import (
    NativeActionInputError,
    PreparedNativePlan,
    async_prepare_native_plan,
    stock_native_implementation,
)

SCHEDULING = "scheduling"
PREPARED = "prepared"
DEFERRED = "deferred"
_TARGET_MODES = {PREPARED: "fixed", DEFERRED: "dynamic"}
_ACTION_FIELDS = ("domain", "service", "service_data", "data", "entity_id")
_MAX_PREPARATION_TEMPLATES = 8
_MAX_TEMPLATE_CHARS = 2048
_MAX_VALUE_BYTES = 8192
_MAX_VALUE_NODES = 1024
_MAX_DEPTH = 24
_TEMPLATE_PARSER = Environment()
_BOUNDED_NODES = frozenset(
    {
        nodes.Template,
        nodes.Output,
        nodes.TemplateData,
        nodes.Const,
        nodes.Name,
        nodes.Getitem,
        nodes.List,
        nodes.Tuple,
        nodes.Dict,
        nodes.Pair,
        nodes.CondExpr,
        nodes.If,
        nodes.Not,
        nodes.And,
        nodes.Or,
        nodes.Compare,
        nodes.Operand,
        nodes.Filter,
        nodes.Test,
    }
)
_FILTERS = frozenset({"default", "d", "list"})
_TESTS = frozenset({"defined", "undefined", "none", "boolean"})
deferred_composite_arguments: ContextVar[dict[str, Any] | None] = ContextVar(
    "eoai_deferred_composite_arguments", default=None
)


def composite_scheduling_mode(function: Mapping[str, Any]) -> str | None:
    if function.get("type") == "composite" and isinstance(
        contract := function.get(SCHEDULING), Mapping
    ):
        mode = contract.get("mode")
        return mode if isinstance(mode, str) else None
    return None


def _validate_template(source: str, names: set[str]) -> None:
    """Allow bounded data expressions. Home Assistant evaluates their semantics."""
    if len(source) > _MAX_TEMPLATE_CHARS:
        raise HomeAssistantError("Preparation template exceeds 2,048 characters")
    try:
        tree = _TEMPLATE_PARSER.parse(source)
        pending: list[tuple[nodes.Node, int]] = [(tree, 0)]
        for _ in range(128):
            if not pending:
                break
            node, depth = pending.pop()
            if depth > _MAX_DEPTH:
                raise HomeAssistantError("Preparation template is too deeply nested")
            if (
                type(node) not in _BOUNDED_NODES
                or (isinstance(node, nodes.Filter) and node.name not in _FILTERS)
                or (isinstance(node, nodes.Test) and node.name not in _TESTS)
            ):
                raise HomeAssistantError(
                    "Preparation templates support input lookups, containers, "
                    "conditionals and bounded filters. Use deferred scheduling for "
                    "live state, function calls, loops or other operations"
                )
            pending.extend((child, depth + 1) for child in node.iter_child_nodes())
        if pending:
            raise HomeAssistantError("Preparation template exceeds 128 syntax nodes")
        # Inspect Name nodes directly so Jinja globals must also be declared.
        used = {node.name for node in tree.find_all(nodes.Name)}
        if used - names:
            raise HomeAssistantError(
                "Preparation template names must be declared inputs or preceding aliases"
            )
    except (TemplateSyntaxError, RecursionError) as err:
        raise HomeAssistantError("Preparation template syntax is invalid") from err


def _prepared_steps(
    function: Mapping[str, Any], inputs: set[str]
) -> tuple[list[tuple[str, str, bool]], str]:
    sequence = function.get("sequence")
    if not isinstance(sequence, list) or not (
        1 <= len(sequence) <= _MAX_PREPARATION_TEMPLATES + 1
    ):
        raise HomeAssistantError(
            "Prepared scheduling needs up to eight Template steps followed by one native service step"
        )
    terminal = sequence[-1]
    implementation = (
        stock_native_implementation({"function": terminal})
        if isinstance(terminal, dict)
        else None
    )
    if implementation is None:
        raise HomeAssistantError(
            "End the sequence with Execute service or Execute services for prepared scheduling"
        )
    available = set(inputs)
    steps = []
    for step in sequence[:-1]:
        if not isinstance(step, dict) or step.get("type") != "template":
            raise HomeAssistantError(
                "Use deferred scheduling when a step before the native action runs a backend"
            )
        source, alias = step.get("value_template"), step.get("response_variable")
        if isinstance(source, Template):
            source = source.template
        if (
            not isinstance(source, str)
            or not isinstance(alias, str)
            or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}", alias)
        ):
            raise HomeAssistantError(
                "Each preparation Template needs a value_template and a named response_variable"
            )
        if alias in {"timing", "delay"} and alias not in inputs:
            raise HomeAssistantError(
                "Preparation aliases cannot reuse a reserved scheduling field"
            )
        _validate_template(source, available)
        available.add(alias)
        steps.append((source, alias, step.get("parse_result", False)))
    required = (
        {"domain", "service"}
        if implementation == "execute_service_single"
        else {"list"}
    )
    if not required <= available:
        raise HomeAssistantError(
            "Declare the native action fields as inputs or produce them through Template aliases"
        )
    if implementation == "execute_service":
        parses_list = next(
            (parse for _, alias, parse in reversed(steps) if alias == "list"), True
        )
        if not parses_list:
            raise HomeAssistantError(
                "The Template producing the native action list needs parse_result: true"
            )
    return steps, implementation


def _business_names(tool: Mapping[str, Any]) -> set[str]:
    from .action_timing import uses_action_timing
    from .function_execution import supports_function_tool_delay

    spec = tool["spec"]
    parameters = spec.get("parameters", {})
    names = set(parameters.get("properties", {}))
    if uses_action_timing(tool):
        names.discard("timing")
    if supports_function_tool_delay(spec):
        names.discard("delay")
    return names


def validate_composite_scheduling(tool: Mapping[str, Any]) -> None:
    """Validate opt-in configuration against its authored argument schema."""
    from .action_timing import uses_action_timing
    from .function_execution import supports_function_tool_delay

    function = tool["function"]
    if function.get("type") != "composite" or SCHEDULING not in function:
        return
    mode = composite_scheduling_mode(function)
    contract = function[SCHEDULING]
    if (
        mode is None
        or mode not in (PREPARED, DEFERRED)
        or contract.keys() != {"mode", "targets"}
        or contract["targets"] != _TARGET_MODES[mode]
    ):
        raise HomeAssistantError(
            "Choose prepared with fixed targets or deferred with dynamic targets"
        )
    if not (uses_action_timing(tool) or supports_function_tool_delay(tool["spec"])):
        raise HomeAssistantError(
            "Enable action_timing or declare a legacy duration input to schedule this Composite"
        )
    if mode == PREPARED:
        _prepared_steps(function, _business_names(tool))


def composite_scheduling_preview(tool: Mapping[str, Any]) -> dict[str, str] | None:
    """Explain a source configuration locally, without evaluating any template."""
    function = tool["function"]
    if function.get("type") != "composite":
        return None
    try:
        _prepared_steps(function, _business_names(tool))
    except HomeAssistantError as err:
        available, reason = DEFERRED, str(err)
    else:
        available = PREPARED
        reason = (
            "The native action fields can be prepared from inputs and Template aliases."
        )
    mode = composite_scheduling_mode(function)
    if mode == PREPARED:
        message = (
            "Prepared scheduling saves the native actions and their fixed targets."
        )
    elif mode == DEFERRED:
        message = "Deferred scheduling sets when the workflow starts. Its targets and decisions can depend on live state."
    else:
        message = (
            f"Scheduling preview: {reason} You can opt in to {available} scheduling."
        )
    return {"mode": mode or "legacy", "suggested_mode": available, "message": message}


def scheduled_native_implementation(tool: Mapping[str, Any]) -> str | None:
    """Identify a stock native tool or the terminal backend of a prepared Composite."""
    function = tool.get("function", {})
    if composite_scheduling_mode(function) == PREPARED:
        return stock_native_implementation({"function": function["sequence"][-1]})
    return stock_native_implementation(tool)


def _bounded_json(value: Any) -> Any:
    """Cap structure and scalars before serialization or the next render."""
    pending = [(value, 0)]
    scalar_size = 0
    for _ in range(_MAX_VALUE_NODES):
        if not pending:
            break
        item, depth = pending.pop()
        if depth > _MAX_DEPTH:
            raise NativeActionInputError(
                "Composite preparation inputs are too deeply nested"
            )
        if isinstance(item, str):
            scalar_size += len(item)
        elif isinstance(item, (list, tuple)) and len(item) <= _MAX_VALUE_NODES:
            pending.extend((child, depth + 1) for child in item)
        elif (
            isinstance(item, dict)
            and len(item) <= _MAX_VALUE_NODES
            and all(isinstance(key, str) for key in item)
        ):
            scalar_size += sum(map(len, item))
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, int) and item.bit_length() > 4096:
            raise NativeActionInputError(
                "Composite preparation integer exceeds its size limit"
            )
        elif item is not None and not isinstance(item, (bool, float, int)):
            raise NativeActionInputError(
                "Composite preparation requires bounded JSON values"
            )
        if scalar_size > _MAX_VALUE_BYTES or len(pending) > _MAX_VALUE_NODES:
            raise NativeActionInputError(
                "Composite preparation value exceeds its size limit"
            )
    if pending:
        raise NativeActionInputError(
            "Composite preparation value exceeds its node limit"
        )
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if len(encoded.encode()) <= _MAX_VALUE_BYTES:
            return value
    except (TypeError, ValueError) as err:
        raise NativeActionInputError(
            "Composite preparation requires JSON values"
        ) from err
    raise NativeActionInputError("Composite preparation value exceeds 8,192 bytes")


def render_composite_actions(
    hass: HomeAssistant, tool: Mapping[str, Any], arguments: Mapping[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Render the declared pure steps once and extract only the native inputs."""
    names = _business_names(tool)
    steps, implementation = _prepared_steps(tool["function"], names)
    shared = _bounded_json(
        {name: arguments[name] for name in names if name in arguments}
    )
    try:
        for source, alias, parse_result in steps:
            shared[alias] = _bounded_json(
                Template(source, hass).async_render(
                    shared, parse_result=parse_result, limited=True
                )
            )
            shared = _bounded_json(shared)
    except TemplateError:
        # HA's exception can contain values rendered from private arguments.
        raise NativeActionInputError(
            "Composite preparation template could not render"
        ) from None
    fields = _ACTION_FIELDS if implementation == "execute_service_single" else ("list",)
    return implementation, {key: shared[key] for key in fields if key in shared}


async def async_prepare_composite_plan(
    hass: HomeAssistant,
    tool: Mapping[str, Any],
    arguments: Mapping[str, Any],
    context: Context | None,
    exposed_entities: list[dict[str, Any]],
    *,
    due_at: datetime | None,
) -> PreparedNativePlan:
    """Admit and dispatch the same typed actions, without rendering at the due time."""
    implementation, actions = render_composite_actions(hass, tool, arguments)
    if implementation == "execute_service" and not isinstance(
        actions.get("list"), list
    ):
        raise NativeActionInputError(
            "The preparation template must produce a list of native actions"
        )
    # HA's render-result wrappers belong to rendering. Dispatch plain records
    # of the same JSON types whether the plan runs now or returns from storage.
    records = json.loads(json.dumps(actions, ensure_ascii=False, allow_nan=False))
    return await async_prepare_native_plan(
        hass,
        implementation,
        records,
        context,
        exposed_entities,
        due_at=due_at,
        fixed_targets=True,
    )
