"""Separate offline prompt compilation from Home Assistant's tool schemas."""

import asyncio

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    normalize_agent_config,
    tool_validation_state,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CURRENT_DATETIME_TEMPLATE,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_FUNCTION_TOOLS,
)
from homeassistant.helpers import config_validation as cv


def _templates() -> dict[str, str]:
    return {
        CONF_CURRENT_DATETIME_TEMPLATE: "Year {{ now().year }}",
        CONF_EXPOSED_ENTITIES_TEMPLATE: "Count {{ 2 + 2 }}",
    }


def test_dynamic_context_templates_validate_without_home_assistant() -> None:
    # The prompt fields compile offline. Native Function Tool schemas need
    # Core, so test the same prompts with the default tools separately.
    assert getattr(getattr(cv, "_hass", None), "hass", None) is None
    values = _templates()
    normalized = normalize_agent_config({**values, CONF_FUNCTION_TOOLS: []})
    assert {key: normalized[key] for key in values} == values


@pytest.mark.usefixtures("hass")
def test_dynamic_context_templates_validate_with_default_tools() -> None:
    values = _templates()
    normalized = normalize_agent_config(values)
    assert {key: normalized[key] for key in values} == values


async def test_validation_context_stays_on_its_owning_thread(hass) -> None:
    """A worker without Core must not acquire the loop's template or cache."""
    state = tool_validation_state()
    assert state is not None
    assert await asyncio.to_thread(tool_validation_state) is None
    assert cv.async_get_hass_or_none() is hass
    assert await asyncio.to_thread(cv.async_get_hass_or_none) is not hass
    assert tool_validation_state() is state
