"""Home Assistant user permission boundary for model-visible entities and actions."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import Enum
from functools import lru_cache
from logging import getLogger
from typing import Any, cast

from homeassistant.auth import (
    EVENT_USER_ADDED,
    EVENT_USER_REMOVED,
    EVENT_USER_UPDATED,
    permissions as ha_permissions,
)
from homeassistant.auth.models import User
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.core import Context, Event, HomeAssistant, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .exceptions import EntityNotExposed


@lru_cache(maxsize=1)
def _warn_status() -> None:
    getLogger(__name__).warning(
        "Home Assistant did not provide a boolean account status. User access is blocked. Check the Core version and update Extended OpenAI before retrying"
    )


def verified_active(user: User) -> bool:
    status = getattr(user, "is_active", None)
    if type(status) is not bool:
        _warn_status()
        return False
    return status


class ActionAuthorizationError(HomeAssistantError):
    """Authority was refused before submitting a service action."""


class _AuthorityState(Enum):
    UNBOUND = "unbound"


_ACTIVE_HA_CONTEXT: ContextVar[Context | _AuthorityState | None] = ContextVar(
    "extended_openai_active_ha_context", default=_AuthorityState.UNBOUND
)
_USER_CACHE_KEY = f"{DOMAIN}.permission_users"
_SETUP_KEY = f"{DOMAIN}.permission_users_setup"


def _filter_entity_ids_compat(
    user: User, entity_ids: Iterable[str], policy: str
) -> list[str]:
    """Use the per-entity permissions API when Core lacks its batch helper."""
    return [
        entity_id
        for entity_id in entity_ids
        if user.permissions.check_entity(entity_id, policy)
    ]


filter_entity_ids_by_permission = getattr(
    ha_permissions, "filter_entity_ids_by_permission", _filter_entity_ids_compat
)


def set_active_ha_context(context: Context | None) -> None:
    """Bind the real Home Assistant caller context to the current request task."""
    _ACTIVE_HA_CONTEXT.set(context)


@contextmanager
def bind_active_ha_context(context: Context | None) -> Iterator[None]:
    """Temporarily bind a Home Assistant caller context and restore the prior one."""
    token = _ACTIVE_HA_CONTEXT.set(context)
    try:
        yield
    finally:
        _ACTIVE_HA_CONTEXT.reset(token)


def get_active_ha_context() -> Context | None:
    """Return caller information for reads; this does not establish authority."""
    context = _ACTIVE_HA_CONTEXT.get()
    return None if isinstance(context, _AuthorityState) else context


def require_active_ha_context() -> Context | None:
    """Distinguish an absent caller from deliberately bound voice/system use."""
    context = _ACTIVE_HA_CONTEXT.get()
    if isinstance(context, _AuthorityState):
        raise HomeAssistantError(
            "Home Assistant caller authorization context is missing"
        )
    return context


async def async_local_entity_reads_allowed(
    hass: HomeAssistant, context: Context | None
) -> bool:
    """Allow native entity intents only when HA can read every possible target.

    Native intent handlers resolve their own targets and some omit READ checks.
    Restricted callers use the existing permission-filtered model/tool path.
    Voice ownership mappings never supply this authorization context.
    """
    if context is None or not context.user_id:
        return True
    user = await hass.auth.async_get_user(context.user_id)
    return bool(
        user is not None
        and verified_active(user)
        and user.permissions.access_all_entities(POLICY_READ)
    )


async def async_setup_ha_permissions(hass: HomeAssistant) -> None:
    """Cache user objects needed by the synchronous prompt exposure path."""
    # Request context binding belongs to the conversation entry point. Setup only
    # maintains the live permission cache used by synchronous exposure helpers.

    cache: dict[str, User] = hass.data.setdefault(_USER_CACHE_KEY, {})
    users = await hass.auth.async_get_users()
    cache.clear()
    cache.update({user.id: user for user in users})

    if hass.data.get(_SETUP_KEY):
        return
    hass.data[_SETUP_KEY] = True

    async def _async_refresh_user(user_id: str) -> None:
        user = await hass.auth.async_get_user(user_id)
        if user is not None:
            cache[user_id] = user

    @callback
    def _auth_changed(event: Event) -> None:
        user_id = event.data.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            return
        # Fail closed immediately while a changed permission set is refreshed.
        cache.pop(user_id, None)
        if event.event_type != EVENT_USER_REMOVED:
            _ = hass.async_create_task(
                _async_refresh_user(user_id),
                f"Refresh {DOMAIN} permissions for {user_id}",
            )

    for event_type in (EVENT_USER_ADDED, EVENT_USER_UPDATED, EVENT_USER_REMOVED):
        hass.bus.async_listen(event_type, _auth_changed)


def cached_ha_user(hass: HomeAssistant, user_id: str) -> User | None:
    """Return HA's cached user; auth change events invalidate it immediately."""
    return cast(User | None, hass.data.get(_USER_CACHE_KEY, {}).get(user_id))


