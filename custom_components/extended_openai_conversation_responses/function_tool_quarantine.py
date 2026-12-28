"""Quarantine invalid persisted Function Tools and their group references."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import yaml

from homeassistant.exceptions import HomeAssistantError

from .const import CONF_FUNCTION_TOOLS
from .function_configuration_repair import (
    isolated_function_tools as _isolated_function_tools,
)
from .operational_errors import failure_diagnostic
from .yaml_serialization import dump_yaml

_LOGGER = logging.getLogger(__name__)


def _runtime_configured_function_tools(data: Any) -> list[dict[str, Any]]:
    """Return valid runtime tools while quarantining persisted invalid siblings."""
    from .agent_config import configured_function_tools_from_data

    try:
        tools = configured_function_tools_from_data(data)
    except (HomeAssistantError, yaml.YAMLError, TypeError, ValueError) as err:
        valid, invalid, issue = _isolated_function_tools(dict(data))
        if issue is None:
            raise
        quarantine_all = not invalid
        safe = dict(data)
        safe[CONF_FUNCTION_TOOLS] = dump_yaml(valid, sort_keys=False)
        tools = configured_function_tools_from_data(safe)
        # Parser/validation messages may echo private YAML values or templates.
        # The management repair view already exposes details explicitly.
        detail = f"field={CONF_FUNCTION_TOOLS} {failure_diagnostic(err).summary()}"
        if quarantine_all:
            _LOGGER.warning(
                "All configured Function Tools are invalid and were disabled for this "
                "request. Open Extended OpenAI > Capabilities > Function Tools to repair or remove the "
                "invalid configuration. Reason: %s",
                detail,
            )
        else:
            quarantined_names = sorted(
                item["name"]
                for item in invalid
                if isinstance(item.get("name"), str) and item["name"]
            )
            _LOGGER.warning(
                "Invalid Function Tool(s) %s were disabled for this request. Open "
                "Extended OpenAI > Capabilities > Function Tools to repair or remove them. Reason: %s",
                ", ".join(quarantined_names) or "unnamed tool",
                detail,
            )
        return tools

    return tools


def _runtime_validate_function_groups(
    value: Any,
    function_tools: list[dict[str, Any]],
    *,
    options: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Resolve group membership from the matching persisted configuration.

    Healthy groups need no additional Tool validation. On failure, remove
    references to Tools known to be quarantined in the supplied source before
    deciding whether any remaining membership is ambiguous.
    """
    from .agent_config import validate_function_groups

    try:
        return validate_function_groups(value, function_tools)
    except (HomeAssistantError, TypeError, ValueError) as err:
        error_type = type(err).__name__

    if options is not None and isinstance(value, list):
        safe = _without_quarantined_members(value, function_tools, options)
        if safe is not value:
            value = safe
            try:
                return validate_function_groups(value, function_tools)
            except (HomeAssistantError, TypeError, ValueError) as err:
                error_type = type(err).__name__

    _LOGGER.warning("Invalid Function Groups were quarantined (%s)", error_type)
    return _safe_group_memberships(value, function_tools)


def _without_quarantined_members(
    groups: list[Any],
    tools: list[dict[str, Any]],
    options: Mapping[str, Any],
) -> list[Any]:
    """Remove only unavailable identities proved by this saved Tool revision."""
    _, invalid, issue = _isolated_function_tools(dict(options))
    if issue is None:
        return groups
    names = {tool["spec"]["name"] for tool in tools}
    quarantined = {
        item["name"]
        for item in invalid
        if isinstance(item.get("name"), str) and item["name"] not in names
    }
    quarantine_all = not invalid and not names
    if not quarantined and not quarantine_all:
        return groups

    return [
        {
            **group,
            "functions": [
                name
                for name in group["functions"]
                if not isinstance(name, str)
                or (not quarantine_all and name not in quarantined)
            ],
        }
        if isinstance(group, dict) and isinstance(group.get("functions"), list)
        else group
        for group in groups
    ]


def _safe_group_memberships(
    value: Any, function_tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Retain healthy groups and block any tool whose membership is ambiguous."""
    from .agent_config import MAX_FUNCTION_GROUPS, validate_function_groups

    names = {tool["spec"]["name"] for tool in function_tools}
    valid_groups: list[dict[str, Any]] = []
    if not isinstance(value, list) or len(value) > MAX_FUNCTION_GROUPS:
        blocked = names
    else:
        blocked = set()
        for group in value:
            try:
                valid_groups.extend(validate_function_groups([group], function_tools))
            except HomeAssistantError, TypeError, ValueError:
                members = group.get("functions") if isinstance(group, dict) else None
                if not isinstance(members, list):
                    blocked = names
                    break
                blocked.update(member for member in members if isinstance(member, str))
        else:
            try:
                valid_groups = validate_function_groups(valid_groups, function_tools)
            except HomeAssistantError, TypeError, ValueError:
                # Collection-wide identity/membership conflicts cannot safely be
                # attributed to a single group. Preserve only independent tools.
                blocked.update(
                    name for group in valid_groups for name in group["functions"]
                )
                valid_groups = []
    blocked &= names
    if blocked:
        for group in valid_groups:
            group["functions"] = [
                name for name in group["functions"] if name not in blocked
            ]
        valid_groups.append(
            {
                "id": "",
                "name": "",
                "description": "",
                "enabled": False,
                "loading_mode": "on_demand",
                "functions": sorted(blocked),
            }
        )
    return valid_groups
