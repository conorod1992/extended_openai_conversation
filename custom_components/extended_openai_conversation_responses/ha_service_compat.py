"""Prepare genuine HA services once without changing the global registry.

HA has no public prepared-call dispatch API. Keep Core callable shapes
and the private, call-local registry here. Preserve HA's job, events, context
and response handling. Adapters use their own dispatch path and
remain opaque to replay matching. No traceback or frame inspection is needed:
validation finishes before a receipt starts; later failures cannot prove refusal.
"""

from collections.abc import Iterable, Mapping
from copy import copy, deepcopy
from dataclasses import dataclass
from functools import partial
from typing import Any

from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
    CONF_EXCLUDE,
)
from homeassistant.core import HomeAssistant, Service, ServiceRegistry
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import (
    entity_registry as er,
    service as service_helpers,
    target as target_helpers,
)

from .delayed_authorization import async_recheck_dispatch_access
from .execution_arguments import SERVICE_TARGET_KEYS, prepare_service_target
from .execution_outcomes import execution_refused
from .ha_permissions import ActionAuthorizationError, verified_active
from .ha_schema import schema_for_ha
from .schema_errors import SCHEMA_ERRORS


def _registered_service(
    registry: ServiceRegistry, domain: str, service: str
) -> Service:
    handler = registry.async_services_for_domain(domain.lower()).get(service.lower())
    if handler is None:
        raise ServiceNotFound(domain, service)
    return handler


class ScheduledServiceSchemaError(HomeAssistantError):
    """A native service schema refused an action during preparation."""


@dataclass(frozen=True, slots=True)
class PreparedServiceData:
    """One registered schema's input and output for a stock native action."""

    handler: Service
    raw: dict[str, Any]
    processed: dict[str, Any]


def prepare_native_service_data(
    hass: HomeAssistant, domain: str, service: str, data: Mapping[str, Any]
) -> PreparedServiceData:
    """Run the actual HA schema once for this preparation phase."""
    handler = _registered_service(hass.services, domain, service)
    raw = deepcopy(dict(data))
    try:
        processed = handler.schema(raw) if handler.schema is not None else raw
    except SCHEMA_ERRORS as err:
        raise ScheduledServiceSchemaError(
            f"Home Assistant service {domain}.{service} arguments do not match "
            "the registered schema"
        ) from err
    if not isinstance(processed, Mapping):
        raise ScheduledServiceSchemaError(
            f"Home Assistant service {domain}.{service} did not prepare an object"
        )
    return PreparedServiceData(handler, raw, dict(processed))


def validate_scheduled_service_data(
    hass: HomeAssistant, domain: str, service: str, data: Mapping[str, Any]
) -> None:
    """Check the registered schema without dispatching or changing saved arguments."""
    handler = _registered_service(hass.services, domain, service)
    if handler.schema is not None:
        try:
            handler.schema(deepcopy(dict(data)))
        except SCHEMA_ERRORS as err:
            raise ScheduledServiceSchemaError(
                f"Home Assistant service {domain}.{service} arguments do not match "
                "the registered schema"
            ) from err


def registered_service_target(hass: HomeAssistant, domain: str, service: str) -> Any:
    """Return the registered callable without unwrapping custom handlers."""
    services_for_domain = getattr(
        getattr(hass, "services", None), "async_services_for_domain", None
    )
    registered = (
        services_for_domain(domain).get(service) if services_for_domain else None
    )
    return registered.job.target if registered is not None else None


def is_entity_service_dispatcher(handler: Any) -> bool:
    """Recognize Core dispatchers that resolve selectors, including callables."""
    return isinstance(handler, partial) and (
        handler.func is getattr(service_helpers, "entity_service_call", None)
        or handler.func is getattr(service_helpers, "batched_entity_service_call", None)
    )


@dataclass(frozen=True, slots=True)
class EntityServiceRegistration:
    """Only the dispatcher facts used to check participants before a call."""

    entities: Mapping[str, Any]
    required_features: Iterable[int] | None
    device_classes: Iterable[str | None] | None


