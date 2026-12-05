"""Verify restart recovery only touches the categories and provider it owns."""

from datetime import UTC, datetime
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    knowledge,
    memory,
    restore_recovery,
    transfer,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.provider_credentials import (
    PROVIDER_RESTORE_UNREADABLE,
)
from tests.test_restore_recovery import MemoryJournalStore, _states
from tests.test_transfer import _portable_document


async def test_single_category_recovery_never_loads_unselected_persistent_memory(
    hass, monkeypatch
):
    target, _ = _states()
    target.journaled_sections = frozenset({"knowledge"})
    resolved = object()
    managers = AsyncMock(
        side_effect=[ValueError("rejected destination category"), resolved]
    )
    monkeypatch.setattr(restore_recovery, "_durable_managers", managers)
    persisted = AsyncMock()
    monkeypatch.setattr(
        knowledge,
        "async_get_knowledge",
        AsyncMock(side_effect=ValueError("damaged catalogue")),
    )
    monkeypatch.setattr(
        knowledge,
        "HomeAssistantKnowledgeStorage",
        Mock(return_value=SimpleNamespace(async_save=persisted)),
    )
    get_memory = AsyncMock()
    monkeypatch.setattr(memory, "async_get_memory", get_memory)
    async with get_agent_maintenance_gate(hass, "entry", "agent").exclusive():
        assert (
            await restore_recovery._recovery_managers(hass, "entry", "agent", target)
            is resolved
        )
    persisted.assert_awaited_once()
    assert len(persisted.await_args.args[0]["sources"]) == len(target.knowledge)
    assert managers.await_count == 2
    assert all(
        call.kwargs == {"include_usage": False, "sections": frozenset({"knowledge"})}
        for call in managers.await_args_list
    )
    get_memory.assert_not_awaited()


async def test_successful_journal_read_clears_only_its_unreadable_owner(hass):
    unreadable = {"entry": {"one", "two"}, "different": {"three"}}
    hass.data[PROVIDER_RESTORE_UNREADABLE] = unreadable
    store = MemoryJournalStore()
    assert (
        await restore_recovery._async_read_restore_journal(hass, "entry", "one", store)
        is None
    )
    assert unreadable == {"entry": {"two"}, "different": {"three"}}


async def test_invalid_archive_session_without_ha_id_does_not_bind_live_ownership(
    hass, monkeypatch
):
    current, target = _states()
    current.archive_active = {"scope": "retained-session"}
    current.archive_sessions = [
        SimpleNamespace(
            session_id="retained-session",
            retention_state="private",
            home_assistant_conversation_id=None,
        )
    ]
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: None)
    assert (
        await restore_recovery._async_destination_archive_liveness(
            hass, "entry", "agent", current, target
        )
        == frozenset()
    )


@pytest.mark.parametrize(
    ("version", "mode"),
    [
        (transfer.PRIVATE_TRANSFER_VERSION, "setup"),
        (transfer.LEGACY_SHARING_EXPORT_VERSION, "custom"),
    ],
)
def test_transfer_versions_require_the_matching_export_mode(version, mode):
    document = {**_portable_document(), "version": version, "mode": mode}
    with pytest.raises(backup.BackupError, match="unsupported format version"):
        transfer.inspect_transfer(document, "agent")


def test_private_transfer_rejects_bad_wire_encoding_before_restore():
    document = {
        **_portable_document(),
        "version": transfer.PRIVATE_TRANSFER_VERSION,
        "provider_connection": {"unexpected": True},
    }
    with pytest.raises(backup.BackupError, match="private backup encoding is invalid"):
        transfer.inspect_transfer(document, "agent")


def test_read_only_transfer_mapping_and_prepared_transfer_agree():
    document = _portable_document()
    expected = transfer.inspect_transfer(document, "agent")
    prepared = transfer.inspect_transfer(MappingProxyType(document), "agent")
    assert prepared == expected
    assert transfer.inspect_transfer(prepared, "agent") is prepared


def test_archive_retention_clears_reference_to_expired_imported_session(monkeypatch):
    target, _ = _states()
    target.archive_sessions = [
        SimpleNamespace(session_id="expired"),
        SimpleNamespace(session_id="remaining"),
    ]
    target.archive_turns = [
        SimpleNamespace(session_id="expired"),
        SimpleNamespace(session_id="remaining"),
    ]
    target.archive_active = {"scope-a": "expired", "scope-b": "remaining"}
    monkeypatch.setattr(
        transfer, "archive_sessions_past_retention", Mock(return_value={"expired"})
    )
    result = transfer._apply_archive_restore_retention(
        target, now=datetime(2026, 12, 1, tzinfo=UTC)
    )
    assert target.archive_active == {"scope-b": "remaining"}
    assert len(target.archive_sessions) == len(target.archive_turns) == 1
    assert result["archive_retention"]["expired_sessions"] == 1
