"""Turn-local admission for writes that could substitute for a timed action."""

from collections.abc import Generator, Mapping
from dataclasses import dataclass, replace
from enum import Enum, StrEnum
from itertools import islice
from typing import Any

from jinja2 import TemplateError, nodes
from jinja2.filters import do_default, do_list

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import TemplateEnvironment, _parse_result

from .action_timing import (
    SCHEDULING_ARGUMENT_FIELDS,
    ActionTimingError,
    TimingClarificationRequired,
    TimingIntent,
    scheduling_evidence_fields,
    uses_action_timing,
    without_timing_arguments,
)
from .exceptions import FunctionValidationInfrastructureError
from .execution_arguments import prepare_service_arguments
from .function_execution import (
    async_validate_function_arguments,
    model_timing_business_inputs,
    supports_function_tool_delay,
)
from .function_tool_policy import is_integration_owned_read_only_tool
from .ha_llm_tools import current_snapshot, is_ha_tool, reference_key
from .ha_service_compat import NativeTimingEffect, native_service_timing_effects
from .regex_execution import match_authored_schema_keys, match_configured_property_keys
from .safety_hardening import _validate_execute_service_request
from .schema_references import unconditional_schema_nodes

NATIVE_SERVICE_TOOLS = {"execute_service", "execute_service_single"}
FUTURE_TIMING = {TimingIntent.AT, TimingIntent.DELAY, TimingIntent.FUTURE}
_MAX_TEMPLATE_SOURCE = 16_384
_MAX_TEMPLATE_NODES = 1024
_MAX_ARGUMENT_PATH = 8
_MAX_PLAN_DEPTH = 32
_MAX_LOOKUP_CHOICES = 64
_ABSENT = object()
_SERVICE_FIELDS = frozenset({"domain", "service", "service_data", "data", "entity_id"})


class TimingEffectScope(Enum):
    # The projection cannot determine which writes may occur.

    UNKNOWN = "unknown"


NO_TIMING_WRITES: tuple[()] = ()
type TimingEffects = tuple[NativeTimingEffect, ...] | TimingEffectScope
type _ArgumentPath = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class _InputPath:
    parts: _ArgumentPath


@dataclass(frozen=True, slots=True)
class _UnresolvedInput:
    choices: tuple[Any, ...] = ()
    truncated: bool = False


_MISSING = _UnresolvedInput()


@dataclass(frozen=True, slots=True)
class _InputConstant:
    value: str | int | float | bool | None


@dataclass(frozen=True, slots=True)
class _InputList:
    items: tuple[_InputProjection | None, ...]


@dataclass(frozen=True, slots=True)
class _InputObject:
    fields: tuple[tuple[str, _InputProjection | None], ...]
    builtin: bool = False


@dataclass(frozen=True, slots=True)
class _InputLookup:
    source: _InputProjection | None
    key: _InputProjection | None


@dataclass(frozen=True, slots=True)
class _InputConditional:
    test: _InputProjection | None
    when_true: _InputProjection | None
    when_false: _InputProjection | None


@dataclass(frozen=True, slots=True)
class _InputListCopy:
    source: _InputProjection | None


@dataclass(frozen=True, slots=True)
class _InputDefault:
    source: _InputProjection | None
    fallback: _InputProjection | None
    replace_falsey: _InputProjection | None


@dataclass(frozen=True, slots=True)
class _OpaqueInput:
    source: _InputProjection | None


@dataclass(frozen=True, slots=True)
class _TemplateOutput:
    expression: _InputProjection
    aliases: _ArgumentAliases
    globals: frozenset[str]


type _InputProjection = (
    _InputPath
    | _InputConstant
    | _InputList
    | _InputObject
    | _InputLookup
    | _InputConditional
    | _InputListCopy
    | _InputDefault
    | _OpaqueInput
    | _TemplateOutput
)


@dataclass(frozen=True, slots=True)
class _ArgumentOrigin:
    inputs: frozenset[_ArgumentPath] = frozenset()
    exact: _InputProjection | None = None


type _ArgumentAliases = Mapping[str, _ArgumentOrigin]


@dataclass(frozen=True, slots=True)
class _TemplateInputs:
    references: frozenset[_ArgumentPath] = frozenset()
    unshadowed: frozenset[str] = frozenset()
    exact: _InputProjection | None = None
    globals: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class _FunctionInputs:
    function: Mapping[str, Any]
    aliases: _ArgumentAliases
    template: _TemplateInputs = _TemplateInputs()


def supports_legacy_action_delay(tool: Mapping[str, Any]) -> bool:
    """Apply the legacy scheduling schema only to integration-dispatched tools."""
    return not is_ha_tool(tool) and supports_function_tool_delay(tool["spec"])


