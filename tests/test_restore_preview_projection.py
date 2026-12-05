"""Review freshness follows selected categories; commit still merges live state."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    backup_transfer as bt,
    transfer,
    voice_identity_runtime,
    usage,
)
from custom_components.extended_openai_conversation_responses.agent_config import AgentConfigError
from custom_components.extended_openai_conversation_responses.request_rules import RequestRules
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
)
from homeassistant.util import dt as dt_util
from tests.test_backup import _document
from tests.test_restore_recovery import _states
from tests.test_selective_restore_concurrency import RestoreHarness


async def test_restore_cannot_unmask_an_existing_satellite_owner(monkeypatch):
    tx = RestoreHarness(monkeypatch)
    satellite = "assist_satellite.kitchen"
    device = "registry-device"
    monkeypatch.setattr(
        voice_identity_runtime, "registered_satellite",
        lambda _, source: SimpleNamespace(device_id=device) if source == satellite else None,
    )
    tx.state.config["voice_device_mappings"] = {satellite: "user:alice", device: "unretained"}
    imported = replace(
        tx.imported,
        config={**tx.state.config, "voice_device_mappings": {satellite: "user:alice"}},
        available_sections=frozenset({transfer.SECTION_CONFIGURATION}),
    )
    with pytest.raises(AgentConfigError, match="re-enable"):
        await transfer.async_materialize_restore(
            tx.hass, tx.entry, tx.subentry, imported, current_snapshot=tx.state,
        )


@pytest.mark.parametrize("selection", ["wording", "rule_group", "defaults", "unselected"])
async def test_request_rule_restore_reports_and_replaces_authored_data(monkeypatch, selection):
    tx = RestoreHarness(monkeypatch)
    original = RequestRules.validate_backup_data({
        "wording_groups": [{"canonical": "garage", "alternatives": ["workshop"]}]
        if selection in {"wording", "unselected"} else [],
        "groups": [{"id": "evening", "name": "Evening"}]
        if selection in {"rule_group", "unselected"} else [],
        "defaults": {"word_forms": False} if selection in {"defaults", "unselected"} else {},
    })
    empty = RequestRules.validate_backup_data({})
    tx.state.request_rules = deepcopy(original)
    imported = replace(
        tx.imported, request_rules=empty,
        available_sections=frozenset({transfer.SECTION_KNOWLEDGE, transfer.SECTION_REQUEST_RULES}),
    )
    sections = [transfer.SECTION_KNOWLEDGE] if selection == "unselected" else [transfer.SECTION_REQUEST_RULES]
    target, preview = await transfer.async_materialize_restore(
        tx.hass, tx.entry, tx.subentry, imported,
        sections=sections, current_snapshot=tx.state,
    )
    impact = preview["replacement_impact"]
    if selection == "unselected":
        assert target.request_rules == original
        assert "request_rule_groups" not in preview
        assert "request_rule_defaults_changed" not in preview
        assert transfer.SECTION_REQUEST_RULES not in impact["cleared_sections"]
    else:
        assert target.request_rules == empty
        assert impact["current"]["request_rules"] == preview["request_rules"] == 0
        assert impact["current"]["request_rule_wording_groups"] == len(original["wording_groups"])
        assert impact["current"]["request_rule_groups"] == len(original["groups"])
        assert preview["request_rule_wording_groups"] == len(empty["wording_groups"])
        assert preview["request_rule_groups"] == 0
        assert preview["request_rule_defaults_changed"] is (selection == "defaults")
        assert transfer.SECTION_REQUEST_RULES in impact["cleared_sections"]
    await transfer.async_restore_transfer(
        tx.hass, tx.entry, tx.subentry, imported, sections=sections,
    )
    assert tx.state.request_rules == (original if selection == "unselected" else empty)


def _activity(state, category):
    if category == transfer.SECTION_USAGE:
        state.usage_totals.conversation_count += 1
        state.usage_daily.clear()
        state.usage_requests.clear()
        state.usage_runs.clear()
    elif category == transfer.SECTION_TEMPORARY_MEMORY:
        state.temporary_memories.clear()
    elif category == transfer.SECTION_CONVERSATION_ARCHIVE:
        now = state.created_at
        state.archive_sessions.append(
            ArchiveSession(
                "session",
                "conversation",
                "agent-new",
                "user:user-1",
                "user",
                "authenticated",
                None,
                now,
                now,
                "Completed conversation",
                1,
                "retained",
            )
        )
        state.archive_turns.append(
            ArchiveTurn("turn", "session", None, now, "Hello", "Done", True)
        )


@pytest.mark.parametrize("include_config", [True, False])
async def test_restore_preview_uses_effective_archive_retention(monkeypatch, include_config):
    tx = RestoreHarness(monkeypatch)
    now = datetime.fromisoformat("2026-11-18T12:00:00+00:00")
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    source = deepcopy(tx.state)
    source.archive_sessions.clear()
    source.archive_turns.clear()
    cutoff = now - timedelta(days=7)
    for timestamp, suffix in (
        (cutoff - timedelta(microseconds=1), "old"),
        (cutoff, "boundary"),
        (now - timedelta(days=2), "recent"),
    ):
        source.created_at = timestamp.isoformat()
        _activity(source, transfer.SECTION_CONVERSATION_ARCHIVE)
        source.archive_sessions[-1] = replace(
            source.archive_sessions[-1], session_id=suffix
        )
        source.archive_turns[-1] = replace(
            source.archive_turns[-1], session_id=suffix, turn_id=suffix
        )
    tx.imported = replace(
        tx.imported,
        config={**tx.state.config, "archive_retention_days": 7 if include_config else 90},
        archive_sessions=source.archive_sessions,
        archive_turns=source.archive_turns,
        available_sections=frozenset({
            transfer.SECTION_CONFIGURATION, transfer.SECTION_CONVERSATION_ARCHIVE
        }),
    )
    tx.state.config["archive_retention_days"] = 90 if include_config else 7
    sections = {transfer.SECTION_CONVERSATION_ARCHIVE}
    if include_config:
        sections.add(transfer.SECTION_CONFIGURATION)
    target, preview = await transfer.async_materialize_restore(
        tx.hass, tx.entry, tx.subentry, tx.imported,
        sections=frozenset(sections), current_snapshot=tx.state,
    )
    assert preview["archive_sessions"] == preview["archive_turns"] == 2
    assert preview["archive_retention"] == {
        "days": 7, "expired_sessions": 1, "expired_turns": 1,
    }
    assert [turn.turn_id for turn in target.archive_turns] == ["boundary", "recent"]
    assert [session.session_id for session in target.archive_sessions] == [
        "boundary",
        "recent",
    ]
    assert len(tx.imported.archive_turns) == 3


async def test_preview_counts_legacy_redacted_rules_after_destination_resolution(
    monkeypatch,
):
    tx = RestoreHarness(monkeypatch)
    document = _document()
    rule = document["request_rules"]["rules"][0]
    rule["action"]["actions"][0]["data"] = {"password": "synthetic-local-credential"}
    tx.state.request_rules = transfer.RequestRules.validate_backup_data(
        document["request_rules"]
    )
    document["request_rules"] = deepcopy(tx.state.request_rules)
    imported = transfer.inspect_transfer(
        backup.finalize_backup_snapshot(document)["document"], tx.subentry.subentry_id
    )
    assert imported.request_rules is None
    target, preview = await transfer.async_materialize_restore(
        tx.hass,
        tx.entry,
        tx.subentry,
        imported,
        sections=[transfer.SECTION_REQUEST_RULES],
        current_snapshot=tx.state,
    )
    assert preview["replacement_impact"] == {
        "current": {"request_rules": 1, "request_rule_wording_groups": 1, "request_rule_groups": 1},
        "cleared_sections": [],
    }
    assert preview["request_rules"] == len(target.request_rules["rules"]) == 1
    assert preview["preserved_sensitive_field_count"] == 1
    assert "persistent_memories" not in preview


async def test_preview_shows_empty_replacement_and_materializes_filtered_usage(
    monkeypatch,
):
    tx = RestoreHarness(monkeypatch)
    now = dt_util.utcnow()
    tx.state.config["usage_request_retention_days"] = 7
    imported = replace(
        tx.imported,
        available_sections=frozenset(
            {transfer.SECTION_KNOWLEDGE, transfer.SECTION_USAGE}
        ),
        usage_totals=tx.state.usage_totals,
        usage_daily=tx.state.usage_daily,
        usage_requests=[
            replace(
                tx.state.usage_requests[0],
                timestamp=(now - timedelta(days=8)).isoformat(),
            )
        ],
        usage_runs=[],
    )
    target, preview = await transfer.async_materialize_restore(
        tx.hass,
        tx.entry,
        tx.subentry,
        imported,
        current_snapshot=tx.state,
        archive_retention_at=now,
    )
    assert preview["replacement_impact"]["current"]["knowledge_sources"] == 1
    assert preview["replacement_impact"]["current"]["usage_requests"] == 1
    assert set(preview["replacement_impact"]["cleared_sections"]) == {
        "knowledge",
    }
    assert preview["usage_requests"] == 0
    assert preview["usage_retention"] == {"expired_requests": 1, "expired_runs": 0}
    assert target.usage_requests == []
    assert target.usage_totals == tx.state.usage_totals


@pytest.mark.parametrize("with_daily", [False, True])
@pytest.mark.parametrize("selected", [False, True])
async def test_usage_preview_covers_aggregates_without_detail(
    monkeypatch, with_daily, selected
):
    tx = RestoreHarness(monkeypatch)
    tx.state.usage_totals = (
        usage.UsageTotals()
        if with_daily
        else usage.UsageTotals(conversation_count=45, total_tokens=16500)
    )
    tx.state.usage_daily = {"2026-11-18": {"total_tokens": 25}} if with_daily else {}
    tx.state.usage_requests.clear()
    tx.state.usage_runs.clear()
    imported = replace(
        tx.imported,
        available_sections=frozenset({transfer.SECTION_KNOWLEDGE, transfer.SECTION_USAGE}),
        usage_totals=usage.UsageTotals(),
        usage_daily={},
        usage_requests=[],
        usage_runs=[],
    )
    selected_sections = [transfer.SECTION_KNOWLEDGE]
    if selected:
        selected_sections.append(transfer.SECTION_USAGE)
    target, preview = await transfer.async_materialize_restore(
        tx.hass, tx.entry, tx.subentry, imported,
        sections=selected_sections, current_snapshot=tx.state,
    )
    impact = preview["replacement_impact"]
    if selected:
        assert target.usage_totals == usage.UsageTotals()
        assert target.usage_daily == {}
        assert impact["current"]["usage_conversations"] == (0 if with_daily else 45)
        assert impact["current"]["usage_tokens"] == (0 if with_daily else 16500)
        assert impact["current"]["usage_days"] == int(with_daily)
        assert preview["usage_conversations"] == preview["usage_tokens"] == preview["usage_days"] == 0
        assert transfer.SECTION_USAGE in impact["cleared_sections"]
    else:
        assert target.usage_totals == tx.state.usage_totals
        assert target.usage_daily == tx.state.usage_daily
        assert "usage_days" not in preview
        assert transfer.SECTION_USAGE not in impact["cleared_sections"]


async def test_archive_restore_failure_preserves_expired_rollback_snapshot(monkeypatch):
    tx = RestoreHarness(monkeypatch)
    tx.subentry.data["archive_retention_days"] = 7
    tx.state.created_at = (dt_util.utcnow() - timedelta(days=20)).isoformat()
    tx.state.archive_sessions.clear()
    tx.state.archive_turns.clear()
    _activity(tx.state, transfer.SECTION_CONVERSATION_ARCHIVE)
    original_sessions, original_turns = (
        tx.state.archive_sessions[:],
        tx.state.archive_turns[:],
    )
    archive = tx.managers.archive
    original_replace = archive.async_replace_backup

    async def fail_empty_archive(sessions, turns, **kwargs):
        await original_replace(sessions, turns, **kwargs)
        if not sessions:
            assert turns == []
            raise OSError("archive replacement failed")

    archive.async_replace_backup = fail_empty_archive
    imported = replace(
        tx.imported,
        available_sections=frozenset({transfer.SECTION_CONVERSATION_ARCHIVE}),
        archive_sessions=original_sessions,
        archive_turns=original_turns,
    )
    with pytest.raises(backup.BackupError, match="previous agent state was recovered") as error:
        await transfer.async_restore_transfer(
            tx.hass,
            tx.entry,
            tx.subentry,
            imported,
            sections=[transfer.SECTION_CONVERSATION_ARCHIVE],
        )
    assert isinstance(error.value.__cause__, OSError)
    assert str(error.value.__cause__) == "archive replacement failed"
    assert tx.state.archive_sessions == original_sessions
    assert tx.state.archive_turns == original_turns
    assert tx.journal.saved and tx.journal.data is None


@pytest.mark.parametrize(
    "category",
    [
        transfer.SECTION_USAGE,
        transfer.SECTION_TEMPORARY_MEMORY,
        transfer.SECTION_CONVERSATION_ARCHIVE,
    ],
)
@pytest.mark.parametrize("selected_activity", [False, True])
async def test_knowledge_preview_survives_only_unselected_completed_activity(
    hass, tmp_path, monkeypatch, category, selected_activity
):
    tx = RestoreHarness(monkeypatch)
    # Use the complete real transaction harness, including its exclusive gate,
    # second materialization snapshot, all-category apply and durable journal.
    selected = (
        (transfer.SECTION_KNOWLEDGE, category)
        if selected_activity
        else (transfer.SECTION_KNOWLEDGE,)
    )
    tx.imported = replace(tx.imported, available_sections=frozenset(selected))
    tx.state.archive_sessions.clear()
    tx.state.archive_turns.clear()
    path = tmp_path / "upload.json"
    path.write_text("{}")
    current = await transfer._current_snapshot(tx.hass, tx.entry, tx.subentry)
    session = bt.ImportSession(
        "upload",
        tx.entry.entry_id,
        tx.subentry.subentry_id,
        str(path),
        "upload.json",
        2,
        "legacy_json",
        10**12,
        received=2,
        preview_token="preview",
        preview_revision=bt._snapshot_revision(current, selected, {}),
        preview_sections=selected,
        preview_user_scope_mappings=(),
    )
    bt._imports(tx.hass)[session.session_id] = session
    bt._latest_previews(tx.hass)[(tx.entry.entry_id, tx.subentry.subentry_id)] = (
        session.session_id,
        "preview",
    )
    monkeypatch.setattr(bt, "_async_cleanup_expired", AsyncMock())
    monkeypatch.setattr(
        bt, "_async_load_prepared_restore", AsyncMock(return_value=tx.imported)
    )
    monkeypatch.setattr(bt, "_async_remove_path", AsyncMock())
    _activity(tx.state, category)
    latest = deepcopy(tx.state)
    operation = bt._restore_import(
        tx.hass,
        tx.entry,
        tx.subentry,
        {"session_id": "upload", "preview_token": "preview"},
    )
    if selected_activity:
        with pytest.raises(backup.BackupError, match="target changed after preview"):
            await operation
        assert not tx.writes and not tx.journal.saved
    else:
        result = await operation
        assert result["transfer"]["selected_sections"] == [transfer.SECTION_KNOWLEDGE]
        assert tx.state.usage_totals == latest.usage_totals
        assert tx.state.temporary_memories == latest.temporary_memories
        assert tx.state.archive_sessions == latest.archive_sessions
        assert tx.state.archive_turns == latest.archive_turns
        assert tx.state.knowledge == []
        assert tx.journal.data is None
        assert all(owned for owned, _locked in tx.snapshots[1:])


@pytest.mark.parametrize(
    "field", ["title", "config", "knowledge", "provider"]
)
def test_knowledge_review_dependencies_still_invalidate(field):
    state = _states()[0]
    provider = {"api_provider": "openai", "api_key": "private-original"}
    selected = (transfer.SECTION_KNOWLEDGE,)
    original = bt._snapshot_revision(state, selected, provider)
    if field == "provider":
        provider["api_key"] = "private-changed"
    elif field == "title":
        state.title = "Changed"
    elif field == "config":
        state.config["prompt"] = "Changed"
    else:
        state.knowledge.clear()
    assert bt._snapshot_revision(state, selected, provider) != original


def test_request_rules_are_a_revision_dependency_for_setup():
    before = _states()[0]
    after = deepcopy(before)
    after.request_rules["rules"].append({"name": "changed dependency"})
    for section in (transfer.SECTION_CONFIGURATION, transfer.SECTION_REQUEST_RULES):
        assert bt._snapshot_revision(after, (section,)) != bt._snapshot_revision(
            before, (section,)
        )
    assert bt._snapshot_revision(
        after, (transfer.SECTION_KNOWLEDGE,)
    ) == bt._snapshot_revision(before, (transfer.SECTION_KNOWLEDGE,))


def test_archive_bindings_only_matter_when_archive_is_selected():
    state = _states()[0]
    before = deepcopy(state)
    state.archive_active = {"conversation": "session"}
    assert bt._snapshot_revision(
        state, (transfer.SECTION_KNOWLEDGE,)
    ) == bt._snapshot_revision(before, (transfer.SECTION_KNOWLEDGE,))
    assert bt._snapshot_revision(
        state, (transfer.SECTION_CONVERSATION_ARCHIVE,)
    ) != bt._snapshot_revision(before, (transfer.SECTION_CONVERSATION_ARCHIVE,))


def test_internal_provenance_and_export_metadata_do_not_stale_even_full_restore():
    state = _states()[0]
    changed = replace(
        state,
        created_at="later",
        integration_version="later",
        authoritative_config=not state.authoritative_config,
        preserve_retained_continuity=True,
    )
    assert bt._snapshot_revision(state) == bt._snapshot_revision(changed)


@pytest.mark.parametrize(
    "section,field",
    [
        (transfer.SECTION_PERSISTENT_MEMORY, "memories"),
        (transfer.SECTION_TEMPORARY_MEMORY, "temporary_memories"),
        (transfer.SECTION_KNOWLEDGE, "knowledge"),
        (transfer.SECTION_CONVERSATION_ARCHIVE, "archive_sessions"),
        (transfer.SECTION_CONVERSATION_ARCHIVE, "archive_turns"),
        (transfer.SECTION_CONVERSATION_ARCHIVE, "archive_active"),
        (transfer.SECTION_USAGE, "usage_totals"),
        (transfer.SECTION_USAGE, "usage_daily"),
        (transfer.SECTION_USAGE, "usage_requests"),
        (transfer.SECTION_USAGE, "usage_runs"),
        (transfer.SECTION_GUEST_MODE, "guest_mode_schedule"),
    ],
)
def test_each_selected_category_field_and_full_restore_detect_changes(section, field):
    state = _states()[0]
    before = deepcopy(state)
    # Hash sensitivity is separate from category validation (covered by native
    # restore tests); exercise even fields that start empty in this fixture.
    setattr(state, field, {"changed": True})
    assert bt._snapshot_revision(state, (section,)) != bt._snapshot_revision(
        before, (section,)
    )
    assert bt._snapshot_revision(state) != bt._snapshot_revision(before)
