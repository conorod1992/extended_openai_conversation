"""Check exact Home Assistant references in restored privacy configuration."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Set
from hashlib import sha256
from itertools import chain
import json
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
)

from .const import (
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
    CONF_GUEST_CONTROLLABLE_AREAS,
    CONF_GUEST_CONTROLLABLE_ENTITIES,
    CONF_GUEST_CONTROLLABLE_LABELS,
    CONF_GUEST_EXCLUDED_AREAS,
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_EXCLUDED_LABELS,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_READABLE_AREAS,
    CONF_GUEST_READABLE_ENTITIES,
    CONF_GUEST_READABLE_LABELS,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    GUEST_POLICY_VERSION,
    VOICE_POLICY_DEVICE_MAPPING,
)

CONFIRM_DESTINATION_REFERENCES = (
    "Acknowledge the unresolved destination references before restoring configuration."
)
_REFERENCE_SAMPLE_LIMIT = 25
_REFERENCE_DISPLAY_LIMIT = 256
_GUEST_REFERENCE_FIELDS = (
    (
        "entity",
        CONF_GUEST_EXCLUDED_ENTITIES,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
        CONF_GUEST_READABLE_ENTITIES,
        CONF_GUEST_CONTROLLABLE_ENTITIES,
    ),
    (
        "area",
        CONF_GUEST_EXCLUDED_AREAS,
        CONF_GUEST_CONTROL_EXCLUDED_AREAS,
        CONF_GUEST_READABLE_AREAS,
        CONF_GUEST_CONTROLLABLE_AREAS,
    ),
    (
        "label",
        CONF_GUEST_EXCLUDED_LABELS,
        CONF_GUEST_CONTROL_EXCLUDED_LABELS,
        CONF_GUEST_READABLE_LABELS,
        CONF_GUEST_CONTROLLABLE_LABELS,
    ),
)


async def async_restore_destination_references(
    hass: HomeAssistant, config: Mapping[str, Any]
) -> dict[str, Any] | None:
    """Snapshot only needed native registries before examining imported selectors."""
    kinds = {
        kind
        for kind, *fields in _GUEST_REFERENCE_FIELDS
        if any(config.get(field) for field in fields)
    }
    if config.get(CONF_VOICE_DEVICE_MAPPINGS):
        kinds.update(("entity", "device"))
    if not kinds:
        return None

    inventory: dict[str, Set[str]] = {}
    if "entity" in kinds:
        # State-only entities can also be selected. A registry row remains a
        # valid reference while an entity is offline or disabled.
        inventory["entity"] = set(hass.states.async_entity_ids()).union(
            item.entity_id for item in er.async_get(hass).entities.values()
        )
    if "area" in kinds:
        inventory["area"] = {item.id for item in ar.async_get(hass).async_list_areas()}
    if "label" in kinds:
        inventory["label"] = {
            item.label_id for item in lr.async_get(hass).async_list_labels()
        }
    if "device" in kinds:
        devices = dr.async_get(hass).devices
        # Older HA versions expose a mapping. Current HA exposes device entries.
        entries = devices.values() if isinstance(devices, Mapping) else devices
        inventory["device"] = {item.id for item in entries}
    return await asyncio.to_thread(_reference_report, config, inventory)


def _reference_report(
    config: Mapping[str, Any], inventory: Mapping[str, Set[str]]
) -> dict[str, Any] | None:
    """Report unresolved selectors without changing saved IDs or inferring matches."""
    exclusions = config.get(CONF_GUEST_POLICY_VERSION) == GUEST_POLICY_VERSION
    separate_control = config.get(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS) is True
    voice_assignments = (
        config.get(CONF_VOICE_SCOPE_POLICY) == VOICE_POLICY_DEVICE_MAPPING
    )
    issues: list[dict[str, Any]] = []
    digest = sha256()

    def record(
        field: str,
        setting: str,
        kind: str,
        missing: list[str],
        consequence: str,
        requires_ack: bool,
    ) -> None:
        if not missing:
            return
        missing.sort()
        # Compare all exact IDs at execution even when the displayed sample is capped.
        for item in chain((field, kind, requires_ack), missing):
            digest.update(json.dumps(item).encode())
            digest.update(b"\n")
        sample = [
            item
            if len(item) <= _REFERENCE_DISPLAY_LIMIT
            else item[: _REFERENCE_DISPLAY_LIMIT - 1] + "…"
            for item in missing[:_REFERENCE_SAMPLE_LIMIT]
        ]
        display = ", ".join(sample)
        remaining = len(missing) - len(sample)
        if remaining:
            display += f" and {remaining} more"
        issues.append(
            {
                "field": field,
                "kind": kind,
                "count": len(missing),
                "ids": sample,
                "consequence": consequence,
                "summary": f"Unresolved {setting} ({kind}) — {display}. {consequence}",
                "requires_acknowledgement": requires_ack,
            }
        )

    for kind, denied, control_denied, readable, controllable in _GUEST_REFERENCE_FIELDS:
        if (known := inventory.get(kind)) is None:
            continue
        checks = (
            (
                (
                    denied,
                    "Guest Mode exclusion",
                    "Guest Mode may expose or allow control of equivalent targets.",
                    True,
                ),
                (
                    control_denied,
                    "Guest Mode control exclusion",
                    "Guest Mode may allow control of equivalent targets."
                    if separate_control
                    else "This exclusion cannot protect equivalent targets if separate Guest control restrictions are enabled.",
                    separate_control,
                ),
            )
            if exclusions
            else (
                (
                    readable,
                    "Guest Mode read allowlist entry",
                    "This legacy Guest allowlist entry will not grant read access.",
                    False,
                ),
                (
                    controllable,
                    "Guest Mode control allowlist entry",
                    "This legacy Guest allowlist entry will not grant control access.",
                    False,
                ),
            )
        )
        for field, setting, consequence, requires_ack in checks:
            values = config.get(field, ())
            if isinstance(values, (list, tuple)):
                missing = [
                    reference
                    for reference in values
                    if isinstance(reference, str) and reference not in known
                ]
                record(field, setting, kind, missing, consequence, requires_ack)

    assignments = config.get(CONF_VOICE_DEVICE_MAPPINGS)
    if isinstance(assignments, Mapping) and assignments:
        devices = []
        satellites = []
        for reference in assignments:
            if not isinstance(reference, str):
                continue
            if reference.startswith("assist_satellite."):
                if reference not in inventory["entity"]:
                    satellites.append(reference)
            elif reference not in inventory["device"]:
                devices.append(reference)
        consequence = (
            "The assigned ownership will not apply to an equivalent voice device. "
            "Its requests may use the unmapped policy and access or retain data under a different owner."
            if voice_assignments
            else "This assignment cannot apply to an equivalent voice device if device-based Voice Identity is enabled."
        )
        record(
            CONF_VOICE_DEVICE_MAPPINGS,
            "Voice Identity assignment",
            "device",
            devices,
            consequence,
            voice_assignments,
        )
        record(
            CONF_VOICE_DEVICE_MAPPINGS,
            "Voice Identity assignment",
            "satellite",
            satellites,
            consequence,
            voice_assignments,
        )

    if not issues:
        return None
    requires_ack = any(issue["requires_acknowledgement"] for issue in issues)
    return {
        "issues": issues,
        "revision": digest.hexdigest(),
        "requires_acknowledgement": requires_ack,
        "warning": (
            "Unresolved references may change Guest access or Voice Identity ownership. Review the listed references before continuing."
            if requires_ack
            else ""
        ),
    }