def native_service_name(function: Mapping[str, Any]) -> str | None:
    """Identify EOAI's own native service wrappers."""
    name = function.get("name")
    if (
        function.get("type") == "native"
        and isinstance(name, str)
        and name in NATIVE_SERVICE_TOOLS
    ):
        return name
    return None


def _argument_path(node: nodes.Node) -> _ArgumentPath | None:
    """Recognize only argument roots and explicit mapping keys or list indices."""
    parts: list[str | int] = []
    part: str | int
    while len(parts) < _MAX_ARGUMENT_PATH:
        if isinstance(node, nodes.Name) and node.ctx == "load":
            return (node.name, *reversed(parts))
        if isinstance(node, nodes.Getattr) and not hasattr(dict, node.attr):
            part = node.attr
        elif (
            isinstance(node, nodes.Getitem)
            and isinstance(node.arg, nodes.Const)
            and (isinstance(node.arg.value, str) or type(node.arg.value) is int)
        ):
            part = node.arg.value
        else:
            break
        parts.append(part)
        node = node.node
    return None


def _template_projection(
    output: nodes.Expr, environment: TemplateEnvironment, depth: int = 0
) -> _InputProjection | None:
    """Compile only data operations with bounded, known semantics."""
    if depth >= _MAX_PLAN_DEPTH:
        return None

    def compile_child(child: nodes.Expr) -> _InputProjection | None:
        return _template_projection(child, environment, depth + 1)

    if path := _argument_path(output):
        return _InputPath(path)
    if isinstance(output, nodes.Const) and (
        output.value is None or type(output.value) in (str, int, float, bool)
    ):
        return _InputConstant(output.value)
    if isinstance(output, nodes.Getitem):
        return _InputLookup(compile_child(output.node), compile_child(output.arg))
    if isinstance(output, nodes.Getattr) and not hasattr(dict, output.attr):
        return _InputLookup(compile_child(output.node), _InputConstant(output.attr))
    if isinstance(output, nodes.CondExpr):
        return _InputConditional(
            compile_child(output.test),
            compile_child(output.expr1),
            compile_child(output.expr2) if output.expr2 is not None else None,
        )
    if isinstance(output, nodes.List):
        return _InputList(tuple(compile_child(item) for item in output.items))
    if isinstance(output, nodes.Dict):
        fields = []
        for item in output.items:
            if not isinstance(item.key, nodes.Const) or not isinstance(
                item.key.value, str
            ):
                return None
            fields.append((item.key.value, compile_child(item.value)))
        return _InputObject(tuple(fields))
    if (
        isinstance(output, nodes.Call)
        and isinstance(output.node, nodes.Name)
        and output.node.name == "dict"
        and environment.globals.get("dict") is dict
        and not (output.args or output.dyn_args or output.dyn_kwargs)
    ):
        return _InputObject(
            tuple((item.key, compile_child(item.value)) for item in output.kwargs),
            builtin=True,
        )
    if (
        isinstance(output, nodes.Filter)
        and not (output.dyn_args or output.dyn_kwargs)
        and output.node is not None
    ):
        implementation = environment.filters.get(output.name)
        if implementation is do_list and not (output.args or output.kwargs):
            return _InputListCopy(compile_child(output.node))
        if implementation is do_default and len(output.args) <= 2:
            names = ("default_value", "boolean")
            options = dict(zip(names, output.args, strict=False))
            for item in output.kwargs:
                key = item.key
                if not isinstance(key, str) or key not in names or key in options:
                    return None
                options[key] = item.value
            return _InputDefault(
                compile_child(output.node),
                compile_child(options["default_value"])
                if "default_value" in options
                else _InputConstant(""),
                compile_child(options["boolean"])
                if "boolean" in options
                else _InputConstant(False),
            )
    if isinstance(output, nodes.Filter) and output.node is not None:
        # A filter outside the data plan can hide the shape of its output,
        # but its input is still evidence about the result.
        return _OpaqueInput(compile_child(output.node))
    return None


