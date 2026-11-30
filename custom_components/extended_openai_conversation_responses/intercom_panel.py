"""Authenticated WebSocket API for the Broadcast frontend."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .ha_schema import websocket_command as ha_websocket_command
from .intercom import BroadcastMessageSnapshot, BroadcastRetryError, async_get_intercom
from .mutation_outcomes import mutation_error_code, mutation_failure

WS_BROADCAST = f"{DOMAIN}/broadcast"
_SETUP_KEY = f"{DOMAIN}.broadcast_api_setup"


@ha_websocket_command(
    {
        vol.Required("type"): WS_BROADCAST,
        vol.Required("action"): vol.In(
            ["snapshot", "send", "set_enabled", "set_builtin_voice_command"]
        ),
        vol.Optional("message"): str,
        vol.Optional("whole_home"): bool,
        vol.Optional("entity_ids"): [str],
        vol.Optional("enabled"): bool,
        vol.Optional("operation_id"): vol.All(str, vol.Length(max=112)),
    }
)
@websocket_api.async_response
async def websocket_broadcast(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    try:
        manager = await async_get_intercom(hass)
        if msg["action"] == "snapshot":
            catalog, history, pending, terminal_history = (
                manager.catalog(),
                manager.history(),
                manager.pending(),
                manager.terminal_history(),
            )
            if not connection.user.is_admin:

                def can_read(entity_id: str) -> bool:
                    return connection.user.permissions.check_entity(
                        entity_id, POLICY_READ
                    )

                readable = {
                    item["id"] for item in catalog["satellites"] if can_read(item["id"])
                }
                catalog = manager.catalog(entity_ids=readable)

                def visible(
                    items: list[BroadcastMessageSnapshot],
                ) -> list[BroadcastMessageSnapshot]:
                    return [
                        {**item, "origin_device_id": None}
                        for item in items
                        if item.get("targets")
                        and all(can_read(entity_id) for entity_id in item["targets"])
                        and all(
                            can_read(entity_id)
                            for entity_id in item.get("deliveries", {})
                        )
                        and (
                            not (origin := item.get("origin_entity_id"))
                            or can_read(origin)
                        )
                    ]

                history, pending, terminal_history = (
                    visible(history),
                    visible(pending),
                    visible(terminal_history),
                )
            connection.send_result(
                msg["id"],
                {
                    "enabled": manager.enabled,
                    "builtin_voice_command": manager.builtin_voice_command,
                    "can_manage": connection.user.is_admin,
                    "catalog": catalog,
                    "history": history,
                    "pending": pending,
                    "terminal_history": terminal_history,
                    "retry_token": manager.retry_token(),
                },
            )
            return
        if msg["action"] in {"set_enabled", "set_builtin_voice_command"}:
            if not connection.user.is_admin:
                raise HomeAssistantError(
                    "Administrator permission is required to change Broadcast settings"
                )
            enabled = msg.get("enabled")
            if not isinstance(enabled, bool):
                raise HomeAssistantError("enabled must be true or false")
            try:
                if msg["action"] == "set_builtin_voice_command":
                    await manager.async_set_builtin_voice_command(enabled)
                    settings_result = {
                        "builtin_voice_command": manager.builtin_voice_command
                    }
                else:
                    await manager.async_set_enabled(enabled)
                    settings_result = {"enabled": manager.enabled}
            except Exception as err:
                failure = mutation_failure(err)
                if failure is None and isinstance(err, HomeAssistantError):
                    raise
                connection.send_error(
                    msg["id"],
                    mutation_error_code(err)
                    if failure is not None
                    else "eoai_mutation_uncertain",
                    "Broadcast settings could not be confirmed. Refresh to check saved settings.",
                )
                return
            connection.send_result(msg["id"], settings_result)
            return
        message = msg.get("message", "")
        whole_home = msg.get("whole_home", False)
        entity_ids = msg.get("entity_ids", [])

        # Queue admission owns target authorization for this HA caller.
        context = connection.context(msg)
        if "operation_id" in msg:
            result = await manager.async_send_once(
                message,
                operation_id=msg["operation_id"],
                whole_home=whole_home,
                entity_ids=entity_ids,
                context=context,
            )
            connection.send_result(msg["id"], result)
            return
        result = await manager.async_send(
            message,
            whole_home=whole_home,
            entity_ids=entity_ids,
            source="frontend",
            context=context,
        )
        connection.send_result(msg["id"], result)
    except BroadcastRetryError as err:
        connection.send_error(msg["id"], err.code, str(err))
    except (HomeAssistantError, ValueError) as err:
        connection.send_error(msg["id"], "invalid_request", str(err))


async def async_setup_broadcast_api(hass: HomeAssistant) -> None:
    """Register the typed Broadcast API once."""
    if hass.data.get(_SETUP_KEY):
        return
    websocket_api.async_register_command(hass, websocket_broadcast)
    hass.data[_SETUP_KEY] = True