def entity_service_registration(
    hass: HomeAssistant, domain: str, service: str
) -> EntityServiceRegistration | None:
    """Read known HA entity-service registrations across Core versions."""
    domain, service = domain.lower(), service.lower()
    target = registered_service_target(hass, domain, service)
    if not is_entity_service_dispatcher(target) or len(target.args) < 2:
        return None
    entities = target.args[1]
    if callable(entities):
        entities = entities()
    # Older HA dispatch helpers receive the component's entity platforms.
    if isinstance(entities, (list, tuple)):
        entities = {
            entity_id: entity
            for platform in entities
            for entity_id, entity in platform.entities.items()
        }
    if not isinstance(entities, Mapping):
        return None
    return EntityServiceRegistration(
        entities,
        target.keywords.get(
            "required_features", target.args[4] if len(target.args) > 4 else None
        ),
        target.keywords.get("entity_device_classes"),
    )


def _entity_dispatcher(target: Any) -> str | None:
    """Only Core dispatchers with selector-stripping contracts are precise."""
    if not isinstance(target, partial):
        return None
    if target.func is getattr(service_helpers, "batched_entity_service_call", None):
        return "batched"
    func = target.args[2] if len(target.args) > 2 else target.keywords.get("func")
    if target.func is getattr(
        service_helpers, "entity_service_call", None
    ) and isinstance(func, str):
        return "entity"
    return None


def is_power_dispatch(domain: str, service: str) -> bool:
    return domain == "homeassistant" and service in {"turn_on", "turn_off", "toggle"}


type PowerDelegates = tuple[tuple[str, Service | None], ...]


def power_delegates(
    hass: HomeAssistant, domain: str, service: str, entity_ids: Iterable[str]
) -> PowerDelegates:
    """Remember the live service registrations a generic command can reach."""
    if not is_power_dispatch(domain, service):
        return ()
    domains = {item.partition(".")[0] for item in entity_ids}
    return tuple(
        (name, hass.services.async_services_for_domain(name).get(service))
        for name in sorted(domains - {"homeassistant"})
    )


def same_power_delegates(
    hass: HomeAssistant, service: str, registrations: PowerDelegates
) -> bool:
    """Two handlers for the same entity IDs can have different effects."""
    return all(
        hass.services.async_services_for_domain(name).get(service) is original
        for name, original in registrations
    )


def _generic_power(target: Any, domain: str, service: str) -> bool:
    return (
        is_power_dispatch(domain, service)
        and not hasattr(target, "__wrapped__")
        and (getattr(target, "__module__", None), getattr(target, "__qualname__", None))
        in {
            (
                "homeassistant.components.homeassistant",
                "async_setup.<locals>.async_handle_turn_service",
            ),
            (
                "homeassistant.components.homeassistant.services",
                "_async_handle_turn_service",
            ),
        }
    )


def _consumes_entity_selection(handler: Any, domain: str, service: str) -> bool:
    if _entity_dispatcher(handler) == "entity":
        return True
    # Core light handlers consume the prepared parameters, while arbitrary
    # callable entity handlers may inspect the original selector order.
    name = {
        "turn_on": "async_handle_light_on_service",
        "turn_off": "async_handle_light_off_service",
        "toggle": "async_handle_toggle_service",
    }.get(service)
    if (
        domain != "light"
        or name is None
        or not (
            isinstance(handler, partial)
            and handler.func is getattr(service_helpers, "entity_service_call", None)
        )
    ):
        return False
    func = handler.args[2] if len(handler.args) > 2 else handler.keywords.get("func")
    callback = getattr(func, "target", None)
    return (
        getattr(callback, "__module__", None),
        getattr(callback, "__qualname__", None),
    ) in {
        ("homeassistant.components.light", f"async_setup.<locals>.{name}"),
        ("homeassistant.components.light.services", f"_{name}"),
    }


