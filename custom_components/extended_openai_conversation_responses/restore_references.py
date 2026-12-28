"""Check exact Home Assistant references in restored privacy configuration."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import contextmanager, suppress
from hashlib import sha256
from itertools import chain
import json
import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
)

from .const import (
    CONF_FUNCTION_GROUPS,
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
    CONF_SKILLS,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    GUEST_POLICY_VERSION,
    VOICE_POLICY_DEVICE_MAPPING,
)
from .operational_errors import log_handled_failure

_LOGGER = logging.getLogger(__name__)

CONFIRM_DESTINATION_REFERENCES = (
    "Acknowledge the unresolved destination references before restoring configuration."
)
_REFERENCE_SAMPLE_LIMIT = 25
_REFERENCE_DISPLAY_LIMIT = 256
_STATIC_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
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
    try:
        if "entity" in kinds:
            # State-only entities can also be selected. A registry row remains a
            # valid reference while an entity is offline or disabled.
            inventory["entity"] = _entity_ids(hass)
        if "area" in kinds:
            inventory["area"] = {
                item.id for item in ar.async_get(hass).async_list_areas()
            }
        if "label" in kinds:
            inventory["label"] = {
                item.label_id for item in lr.async_get(hass).async_list_labels()
            }
        if "device" in kinds:
            registry = dr.async_get(hass)
            devices = registry.devices
            # Older HA versions expose a mapping. Current HA exposes device entries.
            entries = devices.values() if isinstance(devices, Mapping) else devices
            inventory["device"] = {item.id for item in entries}
            inventory["device"].update(
                item.id for item in getattr(registry, "child_devices", ())
            )
    except Exception as err:
        log_handled_failure(
            _LOGGER, "Restore destination privacy inventory unavailable", err
        )
        raise HomeAssistantError(
            "Destination privacy references could not be verified"
        ) from None
    return await asyncio.to_thread(_reference_report, config, inventory)


def _entity_ids(hass: HomeAssistant) -> set[str]:
    return set(hass.states.async_entity_ids()).union(
        item.entity_id for item in er.async_get(hass).entities.values()
    )


def _static_action_references(sequences: list[Any]) -> tuple[set[str], set[str]]:
    """Recognize saved literal services, scenes and entity targets only."""
    from .script_payload import literal_service_name
    from .script_structure import iter_script_actions

    services: set[str] = set()
    entities: set[str] = set()
    for sequence in sequences:
        if not isinstance(sequence, list) or not all(
            isinstance(item, Mapping) for item in sequence
        ):
            continue
        with suppress(ValueError):
            for step in iter_script_actions(sequence, skip_disabled=True):
                if (
                    isinstance(scene := step.get("scene"), str)
                    and scene.startswith("scene.")
                    and _STATIC_ID.fullmatch(scene)
                ):
                    entities.add(scene)
                service = literal_service_name(step)
                if service is None or not _STATIC_ID.fullmatch(service):
                    continue
                services.add(service)
                target = step.get("target")
                entity_ids = (
                    target.get("entity_id") if isinstance(target, Mapping) else None
                )
                if isinstance(entity_ids, str):
                    entity_ids = [entity_ids]
                if isinstance(entity_ids, (list, tuple)):
                    entities.update(
                        item
                        for item in entity_ids
                        if isinstance(item, str) and _STATIC_ID.fullmatch(item)
                    )
    return services, entities


def _compatibility_warning(kind: str, values: set[str], message: str) -> dict[str, Any]:
    sample = sorted(values)[:_REFERENCE_SAMPLE_LIMIT]
    display = ", ".join(value[:_REFERENCE_DISPLAY_LIMIT] for value in sample)
    if len(values) > len(sample):
        display += f" and {len(values) - len(sample)} more"
    return {"kind": kind, "count": len(values), "summary": f"{message} ({display})."}


@contextmanager
def _advisory_check(label: str) -> Iterator[None]:
    """Keep one unavailable source from invalidating the preview."""
    try:
        yield
    except Exception as err:
        log_handled_failure(
            _LOGGER, f"Restore compatibility check unavailable for {label}", err
        )


async def async_restore_compatibility_warnings(
    hass: HomeAssistant,
    config: Mapping[str, Any] | None,
    request_rules: Mapping[str, Any] | None,
    *,
    user_id: str | None,
    subentry_id: str,
) -> list[dict[str, Any]]:
    """Report exact dependencies using the destination's current inventory."""
    from .agent_config import function_tool_enabled
    from .ha_llm_tools import async_discover, preview_context, reference_key
    from .management_function_quarantine import (
        inspect_function_groups,
        inspect_function_tools,
    )
    from .request import ha_tool_discovery_references
    from .skills import SkillManager

    warnings = []
    sequences: list[Any] = []
    if config is not None:
        with _advisory_check("Skills"):
            skills = config.get(CONF_SKILLS)
            if (
                isinstance(skills, Sequence)
                and not isinstance(skills, str)
                and (manager := SkillManager.get_loaded_instance(hass)) is not None
            ):
                missing = {
                    name
                    for name in skills
                    if isinstance(name, str) and manager.get_skill(name) is None
                }
                if missing:
                    warnings.append(
                        _compatibility_warning(
                            "skill", missing, "Skills missing on this installation"
                        )
                    )

        tools: list[dict[str, Any]] = []
        with _advisory_check("Function Tool configuration"):
            tools = inspect_function_tools(config)
        with _advisory_check("Script Function Tools"):
            sequences.extend(
                function["sequence"]
                for tool in tools
                if function_tool_enabled(tool)
                and (function := tool["function"]).get("type") == "script"
            )
        if tools:
            with _advisory_check("Home Assistant tools"):
                groups = inspect_function_groups(
                    config.get(CONF_FUNCTION_GROUPS, []), tools
                )
                references = ha_tool_discovery_references(tools, groups, config)
                if references:
                    # A failed source cannot establish absence.
                    async with asyncio.timeout(3):
                        discovered = await async_discover(
                            hass,
                            preview_context(hass, user_id, subentry_id=subentry_id),
                            references,
                        )
                    unavailable = set(discovered.unavailable_sources)
                    missing = {
                        f"{ref['api_id']}/{ref['source_id']}/{ref['tool_name']}"
                        for ref in references
                        if reference_key(ref) not in discovered.tools
                        and ref["api_id"] not in unavailable
                        and f"{ref['api_id']}/{ref['source_id']}" not in unavailable
                    }
                    if missing:
                        warnings.append(
                            _compatibility_warning(
                                "ha_tool",
                                missing,
                                "Home Assistant tools unavailable in this destination preview",
                            )
                        )

    if request_rules is not None:
        with _advisory_check("Request Rules actions"):
            sequences.extend(
                rule["action"]["actions"]
                for rule in request_rules.get("rules", [])
                if rule.get("enabled", True)
                and rule.get("action_type") == "local_action"
            )
    services: set[str] = set()
    entities: set[str] = set()
    if sequences:
        with _advisory_check("literal action references"):
            services, entities = await asyncio.to_thread(
                _static_action_references, sequences
            )
    if services:
        with _advisory_check("the service registry"):
            has_service = getattr(getattr(hass, "services", None), "has_service", None)
            if callable(has_service) and (
                missing := {
                    name for name in services if not has_service(*name.split(".", 1))
                }
            ):
                warnings.append(
                    _compatibility_warning(
                        "service",
                        missing,
                        "Literal Home Assistant actions currently unavailable",
                    )
                )
    if entities:
        with _advisory_check("the entity registry"):
            if getattr(hass, "states", None) is not None and (
                missing := entities - _entity_ids(hass)
            ):
                warnings.append(
                    _compatibility_warning(
                        "entity",
                        missing,
                        "Literal entity targets missing on this installation",
                    )
                )
    return warnings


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
