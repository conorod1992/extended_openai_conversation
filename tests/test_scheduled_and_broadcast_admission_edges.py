"""Verify live caller and destination checks before action admission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    broadcast_input,
    intercom_permissions,
    scheduled_action_tools,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    ScheduledActionOwner,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("caller", [None, SimpleNamespace(is_active=False)])
async def test_broadcast_cannot_restore_an_inactive_or_missing_identity(hass, caller):
    hass.auth.async_get_user = AsyncMock(return_value=caller)
    with pytest.raises(HomeAssistantError, match="user is unavailable or inactive"):
        await intercom_permissions.async_broadcast_user(
            hass, Context(user_id="retired")
        )


@pytest.mark.parametrize("entity_id", ["light.kitchen", "assist_satellite.a b"])
def test_broadcast_rejects_non_satellite_or_invalid_identifier(entity_id):
    with pytest.raises(
        HomeAssistantError, match="Invalid Broadcast Assist satellite selector"
    ):
        broadcast_input.validate_broadcast_input(
            "Dinner is ready", entity_ids=[entity_id]
        )


@pytest.mark.parametrize("caller", ["guest", "anonymous", "ready"])
async def test_scheduled_list_is_denied_or_unavailable_before_shared_manager_loads(
    hass, caller
):
    agent = SimpleNamespace(
        hass=hass,
        _effective_guest_policy=lambda: SimpleNamespace(guest_active=caller == "guest"),
    )
    owner = None if caller == "anonymous" else ScheduledActionOwner("entry", "agent")
    result = await scheduled_action_tools.async_execute_scheduled_action_tool(
        agent, owner, "list", {}
    )
    assert result["status"] == ("unavailable" if caller == "ready" else "denied")
