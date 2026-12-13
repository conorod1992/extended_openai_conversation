"""Authorization boundaries for agent-global management surfaces."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .mutation_outcomes import mutation_failure
from .quiet_hours import async_get_quiet_hours


def _require_admin(is_admin: bool) -> None:
    if not is_admin:
        raise HomeAssistantError("Administrator permission is required")


async def async_quiet_hours_command(
    hass: HomeAssistant, is_admin: bool, message: dict[str, Any]
) -> dict[str, Any]:
    """Handle the domain-global Quiet Hours management surface."""
    _require_admin(is_admin)
    manager = await async_get_quiet_hours(hass)
    action = message.get("action")
    if action in {"get", "discover"}:
        return manager.snapshot()
    if action == "rebind":
        selection, revision, review_token = (
            message.get(key) for key in ("selection", "revision", "review_token")
        )
        if (
            not isinstance(selection, str)
            or not selection
            or not isinstance(revision, str)
            or not revision
            or not isinstance(review_token, str)
            or not review_token
        ):
            raise HomeAssistantError(
                "Reload Quiet Hours before selecting the replacement"
            )
        try:
            return await manager.async_rebind_selection(
                selection, expected_revision=revision, review_token=review_token
            )
        except ValueError as err:
            if mutation_failure(err) is not None:
                raise
            raise HomeAssistantError(str(err)) from err
    if action == "update":
        config = message.get("config")
        if not isinstance(config, dict):
            raise HomeAssistantError("config must be an object")
        try:
            if message.get("revision") is not None:
                return await manager.async_update_config(
                    config, expected_revision=message["revision"]
                )
            return await manager.async_update_config(config)
        except ValueError as err:
            if mutation_failure(err) is not None:
                raise
            raise HomeAssistantError(str(err)) from err
    raise HomeAssistantError(f"Unknown Quiet Hours action: {action}")


def require_management_permission(
    is_admin: bool, message: Mapping[str, object]
) -> None:
    """Reject agent-global reads before agent lookup or feature-specific validation."""
    section = message.get("section", "overview")
    action = message.get("action")
    admin_required = (
        section in {"quiet_hours", "knowledge", "diagnostics", "function_repair"}
        or (section == "request_rules" and action in {"test", "test_match"})
        or (section == "configuration" and action == "save")
        or (section == "usage" and action != "summary")
    )
    if admin_required:
        _require_admin(is_admin)
