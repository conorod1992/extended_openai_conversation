"""Shared Home Assistant action execution seam."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
    CONF_EXCLUDE,
    ENTITY_MATCH_ALL,
)
from homeassistant.core import Context, HomeAssistant, State, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
    target as target_helpers,
)

from .const import DOMAIN, SERVICE_PROCESS
from .exceptions import EffectOutcomeUnknown, NestedConversationRejected
from .function_tool_recovery import should_report_uncertain_effects
from .ha_permissions import (
    ActionAuthorizationError,
    async_require_control_permission,
    get_active_ha_context,
)
from .ha_service_compat import (
    _entity_dispatcher,
    _generic_power,
    entity_service_registration,
    is_entity_service_dispatcher,
    is_power_dispatch,
    power_delegates,
    prepare_service_dispatch,
    registered_service_target,
    same_power_delegates,
)
from .indirect_targets import validate_indirect_targets
from .operational_errors import log_recovery
from .schema_errors import SCHEMA_ERRORS as _SERVICE_SCHEMA_ERRORS

if TYPE_CHECKING:
    from .native_action_plan import PreparedNativeAction

_LOGGER = logging.getLogger(__name__)

# These HA response actions retrieve data. Do not count them as device or
# list changes in spoken receipts. Other response actions can perform writes.
_LOOKUP_ACTIONS = frozenset(
    {("todo", "get_items"), ("calendar", "get_events"), ("weather", "get_forecasts")}
)

ActionTargetRevalidator = Callable[[HomeAssistant, set[str]], None]
type ActionTargetCheck = tuple[set[str], Callable[[], None]]
_ACTIVE_ACTION_TARGET_REVALIDATOR: ContextVar[ActionTargetRevalidator | None] = (
    ContextVar("extended_openai_action_target_revalidator", default=None)
)


@contextmanager
def action_target_revalidation(
    revalidator: ActionTargetRevalidator,
) -> Iterator[None]:
    """Recheck the active tool's target scope at the side-effect boundary."""
    token = _ACTIVE_ACTION_TARGET_REVALIDATOR.set(revalidator)
    try:
        yield
    finally:
        _ACTIVE_ACTION_TARGET_REVALIDATOR.reset(token)


async def async_call_ha_action(
    hass: HomeAssistant,
    domain: str,
    service: str,
    *,
    data: Mapping[str, Any] | None = None,
    target: Mapping[str, Any] | None = None,
    blocking: bool = False,
    context: Context | None = None,
    include_response: bool = False,
) -> dict[str, Any]:
    """Call one HA action through the integration's common authorization seam.

    Both model-driven native service calls and administrator-configured local
    Request Rules pass through this backend-enforced policy seam.
    """
    domain, service = domain.lower(), service.lower()
    context = context or get_active_ha_context()
    await async_authorize_ha_action(
        hass, domain, service, data=data, target=target, context=context
    )
    return await _async_call_ha_action_unchecked(
        hass,
        domain,
        service,
        data=data,
        target=target,
        blocking=blocking,
        context=context,
        include_response=include_response,
    )


async def async_authorize_ha_action(
    hass: HomeAssistant,
    domain: str,
    service: str,
    *,
    data: Mapping[str, Any] | None = None,
    target: Mapping[str, Any] | None = None,
    context: Context | None = None,
    admission_checks: list[ActionTargetCheck] | None = None,
) -> set[str]:
    """Authorize the exact dispatch without replacing native service responses."""
    domain, service = domain.lower(), service.lower()
    context = context or get_active_ha_context()
    entity_ids, recheck = _action_target_guard(
        hass,
        domain,
        service,
        data,
        target,
        queue_admission=admission_checks is not None,
    )
    await async_require_control_permission(hass, entity_ids, context=context)
    recheck()
    if admission_checks is not None:
        # A queue writer starts on a later loop turn. Keep the original
        # identities and scope so it need not run any service schema again.
        admission_checks.append((entity_ids, recheck))
    return entity_ids


