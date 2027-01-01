"""Server-owned plans for provider calls to the two stock native service tools."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .built_in_functions import BUILT_IN_FUNCTION_PRESETS
from .const import DEFAULT_CONF_FUNCTION_TOOLS
from .exceptions import FunctionValidationInfrastructureError
from .execution_arguments import prepare_service_arguments, prepare_service_target
from .ha_actions import (
    ActionTargetCheck,
    action_requires_available_entities,
    async_authorize_ha_action,
    resolve_action_entity_ids,
)
from .ha_permissions import bind_active_ha_context
from .ha_service_compat import (
    NativeTimingEffect,
    PowerDelegates,
    PreparedServiceData,
    entity_may_forward_to_members,
    native_service_timing_effects,
    power_delegates,
    prepare_native_service_data,
    same_power_delegates,
)
from .regex_execution import match_native_schema_keys
from .safety_hardening import _validate_execute_service_request
from .targetless_lookup import LOOKUPS, LookupGrant, async_lookup_grant

_VERSION = 1
_MULTI = "execute_service"
_SINGLE = "execute_service_single"
_FIELDS = frozenset({"domain", "service", "service_data"})
_ALIASES = frozenset({"data", "entity_id"})
type TargetScope = tuple[tuple[str, str | None], ...]


def stock_native_implementation(tool: Mapping[str, Any]) -> str | None:
    function = tool.get("function", {})
    name = function.get("name")
    return (
        name if function.get("type") == "native" and name in (_MULTI, _SINGLE) else None
    )


class NativeActionInputError(HomeAssistantError):
    """The provider can correct an invalid stock wrapper without guessing at HA effects."""


def _normalize_action(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, Mapping):
        raise NativeActionInputError("Each native action must be an object")
    if arguments.keys() - (_FIELDS | _ALIASES):
        raise NativeActionInputError(
            "Native actions accept only domain, service and service_data. "
            "Put Home Assistant parameters in service_data and timing on the tool call."
        )
    try:
        return prepare_service_arguments(arguments)
    except HomeAssistantError as err:
        raise NativeActionInputError(str(err)) from err


def adapt_native_aliases(
    implementation: str, arguments: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Offer canonical fields to schemas whose older aliases are undeclared."""

    def adapt(record: Any) -> Any:
        if not isinstance(record, Mapping) or not record.keys() & _ALIASES:
            return record
        return prepare_service_arguments(record)

    if implementation == _SINGLE:
        return cast(Mapping[str, Any], adapt(arguments))
    if not isinstance(arguments.get("list"), list):
        return arguments
    return {**arguments, "list": [adapt(action) for action in arguments["list"]]}


def native_batch_has_row_timing(implementation: str | None, arguments: Any) -> bool:
    """Keep row timing visible before configured inputs are projected away."""
    return (
        implementation == _MULTI
        and isinstance(arguments, Mapping)
        and isinstance(rows := arguments.get("list"), list)
        and any(
            isinstance(row, Mapping) and row.get("timing") is not None for row in rows
        )
    )


_STOCK_EXECUTE_SERVICES_PARAMETERS = (
    DEFAULT_CONF_FUNCTION_TOOLS[0]["spec"]["parameters"],
    next(
        preset["tool"]["spec"]["parameters"]
        for preset in BUILT_IN_FUNCTION_PRESETS
        if preset["implementation"] == _MULTI
    ),
)


