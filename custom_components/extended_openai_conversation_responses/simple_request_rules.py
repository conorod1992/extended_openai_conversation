"""Backend admission for directly created, immediate Request Rules."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, TypedDict

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import Context, HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError

from .agent_config import configured_function_tools_from_data
from .agent_maintenance import get_agent_maintenance_gate
from .const import DOMAIN
from .function_tool_policy import runtime_function_tool_name
from .guest_mode import (
    GuestCapabilityPolicy,
    GuestModeDenied,
    async_get_guest_mode,
    resolve_guest_policy,
)
from .ha_permissions import cached_ha_user
from .mutation_outcomes import mutation_failure
from .native_action_plan import async_prepare_native_plan, require_current_action
from .request_rules import (
    MAX_RULE_NAME_LENGTH,
    REQUEST_RULES_UNAVAILABLE,
    async_get_request_rules,
)
from .shortcut_policy import shortcut_guest_allows, shortcut_policy_allows

_SUPPORTED_ACTIONS = {
    "light.turn_on",
    "light.turn_off",
    "media_player.turn_on",
    "media_player.turn_off",
}
_MAX_ACTIONS = 5
SHORTCUT_TOOL_TYPE = "simple_request_rule"
SHORTCUT_TOOL_NAME = runtime_function_tool_name(SHORTCUT_TOOL_TYPE, "create")


def shortcut_creation_tool() -> dict[str, Any]:
    """Offer the narrow, integration-owned creation contract."""
    return {
        "spec": {
            "name": SHORTCUT_TOOL_NAME,
            "description": (
                "Save a shortcut only when the user explicitly asks to create one, "
                "such as 'when I say movie night'. Ask for clarification if the exact "
                "phrase or target is ambiguous. Use the actual entity IDs. Do not "
                "execute any actions in the creation turn. Preserve the requested phrase "
                "and report any conflict. Call this tool at most once per turn. "
                "For saved, confirm the description. For not_saved, say it was not "
                "saved. For outcome_unknown, tell the user to check Request Rules "
                "before trying again. Never retry an unknown save."
            ),
            "parameters": {
                "type": "object",
                "additionalProperties": False,
                "required": ["phrase", "actions"],
                "properties": {
                    "phrase": {"type": "string", "minLength": 1, "maxLength": 200},
                    "actions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": _MAX_ACTIONS,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["action", "entity_id"],
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": sorted(_SUPPORTED_ACTIONS),
                                },
                                "entity_id": {"type": "string"},
                                "data": {
                                    "type": "object",
                                    "description": "Optional. Only light.turn_on accepts brightness_pct.",
                                    "additionalProperties": False,
                                    "properties": {
                                        "brightness_pct": {
                                            "type": "integer",
                                            "minimum": 1,
                                            "maximum": 100,
                                        }
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
        "function": {"type": SHORTCUT_TOOL_TYPE, "operation": "create"},
    }


class CreatedRequestRule(TypedDict):
    """Receipt for a committed rule."""

    status: Literal["saved"]
    rule_id: str
    description: str


class UnconfirmedRequestRule(TypedDict):
    """A save that failed or could not be verified."""

    status: Literal["not_saved", "outcome_unknown"]
    description: str


def _native_records(actions: Any) -> list[dict[str, Any]]:
    if not isinstance(actions, list) or not 1 <= len(actions) <= _MAX_ACTIONS:
        raise HomeAssistantError(f"Provide 1 to {_MAX_ACTIONS} immediate actions")
    records = []
    for action in actions:
        if not isinstance(action, Mapping) or action.keys() - {
            "action",
            "entity_id",
            "data",
        }:
            raise HomeAssistantError(
                "Each action accepts only action, entity_id and data"
            )
        name, entity_id = action.get("action"), action.get("entity_id")
        if not isinstance(name, str) or name not in _SUPPORTED_ACTIONS:
            raise HomeAssistantError("Unsupported simple Request Rule action")
        domain, service = name.split(".")
        if (
            not isinstance(entity_id, str)
            or not valid_entity_id(entity_id)
            or entity_id.partition(".")[0] != domain
        ):
            raise HomeAssistantError(
                "Each action requires one concrete entity ID in its domain"
            )
        data = action.get("data", {})
        allowed = {"brightness_pct"} if name == "light.turn_on" else set()
        if not isinstance(data, Mapping) or data.keys() - allowed:
            raise HomeAssistantError(f"Unsupported arguments for {name}")
        if "brightness_pct" in data:
            brightness = data["brightness_pct"]
            if type(brightness) is not int or not 1 <= brightness <= 100:
                raise HomeAssistantError(
                    "brightness_pct must be an integer from 1 to 100"
                )
        records.append(
            {
                "domain": domain,
                "service": service,
                "service_data": {**data, "entity_id": entity_id},
            }
        )
    return records


async def async_create_simple_request_rule(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    *,
    context: Context | None,
    phrase: str,
    actions: list[dict[str, Any]],
    live_guest_policy: Callable[[], GuestCapabilityPolicy] | None = None,
) -> CreatedRequestRule | UnconfirmedRequestRule:
    """Save an enabled literal shortcut under the assistant's creation policy.

    Pass the actual HA request context and the selected conversation agent.
    Pass one to five actions with an "action" service name, one Assist-exposed
    "entity_id", and optional "data". Lights and media players support turn_on
    and turn_off. Only light.turn_on accepts an integer brightness_pct from
    1 to 100 in data. The rule runs locally on later invocation.

    Only a confirmed save returns a rule ID. After an unknown outcome, check
    the current rules before attempting creation again.
    """
    if not isinstance(context, Context):
        raise HomeAssistantError("Shortcut creation requires a Home Assistant request")
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared():
        entry = hass.config_entries.async_get_entry(entry_id)
        subentry = (
            entry.subentries.get(subentry_id)
            if entry and entry.domain == DOMAIN
            else None
        )
        if (
            entry is None
            or subentry is None
            or subentry.subentry_type != "conversation"
        ):
            raise HomeAssistantError("Select an EOAI conversation agent")
        source = subentry.data
        user = (
            await hass.auth.async_get_user(context.user_id) if context.user_id else None
        )
        if not shortcut_policy_allows(source, context, user):
            raise HomeAssistantError(
                "This assistant does not allow this caller to create shortcuts"
            )
        guest_mode = await async_get_guest_mode(hass, entry_id, subentry_id)
        configured_tools = configured_function_tools_from_data(source)

        def check_access(entity_ids: set[str]) -> None:
            if not guest_mode.authoritative_available:
                raise GuestModeDenied("Guest Mode access could not be established")
            policy = resolve_guest_policy(hass, source, guest_mode, configured_tools)
            if live_guest_policy is not None:
                policy = policy.restricted_by(live_guest_policy())
            if not shortcut_guest_allows(source, policy, configured_tools) or any(
                not policy.allows_entity_control(entity_id) for entity_id in entity_ids
            ):
                raise GuestModeDenied(
                    "Request Rule creation is unavailable in Guest Mode"
                )
            current_user = (
                cached_ha_user(hass, context.user_id) if context.user_id else None
            )
            if not shortcut_policy_allows(source, context, current_user) or (
                current_user is not None
                and any(
                    not current_user.permissions.check_entity(entity_id, POLICY_CONTROL)
                    for entity_id in entity_ids
                )
            ):
                raise HomeAssistantError(
                    "Home Assistant permissions do not allow this shortcut"
                )

        if not isinstance(phrase, str) or not (phrase := phrase.strip()):
            raise HomeAssistantError("A literal trigger phrase is required")
        records = _native_records(actions)
        entity_ids = {record["service_data"]["entity_id"] for record in records}
        check_access(entity_ids)

        def check_exposure() -> None:
            if any(
                not async_should_expose(hass, conversation.DOMAIN, entity_id)
                for entity_id in entity_ids
            ):
                raise HomeAssistantError("Each target must be exposed to Assist")

        check_exposure()
        prepared = await async_prepare_native_plan(
            hass,
            "execute_service",
            {"list": records},
            context,
            [{"entity_id": entity_id} for entity_id in entity_ids],
            fixed_targets=True,
        )
        script_actions = []
        descriptions = []
        for item, record in zip(prepared.actions, records, strict=True):
            entity_id = record["service_data"]["entity_id"]
            if {target for target, _ in item.action.scope} != {entity_id}:
                raise HomeAssistantError(
                    "Each action must resolve to its one concrete target"
                )
            data = {
                key: value
                for key, value in record["service_data"].items()
                if key != "entity_id"
            }
            script_actions.append(
                {
                    "action": f"{item.action.domain}.{item.action.service}",
                    "target": {"entity_id": entity_id},
                    "data": data,
                }
            )
            description = f"{item.action.service.replace('_', ' ')} {entity_id}"
            if "brightness_pct" in data:
                description += f" at {data['brightness_pct']}% brightness"
            descriptions.append(description)
        rules = await async_get_request_rules(hass, entry_id, subentry_id)

        def check_configuration() -> None:
            if (
                hass.config_entries.async_get_entry(entry_id) is not entry
                or entry.subentries.get(subentry_id) is not subentry
                or subentry.data is not source
            ):
                raise HomeAssistantError(
                    "Assistant configuration changed; please retry"
                )
            check_access(entity_ids)
            if not rules.routing_available:
                raise HomeAssistantError(REQUEST_RULES_UNAVAILABLE)
            check_exposure()
            for item in prepared.actions:
                require_current_action(hass, item)

        try:
            rule = await rules.async_create(
                {
                    "name": phrase[:MAX_RULE_NAME_LENGTH],
                    "phrases": [phrase],
                    "match_type": "equals",
                    "matching_behavior": "custom",
                    "matching": {"word_forms": False, "wording_alternatives": False},
                    "action_type": "local_action",
                    "action": {"actions": script_actions},
                },
                check_configuration=check_configuration,
                unclaimed_phrase=phrase,
                report_save_outcome=True,
            )
        except Exception as err:
            failure = mutation_failure(err)
            if failure is not None and failure.outcome == "rejected":
                return {
                    "status": "not_saved",
                    "description": "Request Rule was not saved.",
                }
            if failure is not None and failure.outcome == "uncertain":
                return {
                    "status": "outcome_unknown",
                    "description": "Could not confirm the save. Check Request Rules before retrying.",
                }
            raise
    return {
        "status": "saved",
        "rule_id": rule["id"],
        "description": f"{phrase!r} will {', then '.join(descriptions)}.",
    }