def _template_arguments(
    hass: HomeAssistant, function: Mapping[str, Any]
) -> _TemplateInputs:
    """Find input dependencies without evaluating the Template."""
    template = function.get("value_template")
    source = getattr(template, "template", template)
    if not isinstance(source, str) or len(source) > _MAX_TEMPLATE_SOURCE:
        return _TemplateInputs()
    try:
        environment = TemplateEnvironment(hass, limited=False, strict=False)
        tree = environment.parse(source.strip())
    except TemplateError, RecursionError:
        return _TemplateInputs()
    pending: list[nodes.Node] = [tree]
    references: set[_ArgumentPath] = set()
    declarations: set[str] = set()
    for _ in range(_MAX_TEMPLATE_NODES):
        if not pending:
            break
        node = pending.pop()
        if path := _argument_path(node):
            references.add(path)
            continue
        pending.extend(node.iter_child_nodes())
        if isinstance(node, (nodes.Name, nodes.Macro)):
            declarations.add(node.name)
        elif isinstance(node, nodes.Import):
            declarations.add(node.target)
        elif isinstance(node, nodes.FromImport):
            declarations.update(
                name if isinstance(name, str) else name[1] for name in node.names
            )
    if pending:
        return _TemplateInputs()
    # Dependencies may include shadowed names. Ownership needs an unshadowed
    # reference, because it is used to exempt a field from timing admission.
    inputs = frozenset(references)
    unshadowed = (
        frozenset(name for path in inputs if isinstance(name := path[0], str))
        - declarations
    )
    if (
        function.get("parse_result") is True
        and len(tree.body) == 1
        and isinstance(output := tree.body[0], nodes.Output)
        and len(output.nodes) == 1
    ):
        return _TemplateInputs(
            inputs,
            unshadowed,
            _template_projection(output.nodes[0], environment),
            frozenset(environment.globals),
        )
    return _TemplateInputs(inputs, unshadowed)


def _argument_origin(aliases: _ArgumentAliases, name: str) -> _ArgumentOrigin:
    if name in aliases:
        return aliases[name]
    return _ArgumentOrigin(frozenset({(name,)}), _InputPath((name,)))


def _path_origin(aliases: _ArgumentAliases, path: _ArgumentPath) -> _ArgumentOrigin:
    root, *tail = path
    assert isinstance(root, str)
    origin = _argument_origin(aliases, root)
    if not tail:
        return origin
    exact = origin.exact
    if isinstance(exact, _InputPath):
        combined = (*exact.parts, *tail)
        if len(combined) <= _MAX_ARGUMENT_PATH:
            return _ArgumentOrigin(frozenset({combined}), _InputPath(combined))
    return _ArgumentOrigin(origin.inputs)


def _function_inputs(
    hass: HomeAssistant, function: Mapping[str, Any], aliases: _ArgumentAliases
) -> Generator[_FunctionInputs, None, _ArgumentOrigin]:
    """Follow Composite response variables in execution order within their scope."""
    if function.get("type") == "composite":
        sequence = function.get("sequence")
        if isinstance(sequence, Mapping):
            sequence = [sequence]
        if not sequence:
            yield _FunctionInputs(function, aliases)
            return _ArgumentOrigin()
        result = _ArgumentOrigin()
        for child in sequence:
            if not isinstance(child, Mapping):
                yield _FunctionInputs({}, aliases)
                result = _ArgumentOrigin()
                continue
            result = yield from _function_inputs(hass, child, aliases)
            if variable := child.get("response_variable"):
                aliases = {**aliases, variable: result}
        return result
    if function.get("type") != "template":
        yield _FunctionInputs(function, aliases)
        return _ArgumentOrigin()
    template = _template_arguments(hass, function)
    yield _FunctionInputs(function, aliases, template)
    return _ArgumentOrigin(
        frozenset(
            source
            for path in template.references
            for source in _path_origin(aliases, path).inputs
        ),
        _TemplateOutput(template.exact, aliases, template.globals)
        if template.exact is not None and not hass.config.legacy_templates
        else None,
    )


def _read_argument_path(value: Any, path: _ArgumentPath) -> Any:
    for offset, part in enumerate(path):
        if isinstance(value, _UnresolvedInput):
            return _UnresolvedInput(
                tuple(
                    _read_argument_path(choice, path[offset:])
                    for choice in value.choices
                ),
                value.truncated,
            )
        if isinstance(value, Mapping) and isinstance(part, str):
            value = value.get(part, _ABSENT)
        elif (
            isinstance(value, list)
            and isinstance(part, int)
            and -len(value) <= part < len(value)
        ):
            value = value[part]
        elif isinstance(value, list) and isinstance(part, int):
            return _ABSENT
        else:
            return _MISSING
    return value


