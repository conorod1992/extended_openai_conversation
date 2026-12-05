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
    with pytest.raises(agent_config.AgentConfigError, match=CONF_MAX_TOKENS):
        agent_config.normalized_agent_integer({CONF_MAX_TOKENS: huge}, CONF_MAX_TOKENS, 1)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("context_threshold", 2**53),
        ("context_threshold", "9007199254740993.0"),
        ("context_threshold", "17.000000000000001"),
        ("max_tokens", float("inf")),
        ("temperature", "2.00000000000000001"),
        ("temperature", "1e-5000"),
        ("top_p", "-1e-5000"),
    ],
)
def test_agent_config_rejects_lossy_or_extreme_numbers(hass, field, value):
    with pytest.raises(agent_config.AgentConfigError, match=field):
        agent_config.normalize_agent_config({field: value})
    assert agent_config.normalize_agent_config(
        {"context_threshold": "9007199254740991.0"}
    )["context_threshold"] == 2**53 - 1


@pytest.mark.parametrize(
    "config",
    [
        {"voice_default_user_id": 123},
        {"voice_default_user_id": "user:"},
        {"voice_default_user_id": "user: alice"},
        {"voice_device_mappings": {"\t": "unretained"}},
        {"voice_device_mappings": {"opaque-device": "user:user:alice"}},
        {"voice_unmapped_policy": "device_mapping"},
    ],
)
def test_new_voice_config_rejects_invalid_values(config):
    with pytest.raises(agent_config.AgentConfigError, match=next(iter(config))):
        agent_config.normalize_agent_config(config)


def test_historical_voice_config_is_preserved_in_an_unrelated_merge(hass):
    raw = {
        "voice_default_user_id": " alice ",
        "voice_device_mappings": {"stale device": "user:", "other-device": "user:opaque ID"},
        "voice_unmapped_policy": "device_mapping",
    }
    updated = agent_config.merge_agent_config(raw, {"context_threshold": "500.0"})
    assert {field: updated[field] for field in raw} == raw
    assert "device_mapping" not in {
        choice["value"] for choice in agent_config.agent_config_options()["voice_unmapped_policy"]
    }


def test_negative_function_call_budget_requires_explicit_legacy_admission():
    data = {CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: -1}
    with pytest.raises(agent_config.AgentConfigError, match="must be at least 0"):
        agent_config.normalized_function_call_budget(data)
    assert (
        agent_config.normalized_function_call_budget(data, allow_unlimited=True) == -1
    )


@pytest.mark.parametrize(
    "field", ["conversation_timeout_minutes", "archive_session_timeout_minutes"]
)
def test_timeouts_accept_exact_legacy_decimals_and_reject_lossy_text(hass, field):
    assert agent_config.normalize_agent_config({field: " 90.0 "})[field] == 90
    for raw in ("1e2", "30.0000000000000001"):
        with pytest.raises(agent_config.AgentConfigError, match=field):
            agent_config.normalize_agent_config({field: raw})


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
