"""Verify Management rejects malformed requests before mutating assistant state."""

from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    delayed_tools,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_GROUPS,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    ("section", "action", "options", "error"),
    [
        (
            "configuration",
            "import_preview",
            {"mode": "unknown"},
            "mode must be current or new",
        ),
        ("tools", "save_group", {"repair": "yes"}, "repair must be a boolean"),
        (
            "scheduled_actions",
            "cancel",
            {"action_id": 42},
            "A complete scheduled action ID is required",
        ),
    ],
)
async def test_invalid_management_mutations_are_rejected_at_admission(
    hass, management_message, monkeypatch, section, action, options, error
):
    queue = SimpleNamespace(async_cancel_scheduled_action=AsyncMock())
    monkeypatch.setattr(delayed_tools, "delayed_tool_manager", lambda _: queue)
    if section == "tools":
        options = {
            "group": {"id": "test", "name": "Test", "functions": []},
            **options,
        }
    with pytest.raises(HomeAssistantError, match=error):
        await management_ui.async_management_command(
            hass, "admin", True, management_message(section, action, **options)
        )
    hass.config_entries.async_update_subentry.assert_not_called()
    queue.async_cancel_scheduled_action.assert_not_awaited()


async def test_management_cannot_append_group_to_malformed_collection(
    hass, management_agent, management_message
):
    _, agent = management_agent
    damaged = {"id": "orphan"}
    agent.data[CONF_FUNCTION_GROUPS] = damaged
    with pytest.raises(
        HomeAssistantError, match="Repair the malformed Function Group collection"
    ):
        await management_ui.async_management_command(
            hass,
            "admin",
            True,
            management_message(
                "tools",
                "save_group",
                group={"id": "test", "name": "Test", "functions": []},
            ),
        )
    assert agent.data[CONF_FUNCTION_GROUPS] is damaged
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize(
    ("result", "reported"),
    [
        ({"status": "cleaned", "count": 2}, True),
        ({"status": "cleaned", "count": 0}, False),
        ({"status": "unconfirmed"}, False),
    ],
)
async def test_management_transport_distinguishes_committed_cleanup_from_empty_or_unconfirmed_result(
    hass, monkeypatch, result, reported
):
    command = AsyncMock(return_value=result)
    monkeypatch.setattr(management_ui, "async_management_command", command)
    failure = OSError("connection closed")
    connection = SimpleNamespace(
        user=SimpleNamespace(id="admin", is_admin=True),
        send_result=Mock(side_effect=failure),
        send_error=Mock(),
    )
    message = {"id": 9, "section": "scheduled_actions", "action": "cleanup"}
    handler = unwrap(management_ui.websocket_management)
    if reported:
        await handler(hass, connection, message)
        connection.send_error.assert_called_once()
        assert connection.send_error.call_args.args[0] == 9
    else:
        with pytest.raises(OSError) as caught:
            await handler(hass, connection, message)
        assert caught.value is failure
        connection.send_error.assert_not_called()


async def test_knowledge_historical_receipt_remains_acknowledged_if_reply_fails(
    hass, monkeypatch,
):
    reply = {
        "status": "deleted_after_create",
        "creation_receipt": {"source_id": "original", "created_at": "2026-01-01"},
    }
    monkeypatch.setattr(management_ui, "async_management_command", AsyncMock(return_value=reply))
    connection = SimpleNamespace(
        user=SimpleNamespace(id="admin", is_admin=True),
        send_result=Mock(side_effect=OSError("connection closed")),
        send_error=Mock(),
    )
    handler = unwrap(management_ui.websocket_management)
    await handler(hass, connection, {"id": 9, "section": "knowledge", "action": "create"})
    assert connection.send_error.call_args.args[:2] == (9, "eoai_mutation_committed")


async def test_unmarked_io_failure_escapes_websocket_mutation_receipt_boundary(
    hass, monkeypatch
):
    failure = OSError("runtime failure")
    monkeypatch.setattr(
        management_ui, "async_management_command", AsyncMock(side_effect=failure)
    )
    connection = SimpleNamespace(
        user=SimpleNamespace(id="admin", is_admin=True),
        send_result=Mock(),
        send_error=Mock(),
    )
    with pytest.raises(OSError) as caught:
        await unwrap(management_ui.websocket_management)(
            hass, connection, {"id": 9, "section": "overview", "action": "summary"}
        )
    assert caught.value is failure
    connection.send_result.assert_not_called()
    connection.send_error.assert_not_called()
