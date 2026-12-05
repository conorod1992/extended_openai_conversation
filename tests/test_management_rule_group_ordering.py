"""Check that Request Rules get credit only for a proven local group enable."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_ui,
    services,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    ("disable_target", "admitted"),
    [
        ("foreign", True),
        ("local", False),
        ("dynamic", False),
        ("disabled-step", True),
    ],
)
def test_conditional_group_disable_only_revokes_relevant_enable_credit(
    hass, management_agent, monkeypatch, disable_target, admitted
):
    entry, agent = management_agent
    other = SimpleNamespace(subentry_type="conversation")
    entry.subentries["other-assistant"] = other
    monkeypatch.setattr(
        services.er, "async_get", lambda _: SimpleNamespace(async_get=lambda _: None)
    )
    selected = {
        "config_entry": entry.entry_id,
        "agent_id": agent.subentry_id,
        "function_groups": ["lighting"],
    }
    disable = {
        "action": f"{DOMAIN}.disable_function_groups",
        "data": {**selected, "agent_id": "other-assistant"}
        if disable_target == "foreign"
        else selected,
    }
    if disable_target == "dynamic":
        disable["data_template"] = "{{ selected_group_payload }}"
    if disable_target == "disabled-step":
        disable["enabled"] = False
    rule = {
        "action": {
            "actions": [
                {"action": f"{DOMAIN}.enable_function_groups", "data": selected},
                {
                    "if": [
                        {"condition": "template", "value_template": "{{ vacation }}"}
                    ],
                    "then": [disable],
                },
                {
                    "action": f"{DOMAIN}.call_function",
                    "data": {"function": "lighting_status"},
                },
            ]
        }
    }
    groups = [{"id": "lighting", "enabled": False, "functions": ["lighting_status"]}]

    def validate():
        management_ui._validate_request_rule_group_dependencies(
            hass, rule, groups, entry.entry_id, agent.subentry_id
        )

    if admitted:
        validate()
    else:
        with pytest.raises(HomeAssistantError, match="lighting"):
            validate()
