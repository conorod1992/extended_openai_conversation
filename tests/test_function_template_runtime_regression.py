"""Regression coverage for persisted Function Tool template hydration."""

from collections.abc import Mapping
from typing import Any

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.agent_config import (
    _configured_tools_cache,
    configured_function_tools_from_data,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.functions import (
    get_function,
)
from homeassistant.helpers.template import Template
from tests.helpers import load_function_tool_yaml


def _templates(value: Any) -> list[Template]:
    """Collect hydrated Home Assistant templates from nested runtime configs."""
    if isinstance(value, Template):
        return [value]
    if isinstance(value, Mapping):
        return [template for item in value.values() for template in _templates(item)]
    if isinstance(value, (list, tuple)):
        return [template for item in value for template in _templates(item)]
    return []


@pytest.mark.parametrize(
    "fixture_name",
    [
        "template_example.yaml",
        "bash_example.yaml",
        "read_file_example.yaml",
        "write_file_example.yaml",
        "edit_file_example.yaml",
        "rest_example.yaml",
        "scrape_example.yaml",
        "script_example.yaml",
        "composite_example.yaml",
    ],
)
def test_cached_template_bearing_tool_fixtures_remain_hydrated(
    hass, fixture_name: str
) -> None:
    """Every real template-bearing tool family stays hydrated across cache hits."""
    _configured_tools_cache().cache_clear()
    raw_tools = load_function_tool_yaml(fixture_name)
    data = {CONF_FUNCTION_TOOLS: yaml.safe_dump(raw_tools, sort_keys=False)}

    first = configured_function_tools_from_data(data)
    second = configured_function_tools_from_data(data)
    first_templates = _templates(first)
    second_templates = _templates(second)

    assert first_templates, f"Fixture {fixture_name} unexpectedly contains no templates"
    assert len(second_templates) == len(first_templates)
    assert all(template.hass is hass for template in first_templates)
    assert all(template.hass is hass for template in second_templates)
    assert all(isinstance(template, Template) for template in second_templates)
    assert first is not second
    assert first[0] is not second[0]

    cache_info = _configured_tools_cache().cache_info()
    assert cache_info.misses == 1
    assert cache_info.hits == 1


async def test_cached_persisted_template_tool_remains_executable(hass) -> None:
    """Cached runtime copies must not turn a hydrated Template back into a string."""
    _configured_tools_cache().cache_clear()
    tool = {
        "spec": {
            "name": "render_value",
            "description": "Render an argument",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
            },
        },
        "function": {
            "type": "template",
            "value_template": "{{ value }}",
        },
    }
    data = {CONF_FUNCTION_TOOLS: yaml.safe_dump([tool], sort_keys=False)}

    first = configured_function_tools_from_data(data)
    second = configured_function_tools_from_data(data)

    first_config = first[0]["function"]
    second_config = second[0]["function"]
    assert isinstance(first_config["value_template"], Template)
    assert isinstance(second_config["value_template"], Template)
    assert first_config["value_template"].hass is hass
    assert second_config["value_template"].hass is hass
    assert first is not second
    assert first[0] is not second[0]
    assert first_config is not second_config

    first_config["parse_result"] = True
    assert "parse_result" not in second_config

    result = await get_function("template").execute(
        hass,
        second_config,
        {"value": "working"},
        None,
        [],
    )
    assert result == "working"

    cache_info = _configured_tools_cache().cache_info()
    assert cache_info.misses == 1
    assert cache_info.hits == 1


@pytest.mark.parametrize("large", [False, True])
async def test_same_revision_keeps_each_home_assistant_template_owner(
    hass, monkeypatch, large
):
    """Model two Core environments plus isolated worker validation in one process."""
    from unittest.mock import MagicMock

    from custom_components.extended_openai_conversation_responses import (
        agent_config,
        function_configuration_repair,
    )
    from homeassistant.helpers import config_validation as cv

    raw = yaml.safe_dump(load_function_tool_yaml("template_example.yaml"))
    if large:
        raw += "# " + "x" * 32768
    data = {CONF_FUNCTION_TOOLS: raw}
    assert agent_config.cacheable_authored_config(raw) is not large
    second = MagicMock(data={})
    projection = function_configuration_repair.resolved_function_tool_state
    first = _templates(configured_function_tools_from_data(data))
    assert first and all(template.hass is hass for template in first)
    assert _templates(projection(data)[0])[0] is first[0]
    with monkeypatch.context() as owner:
        owner.setattr(agent_config, "async_get_hass_or_none", lambda: second)
        owner.setattr(cv, "_async_get_hass_or_none", lambda: second, raising=False)
        other = _templates(projection(data)[0])
        assert len(other) == len(first)
        assert all(template.hass is second for template in other)
        assert _templates(configured_function_tools_from_data(data))[0] is other[0]
        owner.setattr(agent_config, "async_get_hass_or_none", lambda: None)
        worker = _templates(projection(data)[0])
        assert worker[0].hass is second
        assert worker[0] is not other[0]
        assert _templates(projection(data)[0])[0] is not worker[0]
    assert _templates(configured_function_tools_from_data(data))[0] is first[0]
    assert _templates(projection(data)[0])[0] is first[0]
    assert _configured_tools_cache(large=large).cache_info().misses == 1