class _InputEvaluation:
    """Evaluate the data plan without invoking Jinja or any HA state access."""

    def __init__(self, arguments: Mapping[str, Any]) -> None:
        self.arguments = arguments
        self.remaining = _MAX_TEMPLATE_NODES

    def project(
        self,
        plan: _InputProjection | None,
        aliases: _ArgumentAliases | None = None,
        globals: frozenset[str] = frozenset(),
        depth: int = 0,
    ) -> Any:
        if self.remaining <= 0 or depth >= _MAX_PLAN_DEPTH or plan is None:
            return _MISSING
        self.remaining -= 1

        def part(child: _InputProjection | None) -> Any:
            return self.project(child, aliases, globals, depth + 1)

        if isinstance(plan, _TemplateOutput):
            value = self.project(plan.expression, plan.aliases, plan.globals, depth + 1)
            return self.parse_output(value, depth)
        if isinstance(plan, _InputConstant):
            return plan.value
        if isinstance(plan, _InputPath):
            root, *tail = plan.parts
            assert isinstance(root, str)
            if aliases is not None and root in aliases:
                # Bound Template outputs already carry their own lexical scope.
                value = self.project(aliases[root].exact, depth=depth + 1)
            else:
                value = self.arguments.get(
                    root, _MISSING if root in globals else _ABSENT
                )
            return _read_argument_path(value, tuple(tail))
        if isinstance(plan, _InputList):
            return [part(item) for item in plan.items]
        if isinstance(plan, _InputObject):
            if plan.builtin and (
                "dict" in self.arguments or (aliases and "dict" in aliases)
            ):
                return _MISSING
            return {key: part(child) for key, child in plan.fields}
        if isinstance(plan, _InputLookup):
            source, key = part(plan.source), part(plan.key)
            if type(key) in (str, int):
                return _read_argument_path(source, (key,))
            if isinstance(source, _UnresolvedInput):
                return source
            if isinstance(source, Mapping):
                return _UnresolvedInput(
                    (*islice(source.values(), _MAX_LOOKUP_CHOICES), _ABSENT),
                    len(source) > _MAX_LOOKUP_CHOICES,
                )
            if isinstance(source, list):
                return _UnresolvedInput(
                    (*source[:_MAX_LOOKUP_CHOICES], _ABSENT),
                    len(source) > _MAX_LOOKUP_CHOICES,
                )
            return _MISSING
        if isinstance(plan, _InputConditional):
            test = part(plan.test)
            if _known_input(test):
                return part(plan.when_true if test else plan.when_false)
            return _UnresolvedInput((part(plan.when_true), part(plan.when_false)))
        if isinstance(plan, _OpaqueInput):
            source = part(plan.source)
            if source is _ABSENT:
                return _MISSING
            if isinstance(source, _UnresolvedInput) and not source.choices:
                return source
            return _UnresolvedInput((source, _ABSENT))
        value = part(plan.source)
        if isinstance(plan, _InputListCopy):
            return value if isinstance(value, (list, _UnresolvedInput)) else _MISSING

        fallback, replace_falsey = part(plan.fallback), part(plan.replace_falsey)
        flag_known = _known_input(replace_falsey)
        if value is _ABSENT:
            return fallback if flag_known else _UnresolvedInput((fallback,))
        if isinstance(value, _UnresolvedInput):
            if _may_select_default(
                value, replace_falsey=not flag_known or bool(replace_falsey)
            ):
                return _UnresolvedInput((value, fallback))
            return value
        if not value:
            if not flag_known:
                return _UnresolvedInput((value, fallback))
            if replace_falsey:
                return fallback
        # Jinja evaluates the filter arguments even when the value is retained.
        return (
            value
            if flag_known and _known_input(fallback)
            else _UnresolvedInput((value,))
        )

    def parse_output(self, value: Any, depth: int) -> Any:
        """Apply HA's result conversion to each possible rendered output."""
        if isinstance(value, _UnresolvedInput) and value.choices:
            if depth >= _MAX_PLAN_DEPTH or self.remaining < len(value.choices):
                return _UnresolvedInput(truncated=True)
            self.remaining -= len(value.choices)
            return _UnresolvedInput(
                tuple(self.parse_output(choice, depth + 1) for choice in value.choices),
                value.truncated,
            )
        if isinstance(value, str):
            # TemplateFunction parses the entire rendered text, not the
            # individual string values inside a returned collection.
            return (
                _parse_result(value.strip())
                if len(value) <= _MAX_TEMPLATE_SOURCE
                else _MISSING
            )
        return _MISSING if value is _ABSENT else value


def _may_select_default(value: _UnresolvedInput, *, replace_falsey: bool) -> bool:
    """Check whether a possible value activates the configured fallback."""
    pending: list[Any] = [value]
    for _ in range(_MAX_TEMPLATE_NODES):
        if not pending:
            return False
        candidate = pending.pop()
        if candidate is _ABSENT:
            return True
        if isinstance(candidate, _UnresolvedInput):
            if candidate.truncated or not candidate.choices:
                return True
            pending.extend(candidate.choices)
        elif replace_falsey and not candidate:
            return True
    return bool(pending)


