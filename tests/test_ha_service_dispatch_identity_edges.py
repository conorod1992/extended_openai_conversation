"""Verify HA dispatch preserves the identity evidence available before execution."""

from functools import partial
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    ha_actions,
    ha_service_compat as dispatch,
)
from homeassistant.const import CONF_EXCLUDE
from homeassistant.core import Context


def _handler(target):
    return SimpleNamespace(job=SimpleNamespace(target=target))


@pytest.mark.asyncio
async def test_unknown_ha_user_cannot_establish_a_service_effect_identity(
    hass, monkeypatch
):
    handler = _handler(
        partial(dispatch.service_helpers.entity_service_call, func="turn_on")
    )
    monkeypatch.setattr(
        ha_actions,
        "_resolve_action_targets",
        lambda *_, **_options: ({"light.test"}, {"light.test"}),
    )
    monkeypatch.setattr(
        ha_actions, "service_target_entity_ids", lambda *args, **_kwargs: args[3]
    )
    monkeypatch.setattr(
        ha_actions, "explicit_service_refusal_entity_ids", lambda *_: set()
    )
    hass.auth.async_get_user.return_value = None

    identity, power = await dispatch._entity_target_identity(
        hass,
        handler,
        {"entity_id": ["light.test"]},
        "light",
        "turn_on",
        Context(user_id="missing"),
    )
    assert type(identity) is object
    assert power == {}
    hass.auth.async_get_user.assert_awaited_once_with("missing")


async def test_batched_core_dispatch_strips_exclusions_from_exact_target_identity(
    hass, monkeypatch
):
    handler = _handler(partial(dispatch.service_helpers.batched_entity_service_call))
    monkeypatch.setattr(
        dispatch.target_helpers,
        "async_extract_excluded_entity_ids",
        object(),
        raising=False,
    )
    monkeypatch.setattr(
        ha_actions,
        "_resolve_action_targets",
        lambda *_, **_options: ({"light.test"}, set()),
    )
    monkeypatch.setattr(
        ha_actions, "service_target_entity_ids", lambda *args, **_kwargs: args[3]
    )
    monkeypatch.setattr(
        ha_actions, "explicit_service_refusal_entity_ids", lambda *_: set()
    )
    identity, power = await dispatch._entity_target_identity(
        hass,
        handler,
        {CONF_EXCLUDE: {"entity_id": ["light.skip"]}, "mode": "fixture"},
        "light",
        "turn_on",
        Context(),
    )
    assert identity == {"entity_id": ["light.test"], "mode": "fixture"}
    assert power == {}


async def test_generic_dispatch_with_opaque_delegate_preserves_selector_data(
    hass, monkeypatch
):
    async def generic():
        return None

    generic.__module__ = "homeassistant.components.homeassistant.services"
    generic.__qualname__ = "_async_handle_turn_service"
    monkeypatch.setattr(
        ha_actions,
        "_resolve_action_targets",
        lambda *_, **_options: ({"light.a", "light.b"}, set()),
    )
    hass.services.async_services_for_domain.return_value = {
        "turn_on": _handler(object())
    }
    identity, power = await dispatch._entity_target_identity(
        hass,
        _handler(generic),
        {"entity_id": ["light.b", "light.a", "light.a"], "area_id": ["home"]},
        "homeassistant",
        "turn_on",
        Context(),
    )
    assert identity == {"entity_id": ["light.a", "light.b"], "area_id": ["home"]}
    assert power == {}
