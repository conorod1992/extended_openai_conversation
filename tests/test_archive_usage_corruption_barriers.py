"""Damaged Archive and Usage files survive reads, later writes and restart."""

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ConversationArchive,
    HomeAssistantArchiveStorage,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from custom_components.extended_openai_conversation_responses.usage import (
    RequestUsage,
    UsageManager,
    _UsageStore,
)
from homeassistant.exceptions import UnsupportedStorageVersionError
from tests.test_conversation_archive import _session, _turn


async def test_archive_replacement_checks_newer_months_before_touching_healthy_months(hass):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    months = {"2026-09", "2026-10"}
    originals = {}
    for month in sorted(months):
        await storage.async_save_partition(month, {"turns": [asdict(_turn())]})
        path = Path(storage._partition_store(month).path)
        if month == "2026-10":
            data = json.loads(path.read_bytes())
            data["version"] += 1
            path.write_text(json.dumps(data), encoding="utf-8")
        originals[path] = path.read_bytes()

    async with get_agent_maintenance_gate(hass, "entry", "agent").exclusive():
        with pytest.raises(UnsupportedStorageVersionError):
            await storage.async_write_restore_partitions({}, months)

    assert {path: path.read_bytes() for path in originals} == originals


async def test_null_legacy_usage_mirror_keeps_healthy_canonical_totals(hass):
    stores = [
        _UsageStore(hass, 1, f"null.mirror.usage.{name}", atomic_writes=True)
        for name in ("totals", "daily")
    ]
    initial = UsageManager(*stores)
    await initial.async_initialize()
    await initial.async_record_conversation()
    mirror = Path(stores[0].path)
    damaged = json.loads(mirror.read_bytes())
    damaged["data"] = None
    mirror.write_text(json.dumps(damaged), encoding="utf-8")

    manager = UsageManager(*stores)
    await manager.async_initialize()
    assert manager.lifetime_available
    assert manager.totals.conversation_count == 1
    await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=20))
    await manager.async_shutdown()

    assert json.loads(mirror.read_bytes()) == damaged
    reloaded = UsageManager(*stores)
    await reloaded.async_initialize()
    assert reloaded.totals.total_tokens == 20


async def test_archive_privacy_purge_preserves_unrelated_damaged_material(hass):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    private = asdict(_session("private", retention_state="private"))
    damaged = {"session_id": [], "recoverable": "session evidence"}
    metadata = {
        "sessions": [private, damaged],
        "partitions": ["2026-09"],
        "opaque": "metadata evidence",
    }
    raw_turn = {"recoverable": "turn evidence"}
    await storage.async_save_metadata(metadata)
    await storage.async_save_partition(
        "2026-09",
        {"turns": [asdict(_turn("private")), raw_turn], "opaque": "partition evidence"},
    )
    for _ in range(2):
        manager = ConversationArchive(storage, "agent")
        await manager.async_initialize()
        assert manager.stats()["storage_repair_required"]
        loaded = await storage.async_load_metadata()
        assert loaded == {**metadata, "sessions": [{**private, "title": ""}, damaged]}
        assert await storage.async_load_partition("2026-09") == {
            "turns": [raw_turn],
            "opaque": "partition evidence",
        }


async def test_usage_replacement_clears_barrier_only_after_all_authoritative_writes(
    hass, monkeypatch
):
    stores = [
        _UsageStore(hass, 1, f"replace.usage.{name}", atomic_writes=True)
        for name in ["totals", "daily", "details"]
    ]
    await stores[2].async_save({"requests": [{"recoverable": "damaged"}], "runs": []})
    manager = UsageManager(*stores)
    await manager.async_initialize()
    # Validate an independent clean generation, never the salvaged damaged one.
    clean = UsageManager(_UsageStore(hass, 1, "clean.usage", atomic_writes=True))
    await clean.async_initialize()
    replacement = manager.validate_backup_data(await clean.async_backup_data(), "agent")
    evidence = Path(stores[2].path).read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(
            stores[2], "async_save", AsyncMock(side_effect=OSError("details failed"))
        )
        with pytest.raises(OSError, match="details failed"):
            await manager.async_replace_backup(*replacement)
    assert Path(stores[2].path).read_bytes() == evidence
    with pytest.raises(ValueError, match="needs repair"):
        await manager.async_backup_data()
    await manager.async_replace_backup(*replacement)
    assert "storage_repair_required" not in manager.persistence_status()
    assert (await manager.async_backup_data())["requests"] == []


