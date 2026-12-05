"""Home Assistant actions for targeted Broadcast announcements."""

from __future__ import annotations

from math import isfinite
from typing import Any, cast

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.helpers import config_validation as cv

from .broadcast_input import DEFAULT_TTL_SECONDS
from .const import DOMAIN
from .ha_schema import schema_for_ha
from .intercom import async_get_intercom
from .intercom_panel import async_setup_broadcast_api

SERVICE_BROADCAST = "broadcast"


def _service_message(value: object) -> str:
    """Convert the simple scalar results produced by HA's native templates."""
    if isinstance(value, str):
        return value
    if isinstance(value, int) or (isinstance(value, float) and isfinite(value)):
        return str(value)
    raise vol.Invalid("Broadcast message must be text or a finite scalar")


def _service_ttl(value: object) -> int:
    """Accept integer service values without truncating fractions or Booleans."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    raise vol.Invalid("Broadcast ttl_seconds must be an integer")


_TARGET_FIELDS: dict[Any, Any] = {
    vol.Optional(field): vol.All(vol.Any(None, str, [str]), cv.ensure_list)
    for field in ("entity_id", "device_id", "area_id", "floor_id", "label_id")
}

BROADCAST_SCHEMA = vol.Schema(
    {
        vol.Required("message"): _service_message,
        vol.Optional("whole_home", default=False): bool,
        **_TARGET_FIELDS,
        vol.Optional("origin_entity_id"): vol.All(str, cv.entity_id),
        vol.Optional("origin_device_id"): str,
        vol.Optional("ttl_seconds", default=DEFAULT_TTL_SECONDS): vol.All(
            _service_ttl, vol.Range(min=5, max=3600)
        ),
    }
)


async def async_setup_intercom_services(hass: HomeAssistant) -> None:
    """Register the Broadcast action and frontend API once."""
    await async_setup_broadcast_api(hass)
    if hass.services.has_service(DOMAIN, SERVICE_BROADCAST):
        return

    async def broadcast(call: ServiceCall) -> ServiceResponse:
        manager = await async_get_intercom(hass)

        # Queue admission resolves and authorizes targets for the HA caller.
        result = await manager.async_send(
            call.data["message"],
            whole_home=call.data["whole_home"],
            entity_ids=call.data.get("entity_id"),
            device_ids=call.data.get("device_id"),
            area_ids=call.data.get("area_id"),
            floor_ids=call.data.get("floor_id"),
            label_ids=call.data.get("label_id"),
            origin_entity_id=call.data.get("origin_entity_id"),
            origin_device_id=call.data.get("origin_device_id"),
            source="service",
            ttl_seconds=call.data["ttl_seconds"],
            context=call.context,
        )
        return cast(ServiceResponse, result)

    hass.services.async_register(
        DOMAIN,
        SERVICE_BROADCAST,
        broadcast,
        schema=schema_for_ha(BROADCAST_SCHEMA),
        supports_response=SupportsResponse.OPTIONAL,
    )
