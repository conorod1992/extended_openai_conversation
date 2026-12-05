"""Check orphaned assistant cleanup keeps recovery ownership until it can settle."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from custom_components.extended_openai_conversation_responses import (
    agent_deletion,
    provider_credentials,
    restore_recovery,
)
from homeassistant.config_entries import ConfigEntryChange


def test_provider_store_scan_ignores_names_with_incomplete_owners(hass, tmp_path):
    directory = tmp_path / ".storage"
    directory.mkdir()
    prefix = agent_deletion.AGENT_STORAGE_PREFIXES[0]
    for suffix in (
        "valid.owner",
        "no-subentry",
        ".missing-provider",
        "empty-subentry.",
    ):
        (directory / f"{prefix}.{suffix}").touch()
    assert agent_deletion._stored_provider_ids(hass) == {"valid"}


async def test_deletion_observer_ignores_other_domains_and_nonremoval_changes(
    hass, monkeypatch
):
    connect = Mock()
    retry = AsyncMock()
    monkeypatch.setattr(agent_deletion, "async_dispatcher_connect", connect)
    monkeypatch.setattr(agent_deletion, "async_reconcile_with_retry", retry)
    agent_deletion.async_setup_agent_deletion(hass)
    callback = connect.call_args.args[2]
    await callback(ConfigEntryChange.UPDATED, SimpleNamespace(domain="different"))
    await callback(
        ConfigEntryChange.ADDED, SimpleNamespace(domain=agent_deletion.DOMAIN)
    )
    retry.assert_not_awaited()
    await callback(
        ConfigEntryChange.REMOVED, SimpleNamespace(domain=agent_deletion.DOMAIN)
    )
    retry.assert_awaited_once_with(hass)


async def test_provider_recovery_failure_defers_private_agent_store_cleanup(
    hass, monkeypatch, tmp_path
):
    directory = tmp_path / ".storage"
    directory.mkdir()
    store = directory / f"{agent_deletion.AGENT_STORAGE_PREFIXES[0]}.provider.deleted"
    store.write_text("retained until provider recovery")
    entry = SimpleNamespace(entry_id="provider", subentries={})
    hass.config_entries.async_get_entry.return_value = entry
    owner = {"provider": "deleted"}
    hass.data[provider_credentials.PROVIDER_RESTORE_OWNERS] = owner
    unsettled = AsyncMock(side_effect=OSError("cannot read provider journal"))
    retry = Mock()
    monkeypatch.setattr(
        restore_recovery, "async_settle_deleted_agent_provider", unsettled
    )
    monkeypatch.setattr(agent_deletion, "_schedule_cleanup_retry", retry)

    await agent_deletion.async_delete_removed_subentries(hass, entry)

    unsettled.assert_awaited_once_with(hass, entry, "deleted")
    retry.assert_called_once_with(hass)
    assert owner == {"provider": "deleted"}
    assert store.read_text() == "retained until provider recovery"
    assert hass.data[agent_deletion.KNOWN_AGENTS]["provider"] == {"deleted"}


async def test_storage_discovery_skips_agent_that_returns_during_previous_delete(
    hass, monkeypatch
):
    entry = SimpleNamespace(entry_id="provider", subentries={})
    hass.data[agent_deletion.KNOWN_AGENTS] = {"provider": {"first", "second"}}
    prefix = agent_deletion.AGENT_STORAGE_PREFIXES[-1]
    monkeypatch.setattr(
        agent_deletion, "_storage_names", lambda *_: [f"{prefix}.provider.", "stray"]
    )
    deleted = []

    async def erase(_hass, _entry, key):
        deleted.append(key)
        other = ({"first", "second"} - {key}).pop()
        entry.subentries[other] = object()
        return True

    monkeypatch.setattr(agent_deletion, "_async_delete_discovered_agent", erase)
    await agent_deletion.async_delete_removed_subentries(hass, entry)
    assert len(deleted) == 1
    assert deleted[0] not in entry.subentries
    assert hass.data[agent_deletion.KNOWN_AGENTS]["provider"] == set(entry.subentries)