def _known_input(value: Any) -> bool:
    """Tell whether a projected collection still contains unresolved values."""
    pending = [value]
    for _ in range(_MAX_TEMPLATE_NODES):
        if not pending:
            return True
        item = pending.pop()
        if item is _ABSENT or isinstance(item, _UnresolvedInput):
            return False
        if isinstance(item, Mapping):
            pending.extend(islice(item.values(), _MAX_TEMPLATE_NODES))
            if len(item) > _MAX_TEMPLATE_NODES:
                return False
        elif isinstance(item, list):
            if len(item) > _MAX_TEMPLATE_NODES:
                return False
            pending.extend(item)
    return not pending


def _native_timing_evidence(
    metadata: Mapping[str, Any],
    records: Any = None,
    *,
    business: Mapping[str, Any] | None = None,
    recognizable: bool = False,
) -> bool:
    """Apply the same wrapper and record timing rules before either boundary."""
    if any(
        business is None or field not in business or metadata[field] != business[field]
        for field in scheduling_evidence_fields(metadata)
    ):
        return True
    if recognizable and isinstance(records, Mapping):
        records = [records]
    return isinstance(records, list) and any(
        scheduling_evidence_fields(record)
        for record in records
        if not recognizable
        or (
            isinstance(record, Mapping)
            and isinstance(record.get("domain"), str)
            and isinstance(record.get("service"), str)
        )
    )


def unavailable_action_timing(
    hass: HomeAssistant | None, arguments: Any
) -> tuple[bool, TimingEffects]:
    """Only treat immediate child mappings shaped like native calls as evidence."""
    if isinstance(arguments, Mapping) and _native_timing_evidence(arguments):
        return True, TimingEffectScope.UNKNOWN
    if not isinstance(arguments, Mapping) or not _native_timing_evidence(
        {}, arguments.get("list"), recognizable=True
    ):
        return False, TimingEffectScope.UNKNOWN
    if hass is None:
        return True, TimingEffectScope.UNKNOWN
    access = action_timing_access(
        hass, {"function": {"type": "native", "name": "execute_service"}}, arguments
    )
    return True, access.writes


class _TimingStatus(StrEnum):
    CLEAR = "clear"
    CONFLICT = "conflict"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class _NativeAdmission:
    status: _TimingStatus
    relevant: bool = False

    @property
    def requires_clarification(self) -> bool:
        return self.status is _TimingStatus.CONFLICT or self.relevant


def _inspect_projected_record(record: Mapping[str, Any]) -> _NativeAdmission:
    metadata = {
        key: record[key] for key in SCHEDULING_ARGUMENT_FIELDS.intersection(record)
    }
    known = {key: value for key, value in metadata.items() if _known_input(value)}
    if _native_timing_evidence(known):
        return _NativeAdmission(_TimingStatus.CONFLICT)
    if len(known) < len(metadata):
        return _NativeAdmission(_TimingStatus.UNRESOLVED, relevant=True)
    status = _TimingStatus.CLEAR if _known_input(record) else _TimingStatus.UNRESOLVED
    return _NativeAdmission(status)


def _possible_native_record_timing(value: _UnresolvedInput, *, member: bool) -> bool:
    """Inspect candidate records only at positions consumed by the native batch."""
    pending: list[tuple[Any, bool]] = [(value, member)]
    for _ in range(_MAX_TEMPLATE_NODES):
        if not pending:
            return False
        candidate, member = pending.pop()
        if isinstance(candidate, _UnresolvedInput):
            if candidate.truncated:
                return True
            pending.extend((choice, member) for choice in candidate.choices)
        elif isinstance(candidate, list) and not member:
            if len(candidate) > _MAX_TEMPLATE_NODES:
                return True
            pending.extend((record, True) for record in candidate)
        elif isinstance(candidate, Mapping) and (
            member
            or (
                isinstance(candidate.get("domain"), str)
                and isinstance(candidate.get("service"), str)
            )
        ):
            if _inspect_projected_record(candidate).requires_clarification:
                return True
    return bool(pending)