async def _async_without_authored_inputs(
    hass: HomeAssistant,
    implementation: str,
    arguments: Mapping[str, Any],
    parameters: Mapping[str, Any],
    validated: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Keep authored inputs in the validated call and out of the action wrapper."""
    fields = _FIELDS | _ALIASES
    outer_fields = fields if implementation == _SINGLE else {"list"}
    queries: dict[tuple[str | int, ...], set[str]] = {}
    if extra := arguments.keys() - outer_fields:
        queries[()] = extra
    actions = arguments.get("list") if implementation == _MULTI else None
    if isinstance(actions, list):
        for index, action in enumerate(actions):
            if isinstance(action, Mapping) and (extra := action.keys() - fields):
                queries["list", index] = extra
    # The stock batch schemas are already checked by the coercing validator.
    # An explicitly unrestricted object has no further assertions on a mapping.
    # Still isolate every projection and every other authored contract.
    if not queries and (
        (implementation == _MULTI and parameters in _STOCK_EXECUTE_SERVICES_PARAMETERS)
        or (
            len(parameters) == 2
            and parameters.get("type") == "object"
            and parameters.get("additionalProperties") is True
            and isinstance(validated, Mapping)
        )
    ):
        return arguments
    # References and conditional requirements can reject an omitted field even
    # when there are no extra keys to remove from the native wrapper.
    try:
        active = await hass.async_add_executor_job(
            match_native_schema_keys, parameters, validated, queries
        )
    except HomeAssistantError, OSError:
        # A failed or timed-out worker never determined that the input was
        # invalid. Asking the model to change an action could change its scope.
        raise FunctionValidationInfrastructureError(
            "Could not validate the configured native Function Tool schema. "
            "Check the tool definition and system load before retrying."
        ) from None
    if active is None:
        raise NativeActionInputError(
            "Native Function Tool input does not match its configured schema. "
            "Provide every required input with an allowed value."
        )
    if not queries:
        return arguments
    wrapper = {
        key: value for key, value in arguments.items() if key not in active.get((), ())
    }
    if isinstance(actions, list):
        wrapper["list"] = [
            {
                key: value
                for key, value in action.items()
                if key not in active.get(("list", index), ())
            }
            if isinstance(action, Mapping)
            else action
            for index, action in enumerate(actions)
        ]
    return wrapper


@dataclass(frozen=True, slots=True)
class NativeAction:
    """Normalized input plus the HA entities this action may affect."""

    domain: str
    service: str
    service_data: dict[str, Any]
    scope: TargetScope
    effect_identity: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "service": self.service,
            "service_data": deepcopy(self.service_data),
            "scope": [list(target) for target in self.scope],
            "effect_identity": self.effect_identity,
        }


@dataclass(frozen=True, slots=True)
class NativeActionPlan:
    """The portable part of a plan. HA-owned schema results are runtime values."""

    implementation: str
    due_at: str | None
    actions: tuple[NativeAction, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": _VERSION,
            "implementation": self.implementation,
            "due_at": self.due_at,
            "actions": [action.as_dict() for action in self.actions],
        }

    @classmethod
    def from_storage(cls, raw: Any, due_at: str) -> NativeActionPlan:
        """Reject noncanonical or future records rather than treating them as legacy."""
        if (
            not isinstance(raw, dict)
            or raw.keys() != {"version", "implementation", "due_at", "actions"}
            or type(raw["version"]) is not int
            or raw["version"] != _VERSION
            or raw["implementation"] not in (_MULTI, _SINGLE)
            or raw["due_at"] != due_at
        ):
            raise ValueError("Invalid Scheduled Action native plan")
        actions = []
        try:
            records = _validate_execute_service_request({"list": raw["actions"]})
            if raw["implementation"] == _SINGLE and len(records) != 1:
                raise ValueError("Invalid Scheduled Action single-service plan")
            for record in records:
                if not isinstance(record, dict) or record.keys() != _FIELDS | {
                    "scope",
                    "effect_identity",
                }:
                    raise ValueError("Invalid Scheduled Action native record")
                arguments = {key: record[key] for key in _FIELDS}
                normalized = _normalize_action(arguments)
                if normalized != arguments:
                    raise ValueError("Scheduled Action native record is not normalized")
                scope = record["scope"]
                if (
                    not isinstance(scope, list)
                    or not scope
                    or any(
                        not isinstance(target, list)
                        or len(target) != 2
                        or not isinstance(target[0], str)
                        or not valid_entity_id(target[0])
                        or (target[1] is not None and not isinstance(target[1], str))
                        for target in scope
                    )
                ):
                    raise ValueError("Invalid Scheduled Action target scope")
                ids = [target[0] for target in scope]
                if ids != sorted(set(ids)):
                    raise ValueError("Scheduled Action target scope is not normalized")
                identity = record["effect_identity"]
                if identity is not None and (
                    not isinstance(identity, str)
                    or len(identity) != 64
                    or any(char not in "0123456789abcdef" for char in identity)
                ):
                    raise ValueError("Invalid Scheduled Action effect identity")
                actions.append(
                    NativeAction(
                        **normalized,
                        scope=tuple(map(tuple, scope)),
                        effect_identity=identity,
                    )
                )
        except HomeAssistantError as err:
            raise ValueError("Invalid Scheduled Action native record") from err
        return cls(raw["implementation"], due_at, tuple(actions))


@dataclass(frozen=True, slots=True)
class PreparedNativeAction:
    action: NativeAction
    service_data: PreparedServiceData
    # Live registration identities belong to this preparation only. A restored
    # scheduled plan must acquire fresh registrations and permissions.
    delegates: PowerDelegates
    require_due: Callable[[], None] | None = None
    fixed_targets: bool = False
    lookup: LookupGrant | None = None


@dataclass(frozen=True, slots=True)
class PreparedNativePlan:
    plan: NativeActionPlan
    actions: tuple[PreparedNativeAction, ...]
    effects: tuple[NativeTimingEffect, ...] | None
    user_id: str | None


@dataclass(frozen=True, slots=True)
class NativePreparationRefusal:
    """Keep an immediate refusal bound to its call without submitting a service."""

    implementation: str
    error: HomeAssistantError


type NativePreparation = PreparedNativePlan | NativePreparationRefusal


def _scope(hass: HomeAssistant, entity_ids: set[str]) -> TargetScope:
    registry = er.async_get(hass)
    return tuple(
        (entity_id, entry.id if (entry := registry.async_get(entity_id)) else None)
        for entity_id in sorted(entity_ids)
    )


def _require_fixed_targets(
    hass: HomeAssistant, scope: TargetScope, service_data: Mapping[str, Any]
) -> None:
    # HA can expand a legacy group selector before returning participants.
    # Check explicitly named selectors as well as the resolved entity services.
    selected = {entity_id for entity_id, _ in scope}
    selected.update(
        entity_id
        for entity_id in (prepare_service_target(service_data.get("entity_id")) or ())
        if isinstance(entity_id, str)
    )
    if any(entity_may_forward_to_members(hass, entity_id) for entity_id in selected):
        raise HomeAssistantError(
            "Fixed native actions cannot target groups with dynamic membership; "
            "select the individual entities"
        )


def _effect_identity(domain: str, service: str, data: dict[str, Any]) -> str | None:
    from .tool_replay_guard import UnidentifiableEffect, effect_signature

    try:
        return effect_signature("scheduled_native_service", (domain, service, data))
    except UnidentifiableEffect:
        # HA may hydrate opaque schema-owned objects. Their runtime receipts
        # already use the conservative replay boundary.
        return None


def require_current_action(hass: HomeAssistant, prepared: PreparedNativeAction) -> None:
    """Fence target and registration changes after preflight or authorization."""
    action = prepared.action
    if prepared.require_due is not None:
        prepared.require_due()
    if (
        hass.services.async_services_for_domain(action.domain).get(action.service)
        is not prepared.service_data.handler
        or not same_power_delegates(hass, action.service, prepared.delegates)
        or _scope(
            hass,
            resolve_action_entity_ids(
                hass, action.domain, action.service, prepared.service_data.processed
            ),
        )
        != action.scope
    ):
        raise HomeAssistantError(
            "Home Assistant service or targets changed after preparation"
        )
    if prepared.lookup is not None:
        if action.scope or prepared.fixed_targets:
            raise HomeAssistantError("Invalid lookup target scope")
        prepared.lookup.check(hass, prepared.service_data.processed)
    if prepared.fixed_targets:
        _require_fixed_targets(hass, action.scope, prepared.service_data.processed)
    require_available = action_requires_available_entities(
        action.domain, action.service
    )
    for entity_id, _ in action.scope:
        state = hass.states.get(entity_id)
        if state is None or (require_available and state.state == STATE_UNAVAILABLE):
            raise HomeAssistantError("A Home Assistant target is no longer available")


async def async_authorize_prepared_action(
    hass: HomeAssistant,
    prepared: PreparedNativeAction,
    context: Context | None,
    exposed_entities: list[dict[str, Any]],
    *,
    admission_checks: list[ActionTargetCheck] | None = None,
) -> None:
    from .functions.native import NativeFunction

    action = prepared.action
    require_current_action(hass, prepared)
    if prepared.lookup is None:
        NativeFunction().validate_service_targets(
            hass,
            prepared.service_data.processed,
            exposed_entities,
            domain=action.domain,
            service=action.service,
        )
    await async_authorize_ha_action(
        hass,
        action.domain,
        action.service,
        data=prepared.service_data.processed,
        context=context,
        admission_checks=admission_checks,
    )
    require_current_action(hass, prepared)


async def async_prepare_native_plan(
    hass: HomeAssistant,
    implementation: str,
    arguments: Mapping[str, Any],
    context: Context | None,
    exposed_entities: list[dict[str, Any]],
    *,
    due_at: datetime | None = None,
    saved: NativeActionPlan | None = None,
    require_due: Callable[[], None] | None = None,
    fixed_targets: bool = False,
    authored_spec: Mapping[str, Any] | None = None,
    authored_arguments: Mapping[str, Any] | None = None,
    lookup_policy: Callable[[], Any] | None = None,
) -> PreparedNativePlan:
    """Prepare every member before admission or dispatch. A saved plan fixes scope."""
    from .functions.native import NativeFunction

    if authored_spec is not None and isinstance(
        parameters := authored_spec.get("parameters"), Mapping
    ):
        arguments = await _async_without_authored_inputs(
            hass, implementation, arguments, parameters, authored_arguments or arguments
        )
    fixed_targets = fixed_targets or due_at is not None or saved is not None
    records: list[dict[str, Any]]
    if saved is not None:
        if saved.implementation != implementation:
            raise HomeAssistantError("Scheduled Action native implementation changed")
        records = [
            {
                "domain": action.domain,
                "service": action.service,
                "service_data": action.service_data,
            }
            for action in saved.actions
        ]
    elif implementation == _SINGLE:
        records = [_normalize_action(arguments)]
    else:
        if arguments.keys() - {"list"}:
            raise NativeActionInputError(
                "Use list for the native action batch and timing for scheduling"
            )
        records = [
            _normalize_action(action)
            for action in _validate_execute_service_request(arguments)
        ]

    native = NativeFunction()
    prepared: list[PreparedNativeAction] = []
    effects: list[NativeTimingEffect] | None = []
    with bind_active_ha_context(context):
        for record in records:
            domain, service, data = (
                record["domain"],
                record["service"],
                record["service_data"],
            )
            lookup = None
            if (domain, service) in LOOKUPS:
                if fixed_targets or len(records) != 1:
                    raise HomeAssistantError(
                        "Targetless lookups must run alone and immediately"
                    )
                lookup = await async_lookup_grant(
                    hass,
                    context,
                    record,
                    authored_spec,
                    batch=implementation == _MULTI,
                    policy=lookup_policy,
                )
            else:
                native.validate_service_targets(
                    hass, data, exposed_entities, domain=domain, service=service
                )
            service_data = prepare_native_service_data(hass, domain, service, data)
            scope = _scope(
                hass,
                resolve_action_entity_ids(
                    hass, domain, service, service_data.processed
                ),
            )
            action = NativeAction(
                domain,
                service,
                data,
                scope,
                _effect_identity(domain, service, service_data.processed),
            )
            if saved is not None and action != saved.actions[len(prepared)]:
                raise HomeAssistantError(
                    "Scheduled Action effect or target scope changed"
                )
            item = PreparedNativeAction(
                action,
                service_data,
                power_delegates(
                    hass, domain, service, (entity_id for entity_id, _ in scope)
                ),
                require_due,
                fixed_targets,
                lookup,
            )
            await async_authorize_prepared_action(hass, item, context, exposed_entities)
            prepared.append(item)
            if effects is not None:
                action_effects = native_service_timing_effects(
                    hass, domain, service, data, prepared_data=service_data
                )
                if action_effects is None:
                    effects = None
                else:
                    effects.extend(action_effects)
    for item in prepared:
        require_current_action(hass, item)
    plan = saved or NativeActionPlan(
        implementation,
        due_at.isoformat() if due_at is not None else None,
        tuple(item.action for item in prepared),
    )
    return PreparedNativePlan(
        plan,
        tuple(prepared),
        None if effects is None else tuple(effects),
        context.user_id if context is not None else None,
    )


_DISPATCH_PLAN: ContextVar[tuple[dict[str, Any], NativePreparation] | None] = (
    ContextVar("eoai_stock_native_dispatch_plan", default=None)
)


@contextmanager
def native_dispatch_plan(
    arguments: dict[str, Any], plan: NativePreparation | None
) -> Iterator[None]:
    token = _DISPATCH_PLAN.set((arguments, plan) if plan is not None else None)
    try:
        yield
    finally:
        _DISPATCH_PLAN.reset(token)


def prepared_dispatch_plan(arguments: dict[str, Any]) -> NativePreparation | None:
    binding = _DISPATCH_PLAN.get()
    return binding[1] if binding is not None and binding[0] is arguments else None