def _action_target_guard(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: Mapping[str, Any] | None,
    target: Mapping[str, Any] | None,
    *,
    queue_admission: bool = False,
) -> ActionTargetCheck:
    """Keep the original selectors, participants and owners across an await."""
    entity_ids = resolve_action_entity_ids(hass, domain, service, data, target)
    target_identity = _target_identity(hass, entity_ids)
    service_identity = _service_identity(hass, domain, service)
    delegates = power_delegates(hass, domain, service, entity_ids)
    revalidator = _ACTIVE_ACTION_TARGET_REVALIDATOR.get()

    def recheck() -> None:
        # A visible entity_id can be reused by a different registry entry. Even
        # explicit IDs can gain participants without replacing the service.
        if (
            resolve_action_entity_ids(hass, domain, service, data, target) != entity_ids
            or not _same_target_identity(
                _target_identity(hass, entity_ids),
                target_identity,
                queue_admission=queue_admission,
            )
            or _service_identity(hass, domain, service) is not service_identity
            or not same_power_delegates(hass, service, delegates)
        ):
            raise ActionAuthorizationError(
                "Home Assistant target changed while authorization was in progress; "
                "please retry"
            )
        if revalidator is not None:
            revalidator(hass, entity_ids)

    return entity_ids, recheck


async def async_dispatch_ha_service(
    hass: HomeAssistant,
    domain: str,
    service: str,
    kwargs: dict[str, Any],
    *,
    native_action: PreparedNativeAction | None = None,
    recheck_rule: Callable[[], None] | None = None,
    accepted_power_command: Callable[[str | None], None] | None = None,
) -> Any:
    """Dispatch an already authorized call with a shared, prepared effect receipt.

    Script and native callers retain their own authorization and response policy.
    Return HA's actual response unchanged, including nonblocking call semantics.
    """
    domain, service = domain.lower(), service.lower()
    context = kwargs.get("context")
    request_response = bool(kwargs.get("return_response", False))
    from .execution_outcomes import (
        execution_completed,
        execution_refused,
        execution_rejected,
        execution_started,
        native_service_effect_pending,
    )

    try:
        revalidator = _ACTIVE_ACTION_TARGET_REVALIDATOR.get()
        if native_action is None:
            # Legacy native actions and Script have no prepared plan. Receipt
            # preparation can wait again after the original authorization.
            recheck = None
            targets = None
            if (
                revalidator is not None
                or recheck_rule is not None
                or is_power_dispatch(domain, service)
            ):
                targets, recheck = _action_target_guard(
                    hass, domain, service, kwargs["service_data"], kwargs.get("target")
                )
            registry, prepared = await prepare_service_dispatch(
                hass, domain, service, kwargs, control_targets=targets
            )
            if recheck is not None:
                try:
                    recheck()
                    if recheck_rule is not None:
                        recheck_rule()
                except HomeAssistantError:
                    # A Script can continue after a denied service call.
                    execution_refused()
                    raise
        else:
            from .native_action_plan import require_current_action

            targets = {entity_id for entity_id, _ in native_action.action.scope}
            registry, prepared = await prepare_service_dispatch(
                hass,
                domain,
                service,
                kwargs,
                prepared_data=native_action.service_data,
                control_targets=targets if revalidator is not None else None,
            )
            if native_action.lookup is not None:
                from .targetless_lookup import require_lookup_admin

                await require_lookup_admin(hass, context)
            require_current_action(hass, native_action)
            if revalidator is not None:
                revalidator(hass, targets)
    except _SERVICE_SCHEMA_ERRORS as err:
        execution_refused()
        raise HomeAssistantError(str(err)) from err

    if (
        native_service_effect_pending()
        and isinstance(identity_data := prepared["data"], Mapping)
        and isinstance(entity_id := identity_data.get(ATTR_ENTITY_ID), str)
    ):
        # A retry using a singleton list can repeat the same native effect.
        # Normalize the receipt while dispatch keeps the service's own payload.
        prepared["data"] = {**identity_data, ATTR_ENTITY_ID: [entity_id]}

    recovery_alias = check_alias = ""
    if power := prepared.pop("_power_recovery", None):
        from .tool_replay_guard import effect_signature

        side = power.pop("side")
        alias = {
            **power,
            "user_id": getattr(context, "user_id", None),
            "return_response": request_response,
        }
        recovery_alias = effect_signature(f"ha_power_{side}", alias)
        check_alias = effect_signature(
            f"ha_power_{'entity' if side == 'generic' else 'generic'}", alias
        )
    effect = {
        "domain": domain,
        "service": service,
        **prepared,
        "return_response": request_response,
        "user_id": getattr(context, "user_id", None),
    }
    if accepted_power_command is not None:
        from .tool_replay_guard import rule_power_key

        # A handler can mutate its input. Capture the effective request now
        # and publish only after a genuine HA dispatch has returned.
        command = (
            rule_power_key(effect)
            if registry is not hass.services and kwargs.get("blocking")
            else None
        )
    receipt = execution_started(
        recovery_alias=recovery_alias,
        check_alias=check_alias,
        kind="ha_service" if registry is not hass.services else "backend",
        prepared=effect,
    )
    if receipt is not None:
        receipt.lookup = (
            receipt.kind == "ha_service"
            and request_response
            and (
                (domain, service) in _LOOKUP_ACTIONS
                or (native_action is not None and native_action.lookup is not None)
            )
        )
    try:
        response = await registry.async_call(domain=domain, service=service, **kwargs)
    except Exception as err:
        if (domain, service) == (DOMAIN, SERVICE_PROCESS) and isinstance(
            err, NestedConversationRejected
        ):
            execution_rejected(receipt)
            raise
        if receipt is not None and should_report_uncertain_effects():
            # The dispatcher already crossed the effect boundary. Even a
            # schema error from an adapter or delegated handler is ambiguous.
            failure = EffectOutcomeUnknown(lookup_failed=receipt.lookup)
            log_recovery(
                _LOGGER,
                f"Home Assistant did not confirm the action. {str(failure).rstrip('.')}",
                err,
                advice="Check the target device and integration.",
            )
            failure.reported = True
            raise failure from None
        if isinstance(err, _SERVICE_SCHEMA_ERRORS):
            raise HomeAssistantError(str(err)) from err
        raise
    execution_completed(receipt)
    if accepted_power_command is not None:
        accepted_power_command(command)
    return response


