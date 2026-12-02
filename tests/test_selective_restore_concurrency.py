"""Selective planning and journaled commit share one maintenance transaction."""

import asyncio
from contextvars import Context
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_maintenance,
    backup,
    restore_recovery,
    transfer,
)
from tests.restore_participants import participants
from tests.test_restore_recovery import FakeHass, MemoryJournalStore, _identity, _states


class RestoreHarness:
    """Use the real gate, planner, journal, apply order and rollback with RAM stores."""

    def __init__(self, monkeypatch) -> None:
        self.hass = FakeHass()
        self.entry, self.subentry = _identity()
        _, self.state = _states()
        self.subentry.data = deepcopy(self.state.config)
        self.subentry.title = self.state.title
        self.gate = agent_maintenance.get_agent_maintenance_gate(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )
        self.lock = backup._backup_lock(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )
        self.journal = MemoryJournalStore()
        self.pause_at = None
        self.paused = asyncio.Event()
        self.resume = asyncio.Event()
        self.fail_knowledge_writes = 0
        self.snapshots = []
        self.writes = []
        self.imported = transfer.PreparedTransfer(
            source_kind="custom_backup",
            mode="custom",
            title="Imported",
            available_sections=frozenset({transfer.SECTION_KNOWLEDGE}),
            created_at=None,
            integration_version=None,
            knowledge=[],
        )

        def manager(*fields):
            async def replace_data(*values):
                # Store writes must always follow maintenance -> backup lock.
                assert self.gate._writer_active
                assert self.lock.locked()
                self.writes.append(fields)
                if fields == ("knowledge",) and self.fail_knowledge_writes:
                    self.fail_knowledge_writes -= 1
                    raise OSError("knowledge store unavailable")
                for field, value in zip(fields, values, strict=True):
                    setattr(self.state, field, deepcopy(value))
                await self.pause("apply")

            return SimpleNamespace(async_replace_backup=replace_data)

        self.managers = participants(
            memory=manager("memories"),
            temporary=manager("temporary_memories"),
            knowledge=manager("knowledge"),
            archive=manager("archive_sessions", "archive_turns"),
            usage=manager(
                "usage_totals", "usage_daily", "usage_requests", "usage_runs"
            ),
            guest_mode=manager("guest_mode_schedule"),
            request_rules=manager("request_rules"),
        )

        async def snapshot(*_args, **_kwargs):
            self.snapshots.append((self.gate._writer_active, self.lock.locked()))
            current = deepcopy(self.state)
            current.config = deepcopy(self.subentry.data)
            current.authoritative_config = True
            current.title = self.subentry.title
            await self.pause("snapshot")
            return current

        async def persist(*_args):
            await self.pause("persist")

        monkeypatch.setattr(restore_recovery, "_journal_store", lambda *_: self.journal)
        monkeypatch.setattr(
            restore_recovery, "_durable_managers", AsyncMock(return_value=self.managers)
        )
        monkeypatch.setattr(backup, "_snapshot_for_restore", snapshot)
        monkeypatch.setattr(restore_recovery, "_async_persist_config_entries", persist)
        monkeypatch.setattr(restore_recovery, "reset_restored_runtime", MagicMock())

    async def pause(self, stage):
        if self.pause_at == stage:
            self.pause_at = None
            self.paused.set()
            await self.resume.wait()

    async def restore(self):
        return await transfer.async_restore_transfer(
            self.hass,
            self.entry,
            self.subentry,
            self.imported,
            sections=[transfer.SECTION_KNOWLEDGE],
        )

    async def observe(self):
        async with self.gate.shared():
            return deepcopy(self.state)


@pytest.fixture
def transaction(monkeypatch):
    return RestoreHarness(monkeypatch)


