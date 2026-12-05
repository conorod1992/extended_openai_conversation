"""Cold-process recovery of a multi-Store restore transaction."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event
import time
from types import MappingProxyType
from unittest.mock import patch

import pytest
import yaml

from tests.function_configuration_corpus import (
    FUNCTION_CONFIGURATION_CASES,
    corpus_config,
)
from tests_real_ha.process_harness import child_process_env, run_python_child
from tests_real_ha.test_immediate_tool_process_crash import (
    DOMAIN,
    _assert_source_component,
    _ensure_entry,
    _stage_component,
)

_PHASE = "RESTORE_CRASH_PHASE"
_CUT = "RESTORE_CRASH_CUT"
_CONFIG = "RESTORE_CRASH_CONFIG"
_OWNER = "restore-process-owner"
_TARGET = "restore-target"
_PREVIOUS = "restore-previous"
_SIBLING = "unrelated-agent"
_PROVIDER_TARGET = {
    "api_key": "test-target-provider",
    "base_url": "https://recovery-gateway.example/v1",
    "skip_authentication": True,
}


def _quarantined_configuration():
    """Reuse the same source shapes as the unit migration/recovery corpus."""
    invalid = next(
        case
        for case in FUNCTION_CONFIGURATION_CASES
        if case["id"] == "quarantined-native-list"
    )
    disabled = next(
        case for case in FUNCTION_CONFIGURATION_CASES if case["effective"] == "disabled"
    )
    source = corpus_config(invalid)
    source["functions"] += disabled["config"]["functions"]
    return source


async def _prove_healthy_sibling_turn(hass, entry):
    from homeassistant.components import conversation
    from homeassistant.core import Context

    sibling = next(
        agent
        for agent in hass.data[conversation.DATA_COMPONENT].entities
        if getattr(getattr(agent, "subentry", None), "title", None) == _SIBLING
    )
    markers = []

    async def record_service(call):
        markers.append(call.data["message"])

    hass.services.async_register("recovery_probe", "record", record_service)
    if not any(
        rule["name"] == "Restored quarantine sibling"
        for rule in sibling._request_rules.snapshot()["rules"]
    ):
        await sibling._request_rules.async_create(
            {
                "name": "Restored quarantine sibling",
                "enabled": True,
                "phrases": ["prove restored quarantine sibling"],
                "match_type": "equals",
                "action_type": "local_action",
                "action": {
                    "actions": [
                        {
                            "action": "recovery_probe.record",
                            "data": {"message": "HEALTHY"},
                        }
                    ]
                },
            }
        )
    result = await conversation.async_converse(
        hass=hass,
        text="prove restored quarantine sibling",
        conversation_id=None,
        context=Context(),
        language="en",
        agent_id=sibling.entity_id,
    )
    assert result.response.error_code is None
    assert markers == ["HEALTHY"]


async def _state(hass, entry, *, title: str | None = None):
    from custom_components.extended_openai_conversation_responses.knowledge import (
        async_get_knowledge,
    )
    from custom_components.extended_openai_conversation_responses.memory import (
        async_get_memory,
    )

    subentry = next(
        s
        for s in entry.subentries.values()
        if s.subentry_type == "conversation" and (title is None or s.title == title)
    )
    memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    knowledge = await async_get_knowledge(hass, entry.entry_id, subentry.subentry_id)
    return subentry, memory, knowledge


async def _seed(hass, entry, config_dir: Path) -> None:
    from custom_components.extended_openai_conversation_responses import backup
    from custom_components.extended_openai_conversation_responses.private_backup import (
        encode_document,
    )
    from homeassistant.config_entries import ConfigSubentry

    subentry, memory, knowledge = await _state(hass, entry)
    sibling = ConfigSubentry(
        data=MappingProxyType(dict(subentry.data)),
        subentry_type="conversation",
        title=_SIBLING,
        unique_id=None,
    )
    assert hass.config_entries.async_add_subentry(entry, sibling)
    await hass.async_block_till_done()
    _, sibling_memory, sibling_knowledge = await _state(hass, entry, title=_SIBLING)
    await sibling_memory.async_add(_OWNER, _SIBLING, "test", "explicit")
    await sibling_knowledge.async_create(_SIBLING, "", _SIBLING)
    await memory.async_add(_OWNER, _TARGET, "test", "explicit")
    await knowledge.async_create(_TARGET, "", _TARGET)
    target = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    # A serialized private backup may legitimately retain invalid definitions for
    # repair. Recovery and the following fresh-process migration must preserve
    # them without preventing another assistant from handling a real request.
    target["agent"]["config"].update(_quarantined_configuration())
    (config_dir / "target-backup.json").write_text(
        json.dumps(encode_document(target)), encoding="utf-8"
    )
    for record in await memory.async_list(_OWNER):
        await memory.async_delete(_OWNER, [record.memory_id])
    for source in await knowledge.async_list():
        await knowledge.async_delete(source["source_id"])
    await memory.async_add(_OWNER, _PREVIOUS, "test", "explicit")
    await knowledge.async_create(_PREVIOUS, "", _PREVIOUS)
    assert await _observed(hass, entry) == (_PREVIOUS, _PREVIOUS)
    assert await _observed(hass, entry, title=_SIBLING) == (_SIBLING, _SIBLING)


async def _observed(hass, entry, *, title: str | None = None) -> tuple[str, str]:
    _, memory, knowledge = await _state(hass, entry, title=title)
    records = await memory.async_list(_OWNER)
    sources = await knowledge.async_list()
    assert len(records) == len(sources) == 1
    source = await knowledge.async_get(sources[0]["source_id"])
    return records[0].content, source.content


def _pause(config_dir: Path, name: str) -> None:
    (config_dir / name).write_text("reached\n", encoding="utf-8")


_AZURE_RESTORE_CUTS = {"azure-committed", "azure-deleted-owner"}


async def _provider_boundary(hass, entry, directory, phase, cut):
    from custom_components.extended_openai_conversation_responses import (
        backup,
        restore_recovery,
        transfer,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        API_MODE_CHAT_COMPLETIONS,
        CONF_API_MODE,
        CONF_CHAT_MODEL,
    )
    from custom_components.extended_openai_conversation_responses.conversation_archive import (
        async_get_archive,
    )
    from custom_components.extended_openai_conversation_responses.request import (
        validate_runtime_readiness,
    )
    from custom_components.extended_openai_conversation_responses.scope import (
        user_scope,
    )
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.exceptions import HomeAssistantError

    provider_target = (
        {
            **_PROVIDER_TARGET,
            "base_url": "https://release-restore.openai.azure.com",
            "api_version": "2025-04-01-preview",
        }
        if cut in _AZURE_RESTORE_CUTS
        else _PROVIDER_TARGET
    )
    seed_path = directory / "provider-seed.json"
    if phase == "provider-verify" and cut in _AZURE_RESTORE_CUTS:
        seeded = json.loads(seed_path.read_text(encoding="utf-8"))
        owner_id = seeded["owner"]
        assert dict(entry.data) == {**provider_target, "api_provider": "azure"}
        assert entry.runtime_data.base_url.host == "release-restore.openai.azure.com"
        store = restore_recovery._journal_store(hass, entry.entry_id, owner_id)
        assert await store.async_load() is None
        if cut == "azure-deleted-owner":
            assert owner_id not in entry.subentries
            assert any(item.title == _SIBLING for item in entry.subentries.values())
        else:
            assert dict(entry.subentries[owner_id].data) == seeded["config"]
        return

    subentry, memory, _ = await _state(hass, entry)
    archive = await async_get_archive(hass, entry.entry_id, subentry.subentry_id)
    native_id = "restore-private-native-id"
    key = "conversation:" + native_id

    async def begin():
        return await archive.async_begin_session(
            key, user_scope(_OWNER, source="test"), native_id, archive_enabled=True,
            shared_archive_enabled=False, inactivity_minutes=30,
        )

    if phase == "provider-seed":
        if cut in {"non-runnable-rollback", "azure-deleted-owner"}:
            sibling = ConfigSubentry(
                data=subentry.data,
                subentry_type="conversation",
                title=_SIBLING,
                unique_id=None,
            )
            assert hass.config_entries.async_add_subentry(entry, sibling)
            await memory.async_add(_OWNER, _TARGET, "test", "explicit")
        snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
        if cut == "committed":
            private = await begin()
            await archive.async_make_private(private.session_id)
        if cut == "non-runnable-rollback":
            for record in await memory.async_list(_OWNER):
                await memory.async_delete(_OWNER, [record.memory_id])
            await memory.async_add(_OWNER, _PREVIOUS, "test", "explicit")
            invalid = dict(subentry.data)
            invalid.update({CONF_CHAT_MODEL: "gpt-6.1-terra", CONF_API_MODE: API_MODE_CHAT_COMPLETIONS})
            with pytest.raises(HomeAssistantError):
                validate_runtime_readiness(invalid, entry.data)
            assert hass.config_entries.async_update_subentry(entry, subentry, data=invalid)
            subentry = entry.subentries[subentry.subentry_id]
        original = {"connection": dict(entry.data), "config": dict(subentry.data)}
        snapshot["provider_connection"] = provider_target
        if cut in _AZURE_RESTORE_CUTS:
            snapshot["agent"]["config"]["azure_model"] = "gpt-4.1-mini"
        if cut != "provider-only":
            snapshot["agent"]["config"]["prompt"] = "Restore the provider and assistant as a pair"
        seed_path.write_text(json.dumps({
            "owner": subentry.subentry_id,
            "original": original, "config": snapshot["agent"]["config"],
            "artifact": backup.finalize_backup_snapshot(snapshot)["document"],
        }), encoding="utf-8")
        return

    seeded = json.loads(seed_path.read_text(encoding="utf-8"))
    if phase == "provider-verify":
        rollback = cut in {"applying", "non-runnable-rollback"}
        assert dict(entry.data) == (seeded["original"]["connection"] if rollback else _PROVIDER_TARGET)
        assert dict(subentry.data) == (seeded["original"]["config"] if rollback else seeded["config"])
        assert (entry.runtime_data.base_url.host == "recovery-gateway.example") is not rollback
        store = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
        assert await store.async_load() is None
        if cut == "non-runnable-rollback":
            assert [record.content for record in await memory.async_list(_OWNER)] == [_PREVIOUS]
            await _prove_healthy_sibling_turn(hass, entry)
        if cut == "committed":
            private = await begin()
            assert private.retention_state == "private"
            assert await archive.async_record_turn(
                private.session_id, run_id=None, user_text="Private after cold recovery",
                assistant_text="Hidden", successful=True,
            ) is None
        return

    async def pause():
        _pause(directory, "provider-restore-paused")
        await asyncio.Event().wait()

    original_write = restore_recovery._async_write_journal_verified
    original_persist = restore_recovery.async_persist_config_entries
    original_memory = memory.async_replace_backup

    async def boundary_memory(records):
        await original_memory(records)
        if cut == "non-runnable-rollback":
            assert [record.content for record in await memory.async_list(_OWNER)] == [_TARGET]
            await pause()

    async def boundary_journal(store, journal):
        verified = await original_write(store, journal)
        if verified and journal["phase"] == cut:
            await pause()
        return verified

    async def boundary_config(*args):
        await original_persist(*args)
        if cut in _AZURE_RESTORE_CUTS:
            assert dict(entry.data) == provider_target
            await pause()
        elif cut in {"core-written", "provider-only"}:
            await pause()

    with (
        patch.object(restore_recovery, "_async_write_journal_verified", boundary_journal),
        patch.object(restore_recovery, "async_persist_config_entries", boundary_config),
        patch.object(memory, "async_replace_backup", boundary_memory),
    ):
        sections = [transfer.SECTION_CONFIGURATION]
        if cut == "committed":
            sections.append(transfer.SECTION_CONVERSATION_ARCHIVE)
        if cut == "non-runnable-rollback":
            sections.append(transfer.SECTION_PERSISTENT_MEMORY)
        await transfer.async_restore_transfer(
            hass, entry, subentry, seeded["artifact"],
            sections=sections,
            provider_connection=provider_target,
            expected_provider_data=seeded["original"]["connection"],
        )
    raise AssertionError("provider restore returned before process kill")


async def _archive_boundary(hass, entry, directory, phase, cut):
    from custom_components.extended_openai_conversation_responses import (
        backup,
        conversation_archive,
        restore_disk,
        restore_recovery,
        transfer,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_ARCHIVE_RETENTION_DAYS,
    )

    subentry, _, _ = await _state(hass, entry)
    if phase == "archive-seed":
        hass.config_entries.async_update_subentry(
            entry, subentry, data={**subentry.data, CONF_ARCHIVE_RETENTION_DAYS: 90}
        )
        await hass.async_block_till_done()
        subentry = entry.subentries[subentry.subentry_id]
    archive = await conversation_archive.async_get_archive(
        hass, entry.entry_id, subentry.subentry_id
    )
    storage = archive._storage
    journal = restore_recovery._journal_store(hass, entry.entry_id, subentry.subentry_id)
    seed = directory / "archive-seed.json"

    if phase == "archive-seed":
        now = datetime.now(UTC)
        earlier = now.replace(day=1) - timedelta(days=1)

        async def replace(records):
            sessions, turns = [], []
            for label, when in records:
                stamp = when.isoformat()
                sessions.append(conversation_archive.ArchiveSession(
                    label, None, subentry.subentry_id, _OWNER, "user", "test", None,
                    stamp, stamp, label, 1, "retained",
                ))
                turns.append(conversation_archive.ArchiveTurn(
                    label, label, None, stamp, label, "response", True, 0,
                ))
            await archive.async_replace_backup(sessions, turns)

        await replace([("target-earlier", earlier), ("target-current", now)])
        snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
        seed.write_text(json.dumps({
            "artifact": backup.finalize_backup_snapshot(snapshot)["document"],
            "earlier_month": earlier.isoformat()[:7],
            "current_month": now.isoformat()[:7],
        }), encoding="utf-8")
        await replace([("previous-current", now)])
        return

    saved = json.loads(seed.read_text(encoding="utf-8"))
    earlier_file = Path(storage._partition_store(saved["earlier_month"]).path)
    current_file = Path(storage._partition_store(saved["current_month"]).path)

    async def verify():
        expected = {"target-earlier", "target-current"} if cut == "committed" else {"previous-current"}
        turns = (await archive.async_backup_data())["turns"]
        assert {turn["user_text"] for turn in turns} == expected
        assert current_file.is_file()
        assert earlier_file.is_file() == (cut == "committed")
        assert await journal.async_load() is None
        assert not list(directory.joinpath(".storage").glob("*" + restore_disk.RESTORE_STAGING_SUFFIX))

    if phase == "archive-verify":
        await verify()
        return

    original_write = conversation_archive.write_verified_store
    initial_write = True

    def after_first_partition(store, payload, **kwargs):
        nonlocal initial_write
        original_write(store, payload, **kwargs)
        if initial_write and Path(store.path) == earlier_file:
            initial_write = False
            if cut == "write-error":
                raise OSError("injected Archive write error")
            if cut == "partial":
                _pause(directory, "archive-restore-paused")
                Event().wait()

    original_journal = restore_recovery._async_write_journal_verified

    async def after_commit(store, data):
        result = await original_journal(store, data)
        if result and cut == "committed" and data["phase"] == "committed":
            _pause(directory, "archive-restore-paused")
            await asyncio.Event().wait()
        return result

    async def restore():
        await transfer.async_restore_transfer(
            hass, entry, subentry, saved["artifact"],
            sections=[transfer.SECTION_CONVERSATION_ARCHIVE], confirm_retention=True,
        )

    with (
        patch.object(conversation_archive, "write_verified_store", after_first_partition),
        patch.object(restore_recovery, "_async_write_journal_verified", after_commit),
    ):
        if cut == "write-error":
            with pytest.raises(backup.BackupError, match="previous agent state was recovered"):
                await restore()
            assert not initial_write
            await verify()
            return
        await restore()
    raise AssertionError("Archive restore returned before process kill")


async def _child(config_dir: Path, phase: str, cut: str) -> None:
    from custom_components.extended_openai_conversation_responses import (
        restore_disk,
        restore_recovery,
    )
    from custom_components.extended_openai_conversation_responses.memory import (
        PersistentMemory,
    )
    from homeassistant import bootstrap, runner

    if phase.startswith("archive-"):
        restore_disk.ARCHIVE_DISK_THRESHOLD = 1
        restore_recovery._STREAM_JOURNAL_BYTES = 1

    original_replace = PersistentMemory.async_replace_backup

    async def pause_recovery(self, records):
        await original_replace(self, records)
        _pause(config_dir, "recovery-paused")
        await asyncio.Event().wait()

    recovery_patch = (
        patch.object(PersistentMemory, "async_replace_backup", pause_recovery)
        if phase == "interrupt-recovery"
        else None
    )
    if recovery_patch:
        recovery_patch.start()
    try:
        hass = await bootstrap.async_setup_hass(
            runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=True)
        )
        assert hass is not None
        await hass.async_start()
        entry = await _ensure_entry(hass)
        if phase.startswith("provider-"):
            await _provider_boundary(hass, entry, config_dir, phase, cut)
        elif phase.startswith("archive-"):
            await _archive_boundary(hass, entry, config_dir, phase, cut)
        elif phase == "seed":
            await _seed(hass, entry, config_dir)
        elif phase == "verify":
            expected = _TARGET if cut == "committed" else _PREVIOUS
            assert await _observed(hass, entry) == (expected, expected)
            assert await _observed(hass, entry, title=_SIBLING) == (
                _SIBLING,
                _SIBLING,
            )
            subentry, _, _ = await _state(hass, entry)
            if cut == "committed":
                from custom_components.extended_openai_conversation_responses.function_configuration_repair import (
                    function_configuration_repair_state,
                )

                source = _quarantined_configuration()
                for key, value in source.items():
                    assert subentry.data[key] == value
                repair = function_configuration_repair_state(dict(subentry.data))
                assert repair is not None and len(repair.invalid) == 1
                assert (
                    repair.invalid[0]["tool"] == yaml.safe_load(source["functions"])[0]
                )
                assert len(repair.valid) == 1 and repair.valid[0]["enabled"] is False
            await _prove_healthy_sibling_turn(hass, entry)
            journal = restore_recovery._journal_store(
                hass, entry.entry_id, subentry.subentry_id
            )
            assert await journal.async_load() is None
        elif phase in {"acknowledge", "verify-acknowledged"}:
            subentry, memory, knowledge = await _state(hass, entry)
            assert (
                await restore_recovery._journal_store(
                    hass, entry.entry_id, subentry.subentry_id
                ).async_load()
                is None
            )
            if phase == "acknowledge":
                assert await _observed(hass, entry) == (_PREVIOUS, _PREVIOUS)
                await memory.async_add(
                    _OWNER, "ACKNOWLEDGED AFTER REPAIR", "test", "explicit"
                )
                await knowledge.async_create(
                    "ACKNOWLEDGED AFTER REPAIR", "", "ACKNOWLEDGED AFTER REPAIR"
                )
            else:
                records = await memory.async_list(_OWNER)
                sources = await knowledge.async_list()
                assert {record.content for record in records} == {
                    _PREVIOUS,
                    "ACKNOWLEDGED AFTER REPAIR",
                }
                assert {
                    (await knowledge.async_get(source["source_id"])).content
                    for source in sources
                } == {_PREVIOUS, "ACKNOWLEDGED AFTER REPAIR"}
                assert await _observed(hass, entry, title=_SIBLING) == (
                    _SIBLING,
                    _SIBLING,
                )
        elif phase == "quarantine":
            from custom_components.extended_openai_conversation_responses.agent_maintenance import (
                get_agent_maintenance_gate,
            )
            from custom_components.extended_openai_conversation_responses.management_ui import (
                async_management_command,
            )
            from custom_components.extended_openai_conversation_responses.memory import (
                async_get_memory,
            )
            from homeassistant.components import conversation
            from homeassistant.core import Context
            from homeassistant.exceptions import HomeAssistantError

            affected = next(s for s in entry.subentries.values() if s.title != _SIBLING)
            gate = get_agent_maintenance_gate(
                hass, entry.entry_id, affected.subentry_id
            )
            assert gate.recovery_required
            with pytest.raises(HomeAssistantError, match="recovery"):
                await async_get_memory(hass, entry.entry_id, affected.subentry_id)
            admin = await hass.auth.async_create_user(
                "Recovery administrator", group_ids=["system-admin"]
            )
            with pytest.raises(HomeAssistantError, match="recovery"):
                await async_management_command(
                    hass,
                    admin.id,
                    True,
                    {
                        "section": "configuration",
                        "action": "save",
                        "config": {"prompt": "UNSAFE"},
                        "entry_id": entry.entry_id,
                        "subentry_id": affected.subentry_id,
                    },
                )
            assert await _observed(hass, entry, title=_SIBLING) == (_SIBLING, _SIBLING)
            agents = list(hass.data[conversation.DATA_COMPONENT].entities)
            assert not any(
                getattr(agent, "subentry", None) == affected for agent in agents
            )
            sibling_agent = next(
                agent
                for agent in agents
                if getattr(getattr(agent, "subentry", None), "title", None) == _SIBLING
            )
            markers = []

            async def record_service(call):
                markers.append(call.data["message"])

            hass.services.async_register("recovery_probe", "record", record_service)
            await sibling_agent._request_rules.async_create(
                {
                    "name": "Healthy sibling",
                    "enabled": True,
                    "phrases": ["prove sibling health"],
                    "match_type": "equals",
                    "action_type": "local_action",
                    "action": {
                        "actions": [
                            {
                                "action": "recovery_probe.record",
                                "data": {"message": "HEALTHY"},
                            }
                        ]
                    },
                }
            )
            result = await conversation.async_converse(
                hass=hass,
                text="prove sibling health",
                conversation_id=None,
                context=Context(),
                language="en",
                agent_id=sibling_agent.entity_id,
            )
            assert result.response.error_code is None
            assert markers == ["HEALTHY"]
        elif phase == "restore":
            subentry, memory, _ = await _state(hass, entry)
            target = json.loads(
                (config_dir / "target-backup.json").read_text(encoding="utf-8")
            )
            original_write = restore_recovery._async_write_journal_verified
            original_memory = memory.async_replace_backup

            async def pause_journal(store, journal):
                saved = await original_write(store, journal)
                if saved and journal["phase"] == cut:
                    _pause(config_dir, "restore-paused")
                    await asyncio.Event().wait()
                return saved

            async def pause_partial(records):
                await original_memory(records)
                _pause(config_dir, "restore-paused")
                await asyncio.Event().wait()

            with patch.object(
                restore_recovery, "_async_write_journal_verified", pause_journal
            ):
                if cut == "partial":
                    with patch.object(memory, "async_replace_backup", pause_partial):
                        await restore_recovery.async_restore_backup_recoverably(
                            hass, entry, subentry, target
                        )
                else:
                    await restore_recovery.async_restore_backup_recoverably(
                        hass, entry, subentry, target
                    )
            raise AssertionError("restore returned before process kill")
        else:
            raise AssertionError(f"unexpected child phase {phase}")
        await hass.async_stop()
    finally:
        if recovery_patch:
            recovery_patch.stop()


def _configuration(name: str) -> str:
    """Isolate child HA HTTP from any running instance on the host."""
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    return f"homeassistant:\n  name: {name}\nhttp:\n  server_port: {port}\n"


def _env(config_dir: Path, phase: str, cut: str) -> dict[str, str]:
    return child_process_env(
        __file__,
        {_PHASE: phase, _CUT: cut, _CONFIG: str(config_dir)},
        working_directory=config_dir,
    )


def _run(config_dir: Path, phase: str, cut: str) -> None:
    result = run_python_child(
        __file__,
        cwd=config_dir,
        extra_env={_PHASE: phase, _CUT: cut, _CONFIG: str(config_dir)},
        timeout=75,
    )
    assert result.returncode == 0, f"{phase} failed:\n{result.stdout}\n{result.stderr}"


def _kill_at(config_dir: Path, phase: str, cut: str, marker: str) -> None:
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=config_dir,
        env=_env(config_dir, phase, cut),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(450):
            if (config_dir / marker).exists():
                break
            if process.poll() is not None:
                output, _ = process.communicate()
                raise AssertionError(f"{phase}/{cut} exited before {marker}:\n{output}")
            time.sleep(0.1)
        else:
            raise AssertionError(f"{phase}/{cut} did not reach {marker}")
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        (config_dir / marker).unlink(missing_ok=True)


@pytest.mark.parametrize(
    ("cut", "interrupt_recovery"),
    [("applying", False), ("partial", False), ("committed", False), ("partial", True)],
)
@pytest.mark.usefixtures("socket_enabled")
def test_restore_transaction_converges_after_process_kills(
    tmp_path: Path, cut: str, interrupt_recovery: bool
) -> None:
    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    config_dir = tmp_path / "ha-config"
    destination = config_dir / "custom_components" / DOMAIN
    destination.parent.mkdir(parents=True)
    _stage_component(source, destination)
    config = config_dir / "configuration.yaml"
    configuration = _configuration("Restore Process Boundary")
    config.write_text(configuration, encoding="utf-8")
    _run(config_dir, "seed", cut)
    _kill_at(config_dir, "restore", cut, "restore-paused")
    if interrupt_recovery:
        _kill_at(config_dir, "interrupt-recovery", cut, "recovery-paused")
    _run(config_dir, "verify", cut)
    if cut == "committed" and not interrupt_recovery:
        # Only committed recovery retains the imported quarantine. This second
        # fresh startup reads that configuration before recovery can alter it.
        _run(config_dir, "verify", cut)
    assert config.read_text(encoding="utf-8") == configuration


@pytest.mark.parametrize(
    "cut",
    ["applying", "committed", "core-written", "provider-only", "non-runnable-rollback",
     "azure-committed", "azure-deleted-owner"],
)
@pytest.mark.usefixtures("socket_enabled")
def test_provider_restore_pairs_credentials_and_assistant_across_process_kill(tmp_path, cut):
    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    destination = tmp_path / "custom_components" / DOMAIN
    destination.parent.mkdir()
    _stage_component(source, destination)
    (tmp_path / "configuration.yaml").write_text(_configuration("Provider Pair Recovery"), encoding="utf-8")
    _run(tmp_path, "provider-seed", cut)
    _kill_at(tmp_path, "provider-restore", cut, "provider-restore-paused")
    if cut in _AZURE_RESTORE_CUTS:
        owner_id = json.loads(
            (tmp_path / "provider-seed.json").read_text(encoding="utf-8")
        )["owner"]
        config = tmp_path / ".storage" / "core.config_entries"
        envelope = json.loads(config.read_text(encoding="utf-8"))
        (entry,) = [
            item for item in envelope["data"]["entries"] if item["domain"] == DOMAIN
        ]
        assert entry["data"]["base_url"] == "https://release-restore.openai.azure.com"
        assert "api_provider" not in entry["data"]
        if cut == "azure-deleted-owner":
            subentries = entry["subentries"]
            assert any(item["subentry_id"] == owner_id for item in subentries)
            entry["subentries"] = [
                item for item in subentries if item["subentry_id"] != owner_id
            ]
            config.write_text(json.dumps(envelope), encoding="utf-8")
    _run(tmp_path, "provider-verify", cut)


@pytest.mark.parametrize("cut", ["write-error", "partial", "committed"])
@pytest.mark.usefixtures("socket_enabled")
def test_disk_backed_archive_rollback_and_cold_recovery(tmp_path, cut):
    source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
    destination = tmp_path / "custom_components" / DOMAIN
    destination.parent.mkdir()
    _stage_component(source, destination)
    (tmp_path / "configuration.yaml").write_text(_configuration("Archive Restore"), encoding="utf-8")
    _run(tmp_path, "archive-seed", cut)
    if cut == "write-error":
        _run(tmp_path, "archive-restore", cut)
    else:
        _kill_at(tmp_path, "archive-restore", cut, "archive-restore-paused")
    _run(tmp_path, "archive-verify", cut)


if __name__ == "__main__" and os.environ.get(_PHASE):
    directory = Path(os.environ[_CONFIG]).resolve()
    sys.path.insert(0, str(directory))
    _assert_source_component(directory)
    asyncio.run(_child(directory, os.environ[_PHASE], os.environ[_CUT]))