async def _async_call_ha_action_unchecked(
    hass: HomeAssistant,
    domain: str,
    service: str,
    *,
    data: Mapping[str, Any] | None = None,
    target: Mapping[str, Any] | None = None,
    blocking: bool = False,
    context: Context | None = None,
    include_response: bool = False,
    native_action: PreparedNativeAction | None = None,
) -> dict[str, Any]:
    """Call an action after the caller completed policy enforcement."""
    if not hass.services.has_service(domain, service):
        raise ServiceNotFound(domain, service)
    previous_state = _capture_previous_state(hass, domain, service, data, target)
    kwargs: dict[str, Any] = {"service_data": dict(data or {})}
    if target:
        kwargs["target"] = dict(target)
    if blocking:
        kwargs["blocking"] = True
    if context is not None:
        kwargs["context"] = context
    support = hass.services.supports_response(domain, service)
    request_response = support is SupportsResponse.ONLY or (
        include_response and support is SupportsResponse.OPTIONAL
    )
    if request_response:
        kwargs.update(return_response=True, blocking=True)
    response = await async_dispatch_ha_service(
        hass, domain, service, kwargs, native_action=native_action
    )
    if include_response:
        result: dict[str, Any] = {}
        if previous_state:
            result["previous_state"] = previous_state
        if request_response and response is not None:
            result["response"] = response
        return result
    return previous_state


async def async_execute_ha_actions(
    hass: HomeAssistant,
    actions: Sequence[Mapping[str, Any]],
    *,
    context: Context | None = None,
) -> list[dict[str, dict[str, Any]]]:
    """Execute an authorized sequence, stopping at the first failure."""
    results: list[dict[str, dict[str, Any]]] = []
    for action in actions:
        results.append(
            await async_call_ha_action(
                hass,
                str(action["domain"]),
                str(action["service"]),
                data=action.get("data", {}),
                target=action.get("target", {}),
                blocking=True,
                context=context,
            )
        )
    return results