@dataclass(frozen=True, slots=True)
class NativeTimingEffect:
    """Known HA target scope and, where proven, the resulting light power state."""

    entities: frozenset[str]
    light_power: bool | None = None
    operation: str | None = None

    def may_substitute_for(self, other: NativeTimingEffect) -> bool:
        return not self.entities.isdisjoint(other.entities) and (
            self.light_power is None
            or other.light_power is None
            or self.light_power == other.light_power
        )


def entity_may_forward_to_members(hass: HomeAssistant, entity_id: str) -> bool:
    """Recognize HA groups and entities that advertise group-style membership."""
    state = hass.states.get(entity_id)
    entry = er.async_get(hass).async_get(entity_id)
    return (
        entity_id.startswith("group.")
        or (entry is not None and entry.platform == "group")
        or (state is not None and ATTR_ENTITY_ID in state.attributes)
    )


def _timing_service_data(
    handler: Service, data: dict[str, Any]
) -> dict[str, Any] | None:
    if handler.schema is not None:
        try:
            processed = handler.schema(deepcopy(data))
        except SCHEMA_ERRORS:
            pass
        else:
            if isinstance(processed, dict):
                return processed
        return None
    return data


def _light_timing_power(service: str, processed: dict[str, Any] | None) -> bool | None:
    if service == "turn_off":
        return False
    if service != "turn_on" or processed is None:
        return None
    # Recent Core computes light parameters in the service schema. Older Core
    # leaves them flat and converts percentage brightness in the handler.
    parameters = processed.get("params", processed)
    if not isinstance(parameters, Mapping) or parameters.keys() & {
        "profile",
        "brightness_step",
        "brightness_step_pct",
        "white",
    }:
        # Core can use the entity's current brightness or replace white with
        # explicit brightness. The white value alone proves no power outcome.
        return None
    brightness = parameters.get("brightness")
    if type(brightness) is int:
        return brightness > 0
    percent = parameters.get("brightness_pct")
    if isinstance(percent, (int, float)) and not isinstance(percent, bool):
        return round(255 * percent / 100) > 0
    return None


def _timing_operation(
    domain: str, service: str, processed: dict[str, Any] | None
) -> str | None:
    """Identify a stock operation independently of its resolved target set."""
    from .tool_replay_guard import UnidentifiableEffect, effect_signature

    if processed is None:
        return None
    parameters = {
        key: value for key, value in processed.items() if key not in SERVICE_TARGET_KEYS
    }
    if hasattr(target_helpers, "async_extract_excluded_entity_ids"):
        parameters.pop(CONF_EXCLUDE, None)
    try:
        return effect_signature("timing_operation", (domain, service, parameters))
    except UnidentifiableEffect, RecursionError:
        return None


def native_service_timing_effects(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: dict[str, Any],
    *,
    prepared_data: PreparedServiceData | None = None,
) -> tuple[NativeTimingEffect, ...] | None:
    """Resolve effective HA selectors for admission, using only copied inputs."""
    from .ha_actions import _action_supports_previous_state, _resolve_action_targets

    handler = _registered_service(hass.services, domain, service)
    generic = _generic_power(handler.job.target, domain, service)
    if not generic and not _consumes_entity_selection(
        handler.job.target, domain, service
    ):
        return None
    if prepared_data is None and any(
        not isinstance(target, str)
        for key in SERVICE_TARGET_KEYS
        for target in prepare_service_target(data.get(key)) or ()
    ):
        # Refused calls can reach this advisory path with raw arguments.
        # A malformed selector cannot prove independence from another write.
        return None
    processed = (
        prepared_data.processed
        if prepared_data is not None
        else _timing_service_data(handler, data)
    )
    selected, _ = _resolve_action_targets(
        hass, domain, service, data if processed is None else processed, None
    )
    registry = er.async_get(hass)
    effects = []
    for entity_domain in {item.partition(".")[0] for item in selected}:
        if not generic and entity_domain != domain:
            continue
        if generic and (
            entity_domain == "homeassistant"
            or not hass.services.has_service(entity_domain, service)
        ):
            continue  # Core skips targets with no generic power delegate.
        delegate = (
            _registered_service(hass.services, entity_domain, service)
            if generic
            else handler
        )
        if not (
            _action_supports_previous_state(entity_domain, service)
            and _consumes_entity_selection(delegate.job.target, entity_domain, service)
        ):
            return None
        entities = frozenset(
            item for item in selected if item.startswith(f"{entity_domain}.")
        )
        for entity_id in entities:
            state = hass.states.get(entity_id)
            entry = registry.async_get(entity_id)
            if state is None and entry is None:
                return None  # An unresolved selector cannot establish independence.
            if entity_may_forward_to_members(hass, entity_id):
                return None  # Group helper services can forward to other targets.
        values = (
            _timing_service_data(delegate, processed)
            if generic and processed is not None
            else processed
        )
        power = (
            _light_timing_power(service, values) if entity_domain == "light" else None
        )
        effects.append(
            NativeTimingEffect(
                entities, power, _timing_operation(entity_domain, service, values)
            )
        )
    return tuple(effects) or None