async def test_selective_restore_drains_reader_before_preserving_destination(
    transaction,
):
    """A conversation's last writes survive in every unselected destination section."""
    tx = transaction
    entered = asyncio.Event()
    release = asyncio.Event()
    tx.pause_at = "apply"

    async def conversation():
        async with tx.gate.shared():
            entered.set()
            await release.wait()
            tx.state.memories.append(
                replace(tx.state.memories[0], memory_id="new-memory")
            )
            tx.state.usage_totals.conversation_count += 1
            tx.subentry.data["prompt"] = "Written by the existing shared operation"

    reader = asyncio.create_task(conversation())
    await asyncio.wait_for(entered.wait(), 1)
    restore = asyncio.create_task(tx.restore())
    try:
        await asyncio.sleep(0)
        assert tx.snapshots == []
        assert tx.gate._waiting_writers == 1
        assert not tx.lock.locked()
        late_reader = asyncio.create_task(tx.observe())
        await asyncio.sleep(0)
        assert not late_reader.done()
        release.set()
        await asyncio.wait_for(tx.paused.wait(), 1)
        assert not late_reader.done()
    finally:
        release.set()
        tx.resume.set()
        await asyncio.wait_for(asyncio.gather(reader, restore), 2)

    observed = await asyncio.wait_for(late_reader, 1)
    assert observed.knowledge == []
    assert [record.memory_id for record in observed.memories] == [
        "memory-1",
        "new-memory",
    ]
    assert observed.usage_totals.conversation_count == 5
    assert tx.subentry.data["prompt"] == "Written by the existing shared operation"
    assert restore.result()["transfer"]["selected_sections"] == ["knowledge"]
    assert tx.snapshots == [(True, False), (True, True)]
    assert [record["phase"] for record in tx.journal.saved] == ["applying", "committed"]
    assert tx.journal.data is None


async def test_usage_only_restore_journals_and_recovers_without_large_knowledge(
    transaction, monkeypatch
):
    tx = transaction
    monkeypatch.setattr(backup, "MAX_BACKUP_BYTES", 16 * 1024)
    tx.state.knowledge = [
        replace(tx.state.knowledge[0], content="知識" * 6000),
    ]
    before_knowledge = list(tx.state.knowledge)
    template = tx.state
    imported = transfer.PreparedTransfer(
        source_kind="custom_backup",
        mode="custom",
        title="Imported",
        available_sections=frozenset({transfer.SECTION_USAGE}),
        created_at=None,
        integration_version=None,
        usage_totals=replace(template.usage_totals, conversation_count=25),
        usage_daily=template.usage_daily,
        usage_requests=template.usage_requests,
        usage_runs=template.usage_runs,
    )
    result = await transfer.async_restore_transfer(tx.hass, tx.entry, tx.subentry, imported)
    committed = tx.journal.saved[-1]
    assert result["status"] == "restored"
    assert committed["data_sections"] == ["usage"]
    assert "knowledge" not in committed["target"]
    assert "knowledge" not in committed["rollback"]
    assert tx.state.knowledge == before_knowledge
    assert tx.state.usage_totals.conversation_count == 25

    # Replaying the last committed file after interruption only reapplies Usage.
    tx.journal.data = committed
    monkeypatch.setattr(restore_recovery, "_recovery_managers", AsyncMock(return_value=tx.managers))
    assert await restore_recovery.async_recover_pending_restore(tx.hass, tx.entry, tx.subentry)
    assert tx.state.knowledge == before_knowledge
    assert tx.writes == [("usage_totals", "usage_daily", "usage_requests", "usage_runs")] * 2


@pytest.mark.parametrize("stage", ["snapshot", "apply", "persist"])
async def test_cancellation_waits_for_selective_transaction_to_commit(
    transaction, stage
):
    """Even cancellation during planning holds exclusivity until the journal finishes."""
    tx = transaction
    tx.pause_at = stage
    restore = asyncio.create_task(tx.restore())
    await asyncio.wait_for(tx.paused.wait(), 1)
    observer = asyncio.create_task(tx.observe())
    try:
        for _ in range(2):
            restore.cancel()
            await asyncio.sleep(0)
            assert not restore.done()
            assert not observer.done()
    finally:
        tx.resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(restore, 2)
    observed = await asyncio.wait_for(observer, 1)
    assert observed.knowledge == []
    assert tx.journal.data is None
    assert tx.journal.removed == 1
    assert not tx.lock.locked()
    assert not tx.gate._writer_active


