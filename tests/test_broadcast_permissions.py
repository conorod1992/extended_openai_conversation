"""Tests for Broadcast Home Assistant permission enforcement."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    intercom_panel,
    intercom_services,
)
from homeassistant.core import Context


@pytest.mark.parametrize("data", [
    {"message": None, "whole_home": True},
    {"message": {"text": "Dinner"}, "whole_home": True},
    {"message": ["Dinner"], "whole_home": True},
    {"message": float("inf"), "whole_home": True},
    {"message": "Dinner", "whole_home": "false"},
    {"message": "Dinner", "whole_home": 1},
    {"message": "Dinner", "area_id": {"id": "kitchen"}},
    {"message": "Dinner", "device_id": ["device", 7]},
    {"message": "Dinner", "whole_home": True, "ttl_seconds": 5.8},
    {"message": "Dinner", "whole_home": True, "ttl_seconds": True},
    {"message": "Dinner", "whole_home": True, "ttl_seconds": "60.1"},
    {"message": "Dinner", "whole_home": True, "ttl_seconds": "3601"},
])
def test_service_schema_rejects_coercible_arguments(data):
    with pytest.raises(vol.Invalid):
        intercom_services.BROADCAST_SCHEMA(data)


def test_service_schema_preserves_scalar_selectors():
    assert intercom_services.BROADCAST_SCHEMA({
        "message": "Dinner", "entity_id": "assist_satellite.kitchen",
    })["entity_id"] == ["assist_satellite.kitchen"]


@pytest.mark.parametrize("ttl", [60, " 60 ", 60.0])
def test_service_schema_normalizes_integer_ttl_and_omits_null_selectors(ttl):
    assert intercom_services.BROADCAST_SCHEMA({
        "message": 0, "whole_home": True, "area_id": None, "ttl_seconds": ttl,
    }) == {"message": "0", "whole_home": True, "area_id": [], "ttl_seconds": 60}


@pytest.mark.asyncio
async def test_websocket_broadcast_delegates_selectors_and_caller_context(
    hass, monkeypatch
) -> None:
    manager = SimpleNamespace(async_send=AsyncMock(return_value={"id": "broadcast-1"}))
    monkeypatch.setattr(
        intercom_panel,
        "async_get_intercom",
        AsyncMock(return_value=manager),
    )
    context = Context(user_id="normal-user")
    connection = SimpleNamespace(
        user=SimpleNamespace(is_admin=False),
        context=lambda _msg: context,
        send_result=MagicMock(),
        send_error=MagicMock(),
    )
    message = {
        "id": 1,
        "action": "send",
        "message": "Dinner is ready",
        "whole_home": False,
        "entity_ids": ["assist_satellite.kitchen"],
    }

    await intercom_panel.websocket_broadcast.__wrapped__(hass, connection, message)

    manager.async_send.assert_awaited_once_with(
        "Dinner is ready",
        whole_home=False,
        entity_ids=["assist_satellite.kitchen"],
        source="frontend",
        context=context,
    )
    connection.send_result.assert_called_once_with(1, {"id": "broadcast-1"})
    connection.send_error.assert_not_called()


@pytest.mark.asyncio
async def test_broadcast_service_preserves_caller_context_for_authorization(
    hass, monkeypatch
) -> None:
    hass.services.has_service.return_value = False
    monkeypatch.setattr(
        intercom_services,
        "async_setup_broadcast_api",
        AsyncMock(),
    )
    manager = SimpleNamespace(async_send=AsyncMock(return_value={"id": "broadcast-2"}))
    monkeypatch.setattr(
        intercom_services,
        "async_get_intercom",
        AsyncMock(return_value=manager),
    )

    await intercom_services.async_setup_intercom_services(hass)
    handler = hass.services.async_register.call_args.args[2]
    context = Context(user_id="normal-user")
    call = SimpleNamespace(
        context=context,
        data={
            "message": "Dinner is ready",
            "whole_home": False,
            "entity_id": ["assist_satellite.kitchen"],
            "ttl_seconds": 120,
        },
    )

    result = await handler(call)

    assert result == {"id": "broadcast-2"}
    manager.async_send.assert_awaited_once_with(
        "Dinner is ready",
        whole_home=False,
        entity_ids=["assist_satellite.kitchen"],
        device_ids=None,
        area_ids=None,
        floor_ids=None,
        label_ids=None,
        origin_entity_id=None,
        origin_device_id=None,
        source="service",
        ttl_seconds=120,
        context=context,
    )
