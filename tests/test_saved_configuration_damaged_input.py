"""Preserve repairable UI fields and reject invalid authored configurations."""

import json

import pytest

from custom_components.extended_openai_conversation_responses import agent_config


@pytest.mark.parametrize("field", ["max_tokens", "context_threshold", "temperature"])
def test_extreme_saved_number_has_serializable_repair_display(hass, field):
    config = {**agent_config.agent_config_defaults(), field: 1 << 1200}
    projected = agent_config.agent_config_model_repair_snapshot(config)
    assert projected[field] == "Saved integer is outside the supported range"
    assert config[field] == 1 << 1200
    assert json.loads(json.dumps(projected, allow_nan=False))[field] == projected[field]


def test_nonrepairable_configuration_field_stays_an_error(hass):
    config = {
        **agent_config.agent_config_defaults(),
        "function_groups": "invalid saved scalar",
    }
    with pytest.raises(
        agent_config.AgentConfigError, match=r"function_groups.*must be a list"
    ):
        agent_config.agent_config_model_repair_snapshot(config)
