"""Tests for side-effect-free management configuration guidance."""

from pathlib import Path

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
    agent_config_model_repair_snapshot,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_MODE,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_REASONING_EFFORT,
)
from custom_components.extended_openai_conversation_responses.management_configuration_guidance import (
    configuration_guidance_snapshot,
)


def test_web_search_guidance_reuses_runtime_compatibility_rules() -> None:
    config = agent_config_defaults()
    config[CONF_CHAT_MODEL] = "gpt-5-mini"
    config[CONF_API_MODE] = "auto"
    config[CONF_REASONING_EFFORT] = "low"

    chat = configuration_guidance_snapshot({}, config)
    assert chat["effective_api_mode"] == "responses"
    assert chat["web_search"]["available"] is True

    config[CONF_API_MODE] = "chat_completions"
    explicit_chat = configuration_guidance_snapshot({}, config)
    assert explicit_chat["web_search"]["available"] is False
    assert explicit_chat["web_search"]["reason"] == "requires_responses"
    assert "Responses API" in explicit_chat["web_search"]["message"]

    config[CONF_API_MODE] = "responses"
    direct = configuration_guidance_snapshot({}, config)
    assert direct["effective_api_mode"] == "responses"
    assert direct["web_search"]["available"] is True
    assert direct["web_search"]["reason"] is None
    assert direct["web_search"]["message"] is None

    custom_endpoint = configuration_guidance_snapshot(
        {CONF_BASE_URL: "https://provider.example/v1"}, config
    )
    assert custom_endpoint["web_search"]["available"] is False
    assert custom_endpoint["web_search"]["reason"] == "direct_openai_only"
    assert "direct OpenAI Responses API" in custom_endpoint["web_search"]["message"]


def test_configuration_guidance_frontend_modules_are_build_inputs() -> None:
    frontend = (
        Path(__file__).parents[1]
        / "custom_components"
        / "extended_openai_conversation_responses"
        / "frontend"
    )
    for name in (
        "management-configuration-guidance.js",
        "management-decision-guidance.js",
    ):
        assert (frontend / name).is_file()


async def test_management_adds_guidance_to_successful_config(hass, management_agent):
    from custom_components.extended_openai_conversation_responses import management_ui

    result = await management_ui.async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "configuration",
            "action": "validate",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "config": {CONF_API_MODE: "responses"},
        },
    )
    assert result["valid"] is True
    assert result["configuration_guidance"]["web_search"]["available"] is True


async def test_management_leaves_invalid_validation_untouched(hass, management_agent):
    from custom_components.extended_openai_conversation_responses import management_ui

    result = await management_ui.async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "configuration",
            "action": "validate",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "config": {
                "speech_regex_replacements": [{"pattern": "[", "replacement": ""}]
            },
        },
    )
    assert result["valid"] is False
    assert "configuration_guidance" not in result
    hass.config_entries.async_update_subentry.assert_not_called()


def test_disabled_web_search_keeps_actual_auto_route():
    config = agent_config_defaults()
    config.update(
        chat_model="gpt-4.1-mini",
        api_mode="auto",
        web_search=False,
        max_function_calls_per_conversation=0,
        continue_conversation="never",
    )
    guidance = configuration_guidance_snapshot({}, config)
    assert guidance["effective_api_mode"] == "chat_completions"
    assert guidance["web_search"]["available"] is True
    config["web_search"] = True
    assert configuration_guidance_snapshot({}, config)["effective_api_mode"] == "responses"


@pytest.mark.parametrize("damaged", [
    {"chat_model": None},
    {"chat_model": "gpt-5-mini", "reasoning_effort": 17},
])
@pytest.mark.usefixtures("hass")
def test_model_repair_editor_exposes_malformed_types(damaged):
    repaired = agent_config_model_repair_snapshot(damaged)
    assert {key: repaired[key] for key in damaged} == damaged


def test_repair_guidance_respects_saved_group_membership(hass):
    from custom_components.extended_openai_conversation_responses.management_configuration_guidance import (
        decorate_configuration_result,
    )
    from tests.test_skill_availability import _loader

    config = agent_config_defaults()
    config.update(skills=["manual"], functions=[_loader()], function_groups=[])
    result = decorate_configuration_result(
        hass, {}, {"config": config, "function_repair": {"group_issues": [{"index": 0}]}},
        action="get",
        saved_options={**config, "function_groups": [{"id": "invalid id", "functions": ["load_skill"]}]},
    )
    assert not result["configuration_guidance"]["skills"]["available"]
    assert result["config"]["function_groups"] == []