def filter_entities_for_active_user(
    hass: HomeAssistant,
    entities: list[dict[str, Any]],
    *,
    policy: str = POLICY_READ,
) -> list[dict[str, Any]]:
    """Intersect Assist exposure with the authenticated HA user's permissions."""
    context = get_active_ha_context()
    user_id = context.user_id if context is not None else None
    if not user_id:
        # Voice/system calls without an authenticated HA user keep the existing
        # Assist exposure boundary. Identity mappings are not authorization.
        return entities

    user = cached_ha_user(hass, user_id)
    if user is None or not verified_active(user):
        return []

    entity_ids = [
        str(entity["entity_id"])
        for entity in entities
        if isinstance(entity.get("entity_id"), str)
    ]
    allowed = set(filter_entity_ids_by_permission(user, entity_ids, policy))
    return [entity for entity in entities if entity.get("entity_id") in allowed]


def entity_access_error(
    hass: HomeAssistant, entity_ids: Iterable[str]
) -> EntityNotExposed:
    """Explain a denied scope without assuming filtered entities are unexposed."""
    from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
    from homeassistant.components.homeassistant.exposed_entities import (
        async_should_expose,
    )

    ids = list(entity_ids)
    # Home Assistant's exposure and permission diagnostics expect real entity
    # IDs. Report malformed targets before those helpers try to parse them.
    if any(not valid_entity_id(entity_id) for entity_id in ids):
        return EntityNotExposed("", reason="invalid_target")
    context = get_active_ha_context()
    if context is not None and context.user_id:
        user = cached_ha_user(hass, context.user_id)
        if (
            user is None
            or not verified_active(user)
            or any(
                not user.permissions.check_entity(entity_id, POLICY_READ)
                for entity_id in ids
            )
        ):
            return EntityNotExposed("", reason="permission")
    if DATA_EXPOSED_ENTITIES not in hass.data:
        return EntityNotExposed("", reason="policy")
    hidden = [
        entity_id
        for entity_id in ids
        if not async_should_expose(hass, "conversation", entity_id)
    ]
    if hidden:
        return EntityNotExposed(", ".join(hidden))
    return EntityNotExposed("", reason="policy")


async def async_require_control_permission(
    hass: HomeAssistant,
    entity_ids: Iterable[str],
    *,
    context: Context | None = None,
) -> Context | None:
    """Require CONTROL permission for every resolved target of an HA action."""
    context = context if context is not None else require_active_ha_context()
    user_id = context.user_id if context is not None else None
    if not user_id:
        return context

    require_user_control_permission(await hass.auth.async_get_user(user_id), entity_ids)
    return context


def require_user_control_permission(
    user: User | None, entity_ids: Iterable[str]
) -> None:
    """Apply the same control check at lookup and at synchronous submission."""
    if user is None or not verified_active(user):
        raise ActionAuthorizationError("Home Assistant user is unavailable or inactive")

    targets = sorted(set(entity_ids))
    if not targets:
        # Some entity-domain services interpret an omitted/empty target as "all".
        # Only users whose CONTROL policy already covers every entity can safely
        # authorize an action that cannot be resolved to concrete entity IDs.
        if user.is_admin or user.permissions.access_all_entities(POLICY_CONTROL):
            return
        raise ActionAuthorizationError(
            "Home Assistant user cannot authorize an action without a resolvable "
            "entity target"
        )
    denied = [
        entity_id
        for entity_id in targets
        if not user.permissions.check_entity(entity_id, POLICY_CONTROL)
    ]
    if denied:
        raise ActionAuthorizationError(
            "Home Assistant user does not have permission to control: "
            + ", ".join(denied)
            + ". Ask a Home Assistant administrator to review user permissions."
        )
