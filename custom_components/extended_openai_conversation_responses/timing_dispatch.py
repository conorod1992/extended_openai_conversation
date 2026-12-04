"""Turn-local admission for writes that could substitute for a timed action."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .action_timing import ActionTimingError, TimingIntent
from .execution_arguments import prepare_service_arguments
from .function_execution import supports_function_tool_delay
from .function_tool_policy import is_integration_owned_read_only_tool
from .ha_llm_tools import current_snapshot, is_ha_tool, reference_key
from .ha_service_compat import NativeTimingEffect, native_service_timing_effects
from .safety_hardening import _validate_execute_service_request

NATIVE_SERVICE_TOOLS = {"execute_service", "execute_service_single"}
FUTURE_TIMING = {TimingIntent.AT, TimingIntent.DELAY, TimingIntent.FUTURE}

type TimingEffects = tuple[NativeTimingEffect, ...] | None


def supports_legacy_action_delay(tool: Mapping[str, Any]) -> bool:
    """Apply the legacy scheduling schema only to integration-dispatched tools."""
    return not is_ha_tool(tool) and supports_function_tool_delay(tool["spec"])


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
        sequence = function.get("sequence")
        if isinstance(sequence, dict):
            sequence = [sequence]
        if not sequence:
            return TimingAccess(None)
        effects: list[NativeTimingEffect] = []
        reads = False
        for child in sequence:
            if not isinstance(child, dict):
                return TimingAccess(None)
            access = _function_access(hass, child, arguments, dynamic)
            if access.writes is None:
                return TimingAccess(None)
            effects.extend(access.writes)
            reads = reads or access.reads
            if variable := child.get("response_variable"):
                dynamic = dynamic | {variable}
        return TimingAccess(tuple(effects), reads)
    if (
        function.get("type") != "native"
        or (name := function.get("name")) not in NATIVE_SERVICE_TOOLS
        or not isinstance(arguments, Mapping)
    ):
        return TimingAccess(None)
    if name == "execute_service":
        if "list" in dynamic:
            return TimingAccess(None)
        actions = _validate_execute_service_request(arguments)
    else:
        if dynamic & {"domain", "service", "service_data", "data", "entity_id"}:
            return TimingAccess(None)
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
