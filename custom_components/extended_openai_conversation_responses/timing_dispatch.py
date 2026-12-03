"""Turn-local admission for writes that could substitute for a timed action."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .action_timing import ActionTimingError, TimingIntent
from .execution_arguments import prepare_service_arguments
from .function_tool_policy import is_integration_owned_read_only_tool
from .ha_llm_tools import current_snapshot, is_ha_tool, reference_key
from .ha_service_compat import NativeTimingEffect, native_service_timing_effects
from .safety_hardening import _validate_execute_service_request

NATIVE_SERVICE_TOOLS = {"execute_service", "execute_service_single"}
FUTURE_TIMING = {TimingIntent.AT, TimingIntent.DELAY, TimingIntent.FUTURE}

type TimingEffects = tuple[NativeTimingEffect, ...] | None


def action_timing_effects(
    hass: HomeAssistant, tool: dict[str, Any], arguments: Any
) -> TimingEffects:
    """Return known effects, an empty tuple for reads, or unknown write scope."""
    function = tool["function"]
    if is_ha_tool(tool):
        live = current_snapshot().tools.get(reference_key(function))
        annotations = getattr(live.tool, "annotations", None) if live else None
        return () if getattr(annotations, "read_only", None) is True else None
    try:
        if function.get("type") == "composite":
            from .functions.composite import _validate_resources

            _validate_resources(function)
        return _function_effects(hass, function, arguments, frozenset())
    except HomeAssistantError, RecursionError:
        return None


def _function_effects(
    hass: HomeAssistant,
    function: dict[str, Any],
    arguments: Any,
    dynamic: frozenset[str],
) -> TimingEffects:
    if is_integration_owned_read_only_tool({"function": function}):
        return ()
    if function.get("type") == "composite":
        sequence = function.get("sequence")
        if isinstance(sequence, dict):
            sequence = [sequence]
        if not sequence:
            return None
        effects: list[NativeTimingEffect] = []
        for child in sequence:
            if not isinstance(child, dict):
                return None
            child_effects = _function_effects(hass, child, arguments, dynamic)
            if child_effects is None:
                return None
            effects.extend(child_effects)
            if variable := child.get("response_variable"):
                dynamic = dynamic | {variable}
        return tuple(effects)
    if (
        function.get("type") != "native"
        or (name := function.get("name")) not in NATIVE_SERVICE_TOOLS
        or not isinstance(arguments, Mapping)
    ):
        return None
    if name == "execute_service":
        if "list" in dynamic:
            return None
        actions = _validate_execute_service_request(arguments)
    else:
        if dynamic & {"domain", "service", "service_data", "data", "entity_id"}:
            return None
        actions = [arguments]
    effects = []
    for action in actions:
        prepared = prepare_service_arguments(action, replay=True)
        service_effects = native_service_timing_effects(
            hass, prepared["domain"], prepared["service"], prepared["service_data"]
        )
        if service_effects is None:
            return None
        effects.extend(service_effects)
    return tuple(effects)


def timing_effects_may_substitute(left: TimingEffects, right: TimingEffects) -> bool:
    """Compare possible substitutions, treating unknown write effects conservatively."""
    if left == () or right == ():
        return False
    return (
        left is None
        or right is None
        or any(effect.may_substitute_for(other) for effect in left for other in right)
    )


def timing_effects_share_targets(left: TimingEffects, right: TimingEffects) -> bool:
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

    def conflict(
        self, intent: TimingIntent, effects: TimingEffects
    ) -> ActionTimingError | None:
        if self.intent in (intent, TimingIntent.FUTURE) and intent in FUTURE_TIMING:
            return None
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
