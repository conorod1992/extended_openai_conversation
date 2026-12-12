"""Stable per-agent selection of live exposed-entity attributes."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
import csv
from io import StringIO
import json
import math
from typing import Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, EntityStateAttribute
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    floor_registry as fr,
    translation,
)
from homeassistant.helpers.template.helpers import resolve_area_id

from . import agent_config
from .const import (
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITY_ATTRIBUTES as CONF_EXPOSED_ENTITY_ATTRIBUTES,
)
from .entity_context_cache import get_entity_prompt_metadata
from .helpers import get_exposed_entities

_REGISTRY_REF_PREFIX = "registry:"
MAX_CONFIGURED_ENTITIES = 1000
MAX_ATTRIBUTES_PER_ENTITY = 64
MAX_ATTRIBUTE_NAME_LENGTH = 255
MAX_ATTRIBUTE_VALUE_CHARACTERS = 4096
MAX_TOTAL_ATTRIBUTE_CONTEXT_CHARACTERS = 32768


def _validate_preferences(value: Any) -> dict[str, list[str]]:
    """Return canonical stable-registry references and selected attribute names."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise agent_config.AgentConfigError(
            CONF_EXPOSED_ENTITY_ATTRIBUTES, "must be an object"
        )
    if len(value) > MAX_CONFIGURED_ENTITIES:
        raise agent_config.AgentConfigError(
            CONF_EXPOSED_ENTITY_ATTRIBUTES,
            f"supports at most {MAX_CONFIGURED_ENTITIES} entities",
        )

    result: dict[str, list[str]] = {}
    for reference, attributes in value.items():
        entry_id = (
            reference.removeprefix(_REGISTRY_REF_PREFIX)
            if isinstance(reference, str) and reference.startswith(_REGISTRY_REF_PREFIX)
            else ""
        )
        if (
            not isinstance(reference, str)
            or not entry_id
            or entry_id != entry_id.strip()
            or len(reference) > len(_REGISTRY_REF_PREFIX) + 255
        ):
            raise agent_config.AgentConfigError(
                CONF_EXPOSED_ENTITY_ATTRIBUTES,
                "entity references must use a stable Home Assistant registry ID",
            )
        if not isinstance(attributes, list):
            raise agent_config.AgentConfigError(
                f"{CONF_EXPOSED_ENTITY_ATTRIBUTES}.{reference}",
                "must be a list of attribute names",
            )
        if len(attributes) > MAX_ATTRIBUTES_PER_ENTITY:
            raise agent_config.AgentConfigError(
                f"{CONF_EXPOSED_ENTITY_ATTRIBUTES}.{reference}",
                f"supports at most {MAX_ATTRIBUTES_PER_ENTITY} attributes",
            )
        canonical: list[str] = []
        for attribute in attributes:
            if (
                not isinstance(attribute, str)
                or not attribute
                or attribute != attribute.strip()
                or len(attribute) > MAX_ATTRIBUTE_NAME_LENGTH
            ):
                raise agent_config.AgentConfigError(
                    f"{CONF_EXPOSED_ENTITY_ATTRIBUTES}.{reference}",
                    "attribute names must be non-empty strings without surrounding whitespace",
                )
            if attribute not in canonical:
                canonical.append(attribute)
        if canonical:
            result[reference] = sorted(canonical)
    return dict(sorted(result.items()))


def _registry_entry_by_id(registry: Any, entry_id: str) -> Any | None:
    """Resolve a stable registry ID across supported Home Assistant versions."""
    entities = getattr(registry, "entities", None)
    get_entry = getattr(entities, "get_entry", None)
    if callable(get_entry):
        return get_entry(entry_id)
    values = getattr(entities, "values", None)
    if callable(values):
        return next((entry for entry in values() if entry.id == entry_id), None)
    return None


def _reference_for_entity(registry: Any, entity_id: str) -> str | None:
    entry = registry.async_get(entity_id)
    return f"{_REGISTRY_REF_PREFIX}{entry.id}" if entry is not None else None


