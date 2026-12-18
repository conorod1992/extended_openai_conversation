"""Persistent migration for historical stock native Function Tool schemas."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, cast

import yaml

from .backup_input import check_decoded_structure
from .resource_limits import MAX_NATIVE_SERVICE_ACTIONS
from .yaml_serialization import dump_yaml, load_authored_config, validate_yaml_structure

SERVICE_DATA_DESCRIPTION = (
    "Any valid Home Assistant service data accepted by the selected service. Include "
    "a target such as entity_id, device_id, area_id, floor_id, or label_id. "
    "Service-specific fields are also allowed, for example brightness_pct, "
    "color_name, color_temp_kelvin, rgb_color, temperature, hvac_mode, transition, "
    "effect, or volume_level."
)
STATISTICS_PERIODS = ["5minute", "hour", "day", "week", "month", "year"]
STATISTICS_TYPES = [
    "change",
    "last_reset",
    "max",
    "mean",
    "min",
    "state",
    "sum",
]

_LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "delay": {
            "type": "object",
            "description": "Time to wait before execution",
            "properties": {
                "hours": {"type": "integer", "minimum": 0},
                "minutes": {"type": "integer", "minimum": 0},
                "seconds": {"type": "integer", "minimum": 0},
            },
        },
        "list": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "domain": {
                        "type": "string",
                        "description": "The domain of the service.",
                    },
                    "service": {
                        "type": "string",
                        "description": "The service to be called",
                    },
                    "service_data": {
                        "type": "object",
                        "description": (
                            "The service data object to indicate what to control."
                        ),
                        "properties": {
                            "entity_id": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "description": (
                                        "The entity_id retrieved from available "
                                        "devices. It must start with domain, followed "
                                        "by dot character."
                                    ),
                                },
                            },
                            "area_id": {
                                "type": "array",
                                "items": {
                                    "type": "string",
                                    "description": (
                                        "The id retrieved from areas. You can specify "
                                        "only area_id without entity_id to act on all "
                                        "entities in that area"
                                    ),
                                },
                            },
                        },
                    },
                },
                "required": ["domain", "service", "service_data"],
            },
        },
    },
}

_LEGACY_PRESET_EXECUTE_SERVICE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "list": {
            "type": "array",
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
                        "description": (
                            "Service data, including an entity_id, device_id, or "
                            "area_id target."
                        ),
                    },
                },
                "required": ["domain", "service", "service_data"],
            },
        }
    },
    "required": ["list"],
}

_LEGACY_PRESET_EXECUTE_SERVICE_SINGLE_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "domain": {
            "type": "string",
            "description": "The Home Assistant service domain.",
        },
        "service": {"type": "string", "description": "The service name to call."},
        "service_data": {
            "type": "object",
            "description": (
                "Service data, including an entity_id, device_id, or area_id target."
            ),
        },
    },
    "required": ["domain", "service", "service_data"],
}

_LEGACY_PRESET_GET_STATISTICS_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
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
        "start_time": {"type": "string", "description": "ISO 8601 start time."},
        "end_time": {"type": "string", "description": "ISO 8601 end time."},
        "period": {
            "type": "string",
            "enum": ["5minute", "hour", "day", "month"],
        },
        "units": {"type": "object"},
        "types": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["statistic_ids", "start_time", "end_time"],
}


def _service_data_schema(
    parameters: dict[str, Any], implementation: str
) -> dict[str, Any]:
    """Return service_data from one already-recognized historical schema."""
    properties = cast(dict[str, Any], parameters["properties"])
    if implementation == "execute_service_single":
        return cast(dict[str, Any], properties["service_data"])
    list_schema = cast(dict[str, Any], properties["list"])
    item_schema = cast(dict[str, Any], list_schema["items"])
    item_properties = cast(dict[str, Any], item_schema["properties"])
    return cast(dict[str, Any], item_properties["service_data"])


def _migrate_service_schema(tool: dict[str, Any], implementation: str) -> bool:
    """Upgrade only an exact historical stock service schema."""
    spec = tool.get("spec")
    if not isinstance(spec, dict) or "strict" in spec:
        return False
    parameters = spec.get("parameters")
    if not isinstance(parameters, dict):
        return False

    legacy_default = parameters == _LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS
    historical: tuple[dict[str, Any], ...]
    if implementation == "execute_service":
        historical = (
            _LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS,
            _LEGACY_PRESET_EXECUTE_SERVICE_PARAMETERS,
        )
    else:
        historical = (_LEGACY_PRESET_EXECUTE_SERVICE_SINGLE_PARAMETERS,)
    if parameters not in historical:
        return False

    # YAML aliases may share this schema with another Tool or backend payload.
    # Replace only the recognized Tool's owned provider schema, so later Tools
    # still compare their original fingerprints and custom siblings stay exact.
    parameters = deepcopy(parameters)
    spec = {**spec, "parameters": parameters}
    tool["spec"] = spec
    service_data = _service_data_schema(parameters, implementation)
    service_data["description"] = SERVICE_DATA_DESCRIPTION
    service_data["additionalProperties"] = True
    if implementation == "execute_service":
        properties = cast(dict[str, Any], parameters["properties"])
        list_schema = cast(dict[str, Any], properties["list"])
        list_schema["minItems"] = 1
        list_schema["maxItems"] = MAX_NATIVE_SERVICE_ACTIONS
    if legacy_default:
        parameters["required"] = ["list"]
    spec["strict"] = False
    return True


def _migrate_statistics_schema(tool: dict[str, Any]) -> bool:
    """Upgrade only the exact historical stock statistics schema."""
    spec = tool.get("spec")
    if not isinstance(spec, dict) or "strict" in spec:
        return False
    parameters = spec.get("parameters")
    if parameters != _LEGACY_PRESET_GET_STATISTICS_PARAMETERS:
        return False
    if not isinstance(parameters, dict):
        return False

    parameters = deepcopy(parameters)
    spec = {**spec, "parameters": parameters}
    tool["spec"] = spec
    properties = cast(dict[str, Any], parameters["properties"])
    cast(dict[str, Any], properties["period"]).update(
        {
            "enum": list(STATISTICS_PERIODS),
            "description": "Aggregation period; defaults to day.",
        }
    )
    cast(dict[str, Any], properties["units"]).update(
        {
            "description": (
                "Optional unit conversions keyed by Home Assistant unit class, "
                "for example power, energy, or temperature. Values are Home "
                "Assistant unit strings."
            ),
            "additionalProperties": {"type": "string"},
        }
    )
    cast(dict[str, Any], properties["types"]).update(
        {
            "items": {"type": "string", "enum": list(STATISTICS_TYPES)},
            "description": "Statistic value types to return; defaults to change.",
        }
    )
    spec["strict"] = False
    return True


def stock_execute_services_schema(tool: dict[str, Any]) -> bool:
    """Recognize the exact historical or already-migrated batch schema."""
    spec = tool.get("spec")
    if (
        not isinstance(spec, dict)
        or tool.get("function") != {"type": "native", "name": "execute_service"}
        or spec.keys() - {"name", "description", "parameters", "strict"}
    ):
        return False
    shape = {
        key: value for key, value in spec.items() if key not in {"name", "description"}
    }
    for parameters in (
        _LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS,
        _LEGACY_PRESET_EXECUTE_SERVICE_PARAMETERS,
    ):
        legacy = {"parameters": parameters}
        candidate = {"spec": legacy}
        if shape == legacy:
            return True
        _migrate_service_schema(candidate, "execute_service")
        if shape == candidate["spec"]:
            return True
    return False


def migrate_legacy_stock_native_function_tools(
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool]:
    """Persist current schemas only for exact historical stock native tools.

    Tool identity and presentation metadata are deliberately outside the fingerprint:
    spec.name, spec.description, enabled, guest_allowed, and Function Group membership
    may have been customized without changing the stock executable schema. They are
    therefore preserved value-for-value. Any schema change, including a strict setting
    or a changed parameter constraint, prevents migration.
    """
    check_decoded_structure(tools)
    migrated = [deepcopy(tool) for tool in tools]
    changed = False
    for tool in migrated:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function")
        if not isinstance(function, dict):
            continue
        implementation = function.get("name")
        if not isinstance(implementation, str) or function != {
            "type": "native",
            "name": implementation,
        }:
            continue
        if implementation in {"execute_service", "execute_service_single"}:
            changed = _migrate_service_schema(tool, implementation) or changed
        elif implementation == "get_statistics":
            changed = _migrate_statistics_schema(tool) or changed
    return migrated, changed


def migrate_legacy_stock_native_function_tools_yaml(value: Any) -> tuple[Any, bool]:
    """Return persistable YAML with exact historical stock schemas upgraded."""
    if not isinstance(value, (str, list)) or not value:
        return value, False
    try:
        parsed = load_authored_config(value) if isinstance(value, str) else value
    except yaml.YAMLError:
        return value, False
    if not isinstance(parsed, list):
        return value, False

    migrated, changed = migrate_legacy_stock_native_function_tools(parsed)
    if not changed:
        return value, False
    if not isinstance(value, str):
        return migrated, True
    serialized = dump_yaml(migrated, sort_keys=False)
    try:
        validate_yaml_structure(serialized)
    except yaml.YAMLError:
        return value, False
    return serialized, True
