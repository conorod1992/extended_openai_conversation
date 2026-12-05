"""Verify Temporary Memory treats empty operations and invalid ownership explicitly."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    temporary_memory as memory,
)
from tests.test_temporary_memory import Storage, _record


async def test_punctuation_only_query_does_not_initialize_storage():
    store = Storage()
    store.async_load = AsyncMock(wraps=store.async_load)
    manager = memory.TemporaryMemory(store)
    assert await manager.async_search("!!!", owner_scope_id="user:alice") == []
    store.async_load.assert_not_awaited()


async def test_clear_without_owned_records_does_not_rewrite_sibling_records():
    store = Storage({"records": [_record(owner_scope_id="user:bob")]})
    manager = memory.TemporaryMemory(store)
    await manager.async_initialize()
    store.async_save = AsyncMock(wraps=store.async_save)
    assert await manager.async_clear_owned("user:alice") == 0
    assert manager.management_memory_order("user:bob") == ["memory-1"]
    store.async_save.assert_not_awaited()


def test_unsettled_inventory_cannot_be_used_as_management_revision():
    manager = memory.TemporaryMemory(Storage())
    with pytest.raises(RuntimeError, match="no committed state"):
        manager.management_memory_order("user:alice")


def test_owner_counts_ignore_invalid_owner_without_treating_it_as_legacy():
    active = memory.TemporaryMemoryRecord(**_record())
    invalid = replace(active, memory_id="wrong", owner_scope_id="user:")
    legacy = replace(active, memory_id="legacy", owner_scope_id=None)
    assert memory.temporary_memory_record_counts([active, invalid, legacy]) == (1, 1)


async def test_temporary_store_refuses_an_unsupported_migration(hass):
    store = memory.TemporaryMemoryStore(hass, 2, "temporary.memory.fixture")
    with pytest.raises(NotImplementedError):
        await store._async_migrate_func(0, 0, {"records": []})
