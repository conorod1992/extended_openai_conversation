"""Turn-local admission for writes that could substitute for a timed action."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .action_timing import (
    ActionTimingError,
    TimingIntent,
    scheduling_evidence_fields,
    without_timing_arguments,
)
from .execution_arguments import prepare_service_arguments
from .function_execution import supports_function_tool_delay
from .function_tool_policy import is_integration_owned_read_only_tool
from .ha_llm_tools import current_snapshot, is_ha_tool, reference_key
from .ha_service_compat import NativeTimingEffect, native_service_timing_effects
from .regex_execution import match_configured_property_keys
from .safety_hardening import _validate_execute_service_request
from .schema_references import local_pointer_parts, resolve_pointer

NATIVE_SERVICE_TOOLS = {"execute_service", "execute_service_single"}
FUTURE_TIMING = {TimingIntent.AT, TimingIntent.DELAY, TimingIntent.FUTURE}

type TimingEffects = tuple[NativeTimingEffect, ...] | None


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


def _static_native_service_name(
    function: Mapping[str, Any], dynamic: frozenset[str]
) -> str | None:
    name = native_service_name(function)
    if name == "execute_service":
        return name if "list" not in dynamic else None
    if dynamic & {"domain", "service", "service_data", "data", "entity_id"}:
        return None
    return name


def _composite_children(
    function: Mapping[str, Any], dynamic: frozenset[str]
) -> Iterator[tuple[Any, frozenset[str]]]:
    sequence = function.get("sequence")
    if isinstance(sequence, dict):
        sequence = [sequence]
    for child in sequence or ():
        yield child, dynamic
        if isinstance(child, dict) and (variable := child.get("response_variable")):
            dynamic = dynamic | {variable}


def _model_native_wrappers(
    function: Mapping[str, Any], dynamic: frozenset[str]
) -> Iterator[str]:
    if function.get("type") == "composite":
        for child, child_dynamic in _composite_children(function, dynamic):
            if isinstance(child, dict):
                yield from _model_native_wrappers(child, child_dynamic)
    elif name := _static_native_service_name(function, dynamic):
        yield name


def _custom_field_declarations(
    parameters: Mapping[str, Any], fields: set[str]
) -> tuple[set[str], list[str]]:
    """Resolve named root declarations without inspecting nested input schemas."""
    remaining = set(fields)
    patterns: set[str] = set()
    seen = set()
    pending = [parameters]
    while pending and remaining:
        schema = pending.pop()
        if not isinstance(schema, Mapping) or id(schema) in seen:
            continue
        seen.add(id(schema))
        if isinstance(properties := schema.get("properties"), Mapping):
            remaining.difference_update(properties)
        if isinstance(required := schema.get("required"), list):
            remaining.difference_update(key for key in required if isinstance(key, str))
        if isinstance(pattern_properties := schema.get("patternProperties"), Mapping):
            patterns.update(key for key in pattern_properties if isinstance(key, str))
        if isinstance(all_of := schema.get("allOf"), list):
            pending.extend(all_of)
        if "$ref" in schema:
            try:
                pending.append(
                    resolve_pointer(parameters, local_pointer_parts(schema["$ref"]))
                )
            except ValueError, KeyError, TypeError, IndexError:
                continue
    return remaining, sorted(patterns)


async def async_has_unconsumed_timing(
    hass: HomeAssistant,
    tool: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    timing_spec: Mapping[str, Any] | None,
    legacy_delay: bool,
) -> bool:
    """Check the model call's timing before its schema or native dispatch."""
    # Exact timing validation already handles its envelope and reserved
    # top-level keys. A declared field outside that contract can still be
    # ignored by a native wrapper, as can timing on a batch member.
    fields = scheduling_evidence_fields(
        without_timing_arguments(arguments, timing_spec)
        if timing_spec is not None
        else arguments
    )
    records = arguments.get("list")
    if not fields and not isinstance(records, list):
        return False
    function = tool["function"]
    wrappers: set[str] = set()
    if not is_ha_tool(tool):
        if function.get("type") == "composite":
            from .functions.composite import _validate_resources

            _validate_resources(function)
        wrappers.update(_model_native_wrappers(function, frozenset()))
    if wrappers:
        if legacy_delay:
            fields.discard("delay")
        return bool(fields) or (
            "execute_service" in wrappers
            and isinstance(records, list)
            and any(scheduling_evidence_fields(record) for record in records)
        )
    if timing_spec is not None or not fields:
        return False
    parameters = tool["spec"].get("parameters")
    if not isinstance(parameters, Mapping):
        return True
    remaining, patterns = _custom_field_declarations(parameters, fields)
    if not remaining or not patterns:
        return bool(remaining)
    matches = await hass.async_add_executor_job(
        match_configured_property_keys, sorted(remaining), patterns
    )
    return not all(matches)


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
        return _function_access(hass, function, arguments, frozenset())
    except HomeAssistantError, RecursionError:
        return TimingAccess(None)


def _function_access(
    hass: HomeAssistant,
    function: dict[str, Any],
    arguments: Any,
    dynamic: frozenset[str],
) -> TimingAccess:
    if is_integration_owned_read_only_tool({"function": function}):
        return TimingAccess((), reads=True)
    if function.get("type") == "composite":
        effects: list[NativeTimingEffect] = []
        reads = False
        children = False
        for child, child_dynamic in _composite_children(function, dynamic):
            children = True
            if not isinstance(child, dict):
                return TimingAccess(None)
            access = _function_access(hass, child, arguments, child_dynamic)
            if access.writes is None:
                return TimingAccess(None)
            effects.extend(access.writes)
            reads = reads or access.reads
        return TimingAccess(tuple(effects), reads) if children else TimingAccess(None)
    name = _static_native_service_name(function, dynamic)
    if name is None or not isinstance(arguments, Mapping):
        return TimingAccess(None)
    if name == "execute_service":
        actions = _validate_execute_service_request(arguments)
    else:
        actions = [arguments]
    effects = []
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
