"""Side-effect-free configuration guidance for the management UI."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import AgentConfigError, normalized_function_call_budget
from .camera_inspection import CAMERA_MODELS, camera_connection_supported
from .const import (
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_READ_ONLY,
    CONF_SKILLS,
    CONF_WEB_SEARCH,
    DEFAULT_API_MODE,
)
from .exposed_attributes import exposed_attribute_catalog
from .helpers import api_provider_from_data, is_native_openai_connection
from .request import build_provider_request_snapshot, conversation_tools_required
from .skill_availability import SkillLoaderStatus, skill_loader_configuration_status

_CONFIGURATION_ACTIONS = {"get", "validate", "update", "save"}
_FUNCTION_REPAIR_CONFIGURATION_ACTIONS = {
    "configuration_get": "get",
    "configuration_validate": "validate",
    "configuration_save": "save",
}


def configuration_skill_loader_status(
    options: Mapping[str, Any],
    *,
    decoded_functions: bool = False,
    saved_function_options: Mapping[str, Any] | None = None,
) -> SkillLoaderStatus:
    """Check the configured loader and any saved Skill names."""
    from .agent_config import validate_function_groups, validate_function_tools
    from .function_configuration_repair import function_tools_issue
    from .function_groups import safe_function_groups

    try:
        # Decoded responses use an explicit list, including an empty list.
        if decoded_functions:
            tools = validate_function_tools(options.get(CONF_FUNCTION_TOOLS))
            groups = (
                safe_function_groups(saved_function_options, tools)
                if saved_function_options is not None
                else validate_function_groups(
                    options.get(CONF_FUNCTION_GROUPS, []), tools
                )
            )
        else:
            tools, issue = function_tools_issue(dict(options))
            if issue is not None and not tools:
                return SkillLoaderStatus(
                    available=False,
                    reason="Repair unavailable Function Tools before loading selected Skills",
                )
            groups = safe_function_groups(options, tools)
        selected = options.get(CONF_SKILLS)
        return skill_loader_configuration_status(
            tools,
            groups,
            max_function_calls=normalized_function_call_budget(
                options, allow_unlimited=True
            ),
            selected_skills=tuple(selected)
            if isinstance(selected, (list, tuple))
            else (),
        )
    except HomeAssistantError:
        return SkillLoaderStatus(
            available=False,
            reason="Repair unavailable Function Tools before loading selected Skills",
        )


def configuration_guidance_snapshot(
    entry_data: Mapping[str, Any],
    options: Mapping[str, Any],
    *,
    decoded_functions: bool = False,
    client: Any = None,
    saved_function_options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Return runtime-derived configuration facts without making provider calls."""
    configured_api_mode = str(options.get(CONF_API_MODE, DEFAULT_API_MODE))
    effective_api_mode = configured_api_mode
    hosted_tools_supported = is_native_openai_connection(entry_data, client=client)

    def request_mode(config: Mapping[str, Any]) -> str:
        return build_provider_request_snapshot(
            config,
            entry_data,
            tools_required=conversation_tools_required(config),
            client=client,
        ).api_mode

    with suppress(HomeAssistantError):
        effective_api_mode = request_mode(options)

    # Check the hypothetical feature without changing the current route.
    probe = dict(options)
    # Show provider compatibility for the saved setting even while dormant.
    probe[CONF_READ_ONLY] = False
    probe[CONF_WEB_SEARCH] = True
    web_search_available = True
    web_search_message: str | None = None
    needs_repair = False
    try:
        request_mode(probe)
    except HomeAssistantError as err:
        web_search_available = False
        web_search_message = str(err)
        needs_repair = isinstance(err, AgentConfigError)
    compatibility_mode = effective_api_mode
    if not web_search_available and not needs_repair:
        with suppress(HomeAssistantError):
            compatibility_mode = request_mode({**options, CONF_WEB_SEARCH: False})

    reason: str | None
    if web_search_available:
        reason = None
    elif needs_repair:
        reason = "unavailable"
    elif compatibility_mode != API_MODE_RESPONSES:
        reason = "requires_responses"
    elif not hosted_tools_supported:
        reason = "direct_openai_only"
    else:
        reason = "unavailable"

    guidance = {
        "effective_api_mode": effective_api_mode,
        "camera_models": sorted(CAMERA_MODELS)
        if camera_connection_supported(entry_data, client)
        else [],
        "camera_route_model": options.get(CONF_CHAT_MODEL),
        "web_search": {
            "available": web_search_available,
            "reason": reason,
            "message": web_search_message,
            "hosted_tools_supported": hosted_tools_supported,
        },
    }
    if options.get(CONF_SKILLS):
        status = configuration_skill_loader_status(
            options,
            decoded_functions=decoded_functions,
            saved_function_options=saved_function_options,
        )
        guidance["skills"] = {
            "available": status.available,
            "message": status.reason,
            "repair": (
                "Restore or enable the built-in load_skill Function Tool and its group, "
                "and allow at least one tool call per request; or clear the Skill selection. "
                "Existing settings are retained until you explicitly change them."
            ),
        }
    return guidance


def decorate_configuration_result(
    hass: HomeAssistant,
    entry_data: Mapping[str, Any],
    result: dict[str, Any],
    *,
    action: str,
    client: Any = None,
    saved_options: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach the common dynamic metadata contract to one Configuration payload."""
    config = result.get("config")
    if not isinstance(config, dict):
        return result

    repair = result.get("function_repair")
    saved_function_options = (
        saved_options
        if isinstance(repair, Mapping) and repair.get("group_issues")
        else None
    )
    decorated = {
        **result,
        "api_provider": api_provider_from_data(entry_data),
        "configuration_guidance": configuration_guidance_snapshot(
            entry_data,
            config,
            decoded_functions=True,
            client=client,
            saved_function_options=saved_function_options,
        ),
    }
    if action in {"update", "save"}:
        decorated["exposed_attribute_catalog"] = exposed_attribute_catalog(hass, config)
    return decorated


def _configuration_action(message: Mapping[str, Any]) -> str | None:
    """Normalize normal and Function Repair requests onto one Configuration action."""
    section = message.get("section", "overview")
    action = message.get("action")
    if section == "configuration" and action in _CONFIGURATION_ACTIONS:
        return str(action)
    if section == "function_repair":
        return _FUNCTION_REPAIR_CONFIGURATION_ACTIONS.get(str(action))
    return None
