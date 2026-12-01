"""Verify damaged legacy values remain visible without becoming runnable configuration."""

import json

import pytest

from custom_components.extended_openai_conversation_responses import agent_config
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_KNOWLEDGE_SOURCE_IDS,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_MAX_TOKENS,
    CONF_SERVICE_TIER,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
)


def test_unicode_preflight_leaves_other_malformed_function_yaml_for_repair():
    raw = 'functions: ["\\u0041",'
    config = {CONF_FUNCTION_TOOLS: raw}
    agent_config.validate_serialized_configuration_unicode(config)
    assert config[CONF_FUNCTION_TOOLS] == raw


def test_legacy_number_overflow_can_preserve_repairable_usage_value():
    huge = "9" * 5000
    usage = {CONF_USAGE_REQUEST_RETENTION_DAYS: huge}
    agent_config._coerce_legacy_numbers(usage)
    assert usage[CONF_USAGE_REQUEST_RETENTION_DAYS] == huge
    with pytest.raises(ValueError):
        agent_config._coerce_legacy_numbers({CONF_MAX_TOKENS: huge})


def test_negative_function_call_budget_requires_explicit_legacy_admission():
    data = {CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: -1}
    with pytest.raises(agent_config.AgentConfigError, match="must be at least 0"):
        agent_config.normalized_function_call_budget(data)
    assert (
        agent_config.normalized_function_call_budget(data, allow_unlimited=True) == -1
    )


@pytest.mark.parametrize("value", ["not-a-list", ["good", ""], ["good", 42]])
def test_guest_knowledge_identifiers_are_nonempty_opaque_strings(value):
    with pytest.raises(agent_config.AgentConfigError, match="non-empty strings"):
        agent_config.agent_config_value_snapshot(
            {CONF_GUEST_KNOWLEDGE_SOURCE_IDS: value}
        )


@pytest.mark.parametrize(
    ("raw", "editable"),
    [(1 << 60, str(1 << 60)), (float("inf"), "inf"), ({"unsupported": True}, "")],
)
async def test_model_repair_snapshot_makes_invalid_service_tier_json_safe(
    hass, raw, editable
):
    config = {**agent_config.agent_config_defaults(), CONF_SERVICE_TIER: raw}
    projected = agent_config.agent_config_model_repair_snapshot(config)
    assert projected[CONF_SERVICE_TIER] == editable
    assert config[CONF_SERVICE_TIER] is raw
    json.dumps({CONF_SERVICE_TIER: projected[CONF_SERVICE_TIER]}, allow_nan=False)


def test_large_function_group_input_bypasses_cache_but_validates_names():
    names = [f"probe_{index}" for index in range(257)]
    tools = [{"spec": {"name": name}} for name in names]
    group = {
        "id": "test",
        "name": "Test",
        "enabled": True,
        "description": "Tools for testing",
        "loading_mode": "always",
        "functions": [names[-1]],
    }
    before = agent_config._cached_function_groups.cache_info()
    [validated] = agent_config.validate_function_groups([group], tools)
    assert validated["functions"] == [names[-1]]
    assert agent_config._cached_function_groups.cache_info() == before
