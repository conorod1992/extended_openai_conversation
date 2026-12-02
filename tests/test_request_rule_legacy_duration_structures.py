"""Saved native rule conditions still require duration tracking in nested forms."""

import pytest

from custom_components.extended_openai_conversation_responses.request_rules import (
    _has_tracked_duration,
)


@pytest.mark.parametrize("nested_key", ["conditions", "condition", "and", "or", "not"])
@pytest.mark.parametrize("enabled", [True, False])
def test_legacy_nested_state_duration_survives_condition_shorthand(nested_key, enabled):
    state = {
        "condition": "state",
        "entity_id": "binary_sensor.window",
        "state": "on",
        "options": {"for": {"minutes": 5}},
        "enabled": enabled,
    }
    assert _has_tracked_duration({nested_key: [state]}) is enabled
