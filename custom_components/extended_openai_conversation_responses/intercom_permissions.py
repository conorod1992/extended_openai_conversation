"""Permission-safe target resolution for Broadcast announcements."""

from __future__ import annotations

from collections.abc import Iterable

from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .ha_permissions import verified_active

NO_BROADCAST_TARGETS = (
    "No matching announcement-capable Assist satellites found, or the caller "
    "does not have permission to read and control all Broadcast destinations"
)


async def async_broadcast_user(
    hass: HomeAssistant, context: Context | None
) -> User | None:
    """Look up the effective authenticated caller, if there is one."""
    if context is None or not context.user_id:
        return None
    user = await hass.auth.async_get_user(context.user_id)
    if user is None or not verified_active(user):
        raise HomeAssistantError("Home Assistant user is unavailable or inactive")
    return user


def require_broadcast_targets(user: User | None, targets: Iterable[str]) -> None:
    """Require permission for the entire set without naming denied recipients."""
    if user is not None and any(
        not user.permissions.check_entity(entity_id, POLICY_CONTROL)
        or not user.permissions.check_entity(entity_id, POLICY_READ)
        for entity_id in targets
    ):
        raise HomeAssistantError(NO_BROADCAST_TARGETS)
