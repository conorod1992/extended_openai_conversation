"""Runtime normalization for Voice Identity source-device semantics."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
import logging
from time import monotonic
from typing import Any

from homeassistant.core import HomeAssistant

from .agent_config import AgentConfigError
from .const import (
    CONF_VOICE_DEFAULT_USER_ID,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    DEFAULT_VOICE_SCOPE_POLICY,
    DEFAULT_VOICE_UNMAPPED_POLICY,
    VOICE_POLICY_DEFAULT_USER,
    VOICE_POLICY_DEVICE_MAPPING,
    VOICE_POLICY_SHARED,
)
from .ha_permissions import verified_active
from .request_origin import registered_satellite
from .scope import (
    SHARED_HOUSEHOLD_SCOPE_ID,
    UNRETAINED_SCOPE_ID,
    bind_active_voice_identity_users,
    normalized_voice_user_id,
    valid_voice_user_id,
    voice_mapping_user_id,
)

_LOGGER = logging.getLogger(__name__)
_next_lookup_warning = 0.0


def voice_source_device_id(user_input: Any) -> str | None:
    """Resolve data ownership without modifying the physical Assist origin."""
    return getattr(user_input, "device_id", None) or getattr(
        user_input, "satellite_id", None
    )


def canonical_voice_device_id(
    user_input: Any, *, hass: HomeAssistant | None = None
) -> str | None:
    """Identify a physical Assist device independently of voice-owner mappings."""
    device_id = getattr(user_input, "device_id", None)
    satellite = getattr(user_input, "satellite_id", None)
    if not device_id and hass is not None:
        entry = registered_satellite(hass, satellite)
        registry_device = getattr(entry, "device_id", None)
        if isinstance(registry_device, str) and registry_device:
            device_id = registry_device
    return device_id or satellite


def voice_mapping_source_id(
    user_input: Any, options: Mapping[str, Any], *, hass: HomeAssistant | None = None
) -> str | None:
    """Use a saved satellite assignment when no registry-device mapping exists."""
    satellite = getattr(user_input, "satellite_id", None)
    source = canonical_voice_device_id(user_input, hass=hass)
    mappings = options.get(CONF_VOICE_DEVICE_MAPPINGS)
    if (
        isinstance(mappings, Mapping)
        and source not in mappings
        and satellite in mappings
    ):
        return satellite
    return source


def eligible_configured_voice_owner(user: Any) -> bool:
    """Match the editor's eligibility for configured voice owners."""
    return (
        user is not None
        and verified_active(user)
        and not getattr(user, "system_generated", False)
    )


def _saved_voice_assignments(config: Mapping[str, Any]) -> Mapping[str, str]:
    value = config.get(CONF_VOICE_DEVICE_MAPPINGS)
    return value if isinstance(value, Mapping) else {}


def _assignment_scope(owner: Any) -> str | None:
    if owner in (VOICE_POLICY_SHARED, SHARED_HOUSEHOLD_SCOPE_ID):
        return SHARED_HOUSEHOLD_SCOPE_ID
    if owner == UNRETAINED_SCOPE_ID:
        return UNRETAINED_SCOPE_ID
    user_id = voice_mapping_user_id(owner)
    return f"user:{user_id}" if user_id else None


def validate_voice_device_assignment_changes(
    hass: HomeAssistant, previous: Mapping[str, Any], config: Mapping[str, Any]
) -> None:
    """Prevent edits from introducing divergent or newly unmasked aliases."""
    before = _saved_voice_assignments(previous)
    after = _saved_voice_assignments(config)
    if before == after:
        return
    for source, owner in after.items():
        satellite = registered_satellite(hass, source)
        canonical = getattr(satellite, "device_id", None)
        if not canonical or canonical == source:
            continue
        if canonical not in after:
            if canonical in before and owner != UNRETAINED_SCOPE_ID:
                raise AgentConfigError(
                    CONF_VOICE_DEVICE_MAPPINGS,
                    "Removing the device assignment would re-enable a saved satellite assignment. Remove or convert that assignment in the same edit.",
                )
            continue
        if after[canonical] == UNRETAINED_SCOPE_ID and before.get(source) == owner:
            # A canonical privacy restriction may intentionally mask an old assignment.
            continue
        if (
            before.get(source) != owner or before.get(canonical) != after[canonical]
        ) and _assignment_scope(owner) != _assignment_scope(after[canonical]):
            raise AgentConfigError(
                CONF_VOICE_DEVICE_MAPPINGS,
                "The device and its Assist satellite have conflicting assignments. Keep one assignment for the device.",
            )