async def test_cancelled_waiter_does_not_snapshot_or_write(transaction):
    tx = transaction
    async with tx.gate.shared():
        restore = asyncio.create_task(tx.restore(), context=Context())
        await asyncio.sleep(0)
        assert tx.gate._waiting_writers == 1
        restore.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(restore, 1)
    assert tx.snapshots == tx.writes == tx.journal.saved == []
    assert tx.gate._waiting_writers == 0
    await asyncio.wait_for(tx.observe(), 1)


async def test_apply_failure_rolls_back_before_deferred_cancellation(transaction):
    tx = transaction
    before = deepcopy(tx.state)
    tx.pause_at = "apply"
    tx.fail_knowledge_writes = 1
    restore = asyncio.create_task(tx.restore())
    await asyncio.wait_for(tx.paused.wait(), 1)
    observer = asyncio.create_task(tx.observe())
    restore.cancel()
    await asyncio.sleep(0)
    assert not observer.done()
    tx.resume.set()
    with pytest.raises(backup.BackupError, match="previous agent state was recovered"):
        await asyncio.wait_for(restore, 2)
    assert await asyncio.wait_for(observer, 1) == before
    assert tx.journal.data is None
    assert not tx.lock.locked()


async def test_failed_rollback_keeps_journal_for_existing_recovery(transaction):
    tx = transaction
    before = deepcopy(tx.state)
    tx.fail_knowledge_writes = 2
    with pytest.raises(backup.BackupError, match="recovery is still pending"):
        await asyncio.wait_for(tx.restore(), 2)
    assert tx.journal.data["phase"] == "applying"
    assert not tx.gate._writer_active
    assert not tx.lock.locked()
    async with tx.gate.exclusive():
        assert await restore_recovery.async_recover_pending_restore(
            tx.hass, tx.entry, tx.subentry
        )
    assert tx.state == before
    assert tx.journal.data is None


async def test_invalid_selection_releases_gate_without_journal(transaction):
    tx = transaction
    with pytest.raises(backup.BackupError):
        await transfer.async_restore_transfer(
            tx.hass, tx.entry, tx.subentry, tx.imported, sections=["unknown"]
        )
    assert tx.snapshots == tx.writes == tx.journal.saved == []
    await asyncio.wait_for(tx.observe(), 1)


async def test_preview_does_not_acquire_restore_gate_or_write(transaction):
    tx = transaction
    async with tx.gate.shared():
        target, preview = await asyncio.wait_for(
            transfer.async_materialize_restore(
                tx.hass, tx.entry, tx.subentry, tx.imported
            ),
            1,
        )
    assert target.knowledge == []
    assert preview["selected_sections"] == ["knowledge"]
    assert tx.snapshots == [(False, False)]
    assert tx.writes == tx.journal.saved == []


async def test_full_restore_queues_behind_selective_snapshot_without_lock_inversion(
    transaction,
):
    tx = transaction
    full_target = deepcopy(tx.state)
    tx.pause_at = "snapshot"
    selective = asyncio.create_task(tx.restore())
    await asyncio.wait_for(tx.paused.wait(), 1)
    full = asyncio.create_task(
        backup.async_restore_backup(tx.hass, tx.entry, tx.subentry, full_target)
    )
    try:
        await asyncio.sleep(0)
        assert tx.gate._waiting_writers == 1
        assert not tx.lock.locked()
        assert tx.snapshots == [(True, False)]
        assert not full.done()
    finally:
        tx.resume.set()
    results = await asyncio.wait_for(asyncio.gather(selective, full), 2)
    assert all(result["status"] == "restored" for result in results)
    assert tx.state == full_target
    assert tx.snapshots == [(True, False), (True, True), (True, True)]
    assert tx.journal.removed == 2
    assert not tx.lock.locked()
    assert not tx.gate._writer_active