@pytest.mark.parametrize(
    "damage", ["session", "turn", "duplicate", "container", "metadata", "partition", "missing_index"]
)
async def test_archive_native_evidence_survives_mutation_and_restart(hass, damage):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    metadata = {
        "sessions": [asdict(_session())],
        "active": {},
        "partitions": ["2026-09"],
    }
    payload = {"turns": [asdict(_turn())]}
    if damage == "session":
        metadata["sessions"].append({"recoverable": "session evidence"})
    elif damage == "turn":
        payload["turns"].append({"recoverable": "turn evidence"})
    elif damage == "duplicate":
        payload["turns"].append({**asdict(_turn()), "user_text": "Other fact"})
    elif damage == "container":
        payload["turns"] = {"recoverable": payload["turns"]}
    elif damage == "metadata":
        metadata["active"] = {"recoverable": ["bad binding"]}
    elif damage == "missing_index":
        del metadata["partitions"]
    else:
        metadata["partitions"].append("2026-13")
    await storage.async_save_metadata(metadata)
    await storage.async_save_partition("2026-09", payload)
    paths = [
        Path(storage._metadata.path),
        Path(storage._partition_store("2026-09").path),
    ]
    original = [path.read_bytes() for path in paths]
    for _ in range(2):
        manager = ConversationArchive(storage, "agent")
        await manager.async_initialize()
        assert manager.stats()["storage_repair_required"]
        for operation in [manager.async_backup_data, manager.async_recovery_data]:
            with pytest.raises(ValueError, match="needs repair"):
                await operation()
        with pytest.raises(ValueError, match="needs repair"):
            await manager.async_delete_session("user:alice", "session-1")
        assert [path.read_bytes() for path in paths] == original
    # A complete validated replacement remains available to journal recovery.
    await manager.async_replace_backup([_session()], [_turn()])
    assert "storage_repair_required" not in manager.stats()
    assert len((await manager.async_backup_data())["turns"]) == 1


@pytest.mark.parametrize(
    "index",
    [None, [], ["2026-08"]],
    ids=["missing-store", "empty-index", "incomplete-index"],
)
async def test_archive_preserves_unindexed_native_transcripts(hass, index):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    if index is not None:
        await storage.async_save_metadata(
            {"sessions": [], "active": {}, "partitions": index}
        )
        for month in index:
            await storage.async_save_partition(month, {"turns": []})
    await storage.async_save_partition("2026-09", {"turns": [asdict(_turn())]})
    path = Path(storage._partition_store("2026-09").path)
    evidence = path.read_bytes()
    archive = ConversationArchive(storage, "agent")
    await archive.async_initialize()
    assert archive.stats()["storage_repair_required"]
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_begin_session(
            "new-session",
            user_scope("alice", source="authenticated_user"),
            "new-session",
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=30,
        )
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_backup_data()
    assert path.read_bytes() == evidence
    await archive.async_replace_backup([], [])
    restarted = ConversationArchive(storage, "agent")
    await restarted.async_initialize()
    assert not restarted.stats().get("storage_repair_required")


@pytest.mark.parametrize("emergency_mode", [False, True])
async def test_archive_accepts_an_empty_or_intentionally_unreadable_partition(
    hass, emergency_mode
):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    await storage.async_save_partition(
        "2026-09", {"turns": [asdict(_turn())] if emergency_mode else []}
    )
    if emergency_mode:
        storage._metadata.set_load_empty()
    archive = ConversationArchive(storage, "agent")
    await archive.async_initialize()
    assert not archive.stats().get("storage_repair_required")
    assert (await archive.async_backup_data())["turns"] == []


