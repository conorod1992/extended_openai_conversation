"""Backend admission for directly created, immediate Request Rules."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal, TypedDict

from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import configured_function_tools_from_data
from .agent_maintenance import get_agent_maintenance_gate
from .const import DOMAIN
from .function_tool_policy import is_shortcut_creation_tool, runtime_function_tool_name
from .guest_mode import (
    GuestCapabilityPolicy,
    GuestModeDenied,
    async_get_guest_mode,
    resolve_guest_policy,
)
from .ha_permissions import cached_ha_user
from .ha_tool_result_compat import (
    is_tool_result_content,
    tool_result_data,
    tool_result_has_execution_error,
)
from .mutation_outcomes import mutation_failure
from .native_action_plan import require_current_action, stock_native_implementation
from .request_rules import (
    MAX_RULE_NAME_LENGTH,
    REQUEST_RULES_UNAVAILABLE,
    async_get_request_rules,
)
from .shortcut_actions import (
    MAX_SHORTCUT_ACTIONS,
    SHORTCUT_ACTIONS,
    async_prepare_shortcut,
    require_shortcut_exposure,
    shortcut_records,
)
from .shortcut_policy import (
    creation_mode,
    shortcut_guest_allows,
    shortcut_policy_allows,
)

SHORTCUT_TOOL_TYPE = "simple_request_rule"
SHORTCUT_TOOL_NAME = runtime_function_tool_name(SHORTCUT_TOOL_TYPE, "create")


RULE_SUGGESTION = (
    "Only if this looks like a genuinely useful recurring routine, briefly suggest "
    "one memorable phrase for a Request Rule. Skip one-offs, duplicates and declined "
    "ideas. Invite an explicit save request in a later turn. Never save now."
)
SUGGESTION_INTERVAL = 24 * 60 * 60


def suggestion_candidate(
    tools: Sequence[Mapping[str, Any]],
    calls: Sequence[Any],
    content: Sequence[Any],
    can_suggest: Callable[[list[dict[str, Any]]], bool],
) -> bool:
    """Consider only supported, successful, immediate actions from this round."""
    if not 1 <= len(calls) <= MAX_SHORTCUT_ACTIONS or not any(
        map(is_shortcut_creation_tool, tools)
    ):
        return False
    native = {
        tool["spec"]["name"]: implementation
        for tool in tools
        if (implementation := stock_native_implementation(tool)) is not None
    }
    # Match the actual exchange, never a successful older call in history.
    results = content[-len(calls) :]
    if len(results) != len(calls):
        return False
    actions: list[dict[str, Any]] = []
    for call, result in zip(calls, results, strict=True):
        implementation = native.get(call.tool_name)
        args = call.tool_args
        if (
            not implementation
            or not isinstance(args, Mapping)
            or not is_tool_result_content(result)
            or result.tool_call_id != call.id
            or getattr(result, "tool_name", None) != call.tool_name
            or tool_result_has_execution_error(result)
        ):
            return False
        payload = tool_result_data(result)
        returned = payload.get("result") if isinstance(payload, dict) else None
        if "timing" in args and args["timing"] != {"mode": "now"}:
            return False
        if implementation == "execute_service":
            if args.keys() - {"list", "timing"}:
                return False
            rows = args.get("list")
        else:
            rows = [{key: value for key, value in args.items() if key != "timing"}]
            returned = [returned]
        if (
            not isinstance(rows, list)
            or not 1 <= len(rows) <= MAX_SHORTCUT_ACTIONS - len(actions)
            or not isinstance(returned, list)
            or len(returned) != len(rows)
        ):
            return False
        for row, receipt in zip(rows, returned, strict=True):
            if (
                not isinstance(receipt, Mapping)
                or receipt.get("success") is not True
                or not isinstance(row, Mapping)
                or row.keys() != {"domain", "service", "service_data"}
                or not isinstance(data := row["service_data"], Mapping)
            ):
                return False
            actions.append(
                {
                    "action": f"{row['domain']}.{row['service']}",
                    "target": {"entity_id": data.get("entity_id")},
                    "data": {
                        key: value for key, value in data.items() if key != "entity_id"
                    },
                }
            )
    try:
        records = shortcut_records(actions, stored=True)
    except ValueError:
        return False
    # A basic one-device toggle hardly benefits from another name.
    targets = {record["service_data"]["entity_id"] for record in records}
    return (
        len(targets) == len(actions)
        and (len(actions) > 1 or bool(actions[0]["data"]))
        and can_suggest(records)
    )


def _shortcut_name_taken(catalogue: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        tool.get("spec", {}).get("name") == SHORTCUT_TOOL_NAME for tool in catalogue
    )


def shortcut_unavailable_reason(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    context: Context | None,
    *,
    guest_available: bool,
    policy: GuestCapabilityPolicy,
    configured_tools: Sequence[Mapping[str, Any]],
    catalogue: Sequence[Mapping[str, Any]],
) -> str | None:
    """Use one eligibility decision for a request and its management preview."""
    if creation_mode(options) == "disabled":
        return "Request Rule creation is disabled."
    if _shortcut_name_taken(catalogue):
        return (
            f"A configured function already uses {SHORTCUT_TOOL_NAME}. "
            "Rename it in Functions to enable Request Rule creation."
        )
    user = (
        cached_ha_user(hass, context.user_id) if context and context.user_id else None
    )
    if not shortcut_policy_allows(options, context, user):
        return "This caller cannot create Request Rules for this assistant."
    if not guest_available or not shortcut_guest_allows(
        options, policy, configured_tools
    ):
        return "The current Guest Mode policy does not allow Request Rule creation."
    return None


def shortcut_creation_tool() -> dict[str, Any]:
    """Offer the narrow, integration-owned creation contract."""
    return {
        "spec": {
            "name": SHORTCUT_TOOL_NAME,
            "description": (
                "Save a Request Rule only when the user explicitly asks to create one, "
                "such as 'when I say movie night'. Only suggest rules when instructed. "
                "A suggestion is not consent. Ask for clarification if the exact "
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
                        "maxItems": MAX_SHORTCUT_ACTIONS,
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["action", "entity_id"],
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": sorted(SHORTCUT_ACTIONS),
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
    """Save an enabled literal Request Rule under the assistant's creation policy.

    Pass the actual HA request context and the selected conversation agent.
    Pass one to five actions with an "action" service name, one Assist-exposed
    "entity_id", and optional "data". Lights and media players support turn_on
    and turn_off. Only light.turn_on accepts an integer brightness_pct from
    1 to 100 in data. The rule runs locally on later invocation.

    Only a confirmed save returns a rule ID. After an unknown outcome, check
    the current rules before attempting creation again.
    """
    if not isinstance(context, Context):
        raise HomeAssistantError(
            "Request Rule creation requires a Home Assistant request"
        )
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
                "This assistant does not allow this caller to create Request Rules"
            )
        guest_mode = await async_get_guest_mode(hass, entry_id, subentry_id)
        configured_tools = configured_function_tools_from_data(source)
        if _shortcut_name_taken(configured_tools):
            raise HomeAssistantError(
                f"A configured function already uses {SHORTCUT_TOOL_NAME}"
            )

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
                    "Home Assistant permissions do not allow this Request Rule"
                )

        if not isinstance(phrase, str) or not (phrase := phrase.strip()):
            raise HomeAssistantError("A literal trigger phrase is required")
        try:
            records = shortcut_records(actions)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        entity_ids = {record["service_data"]["entity_id"] for record in records}
        check_access(entity_ids)

        prepared = await async_prepare_shortcut(hass, context, records)
        script_actions = []
        descriptions = []
        for item, record in zip(prepared.actions, records, strict=True):
            entity_id = record["service_data"]["entity_id"]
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
            require_shortcut_exposure(hass, entity_ids)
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
                shortcut=True,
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
