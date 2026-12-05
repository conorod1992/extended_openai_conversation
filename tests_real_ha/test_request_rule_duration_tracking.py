"""Track native HA condition duration from Request Rule commit."""

from datetime import timedelta

import pytest

from custom_components.extended_openai_conversation_responses.request_rules import (
    RequestRules,
)
from homeassistant.setup import async_setup_component
from tests.test_request_rules import MemoryStore, local_rule


@pytest.mark.parametrize("form", ["canonical", "and", "or", "not", "condition"])
async def test_nested_duration_tracks_before_first_request(hass, freezer, form):
    assert await async_setup_component(hass, "light", {})
    entity_id = "light.kitchen"
    hass.states.async_set(entity_id, "on", {"brightness": 20})
    duration = {
        "condition": "light.is_brightness",
        "target": {"entity_id": [entity_id]},
        "options": {
            "for": {"minutes": 5},
            "threshold": {"type": "above", "value": {"number": 50}},
        },
    }
    if form == "canonical":
        compound = {"condition": "and", "conditions": [duration]}
    elif form == "not":
        compound = {"not": [{"not": [duration]}]}
    else:
        compound = {form: [duration]}
    rules = RequestRules(MemoryStore(), hass=hass)
    await rules.async_initialize()
    try:
        await rules.async_create({**local_rule(), "conditions": [compound]})
        # Recorder is deliberately not set up. The last brightness change is too
        # recent to establish the qualifying interval from the current state.
        assert "recorder" not in hass.config.components
        hass.states.async_set(entity_id, "on", {"brightness": 200})
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=6))
        hass.states.async_set(entity_id, "on", {"brightness": 220})
        await hass.async_block_till_done()
        assert await rules.async_match(hass, "good night") is not None
    finally:
        rules.async_unload()