_TARGET_KEYS = (
    ATTR_ENTITY_ID,
    ATTR_DEVICE_ID,
    ATTR_AREA_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
)

_ATTRIBUTE_MAP: dict[str, tuple[tuple[str, str], ...]] = {
    "fan": tuple(
        (name, name)
        for name in ("percentage", "preset_mode", "direction", "oscillating")
    ),
    "climate": tuple(
        (name, name)
        for name in (
            "temperature",
            "target_temp_high",
            "target_temp_low",
            "fan_mode",
            "preset_mode",
            "swing_mode",
            "humidity",
        )
    ),
    "cover": (
        ("current_position", "position"),
        ("current_tilt_position", "tilt_position"),
    ),
    "valve": (("current_position", "position"),),
    "media_player": tuple(
        (name, name)
        for name in (
            "volume_level",
            "is_volume_muted",
            "source",
            "sound_mode",
            "repeat",
            "shuffle",
        )
    ),
    "humidifier": (("humidity", "humidity"), ("mode", "mode")),
    "water_heater": tuple(
        (name, name) for name in ("temperature", "operation_mode", "away_mode")
    ),
}

_STATE_ONLY_DOMAINS = {
    "alarm_control_panel",
    "automation",
    "counter",
    "input_boolean",
    "input_number",
    "input_select",
    "input_text",
    "lock",
    "number",
    "select",
    "switch",
    "text",
}

_NON_REVERSIBLE_DOMAINS = {
    "button",
    "event",
    "input_button",
    "notify",
    "scene",
    "script",
    "stt",
    "timer",
    "tts",
    "update",
}

_AUTOMATION_STATE_SERVICES = {"turn_on", "turn_off", "toggle"}


def serialize_reversible_state(state: State) -> dict[str, Any] | None:
    """Serialize only the control state useful for restoring an entity."""
    domain = state.entity_id.partition(".")[0]
    if domain in _NON_REVERSIBLE_DOMAINS:
        return None

    result: dict[str, Any] = {"state": state.state}
    attributes = state.attributes
    if domain == "light":
        _copy_attribute(attributes, result, "brightness")
        _copy_light_color(attributes, result)
        _copy_attribute(attributes, result, "effect")
    elif domain in _ATTRIBUTE_MAP:
        for source, destination in _ATTRIBUTE_MAP[domain]:
            _copy_attribute(attributes, result, source, destination)
    elif domain not in _STATE_ONLY_DOMAINS:
        # Unknown stateful domains get the conservative state-only fallback.
        return result
    return result


def _copy_light_color(attributes: Mapping[str, Any], result: dict[str, Any]) -> None:
    """Copy one colour representation that matches the light's active mode."""
    color_mode = attributes.get("color_mode")
    color_mode_key = color_mode if isinstance(color_mode, str) else ""
    preferred: str | None = {
        "color_temp": "color_temp_kelvin",
        "hs": "hs_color",
        "xy": "xy_color",
        "rgb": "rgb_color",
        "rgbw": "rgbw_color",
        "rgbww": "rgbww_color",
    }.get(color_mode_key)
    if color_mode_key:
        if preferred is not None:
            _copy_attribute(attributes, result, preferred)
        return
    for attribute in ("rgb_color", "hs_color", "xy_color", "color_temp_kelvin"):
        if attributes.get(attribute) is not None:
            result[attribute] = attributes[attribute]
            return


def _copy_attribute(
    attributes: Mapping[str, Any],
    result: dict[str, Any],
    source: str,
    destination: str | None = None,
) -> None:
    value = attributes.get(source)
    if value is not None:
        result[destination or source] = value