def _native_admission(
    arguments: Mapping[str, Any], leaf: _FunctionInputs
) -> _NativeAdmission:
    """Distinguish verified native input from blocked or unrelated uncertainty."""
    name = native_service_name(leaf.function)
    if name is None:
        return _NativeAdmission(_TimingStatus.CLEAR)
    evaluation = _InputEvaluation(arguments)
    aliases = leaf.aliases
    for field in SCHEDULING_ARGUMENT_FIELDS.intersection(aliases):
        plan = aliases[field].exact
        value = evaluation.project(plan)
        if (
            isinstance(plan, _TemplateOutput)
            and plan.expression == _InputPath((field,))
            and field not in plan.aliases
            and value == arguments.get(field, _ABSENT)
        ):
            # The root ownership check below handles an unchanged argument.
            continue
        checked = _inspect_projected_record({field: value})
        if checked.requires_clarification:
            return checked
    if name != "execute_service":
        return _NativeAdmission(_TimingStatus.CLEAR)
    origin = _argument_origin(aliases, "list")
    records = evaluation.project(origin.exact)
    if isinstance(records, list):
        uncertain = False
        for record in records:
            if not isinstance(record, Mapping):
                if isinstance(
                    record, _UnresolvedInput
                ) and _possible_native_record_timing(record, member=True):
                    return _NativeAdmission(_TimingStatus.UNRESOLVED, relevant=True)
                uncertain = True
                continue
            checked = _inspect_projected_record(record)
            if checked.requires_clarification:
                return checked
            uncertain |= checked.status is _TimingStatus.UNRESOLVED
        if not uncertain:
            return _NativeAdmission(_TimingStatus.CLEAR)
    if isinstance(records, _UnresolvedInput) and (records.choices or records.truncated):
        relevant = _possible_native_record_timing(records, member=False)
    else:
        # A dependency can show relevant timing. It cannot certify what an
        # unprojected Template or an opaque Composite child ultimately returns.
        relevant = any(
            _native_timing_evidence(
                {}, _read_argument_path(arguments, path), recognizable=True
            )
            for path in origin.inputs
        )
    return _NativeAdmission(_TimingStatus.UNRESOLVED, relevant)


def check_materialized_native_timing(
    arguments: Mapping[str, Any], records: list[Any] | None = None
) -> None:
    """Validate all actual records before a model-origin native dispatch."""
    from .composite_scheduling import deferred_composite_arguments

    if deferred_composite_arguments.get() is arguments:
        # A deferred workflow owns its shared variables and aliases. Only a
        # concrete native batch record is a scheduling-metadata boundary here.
        if _native_timing_evidence({}, records):
            raise TimingClarificationRequired()
        return
    business = model_timing_business_inputs()
    if business is not None and _native_timing_evidence(
        arguments, records, business=business
    ):
        raise TimingClarificationRequired()