@pytest.mark.parametrize(
    "category",
    ["totals", "days", "request", "duplicate", "container", "unreadable", "envelope", "null"],
)
async def test_usage_native_evidence_survives_immediate_delayed_and_shutdown_writes(
    hass, monkeypatch, category
):
    stores = [
        _UsageStore(hass, 1, f"corrupt.usage.{name}", atomic_writes=True)
        for name in ["totals", "daily", "details"]
    ]
    totals = {"conversation_count": 3}
    daily = {"days": {}}
    details = {"requests": [], "runs": []}
    if category == "totals":
        totals["conversation_count"] = "recoverable"
    elif category == "days":
        daily["days"] = {"2026-09-01": {"api_request_count": "broken"}}
    elif category == "container":
        details["requests"] = {"recoverable": "details"}
    elif category == "duplicate":
        # Obtain a genuine durable request shape through the production writer.
        from tests.test_usage import _residual_request

        raw = asdict(_residual_request("duplicate", "2026-10-29T00:00:00+00:00"))
        details["requests"] = [raw, deepcopy(raw)]
    else:
        details["requests"] = [{"recoverable": "request evidence"}]
    for store, data in zip(stores, [totals, daily, details], strict=True):
        await store.async_save(data)
    paths = [Path(store.path) for store in stores]
    if category == "envelope":
        paths[2].write_bytes(b'{"unexpected": 1}')
    elif category == "null":
        envelope = json.loads(paths[2].read_bytes())
        paths[2].write_text(json.dumps({**envelope, "data": None}), encoding="utf-8")
    original = [path.read_bytes() for path in paths]
    detail_evidence = paths[2]
    if category == "unreadable":
        detail_evidence = paths[2].with_name(f"{paths[2].name}.corrupt.test")
        paths[2].rename(detail_evidence)
    aggregates_damaged = category in {"totals", "days"}
    for completed in range(2):
        manager = UsageManager(*stores)
        await manager.async_initialize()
        assert manager.persistence_status()["storage_repair_required"]
        assert manager.totals.total_tokens == (0 if aggregates_damaged else 20 * completed)
        with pytest.raises(ValueError, match="needs repair"):
            await manager.async_backup_data()
        with pytest.raises(ValueError, match="needs repair"):
            await manager._async_save_details()
        if aggregates_damaged:
            with pytest.raises(ValueError, match="needs repair"):
                await manager._async_save_aggregates()
        # Routine telemetry schedules only the stores whose data can be replaced.
        with monkeypatch.context() as fault:
            schedule = AsyncMock(return_value=True)
            fault.setattr(manager, "_schedule_aggregate_snapshots", schedule)
            await manager._async_save_safely(
                "request aggregates", manager._async_save_aggregates
            )
            assert schedule.call_count == int(not aggregates_damaged)
        if category in {"request", "duplicate"}:
            with pytest.raises(ValueError, match="confirmation"):
                await manager.async_clear_details(confirm=False)
        else:
            with pytest.raises(ValueError, match="needs repair"):
                await manager.async_clear_details(confirm=True)
        retained = (len(manager.requests), len(manager.runs))
        async with manager.async_run():
            await manager.async_record_request(
                successful=True, usage=RequestUsage(total_tokens=20)
            )
        assert (len(manager.requests), len(manager.runs)) == retained
        await manager.async_shutdown()
        assert manager._stopping
        assert not manager.persistence_status()["survives_restart"]
        assert detail_evidence.read_bytes() == original[2]
        if category == "unreadable":
            assert not paths[2].exists()
        if aggregates_damaged:
            assert [path.read_bytes() for path in paths[:2]] == original[:2]
    if category in {"request", "duplicate"}:
        manager = UsageManager(*stores)
        await manager.async_initialize()
        aggregates = [path.read_bytes() for path in paths[:2]]
        await manager.async_clear_details(confirm=True)
        assert [path.read_bytes() for path in paths[:2]] == aggregates
        reloaded = UsageManager(*stores)
        await reloaded.async_initialize()
        assert reloaded.persistence_status()["survives_restart"]
        assert reloaded.requests == reloaded.runs == []
        assert reloaded.totals.total_tokens == 40


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"x" * 4097,
        b'{"version":999,"key":"wrong","data":{"turns":[]}}',
    ],
    ids=["malformed-json", "oversized", "unrecognized-envelope"],
)
async def test_unindexed_unreadable_archive_partition_is_not_treated_as_empty(
    hass, raw
):
    storage = HomeAssistantArchiveStorage(hass, "entry", "agent")
    await storage.async_save_metadata(
        {"sessions": [], "active": {}, "partitions": []}
    )
    path = Path(storage._partition_store("2026-09").path)
    path.write_bytes(raw)
    archive = ConversationArchive(storage, "agent")
    await archive.async_initialize()
    assert archive.stats()["storage_repair_required"]
    with pytest.raises(ValueError, match="needs repair"):
        await archive.async_backup_data()
    assert path.read_bytes() == raw
