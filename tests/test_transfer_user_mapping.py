"""Portable restore ownership mapping regressions."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import backup, transfer
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ArchiveSession,
)
from custom_components.extended_openai_conversation_responses.memory import MemoryRecord
from custom_components.extended_openai_conversation_responses.shortcut_policy import (
    shortcut_creator_ids,
    shortcut_grant_summary,
)
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemoryRecord,
)


class _Auth:
    def __init__(self, users):
        self._users = list(users)

    async def async_get_users(self):
        return list(self._users)


@pytest.mark.parametrize("same_install", [True, False])
async def test_restore_maps_selected_shortcut_creators_by_user_id(same_install):
    configuration = {"shortcut_creation": "selected", "shortcut_creators": ["source-a"]}
    prepared = replace(
        _prepared(), config=configuration, raw_configuration=configuration
    )
    selected = [transfer.SECTION_CONFIGURATION]
    target_id = "source-a" if same_install else "destination-a"
    hass = SimpleNamespace(
        auth=_Auth([SimpleNamespace(id=target_id, name="Same name", is_active=True)])
    )
    plan = await transfer.async_user_scope_mapping_plan(hass, prepared, selected)
    assert plan["missing_source_user_ids"] == ([] if same_install else ["source-a"])
    if not same_install:
        unresolved = transfer.apply_user_scope_mappings(
            prepared, selected, plan["resolved"]
        )
        assert unresolved.config["shortcut_creators"] == []
        assert unresolved.config["shortcut_creation"] == "selected"
        plan = await transfer.async_user_scope_mapping_plan(
            hass, prepared, selected, {"source-a": target_id}
        )
    mapped = transfer.apply_user_scope_mappings(prepared, selected, plan["resolved"])
    assert mapped.config["shortcut_creators"] == [target_id]
    assert mapped.raw_configuration["shortcut_creators"] == [target_id]


@pytest.mark.parametrize("policy", ["off", "admins", "anyone", "selected"])
@pytest.mark.parametrize("same_install", [True, False])
async def test_restore_keeps_dormant_shortcut_selection_without_activating_it(
    policy, same_install
):
    config = {"shortcut_creation": policy, "shortcut_creators": ["source-a"]}
    if policy == "selected":
        config["shortcut_creation_mode"] = "disabled"
    prepared = replace(_prepared(), config=config, raw_configuration=config)
    selected = [transfer.SECTION_CONFIGURATION]
    target_id = "source-a" if same_install else "destination-a"
    hass = SimpleNamespace(
        auth=_Auth([
            SimpleNamespace(id=target_id, name="A", is_active=True),
            SimpleNamespace(id="inactive", name="A", is_active=False),
        ])
    )
    assert transfer.transfer_user_scope_ids(prepared, selected) == {"source-a"}
    assert not transfer.transfer_user_scope_ids(prepared, [])
    plan = await transfer.async_user_scope_mapping_plan(hass, prepared, selected)
    assert plan["missing_source_user_ids"] == ([] if same_install else ["source-a"])
    if not same_install:
        with pytest.raises(backup.BackupError, match="unavailable"):
            await transfer.async_user_scope_mapping_plan(
                hass, prepared, selected, {"source-a": "inactive"}
            )
        plan = await transfer.async_user_scope_mapping_plan(
            hass, prepared, selected, {"source-a": target_id}
        )
    mapped = await transfer.async_apply_user_scope_mappings(
        prepared, selected, plan["resolved"]
    )
    assert mapped.reassigned_user_ids == (set() if same_install else {target_id})
    for saved in (mapped.config, mapped.raw_configuration):
        assert saved == {**config, "shortcut_creators": [target_id]}
        assert not shortcut_creator_ids(saved)
        assert shortcut_grant_summary(saved)["selected_users"] == 0
        if policy == "selected":
            assert shortcut_grant_summary(saved)["policy"] == "off"
        assert shortcut_creator_ids(
            {
                **saved,
                "shortcut_creation": "selected",
                "shortcut_creation_mode": "on_request",
            }
        ) == {target_id}


def test_malformed_voice_owner_values_are_never_rebound_during_restore():
    configuration = {
        "voice_default_user_id": " user:alice",
        "voice_device_mappings": {
            "padded-owner": "alice ",
            "padded-prefix": "user: alice",
            "double-prefix": "user:user:alice",
            "": "alice",
            "valid": "alice",
            "shared-device": "shared",
        },
    }
    assert transfer._configured_voice_owner_ids(configuration) == {"alice"}
    mapped = transfer._map_configuration_users(configuration, {"alice": "shared"})
    assert mapped["voice_default_user_id"] == " user:alice"
    assert mapped["voice_device_mappings"] == {
        **configuration["voice_device_mappings"],
        "valid": "user:shared",
    }


async def test_old_configuration_backup_defaults_to_shortcut_creation_off():
    snapshot = backup.recoverable_configuration_snapshot({"functions": []})
    assert snapshot["shortcut_creation"] == "off"
    assert snapshot["shortcut_creation_mode"] == "disabled"
    assert snapshot["repeat_last_response"] is True
    assert snapshot["shortcut_creators"] == []
    assert not snapshot["shortcut_creation_in_guest_mode"]


async def test_restore_preserves_legacy_voice_fallback_and_rejects_invalid_default_types(hass):
    legacy = {
        "voice_unmapped_policy": "device_mapping",
        "voice_default_user_id": " user:alice ",
    }
    snapshot = backup.recoverable_configuration_snapshot(legacy)
    assert {key: snapshot[key] for key in legacy} == legacy
    with pytest.raises(AgentConfigError, match="voice_default_user_id"):
        backup.recoverable_configuration_snapshot(
            {**legacy, "voice_default_user_id": True}
        )


def _prepared() -> transfer.PreparedTransfer:
    stamp = "2026-10-04T12:00:00+00:00"
    return transfer.PreparedTransfer(
        source_kind="custom_backup",
        mode="custom",
        title="Jarvis",
        available_sections=frozenset(
            {
                transfer.SECTION_CONFIGURATION,
                transfer.SECTION_PERSISTENT_MEMORY,
                transfer.SECTION_TEMPORARY_MEMORY,
                transfer.SECTION_CONVERSATION_ARCHIVE,
            }
        ),
        created_at=stamp,
        integration_version="7.0.0",
        config={
            "voice_default_user_id": "source-a",
            "voice_device_mappings": {
                "device-one": "user:source-a",
                "device-two": "shared:household",
            },
        },
        raw_configuration={
            "voice_default_user_id": "source-a",
            "voice_device_mappings": {
                "device-one": "user:source-a",
                "device-two": "shared:household",
            },
        },
        memories=[
            MemoryRecord(
                memory_id="memory-1",
                user_id="source-a",
                content="Personal fact",
                category="general",
                source="explicit",
                created_at=stamp,
                updated_at=stamp,
            )
        ],
        temporary_memories=[
            TemporaryMemoryRecord(
                memory_id="temporary-1",
                scope_id="user:source-a",
                content="Short-lived fact",
                category="general",
                source="manual",
                expires_at="2026-10-05T12:00:00+00:00",
                created_at=stamp,
                updated_at=stamp,
                owner_scope_id="user:source-a",
            )
        ],
        archive_sessions=[
            ArchiveSession(
                session_id="session-1",
                home_assistant_conversation_id="conversation-1",
                agent_subentry_id="agent-1",
                scope_id="user:source-a",
                scope_type="user",
                scope_source="authenticated_user",
                source_device_id=None,
                started_at=stamp,
                last_message_at=stamp,
                title="Conversation",
                turn_count=0,
                retention_state="retained",
                last_activity_at=stamp,
            )
        ],
    )


async def test_restore_requires_mapping_for_source_user_missing_on_destination() -> (
    None
):
    hass = SimpleNamespace(
        auth=_Auth([SimpleNamespace(id="destination-a", name="Destination user", is_active=True)])
    )
    prepared = _prepared()
    selected = prepared.available_sections

    plan = await transfer.async_user_scope_mapping_plan(hass, prepared, selected)

    assert plan["required_source_user_ids"] == ["source-a"]
    assert plan["missing_source_user_ids"] == ["source-a"]
    assert plan["resolved"] == {}
    assert plan["destination_users"] == [
        {"user_id": "destination-a", "name": "Destination user"}
    ]


@pytest.mark.parametrize("recipient", ["one", "two"])
async def test_restore_identifies_same_name_recipients_through_preview(recipient):
    users = [SimpleNamespace(id=key, name="Sam", is_active=True) for key in ("one", "two")]
    hass = SimpleNamespace(auth=_Auth(users))
    prepared = _prepared()
    sections = [transfer.SECTION_PERSISTENT_MEMORY]
    supplied = {"source-a": recipient}
    plan = await transfer.async_user_scope_mapping_plan(hass, prepared, sections, supplied)
    assert plan["destination_users"] == [
        {"user_id": key, "name": f"Sam — HA user ID {key}"} for key in ("one", "two")
    ]
    assert plan["assignment_summary"] == f"Source user source-a → Sam (HA user ID {recipient})."
    users[0].name = "Sally"
    refreshed = await transfer.async_user_scope_mapping_plan(hass, prepared, sections, supplied)
    assert refreshed["resolved"] == supplied
    assert f"HA user ID {recipient}" in refreshed["assignment_summary"]
    assert {row["name"] for row in refreshed["destination_users"]} == {"Sam", "Sally"}


async def test_restore_uses_same_user_id_without_prompting_for_mapping() -> None:
    hass = SimpleNamespace(
        auth=_Auth([SimpleNamespace(id="source-a", name="Same user", is_active=True)])
    )

    plan = await transfer.async_user_scope_mapping_plan(
        hass, _prepared(), _prepared().available_sections
    )

    assert plan["required_source_user_ids"] == []
    assert plan["missing_source_user_ids"] == []
    assert plan["resolved"] == {"source-a": "source-a"}


async def test_system_account_is_not_a_configured_voice_owner() -> None:
    hass = SimpleNamespace(
        auth=_Auth(
            [
                SimpleNamespace(id="source-a", name="System", system_generated=True),
                SimpleNamespace(id="destination-a", name="Person", is_active=True),
            ]
        )
    )
    prepared = _prepared()
    plan = await transfer.async_user_scope_mapping_plan(
        hass, prepared, prepared.available_sections
    )
    assert plan["missing_source_user_ids"] == ["source-a"]
    assert plan["ineligible_voice_destination_user_ids"] == ["source-a"]
    with pytest.raises(backup.BackupError, match="unavailable for Voice Identity"):
        await transfer.async_user_scope_mapping_plan(
            hass, prepared, prepared.available_sections, {"source-a": "source-a"}
        )
    plan = await transfer.async_user_scope_mapping_plan(
        hass, prepared, [transfer.SECTION_PERSISTENT_MEMORY]
    )
    assert plan["resolved"] == {"source-a": "source-a"}


async def test_restore_mapping_rewrites_every_selected_user_owned_surface() -> None:
    prepared = _prepared()

    mapped = transfer.apply_user_scope_mappings(
        prepared,
        prepared.available_sections,
        {"source-a": "destination-a"},
    )

    assert mapped.config["voice_default_user_id"] == "destination-a"
    assert mapped.config["voice_device_mappings"]["device-one"] == "user:destination-a"
    assert mapped.raw_configuration["voice_default_user_id"] == "destination-a"
    assert mapped.memories[0].user_id == "destination-a"
    assert mapped.temporary_memories[0].owner_scope_id == "user:destination-a"
    assert mapped.temporary_memories[0].scope_id == "user:destination-a"
    assert mapped.archive_sessions[0].scope_id == "user:destination-a"

    # The parsed upload remains immutable so another preview can choose a different
    # destination without inheriting the previous preview's mapping.
    assert prepared.config["voice_default_user_id"] == "source-a"
    assert prepared.memories[0].user_id == "source-a"


async def test_restore_mapping_rejects_unknown_destination_user() -> None:
    hass = SimpleNamespace(
        auth=_Auth([SimpleNamespace(id="destination-a", name="Destination user", is_active=True)])
    )

    with pytest.raises(backup.BackupError, match="does not exist"):
        await transfer.async_user_scope_mapping_plan(
            hass,
            _prepared(),
            _prepared().available_sections,
            {"source-a": "missing-user"},
        )


@pytest.mark.parametrize(
    "ineligible", [{"is_active": False}, {"system_generated": True}]
)
async def test_personal_data_cannot_be_explicitly_mapped_to_ineligible_account(
    ineligible,
):
    hass = SimpleNamespace(
        auth=_Auth(
            [
                SimpleNamespace(id="blocked", name="Blocked", **ineligible),
                SimpleNamespace(id="active", name="Active", is_active=True),
            ]
        )
    )
    selected = [transfer.SECTION_PERSISTENT_MEMORY]
    plan = await transfer.async_user_scope_mapping_plan(hass, _prepared(), selected)
    assert plan["destination_users"] == [{"user_id": "active", "name": "Active"}]
    with pytest.raises(
        backup.BackupError, match="unavailable for personal data ownership"
    ):
        await transfer.async_user_scope_mapping_plan(
            hass, _prepared(), selected, {"source-a": "blocked"}
        )


async def test_ownership_merge_counts_distinct_personal_data_sources_even_with_same_id_destination():
    hass = SimpleNamespace(
        auth=_Auth([SimpleNamespace(id="source-a", name="Existing owner", is_active=True)])
    )
    prepared = _prepared()
    prepared.temporary_memories = [
        replace(
            prepared.temporary_memories[0],
            owner_scope_id="user:source-b",
            scope_id="user:source-b",
        )
    ]
    plan = await transfer.async_user_scope_mapping_plan(
        hass, prepared, prepared.available_sections, {"source-b": "source-a"}
    )
    assert plan["resolved"] == {"source-a": "source-a", "source-b": "source-a"}
    assert plan["merged_personal_data_destinations"] == 1
    no_merge = await transfer.async_user_scope_mapping_plan(
        hass,
        prepared,
        [transfer.SECTION_CONFIGURATION, transfer.SECTION_TEMPORARY_MEMORY],
        {"source-b": "source-a"},
    )
    assert "merged_personal_data_destinations" not in no_merge
