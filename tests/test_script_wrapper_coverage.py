"""Small stable-coverage wins for Script Function proxy wrappers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses.functions import script
from homeassistant.core import ServiceRegistry
from homeassistant.exceptions import ServiceNotFound


async def test_script_missing_service_preserves_ha_error(hass, monkeypatch):
    hass.services = ServiceRegistry(hass)
    monkeypatch.setattr(
        script.ha_actions, "async_authorize_ha_action", AsyncMock(return_value=set())
    )
    wrapper = script._AuthorizedScriptServices(hass, None, [])
    with pytest.raises(ServiceNotFound):
        await wrapper.async_call("missing_domain", "missing_service", blocking=True)


def test_authorized_script_services_proxies_unknown_attributes() -> None:
    services = SimpleNamespace(example="value")
    hass = SimpleNamespace(services=services)
    wrapper = script._AuthorizedScriptServices(
        hass,
        SimpleNamespace(validate_entity_ids=Mock()),
        [],
    )

    assert wrapper.example == "value"


def test_authorized_script_hass_proxies_unknown_attributes() -> None:
    hass = SimpleNamespace(services=SimpleNamespace(), example="value")
    wrapper = script._AuthorizedScriptHass(
        hass,
        SimpleNamespace(validate_entity_ids=Mock()),
        [],
    )

    assert wrapper.example == "value"


@pytest.mark.asyncio
async def test_authorized_script_service_preserves_native_call_contract(
    monkeypatch,
) -> None:
    service_call = AsyncMock(return_value={"ok": True})
    hass = SimpleNamespace(services=SimpleNamespace(async_call=service_call))
    function = SimpleNamespace(validate_entity_ids=Mock())
    wrapper = script._AuthorizedScriptServices(
        hass,
        function,
        [{"entity_id": "light.kitchen"}],
    )
    authorize = AsyncMock(return_value={"light.kitchen"})
    monkeypatch.setattr(script.ha_actions, "async_authorize_ha_action", authorize)
    context = object()

    result = await wrapper.async_call(
        "light",
        "turn_on",
        {"brightness": 128},
        blocking=True,
        context=context,
        target={"entity_id": "light.kitchen"},
        return_response=True,
    )

    assert result == {"ok": True}
    authorize.assert_awaited_once_with(
        hass,
        "light",
        "turn_on",
        data={"brightness": 128},
        target={"entity_id": "light.kitchen"},
        context=context,
    )
    function.validate_entity_ids.assert_called_once_with(
        hass,
        ["light.kitchen"],
        [{"entity_id": "light.kitchen"}],
        require_available=True,
    )
    service_call.assert_awaited_once_with(
        domain="light",
        service="turn_on",
        service_data={"brightness": 128},
        blocking=True,
        context=context,
        target={"entity_id": "light.kitchen"},
        return_response=True,
    )


@pytest.mark.parametrize("method", ["async_fire", "async_fire_internal"])
def test_scheduled_script_event_rechecks_user_after_removal(hass, method):
    """Both EventBus entry points consult current membership on every submission."""
    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        DelayedExecutionContext,
    )
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import dt as dt_util

    user = SimpleNamespace(is_active=True)
    users = {"owner": user}
    hass.auth._store = SimpleNamespace(_users=users)
    context = DelayedExecutionContext(
        Context(user_id="owner"),
        None,
        "script",
        dt_util.utcnow(),
        None,
        require_current_access=lambda: None,
    )
    wrapped = script._AuthorizedScriptHass(hass, None, [], delayed=context)
    fire = getattr(wrapped.bus, method)
    fire("first_event")
    del users["owner"]
    with pytest.raises(HomeAssistantError, match="user is no longer active"):
        fire("blocked_event")
    getattr(hass.bus, method).assert_called_once_with("first_event")
