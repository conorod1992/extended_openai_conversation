"""Assistant-owned policy for creating Request Rules in conversation."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal

from homeassistant.auth.models import User
from homeassistant.core import Context

from .const import (
    CONF_SHORTCUT_CREATION,
    CONF_SHORTCUT_CREATION_IN_GUEST_MODE,
    CONF_SHORTCUT_CREATION_MODE,
    CONF_SHORTCUT_CREATORS,
)
from .ha_permissions import verified_active

if TYPE_CHECKING:
    from .guest_mode import GuestCapabilityPolicy

type ShortcutCreationMode = Literal["disabled", "on_request", "proactive"]

SHORTCUT_CONFIG_FIELDS = frozenset(
    {
        CONF_SHORTCUT_CREATION,
        CONF_SHORTCUT_CREATION_MODE,
        CONF_SHORTCUT_CREATORS,
        CONF_SHORTCUT_CREATION_IN_GUEST_MODE,
    }
)


def creation_mode(config: Mapping[str, object]) -> ShortcutCreationMode:
    """Keep disabled and malformed policies closed, including older backups."""
    if config.get(CONF_SHORTCUT_CREATION) not in ("admins", "selected", "anyone"):
        return "disabled"
    mode = config.get(CONF_SHORTCUT_CREATION_MODE, "on_request")
    if not isinstance(mode, str):
        return "disabled"
    if mode == "on_request":
        return "on_request"
    return "proactive" if mode == "proactive" else "disabled"


def saved_shortcut_creator_ids(config: Mapping[str, object]) -> frozenset[str]:
    """Include saved selections while a different creation policy is active."""
    ids = config.get(CONF_SHORTCUT_CREATORS)
    if not isinstance(ids, list) or not all(
        isinstance(item, str) and item for item in ids
    ):
        return frozenset()
    return frozenset(ids)


def shortcut_creator_ids(config: Mapping[str, object]) -> frozenset[str]:
    """Return HA user IDs that actually grant access in this configuration."""
    if (
        creation_mode(config) == "disabled"
        or config.get(CONF_SHORTCUT_CREATION) != "selected"
    ):
        return frozenset()
    return saved_shortcut_creator_ids(config)


def shortcut_configuration_key(
    config: Mapping[str, object],
) -> tuple[object, object, object, ShortcutCreationMode]:
    """Compare policy fields with the default-off representation."""
    return (
        config.get(CONF_SHORTCUT_CREATION, "off"),
        config.get(CONF_SHORTCUT_CREATORS, []),
        config.get(CONF_SHORTCUT_CREATION_IN_GUEST_MODE, False),
        creation_mode(config),
    )


def shortcut_policy_allows(
    config: Mapping[str, object], context: Context | None, user: User | None
) -> bool:
    """Check user identity from HA and deny unknown policy states."""
    if not isinstance(context, Context):
        return False
    policy = config.get(CONF_SHORTCUT_CREATION, "off")
    if not isinstance(policy, str) or creation_mode(config) == "disabled":
        return False
    if context.user_id is None:
        return policy == "anyone"
    if (
        user is None
        or user.id != context.user_id
        or not verified_active(user)
        or user.system_generated
    ):
        return False
    return (
        policy == "anyone"
        or (policy == "admins" and user.is_admin)
        or (policy == "selected" and context.user_id in shortcut_creator_ids(config))
    )


def shortcut_guest_allows(
    config: Mapping[str, object],
    policy: GuestCapabilityPolicy,
    configured_tools: Sequence[Mapping[str, Any]],
) -> bool:
    """Require the exception and the existing Guest native-control allowance."""
    if not policy.guest_active:
        return True
    if config.get(CONF_SHORTCUT_CREATION_IN_GUEST_MODE) is not True:
        return False
    return any(
        tool.get("function", {}).get("type") == "native"
        and tool["function"].get("name")
        in {"execute_service", "execute_service_single"}
        and isinstance(name := tool.get("spec", {}).get("name"), str)
        and policy.allows_configured_tool(name)
        for tool in configured_tools
    )


def shortcut_grant_summary(config: Mapping[str, Any]) -> dict[str, Any]:
    """Describe the effective configured grants for an import or restore preview."""
    mode = creation_mode(config)
    policy = "off" if mode == "disabled" else config[CONF_SHORTCUT_CREATION]
    return {
        "mode": mode,
        "policy": policy,
        "selected_users": len(shortcut_creator_ids(config)),
        "guest_mode": policy != "off"
        and config.get(CONF_SHORTCUT_CREATION_IN_GUEST_MODE) is True,
    }
