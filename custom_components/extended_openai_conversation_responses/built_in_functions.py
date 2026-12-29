"""Authoritative catalogue of user-exposable built-in Function Tool presets."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .action_timing import ACTION_TIMING_OPTION
from .native_function_schema_migration import stock_execute_services_schema
from .resource_limits import MAX_NATIVE_SERVICE_ACTIONS
from .safety_hardening import (
    MAX_HISTORY_ENTITY_IDS,
    MAX_HISTORY_SPAN,
    MAX_STATISTIC_SPAN_BY_PERIOD,
)
from .state_history_contract import LAST_STATE_LOOKBACK_DAYS

_SERVICE_DATA_DESCRIPTION = (
    "Any valid Home Assistant service data accepted by the selected service. Include "
    "a target such as entity_id, device_id, area_id, floor_id, or label_id. "
    "Service-specific fields are also allowed, for example brightness_pct, "
    "color_name, color_temp_kelvin, rgb_color, temperature, hvac_mode, transition, "
    "effect, or volume_level."
)
_STATISTICS_PERIODS = list(MAX_STATISTIC_SPAN_BY_PERIOD)
_STATISTICS_TYPES = [
    "change",
    "last_reset",
    "max",
    "mean",
    "min",
    "state",
    "sum",
]


def _preset(
    label: str,
    implementation: str,
    description: str,
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
    *,
    strict: bool | None = None,
    action_timing: bool = False,
) -> dict[str, Any]:
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
    }
    if required:
        parameters["required"] = required
    spec: dict[str, Any] = {
        "name": implementation,
        "description": description,
        "parameters": parameters,
    }
    if strict is not None:
        spec["strict"] = strict
    function = {"type": "native", "name": implementation}
    if implementation == "get_statistics":
        function["statistics_format"] = "measurements"
    return {
        "label": label,
        "implementation": implementation,
        "tool": {
            "spec": spec,
            "function": function,
            **({ACTION_TIMING_OPTION: True} if action_timing else {}),
        },
    }


def _state_history_preset(
    label: str, name: str, description: str, *, last_change: bool = False
) -> dict[str, Any]:
    properties = {
        "entity_id": {
            "type": "string",
            "description": "One resolved Assist-exposed entity ID.",
        },
        "state": {
            "type": "string",
            "description": (
                "Exact raw HA state, for example on in 'on (Open)' for a door binary sensor. "
                "Use the device context and entity domain. "
                + (
                    "Omit to match any known raw state transition."
                    if last_change
                    else "Use the raw value without the label or unit."
                )
            ),
        },
        "start_time": {
            "type": "string",
            "description": "Inclusive ISO 8601 start time.",
        },
        "end_time": {"type": "string", "description": "Exclusive ISO 8601 end time."},
    }
    if last_change:
        description += (
            f" Supply both times for an explicit window or omit both to search the last "
            f"{LAST_STATE_LOOKBACK_DAYS} days. The result states the effective window."
        )
    return _preset(
        label,
        name,
        description
        + f" Explicit windows may span at most {MAX_HISTORY_SPAN.days} days. Use get_history for timelines or historical attributes.",
        properties,
        ["entity_id"] if last_change else list(properties),
    )


BUILT_IN_FUNCTION_PRESETS: tuple[dict[str, Any], ...] = (
    _preset(
        "Add automation",
        "add_automation",
        "Create a Home Assistant automation from a complete YAML configuration.",
        {
            "automation_config": {
                "type": "string",
                "description": "A complete Home Assistant automation in valid YAML.",
            }
        },
        ["automation_config"],
    ),
    _preset(
        "Send broadcast",
        "send_broadcast",
        (
            "Queue a spoken Broadcast announcement for an Assist Satellite destination "
            "or the whole home. Use a Home Assistant area, device, floor, label, or "
            "satellite name as destination. Busy satellites wait for idle. "
            "A successful call confirms queue admission. Report delivery separately."
        ),
        {
            "message": {
                "type": "string",
                "description": "The exact message to announce.",
            },
            "destination": {
                "type": "string",
                "description": (
                    "Target area, device, floor, label, or Assist Satellite name. "
                    "Omit only when whole_home is true."
                ),
            },
            "whole_home": {
                "type": "boolean",
                "description": (
                    "Send to every announcement-capable Assist Satellite except the "
                    "originating satellite."
                ),
            },
        },
        ["message"],
    ),
    _preset(
        "Execute services",
        "execute_service",
        (
            "Run Home Assistant actions on exposed targets, including actions that "
            "return data. Supply action-specific fields inside service_data. For "
            "a forecast, call weather.get_forecasts with an exposed weather entity "
            "and set service_data.type to hourly or daily, as supported by the entity."
        ),
        {
            "list": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_NATIVE_SERVICE_ACTIONS,
                "items": {
                    "type": "object",
                    "properties": {
                        "domain": {
                            "type": "string",
                            "description": "The Home Assistant service domain.",
                        },
                        "service": {
                            "type": "string",
                            "description": "The service name to call.",
                        },
                        "service_data": {
                            "type": "object",
                            "description": _SERVICE_DATA_DESCRIPTION,
                            "additionalProperties": True,
                        },
                    },
                    "required": ["domain", "service", "service_data"],
                },
            }
        },
        ["list"],
        strict=False,
        action_timing=True,
    ),
    _preset(
        "Get entity history",
        "get_history",
        "Retrieve historical state data for exposed Home Assistant entities.",
        {
            "entity_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Entity IDs to retrieve history for.",
                "minItems": 1,
                "maxItems": MAX_HISTORY_ENTITY_IDS,
            },
            "start_time": {
                "type": "string",
                "description": "Optional ISO 8601 start time; defaults to one day ago.",
            },
            "end_time": {
                "type": "string",
                "description": (
                    "Optional ISO 8601 end time; defaults to one day after start_time."
                ),
            },
            "include_start_time_state": {"type": "boolean"},
            "significant_changes_only": {"type": "boolean"},
            "minimal_response": {"type": "boolean"},
            "no_attributes": {"type": "boolean"},
        },
        ["entity_ids"],
    ),
    _state_history_preset(
        "Get time in state",
        "get_time_in_state",
        "Find how long the entity was in a raw state during the window, including a trustworthy carried-in state. Describe partial duration as observed only.",
    ),
    _state_history_preset(
        "Get last state change",
        "get_last_state_change",
        "Find the latest confirmed change between known raw states, optionally into a target state. If change_status is latest_observed, a later change could be missing. Distinguish none from unknown.",
        last_change=True,
    ),
    _state_history_preset(
        "Check whether a state occurred",
        "state_occurred_within_range",
        "Check whether the entity was in the raw state at any time in the window, including a trustworthy carried-in state. occurred is true, false, or null for unknown.",
    ),
    _state_history_preset(
        "Count state entries",
        "count_state_entries",
        "Count confirmed transitions from a different known raw state into the target state. A carried-in state contributes zero entries. Report partial counts as observed only.",
    ),
    _preset(
        "Get energy configuration",
        "get_energy",
        "Retrieve Home Assistant energy dashboard configuration and preferences.",
    ),
    _preset(
        "Get statistics with units",
        "get_statistics",
        "Read Home Assistant statistics with units and an effective local window. "
        "Use each series' returned unit. Missing or unsupported values are unknown, never zero.",
        {
            "statistic_ids": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 100,
                "description": (
                    "Statistic IDs to retrieve. Entity-backed IDs must be exposed to "
                    "Assist; external integration statistics are also supported."
                ),
            },
            "start_time": {
                "type": "string",
                "description": "ISO 8601 start with time zone.",
            },
            "end_time": {
                "type": "string",
                "description": "ISO 8601 end with time zone, exclusive by default. For yesterday use today's local midnight.",
            },
            "end_mode": {
                "type": "string",
                "enum": ["exclusive", "include_period"],
                "description": "Use exclusive unless the user also wants the calendar period starting at the end. include_period applies only to day, week, month or year.",
            },
            "period": {
                "type": "string",
                "enum": _STATISTICS_PERIODS,
                "description": "Default day. Calendar periods expand to whole local days, weeks (Monday start), months or years. Hour and 5minute select bucket starts in the requested interval.",
            },
            "units": {
                "type": "object",
                "description": (
                    'Optional unit conversions by Home Assistant unit class, e.g. {"temperature":"°F","energy":"kWh"}. '
                    "Omit for Home Assistant display units."
                ),
                "additionalProperties": {"type": "string"},
            },
            "types": {
                "type": "array",
                "items": {"type": "string", "enum": _STATISTICS_TYPES},
                "minItems": 1,
                "description": "Omit for change on cumulative series and mean on other series. last_reset is a timestamp.",
            },
        },
        ["statistic_ids", "start_time", "end_time"],
        strict=False,
    ),
    _preset(
        "Get current user",
        "get_user_from_user_id",
        "Return the current Home Assistant user's display name.",
    ),
)


def execute_services_preset() -> dict[str, Any]:
    """Return a detached copy of the maintained timing-aware preset."""
    return deepcopy(
        next(
            preset["tool"]
            for preset in BUILT_IN_FUNCTION_PRESETS
            if preset["implementation"] == "execute_service"
        )
    )


def can_upgrade_execute_services(tool: dict[str, Any]) -> bool:
    """Offer the upgrade only on an unmodified batch action contract."""
    return tool.get(ACTION_TIMING_OPTION) is not True and (
        stock_execute_services_schema(tool)
        or (
            tool.get("function") == {"type": "native", "name": "execute_service"}
            and isinstance(spec := tool.get("spec"), dict)
            and not (spec.keys() - {"name", "description", "strict", "parameters"})
            and spec.get("strict") is False
            and spec.get("parameters")
            == execute_services_preset()["spec"]["parameters"]
        )
    )


def timing_upgrade_tools(tools: Any) -> list[str]:
    """Project backend-verified eligibility without changing authored cards."""
    return (
        [
            tool["spec"]["name"]
            for tool in tools
            if isinstance(tool, dict)
            and can_upgrade_execute_services(tool)
            and isinstance(tool["spec"].get("name"), str)
        ]
        if isinstance(tools, list)
        else []
    )


def built_in_function_catalog(
    configured_tools: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return isolated catalogue metadata with configured implementations marked."""
    used = {
        tool.get("function", {}).get("name")
        for tool in configured_tools or []
        if tool.get("function", {}).get("type") == "native"
    }
    result = deepcopy(list(BUILT_IN_FUNCTION_PRESETS))
    for preset in result:
        preset["already_configured"] = preset["implementation"] in used
    return result


def editor_presets(catalog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Provide distinct editor choices without adding new executable names."""
    choices = []
    for item in catalog:
        if item["implementation"] == "add_automation":
            for mode, label, description in (
                (
                    "propose",
                    "Propose an automation for review",
                    "Prepare a Home Assistant automation for review. Return the proposed YAML to the user. Nothing is saved or activated.",
                ),
                (
                    "managed",
                    "Create an automation in eoai_automations.yaml",
                    "Create a Home Assistant automation in the dedicated EOAI automation file.",
                ),
            ):
                variant = deepcopy(item)
                variant["implementation"] += "_" + mode
                variant["label"] = label
                variant["tool"]["function"]["automation_mode"] = mode
                variant["tool"]["spec"]["description"] = description
                choices.append(variant)
            item = {**item, "label": "Create an automation in shared automations.yaml"}
        choices.append(item)
    return choices
