"""Pure execution preparation shared with failed-continuation replay checks."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .broadcast_input import prepare_native_broadcast_arguments
from .safety_hardening import _validate_execute_service_request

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


def prepare_service_arguments(
    arguments: Mapping[str, Any], *, replay: bool = False
) -> dict[str, Any]:
    """Resolve native service aliases and target representation before dispatch."""
    if not isinstance(arguments, Mapping) or any(
        not isinstance(key, str) for key in arguments
    ):
        raise HomeAssistantError(
            "Native service action must be an object with string keys"
        )
    data_key = "service_data" if "service_data" in arguments else "data"
    raw_data = arguments.get(data_key, {})
    if not isinstance(raw_data, Mapping) or any(
        not isinstance(key, str) for key in raw_data
    ):
        raise HomeAssistantError(f"{data_key} must be an object with string keys")
    if any(not isinstance(arguments.get(key), str) for key in ("domain", "service")):
        raise HomeAssistantError(
            "Native service execution requires a domain and service"
        )

    # HA lowercases the service selector. Preserve target IDs and service payloads.
    result = deepcopy(
        {
            key: value
            for key, value in arguments.items()
            if key not in {"service_data", "data", "entity_id"}
        }
    )
    for key in ("domain", "service"):
        result[key] = result[key].lower()
    data = deepcopy(dict(raw_data))
    entity_id = data.get("entity_id", deepcopy(arguments.get("entity_id")))
    if isinstance(entity_id, str):
        # A scalar is part of the service contract. Recovery still treats
        # a scalar and a singleton list as the same requested target.
        entity_id = (
            prepare_service_target(entity_id)
            if replay or "," in entity_id
            else entity_id.strip() or []
        )
    if entity_id is not None:
        data["entity_id"] = entity_id
    # Indirect selectors and entity-ID lists retain their handler-visible shape.
    # Presence can ignore empty selectors, but resolution and replay identity
    # must reflect the payload actually dispatched to arbitrary HA handlers.
    result["service_data"] = data
    return result


@dataclass(frozen=True)
class _ResponseIdentity:
    """Symbolic child output; never passed to an executor or template."""

    path: tuple[int, ...]


def execution_identity(
    function_config: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    identify_leaf: Callable[[Any], str] | None = None,
) -> Any:
    """Compare every child observer without rewriting Composite shared inputs."""

    def leaf(value: dict[str, Any]) -> Any:
        return identify_leaf(value) if identify_leaf is not None else value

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
                    return leaf(deepcopy(dict(inputs)))
            try:
                return leaf(prepare_execution_arguments(config, inputs, replay=True))
            except HomeAssistantError:
                # Replay comparison cannot prevalidate a later Composite child.
                # Preserve invalid inputs exactly so dispatch rejects at its own step.
                return leaf(deepcopy(dict(inputs)))
        shared = deepcopy(dict(inputs))
        identities = []
        shared_identity = None
        for index, child in enumerate(config.get("sequence", [])):
            child_path = (*path, index)
            if identify_leaf is not None and child.get("type") not in {
                "native",
                "composite",
            }:
                # Between response assignments every ordinary child observes the
                # same input snapshot. Hash it once, without retaining its payload.
                if shared_identity is None:
                    shared_identity = identify_leaf(shared)
                identities.append(shared_identity)
            else:
                identities.append(identity(child, shared, child_path))
            if variable := child.get("response_variable"):
                shared[variable] = _ResponseIdentity(child_path)
                shared_identity = None
        # Each nested composite has its own shared-input copy. Only its own
        # response_variable publishes an output to its parent's later siblings.
        return {"composite": identities}

    return identity(function_config, arguments, ())


def prepare_execution_arguments(
    function_config: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    replay: bool = False,
) -> dict[str, Any]:
    """Normalize only equivalences implemented by the selected executor.

    JSON Schema defaults are annotations, not executor defaults. Other tools keep
    their arguments intact, and list order remains significant for action batches.
    """
    if function_config.get("type") != "native":
        return deepcopy(dict(arguments))
    name = function_config.get("name")
    if name == "execute_service_single":
        return prepare_service_arguments(arguments, replay=replay)
    if name == "execute_service":
        actions = _validate_execute_service_request(arguments)
        prepared = [prepare_service_arguments(item, replay=replay) for item in actions]
        result = deepcopy(
            {key: value for key, value in arguments.items() if key != "list"}
        )
        result["list"] = prepared
        return result
    result = deepcopy(dict(arguments))
    if name == "send_broadcast":
        return prepare_native_broadcast_arguments(result)
    return result
