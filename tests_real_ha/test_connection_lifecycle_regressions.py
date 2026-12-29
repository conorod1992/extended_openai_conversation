"""Check startup, disable and recovery behaviour against Home Assistant."""

from unittest.mock import Mock, patch

import pytest

from custom_components.extended_openai_conversation_responses import (
    migration_repairs as mr,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED


@pytest.mark.parametrize("unload_first", [False, True])
async def test_reference_listener_removed_once(hass, caplog, unload_first):
    entry = Mock(spec=mr.ConfigEntry)
    cleanups = []
    entry.async_on_unload.side_effect = cleanups.append
    with patch.object(mr, "review_references") as review:
        with patch.object(hass, "is_running", False):
            mr.watch_references(hass, entry)
        if unload_first:
            for cleanup in cleanups:
                cleanup()
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
        await hass.async_block_till_done()
        if not unload_first:
            for cleanup in cleanups:
                cleanup()
        assert review.call_count == int(not unload_first)
    assert "Unable to remove unknown job listener" not in caplog.text


async def test_setup_header_rejection_has_entry_scoped_repair(hass):
    import httpx
    from openai import AuthenticationError
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.extended_openai_conversation_responses import provider_errors
    from custom_components.extended_openai_conversation_responses.const import (
        CONFIG_ENTRY_VERSION,
    )
    from homeassistant.config_entries import ConfigEntryDisabler
    from homeassistant.helpers import issue_registry as ir

    entry = MockConfigEntry(
        domain=mr.DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data={
            "api_key": "fallback",
            "custom_http_headers": {
                "origin": "https://api.openai.com",
                "override": True,
                "headers": {"Authorization": "rejected-value"},
            },
        },
    )
    entry.add_to_hass(hass)
    error = AuthenticationError(
        "unauthorized",
        response=httpx.Response(
            401, request=httpx.Request("GET", "https://api.openai.com")
        ),
        body=None,
    )
    with patch(f"{mr.__package__}.get_authenticated_client", side_effect=error):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    registry = ir.async_get(hass)
    issue = registry.async_get_issue(mr.DOMAIN, f"header_auth_{entry.entry_id}")
    assert issue is not None
    if hasattr(registry, "async_is_hidden"):
        assert not registry.async_is_hidden(issue)
    assert "rejected-value" not in repr(issue.translation_placeholders)
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    if hasattr(registry, "async_is_hidden"):
        assert registry.async_is_hidden(issue)
    else:
        assert registry.async_get_issue(mr.DOMAIN, issue.issue_id) is None

    # A provider request can finish after the connection was disabled or removed.
    provider_errors.forget_provider_authentication_rejection(hass, entry)
    assert not provider_errors.request_reauthentication(hass, entry, error)
    assert registry.async_get_issue(mr.DOMAIN, issue.issue_id) is None
    assert not provider_errors.provider_authentication_rejected(hass, entry)

    # Remove an enabled entry so the registry identity check stands on its own.
    with patch(f"{mr.__package__}.get_authenticated_client", side_effect=error):
        await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        await hass.async_block_till_done()
    assert provider_errors.provider_authentication_rejected(hass, entry)
    # A gateway-side repair can make the very same headers valid again.
    from custom_components.extended_openai_conversation_responses import custom_headers

    async def accept(request):
        assert request.headers["authorization"] == "rejected-value"
        return httpx.Response(200, json={"object": "list", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(accept)) as pool:
        with patch.object(
            custom_headers, "create_async_httpx_client", return_value=pool
        ):
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
            assert registry.async_get_issue(mr.DOMAIN, issue.issue_id) is None
            assert not provider_errors.provider_authentication_rejected(hass, entry)
            assert provider_errors.request_reauthentication(hass, entry, error)
            await hass.config_entries.async_remove(entry.entry_id)
    assert entry.disabled_by is None
    assert not provider_errors.request_reauthentication(hass, entry, error)
    assert registry.async_get_issue(mr.DOMAIN, issue.issue_id) is None
    assert not provider_errors.provider_authentication_rejected(hass, entry)


async def test_migration_warning_follows_disable_and_reenable(hass):
    from homeassistant.config_entries import ConfigEntryDisabler
    from homeassistant.helpers import issue_registry as ir
    from tests_real_ha.test_backup_transfer_protocol import _entry, _setup_entry

    entry = _entry()
    registry = ir.async_get(hass)
    issue_id = f"reselect_mcp_{entry.entry_id}"
    with patch.object(mr, "replaced_tools", return_value=["Kitchen / light"]):
        await _setup_entry(hass, entry)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert registry.async_get_issue(mr.DOMAIN, issue_id) is not None
        await hass.config_entries.async_set_disabled_by(
            entry.entry_id, ConfigEntryDisabler.USER
        )
        await hass.async_block_till_done(wait_background_tasks=True)
        issue = registry.async_get_issue(mr.DOMAIN, issue_id)
        assert issue is None or registry.async_is_hidden(issue)
        await hass.config_entries.async_set_disabled_by(entry.entry_id, None)
        await hass.async_block_till_done(wait_background_tasks=True)
        issue = registry.async_get_issue(mr.DOMAIN, issue_id)
        assert issue is not None
        if hasattr(registry, "async_is_hidden"):
            assert not registry.async_is_hidden(issue)
