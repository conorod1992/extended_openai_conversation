"""Imported Request Rule grants require durable confirmation under maintenance."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_ui,
    restore_recovery,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("outcome", ["confirmed", "removed", "removal-unverified"])
async def test_import_grants_verified_before_releasing_maintenance(
    hass, monkeypatch, outcome
):
    entry = SimpleNamespace(entry_id="provider")
    assistant = SimpleNamespace(
        subentry_id="new", title="Kitchen", data={"shortcut_creation": "admins"}
    )
    gate = get_agent_maintenance_gate(hass, entry.entry_id, assistant.subentry_id)
    checks = []

    async def verify(owner, matches, error):
        assert owner is hass and gate.owns_exclusive()
        stored = {
            "entries": [{"entry_id": "provider", "subentries": [vars(assistant)]}]
        }
        empty = {"entries": [{"entry_id": "provider", "subentries": []}]}
        checks.append((matches(stored), matches(empty)))
        if (
            len(checks) == 1 and outcome != "confirmed"
        ) or outcome == "removal-unverified":
            raise HomeAssistantError(error)

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", verify)
    add = management_ui._async_add_configured_assistant(hass, entry, assistant)
    if outcome == "confirmed":
        await add
        hass.config_entries.async_remove_subentry.assert_not_called()
        assert checks == [(True, False)]
    else:
        error = (
            "Could not verify removal"
            if outcome == "removal-unverified"
            else "could not be durably verified"
        )
        with pytest.raises(HomeAssistantError, match=error):
            await add
        hass.config_entries.async_remove_subentry.assert_called_once_with(entry, "new")
        assert checks == [(True, False), (False, True)]
    hass.config_entries.async_add_subentry.assert_called_once_with(entry, assistant)
    gate.require_idle()


@pytest.mark.parametrize(
    "user",
    [
        None,
        SimpleNamespace(is_active=False, system_generated=False),
        SimpleNamespace(is_active=True, system_generated=True),
    ],
)
async def test_selected_creator_must_still_be_an_active_person(hass, user):
    from unittest.mock import AsyncMock

    hass.auth.async_get_user = AsyncMock(return_value=user)
    config = {"shortcut_creation": "selected", "shortcut_creators": ["person"]}
    with pytest.raises(
        management_ui.AgentConfigError, match="Choose active Home Assistant users"
    ) as exc:
        await management_ui._async_validate_shortcut_users(hass, config)
    assert exc.value.field == "shortcut_creators"
    hass.auth.async_get_user.assert_awaited_once_with("person")


def test_unknown_settings_report_public_names_only():
    with pytest.raises(
        HomeAssistantError, match=r"^Unknown settings: obsolete, unsupported$"
    ):
        management_ui._validate_settings({"unsupported": True, "obsolete": False})


async def test_disabled_rule_skips_dependency_lookup_but_still_checks_condition_shape(
    hass, monkeypatch
):
    from unittest.mock import AsyncMock

    from homeassistant.helpers import condition

    validate = AsyncMock()
    monkeypatch.setattr(condition, "async_validate_condition_config", validate)
    rule = {
        "enabled": False,
        "conditions": [
            {"condition": "state", "entity_id": "light.missing", "state": "on"}
        ],
    }
    assert (
        await management_ui._validate_request_rule_conditions(
            hass, rule, validate_dependencies=False
        )
        == []
    )
    rule["conditions"] = [{"condition": "state"}]
    with pytest.raises(HomeAssistantError, match="Invalid Only when condition"):
        await management_ui._validate_request_rule_conditions(
            hass, rule, validate_dependencies=False
        )
    validate.assert_not_awaited()


async def test_disabled_rule_device_without_platform_schema_still_uses_ha_validation(
    hass, monkeypatch
):
    from unittest.mock import AsyncMock

    from homeassistant.components import device_automation
    from homeassistant.helpers import condition

    platform = AsyncMock(return_value=SimpleNamespace())
    validate = AsyncMock()
    monkeypatch.setattr(
        device_automation, "async_get_device_automation_platform", platform
    )
    monkeypatch.setattr(condition, "async_validate_condition_config", validate)
    rule = {
        "enabled": False,
        "conditions": [
            {
                "condition": "device",
                "device_id": "a" * 32,
                "domain": "light",
                "type": "is_on",
                "entity_id": "light.hall",
            }
        ],
    }
    assert await management_ui._validate_request_rule_conditions(hass, rule) == []
    platform.assert_awaited_once()
    validate.assert_awaited_once()
