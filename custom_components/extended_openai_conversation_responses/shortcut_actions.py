"""Fixed, immediate actions shared by shortcut creation and local invocation."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
from typing import Any

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import Context, HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError

from . import ha_actions
from .guest_mode import (
    GUEST_MODE_UNAVAILABLE,
    GuestCapabilityPolicy,
    GuestModeDenied,
    guest_arguments_allowed_runtime,
)
from .ha_permissions import cached_ha_user, verified_active
from .native_action_plan import (
    PreparedNativePlan,
    async_authorize_prepared_action,
    async_prepare_native_plan,
    require_current_action,
)
from .operational_errors import log_handled_failure

_LOGGER = logging.getLogger(__name__)

SHORTCUT_VERSION_FIELD = "shortcut_version"
SHORTCUT_VERSION = 1
SHORTCUT_ACTIONS = {
    "light.turn_on",
    "light.turn_off",
    "media_player.turn_on",
    "media_player.turn_off",
}
MAX_SHORTCUT_ACTIONS = 5


def shortcut_records(actions: Any, *, stored: bool = False) -> list[dict[str, Any]]:
    """Normalize the model input or the stored HA editor form to the same plan."""
    if not isinstance(actions, list) or not 1 <= len(actions) <= MAX_SHORTCUT_ACTIONS:
        raise ValueError(f"Provide 1 to {MAX_SHORTCUT_ACTIONS} immediate actions")
    records = []
    for action in actions:
        if stored:
            if (
                not isinstance(action, Mapping)
                or action.keys() - {"action", "target", "data"}
                or not isinstance(target := action.get("target"), Mapping)
                or target.keys() != {"entity_id"}
            ):
                raise ValueError(
                    "Conversational Request Rules require a single fixed entity per action"
                )
            entity = target["entity_id"]
            # HA's target picker can round-trip a singleton as a list.
            if isinstance(entity, list) and len(entity) == 1:
                entity = entity[0]
            action = {
                "action": action.get("action"),
                "entity_id": entity,
                "data": action.get("data", {}),
            }
        if not isinstance(action, Mapping) or action.keys() - {
            "action",
            "entity_id",
            "data",
        }:
            raise ValueError("Each action accepts only action, entity_id and data")
        name, entity_id = action.get("action"), action.get("entity_id")
        if not isinstance(name, str) or name not in SHORTCUT_ACTIONS:
            raise ValueError("Unsupported simple Request Rule action")
        domain, service = name.split(".")
        if (
            not isinstance(entity_id, str)
            or not valid_entity_id(entity_id)
            or entity_id.partition(".")[0] != domain
        ):
            raise ValueError(
                "Each action requires one concrete entity ID in its domain"
            )
        data = action.get("data", {})
        allowed = {"brightness_pct"} if name == "light.turn_on" else set()
        if not isinstance(data, Mapping) or data.keys() - allowed:
            raise ValueError(f"Unsupported arguments for {name}")
        if "brightness_pct" in data:
            brightness = data["brightness_pct"]
            if type(brightness) is not int or not 1 <= brightness <= 100:
                raise ValueError("brightness_pct must be an integer from 1 to 100")
        records.append(
            {
                "domain": domain,
                "service": service,
                "service_data": {**data, "entity_id": entity_id},
            }
        )
    return records


def require_shortcut_exposure(hass: HomeAssistant, targets: set[str]) -> None:
    if any(
        not async_should_expose(hass, conversation.DOMAIN, entity_id)
        for entity_id in targets
    ):
        raise HomeAssistantError("Each target must be exposed to Assist")


class UnsupportedBrightness(HomeAssistantError):
    """A fixed target explicitly reports on/off-only operation."""


def require_shortcut_capabilities(
    hass: HomeAssistant, records: list[dict[str, Any]]
) -> None:
    """Reject explicit capability mismatches, leaving unknown modes to HA."""
    for record in records:
        data = record["service_data"]
        if "brightness_pct" not in data:
            continue
        state = hass.states.get(data["entity_id"])
        modes = state.attributes.get("supported_color_modes") if state else None
        if (
            isinstance(modes, (list, tuple, set, frozenset))
            and modes
            and all(mode == "onoff" for mode in modes)
        ):
            raise UnsupportedBrightness(
                "A selected light only supports on/off. Remove the brightness setting."
            )


async def async_prepare_shortcut(
    hass: HomeAssistant, context: Context, records: list[dict[str, Any]]
) -> PreparedNativePlan:
    """Preflight every action and reject indirect or expanded targets."""
    targets = {record["service_data"]["entity_id"] for record in records}
    require_shortcut_exposure(hass, targets)
    plan = await async_prepare_native_plan(
        hass,
        "execute_service",
        {"list": records},
        context,
        [{"entity_id": entity_id} for entity_id in targets],
        fixed_targets=True,
    )
    for item, record in zip(plan.actions, records, strict=True):
        if {target for target, _ in item.action.scope} != {
            record["service_data"]["entity_id"]
        }:
            raise HomeAssistantError(
                "Each action must resolve to its one concrete target"
            )
    require_shortcut_exposure(hass, targets)
    require_shortcut_capabilities(hass, records)
    return plan


async def async_run_shortcut(
    hass: HomeAssistant,
    actions: list[dict[str, Any]],
    context: Context | None,
    policy: GuestCapabilityPolicy,
    failure_response: str,
    live_guest_policy: Callable[[], GuestCapabilityPolicy] | None,
    commit_execution_snapshot: Callable[[], None] | None,
) -> str | None:
    """Run once as the invoker. Stop on a denial or missing acknowledgement."""
    completed = 0
    dispatching = False
    try:
        if context is None:
            raise HomeAssistantError(
                "Request Rule invocation requires a request context"
            )
        records = shortcut_records(actions, stored=True)
        targets = {record["service_data"]["entity_id"] for record in records}
        plan = await async_prepare_shortcut(hass, context, records)

        def check_access(ids: set[str]) -> None:
            nonlocal policy
            if live_guest_policy is not None:
                policy = policy.restricted_by(live_guest_policy())
            if policy.guest_active:
                # Match Guest script admission even when it first activates
                # during preparation. A custom dispatcher can be opaque.
                pending = actions if not completed else [actions[completed]]
                if not all(
                    guest_arguments_allowed_runtime(
                        hass, step, policy, control=True, require_entity_selector=True
                    )
                    for step in pending
                ):
                    raise GuestModeDenied()
            require_shortcut_exposure(hass, ids)
            if context.user_id:
                user = cached_ha_user(hass, context.user_id)
                if (
                    user is None
                    or not verified_active(user)
                    or any(
                        not user.permissions.check_entity(entity_id, POLICY_CONTROL)
                        for entity_id in ids
                    )
                ):
                    raise HomeAssistantError("Request Rule permission changed")

        def before_dispatch(_hass: HomeAssistant, ids: set[str]) -> None:
            nonlocal dispatching
            # This callback runs after HA's last asynchronous preparation.
            # Freeze the matched revision only when the first effect can start.
            if completed == 0:
                for step in plan.actions:
                    require_current_action(hass, step)
                check_access(targets)
                require_shortcut_capabilities(hass, records)
                if commit_execution_snapshot is not None:
                    commit_execution_snapshot()
            else:
                check_access(ids)
                require_shortcut_capabilities(hass, [records[completed]])
            dispatching = True

        check_access(targets)
        exposed = [{"entity_id": entity_id} for entity_id in targets]
        for item in plan.actions:
            await async_authorize_prepared_action(hass, item, context, exposed)
            with ha_actions.action_target_revalidation(before_dispatch):
                await ha_actions.async_dispatch_ha_service(
                    hass,
                    item.action.domain,
                    item.action.service,
                    {
                        "service_data": item.service_data.processed,
                        "blocking": True,
                        "context": context,
                    },
                    native_action=item,
                )
            completed += 1
            dispatching = False
    except Exception as err:
        log_handled_failure(_LOGGER, "Request Rule stopped", err)
        prefix = (
            f"Completed {completed} of {len(actions)} actions. " if completed else ""
        )
        if dispatching:
            return f"{prefix}I couldn't confirm action {completed + 1}. Check the devices before trying again."
        if isinstance(err, UnsupportedBrightness):
            return prefix + str(err)
        if isinstance(err, GuestModeDenied):
            return prefix + GUEST_MODE_UNAVAILABLE
        return (
            prefix or f"{failure_response} "
        ) + "Request Rule stopped. Check the targets, Assist exposure and permissions."
    return None
