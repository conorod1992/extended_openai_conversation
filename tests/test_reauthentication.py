"""Focused invalid-credential and reauthentication tests."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from openai import APIConnectionError, APIStatusError, AuthenticationError
import pytest

from custom_components.extended_openai_conversation_responses import async_setup_entry
from custom_components.extended_openai_conversation_responses.config_flow import (
    ExtendedOpenAIConversationConfigFlow,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_CUSTOM_HTTP_HEADERS,
    CONF_SKIP_AUTHENTICATION,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady


def _authentication_error() -> AuthenticationError:
    return AuthenticationError(
        "invalid", response=MagicMock(status_code=401, request=MagicMock()), body=None
    )


@pytest.mark.parametrize(
    "failure",
    [
        _authentication_error(),
        APIStatusError("unauthorized", response=MagicMock(status_code=401), body=None),
    ],
)
async def test_setup_invalid_credentials_requests_reauthentication(
    hass, monkeypatch, failure
) -> None:
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.agent_deletion.async_delete_removed_subentries",
        AsyncMock(),
    )
    entry = SimpleNamespace(
        data={CONF_API_KEY: "expired"}, entry_id="entry", runtime_data=None
    )
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.get_authenticated_client",
            AsyncMock(side_effect=failure),
        ),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await async_setup_entry(hass, entry)


@pytest.mark.parametrize("replaced_during_probe", [False, True])
async def test_setup_header_rejection_only_repairs_current_credentials(
    hass, monkeypatch, replaced_during_probe
):
    """A failed startup probe must not flag credentials saved while it was pending."""
    from custom_components.extended_openai_conversation_responses import provider_errors

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.agent_deletion.async_delete_removed_subentries",
        AsyncMock(),
    )
    entry = SimpleNamespace(
        title="Provider", entry_id="test", runtime_data=None, async_start_reauth=MagicMock(),
        data={
            CONF_API_KEY: "unused-fallback",
            CONF_CUSTOM_HTTP_HEADERS: {
                "origin": "https://api.openai.com",
                "override": True,
                "headers": {"Authorization": "expired-header"},
            },
        },
    )

    async def reject(**kwargs):
        if replaced_during_probe:
            original = entry.data[CONF_CUSTOM_HTTP_HEADERS]
            entry.data = {
                **entry.data,
                CONF_CUSTOM_HTTP_HEADERS: {**original, "headers": {"Authorization": "new-header"}},
            }
        raise _authentication_error()

    with (
        patch("custom_components.extended_openai_conversation_responses.get_authenticated_client", reject),
        patch("homeassistant.helpers.issue_registry.async_create_issue") as repair,
        pytest.raises(ConfigEntryError, match="Custom HTTP headers") as failure,
    ):
        await async_setup_entry(hass, entry)

    assert not isinstance(failure.value, ConfigEntryAuthFailed)
    entry.async_start_reauth.assert_not_called()
    if replaced_during_probe:
        repair.assert_not_called()
        assert not provider_errors.provider_authentication_rejected(hass, entry)
    else:
        repair.assert_called_once()
        assert repair.call_args.kwargs["translation_key"] == "header_auth"
        assert repair.call_args.kwargs["translation_placeholders"] == {"connection": entry.title}
        assert provider_errors.provider_authentication_rejected(hass, entry)


async def test_setup_transient_connection_failure_remains_not_ready(hass, monkeypatch) -> None:
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.agent_deletion.async_delete_removed_subentries",
        AsyncMock(),
    )
    entry = SimpleNamespace(
        data={CONF_API_KEY: "valid"}, entry_id="entry", runtime_data=None
    )
    with (
        patch(
            "custom_components.extended_openai_conversation_responses.get_authenticated_client",
            AsyncMock(side_effect=APIConnectionError(request=MagicMock())),
        ),
        pytest.raises(ConfigEntryNotReady),
    ):
        await async_setup_entry(hass, entry)


@pytest.mark.parametrize(
    ("state", "changed", "expect_schedule"),
    [
        (ConfigEntryState.LOADED, True, False),
        (ConfigEntryState.LOADED, False, True),
        (ConfigEntryState.SETUP_ERROR, True, True),
    ],
)
async def test_reauthentication_preserves_provider_and_selects_reload_owner(
    state, changed, expect_schedule
) -> None:
    entry = SimpleNamespace(
        data={
            CONF_API_KEY: "expired",
            CONF_API_PROVIDER: "azure",
            CONF_BASE_URL: "https://example.openai.azure.com",
            CONF_API_VERSION: "2025-01-01-preview",
            CONF_SKIP_AUTHENTICATION: False,
            "organization": "org",
        },
        state=state,
        entry_id="entry",
        disabled_by=None,
    )
    flow = SimpleNamespace(
        _reauth_entry=entry,
        _reauth_data=dict(entry.data),
        hass=MagicMock(),
        async_abort=MagicMock(return_value={"type": "abort"}),
        async_show_form=MagicMock(),
    )
    flow.hass.config_entries.async_get_entry.return_value = entry
    flow.hass.config_entries.async_update_entry.return_value = changed
    with patch(
        "custom_components.extended_openai_conversation_responses.config_flow.validate_input",
        AsyncMock(),
    ) as validate:
        result = await ExtendedOpenAIConversationConfigFlow.async_step_reauth_confirm(
            flow, {CONF_API_KEY: "replacement"}
        )

    updated = validate.await_args.args[1]
    assert updated[CONF_API_KEY] == "replacement"
    assert updated[CONF_API_PROVIDER] == "azure"
    assert updated[CONF_BASE_URL] == "https://example.openai.azure.com"
    assert updated[CONF_API_VERSION] == "2025-01-01-preview"
    assert updated[CONF_SKIP_AUTHENTICATION] is False
    flow.hass.config_entries.async_update_entry.assert_called_once_with(entry, data=updated)
    assert flow.hass.config_entries.async_schedule_reload.call_count == int(expect_schedule)
    flow.async_abort.assert_called_once_with(reason="reauth_successful")
    assert result == {"type": "abort"}