async def _entity_target_identity(
    hass: HomeAssistant,
    handler: Any,
    processed: Any,
    domain: str,
    service: str,
    context: Any,
    *,
    require_active: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """Resolve complete participant sets, retaining callable handler semantics."""
    target = handler.job.target
    dispatcher = _entity_dispatcher(target)
    generic = _generic_power(target, domain, service)
    if not isinstance(processed, Mapping) or not (generic or dispatcher):
        return processed, {}
    from .ha_actions import (
        _resolve_action_targets,
        explicit_service_refusal_entity_ids,
        service_target_entity_ids,
    )

    selected, explicit = _resolve_action_targets(
        hass, domain, service, processed, None, reject_match_all=not generic
    )
    if generic:
        # Core forwards selector data to its delegates. A callable delegate can
        # observe that representation, so it must keep the existing raw identity.
        domains = {entity_id.split(".", 1)[0] for entity_id in selected}
        if any(
            (delegate := hass.services.async_services_for_domain(item).get(service))
            is None
            or _entity_dispatcher(delegate.job.target) != "entity"
            for item in domains
        ):
            identity = dict(processed)
            if isinstance(ids := identity.get(ATTR_ENTITY_ID), list):
                identity[ATTR_ENTITY_ID] = sorted(set(ids))
            return identity, {}
    # Indirect nonparticipants are skipped, but an explicit feature/device-class
    # refusal makes the entire entity call different from its valid correction.
    refused = set()
    for entity_domain in domains if generic else (domain,):
        refused.update(
            # Core turns even indirect generic selections into explicit delegate
            # IDs, unlike a direct domain service's own area/device selection.
            explicit_service_refusal_entity_ids(
                hass, entity_domain, service, selected if generic else explicit
            )
        )
    selected = (
        service_target_entity_ids(hass, domain, service, selected, explicit=set())
        | refused
    )
    if user_id := getattr(context, "user_id", None):
        user = await hass.auth.async_get_user(user_id)
        if user is None:
            if require_active:
                raise ActionAuthorizationError(
                    "Home Assistant user is unavailable or inactive"
                )
            return object(), {}  # Unknown ownership cannot establish a distinct effect.
        if not verified_active(user):
            raise ActionAuthorizationError(
                "Home Assistant user is unavailable or inactive"
            )
        if not user.is_admin:
            from homeassistant.auth.permissions.const import POLICY_CONTROL

            authorized = {
                item
                for item in selected
                if user.permissions.check_entity(item, POLICY_CONTROL)
            }
            if require_active and authorized != selected:
                raise ActionAuthorizationError(
                    "Home Assistant target permission changed after preparation"
                )
            selected = authorized
    if generic and refused:
        refusing_domains = {item.split(".", 1)[0] for item in refused}
        if any(item.split(".", 1)[0] not in refusing_domains for item in selected):
            # Core runs delegates concurrently: another domain may already have
            # acted. A changed target must not evade that uncertain partial effect.
            # Unidentifiable preparation retains the existing fail-closed receipt
            # contract until a successful acknowledgment clears the conversation.
            return object(), {}
    identity = {
        key: value
        for key, value in processed.items()
        if key
        not in {
            ATTR_ENTITY_ID,
            ATTR_AREA_ID,
            ATTR_DEVICE_ID,
            ATTR_FLOOR_ID,
            ATTR_LABEL_ID,
        }
    }
    if hasattr(target_helpers, "async_extract_excluded_entity_ids"):
        identity.pop(CONF_EXCLUDE, None)
    identity[ATTR_ENTITY_ID] = sorted(selected)
    power = {}
    if generic or (
        dispatcher == "entity" and service in {"turn_on", "turn_off", "toggle"}
    ):
        # Opposite dispatcher families are conservatively cross-checked by full
        # target set. Their schemas/defaults may differ, so never collapse all
        # same-family calls or arbitrary service aliases.
        power = {
            "side": "generic" if generic else "entity",
            "service": service,
            "entities": sorted(selected),
        }
    return identity, power


def _prepared_registry(
    hass: HomeAssistant,
    domain: str,
    service: str,
    handler: Service,
    processed: Any,
) -> ServiceRegistry:
    """Prove the private registration is isolated before starting any effect."""
    try:
        registry = ServiceRegistry(hass)
        local = copy(handler)
        if (
            registry is hass.services
            or not isinstance(registry._services, dict)
            or registry._services
            or local is handler
            or local.job is not handler.job
            or local.supports_response is not handler.supports_response
        ):
            raise TypeError
        local.schema = schema_for_ha(lambda _data: processed)
        registry._services = {domain: {service: local}}
        if registry.async_services_for_domain(domain).get(service) is not local:
            raise TypeError
    except AttributeError, TypeError:
        execution_refused()
        raise HomeAssistantError(
            "Home Assistant service registration has changed. No action was sent. "
            "Check compatibility with this Home Assistant version."
        ) from None
    return registry


async def prepare_service_dispatch(
    hass: HomeAssistant,
    domain: str,
    service: str,
    kwargs: dict[str, Any],
    *,
    prepared_data: PreparedServiceData | None = None,
    control_targets: set[str] | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Return a prepared local registry, or the original opaque adapter."""
    registry = hass.services
    if (
        type(registry) is not ServiceRegistry
        or getattr(registry.async_call, "__func__", None)
        is not ServiceRegistry.async_call
    ):
        await async_recheck_dispatch_access(
            hass, kwargs.get("context"), control_targets
        )
        return registry, {
            "data": dict(kwargs["service_data"]),
            "target": dict(kwargs.get("target", {})),
        }
    handler = _registered_service(registry, domain, service)
    if prepared_data is None:
        raw = dict(kwargs["service_data"])
        raw.update(kwargs.get("target", {}))
        processed = handler.schema(raw) if handler.schema is not None else raw
    else:
        if handler is not prepared_data.handler:
            execution_refused()
            raise HomeAssistantError("Home Assistant service changed after preparation")
        raw = dict(prepared_data.raw)
        processed = dict(prepared_data.processed)
    try:
        identity, power = await _entity_target_identity(
            hass,
            handler,
            processed,
            domain.lower(),
            service.lower(),
            kwargs.get("context"),
            **({"require_active": True} if prepared_data is not None else {}),
        )
    except HomeAssistantError:
        # Target preparation can refuse the live user before the final
        # delayed check. Preserve that refusal if Script continues past it.
        execution_refused()
        raise
    await async_recheck_dispatch_access(hass, kwargs.get("context"), control_targets)
    if (
        registry.async_services_for_domain(domain.lower()).get(service.lower())
        is not handler
    ):
        execution_refused()
        raise HomeAssistantError(
            "Home Assistant service changed during preparation; retry"
        )
    prepared_registry = _prepared_registry(
        hass, domain.lower(), service.lower(), handler, processed
    )
    # HA's service event contains raw input, including validator mutations.
    kwargs["service_data"] = raw
    kwargs.pop("target", None)
    return prepared_registry, {
        "data": identity,
        "target": {},
        **({"_power_recovery": power} if power else {}),
    }
