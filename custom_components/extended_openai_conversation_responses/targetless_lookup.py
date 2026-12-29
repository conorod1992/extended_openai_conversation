"""Narrow exceptions for immediate read services with no entity selector."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Context, HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from .ha_permissions import verified_active
from .ha_service_compat import registered_service_target

_PRICES = frozenset({"config_entry", "date", "areas", "currency"})
_FIELDS = {
    ("nordpool", "get_prices_for_date"): _PRICES,
    ("nordpool", "get_price_indices_for_date"): _PRICES | {"resolution"},
    ("mealie", "get_recipe"): frozenset({"config_entry_id", "recipe_id"}),
    ("mealie", "get_recipes"): frozenset(
        {"config_entry_id", "search_terms", "result_limit"}
    ),
}
LOOKUPS = frozenset(_FIELDS)
_DENIED = "Targetless lookup requires a dedicated, immediate tool and an active administrator outside Guest Mode."


def _property(schema: Any, key: str) -> Mapping[str, Any]:
    properties = schema.get("properties") if isinstance(schema, Mapping) else None
    item = properties.get(key) if isinstance(properties, Mapping) else None
    return item if isinstance(item, Mapping) else {}


async def require_lookup_admin(hass: HomeAssistant, context: Context | None) -> None:
    if context is None or not context.user_id:
        raise HomeAssistantError(_DENIED)
    user = await hass.auth.async_get_user(context.user_id)
    if user is None or not verified_active(user) or not user.is_admin:
        raise HomeAssistantError(_DENIED)


@dataclass(frozen=True, slots=True)
class LookupGrant:
    """A runtime-only grant for one connection, never saved in a delayed plan."""

    domain: str
    service: str
    entry_id: str
    entry: ConfigEntry
    policy: Callable[[], Any]

    def check(self, hass: HomeAssistant, data: Mapping[str, Any]) -> None:
        key = "config_entry" if self.domain == "nordpool" else "config_entry_id"
        if (
            self.policy().guest_active
            or data.get(key) != self.entry_id
            or data.keys() - _FIELDS[self.domain, self.service]
            or hass.config_entries.async_get_entry(self.entry_id) is not self.entry
            or self.entry.domain != self.domain
            or not _builtin_lookup(
                registered_service_target(hass, self.domain, self.service),
                self.domain,
                self.service,
            )
            or hass.services.supports_response(self.domain, self.service)
            is not SupportsResponse.ONLY
        ):
            raise HomeAssistantError(_DENIED)
        if self.service == "get_recipe":
            recipe = data.get("recipe_id")
            if not isinstance(recipe, str) or not re.fullmatch(
                r"[a-zA-Z0-9_-]{1,128}", recipe
            ):
                raise HomeAssistantError("Invalid Mealie recipe ID")
        if self.service == "get_recipes":
            limit = data.get("result_limit", 10)
            search = data.get("search_terms", "")
            if (
                type(limit) is not int
                or not 1 <= limit <= 100
                or not isinstance(search, str)
                or len(search) > 256
            ):
                raise HomeAssistantError("Invalid Mealie search or result limit")


async def async_lookup_grant(
    hass: HomeAssistant,
    context: Context | None,
    record: dict[str, Any],
    spec: Mapping[str, Any] | None,
    *,
    batch: bool,
    policy: Callable[[], Any] | None,
) -> LookupGrant:
    """Require literal singleton enums in the saved tool, never in model input."""
    domain, service, data = record["domain"], record["service"], record["service_data"]
    schema = (spec or {}).get("parameters")
    if batch:
        schema = _property(schema, "list").get("items")
    key = "config_entry" if domain == "nordpool" else "config_entry_id"
    entry_id = data.get(key)
    if (
        not callable(policy)
        or not isinstance(entry_id, str)
        or not entry_id
        or _property(schema, "domain").get("enum") != [domain]
        or _property(schema, "service").get("enum") != [service]
        or _property(_property(schema, "service_data"), key).get("enum") != [entry_id]
    ):
        raise HomeAssistantError(_DENIED)
    await require_lookup_admin(hass, context)
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        raise HomeAssistantError(_DENIED)
    grant = LookupGrant(domain, service, entry_id, entry, policy)
    grant.check(hass, data)
    return grant


def _builtin_lookup(target: Any, domain: str, service: str) -> bool:
    """Check Core's exact read handler, including Nord Pool's bound operation."""
    module = f"homeassistant.components.{domain}.services"
    if domain == "nordpool":
        if (
            not isinstance(target, partial)
            or len(target.args) != 1
            or target.keywords
            or getattr(target.func, "__module__", None) != module
            or getattr(target.func, "__name__", None) != "get_prices"
        ):
            return False
        target = target.args[0]
    else:
        service = f"_async_{service}"
    return (
        getattr(target, "__module__", None) == module
        and getattr(target, "__name__", None) == service
    )
