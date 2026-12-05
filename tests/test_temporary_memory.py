"""Temporary-memory lifecycle, ownership, and safety tests."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import temporary_memory
from custom_components.extended_openai_conversation_responses.const import (
    CONF_PROMPT,
    CONF_TEMPORARY_MEMORY,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    _ACTIVE_TURN,
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    DuplicateMemoryEdit,
)
from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    execution_attempt,
)
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    mutation_failure,
)
from custom_components.extended_openai_conversation_responses.scope import (
    unretained_scope,
)
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    MAX_ACTIVE_RECORDS,
    MAX_CONTENT_LENGTH,
    MAX_DELETE_RECORDS,
    MAX_INJECT_CHARACTERS,
    MAX_INJECT_RECORDS,
    TemporaryMemory,
    TemporaryMemoryRecord,
    temporary_memory_tools,
)
from homeassistant.util import dt as dt_util


class Storage:
    def __init__(self, data=None):
        self.data = data

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


async def test_temporary_search_ranks_whole_words_and_keeps_unspaced_search():
    memory = TemporaryMemory(Storage())
    for owner, content in (
        ("user:alice", "My bus travel pass expires Friday"),
        ("user:alice", "The minibus passengers are arriving Thursday"),
        ("user:bob", "I bought a bus pass"),
        ("user:alice", "我明天要搭巴士去上班"),
    ):
        await memory.async_add_owned(owner, content, future())
    (best,) = await memory.async_search("bus pass", limit=1, owner_scope_id="user:alice")
    assert best.content == "My bus travel pass expires Friday"
    (best,) = await memory.async_search("巴士", limit=1, owner_scope_id="user:alice")
    assert best.content == "我明天要搭巴士去上班"


@pytest.mark.parametrize(
    ("query", "matching", "unrelated"),
    [("C++", "C++ assignment", "C# assignment"), ("İzmir", "İzmir tickets", "I have plans")],
)
async def test_temporary_search_retains_punctuation_and_combining_marks(query, matching, unrelated):
    owner = "user:alice"
    memory = TemporaryMemory(Storage())
    await memory.async_add_owned(owner, matching, future())
    await memory.async_add_owned(owner, unrelated, future())
    assert [row.content for row in await memory.async_search(query, owner_scope_id=owner)] == [matching]


async def test_temporary_search_scores_phrases_within_each_field():
    owner = "user:alice"
    memory = TemporaryMemory(Storage())
    await memory.async_add_owned(owner, "The bus pass expires Friday", future())
    await memory.async_add_owned(owner, "Renew Friday", future(), "bus pass")
    await memory.async_add_owned(owner, "Take the bus", future(0.5), "pass")

    results = await memory.async_search("bus pass", owner_scope_id=owner)
    assert {record.content for record in results[:2]} == {"The bus pass expires Friday", "Renew Friday"}
    assert results[2].content == "Take the bus"


async def test_search_finds_active_owned_facts_outside_injection_after_restart():
    now = dt_util.utcnow()
    expires = (now + timedelta(hours=2)).isoformat()
    storage = Storage({"records": [
        _record("outside-window", content="Orchid watering code", expires_at=expires)
        | {"updated_at": (now - timedelta(hours=1)).isoformat()},
        _record("foreign", content="Orchid watering code", owner_scope_id="user:bob", expires_at=expires),
        _record("expired", content="Orchid watering code", expires_at=(now - timedelta(hours=1)).isoformat()),
        *[
            _record(str(index), content=f"Other retained fact {index}",
                expires_at=(now + timedelta(hours=1)).isoformat())
            for index in range(MAX_INJECT_RECORDS)
        ],
    ]})
    for _ in range(2):
        memory = TemporaryMemory(storage)
        active = await memory.async_active("device:kitchen", owner_scope_id="user:alice")
        assert "outside-window" not in {record.memory_id for record in active}
        assert [row.memory_id for row in await memory.async_search(
            "ORCHID", owner_scope_id="user:alice",
        )] == ["outside-window"]
        assert [row.memory_id for row in await memory.async_search(
            "orchid", owner_scope_id="user:bob",
        )] == ["foreign"]
        with pytest.raises(ValueError, match="limit"):
            await memory.async_search("orchid", limit=True, owner_scope_id="user:alice")
        with pytest.raises(ValueError, match="query"):
            await memory.async_search("x" * 513, owner_scope_id="user:alice")
        with pytest.raises(ValueError, match="query"):
            await memory.async_search("  ", owner_scope_id="user:alice")


async def test_exact_temporary_add_and_equivalent_expiry_edit_keep_revision():
    storage = Storage()
    storage.async_save = AsyncMock(wraps=storage.async_save)
    memory = TemporaryMemory(storage)
    expiry = future()
    original = await memory.async_add_owned("user:alice", "Spare key", expiry)
    first = original["memory"]
    other = await memory.async_add_owned("user:alice", "Different fact", expiry, "other")
    await memory.async_update_owned(
        "user:alice", other["memory"]["memory_id"], "Spare key", None, None
    )
    storage.async_save.reset_mock()
    equivalent = expiry.replace("+00:00", "Z")
    result = await memory.async_add_owned("user:alice", "Spare key", equivalent)
    assert result == {"status": "unchanged", "memory": first}
    edited = await memory.async_update_owned(
        "user:alice", first["memory_id"], None, equivalent, None,
        expected_revision=first["updated_at"],
    )
    assert edited.updated_at == first["updated_at"]
    assert edited.expires_at == first["expires_at"]
    storage.async_save.assert_not_awaited()


async def test_expired_record_does_not_count_as_requested_delete():
    memory = TemporaryMemory(Storage())
    added = await memory.async_add_owned("user:alice", "Expiring fact", future())
    memory_id = added["memory"]["memory_id"]
    memory._records[memory_id] = replace(
        memory._records[memory_id],
        expires_at=(dt_util.utcnow() - timedelta(seconds=1)).isoformat(),
    )
    assert await memory.async_delete_owned("user:alice", [memory_id]) == 0


@pytest.mark.parametrize("failure", [None, "cleanup", "mutation"])
async def test_expiry_persistence_never_owns_add_receipt(failure):
    expired = _record("expired", expires_at=(dt_util.utcnow() - timedelta(seconds=1)).isoformat())

    class FaultStorage(Storage):
        async def async_save(self, data):
            phase = "mutation" if data["records"] else "cleanup"
            if phase == failure:
                raise OSError(phase)
            await super().async_save(data)

    storage = FaultStorage({"records": [expired]})
    manager = TemporaryMemory(storage)
    entity = SimpleNamespace()
    call = SimpleNamespace(tool_name="add_temporary_memory", tool_args={})
    with execution_attempt(entity, call, {}) as attempt:
        if failure:
            with pytest.raises(OSError, match=failure) as error:
                await manager.async_add("user:alice", "New fact", future(), owner_scope_id="user:alice")
            if failure == "cleanup":
                assert mutation_failure(error.value) is None
                assert attempt.outcome == "rejected"
                assert not attempt.receipts
                assert storage.data == {"records": [expired]}
            else:
                assert mutation_failure(error.value).outcome == "uncertain"
                assert attempt.outcome == "uncertain"
                assert len(attempt.receipts) == 1
        else:
            result = await manager.async_add("user:alice", "New fact", future(), owner_scope_id="user:alice")
            assert result["status"] == "created"
            assert attempt.outcome == "completed"
            assert len(attempt.receipts) == 1


async def test_missing_records_cannot_be_interpreted_as_empty():
    from custom_components.extended_openai_conversation_responses.persistence_hardening import (
        StorageRepairRequired,
    )

    data = {"recoverable": ["original contents"]}
    storage = Storage(data)
    memory = TemporaryMemory(storage)
    with pytest.raises(StorageRepairRequired):
        await memory.async_initialize()
    with pytest.raises(StorageRepairRequired):
        await memory.async_add(
            "device:kitchen", "New fact", future(), owner_scope_id="user:alice"
        )
    assert storage.data == data


@pytest.mark.parametrize("committed", [False, True])
async def test_invalidated_add_recovers_authoritative_generation(committed):
    class FaultStorage(Storage):
        fault = False

        async def async_load(self):
            if self.fault:
                raise OSError("Unreadable generation")
            return deepcopy(self.data)

        async def async_save(self, data):
            if not self.fault or committed:
                self.data = deepcopy(data)
            if self.fault:
                raise OSError("Lost write acknowledgement")

    storage = FaultStorage({"records": [stored_record(0), stored_record(1, owner_scope_id="user:bob")]})
    memory = TemporaryMemory(storage)
    await memory.async_initialize()
    storage.fault = True
    with pytest.raises(OSError):
        await memory.async_add("device:kitchen", "Unacknowledged fact", future(), owner_scope_id="user:alice")
    assert not memory.initialized
    durable = deepcopy(storage.data)
    with pytest.raises(OSError, match="Unreadable"):
        await memory.async_add("device:kitchen", "Unsafe fact", future(), owner_scope_id="user:alice")
    assert storage.data == durable
    storage.fault = False
    result = await memory.async_add("device:kitchen", "Healthy fact", future(), owner_scope_id="user:alice")
    assert result["status"] == "created"
    assert {row["memory_id"] for row in durable["records"]} <= set(memory._records)
    assert len(storage.data["records"]) == 3 + int(committed)


def future(hours=1) -> str:
    return (dt_util.utcnow() + timedelta(hours=hours)).isoformat()


def stored_record(
    index: int,
    *,
    scope_id: str = "device:kitchen",
    owner_scope_id: str | None = "user:alice",
    content_length: int = 32,
) -> dict:
    now = dt_util.utcnow() + timedelta(seconds=index)
    return {
        "memory_id": f"memory-{index:03d}",
        "scope_id": scope_id,
        "owner_scope_id": owner_scope_id,
        "content": f"fact-{index:03d}-" + ("x" * content_length),
        "category": "general",
        "source": "automatic",
        "expires_at": future(24),
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }


@pytest.mark.parametrize("difference", ["category", "source", "expiry", "scope", None])
async def test_management_edit_duplicate_checks_temporary_identity(difference):
    expiry = future()
    original = stored_record(0)
    peer = stored_record(1) | {
        "content": "Existing",
        "source": "manual",
        "expires_at": expiry,
    }
    original |= {"source": "manual", "expires_at": expiry}
    if difference == "category":
        peer["category"] = "other"
    elif difference == "source":
        peer["source"] = "automatic"
    elif difference == "expiry":
        peer["expires_at"] = future(2)
    elif difference == "scope":
        peer["scope_id"] = "device:office"
    storage = Storage({"records": [original, peer]})
    memory = TemporaryMemory(storage)
    fields = ("user:alice", original["memory_id"], "Existing", None, None)
    if difference is None:
        with pytest.raises(DuplicateMemoryEdit):
            await memory.async_update_owned(*fields, confirm_duplicate=False)
        assert storage.data["records"][0]["content"] == original["content"]
    else:
        updated = await memory.async_update_owned(*fields, confirm_duplicate=False)
        assert updated.content == "Existing"


async def test_active_records_are_owned_persisted_and_bounded() -> None:
    storage = Storage()
    memory = TemporaryMemory(storage)
    await memory.async_initialize()
    created = await memory.async_add(
        "device:kitchen",
        "Cooking pasta",
        future(),
        "activity",
        owner_scope_id="user:alice",
    )
    assert [
        item.content
        for item in await memory.async_active(
            "device:kitchen", owner_scope_id="user:alice"
        )
    ] == ["Cooking pasta"]
    assert await memory.async_active("device:kitchen", owner_scope_id="user:bob") == []

    restored = TemporaryMemory(Storage(storage.data))
    await restored.async_initialize()
    assert (
        len(
            await restored.async_active(
                "conversation:fresh", owner_scope_id="user:alice"
            )
        )
        == 1
    )
    assert (
        await restored.async_delete(
            "conversation:other",
            [created["memory"]["memory_id"]],
            owner_scope_id="user:bob",
        )
        == 0
    )


async def test_noop_automatic_update_keeps_prompt_order_and_storage():
    records = [stored_record(index) for index in range(31)]
    storage = Storage({"records": records})
    memory = TemporaryMemory(storage)
    await memory.async_initialize()
    owner = {"owner_scope_id": "user:alice"}
    before = await memory.async_active("device:kitchen", **owner)
    assert len(before) == 30
    oldest = records[0]
    assert all(record.memory_id != oldest["memory_id"] for record in before)
    await memory.async_update(
        "device:kitchen", oldest["memory_id"], None, None, None,
        source="automatic", **owner,
    )
    assert await memory.async_active("device:kitchen", **owner) == before
    assert storage.data == {"records": records}


async def test_same_continuity_scope_is_isolated_by_resolved_owner() -> None:
    memory = TemporaryMemory(Storage())
    await memory.async_initialize()

    alice = await memory.async_add(
        "device:kitchen",
        "Alice is waiting for a parcel",
        future(),
        "delivery",
        owner_scope_id="user:alice",
    )
    bob = await memory.async_add(
        "device:kitchen",
        "Bob is cooking pasta",
        future(),
        "activity",
        owner_scope_id="user:bob",
    )

    assert [
        item.content
        for item in await memory.async_active(
            "conversation:new-alice", owner_scope_id="user:alice"
        )
    ] == ["Alice is waiting for a parcel"]
    assert [
        item.content
        for item in await memory.async_active(
            "conversation:new-bob", owner_scope_id="user:bob"
        )
    ] == ["Bob is cooking pasta"]

    with pytest.raises(ValueError, match="temporary memory not found"):
        await memory.async_update(
            "conversation:new-alice",
            bob["memory"]["memory_id"],
            "Alice changed Bob's fact",
            None,
            None,
            owner_scope_id="user:alice",
        )
    assert (
        await memory.async_delete(
            "conversation:new-bob",
            [alice["memory"]["memory_id"]],
            owner_scope_id="user:bob",
        )
        == 0
    )


async def test_missing_or_invalid_owner_never_becomes_a_wildcard() -> None:
    memory = TemporaryMemory(Storage())
    await memory.async_initialize()

    assert await memory.async_active("device:kitchen") == []
    with pytest.raises(ValueError, match="resolved Personal or Shared owner"):
        await memory.async_add("device:kitchen", "Cooking pasta", future())
    with pytest.raises(ValueError, match="resolved Personal or Shared owner"):
        await memory.async_add(
            "device:kitchen",
            "Cooking pasta",
            future(),
            owner_scope_id="device:kitchen",
        )


@pytest.mark.parametrize(
    ("scope_id", "expected_owner"),
    [
        ("user:alice", "user:alice"),
        ("shared:household", "shared:household"),
    ],
)
async def test_canonical_legacy_scope_gains_matching_owner_on_load(
    scope_id: str, expected_owner: str
) -> None:
    record = stored_record(1, scope_id=scope_id, owner_scope_id=None)
    memory = TemporaryMemory(Storage({"records": [record]}))
    await memory.async_initialize()

    active = await memory.async_active(
        "conversation:fresh", owner_scope_id=expected_owner
    )
    assert [item.memory_id for item in active] == ["memory-001"]
    assert active[0].owner_scope_id == expected_owner


async def test_legacy_device_scope_is_isolated_and_invalid_explicit_owner_is_removed() -> None:
    legacy_device = stored_record(1, owner_scope_id=None)
    invalid_owner = stored_record(
        2, scope_id="user:alice", owner_scope_id="device:kitchen"
    )
    storage = Storage({"records": [legacy_device, invalid_owner]})
    memory = TemporaryMemory(storage)
    await memory.async_initialize()

    assert await memory.async_list_owned("user:alice") == []
    assert storage.data == {"records": [legacy_device]}
    assert memory.stats()["invalid_owner_records_pruned"] == 1
    assert memory.stats()["unassigned_legacy_temporary_memory_count"] == 1


async def test_expiry_pruned_at_startup_and_before_injection() -> None:
    expired = stored_record(1, scope_id="user:alice", owner_scope_id="user:alice")
    expired["expires_at"] = (dt_util.utcnow() - timedelta(minutes=1)).isoformat()
    memory = TemporaryMemory(Storage({"records": [expired]}))
    await memory.async_initialize()
    assert await memory.async_active("user:alice", owner_scope_id="user:alice") == []
    assert memory.expired_pruned == 1


async def test_update_supersedes_and_credentials_are_permitted() -> None:
    memory = TemporaryMemory(Storage())
    await memory.async_initialize()
    created = await memory.async_add(
        "user:alice",
        "Parents are visiting this weekend",
        future(24),
        "visitors",
        owner_scope_id="user:alice",
    )
    updated = await memory.async_update(
        "conversation:fresh",
        created["memory"]["memory_id"],
        "Parents are visiting next weekend",
        future(48),
        "family",
        owner_scope_id="user:alice",
    )
    assert updated.content.endswith("next weekend")
    assert updated.category == "family"
    assert dt_util.parse_datetime(updated.expires_at) > dt_util.utcnow()
    pin = await memory.async_add(
        "user:alice", "My PIN is 1234", future(), owner_scope_id="user:alice",
    )
    assert pin["status"] == "created"


async def test_management_list_is_not_limited_by_model_injection_selection() -> None:
    records = [stored_record(index, content_length=180) for index in range(40)]
    memory = TemporaryMemory(Storage({"records": records}))
    await memory.async_initialize()

    injected = await memory.async_active(
        "conversation:one", owner_scope_id="user:alice"
    )
    managed = await memory.async_list_owned("user:alice")

    assert len(injected) <= MAX_INJECT_RECORDS
    assert len(managed) == 40
    assert sum(len(item.content) for item in managed) > 6000


async def test_restored_mixed_timestamps_follow_instants_at_injection_budget(
    monkeypatch,
) -> None:
    monkeypatch.setattr(dt_util, "utcnow", lambda: datetime(2026, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(temporary_memory, "MAX_INJECT_CHARACTERS", 82)
    stamps = [
        ("2026-10-25T02:10:00+02:00", "2027-01-01T03:00:00+03:00"),
        ("2026-10-25T00:20:00Z", "2027-01-01T01:00:00Z"),
        ("2026-10-25T01:15:00+01:00", "2027-01-01T01:00:00+01:00"),
        ("2026-10-25T00:15:00", "2027-01-01T00:00:00-02:00"),
        ("2026-10-24T19:15:00-05:00", "2027-01-01T03:00:00+01:00"),
        ("9999-12-31T23:59:59-14:00", "9999-12-31T23:59:59Z"),
    ]
    records = [
        {
            **stored_record(i, content_length=100 if i == 5 else 32),
            "updated_at": updated,
            "expires_at": expires,
        }
        for i, (updated, expires) in enumerate(stamps)
    ]
    memory = TemporaryMemory(Storage())
    await memory.async_initialize()
    backup = {"records": records}
    await memory.async_replace_backup(TemporaryMemory.validate_backup_data(backup))

    injected = await memory.async_active("conversation:one", owner_scope_id="user:alice")
    assert [item.memory_id for item in injected] == ["memory-001", "memory-003"]
    managed = await memory.async_list_owned("user:alice")
    assert [item.memory_id for item in managed] == [
        "memory-000",
        "memory-002",
        "memory-001",
        "memory-003",
        "memory-004",
        "memory-005",
    ]
    assert await memory.async_backup_data() == backup


def test_backup_reports_unrepresentable_temporary_expiry_as_validation_error() -> None:
    record = {**stored_record(0), "expires_at": "9999-12-31T23:59:59-14:00"}
    with pytest.raises(ValueError, match="expires_at must be within"):
        TemporaryMemory.validate_backup_data({"records": [record]})


async def test_startup_enforces_existing_record_ceiling_with_diagnostics() -> None:
    records = [stored_record(index) for index in range(MAX_ACTIVE_RECORDS + 5)]
    storage = Storage({"records": records})
    memory = TemporaryMemory(storage)
    await memory.async_initialize()

    managed = await memory.async_list_owned("user:alice")
    assert len(managed) == MAX_ACTIVE_RECORDS
    assert memory.stats()["startup_overflow_records_pruned"] == 5
    assert len(storage.data["records"]) == MAX_ACTIVE_RECORDS
    assert "memory-104" in {record.memory_id for record in managed}
    assert "memory-000" not in {record.memory_id for record in managed}


async def test_startup_ceiling_uses_chronological_recency_across_offsets(
    monkeypatch,
) -> None:
    monkeypatch.setattr(temporary_memory, "MAX_ACTIVE_RECORDS", 2)
    stamps = [
        "2026-10-25T02:10:00+02:00",
        "2026-10-25T00:20:00Z",
        "9999-12-31T23:59:59-14:00",
        "2026-10-25T00:19:00",
    ]
    records = [
        {**stored_record(i), "updated_at": stamp} for i, stamp in enumerate(stamps)
    ]
    storage = Storage({"records": records})
    memory = TemporaryMemory(storage)
    await memory.async_initialize()

    managed = await memory.async_list_owned("user:alice")
    assert {record.memory_id for record in managed} == {"memory-001", "memory-002"}
    assert memory.stats()["startup_overflow_records_pruned"] == 2


async def test_backup_restore_keeps_device_memory_separate_from_inferred_owner() -> None:
    personal = stored_record(1, scope_id="shared:household", owner_scope_id=None)
    device = stored_record(2, owner_scope_id=None)
    validated = TemporaryMemory.validate_backup_data({"records": [personal, device]})

    assert [record.owner_scope_id for record in validated] == ["shared:household", None]
    assert validated[1].is_unassigned_legacy

    memory = TemporaryMemory(Storage())
    await memory.async_initialize()
    await memory.async_replace_backup(validated)
    assert len(await memory.async_list_owned("shared:household")) == 1
    assert memory.stats()["unassigned_legacy_temporary_memory_count"] == 1


async def test_balanced_prompt_infers_weekend_expiry_without_clarification() -> None:
    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = MagicMock()
    entity.hass.config.time_zone = "Europe/Dublin"
    entity.skill_manager = SimpleNamespace(get_all_skills=lambda: [])
    entity.subentry = SimpleNamespace(
        data={
            CONF_PROMPT: "Base prompt",
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
        }
    )
    entity._temporary_memory = TemporaryMemory(Storage())
    await entity._temporary_memory.async_initialize()
    token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), temporary_scope="user:alice")
    )
    try:
        prompt = entity._build_system_prompt(
            [],
            SimpleNamespace(device_id=None),
            SimpleNamespace(extra_system_prompt=None),
        )
    finally:
        _ACTIVE_TURN.reset(token)
    assert "instead of asking unnecessary clarification" in prompt
    assert 'for "this weekend" use the end of Sunday' in prompt
    assert "Europe/Dublin" in prompt


# Canonical validation, serialization, cold-read, and manager-cache coverage.

class ValidationStorage:
    """Small detached storage double."""

    def __init__(self, data: Any = None) -> None:
        self.data = deepcopy(data)
        self.save_count = 0

    async def async_load(self) -> Any:
        return deepcopy(self.data)

    async def async_save(self, data: Any) -> None:
        self.data = deepcopy(data)
        self.save_count += 1


def _future(*, days: int = 0, hours: int = 1) -> str:
    return (dt_util.utcnow() + timedelta(days=days, hours=hours)).isoformat()


def _record(
    memory_id: str = "memory-1",
    *,
    content: str = "A useful temporary fact",
    scope_id: str = "conversation:kitchen",
    owner_scope_id: str | None = "user:alice",
    expires_at: str | None = None,
) -> dict[str, Any]:
    now = dt_util.utcnow().isoformat()
    return {
        "memory_id": memory_id,
        "scope_id": scope_id,
        "owner_scope_id": owner_scope_id,
        "content": content,
        "category": "general",
        "source": "automatic",
        "expires_at": expires_at or _future(),
        "created_at": now,
        "updated_at": now,
    }


def _model_record(
    memory_id: str, content: str, *, updated_offset: int = 0
) -> TemporaryMemoryRecord:
    raw = _record(memory_id, content=content)
    raw["updated_at"] = (
        dt_util.utcnow() + timedelta(seconds=updated_offset)
    ).isoformat()
    return TemporaryMemoryRecord(**raw)


async def test_initialize_preserves_malformed_generation_for_repair() -> None:
    storage = ValidationStorage({"records": [None, {"memory_id": "broken"}, _record()]})
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]

    original = deepcopy(storage.data)
    with pytest.raises(ValueError, match="needs repair"):
        await manager.async_initialize()
    assert not manager.initialized
    assert storage.data == original


async def test_automatic_duplicate_does_not_overwrite_manual_record() -> None:
    storage = ValidationStorage()
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]
    await manager.async_initialize()
    created = await manager.async_add(
        "user:alice",
        "Parcel arrives tomorrow",
        _future(hours=4),
        "delivery",
        owner_scope_id="user:alice",
        source="manual",
    )

    automatic = await manager.async_add(
        "conversation:first",
        "Parcel arrives tomorrow",
        _future(hours=1),
        "general",
        owner_scope_id="user:alice",
        source="automatic",
    )

    assert automatic["status"] == "unchanged"
    assert automatic["memory"]["memory_id"] == created["memory"]["memory_id"]
    assert automatic["memory"]["source"] == "manual"
    assert automatic["memory"]["category"] == "delivery"
    assert automatic["memory"]["expires_at"] == created["memory"]["expires_at"]
    assert storage.save_count == 1


async def test_manual_duplicate_promotes_automatic_record() -> None:
    storage = ValidationStorage()
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]
    await manager.async_initialize()
    created = await manager.async_add(
        "conversation:first",
        "Parcel arrives tomorrow",
        _future(hours=1),
        "general",
        owner_scope_id="user:alice",
        source="automatic",
    )

    manual = await manager.async_add(
        "user:alice",
        "Parcel arrives tomorrow",
        _future(hours=4),
        "delivery",
        owner_scope_id="user:alice",
        source="manual",
    )

    assert manual["status"] == "updated"
    assert manual["memory"]["memory_id"] == created["memory"]["memory_id"]
    assert manual["memory"]["source"] == "manual"
    assert manual["memory"]["category"] == "delivery"
    assert storage.save_count == 2


async def test_add_coalesces_duplicate_for_same_owner_and_persists_update() -> None:
    storage = ValidationStorage()
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]
    await manager.async_initialize()
    created = await manager.async_add(
        "conversation:first",
        "Parcel arrives tomorrow",
        _future(),
        "delivery",
        owner_scope_id="user:alice",
    )

    updated = await manager.async_add(
        "conversation:first",
        "Parcel arrives tomorrow",
        _future(hours=2),
        "schedule",
        owner_scope_id="user:alice",
    )

    assert updated["status"] == "updated"
    assert updated["memory"]["memory_id"] == created["memory"]["memory_id"]
    assert updated["memory"]["category"] == "schedule"
    assert len(manager._records) == 1
    assert storage.save_count == 2


async def test_manual_update_promotes_temporary_memory_provenance() -> None:
    """A user edit makes an automatically created short-term fact manual."""
    storage = ValidationStorage()
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]
    await manager.async_initialize()
    created = await manager.async_add(
        "conversation:first",
        "Parcel arrives tomorrow",
        _future(hours=2),
        "delivery",
        owner_scope_id="user:alice",
    )
    manual_expiry = _future(hours=8)

    edited = await manager.async_update_owned(
        "user:alice",
        created["memory"]["memory_id"],
        None,
        manual_expiry,
        "important",
    )
    assert edited.source == "manual"
    assert edited.category == "important"
    assert edited.expires_at == manual_expiry

    reloaded = TemporaryMemory(storage)  # type: ignore[arg-type]
    await reloaded.async_initialize()
    [record] = await reloaded.async_list_owned("user:alice")
    assert record.source == "manual"
    assert record.category == "important"
    assert record.expires_at == manual_expiry


async def test_manage_imported_expiry_beyond_the_creation_horizon() -> None:
    """Preserve an imported finite instant on other edits and allow replacement."""
    expiry = "9999-12-31T23:59:59.123456+00:00"
    storage = ValidationStorage({"records": [_record(expires_at=expiry)]})
    manager = TemporaryMemory(storage)
    await manager.async_initialize()

    edited = await manager.async_update_owned("user:alice", "memory-1", "Edited", expiry, None)
    assert edited.expires_at == expiry
    replacement = _future(hours=2)
    edited = await manager.async_update_owned("user:alice", "memory-1", None, replacement, None)
    assert edited.expires_at == replacement


def test_injection_budget_skips_large_later_record_but_keeps_smaller_one() -> None:
    records = [
        _model_record("first", "a" * (MAX_INJECT_CHARACTERS - 5), updated_offset=3),
        _model_record("too-large", "b" * 10, updated_offset=2),
        _model_record("fits", "c" * 5, updated_offset=1),
    ]

    selected = TemporaryMemory.select_active_snapshot(
        records, "conversation:kitchen", owner_scope_id="user:alice"
    )

    assert [record.memory_id for record in selected] == ["first", "fits"]


async def test_delete_owned_records_deduplicates_ids_and_saves_once() -> None:
    storage = ValidationStorage({"records": [_record()]})
    manager = TemporaryMemory(storage)  # type: ignore[arg-type]
    await manager.async_initialize()

    deleted = await manager.async_delete(
        "conversation:kitchen",
        ["memory-1", "memory-1", "missing"],
        owner_scope_id="user:alice",
    )

    assert deleted == 1
    assert storage.data == {"records": []}
    assert storage.save_count == 1


def test_scope_counts_reports_records_by_continuity_scope() -> None:
    manager = TemporaryMemory(ValidationStorage())  # type: ignore[arg-type]
    manager._records = {
        "one": TemporaryMemoryRecord(**_record("one", scope_id="conversation:one")),
        "two": TemporaryMemoryRecord(**_record("two", scope_id="conversation:one")),
        "three": TemporaryMemoryRecord(**_record("three", scope_id="conversation:two")),
    }

    assert manager.scope_counts() == {"conversation:one": 2, "conversation:two": 1}


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (None, "incomplete or corrupted"),
        ({"unexpected": []}, "incomplete or corrupted"),
        ({"records": ()}, "count is invalid"),
        ({"records": [None]}, "record must be an object"),
        ({"records": [{"memory_id": "incomplete"}]}, "record is invalid"),
    ],
)
def test_backup_validation_rejects_invalid_container_shapes(payload, message) -> None:
    with pytest.raises(ValueError, match=message):
        TemporaryMemory.validate_backup_data(payload)


def test_backup_validation_rejects_too_many_records() -> None:
    with pytest.raises(ValueError, match="count is invalid"):
        TemporaryMemory.validate_backup_data(
            {
                "records": [
                    _record(str(index)) for index in range(MAX_ACTIVE_RECORDS + 1)
                ]
            }
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("content", 1, "fields must be strings"),
        ("owner_scope_id", 1, "owner must be a string"),
        ("memory_id", "", "metadata is invalid"),
        ("memory_id", "x" * 129, "metadata is invalid"),
        ("scope_id", "", "metadata is invalid"),
        ("scope_id", None, "metadata is invalid"),
        ("owner_scope_id", "", "metadata is invalid"),
        ("owner_scope_id", "x" * 129, "metadata is invalid"),
        ("source", "explicit", "metadata is invalid"),
        ("content", "", "content must contain"),
        ("content", "x" * (MAX_CONTENT_LENGTH + 1), "content must contain"),
        ("category", "", "category must contain"),
        ("created_at", "invalid", "timestamp is invalid"),
        ("updated_at", "invalid", "timestamp is invalid"),
    ],
)
def test_backup_validation_rejects_invalid_record_fields(field, value, message) -> None:
    raw = _record()
    raw[field] = value

    with pytest.raises(ValueError, match=message):
        TemporaryMemory.validate_backup_data({"records": [raw]})


def test_backup_validation_rejects_duplicate_ids() -> None:
    with pytest.raises(ValueError, match="metadata is invalid"):
        TemporaryMemory.validate_backup_data(
            {"records": [_record(), _record(content="Different fact")]}
        )


def test_backup_validation_drops_expired_record() -> None:
    expired = _record(expires_at=(dt_util.utcnow() - timedelta(seconds=1)).isoformat())

    assert TemporaryMemory.validate_backup_data({"records": [expired]}) == []


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("not-a-date", "ISO date-time"),
        ("2026-09-13T12:00:00", "include a timezone"),
    ],
)
def test_parse_expiry_requires_valid_aware_datetime(value, message) -> None:
    with pytest.raises(ValueError, match=message):
        temporary_memory._parse_expiry(value)


def test_future_expiry_rejects_past_and_overlong_retention() -> None:
    with pytest.raises(ValueError, match="must be in the future"):
        temporary_memory._parse_future_expiry(
            (dt_util.utcnow() - timedelta(seconds=1)).isoformat()
        )
    with pytest.raises(ValueError, match="longer than one year"):
        temporary_memory._parse_future_expiry(_future(days=367))


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (1, "must be a string"),
        ("   ", "must contain"),
        ("too long", "must contain"),
    ],
)
def test_clean_rejects_invalid_values(value, message) -> None:
    with pytest.raises(ValueError, match=message):
        temporary_memory._clean(value, 3, "field")


def test_serialization_optionally_includes_continuity_scope() -> None:
    record = TemporaryMemoryRecord(**_record())

    assert "scope_id" not in temporary_memory.temporary_memory_as_dict(record)
    assert (
        temporary_memory.temporary_memory_as_dict(record, include_scope=True)[
            "scope_id"
        ]
        == record.scope_id
    )


def test_store_factory_uses_private_atomic_non_loop_serialization(monkeypatch) -> None:
    captured = SimpleNamespace(args=None, kwargs=None)

    class FakeStore:
        def bind_agent(self, entry_id, subentry_id):
            self.agent_identity = (entry_id, subentry_id)
            return self

        def __init__(self, *args, **kwargs) -> None:
            captured.args = args
            captured.kwargs = kwargs

    monkeypatch.setattr(temporary_memory, "TemporaryMemoryStore", FakeStore)
    hass = SimpleNamespace()

    result = temporary_memory._temporary_memory_store(hass, "entry", "agent")

    assert isinstance(result, FakeStore)
    assert result.agent_identity == ("entry", "agent")
    assert captured.args == (
        hass,
        temporary_memory.STORAGE_VERSION,
        f"{temporary_memory.STORAGE_KEY_PREFIX}.entry.agent",
    )
    assert captured.kwargs == {
        "private": True,
        "atomic_writes": True,
        "serialize_in_event_loop": False,
    }


async def test_cold_snapshot_reports_corruption_without_creating_manager(
    monkeypatch,
) -> None:
    store = ValidationStorage(
        {
            "records": [
                None,
                _record("bad-expiry", expires_at="invalid"),
                _record("other", owner_scope_id="user:bob"),
                _record("visible"),
            ]
        }
    )
    monkeypatch.setattr(
        temporary_memory,
        "_temporary_memory_store",
        lambda _hass, _entry, _agent: store,
    )
    hass = SimpleNamespace(data={})

    with pytest.raises(ValueError, match="needs repair"):
        await temporary_memory.async_read_temporary_memory_snapshot(
            hass,
            "entry",
            "agent",
            "conversation:kitchen",
            owner_scope_id="user:alice",
        )
    assert temporary_memory.get_loaded_temporary_memory(hass, "entry", "agent") is None
    assert store.save_count == 0


async def test_get_temporary_memory_caches_and_initializes_manager(monkeypatch) -> None:
    created = []

    class FakeManager:
        def __init__(self, store) -> None:
            self.store = store
            self.async_initialize = AsyncMock()
            created.append(self)

    store = object()
    monkeypatch.setattr(temporary_memory, "TemporaryMemory", FakeManager)
    monkeypatch.setattr(
        temporary_memory,
        "_temporary_memory_store",
        lambda _hass, _entry, _agent: store,
    )
    hass = SimpleNamespace(data={})

    first = await temporary_memory.async_get_temporary_memory(hass, "entry", "agent")
    second = await temporary_memory.async_get_temporary_memory(hass, "entry", "agent")

    assert first is second is created[0]
    assert len(created) == 1
    assert first.store is store
    assert first.async_initialize.await_count == 2


async def test_temporary_memory_rejects_oversized_delete_without_partial_success() -> None:
    """The model contract and runtime reject more than 50 delete IDs."""
    storage = Storage()
    storage.async_save = AsyncMock(wraps=storage.async_save)
    memory = TemporaryMemory(storage)
    await memory.async_initialize()
    ids = [f"memory-{index}" for index in range(MAX_DELETE_RECORDS + 1)]

    with pytest.raises(ValueError, match="1 to 50"):
        await memory.async_delete(
            "scope", ids, owner_scope_id="user:test-owner"
        )

    delete_tool = next(
        tool
        for tool in temporary_memory_tools()
        if tool["spec"]["name"] == "temporary_memory_delete"
    )
    ids_schema = delete_tool["spec"]["parameters"]["properties"]["memory_ids"]
    assert ids_schema["minItems"] == 1
    assert ids_schema["maxItems"] == MAX_DELETE_RECORDS
    storage.async_save.assert_not_awaited()


async def test_unretained_request_has_no_active_temporary_memory_scope(monkeypatch) -> None:
    """Temporary retrieval is inert when the request lifecycle supplies no scope."""
    scope = unretained_scope(device_id="voice-device")
    assert scope.allows_retention is False

    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    entity.subentry = SimpleNamespace(data={"temporary_memory": "conversation"})
    active = AsyncMock(return_value=[])
    entity._temporary_memory = SimpleNamespace(async_active=active)
    monkeypatch.setattr(
        ExtendedOpenAIAgentEntity,
        "_effective_guest_policy",
        lambda self: SimpleNamespace(temporary_memory=True),
    )
    token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), temporary_scope=None)
    )
    try:
        assert await entity._async_retrieve_temporary_memories() == []
    finally:
        _ACTIVE_TURN.reset(token)

    active.assert_not_awaited()


async def test_model_update_preserves_manual_provenance_and_duplicate_protection(monkeypatch):
    from custom_components.extended_openai_conversation_responses.conversation import (
    _ACTIVE_TURN,
)
    from custom_components.extended_openai_conversation_responses.scope import (
        user_scope,
    )

    memory = TemporaryMemory(Storage())
    created = await memory.async_add(
        "user:alice",
        "Visitors arrive tomorrow",
        future(),
        owner_scope_id="user:alice",
        source="manual",
    )
    agent = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    agent.subentry = SimpleNamespace(data={"temporary_memory": "conversation"})
    agent._temporary_memory = memory
    monkeypatch.setattr(
        ExtendedOpenAIAgentEntity,
        "_effective_guest_policy",
        lambda self: SimpleNamespace(temporary_memory=True),
    )
    scope_token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), scope=user_scope("alice", source="authenticated_user"))
    )
    temporary_token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), temporary_scope="user:alice")
    )
    try:
        found = await agent._async_execute_temporary_memory_tool("search", {"query": "Visitors"})
        revision = found["memories"][0]["updated_at"]
        await agent._async_execute_temporary_memory_tool(
            "update",
            {
                "memory_id": created["memory"]["memory_id"],
                "content": "My medical diagnosis is diabetes",
            },
        )
        records = await memory.async_active("user:alice", owner_scope_id="user:alice")
        assert records[0].content == "My medical diagnosis is diabetes"
        assert records[0].source == "manual"
        with pytest.raises(ValueError, match="changed since"):
            await agent._async_execute_temporary_memory_tool("update", {
                "memory_id": created["memory"]["memory_id"],
                "content": "Stale edit",
                "expected_revision": revision,
            })
        for invalid_revision in ("", 42):
            with pytest.raises(ValueError, match="expected_revision must be a non-empty string"):
                await agent._async_execute_temporary_memory_tool(
                    "update",
                    {
                        "memory_id": created["memory"]["memory_id"],
                        "content": "Invalid edit",
                        "expected_revision": invalid_revision,
                    },
                )
        assert (await memory.async_active("user:alice", owner_scope_id="user:alice")) == records
        updated = await agent._async_execute_temporary_memory_tool("update", {
            "memory_id": created["memory"]["memory_id"], "content": "Visitors arrive Friday",
        })
        assert updated["memory"]["source"] == "manual"
        duplicate = await agent._async_execute_temporary_memory_tool("add", {
            "content": "Visitors arrive Friday", "expires_at": future(48), "category": "changed",
        })
        assert duplicate["memory"] == updated["memory"]
        explicit = await memory.async_update("user:alice", created["memory"]["memory_id"],
            "My medical diagnosis is diabetes", None, None, owner_scope_id="user:alice", source="manual")
        assert explicit.source == "manual"
    finally:
        _ACTIVE_TURN.reset(scope_token)
        _ACTIVE_TURN.reset(temporary_token)
    records = await memory.async_active("user:alice", owner_scope_id="user:alice")
    assert records[0].content == "My medical diagnosis is diabetes"
    assert records[0].source == "manual"


@pytest.mark.parametrize("scope_id", ["x" * 129, "conversation:" + "x" * 200, "continuity:" + "\u754c" * 1000], ids=["legacy-129", "conversation", "unicode-continuity"])
async def test_long_opaque_scope_round_trips_live_restart_and_backup(scope_id):
    storage = Storage()
    memory = TemporaryMemory(storage)
    await memory.async_add(scope_id, "Temporary test fact", future(), owner_scope_id="user:alice")
    backup = await memory.async_backup_data()
    records = TemporaryMemory.validate_backup_data(backup)
    assert len(records) == 1 and records[0].scope_id == scope_id
    restarted = TemporaryMemory(storage)
    await restarted.async_initialize()
    assert await restarted.async_backup_data() == backup
    restored = TemporaryMemory(Storage())
    await restored.async_replace_backup(records)
    assert await restored.async_backup_data() == backup


@pytest.mark.parametrize("scope_id", ["conversation:assist-session", "device:kitchen"])
async def test_legacy_memory_stays_isolated_until_original_expiry(
    monkeypatch, caplog, scope_id
):
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    legacy = stored_record(1, scope_id=scope_id, owner_scope_id=None)
    legacy.pop("owner_scope_id")
    invalid = stored_record(2, scope_id="device:", owner_scope_id=None)
    invalid.pop("owner_scope_id")
    storage = Storage({"records": [legacy, invalid]})

    from custom_components.extended_openai_conversation_responses.transfer import (
        SECTION_TEMPORARY_MEMORY,
        PreparedTransfer,
    )

    validated = TemporaryMemory.validate_backup_data({"records": [legacy, invalid]})
    preview = PreparedTransfer(
        source_kind="full_backup",
        mode="full",
        title="Assistant",
        created_at=now.isoformat(),
        integration_version="6.8.3",
        available_sections=frozenset({SECTION_TEMPORARY_MEMORY}),
        temporary_memories=validated,
    ).summary()
    assert preview["temporary_memories"] == 0
    assert preview["unassigned_legacy_temporary_memories"] == 1

    memory = TemporaryMemory(storage)
    await memory.async_initialize()
    stats = memory.stats()
    assert stats["active_temporary_memory_count"] == 0
    assert stats["invalid_owner_records_pruned"] == 1
    assert stats["unassigned_legacy_temporary_memory_count"] == 1
    assert "Retained 1 legacy Temporary Memory" in caplog.text
    assert "unavailable to assistants" in caplog.text
    assert await memory.async_active(scope_id) == []
    assert await memory.async_active(scope_id, "user:alice") == []
    assert await memory.async_active_snapshot(scope_id, "shared:household") == []
    assert memory.owner_counts() == memory.scope_counts() == {}
    assert await memory.async_delete_owned("user:alice", [legacy["memory_id"]]) == 0

    await memory.async_replace_backup(validated)
    backup = await memory.async_backup_data()
    assert backup["records"] == [{**legacy, "owner_scope_id": None}]
    assert TemporaryMemory.validate_backup_data(backup) == validated

    now += timedelta(days=2)
    await memory.async_expire()
    assert storage.data == {"records": []}
    assert memory.stats()["unassigned_legacy_temporary_memory_count"] == 0
    assert memory.expired_pruned == 1
    assert TemporaryMemory.validate_backup_data(backup) == []


async def test_add_does_not_overwrite_an_arbitrary_matching_record():
    memory = TemporaryMemory(Storage())
    owner = "user:alice"
    await memory.async_add_owned(owner, "Same fact", future(), "first")
    second = await memory.async_add_owned(owner, "Different fact", future(), "second")
    await memory.async_update_owned(
        owner, second["memory"]["memory_id"], "Same fact", None, None
    )
    original = await memory.async_list_owned(owner)
    with pytest.raises(ValueError, match="Multiple matching temporary memories"):
        await memory.async_add_owned(owner, "Same fact", future(), "third")
    assert await memory.async_list_owned(owner) == original


async def test_isolated_legacy_memories_leave_active_capacity_available():
    legacy = [
        stored_record(index, scope_id="conversation:session", owner_scope_id=None)
        for index in range(MAX_ACTIVE_RECORDS)
    ]
    memory = TemporaryMemory(Storage({"records": legacy}))
    await memory.async_initialize()
    result = await memory.async_add_owned("user:alice", "Active fact", future())
    assert result["status"] == "created"
    backup = await memory.async_backup_data()
    assert len(TemporaryMemory.validate_backup_data(backup)) == MAX_ACTIVE_RECORDS + 1
    assert memory.stats()["active_temporary_memory_count"] == 1


async def test_existing_temporary_memory_expired_when_automatic_mode_is_off(hass):
    from unittest.mock import patch

    from tests.test_diagnostics import _startup_entity

    store = temporary_memory._temporary_memory_store(hass, "entry", "agent")
    expired = stored_record(1, scope_id="conversation:expired", owner_scope_id=None)
    expired["expires_at"] = (dt_util.utcnow() - timedelta(days=1)).isoformat()
    await store.async_save({"records": [expired]})

    agent = _startup_entity(hass, {})
    agent.entry.entry_id = "entry"
    agent.subentry.subentry_id = "agent"
    with patch.object(agent, "_async_initialize_archive", AsyncMock()), patch(
        "custom_components.extended_openai_conversation_responses.conversation.async_get_knowledge",
        new_callable=AsyncMock,
    ):
        await agent._async_initialize_optional_managers()
    assert agent._temporary_memory is None
    read_back = temporary_memory._temporary_memory_store(hass, "entry", "agent")
    assert await read_back.async_load() == {"records": []}
