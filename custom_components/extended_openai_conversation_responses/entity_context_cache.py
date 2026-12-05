"""Cache registry-derived entity prompt metadata with live invalidation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.template.helpers import resolve_area_id

from .const import DOMAIN

_CACHE_KEY = f"{DOMAIN}.entity_prompt_metadata_cache"


@dataclass(frozen=True, slots=True)
class EntityPromptMetadata:
    """Registry-derived metadata that is static between registry updates."""

    aliases: tuple[str, ...]
    area_id: str | None


def normalize_entity_aliases(aliases: Any) -> list[str]:
    """Keep genuine aliases while dropping computed-name and unknown sentinels."""
    if not aliases:
        return []
    # COMPUTED_NAME and any future HA sentinel types are non-strings. State.name
    # remains live separately, so no synthetic registry value is stringified here.
    return [alias for alias in aliases if isinstance(alias, str)]


def resolve_entity_aliases(
    hass: HomeAssistant, entity: er.RegistryEntry | None
) -> list[str]:
    """Resolve Assist aliases using Core's entity naming rules when available."""
    if entity is None:
        return []
    resolver = getattr(er, "async_get_entity_aliases", None)
    if resolver is not None and isinstance(entity, er.RegistryEntry):
        return cast(list[str], resolver(hass, entity))
    return normalize_entity_aliases(entity.aliases)


def _build_metadata(hass: HomeAssistant, entity_id: str) -> EntityPromptMetadata:
    entity = er.async_get(hass).async_get(entity_id)
    return EntityPromptMetadata(
        aliases=tuple(resolve_entity_aliases(hass, entity)),
        area_id=resolve_area_id(hass, entity_id),
    )


def _metadata_cache(hass: HomeAssistant) -> dict[str, EntityPromptMetadata]:
    """Create the per-HA cache once and attach exact registry invalidation."""
    existing = hass.data.get(_CACHE_KEY)
    if isinstance(existing, dict):
        return cast(dict[str, EntityPromptMetadata], existing)

    cache: dict[str, EntityPromptMetadata] = {}
    hass.data[_CACHE_KEY] = cache

    @callback
    def clear_cache(_event: Any) -> None:
        cache.clear()

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, clear_cache)
    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, clear_cache)
    return cache


def get_entity_prompt_metadata(
    hass: HomeAssistant, entity_id: str
) -> EntityPromptMetadata:
    """Return cached aliases/area; live exposure, permissions and state stay elsewhere."""
    cache = _metadata_cache(hass)
    metadata = cache.get(entity_id)
    if metadata is not None:
        return metadata
    metadata = _build_metadata(hass, entity_id)
    cache[entity_id] = metadata
    return metadata