@pytest.mark.parametrize("fail_knowledge", [False, True])
@pytest.mark.parametrize("retention_state", ["private", "unretained"])
async def test_private_active_conversation_survives_selective_restore_and_rollback(
    monkeypatch, fail_knowledge, retention_state
):
    from custom_components.extended_openai_conversation_responses.continuity import (
        ConversationContinuity,
    )
    from custom_components.extended_openai_conversation_responses.conversation_archive import (
        ConversationArchive,
    )
    from custom_components.extended_openai_conversation_responses.scope import (
        shared_scope,
        user_scope,
    )
    from tests.test_conversation_archive import FakeArchiveStorage

    real_snapshot = backup._snapshot_for_restore
    real_reset = restore_recovery.reset_restored_runtime
    harness = RestoreHarness(monkeypatch)
    archive = ConversationArchive(FakeArchiveStorage(), harness.subentry.subentry_id)
    await archive.async_initialize()
    scope = (
        user_scope("alice", source="authenticated_user")
        if retention_state == "private"
        else shared_scope(source="shared_voice_policy")
    )
    continuity = ConversationContinuity(harness.subentry.subentry_id)
    conversation_id = "browser-conversation"
    session_key = f"conversation:{conversation_id}"
    session = await archive.async_begin_session(
        session_key,
        scope,
        conversation_id,
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    if retention_state == "private":
        await archive.async_make_private(session.session_id)
    document = restore_recovery._prepared_document(
        harness.state, harness.entry.entry_id, harness.subentry.subentry_id
    )
    for name, section in (
        ("memory", "memories"),
        ("temporary", "temporary_memories"),
        ("knowledge", "knowledge"),
        ("usage", "usage"),
        ("guest_mode", "guest_mode"),
        ("request_rules", "request_rules"),
    ):
        getattr(harness.managers, name).async_backup_data = AsyncMock(
            return_value=document[section]
        )
    harness.managers = replace(harness.managers, archive=archive)
    monkeypatch.setattr(
        restore_recovery, "_durable_managers", AsyncMock(return_value=harness.managers)
    )
    monkeypatch.setattr(backup, "_snapshot_for_restore", real_snapshot)
    monkeypatch.setattr(restore_recovery, "reset_restored_runtime", real_reset)
    monkeypatch.setattr(
        restore_recovery,
        "_active_agent",
        lambda *_: SimpleNamespace(_continuity=continuity),
    )
    harness.fail_knowledge_writes = int(fail_knowledge)
    if fail_knowledge:
        with pytest.raises(
            backup.BackupError, match="previous agent state was recovered"
        ):
            await harness.restore()
    else:
        await harness.restore()
    resolution = await continuity.async_resolve(
        "ha_default", scope, None, conversation_id, 30
    )
    try:
        assert resolution.conversation_id == conversation_id
        continued = await archive.async_begin_session(
            session_key,
            scope,
            resolution.conversation_id,
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
        assert continued.session_id == session.session_id
        assert continued.retention_state == retention_state
        assert (
            await archive.async_record_turn(
                continued.session_id,
                run_id="after-restore",
                user_text="PRIVATE FOLLOWUP",
                assistant_text="PRIVATE RESPONSE",
                successful=True,
            )
            is None
        )
        assert "PRIVATE FOLLOWUP" not in str(await archive.async_backup_data())
    finally:
        await continuity.async_release(resolution.key, resolution.claim_token)


@pytest.mark.parametrize("restore_kind", ["knowledge", "knowledge_rollback", "usage", "combined", "combined_rollback", "full"])
@pytest.mark.parametrize("retention", ["private", "retained"])
async def test_data_only_restore_preserves_eligible_retained_user_continuity(
    monkeypatch, restore_kind, retention
):
    from custom_components.extended_openai_conversation_responses import (
        function_groups,
        request_rules,
        sensor,
        usage,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONVERSATION_CONTINUITY_USER,
    )
    from custom_components.extended_openai_conversation_responses.continuity import (
        ConversationContinuity,
    )
    from custom_components.extended_openai_conversation_responses.scope import (
        user_scope,
    )
    from homeassistant.components import conversation

    reset = restore_recovery.reset_restored_runtime
    full_restore = restore_kind == "full"
    usage_restore = restore_kind in {"usage", "combined", "combined_rollback"}
    tx = RestoreHarness(monkeypatch)
    manager = ConversationContinuity(tx.subentry.subentry_id)
    scope = user_scope("alice", source="authenticated_user")
    before = await manager.async_resolve(CONVERSATION_CONTINUITY_USER, scope, None, None, 30)
    from custom_components.extended_openai_conversation_responses.conversation_archive import (
        ConversationArchive,
    )
    from tests.test_conversation_archive import FakeArchiveStorage
    archive = ConversationArchive(FakeArchiveStorage(), tx.subentry.subentry_id)
    await archive.async_initialize()
    await archive.async_begin_session(f"continuity:{before.key}", scope, before.conversation_id,
        archive_enabled=True, shared_archive_enabled=False, inactivity_minutes=30)
    if retention == "private":
        await archive.async_make_private(next(iter(archive._sessions)))
    tx.state.archive_sessions = list(archive._sessions.values())
    tx.state.archive_active = dict(archive._active)
    tx.managers = replace(tx.managers, archive=archive)
    monkeypatch.setattr(restore_recovery, "_durable_managers", AsyncMock(return_value=tx.managers))
    history = [conversation.SystemContent(content="Retained context witness")]
    await manager.async_record_success(before.key, before.claim_token, history)
    bundle_key = f"continuity:{before.key}"
    bundle = [("alice", "opening-fact")]
    await manager.async_set_memory_bundle(bundle_key, bundle, 30)
    state_key = request_rules.request_rule_session_id(before.key, before.conversation_id)
    rules = request_rules.RequestRuleRuntime()
    override = {"model": "gpt-5.4"}
    rules.set(state_key, override)
    groups = function_groups.FunctionGroupRuntime()
    groups.begin(state_key, 30).loaded_group_ids.add("calendar")
    groups.begin("conversation:unverified", 30).loaded_group_ids.add("other")
    rules.set("conversation:unverified", override)
    fallback = SimpleNamespace(totals=usage.UsageTotals(total_tokens=321))
    key = (tx.entry.entry_id, tx.subentry.subentry_id)
    fallbacks = {key: fallback}
    tx.hass.data[usage._VOLATILE_USAGE_MANAGERS] = fallbacks
    rebind_sensors = MagicMock()
    monkeypatch.setattr(sensor, "rebind_usage_sensors", rebind_sensors)
    active = SimpleNamespace(
        _continuity=manager,
        _request_rule_runtime=rules,
        _function_groups_runtime=groups,
        _usage=fallback,
    )
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: active)
    monkeypatch.setattr(restore_recovery, "reset_restored_runtime", reset)
    async def restore_selected():
        if not usage_restore:
            return await tx.restore()
        sections = {transfer.SECTION_USAGE}
        if restore_kind != "usage":
            sections.add(transfer.SECTION_KNOWLEDGE)
        imported = replace(tx.imported, available_sections=frozenset(sections),
            usage_totals=usage.UsageTotals(total_tokens=87), usage_daily={}, usage_requests=[], usage_runs=[])
        return await transfer.async_restore_transfer(tx.hass, tx.entry, tx.subentry, imported, sections=tuple(sections))

    if full_restore:
        await restore_recovery.async_restore_backup_recoverably(tx.hass, tx.entry, tx.subentry, tx.state)
    elif restore_kind.endswith("_rollback"):
        tx.fail_knowledge_writes = 1
        with pytest.raises(backup.BackupError, match="previous agent state was recovered"):
            await restore_selected()
    else:
        await restore_selected()
    after = await manager.async_resolve(CONVERSATION_CONTINUITY_USER, scope, None, before.conversation_id, 30)
    try:
        assert (after.conversation_id == before.conversation_id) == (not full_restore or retention == "private")
        assert after.history == (history if not full_restore and retention == "retained" else [])
        retained = not full_restore and retention == "retained"
        assert await manager.async_get_memory_bundle(bundle_key, 30) == (
            bundle if retained else None
        )
        assert rules.get(state_key, 30) == (override if retained else {})
        assert groups.begin(state_key, 30).loaded_group_ids == (
            {"calendar"} if retained else set()
        )
        assert rules.get("conversation:unverified", 30) == {}
        assert not groups.begin("conversation:unverified", 30).loaded_group_ids
        if full_restore or (usage_restore and not restore_kind.endswith("_rollback")):
            assert key not in fallbacks and active._usage is tx.managers.usage
            rebind_sensors.assert_called_once()
            if usage_restore:
                assert tx.state.usage_totals.total_tokens == 87
        else:
            assert fallbacks[key] is fallback and active._usage is fallback
            assert active._usage.totals.total_tokens == 321
            rebind_sensors.assert_not_called()
        other = await manager.async_resolve(
            CONVERSATION_CONTINUITY_USER, user_scope("bob", source="authenticated_user"),
            None, before.conversation_id, 30,
        )
        assert other.conversation_id != before.conversation_id
        assert other.history == []
        await manager.async_release(other.key, other.claim_token)
        if restore_kind == "knowledge":
            assert tx.state.knowledge == []
        assert tx.journal.data is None
    finally:
        await manager.async_release(after.key, after.claim_token)


@pytest.mark.parametrize(("managed", "mapped_voice"), [(True, False), (True, True), (False, False)])
@pytest.mark.parametrize("still_live", [True, False])
async def test_archive_restore_only_extends_privacy_for_verified_destination_session(monkeypatch, managed, mapped_voice, still_live):
    from datetime import timedelta
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
    from homeassistant.helpers.chat_session import DATA_CHAT_SESSION
    from homeassistant.util import dt as dt_util
    from custom_components.extended_openai_conversation_responses import conversation_id_ownership
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_CONVERSATION_CONTINUITY, CONF_CONVERSATION_TIMEOUT_MINUTES,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES, CONVERSATION_CONTINUITY_HA_DEFAULT,
        CONVERSATION_CONTINUITY_USER,
    )
    from custom_components.extended_openai_conversation_responses.continuity import ConversationContinuity
    from custom_components.extended_openai_conversation_responses.conversation_archive import ConversationArchive
    from custom_components.extended_openai_conversation_responses.scope import user_scope
    from tests.test_conversation_archive import FakeArchiveStorage

    tx = RestoreHarness(monkeypatch)
    agent_id = tx.subentry.subentry_id
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    config = {
        CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_USER if managed else CONVERSATION_CONTINUITY_HA_DEFAULT,
        CONF_CONVERSATION_TIMEOUT_MINUTES: 30,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 1,
    }
    tx.subentry.data.update(config)
    manager = ConversationContinuity(agent_id)
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: SimpleNamespace(_continuity=manager))
    scope = user_scope("alice", source="device_mapping" if mapped_voice else "authenticated_user")
    if managed:
        resolution = await manager.async_resolve(
            CONVERSATION_CONTINUITY_USER,
            scope,
            None,
            None,
            30,
            native_authenticated=not mapped_voice,
        )
        conversation_id = resolution.conversation_id
        key = f"continuity:{resolution.key}"
        await manager.async_record_success(resolution.key, resolution.claim_token, [])
        await manager.async_release(resolution.key, resolution.claim_token)
    else:
        conversation_id = "native-caller-id"
        key = f"conversation:{conversation_id}"
        conversation_id_ownership.claim_conversation_id(tx.hass, agent_id, scope, conversation_id, guest_active=False)
        native = SimpleNamespace(last_updated=now, async_on_cleanup=lambda callback: None)
        tx.hass.data[DATA_CHAT_SESSION] = {conversation_id: native}
        tx.hass.data[DATA_CHAT_LOGS] = {conversation_id: object()}
        conversation_id_ownership.register_conversation_id_cleanup(native, tx.hass, conversation_id, (agent_id, scope.scope_id))
        if not still_live:
            tx.hass.data[DATA_CHAT_SESSION][conversation_id] = SimpleNamespace(last_updated=now)
    archive = ConversationArchive(FakeArchiveStorage(), agent_id)
    await archive.async_initialize()
    session = await archive.async_begin_session(key, scope, conversation_id,
        archive_enabled=True, shared_archive_enabled=False, inactivity_minutes=1)
    await archive.async_make_private(session.session_id)
    tx.state.archive_sessions = list(archive._sessions.values())
    tx.state.archive_active = dict(archive._active)
    # Only the live destination can supply a marker. The imported archive is empty.
    target = replace(tx.state, config={**tx.subentry.data, **config}, archive_sessions=[], archive_active=None)
    if managed and not still_live:
        target.config[CONF_CONVERSATION_TIMEOUT_MINUTES] = 1
    now += timedelta(minutes=2)
    verified = await restore_recovery._async_destination_archive_liveness(tx.hass, tx.entry.entry_id, agent_id,
        replace(tx.state, config=tx.subentry.data), target)
    prepared = restore_recovery._with_destination_archive_privacy(
        target, replace(tx.state, config=tx.subentry.data), agent_id, verified_live=verified)
    assert bool(prepared.archive_active) is still_live
    if still_live:
        assert prepared.archive_sessions[0].retention_state == "private"