def _entry_for_reference(registry: Any, reference: str) -> Any | None:
    if not reference.startswith(_REGISTRY_REF_PREFIX):
        return None
    return _registry_entry_by_id(registry, reference.removeprefix(_REGISTRY_REF_PREFIX))


def _preferences_from_options(options: Mapping[str, Any] | Any) -> dict[str, list[str]]:
    """Fail closed for malformed legacy/direct runtime data."""
    try:
        value = options.get(CONF_EXPOSED_ENTITY_ATTRIBUTES, {})
        return _validate_preferences(value)
    except AttributeError, agent_config.AgentConfigError:
        return {}


def exposed_attribute_catalog(
    hass: Any, options: Mapping[str, Any] | Any
) -> dict[str, Any]:
    """Return current exposed attribute names plus inert saved preferences."""
    preferences = _preferences_from_options(options)
    registry = er.async_get(hass)
    entities: list[dict[str, Any]] = []
    current_references: set[str] = set()

    for exposed in get_exposed_entities(hass):
        entity_id = str(exposed.get("entity_id", ""))
        state = hass.states.get(entity_id)
        if state is None:
            continue
        reference = _reference_for_entity(registry, entity_id)
        if reference is not None:
            current_references.add(reference)
        selected = preferences.get(reference, []) if reference else []
        available = sorted(str(name) for name in state.attributes)
        available_set = set(available)
        entities.append(
            {
                "entity_id": entity_id,
                "name": str(exposed.get("name") or entity_id),
                "reference": reference,
                "attributes": available,
                "selected_attributes": list(selected),
                "missing_selected_attributes": [
                    name for name in selected if name not in available_set
                ],
                "durable_selection_available": reference is not None,
            }
        )

    saved_unexposed: list[dict[str, Any]] = []
    for reference, selected in preferences.items():
        if reference in current_references:
            continue
        entry = _entry_for_reference(registry, reference)
        saved_entity_id = getattr(entry, "entity_id", None)
        saved_unexposed.append(
            {
                "reference": reference,
                "entity_id": saved_entity_id,
                "name": saved_entity_id or "Unavailable entity",
                "selected_attributes": list(selected),
                "registry_entry_exists": entry is not None,
            }
        )

    entities.sort(key=lambda item: (item["name"].casefold(), item["entity_id"]))
    saved_unexposed.sort(key=lambda item: str(item["name"]).casefold())
    return {
        "entities": entities,
        "saved_unexposed": saved_unexposed,
        "identity_policy": "entity_registry",
    }


def _safe_attribute_value(value: Any) -> Any:
    """Convert one live value to bounded JSON-safe data for prompt templates."""
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except TypeError, ValueError, RecursionError:
        encoded = json.dumps(str(value), ensure_ascii=False)
    if len(encoded) > MAX_ATTRIBUTE_VALUE_CHARACTERS:
        return f"<omitted: {len(encoded)} serialized characters>"
    try:
        return json.loads(encoded)
    except json.JSONDecodeError:
        return str(value)[:MAX_ATTRIBUTE_VALUE_CHARACTERS]


def _csv_row(fields: list[Any] | tuple[Any, ...]) -> str:
    """Encode one RFC-style CSV row with deterministic Unix line endings."""
    output = StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerow(fields)
    return output.getvalue().removesuffix("\n")


