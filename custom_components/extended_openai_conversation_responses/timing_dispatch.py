"""Turn-local admission for writes that could substitute for a timed action."""

from collections.abc import Generator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from jinja2 import TemplateError, nodes
from jinja2.filters import do_list

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import TemplateEnvironment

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
_MISSING = object()
_SERVICE_FIELDS = frozenset({"domain", "service", "service_data", "data", "entity_id"})

type TimingEffects = tuple[NativeTimingEffect, ...] | None
type _ArgumentPath = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class _InputPath:
    parts: _ArgumentPath
    require_list: bool = False


@dataclass(frozen=True, slots=True)
class _InputList:
    items: tuple[_InputPath, ...]


type _InputProjection = _InputPath | _InputList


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
    output: nodes.Expr, environment: TemplateEnvironment
) -> _InputProjection | None:
    require_list = False
    if (
        isinstance(output, nodes.Filter)
        and environment.filters.get(output.name) is do_list
        and not (output.args or output.kwargs or output.dyn_args or output.dyn_kwargs)
        and output.node is not None
    ):
        output = output.node
        require_list = True
    if path := _argument_path(output):
        return _InputPath(path, require_list)
    if isinstance(output, nodes.List):
        items = []
        for item in output.items:
            if not (path := _argument_path(item)):
                return None
            items.append(_InputPath(path))
        return _InputList(tuple(items))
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
            inputs, unshadowed, _template_projection(output.nodes[0], environment)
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
    if isinstance(exact, _InputPath) and not exact.require_list:
        combined = (*exact.parts, *tail)
        if len(combined) <= _MAX_ARGUMENT_PATH:
            return _ArgumentOrigin(frozenset({combined}), _InputPath(combined))
    return _ArgumentOrigin(origin.inputs)


def _resolve_projection(
    projection: _InputProjection | None, aliases: _ArgumentAliases
) -> _InputProjection | None:
    if isinstance(projection, _InputPath):
        result = _path_origin(aliases, projection.parts).exact
        if projection.require_list and isinstance(result, _InputPath):
            return replace(result, require_list=True)
        return result
    if isinstance(projection, _InputList):
        items = []
        for item in projection.items:
            result = _path_origin(aliases, item.parts).exact
            if not isinstance(result, _InputPath):
                return None
            items.append(result)
        return _InputList(tuple(items))
    return None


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
        _resolve_projection(template.exact, aliases),
    )


def _read_argument_path(arguments: Mapping[str, Any], path: _ArgumentPath) -> Any:
    value: Any = arguments
    for part in path:
        if isinstance(value, Mapping) and isinstance(part, str):
            value = value.get(part, _MISSING)
        elif (
            isinstance(value, list)
            and isinstance(part, int)
            and -len(value) <= part < len(value)
        ):
            value = value[part]
        else:
            return _MISSING
    return value


def _project_argument(
    arguments: Mapping[str, Any], projection: _InputProjection | None
) -> Any:
    if isinstance(projection, _InputPath):
        value = _read_argument_path(arguments, projection.parts)
        return (
            _MISSING
            if projection.require_list and not isinstance(value, list)
            else value
        )
    if isinstance(projection, _InputList):
        items = [_project_argument(arguments, item) for item in projection.items]
        return _MISSING if any(item is _MISSING for item in items) else items
    return _MISSING


def _visible_sources(
    arguments: Mapping[str, Any], origin: _ArgumentOrigin
) -> Generator[tuple[Any, bool]]:
    """Prefer a proved value, otherwise use only the explicit input paths."""
    projected = _project_argument(arguments, origin.exact)
    if projected is not _MISSING:
        yield projected, True
        return
    for path in origin.inputs:
        value = _read_argument_path(arguments, path)
        if value is not _MISSING:
            yield value, False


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
        return True, None
    if not isinstance(arguments, Mapping) or not _native_timing_evidence(
        {}, arguments.get("list"), recognizable=True
    ):
        return False, None
    if hass is None:
        return True, None
    access = action_timing_access(
        hass, {"function": {"type": "native", "name": "execute_service"}}, arguments
    )
    return True, access.writes


def _visible_native_timing(arguments: Mapping[str, Any], leaf: _FunctionInputs) -> bool:
    """Inspect only the timing slots and records this native wrapper can receive."""
    name = native_service_name(leaf.function)
    if name is None:
        return False
    aliases = leaf.aliases
    for field in SCHEDULING_ARGUMENT_FIELDS.intersection(aliases):
        origin = aliases[field]
        if origin.exact == _InputPath((field,)):
            # The root ownership check below handles an unchanged argument.
            continue
        if any(
            _native_timing_evidence({field: value})
            for value, _ in _visible_sources(arguments, origin)
        ):
            return True
    if name != "execute_service":
        return False
    origin = _argument_origin(aliases, "list")
    return any(
        _native_timing_evidence({}, records, recognizable=not exact)
        for records, exact in _visible_sources(arguments, origin)
    )