def _uses_default_voice_owner(config: Mapping[str, Any]) -> bool:
    policy = config.get(CONF_VOICE_SCOPE_POLICY)
    return policy == VOICE_POLICY_DEFAULT_USER or (
        policy == VOICE_POLICY_DEVICE_MAPPING
        and config.get(CONF_VOICE_UNMAPPED_POLICY) == VOICE_POLICY_DEFAULT_USER
    )


async def async_validate_voice_identity_changes(
    hass: HomeAssistant, previous: Mapping[str, Any], config: Mapping[str, Any]
) -> None:
    """Check selected owners with HA while allowing untouched stale assignments."""
    checks: dict[str, str] = {}
    old_default = normalized_voice_user_id(previous.get(CONF_VOICE_DEFAULT_USER_ID))
    default = normalized_voice_user_id(config.get(CONF_VOICE_DEFAULT_USER_ID))
    if default and (
        default != old_default
        or (
            _uses_default_voice_owner(config)
            and not _uses_default_voice_owner(previous)
        )
    ):
        checks[default] = CONF_VOICE_DEFAULT_USER_ID
    before = _saved_voice_assignments(previous)
    for source, owner in _saved_voice_assignments(config).items():
        user_id = voice_mapping_user_id(owner)
        if user_id and user_id != voice_mapping_user_id(before.get(source)):
            checks.setdefault(user_id, CONF_VOICE_DEVICE_MAPPINGS)
    for user_id, field in checks.items():
        if not valid_voice_user_id(user_id):
            raise AgentConfigError(field, "Choose a valid Home Assistant user")
        try:
            user = await hass.auth.async_get_user(user_id)
        except Exception:
            raise AgentConfigError(
                field, "Home Assistant could not verify the selected user"
            ) from None
        if not eligible_configured_voice_owner(user):
            raise AgentConfigError(field, "Choose an active Home Assistant user")
    # Read the registry after the asynchronous user checks.
    validate_voice_device_assignment_changes(hass, previous, config)


async def _user_is_active(agent: Any, user_id: str) -> bool | None:
    """Validate one configured owner without changing authenticated identity."""
    global _next_lookup_warning
    try:
        user = await agent.hass.auth.async_get_user(user_id)
    except Exception:
        now = monotonic()
        if now >= _next_lookup_warning:
            _next_lookup_warning = now + 60
            _LOGGER.warning(
                "Home Assistant could not verify a configured Voice Identity owner. "
                "Affected requests continue without retained data."
            )
        return None
    return eligible_configured_voice_owner(user)


async def _active_configured_users(
    agent: Any, user_input: Any
) -> frozenset[str] | None:
    """Validate only configured users that can own this request's selected scope."""
    request_context = getattr(user_input, "context", None)
    if getattr(request_context, "user_id", None):
        # Authenticated Home Assistant identity wins before Voice Identity policy.
        return frozenset()

    options = getattr(agent.subentry, "data", {})
    policy = str(options.get(CONF_VOICE_SCOPE_POLICY, DEFAULT_VOICE_SCOPE_POLICY))
    if policy == VOICE_POLICY_DEVICE_MAPPING:
        device_id = voice_mapping_source_id(user_input, options, hass=agent.hass)
        mappings = options.get(CONF_VOICE_DEVICE_MAPPINGS, {})
        mapped = (
            mappings.get(device_id)
            if device_id and isinstance(mappings, Mapping)
            else None
        )
        if mapped in (
            UNRETAINED_SCOPE_ID,
            VOICE_POLICY_SHARED,
            SHARED_HOUSEHOLD_SCOPE_ID,
        ):
            return frozenset()
        if mapped_user := voice_mapping_user_id(mapped):
            active = await _user_is_active(agent, mapped_user)
            if active is None:
                return None
            if active:
                return frozenset({mapped_user})
        # Missing, malformed, deleted, or inactive mappings
        # are all treated exactly like an unmapped source device.
        policy = str(
            options.get(CONF_VOICE_UNMAPPED_POLICY, DEFAULT_VOICE_UNMAPPED_POLICY)
        )

    if policy == VOICE_POLICY_DEFAULT_USER:
        default_user = normalized_voice_user_id(options.get(CONF_VOICE_DEFAULT_USER_ID))
        if default_user:
            active = await _user_is_active(agent, default_user)
            if active is None:
                return None
            if active:
                return frozenset({default_user})

    return frozenset()


@asynccontextmanager
async def voice_identity_scope(agent: Any, user_input: Any) -> AsyncIterator[None]:
    """Validate request ownership using the registry source, then restore all context.

    Voice Identity selects data ownership only; it never replaces the authenticated
    Home Assistant caller context used to authorize tools and entity access.
    """
    active_users = await _active_configured_users(agent, user_input)
    with bind_active_voice_identity_users(active_users):
        yield
