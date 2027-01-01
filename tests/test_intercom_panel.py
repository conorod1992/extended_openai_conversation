"""Tests for the Broadcast WebSocket API."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import intercom_panel


def _connection(*, is_admin: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        user=SimpleNamespace(
            is_admin=is_admin,
            permissions=SimpleNamespace(check_entity=Mock(return_value=True)),
        ),
        send_result=Mock(),
        send_error=Mock(),
        context=Mock(return_value="context"),
    )


async def _call_handler(hass, connection, message: dict) -> None:
    handler = intercom_panel.websocket_broadcast.__wrapped__
    await handler(hass, connection, message)


@pytest.mark.asyncio
async def test_websocket_broadcast_snapshot_returns_manager_state(
    hass, monkeypatch
) -> None:
    """Snapshot exposes the current catalog, history, and permission state."""
    manager = SimpleNamespace(
        enabled=True,
        builtin_voice_command=True,
        retry_token=lambda: "retry-window",
        pending=Mock(return_value=[]),
        terminal_history=Mock(return_value=[]),
        catalog=Mock(return_value={"satellites": [{"id": "assist_satellite.kitchen"}]}),
        history=Mock(
            return_value=[
                {
                    "id": "message-1",
                    "targets": ["assist_satellite.kitchen"],
                    "origin_device_id": None,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection(is_admin=False)

    await _call_handler(hass, connection, {"id": 1, "action": "snapshot"})

    connection.send_result.assert_called_once_with(
        1,
        {
            "enabled": True,
            "builtin_voice_command": True,
            "retry_token": "retry-window",
            "can_manage": False,
            "pending": [],
            "terminal_history": [],
            "catalog": {"satellites": [{"id": "assist_satellite.kitchen"}]},
            "history": [
                {
                    "id": "message-1",
                    "targets": ["assist_satellite.kitchen"],
                    "origin_device_id": None,
                }
            ],
        },
    )
    connection.send_error.assert_not_called()


@pytest.mark.asyncio
async def test_websocket_broadcast_set_enabled_updates_manager(
    hass, monkeypatch
) -> None:
    """Administrators can change the Broadcast enabled state."""
    manager = SimpleNamespace(enabled=False, async_set_enabled=AsyncMock())
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection()

    await _call_handler(
        hass,
        connection,
        {"id": 2, "action": "set_enabled", "enabled": False},
    )

    manager.async_set_enabled.assert_awaited_once_with(False)
    connection.send_result.assert_called_once_with(2, {"enabled": False})
    connection.send_error.assert_not_called()


@pytest.mark.asyncio
async def test_websocket_broadcast_set_enabled_requires_boolean(
    hass, monkeypatch
) -> None:
    """Reject malformed enabled values before mutating the manager."""
    manager = SimpleNamespace(enabled=True, async_set_enabled=AsyncMock())
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection()

    await _call_handler(
        hass,
        connection,
        {"id": 3, "action": "set_enabled", "enabled": "yes"},
    )

    manager.async_set_enabled.assert_not_awaited()
    connection.send_error.assert_called_once_with(
        3, "invalid_request", "enabled must be true or false"
    )


@pytest.mark.asyncio
async def test_websocket_broadcast_set_enabled_requires_admin(
    hass, monkeypatch
) -> None:
    """Reject settings changes from non-administrators."""
    manager = SimpleNamespace(enabled=True, async_set_enabled=AsyncMock())
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection(is_admin=False)

    await _call_handler(
        hass,
        connection,
        {"id": 4, "action": "set_enabled", "enabled": False},
    )

    manager.async_set_enabled.assert_not_awaited()
    connection.send_error.assert_called_once_with(
        4,
        "invalid_request",
        "Administrator permission is required to change Broadcast settings",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "error"),
    [
        ({"id": 5, "action": "send", "message": "   "}, "Broadcast message cannot be empty"),
        (
            {"id": 6, "action": "send", "message": "Dinner is ready"},
            "Choose a Broadcast destination or whole_home",
        ),
        ({"id": 8, "action": "send", "message": 7, "whole_home": True}, "Broadcast message must be text"),
        ({"id": 9, "action": "send", "message": "Dinner", "whole_home": "false"}, "Broadcast whole_home must be true or false"),
    ],
)
async def test_websocket_broadcast_rejects_invalid_send_requests(
    hass, monkeypatch, message, error
) -> None:
    """Reject invalid send payloads before resolving or queueing targets."""
    from custom_components.extended_openai_conversation_responses.intercom import IntercomManager

    manager = IntercomManager(hass)
    manager._enabled = True
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection()

    await _call_handler(hass, connection, message)

    assert manager.history() == []
    hass.services.async_call.assert_not_awaited()
    connection.send_error.assert_called_once_with(
        message["id"], "invalid_request", error
    )


@pytest.mark.asyncio
async def test_websocket_broadcast_sends_to_whole_home_targets(
    hass, monkeypatch
) -> None:
    """Whole-home sends use the authorized resolved targets and caller context."""
    manager = SimpleNamespace(async_send=AsyncMock(return_value={"id": "broadcast-1"}))
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection()

    await _call_handler(
        hass,
        connection,
        {
            "id": 7,
            "action": "send",
            "message": " Dinner is ready ",
            "whole_home": True,
        },
    )

    connection.context.assert_called_once_with(
        {
            "id": 7,
            "action": "send",
            "message": " Dinner is ready ",
            "whole_home": True,
        }
    )
    manager.async_send.assert_awaited_once_with(
        " Dinner is ready ",
        whole_home=True,
        entity_ids=[],
        source="frontend",
        context="context",
    )
    connection.send_result.assert_called_once_with(7, {"id": "broadcast-1"})


async def test_websocket_settings_failure_preserves_outcome_without_storage_details(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses.mutation_outcomes import mark_mutation_failure

    write_error = mark_mutation_failure(OSError("private storage path"), "uncertain")
    manager = SimpleNamespace(async_set_enabled=AsyncMock(side_effect=write_error))
    monkeypatch.setattr(intercom_panel, "async_get_intercom", AsyncMock(return_value=manager))
    connection = _connection(is_admin=True)
    await _call_handler(hass, connection, {"id": 1, "action": "set_enabled", "enabled": True})
    connection.send_error.assert_called_once()
    assert connection.send_error.call_args.args[:2] == (1, "eoai_mutation_uncertain")
    assert "private storage path" not in connection.send_error.call_args.args[2]
    connection.send_result.assert_not_called()


@pytest.mark.parametrize("is_admin", [False, True])
async def test_all_broadcast_snapshot_projections_use_the_same_privacy_boundary(
    hass, monkeypatch, is_admin
):
    visible = {
        "id": "visible",
        "targets": ["assist_satellite.hall"],
        "deliveries": {"assist_satellite.hall": {"status": "queued_busy"}},
        "origin_device_id": "private-device",
    }
    hidden = {
        "id": "hidden",
        "targets": ["assist_satellite.private"],
        "deliveries": {"assist_satellite.private": {"status": "delivering"}},
    }
    hidden_origin = {
        **visible,
        "id": "hidden-origin",
        "origin_entity_id": "assist_satellite.private",
    }
    items = [visible, hidden, hidden_origin]
    manager = SimpleNamespace(
        enabled=True,
        builtin_voice_command=True,
        retry_token=lambda: "retry-window",
        catalog=Mock(return_value={"satellites": []}),
        history=lambda: items,
        pending=lambda: items,
        terminal_history=lambda: items,
    )
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection(is_admin=is_admin)
    connection.user.permissions.check_entity.side_effect = lambda entity, _: (
        entity != "assist_satellite.private"
    )
    await _call_handler(hass, connection, {"id": 1, "action": "snapshot"})
    snapshot = connection.send_result.call_args.args[1]
    expected = items if is_admin else [{**visible, "origin_device_id": None}]
    assert snapshot["history"] == snapshot["pending"] == snapshot["terminal_history"] == expected
    assert visible["origin_device_id"] == "private-device"


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("enabled", [False, True, "yes", None])
async def test_builtin_voice_command_requires_admin_boolean_and_acknowledges(hass, monkeypatch, admin, enabled):
    manager = SimpleNamespace(enabled=False, builtin_voice_command=True)
    async def set_value(value):
        manager.builtin_voice_command = value
    manager.async_set_builtin_voice_command = AsyncMock(side_effect=set_value)
    monkeypatch.setattr(intercom_panel, "async_get_intercom", AsyncMock(return_value=manager))
    connection = _connection(is_admin=admin)
    await _call_handler(hass, connection, {"id": 42, "action": "set_builtin_voice_command", "enabled": enabled})
    if admin and isinstance(enabled, bool):
        manager.async_set_builtin_voice_command.assert_awaited_once_with(enabled)
        connection.send_result.assert_called_once_with(42, {"builtin_voice_command": enabled})
        assert manager.enabled is False
    else:
        manager.async_set_builtin_voice_command.assert_not_awaited()
        connection.send_result.assert_not_called()
        connection.send_error.assert_called_once()


async def test_shortcut_write_failure_is_never_acknowledged(hass, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError
    manager = SimpleNamespace(builtin_voice_command=True, async_set_builtin_voice_command=AsyncMock(side_effect=HomeAssistantError("disk full")))
    monkeypatch.setattr(intercom_panel, "async_get_intercom", AsyncMock(return_value=manager))
    connection = _connection()
    await _call_handler(hass, connection, {"id": 42, "action": "set_builtin_voice_command", "enabled": False})
    connection.send_result.assert_not_called()
    connection.send_error.assert_called_once_with(42, "invalid_request", "disk full")


@pytest.mark.asyncio
async def test_status_and_poll_revision_follow_live_permissions(hass, monkeypatch):
    """Collapsed reads skip history, and unchanged polls still renew retry tokens."""
    target = "assist_satellite.study"
    pending = [{"targets": [target], "deliveries": {}, "origin_device_id": "private"}]
    manager = SimpleNamespace(
        enabled=True,
        builtin_voice_command=False,
        pending=lambda: pending,
        history=Mock(return_value=[]),
        terminal_history=Mock(return_value=[]),
        catalog=Mock(return_value={"satellites": []}),
        retry_token=Mock(side_effect=["first", "second", "third"]),
    )
    monkeypatch.setattr(
        intercom_panel, "async_get_intercom", AsyncMock(return_value=manager)
    )
    connection = _connection(is_admin=False)
    check = connection.user.permissions.check_entity

    async def read(action, **options):
        await _call_handler(hass, connection, {"id": 1, "action": action, **options})
        return connection.send_result.call_args.args[1]

    check.return_value = False
    assert await read("status") == {
        "enabled": True,
        "can_manage": False,
        "has_pending": False,
    }
    connection.user.is_admin = True
    assert (await read("status"))["has_pending"]
    connection.user.is_admin = False
    check.return_value = True
    assert (await read("status"))["has_pending"]
    manager.catalog.assert_not_called()
    manager.history.assert_not_called()
    manager.terminal_history.assert_not_called()
    initial = await read("snapshot", revision="")
    assert initial["pending"][0]["origin_device_id"] is None
    revision = initial["revision"]
    assert await read("snapshot", revision=revision) == {
        "unchanged": True,
        "revision": revision,
        "retry_token": "second",
    }
    check.return_value = False
    revoked = await read("snapshot", revision=revision)
    assert revoked["pending"] == [] and revoked["revision"] != revision
