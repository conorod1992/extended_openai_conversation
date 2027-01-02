"""Coverage for Management Request Rule condition validation."""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_loading_performance,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
    DOMAIN,
    SERVICE_CALL_FUNCTION,
)
from homeassistant.exceptions import HomeAssistantError


class _Rules:
    def __init__(self, *, rules=None, groups=None, revision="revision-1"):
        self._snapshot = {
            "rules": list(rules or []),
            "groups": list(groups or []),
            "revision": revision,
        }

    def snapshot(self):
        return deepcopy(self._snapshot)


@pytest.mark.parametrize("admin", [False, True])
async def test_overview_errors_only_expose_details_to_administrators(
    hass, monkeypatch, admin
):
    failure = OSError("Private storage path")
    overview = AsyncMock(side_effect=failure)
    monkeypatch.setattr(
        management_loading_performance, "async_overview_detail", overview
    )
    request = SimpleNamespace(
        hass=hass,
        entry=object(),
        subentry=object(),
        is_admin=admin,
        user_id="viewer",
        message={"action": "detail", "kind": "usage"},
    )
    with pytest.raises(OSError if admin else HomeAssistantError) as caught:
        await management_ui.async_overview_command(request)
    if admin:
        assert caught.value is failure
    else:
        assert str(caught.value) == "Overview status is unavailable. Try again later."
    overview.assert_awaited_once_with(
        hass, request.entry, request.subentry, is_admin=admin, kind="usage", user_id="viewer"
    )
    request.message["kind"] = "private"
    with pytest.raises(ValueError, match="kind must be"):
        await management_ui.async_overview_command(request)
    assert overview.await_count == 1


@pytest.mark.parametrize("enabled", [False, True])
def test_corrupt_function_catalog_does_not_prevent_disabling_a_rule(enabled):
    rule = {
        "enabled": enabled,
        "action": {
            "actions": [
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {"function": "check"},
                }
            ]
        },
    }
    data = {CONF_FUNCTION_TOOLS: {"invalid": "stored shape"}}
    if enabled:
        with pytest.raises(
            HomeAssistantError, match="Referenced Function Tools need repair"
        ):
            management_ui._request_rule_function_tools(rule, data)
    else:
        assert management_ui._request_rule_function_tools(rule, data) == []


def test_rule_dependency_rejects_missing_function_name():
    rule = {
        "action": {
            "actions": [
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {"function": True},
                },
            ]
        }
    }
    with pytest.raises(
        HomeAssistantError, match="Configured Function action is invalid"
    ):
        management_ui._request_rule_function_tools(rule, {})


async def test_disabled_rule_structural_validation_still_checks_condition_shape(hass):
    with pytest.raises(HomeAssistantError, match="Invalid Only when condition"):
        await management_ui._validate_request_rule_conditions(
            hass,
            {"enabled": False, "conditions": {"unknown": "condition"}},
            require_available=False,
            validate_dependencies=False,
        )


@pytest.mark.asyncio
async def test_rule_condition_validation_wraps_home_assistant_error(
    hass, monkeypatch
) -> None:
    from homeassistant.helpers import condition as ha_condition

    validator = AsyncMock(side_effect=ValueError("bad condition"))
    monkeypatch.setattr(ha_condition, "async_validate_condition_config", validator)

    with pytest.raises(HomeAssistantError, match="Invalid Only when condition"):
        await management_ui._validate_request_rule_conditions(
            hass,
            {
                "conditions": [
                    {
                        "condition": "state",
                        "entity_id": "input_boolean.test",
                        "state": "on",
                    }
                ]
            },
        )


@pytest.mark.asyncio
async def test_rule_condition_validation_checks_each_condition(
    hass, monkeypatch
) -> None:
    from homeassistant.helpers import condition as ha_condition

    validator = AsyncMock()
    monkeypatch.setattr(ha_condition, "async_validate_condition_config", validator)
    rule = {
        "conditions": [
            {"condition": "state", "entity_id": "input_boolean.one", "state": "on"},
            {"condition": "state", "entity_id": "input_boolean.two", "state": "off"},
        ]
    }

    await management_ui._validate_request_rule_conditions(hass, rule)

    assert validator.await_count == 2
