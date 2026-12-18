"""Exercise credential recovery without sending live provider requests."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_test,
    provider_credentials,
    restore_recovery,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError


def test_connection_validation_rejects_non_object():
    with pytest.raises(HomeAssistantError, match="connection must be an object"):
        provider_credentials.validate_provider_connection(["bad"])


def test_legacy_apim_provider_marker_requires_an_explicit_boolean():
    connection = {
        "api_provider": "openai",
        "base_url": "https://example.azure-api.net/custom/v1",
        "api_key": "test-key",
        "api_version": "2025-01-01",
    }
    assert provider_credentials.validate_provider_connection(connection) == "azure"
    with pytest.raises(HomeAssistantError, match="APIM choice must be a boolean"):
        provider_credentials.validate_provider_connection(
            {**connection, "explicit_openai_apim": "false"}
        )
    assert (
        provider_credentials.validate_provider_connection(
            {**connection, "explicit_openai_apim": True}
        )
        == "openai"
    )


@pytest.mark.parametrize("connection", [{}, ["bad"]])
async def test_confirmed_private_restore_requires_provider_settings(hass, connection):
    with pytest.raises(HomeAssistantError, match="no provider connection"):
        await provider_credentials.async_restore_private_provider_connection(
            hass, SimpleNamespace(data={}), connection, {}, confirmed=True
        )
    hass.config_entries.async_update_entry.assert_not_called()


async def test_provider_restore_verifies_disk_owner_and_exact_connection(
    hass, monkeypatch
):
    entry = SimpleNamespace(
        entry_id="provider", data={"api_key": "old"}, state=ConfigEntryState.LOADED
    )
    connection = {"api_key": "fixture"}
    hass.config_entries.async_update_entry.return_value = True
    reload = Mock()
    monkeypatch.setattr(
        provider_credentials, "request_provider_reload_after_update", reload
    )

    async def persist(actual_hass, matches, _error):
        assert actual_hass is hass
        assert not matches([])
        assert not matches({"entries": {}})
        assert not matches(
            {"entries": [None, {"entry_id": "elsewhere", "data": connection}]}
        )
        assert not matches(
            {"entries": [{"entry_id": entry.entry_id, "data": {"api_key": "old"}}]}
        )
        assert matches(
            {"entries": [{"entry_id": entry.entry_id, "data": dict(connection)}]}
        )
        reload.assert_not_called()

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", persist)
    await provider_credentials.async_restore_private_provider_connection(
        hass, entry, connection, dict(entry.data), confirmed=True
    )
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, data=connection
    )
    reload.assert_called_once_with(
        hass, entry, ConfigEntryState.LOADED, changed=True, retry_unchanged=True
    )


async def test_agent_diagnostic_refuses_provider_under_restore(hass):
    entry = SimpleNamespace(entry_id="provider")
    hass.data[provider_credentials.PROVIDER_RESTORE_OWNERS] = {"provider": "agent"}
    report = await agent_test.async_test_agent(hass, entry, None)
    assert report.status == "Failed"
    assert report.checks[0].name == "Authentication"
    assert "backup restore recovery" in report.checks[0].message
