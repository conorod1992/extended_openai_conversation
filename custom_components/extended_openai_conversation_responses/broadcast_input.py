"""Normalize Broadcast inputs without consulting permissions or registries."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, TypedDict, cast

from homeassistant.core import valid_entity_id
from homeassistant.exceptions import HomeAssistantError

from .strict_json import has_surrogate

DEFAULT_TTL_SECONDS = 120
MAX_BROADCAST_MESSAGE_CHARACTERS = 4096
MAX_BROADCAST_TARGETS = 32
_MAX_DESTINATION_LENGTH = 255
_UNSET = object()


class BroadcastSelectors(TypedDict, total=False):
    entity_ids: list[str]
    device_ids: list[str]
    area_ids: list[str]
    floor_ids: list[str]
    label_ids: list[str]


@dataclass(frozen=True, slots=True)
class BroadcastInput:
    message: str
    whole_home: bool
    destination: str | None
    selectors: BroadcastSelectors
    ttl_seconds: int


def _destination_text(value: object) -> str:
    if not isinstance(value, str):
        raise HomeAssistantError("Broadcast destinations must be nonempty text")
    if len(value) > _MAX_DESTINATION_LENGTH:
        raise HomeAssistantError("Broadcast destination limit reached")
    normalized = value.strip()
    if not normalized or has_surrogate(normalized):
        raise HomeAssistantError("Broadcast destinations must be nonempty text")
    return normalized


def validate_broadcast_input(
    message: object,
    *,
    whole_home: object = False,
    destination: object = _UNSET,
    entity_ids: object = None,
    device_ids: object = None,
    area_ids: object = None,
    floor_ids: object = None,
    label_ids: object = None,
    ttl_seconds: object = DEFAULT_TTL_SECONDS,
) -> BroadcastInput:
    """Validate the full request before a send or delayed tool is admitted."""
    if not isinstance(message, str):
        raise HomeAssistantError("Broadcast message must be text")
    if len(message) > MAX_BROADCAST_MESSAGE_CHARACTERS:
        raise HomeAssistantError(
            f"Broadcast message exceeds {MAX_BROADCAST_MESSAGE_CHARACTERS} characters"
        )
    text = message.strip()
    if not text:
        raise HomeAssistantError("Broadcast message cannot be empty")
    if has_surrogate(text):
        raise HomeAssistantError("Broadcast message contains invalid Unicode")
    if not any(character.isalnum() for character in text):
        raise HomeAssistantError("Broadcast message must contain a letter or number")
    if not isinstance(whole_home, bool):
        raise HomeAssistantError("Broadcast whole_home must be true or false")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool):
        raise HomeAssistantError("Broadcast ttl_seconds must be an integer")

    name = None if destination is _UNSET else _destination_text(destination)
    selectors: dict[str, list[str]] = {}
    count = 0
    for key, values in (
        ("entity_ids", entity_ids),
        ("device_ids", device_ids),
        ("area_ids", area_ids),
        ("floor_ids", floor_ids),
        ("label_ids", label_ids),
    ):
        if values is None:
            continue
        if not isinstance(values, list):
            raise HomeAssistantError("Broadcast destination selectors must be lists")
        count += len(values)
        if count > MAX_BROADCAST_TARGETS:
            raise HomeAssistantError("Broadcast destination limit reached")
        ids = [_destination_text(value) for value in values]
        if key == "entity_ids":
            ids = [entity_id.lower() for entity_id in ids]
            if any(
                not entity_id.startswith("assist_satellite.")
                or not valid_entity_id(entity_id)
                for entity_id in ids
            ):
                raise HomeAssistantError("Invalid Broadcast Assist satellite selector")
        if ids:
            selectors[key] = list(dict.fromkeys(ids))

    if sum((whole_home, name is not None, bool(selectors))) > 1:
        raise HomeAssistantError(
            "Choose either whole_home or specific Broadcast destinations"
        )
    if not (whole_home or name or selectors):
        raise HomeAssistantError("Choose a Broadcast destination or whole_home")
    return BroadcastInput(
        text,
        whole_home,
        name,
        cast(BroadcastSelectors, selectors),
        max(5, min(ttl_seconds, 3600)),
    )


def prepare_native_broadcast_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Treat null native selectors as omitted while keeping other types intact."""
    prepared = dict(arguments)
    if prepared.get("whole_home") is None:
        prepared["whole_home"] = False
    if prepared.get("destination") is None:
        prepared.pop("destination", None)
    return prepared


def validate_native_broadcast(arguments: Mapping[str, object]) -> BroadcastInput:
    """Read only the parameters supported by the native Broadcast tool."""
    prepared = prepare_native_broadcast_arguments(arguments)
    return validate_broadcast_input(
        prepared.get("message", ""),
        whole_home=prepared["whole_home"],
        destination=prepared.get("destination", _UNSET),
    )