async def async_classify_model_timing(
    hass: HomeAssistant,
    tool: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    timing_spec: Mapping[str, Any] | None,
    legacy_delay: bool,
) -> tuple[bool, set[str], TimingEffects]:
    """Check model timing before argument recovery and remember business inputs."""

    def execution_inputs(candidate: Mapping[str, Any]) -> Mapping[str, Any]:
        if timing_spec is not None:
            return without_timing_arguments(candidate, timing_spec)
        if legacy_delay:
            return {key: value for key, value in candidate.items() if key != "delay"}
        return candidate

    def reject(
        candidate: Mapping[str, Any] = arguments,
    ) -> tuple[bool, set[str], TimingEffects]:
        return True, set(), action_timing_access(hass, tool, candidate).writes

    execution_arguments = execution_inputs(arguments)
    fields = scheduling_evidence_fields(execution_arguments)
    function = tool["function"]
    from .composite_scheduling import composite_scheduling_mode

    if composite_scheduling_mode(function) is not None:
        # The explicit contract owns ordering and effect scope. Authored,
        # named business fields may resemble timing without becoming timing.
        declared = tool["spec"].get("parameters", {}).get("properties", {})
        return bool(fields - declared.keys()), set(), TimingEffectScope.UNKNOWN
    composite = function.get("type") == "composite"
    if not fields and not composite and not isinstance(arguments.get("list"), list):
        return False, set(), TimingEffectScope.UNKNOWN
    leaves: tuple[_FunctionInputs, ...] = ()
    if not is_ha_tool(tool):
        if composite:
            from .functions.composite import _validate_resources

            _validate_resources(function)
        leaves = tuple(_function_inputs(hass, function, {}))
    native_leaves = tuple(leaf for leaf in leaves if native_service_name(leaf.function))
    if any(
        _native_admission(execution_arguments, leaf).requires_clarification
        for leaf in native_leaves
    ):
        return reject()
    # Configured schemas can coerce a key or container used by a Template.
    # Inspect the values the native projection will actually consume too.
    if any(
        SCHEDULING_ARGUMENT_FIELDS.intersection(leaf.aliases)
        or (
            "list" in leaf.aliases
            and native_service_name(leaf.function) == "execute_service"
        )
        for leaf in native_leaves
    ):
        try:
            coerced = await async_validate_function_arguments(
                hass,
                timing_spec if timing_spec is not None else tool["spec"],
                arguments,
                distinguish_infrastructure=True,
            )
        except FunctionValidationInfrastructureError:
            raise
        except HomeAssistantError:
            # Leave ordinary validation errors to the existing recovery path.
            pass
        else:
            validated = execution_inputs(coerced)
            if any(
                _native_admission(validated, leaf).requires_clarification
                for leaf in native_leaves
            ):
                return reject(coerced)
    if not fields:
        return False, set(), TimingEffectScope.UNKNOWN
    native = bool(native_leaves)
    if native:
        eligible: set[str] = set()
        for leaf in leaves:
            eligible.update(leaf.template.unshadowed.difference(leaf.aliases))
        if not fields <= eligible:
            return reject()
    elif timing_spec is not None:
        return False, set(), TimingEffectScope.UNKNOWN
    parameters = tool["spec"].get("parameters")
    if not isinstance(parameters, Mapping):
        return reject()
    direct: set[str] = set()
    patterns: set[str] = set()
    for node in unconditional_schema_nodes(parameters):
        properties = node.get("properties", {})
        required = node.get("required", [])
        if isinstance(properties, Mapping):
            direct.update(key for key in properties if isinstance(key, str))
        if isinstance(required, list):
            direct.update(key for key in required if isinstance(key, str))
        if isinstance(pattern_keys := node.get("patternProperties"), Mapping):
            patterns.update(key for key in pattern_keys if isinstance(key, str))
    remaining = sorted(fields - direct)
    if remaining and patterns:
        # Unconditional patterns declare ownership by key, independently of other
        # argument errors. The configured validator still owns recovery.
        matches = await hass.async_add_executor_job(
            match_configured_property_keys, remaining, sorted(patterns)
        )
        remaining = [
            field
            for field, matches_pattern in zip(remaining, matches, strict=True)
            if not matches_pattern
        ]
    if not remaining:
        return False, fields if native else set(), TimingEffectScope.UNKNOWN
    prepared = arguments
    if not is_ha_tool(tool):
        try:
            prepared = await async_validate_function_arguments(
                hass, tool["spec"], arguments, distinguish_infrastructure=True
            )
        except FunctionValidationInfrastructureError:
            raise
        except HomeAssistantError:
            # If the raw contract already establishes ownership, the normal
            # validation path can still report or recover from its error.
            pass
    accepted = await hass.async_add_executor_job(
        match_authored_schema_keys, parameters, prepared, remaining
    )
    if set(remaining) != accepted:
        return reject()
    return False, fields if native else set(), TimingEffectScope.UNKNOWN


@dataclass(frozen=True, slots=True)
class TimingAccess:
    """Effects relevant to admission and observations relevant to ordering."""

    writes: TimingEffects
    reads: bool = False

    def depends_on(self, earlier: TimingAccess) -> bool:
        # A read-only contract proves no writes. It says nothing about which
        # state the tool reads, so preserve its order relative to held writes.
        return (
            (self.reads and earlier.writes != NO_TIMING_WRITES)
            or (earlier.reads and self.writes != NO_TIMING_WRITES)
            or _timing_effects_share_targets(self.writes, earlier.writes)
        )


def action_timing_access(
    hass: HomeAssistant, tool: Mapping[str, Any], arguments: Any
) -> TimingAccess:
    """Project known writes and read-only operations without executing the tool."""
    function = tool["function"]
    from .composite_scheduling import composite_scheduling_mode

    if composite_scheduling_mode(function) is not None:
        # Prepared plans override this fallback with their real effects.
        # Deferred workflows can read live state and make arbitrary writes.
        return TimingAccess(TimingEffectScope.UNKNOWN, reads=True)
    if is_ha_tool(tool):
        live = current_snapshot().tools.get(reference_key(function))
        annotations = getattr(live.tool, "annotations", None) if live else None
        return (
            TimingAccess(NO_TIMING_WRITES, reads=True)
            if getattr(annotations, "read_only", None) is True
            else TimingAccess(TimingEffectScope.UNKNOWN)
        )
    try:
        if function.get("type") == "composite":
            from .functions.composite import _validate_resources

            _validate_resources(function)
        if isinstance(arguments, Mapping):
            consumed = {"timing"} if uses_action_timing(tool) else set()
            if supports_function_tool_delay(tool.get("spec", {})):
                consumed.add("delay")
            if consumed:
                arguments = {
                    key: value
                    for key, value in arguments.items()
                    if key not in consumed
                }
        effects: list[NativeTimingEffect] = []
        reads = False
        for leaf in _function_inputs(hass, function, {}):
            access = _function_access(hass, leaf, arguments)
            if access.writes is TimingEffectScope.UNKNOWN:
                return TimingAccess(TimingEffectScope.UNKNOWN)
            effects.extend(access.writes)
            reads = reads or access.reads
        return TimingAccess(tuple(effects), reads)
    except HomeAssistantError, RecursionError:
        return TimingAccess(TimingEffectScope.UNKNOWN)


