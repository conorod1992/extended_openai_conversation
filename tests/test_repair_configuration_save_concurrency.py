"""Repair settings saves must reject edits made during validation."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import management_ui as ui
from homeassistant.exceptions import HomeAssistantError
from tests.test_group_assignment_transitions import (
    duplicate_assignment_agent as duplicate_assignment_agent,
)
from tests.test_group_repair_command_contracts import message


@pytest.mark.parametrize("with_revision", [False, True])
async def test_repair_configuration_save_rechecks_revision_after_validation(
    duplicate_assignment_agent, monkeypatch, with_revision
):
    hass, entry, subentry = duplicate_assignment_agent
    latest = None

    async def concurrent_validation(*_args, **_kwargs):
        nonlocal latest
        subentry.data = {
            **subentry.data,
            "prompt": "Newest prompt",
            "function_groups": [
                *subentry.data["function_groups"],
                {"id": "new-raw-group", "opaque": True},
            ],
        }
        latest = deepcopy(subentry.data)

    monkeypatch.setattr(
        ui, "_async_validate_configuration_request", concurrent_validation
    )
    command = message(
        entry,
        subentry,
        "function_repair",
        "configuration_save",
        config={"prompt": "Stale prompt"},
    )
    if not with_revision:
        command.pop("revision")
    with pytest.raises(HomeAssistantError, match="changed"):
        await ui.async_management_command(hass, "admin", True, command)
    assert subentry.data == latest
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("action", ["configuration_validate", "configuration_save"])
@pytest.mark.parametrize("field", ["shortcut_creators", "voice_default_user_id"])
async def test_repair_rejects_nonexistent_account(
    duplicate_assignment_agent, monkeypatch, field, action
):
    """Repair must validate HA accounts even when other settings are damaged."""
    from unittest.mock import AsyncMock

    hass, entry, subentry = duplicate_assignment_agent
    monkeypatch.setattr(ui, "_async_validate_configuration_request", AsyncMock())
    hass.auth.async_get_user.return_value = None
    unknown = "a" * 32
    config = (
        {
            "shortcut_creation": "selected",
            "shortcut_creation_mode": "on_request",
            field: [unknown],
        }
        if field == "shortcut_creators"
        else {field: unknown}
    )
    before = deepcopy(subentry.data)
    result = await ui.async_management_command(
        hass,
        "admin",
        True,
        message(entry, subentry, "function_repair", action, config=config),
    )
    assert result["valid"] is False
    assert "active Home Assistant user" in result["errors"][field]
    assert before == subentry.data
    hass.config_entries.async_update_subentry.assert_not_called()


async def test_repair_save_requires_explicit_guest_replacement(
    duplicate_assignment_agent, monkeypatch
):
    from unittest.mock import AsyncMock

    hass, entry, subentry = duplicate_assignment_agent
    monkeypatch.setattr(ui, "_async_validate_configuration_request", AsyncMock())
    subentry.data = {
        **subentry.data,
        "guest_policy_version": 2,
        "guest_excluded_entities": "broken",
    }
    before = deepcopy(subentry.data)
    command = message(
        entry,
        subentry,
        "function_repair",
        "configuration_save",
        config={"guest_excluded_entities": ["light.private"]},
    )
    with pytest.raises(HomeAssistantError, match="Review the Guest policy repair"):
        await ui.async_management_command(hass, "admin", True, command)
    assert before == subentry.data
    hass.config_entries.async_update_subentry.assert_not_called()
    accepted = await ui.async_management_command(
        hass, "admin", True, {**command, "confirm": True}
    )
    assert accepted["valid"] is True
    assert subentry.data == {**before, **command["config"]}


async def test_repair_readback_waits_for_in_progress_save(
    duplicate_assignment_agent, monkeypatch
):
    """A read after a lost response must not return the pre-save revision."""
    import asyncio

    hass, entry, subentry = duplicate_assignment_agent
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed_validation(*args, **kwargs):
        entered.set()
        await finish.wait()

    monkeypatch.setattr(ui, "_async_validate_configuration_request", delayed_validation)
    command = message(
        entry,
        subentry,
        "function_repair",
        "configuration_save",
        config={"prompt": "new prompt"},
    )
    async with asyncio.TaskGroup() as tasks:
        save = tasks.create_task(
            ui.async_management_command(hass, "admin", True, command)
        )
        try:
            await asyncio.wait_for(entered.wait(), 3)
            reads = [
                tasks.create_task(
                    ui.async_management_command(
                        hass, "admin", True, message(entry, subentry, section, action)
                    )
                )
                for section, action in (
                    ("configuration", "get"),
                    ("function_repair", "configuration_get"),
                )
            ]
            await asyncio.sleep(0)
            assert all(not task.done() for task in reads)
        finally:
            finish.set()
    for task in reads:
        assert (
            task.result()["revision"]
            == save.result()["revision"]
            != command["revision"]
        )
        assert task.result()["config"]["prompt"] == "new prompt"


async def test_repair_rejects_catalogue_change_during_validation(
    duplicate_assignment_agent, monkeypatch
):
    from custom_components.extended_openai_conversation_responses import (
        model_catalog_manager,
    )

    hass, entry, subentry = duplicate_assignment_agent
    initial = model_catalog_manager.catalog_generation()
    before = deepcopy(subentry.data)

    async def publish_during_validation(*_args):
        monkeypatch.setattr(
            model_catalog_manager, "catalog_generation", lambda: initial + 1
        )

    monkeypatch.setattr(
        ui, "_async_validate_configuration_request", publish_during_validation
    )
    with pytest.raises(HomeAssistantError, match="Model data changed"):
        await ui.async_management_command(
            hass,
            "admin",
            True,
            message(
                entry,
                subentry,
                "function_repair",
                "configuration_save",
                config={"max_tokens": 777},
            ),
        )
    assert subentry.data == before
    hass.config_entries.async_update_subentry.assert_not_called()


async def test_repair_preview_and_save_agree_on_azure_model_and_caller(
    duplicate_assignment_agent, monkeypatch
):
    """The deployment name cannot stand in for the Azure model at preview."""
    hass, entry, subentry = duplicate_assignment_agent
    entry.data = {"api_provider": "azure"}
    subentry.data = {
        **subentry.data,
        "chat_model": "local-deployment",
        "azure_model": "gpt-5.6",
        "api_mode": "responses",
        "reasoning_effort": "low",
    }
    callers = []

    async def capacity_snapshot(_hass, config, user_id):
        callers.append(user_id)
        return None

    monkeypatch.setattr(ui, "_async_capacity_ha_snapshot", capacity_snapshot)
    expected = ui.model_capabilities("gpt-5.6", provider="azure")
    for action in ("configuration_validate", "configuration_save"):
        result = await ui.async_management_command(
            hass,
            "authenticated-editor",
            True,
            message(
                entry, subentry, "function_repair", action, config={"max_tokens": 780}
            ),
        )
        assert result["valid"], result.get("errors")
        assert result["model_capabilities"] == expected
        assert result["config"]["chat_model"] == "local-deployment"
    assert callers == ["authenticated-editor", "authenticated-editor"]