def check_materialized_native_timing(
    arguments: Mapping[str, Any], records: list[Any] | None = None
) -> None:
    """Validate all actual records before a model-origin native dispatch."""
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
) -> tuple[bool, set[str]]:
    """Check model timing before argument recovery and remember business inputs."""
    execution_arguments = (
        without_timing_arguments(arguments, timing_spec)
        if timing_spec is not None
        else arguments
    )
    if legacy_delay:
        execution_arguments = {
            key: value for key, value in execution_arguments.items() if key != "delay"
        }
    fields = scheduling_evidence_fields(execution_arguments)
    function = tool["function"]
    composite = function.get("type") == "composite"
    if not fields and not composite and not isinstance(arguments.get("list"), list):
        return False, set()
    leaves: tuple[_FunctionInputs, ...] = ()
    if not is_ha_tool(tool):
        if composite:
            from .functions.composite import _validate_resources

            _validate_resources(function)
        leaves = tuple(_function_inputs(hass, function, {}))
    if any(_visible_native_timing(execution_arguments, leaf) for leaf in leaves):
        return True, set()
    if not fields:
        return False, set()
    native = any(native_service_name(leaf.function) for leaf in leaves)
    if native:
        eligible: set[str] = set()
        for leaf in leaves:
            eligible.update(leaf.template.unshadowed.difference(leaf.aliases))
        if not fields <= eligible:
            return True, set()
    elif timing_spec is not None:
        return False, set()
    parameters = tool["spec"].get("parameters")
    if not isinstance(parameters, Mapping):
        return True, set()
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
        return False, fields if native else set()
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
        return True, set()
    return False, fields if native else set()


@dataclass(frozen=True, slots=True)
class TimingAccess:
    """Effects relevant to admission and observations relevant to ordering."""

    writes: TimingEffects
    reads: bool = False

    def depends_on(self, earlier: TimingAccess) -> bool:
        # A read-only contract proves no writes. It says nothing about which
        # state the tool reads, so preserve its order relative to held writes.
        return (
            (self.reads and earlier.writes != ())
            or (earlier.reads and self.writes != ())
            or _timing_effects_share_targets(self.writes, earlier.writes)
        )


def action_timing_access(
    hass: HomeAssistant, tool: dict[str, Any], arguments: Any
) -> TimingAccess:
    """Project known writes and read-only operations without executing the tool."""
    function = tool["function"]
    if is_ha_tool(tool):
        live = current_snapshot().tools.get(reference_key(function))
        annotations = getattr(live.tool, "annotations", None) if live else None
        return (
            TimingAccess((), reads=True)
            if getattr(annotations, "read_only", None) is True
            else TimingAccess(None)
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
            if access.writes is None:
                return TimingAccess(None)
            effects.extend(access.writes)
            reads = reads or access.reads
        return TimingAccess(tuple(effects), reads)
    except HomeAssistantError, RecursionError:
        return TimingAccess(None)


def _function_access(
    hass: HomeAssistant,
    leaf: _FunctionInputs,
    arguments: Any,
) -> TimingAccess:
    function = leaf.function
    aliases = leaf.aliases
    if is_integration_owned_read_only_tool({"function": function}):
        return TimingAccess((), reads=True)
    if isinstance(arguments, Mapping):
        projection = _resolve_projection(leaf.template.exact, aliases)
        if _project_argument(arguments, projection) is not _MISSING:
            # Forwarding known model data neither writes nor observes HA state.
            return TimingAccess(())
    name = native_service_name(function)
    if name is None or not isinstance(arguments, Mapping):
        return TimingAccess(None)
    if name == "execute_service":
        actions = _validate_execute_service_request(
            {
                "list": _project_argument(
                    arguments, _argument_origin(aliases, "list").exact
                )
            }
        )
    else:
        action = dict(arguments)
        for field in _SERVICE_FIELDS.intersection(aliases):
            value = _project_argument(arguments, aliases[field].exact)
            if value is _MISSING:
                return TimingAccess(None)
            action[field] = value
        actions = [action]
    effects: list[NativeTimingEffect] = []
    for action in actions:
        prepared = prepare_service_arguments(action, replay=True)
        service_effects = native_service_timing_effects(
            hass, prepared["domain"], prepared["service"], prepared["service_data"]
        )
        if service_effects is None:
            return TimingAccess(None)
        effects.extend(service_effects)
    return TimingAccess(tuple(effects))


def timing_effects_may_substitute(left: TimingEffects, right: TimingEffects) -> bool:
    """Compare possible substitutions, treating unknown write effects conservatively."""
    if left == () or right == ():
        return False
    return (
        left is None
        or right is None
        or any(effect.may_substitute_for(other) for effect in left for other in right)
    )


def _timing_effects_share_targets(left: TimingEffects, right: TimingEffects) -> bool:
    """Check ordering dependencies, including different writes to the same target."""
    if left == () or right == ():
        return False
    return (
        left is None
        or right is None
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
        if intent is TimingIntent.IMMEDIATE and effects and self.established_now:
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