def _capture_previous_state(
    hass: HomeAssistant,
    action_domain: str,
    service: str,
    data: Mapping[str, Any] | None,
    target: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Resolve action targets and capture their state immediately before the call."""
    if not _action_supports_previous_state(action_domain, service):
        return {}
    if not hasattr(hass, "states"):
        return {}
    entity_ids = resolve_action_entity_ids(hass, action_domain, service, data, target)
    result: dict[str, dict[str, Any]] = {}
    for entity_id in sorted(entity_ids):
        entity_domain = entity_id.partition(".")[0]
        if action_domain != "homeassistant" and entity_domain != action_domain:
            continue
        state = hass.states.get(entity_id)
        if not isinstance(state, State):
            continue
        serialized = serialize_reversible_state(state)
        if serialized is not None:
            result[entity_id] = serialized
    return result


def _resolve_target_entity_ids(
    hass: HomeAssistant,
    data: Mapping[str, Any] | None,
    target: Mapping[str, Any] | None,
) -> set[str]:
    """Resolve direct and indirect entity selectors for authorization."""
    selection = _target_selection(data, target)
    if not selection:
        return set()
    referenced = target_helpers.async_extract_referenced_entity_ids(
        hass, target_helpers.TargetSelection(selection)
    )
    return set(referenced.referenced | referenced.indirectly_referenced)


def resolve_action_entity_ids(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: Mapping[str, Any] | None = None,
    target: Mapping[str, Any] | None = None,
    *,
    participants: Callable[[HomeAssistant, str, str, set[str]], set[str] | None]
    | None = None,
) -> set[str]:
    """Resolve selectors using the registered service's actual participants."""
    selected, explicit = _resolve_action_targets(hass, domain, service, data, target)
    if not hasattr(hass, "services"):
        return selected
    participating = service_target_entity_ids(
        hass, domain, service, selected, participants=participants, explicit=explicit
    )
    if participating != selected and is_power_dispatch(domain.lower(), service.lower()):
        # Core rewrites entity_id for each delegate, but leaves area, device,
        # floor and label selections intact. A custom service can still resolve
        # those selectors outside its own domain. Do not grant that wider scope
        # based on permission for its rewritten list of entity IDs alone.
        forwarded = {
            key: value
            for key, value in {**(data or {}), **(target or {})}.items()
            if key in _TARGET_KEYS and key != ATTR_ENTITY_ID
        }
        if forwarded and any(
            handler is not None and not is_entity_service_dispatcher(handler.job.target)
            for _, handler in power_delegates(
                hass, domain.lower(), service.lower(), selected
            )
        ):
            participating |= _resolve_target_entity_ids(hass, forwarded, None)
    # Explicit invalid IDs remain visible to the authorization/validation layer.
    return participating | {
        entity_id
        for entity_id in explicit - participating
        if hass.states.get(entity_id) is None
    }


def _resolve_action_targets(
    hass: HomeAssistant,
    domain: str,
    service: str,
    data: Mapping[str, Any] | None,
    target: Mapping[str, Any] | None,
    *,
    reject_match_all: bool = True,
) -> tuple[set[str], set[str]]:
    """Return selected and explicitly named IDs after effective exclusions."""
    selection = _target_selection(data, target)
    # HA expands this sentinel inside dispatch, after our participant lookup.
    # Treating it as an entity ID would filter it out and authorize no targets
    # while the original request still controls every entity in the domain.
    if reject_match_all and ENTITY_MATCH_ALL in selection.get(ATTR_ENTITY_ID, []):
        raise HomeAssistantError(
            "entity_id 'all' is not supported; select explicit entities, areas, "
            "devices, floors or labels for authorization"
        )
    explicit = set(selection.get(ATTR_ENTITY_ID, [])) - {"all", "none"}
    merged = {**(data or {}), **(target or {})}
    extract_excluded = getattr(
        target_helpers, "async_extract_excluded_entity_ids", None
    )
    if CONF_EXCLUDE not in merged or extract_excluded is None:
        return _resolve_target_entity_ids(hass, data, target), explicit

    domain, service = domain.lower(), service.lower()
    handler = registered_service_target(hass, domain, service)
    generic = _generic_power(handler, domain, service)
    if not generic and not is_entity_service_dispatcher(handler):
        # An opaque handler can interpret an "exclude" field as ordinary data.
        return _resolve_target_entity_ids(hass, data, target), explicit

    if not hasattr(cv, "TARGET_EXCLUDE_SCHEMA"):
        raise HomeAssistantError("Home Assistant cannot validate target exclusions")
    try:
        exclusion = cv.TARGET_EXCLUDE_SCHEMA(merged[CONF_EXCLUDE])
    except _SERVICE_SCHEMA_ERRORS as err:
        raise HomeAssistantError("Invalid Home Assistant target exclusion") from err

    native_selection = target_helpers.TargetSelection(
        {**selection, CONF_EXCLUDE: exclusion}
    )
    referenced = target_helpers.async_extract_referenced_entity_ids(
        hass, native_selection
    )
    selected = set(referenced.referenced | referenced.indirectly_referenced)
    if generic and any(
        hass.services.has_service(entity_domain, service)
        and _entity_dispatcher(registered_service_target(hass, entity_domain, service))
        is None
        for entity_domain in {item.partition(".")[0] for item in selected}
        if entity_domain != "homeassistant"
    ):
        # Generic power forwards the original selectors and exclusion to each
        # delegate. Preserve the existing scope when a delegate can observe them.
        return _resolve_target_entity_ids(hass, data, target), explicit
    if explicit:
        explicit -= extract_excluded(hass, native_selection)
    return selected, explicit


def _target_identity(
    hass: HomeAssistant, entity_ids: set[str]
) -> tuple[tuple[str, Any, Any, Any], ...]:
    """Capture registry/runtime owners, including device membership generations."""
    if not entity_ids:
        return ()
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    identities: list[tuple[str, Any, Any, Any]] = []
    for entity_id in sorted(entity_ids):
        entry = entities.async_get(entity_id)
        device = (
            devices.async_get(entry.device_id)
            if entry is not None and entry.device_id
            else None
        )
        identities.append(
            (
                entity_id,
                entry,
                device,
                hass.states.get(entity_id),
            )
        )
    return tuple(identities)


def _same_target_identity(
    current: tuple[tuple[str, Any, Any, Any], ...],
    previous: tuple[tuple[str, Any, Any, Any], ...],
    *,
    queue_admission: bool = False,
) -> bool:
    """Keep the original owners and state generation through authorization."""
    if len(current) != len(previous):
        return False
    for now, then in zip(current, previous, strict=True):
        if now[0] != then[0] or now[1] is not then[1] or now[2] is not then[2]:
            return False
        state, old = now[3], then[3]
        if state is old:
            continue
        # The queue writer can run after a brightness or other attribute update.
        # HA carries the same last_changed object across those updates. Equal
        # timestamps alone would also match a removed and recreated entity.
        if (
            not queue_admission
            or not isinstance(state, State)
            or not isinstance(old, State)
            or state.state != old.state
            or state.last_changed is not old.last_changed
            or state.attributes.get(ATTR_ENTITY_ID)
            != old.attributes.get(ATTR_ENTITY_ID)
        ):
            return False
    return True


def _service_identity(hass: HomeAssistant, domain: str, service: str) -> Any:
    """Capture the current HA service owner across the authorization await."""
    return hass.services.async_services_for_domain(domain).get(service)


def _target_selection(
    data: Mapping[str, Any] | None, target: Mapping[str, Any] | None
) -> dict[str, Any]:
    validate_indirect_targets(data, target)
    selection: dict[str, Any] = {}
    merged = {**(data or {}), **(target or {})}
    for key in _TARGET_KEYS:
        if merged.get(key) is None:
            continue
        value = merged[key]
        items = value if isinstance(value, list) else [value]
        values = [
            part.strip() if isinstance(part, str) else part
            for item in items
            for part in (item.split(",") if isinstance(item, str) else [item])
            if not isinstance(part, str) or part.strip()
        ]
        if values:
            selection[key] = values
    return selection


def _action_supports_previous_state(domain: str, service: str) -> bool:
    if domain in _NON_REVERSIBLE_DOMAINS:
        return False
    return domain != "automation" or service in _AUTOMATION_STATE_SERVICES


def _service_participants(
    hass: HomeAssistant, domain: str, service: str, selected: set[str]
) -> set[str] | None:
    """Retain unknown/custom service semantics; identify known entity members."""
    registration = entity_service_registration(hass, domain, service)
    if registration is None:
        return None
    return selected & registration.entities.keys()


def _filter_service_features(
    hass: HomeAssistant,
    domain: str,
    service: str,
    selected: set[str],
    explicit: set[str],
) -> set[str]:
    """Match HA's indirect availability/feature filtering; validate explicit IDs."""
    registration = entity_service_registration(hass, domain, service)
    if registration is None:
        return selected
    entities = registration.entities
    required = registration.required_features
    classes = registration.device_classes
    require_available = action_requires_available_entities(domain, service)
    return {
        entity_id
        for entity_id in selected
        if entity_id in explicit
        or (
            (entity := entities.get(entity_id)) is not None
            and (not require_available or getattr(entity, "available", True))
            and (classes is None or entity.device_class in classes)
            and (
                required is None
                or (
                    entity.supported_features is not None
                    and any(
                        entity.supported_features & mask == mask for mask in required
                    )
                )
            )
        )
    }


def explicit_service_refusal_entity_ids(
    hass: HomeAssistant, domain: str, service: str, explicit: set[str]
) -> set[str]:
    """Identify explicit candidates Core refuses before any entity method runs.

    Unavailable entities are skipped before feature validation, even when named
    explicitly. Keep those out so an executed partial call still matches a retry.
    """
    registration = entity_service_registration(hass, domain, service)
    if registration is None:
        return set()
    entities = registration.entities
    available = {
        item
        for item in explicit
        if (entity := entities.get(item)) is not None and entity.available
    }
    return available - _filter_service_features(hass, domain, service, available, set())


def action_requires_available_entities(domain: str | None, service: str | None) -> bool:
    """Recovery operations must be able to target an unavailable entity."""
    domain = domain.lower() if domain is not None else None
    service = service.lower() if service is not None else None
    return (domain, service) not in {
        ("homeassistant", "update_entity"),
        ("homeassistant", "reload_config_entry"),
    }


def service_target_entity_ids(
    hass: HomeAssistant,
    domain: str,
    service: str,
    selected: set[str],
    *,
    participants: Callable[[HomeAssistant, str, str, set[str]], set[str] | None]
    | None = None,
    explicit: set[str] | None = None,
) -> set[str]:
    """Limit policy checks to HA service participants; retain unknown semantics.

    Generic power services dispatch to each selected domain with that service.
    Other generic/custom services must retain every selected entity: filtering
    them by the service domain would hide targets they can actually affect.
    """
    domain, service = domain.lower(), service.lower()
    participants = participants or _service_participants
    explicit = explicit or set()

    def candidates_for(entity_domain: str, entity_ids: set[str]) -> set[str]:
        candidates = participants(hass, entity_domain, service, entity_ids)
        selected_candidates = (
            entity_ids if candidates is None else entity_ids & candidates
        )
        return _filter_service_features(
            hass, entity_domain, service, selected_candidates, explicit
        )

    if is_power_dispatch(domain, service):
        # A wrapper can observe or act on every positive selector, even when
        # its name matches Core or a selected domain has no power service.
        if not _generic_power(
            registered_service_target(hass, domain, service), domain, service
        ):
            return selected
        result: set[str] = set()
        by_domain: dict[str, set[str]] = {}
        for entity_id in sorted(selected):
            by_domain.setdefault(entity_id.split(".", 1)[0], set()).add(entity_id)
        for entity_domain, entity_ids in by_domain.items():
            if entity_domain == "homeassistant" or not hass.services.has_service(
                entity_domain, service
            ):
                continue
            result.update(candidates_for(entity_domain, entity_ids))
        return result
    return candidates_for(domain, selected)
