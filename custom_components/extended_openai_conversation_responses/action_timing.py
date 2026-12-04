"""Model-facing timing for configured Function Tools."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .local_time import wall_time_instants
from .schema_references import local_pointer_parts

ACTION_TIMING_OPTION = "action_timing"
_WALL_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")
_SCHEDULING_VALUE_KEYS = frozenset(
    {"delay", "schedule_at", "delay_seconds", "local_time"}
)
_TIMING_PROPERTIES = {
    "mode": {
        "type": "string",
        "enum": ["now", "delay", "at"],
        "description": "Perform now, after a delay, or at a specific date and time.",
    },
    "delay_seconds": {
        "type": ["integer", "null"],
        "minimum": 1,
        "description": "Positive whole seconds for delay mode only.",
    },
    "local_time": {
        "type": ["string", "null"],
        "description": "Home Assistant local YYYY-MM-DDTHH:MM:SS for at mode only.",
    },
}


class ActionTimingError(HomeAssistantError):
    """Timing input rejected before any action or job write."""


class TimingClarificationRequired(ActionTimingError):
    """Request confirmation without disclosing any tool payload."""

    def __init__(self) -> None:
        super().__init__("Please confirm which action should run and when.")


class TimingIntent(StrEnum):
    """Timing evidence available before a provider call is valid."""

    IMMEDIATE = "now"
    DELAY = "delay"
    AT = "at"
    FUTURE = "future"
    UNCLEAR = "unclear"


@dataclass(frozen=True, slots=True)
class ActionTiming:
    """Validated scheduling metadata, separate from the action arguments."""

    time_zone: str
    delay: timedelta | None = None
    due_at: datetime | None = None


def uses_action_timing(tool: Mapping[str, Any]) -> bool:
    return tool.get(ACTION_TIMING_OPTION) is True


def _references_legacy_delay(schema: Any) -> bool:
    """Look for local references to the property in retained schema positions."""
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        if not isinstance(node, Mapping):
            continue
        for keyword in ("$ref", "$dynamicRef", "$recursiveRef"):
            if keyword not in node:
                continue
            try:
                parts = local_pointer_parts(node[keyword])
            except ValueError:
                continue
            if parts[:2] == ("properties", "delay"):
                return True
        for keyword in (
            "properties",
            "patternProperties",
            "dependentSchemas",
            "dependencies",
            "$defs",
            "definitions",
        ):
            children = node.get(keyword)
            if isinstance(children, Mapping):
                pending.extend(children.values())
        pending.extend(
            node[keyword]
            for keyword in (
                "allOf",
                "anyOf",
                "oneOf",
                "not",
                "if",
                "then",
                "else",
                "items",
                "prefixItems",
                "contains",
                "propertyNames",
                "additionalProperties",
                "additionalItems",
                "unevaluatedItems",
                "unevaluatedProperties",
                "contentSchema",
            )
            if keyword in node
        )
    return False


def model_timing_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Project a compatible authored object schema without editing it."""
    from .function_execution import supports_function_tool_delay

    projected = deepcopy(spec)
    parameters = projected.setdefault("parameters", {})
    if (
        parameters.get("type", "object") != "object"
        or set(parameters)
        - {
            "type",
            "properties",
            "required",
            "additionalProperties",
            "title",
            "description",
        }
        or not isinstance(parameters.get("additionalProperties", True), bool)
    ):
        raise ActionTimingError(
            "Action timing needs a root object with named properties and no root "
            "constraints other than required and boolean additionalProperties"
        )
    parameters["type"] = "object"
    properties = parameters.setdefault("properties", {})
    required = parameters.setdefault("required", [])
    if "timing" in properties or "timing" in required:
        raise ActionTimingError(
            "Action timing reserves the top-level 'timing' input. Rename that input "
            "and its uses, or leave action_timing off"
        )
    if supports_function_tool_delay(spec):
        if "delay" in required:
            raise ActionTimingError(
                "Action timing can replace an optional legacy delay on the model "
                "path. Make 'delay' optional or leave action_timing off"
            )
        del properties["delay"]
        if _references_legacy_delay(parameters):
            raise ActionTimingError(
                "Action timing cannot replace the legacy input while the schema "
                "references 'delay'. Move references to a separate schema or leave action_timing off"
            )
    properties["timing"] = {
        "type": "object",
        "properties": deepcopy(_TIMING_PROPERTIES),
        "required": list(_TIMING_PROPERTIES) if spec.get("strict") else ["mode"],
        "additionalProperties": False,
    }
    required.append("timing")
    return projected


def _reserved_scheduling_keys(model_spec: Mapping[str, Any]) -> frozenset[str]:
    parameters = model_spec["parameters"]
    return _SCHEDULING_VALUE_KEYS.difference(
        parameters["properties"], parameters["required"]
    )


def timing_intent(arguments: Any, model_spec: Mapping[str, Any]) -> TimingIntent:
    """Use only the explicit mode and contradictory scheduling fields as evidence."""
    if not isinstance(arguments, Mapping) or any(
        arguments.get(key) is not None for key in _reserved_scheduling_keys(model_spec)
    ):
        return TimingIntent.UNCLEAR
    return _envelope_timing_intent(arguments.get("timing"))