async def test_data_only_restore_ignores_existing_invalid_provider_route(transaction):
    tx = transaction
    # The deployment alias is structurally valid but only usable with Azure.
    tx.subentry.data["azure_model"] = "old-deployment"
    _, preview = await transfer.async_materialize_restore(
        tx.hass, tx.entry, tx.subentry, tx.imported
    )
    assert preview["selected_sections"] == [transfer.SECTION_KNOWLEDGE]
    await tx.restore()
    assert tx.writes == [("knowledge",)]
    assert tx.subentry.data["azure_model"] == "old-deployment"


async def test_knowledge_restore_and_journal_replay_skip_unselected_stores(monkeypatch):
    from custom_components.extended_openai_conversation_responses import knowledge, memory

    real_managers = restore_recovery._durable_managers
    real_snapshot = backup._snapshot_for_restore
    tx = RestoreHarness(monkeypatch)
    monkeypatch.setattr(restore_recovery, "_durable_managers", real_managers)
    monkeypatch.setattr(backup, "_snapshot_for_restore", real_snapshot)
    library = tx.managers.knowledge
    library.async_backup_data = AsyncMock(return_value={"sources": []})
    monkeypatch.setattr(knowledge, "async_get_knowledge", AsyncMock(return_value=library))
    unavailable = AsyncMock(side_effect=OSError("unselected storage unavailable"))
    monkeypatch.setattr(memory, "async_get_memory", unavailable)

    await tx.restore()
    assert tx.writes == [("knowledge",)]

    selected = replace(tx.state, journaled_sections=frozenset({"knowledge"}))

    async def recover():
        with tx.gate.recovery_work():
            managers = await restore_recovery._recovery_managers(
                tx.hass, tx.entry.entry_id, tx.subentry.subentry_id, selected
            )
            assert managers.knowledge is library
            assert managers.memory is None

    await agent_maintenance._async_run_exclusive_operation(tx.gate, recover)
    unavailable.assert_not_awaited()
