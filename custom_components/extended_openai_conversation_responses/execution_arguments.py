"""Pure execution preparation shared with failed-continuation replay checks."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from .broadcast_input import prepare_native_broadcast_arguments

SERVICE_TARGET_KEYS = ("entity_id", "area_id", "device_id", "floor_id", "label_id")


def prepare_service_target(value: Any) -> Any:
    """Normalize selector strings without dropping malformed non-string values."""
    if value is None:
        return None
    items = value if isinstance(value, list) else [value]
    return [
        part.strip() if isinstance(part, str) else part
        for item in items
        for part in (item.split(",") if isinstance(item, str) else [item])
        if not isinstance(part, str) or part.strip()
    ]


def prepare_service_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve native service aliases and target representation before dispatch."""
    result = deepcopy(dict(arguments))
    # HA dispatch lowercases both names. Canonicalize before authorization and
    # receipt/replay preparation without rewriting target IDs or payload data.
    for key in ("domain", "service"):
        if isinstance(name := result.get(key), str):
            result[key] = name.lower()
    data = dict(result.get("service_data", result.get("data", {})))
    entity_id = data.get("entity_id", result.get("entity_id"))
    if isinstance(entity_id, str):
        entity_id = prepare_service_target(entity_id)
    if entity_id is not None:
        data["entity_id"] = entity_id
    # Indirect selectors and entity-ID lists retain their handler-visible shape.
    # Presence can ignore empty selectors, but resolution and replay identity
    # must reflect the payload actually dispatched to arbitrary HA handlers.
    result.pop("data", None)
    result.pop("entity_id", None)
    result["service_data"] = data
    return result


@dataclass(frozen=True)
class _ResponseIdentity:
    """Symbolic child output; never passed to an executor or template."""

    path: tuple[int, ...]


def execution_identity(
    function_config: Mapping[str, Any], arguments: Mapping[str, Any]
) -> Any:
    """Compare every child observer without rewriting Composite shared inputs."""

    def identity(
        config: Mapping[str, Any], inputs: Mapping[str, Any], path: tuple[int, ...]
    ) -> Any:
        if config.get("type") != "composite":
            # Only the mapping this executor reads can prevent preparation. A
            # single service ignores "list", and service_data takes precedence
            # over "data", even when a response replaces one of those inputs.
            if config.get("type") == "native":
                name = config.get("name")
                mapping = (
                    inputs.get("service_data", inputs.get("data"))
                    if name == "execute_service_single"
                    else inputs.get("list")
                    if name == "execute_service"
                    else None
                )
                if isinstance(mapping, _ResponseIdentity):
                    return deepcopy(dict(inputs))
            return prepare_execution_arguments(config, inputs)
        shared = deepcopy(dict(inputs))
        identities = []
        for index, child in enumerate(config.get("sequence", [])):
            child_path = (*path, index)
            identities.append(identity(child, shared, child_path))
            if variable := child.get("response_variable"):
                shared[variable] = _ResponseIdentity(child_path)
        # Each nested composite has its own shared-input copy. Only its own
        # response_variable publishes an output to its parent's later siblings.
        return {"composite": identities}

    return identity(function_config, arguments, ())


def prepare_execution_arguments(
    function_config: Mapping[str, Any], arguments: Mapping[str, Any]
) -> dict[str, Any]:
    """Normalize only equivalences implemented by the selected executor.

    JSON Schema defaults are annotations, not executor defaults. Other tools keep
    their arguments intact, and list order remains significant for action batches.
    """
    result = deepcopy(dict(arguments))
    if function_config.get("type") != "native":
        return result
    name = function_config.get("name")
    if name == "execute_service_single":
        return prepare_service_arguments(result)
    if name == "execute_service":
        result["list"] = [
            prepare_service_arguments(item) for item in result.get("list", [])
        ]
    elif name == "send_broadcast":
        return prepare_native_broadcast_arguments(result)
    return result
