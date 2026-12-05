"""Prompt safety for legacy saved fields and read-only admitted Memory tools."""

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.prompt import (
    render_effective_prompt,
)
from custom_components.extended_openai_conversation_responses.public_errors import (
    AssistantPromptError,
)


def _render(hass, options, **kwargs):
    return render_effective_prompt(
        hass,
        options,
        exposed_entities=[],
        current_device_id=None,
        user_input=None,
        skills=[],
        **kwargs,
    )


@pytest.mark.parametrize(
    ("field", "toggle", "message"),
    [
        ("prompt", None, "System prompt must be text"),
        (
            "current_datetime_template",
            "current_datetime_enabled",
            "Current date/time format must be text",
        ),
        (
            "exposed_entities_template",
            "exposed_entities_enabled",
            "Device context format must be text",
        ),
    ],
)
def test_damaged_saved_template_identifies_field_without_showing_contents(
    hass, field, toggle, message
):
    options = {**agent_config_defaults(), "prompt": "Answer the request"}
    options[field] = {"legacy": "private saved content"}
    if toggle:
        options[toggle] = True
    with pytest.raises(AssistantPromptError, match=message) as error:
        _render(hass, options)
    assert "private saved content" not in str(error.value)
    if toggle:
        options[toggle] = False
        assert "private saved content" not in _render(hass, options).text


def test_read_only_memory_round_has_search_guidance_without_mutation_instructions(hass):
    result = _render(
        hass,
        {
            **agent_config_defaults(),
            "prompt": "Answer the request",
            "current_datetime_enabled": False,
            "exposed_entities_enabled": False,
            "memory_mode": "automatic",
        },
        memory_scope_available=True,
        admitted_tool_names=frozenset({"memory_search"}),
    )
    section = next(
        item for item in result.sections if item.key == "persistent_memory_instructions"
    )
    assert "memory_search for later context" in section.text
    assert "Current user statements override stored facts" in section.text
    assert "memory_upsert" not in section.text
    assert "Personal mode: Automatic" not in section.text