def has_unmatched_scheduling_intent(
    arguments: Any, spec: Mapping[str, Any] | None = None
) -> bool:
    """Detect top-level timing evidence outside the selected tool's input contract."""
    if not isinstance(arguments, Mapping):
        return False
    fields = {key for key in _SCHEDULING_VALUE_KEYS if arguments.get(key) is not None}
    timing = arguments.get("timing")
    if (
        timing is not None
        and _envelope_timing_intent(timing) is not TimingIntent.IMMEDIATE
    ):
        fields.add("timing")
    if not fields or spec is None:
        return bool(fields)

    parameters = spec.get("parameters")
    if not isinstance(parameters, Mapping):
        return True
    properties = parameters.get("properties")
    required = parameters.get("required")
    return bool(
        fields.difference(
            properties if isinstance(properties, Mapping) else (),
            required if isinstance(required, list) else (),
        )
    )


def _envelope_timing_intent(timing: Any) -> TimingIntent:
    if not isinstance(timing, Mapping):
        return TimingIntent.UNCLEAR
    mode = timing.get("mode")
    if any(
        timing.get(key) is not None
        for key in _SCHEDULING_VALUE_KEYS - _TIMING_PROPERTIES.keys()
    ):
        return TimingIntent.UNCLEAR
    if mode == "delay" and timing.get("local_time") is None:
        return TimingIntent.DELAY
    if mode == "at" and timing.get("delay_seconds") is None:
        return TimingIntent.AT
    if mode == "now" and all(timing.get(key) is None for key in _SCHEDULING_VALUE_KEYS):
        return TimingIntent.IMMEDIATE
    return TimingIntent.UNCLEAR


def without_timing_arguments(
    arguments: Mapping[str, Any], model_spec: Mapping[str, Any]
) -> dict[str, Any]:
    """Ignore scheduling metadata when identifying a rejected model action."""
    reserved = _reserved_scheduling_keys(model_spec) | {"timing"}
    return {key: value for key, value in arguments.items() if key not in reserved}


def parse_action_timing(
    arguments: Any, model_spec: Mapping[str, Any], time_zone: str
) -> ActionTiming:
    """Validate the envelope without coercion or dependence on the current clock."""
    if not isinstance(arguments, Mapping):
        raise ActionTimingError("Function input must be an object")
    if _reserved_scheduling_keys(model_spec).intersection(arguments):
        raise ActionTimingError("Use the timing object for scheduling values")
    timing = arguments.get("timing")
    if not isinstance(timing, Mapping) or timing.keys() - _TIMING_PROPERTIES.keys():
        raise ActionTimingError("Provide a timing object with supported fields")
    mode = timing.get("mode")
    seconds = timing.get("delay_seconds")
    local_time = timing.get("local_time")
    if mode == "now" and seconds is None and local_time is None:
        return ActionTiming(time_zone)
    if mode == "delay" and local_time is None and type(seconds) is int and seconds > 0:
        try:
            return ActionTiming(time_zone, delay=timedelta(seconds=seconds))
        except OverflowError as err:
            raise ActionTimingError(
                "Delay exceeds the supported scheduling range"
            ) from err
    if mode == "at" and seconds is None:
        if not isinstance(local_time, str) or not _WALL_TIME.fullmatch(local_time):
            raise ActionTimingError(
                "Provide local_time as YYYY-MM-DDTHH:MM:SS in at mode"
            )
        zone = dt_util.get_time_zone(time_zone)
        if zone is None:
            raise ActionTimingError("Home Assistant's time zone is unavailable")
        try:
            instants = wall_time_instants(datetime.fromisoformat(local_time), zone)
        except ValueError, OverflowError:
            raise ActionTimingError(
                "local_time is outside the supported date and time range"
            ) from None
        if len(instants) != 1:
            raise ActionTimingError(
                "local_time falls in a skipped or repeated clock period. Choose an unambiguous time"
            )
        return ActionTiming(time_zone, due_at=instants.pop())
    raise ActionTimingError(
        "Use timing.mode now with no value, delay with positive whole delay_seconds, "
        "or at with local_time. Leave unused values absent or null"
    )


def check_exact_admission(
    hass: HomeAssistant, due_at: datetime, time_zone: str
) -> None:
    if hass.config.time_zone != time_zone:
        raise ActionTimingError(
            "Home Assistant's time zone changed. Ask the user to confirm the time in a new request"
        )
    if due_at <= dt_util.utcnow():
        raise ActionTimingError("Choose a local date and time still in the future")


def action_timing_prompt(time_zone: str, *, future_only: bool) -> str:
    """Provide trusted clock context for rounds that can use timing."""
    zone = dt_util.get_time_zone(time_zone)
    clock = (
        f"Home Assistant local date and time: "
        f"{dt_util.utcnow().astimezone(zone).isoformat(timespec='seconds')} ({time_zone}). "
        if zone is not None
        else "Home Assistant's time zone is unavailable. Do not schedule exact times. "
    )
    return (
        clock
        + "For tools with a timing input, set timing.mode to delay for a relative "
        "wait and give delay_seconds, or at for a clock time and give the complete "
        "Home Assistant local date and time in local_time without an offset. "
        "If the intended day is unclear, ask the user. If a clock time has already "
        "passed today and no day was specified, ask before choosing another day. "
        + (
            "This request requires a future action. Use delay or at. "
            if future_only
            else "Use now only when the user wants immediate execution. "
        )
        + "Keep the requested timing when correcting a tool call. If its timing is "
        "unclear, ask the user before retrying. Do not execute a failed scheduled "
        "action immediately through another tool. Confirm scheduling only from "
        "the saved action ID and local time returned by the tool."
    )