def _attributes_json_value(attributes: Mapping[str, Any]) -> str:
    """Return the compact JSON value placed in the maintained attributes column."""
    return json.dumps(
        attributes,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _attribute_context_size(attributes: Mapping[str, Any]) -> int:
    """Return the actual CSV-encoded character cost of one attributes cell."""
    if not attributes:
        return 0
    return len(_csv_row([_attributes_json_value(attributes)]))


def _attribute_item_size(name: str, value: Any) -> int:
    """Return the encoded cost of one attribute in an otherwise empty cell."""
    return _attribute_context_size({name: value})


def enrich_exposed_entities(
    hass: Any,
    options: Mapping[str, Any] | Any,
    exposed_entities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Attach selected values only while automatic exposed context is enabled."""
    try:
        automatic_context_enabled = bool(
            options.get(CONF_EXPOSED_ENTITIES_ENABLED, False)
        )
    except AttributeError:
        return exposed_entities
    if not automatic_context_enabled:
        return exposed_entities

    preferences = _preferences_from_options(options)
    if not preferences or not exposed_entities:
        return exposed_entities

    registry = er.async_get(hass)
    exposed_by_id = {
        str(entity.get("entity_id", "")): entity for entity in exposed_entities
    }
    selected_by_entity_id: dict[str, list[str]] = {}
    for reference, attributes in preferences.items():
        entry = _entry_for_reference(registry, reference)
        entity_id = getattr(entry, "entity_id", None)
        if isinstance(entity_id, str) and entity_id in exposed_by_id:
            selected_by_entity_id[entity_id] = attributes

    if not selected_by_entity_id:
        return exposed_entities

    remaining = MAX_TOTAL_ATTRIBUTE_CONTEXT_CHARACTERS
    result: list[dict[str, Any]] = []
    for entity in exposed_entities:
        entity_id = str(entity.get("entity_id", ""))
        selected = selected_by_entity_id.get(entity_id)
        if not selected:
            result.append(entity)
            continue
        state = hass.states.get(entity_id)
        if state is None:
            result.append(entity)
            continue
        live: dict[str, Any] = {}
        live_cost = 0
        for name in selected:
            if name not in state.attributes:
                continue
            safe_value = _safe_attribute_value(state.attributes[name])
            candidate = {**live, name: safe_value}
            candidate_cost = _attribute_context_size(candidate)
            added_cost = candidate_cost - live_cost
            if added_cost > remaining:
                continue
            live = candidate
            live_cost = candidate_cost
            remaining -= added_cost
        result.append({**entity, **({"attributes": live} if live else {})})
    return result


def _attributes_json(entity: dict[str, Any]) -> str:
    if "attributes" not in entity:
        return ""
    return _attributes_json_value(entity.get("attributes") or {})


async def async_load_exposed_state_translations(
    hass: HomeAssistant,
    entities: list[dict[str, Any]],
) -> None:
    """Prime HA's state translation cache for permitted entities on cold startup."""
    if not entities or not isinstance(hass, HomeAssistant):
        return
    registry = er.async_get(hass)
    components: set[str] = set()
    for entity in entities:
        entity_id = entity["entity_id"]
        if entity.get("state") in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            continue
        components.add(entity_id.partition(".")[0])
        entry = registry.async_get(entity_id)
        if entry is not None and entry.translation_key is not None:
            components.add(entry.platform)
    components &= hass.config.top_level_components
    if components and not translation.async_translations_loaded(hass, components):
        with suppress(OSError, HomeAssistantError):
            await translation.async_load_integrations(hass, components)


def _prompt_state(hass: HomeAssistant, entity: dict[str, Any]) -> Any:
    """Render the raw value with the same metadata used by state_translated."""
    raw = entity.get("state", "")
    if (
        not isinstance(hass, HomeAssistant)
        or not isinstance(raw, str)
        or raw in (STATE_UNKNOWN, STATE_UNAVAILABLE)
    ):
        return raw
    state = hass.states.get(entity["entity_id"])
    if not isinstance(state, State) or state.state != raw:
        return raw
    entry = er.async_get(hass).async_get(state.entity_id)
    label = translation.async_translate_state(
        hass,
        raw,
        state.domain,
        entry.platform if entry is not None else None,
        entry.translation_key if entry is not None else None,
        state.attributes.get(EntityStateAttribute.DEVICE_CLASS),
    )
    display = raw
    unit_key = EntityStateAttribute.UNIT_OF_MEASUREMENT
    unit = state.attributes.get(unit_key)
    if (
        isinstance(unit, str)
        and unit.strip()
        and unit_key not in (entity.get("attributes") or {})
    ):
        with suppress(ValueError):
            if math.isfinite(float(raw)):
                display = f"{raw} {unit}"
    if label and label.casefold() != raw.casefold():
        return f"{display} ({label})"
    return display


def _render_grouped_default(
    hass: Any,
    exposed_entities: list[dict[str, Any]],
    *,
    include_attributes: bool,
) -> str:
    """Render the maintained grouped device context with structurally safe CSV rows."""
    from . import prompt

    grouped: dict[str | None, list[dict[str, Any]]] = {}
    for entity in prompt._default_prompt_entities(exposed_entities):
        entity_id = entity.get("entity_id")
        area_id = (
            get_entity_prompt_metadata(hass, entity_id).area_id
            if isinstance(entity_id, str)
            else None
        )
        grouped.setdefault(area_id, []).append(entity)

    header = ["entity_id", "name", "state", "aliases"]
    if include_attributes:
        header.append("attributes")
    lines = ["## Available Devices", _csv_row(header)]
    for area_id, entities in grouped.items():
        lines.append(f"area_id={area_id or ''}")
        if area_id:
            area = ar.async_get(hass).async_get_area(area_id)
            if area is not None and isinstance(area.name, str):
                # Read labels live: renames do not change the cached stable ID.
                lines.append(_csv_row(["area_name", area.name]))
                if floor_id := getattr(area, "floor_id", None):
                    floor = fr.async_get(hass).async_get_floor(floor_id)
                    if floor is not None:
                        lines.append(_csv_row(["floor_name", floor.name]))
                aliases = getattr(area, "aliases", ())
                if isinstance(aliases, (set, list, tuple)) and aliases:
                    lines.append(
                        _csv_row(
                            [
                                "area_aliases",
                                *sorted(
                                    alias for alias in aliases if isinstance(alias, str)
                                ),
                            ]
                        )
                    )
        for entity in entities:
            name = entity.get("name")
            trimmed_name = name.strip() if isinstance(name, str) else None
            aliases = map(str, entity.get("aliases") or [])
            row: list[Any] = [
                entity.get("entity_id", ""),
                entity.get("prompt_name", ""),
                _prompt_state(hass, entity),
                "/".join(alias for alias in aliases if alias.strip() != trimmed_name),
            ]
            if include_attributes:
                row.append(_attributes_json(entity))
            lines.append(_csv_row(row))
    return "\n".join(lines) + "\n"


def _render_grouped_default_with_attributes(
    hass: Any, exposed_entities: list[dict[str, Any]]
) -> str:
    """Preserve the maintained grouped default while adding one compact column."""
    return _render_grouped_default(hass, exposed_entities, include_attributes=True)


def _render_legacy_default(
    hass: Any,
    exposed_entities: list[dict[str, Any]],
    *,
    include_attributes: bool,
) -> str:
    """Render the stored legacy default with structurally safe CSV rows."""
    header = ["entity_id", "name", "state", "area_id", "aliases"]
    if include_attributes:
        header.append("attributes")
    lines = ["## Available Devices", "```csv", _csv_row(header)]
    for entity in exposed_entities:
        entity_id = str(entity.get("entity_id", ""))
        aliases = entity.get("aliases") or []
        row: list[Any] = [
            entity_id,
            entity.get("name", ""),
            entity.get("state", ""),
            resolve_area_id(hass, entity_id),
            "/".join(str(item) for item in aliases),
        ]
        if include_attributes:
            row.append(_attributes_json(entity))
        lines.append(_csv_row(row))
    lines.append("```")
    return "\n".join(lines) + "\n"


def _render_legacy_default_with_attributes(
    hass: Any, exposed_entities: list[dict[str, Any]]
) -> str:
    """Preserve the legacy maintained-template shape when it is stored explicitly."""
    return _render_legacy_default(hass, exposed_entities, include_attributes=True)


def _has_selected_values(exposed_entities: list[dict[str, Any]]) -> bool:
    return any(bool(entity.get("attributes")) for entity in exposed_entities)