def _function_access(
    hass: HomeAssistant,
    leaf: _FunctionInputs,
    arguments: Any,
) -> TimingAccess:
    function = leaf.function
    aliases = leaf.aliases
    if is_integration_owned_read_only_tool({"function": function}):
        return TimingAccess(NO_TIMING_WRITES, reads=True)
    if isinstance(arguments, Mapping):
        evaluation = _InputEvaluation(arguments)
        value = evaluation.project(leaf.template.exact, aliases, leaf.template.globals)
        if _known_input(value):
            # Forwarding known model data neither writes nor observes HA state.
            return TimingAccess(NO_TIMING_WRITES)
    name = native_service_name(function)
    if name is None or not isinstance(arguments, Mapping):
        return TimingAccess(TimingEffectScope.UNKNOWN)
    if name == "execute_service":
        actions = _validate_execute_service_request(
            {"list": evaluation.project(_argument_origin(aliases, "list").exact)}
        )
    else:
        action = dict(arguments)
        for field in _SERVICE_FIELDS.intersection(aliases):
            value = evaluation.project(aliases[field].exact)
            if not _known_input(value):
                return TimingAccess(TimingEffectScope.UNKNOWN)
            action[field] = value
        actions = [action]
    effects: list[NativeTimingEffect] = []
    for action in actions:
        if not isinstance(action, Mapping) or not _known_input(
            {key: action[key] for key in _SERVICE_FIELDS.intersection(action)}
        ):
            return TimingAccess(TimingEffectScope.UNKNOWN)
        prepared = prepare_service_arguments(action, replay=True)
        service_effects = native_service_timing_effects(
            hass, prepared["domain"], prepared["service"], prepared["service_data"]
        )
        if service_effects is None:
            return TimingAccess(TimingEffectScope.UNKNOWN)
        effects.extend(service_effects)
    return TimingAccess(tuple(effects))


def timing_effects_may_substitute(left: TimingEffects, right: TimingEffects) -> bool:
    """Compare possible substitutions, treating unknown write effects conservatively."""
    if left == NO_TIMING_WRITES or right == NO_TIMING_WRITES:
        return False
    return (
        left is TimingEffectScope.UNKNOWN
        or right is TimingEffectScope.UNKNOWN
        or any(effect.may_substitute_for(other) for effect in left for other in right)
    )


def _timing_effects_share_targets(left: TimingEffects, right: TimingEffects) -> bool:
    """Check ordering dependencies, including different writes to the same target."""
    if left == NO_TIMING_WRITES or right == NO_TIMING_WRITES:
        return False
    return (
        left is TimingEffectScope.UNKNOWN
        or right is TimingEffectScope.UNKNOWN
        or any(
            not effect.entities.isdisjoint(other.entities)
            for effect in left
            for other in right
        )
    )


@dataclass(frozen=True, slots=True)
class TimingRestriction:
    """Timing evidence retained across responses in a single turn."""

    intent: TimingIntent
    effects: TimingEffects
    established_now: tuple[NativeTimingEffect, ...] = ()

    def conflict(
        self, intent: TimingIntent, effects: TimingEffects
    ) -> ActionTimingError | None:
        if self.intent in (intent, TimingIntent.FUTURE) and intent in FUTURE_TIMING:
            return None
        if (
            intent is TimingIntent.IMMEDIATE
            and effects is not TimingEffectScope.UNKNOWN
            and effects
            and self.established_now
        ):
            unconfirmed = []
            for effect in effects:
                entities = effect.entities.difference(
                    *(
                        known.entities
                        for known in self.established_now
                        if effect.operation is not None
                        and effect.operation == known.operation
                    )
                )
                if entities:
                    unconfirmed.append(replace(effect, entities=entities))
            effects = tuple(unconfirmed)
        if self.intent == intent or not timing_effects_may_substitute(
            self.effects, effects
        ):
            return None
        if self.intent is TimingIntent.UNCLEAR:
            return ActionTimingError(
                "The action's timing is unclear. Ask the user when to perform it before retrying"
            )
        if self.intent in FUTURE_TIMING and intent is TimingIntent.IMMEDIATE:
            return ActionTimingError(
                "This write may substitute for a rejected future action. "
                "Correct the schedule or ask the user before performing it now"
            )
        return ActionTimingError(
            f"The earlier call selected timing.mode {self.intent}. Keep that mode or ask the user"
        )
