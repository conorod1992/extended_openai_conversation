"""Verify hybrid Memory search stays tied to the authoritative provider and facts."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import memory as module
from tests.test_hybrid_memory_cold_path import FakeStorage, _memory


@pytest.mark.parametrize("operation", ["prepare", "refresh"])
async def test_provider_disabled_while_memory_lock_is_held_does_not_dispatch(operation):
    memory = await _memory()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )
    provider = AsyncMock(return_value=[[1.0, 0.0]])
    memory.set_embedding_provider(provider, "model-a")
    async with memory._lock:
        if operation == "prepare":
            work = memory.async_prepare_hybrid(["alice"], "tea")
        else:
            work = memory._async_refresh_missing_embeddings(
                ["alice"], deadline=asyncio.get_running_loop().time() + 10
            )
        task = asyncio.create_task(work)
        await asyncio.sleep(0)
        assert not task.done()
        memory.set_embedding_provider(None)
    assert await asyncio.wait_for(task, 5) is (
        None if operation == "prepare" else False
    )
    provider.assert_not_awaited()


@pytest.mark.parametrize("stage", ["first", "query_width"])
async def test_hybrid_preparation_failure_preserves_lexical_search(monkeypatch, stage):
    memory = await _memory()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )

    async def provider(inputs):
        return [[1.0, 0.0, 0.0] if inputs == ["tea"] else [1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model-a")
    original = memory._async_refresh_missing_embeddings

    async def refresh(*args, **kwargs):
        if stage == "first" or kwargs.get("dimensions") == 3:
            return False
        return await original(*args, **kwargs)

    monkeypatch.setattr(memory, "_async_refresh_missing_embeddings", refresh)
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    status = memory.hybrid_status()
    assert status["status"] == "lexical_fallback"
    assert status["reason"] == (
        "embedding_preparation_failed" if stage == "first" else "provider_changed"
    )
    assert [item.content for item in await memory.async_search("alice", "tea")] == [
        "Alice prefers green tea."
    ]


async def test_prepared_query_cannot_rank_with_new_provider_binding():
    memory = await _memory()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )

    async def original(texts):
        return [[1.0, 0.0] for _ in texts]

    async def replacement(texts):
        return [[0.0, 1.0] for _ in texts]

    memory.set_embedding_provider(original, "model-a")
    old_query = await memory.async_prepare_hybrid(["alice"], "tea")
    assert old_query
    memory.set_embedding_provider(replacement, "model-b")
    stale = module.MemoryRankingRevision()
    lexical = module.MemoryRankingRevision()
    result = await memory.async_search(
        "alice", "tea", hybrid=True, query_embedding=old_query, revision=stale
    )
    assert result == await memory.async_search(
        "alice", "tea", hybrid=True, revision=lexical
    )
    assert stale.actual and stale.actual == lexical.actual


async def test_embedding_rebuild_clears_derived_state_without_a_cache_store():
    memory = module.PersistentMemory(FakeStorage())
    await memory.async_initialize()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )

    async def provider(inputs):
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model-a")
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert memory._embedding_cache
    await memory.async_rebuild_embedding_cache()
    assert not memory._embedding_cache
    assert memory.hybrid_status()["status"] == "ready"
    assert [stored.content for stored in await memory.async_list("alice")] == [
        "Alice prefers green tea."
    ]


async def test_provenance_only_update_cannot_downgrade_explicit_memory():
    memory = await _memory()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )
    [original] = await memory.async_list("alice")
    updated = await memory.async_update("alice", original.memory_id, source="implicit")
    assert updated == original
    assert updated.source == "explicit"


async def test_derived_cache_load_and_save_enforce_independent_size_limits(monkeypatch):
    memory = await _memory()
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )
    [fact] = await memory.async_list("alice")
    fingerprint = module._embedding_fingerprint(fact)
    record = {"model": "model-a", "fingerprint": fingerprint, "vector": [1.0, 0.0]}
    payload = {"embeddings": {fact.memory_id: record}}
    facts = {fact.memory_id: fact}
    assert module._prepare_stored_embedding_cache(["unreadable"], facts) == ({}, True)
    (entries, repaired) = module._prepare_stored_embedding_cache(payload, facts)
    assert not repaired and fact.memory_id in entries

    monkeypatch.setattr(module, "MAX_EMBEDDING_CACHE_FILE_BYTES", 1024)
    assert module._embedding_cache_payload(entries, frozenset(facts)) == {
        "embeddings": {}
    }
    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 1)
    assert module._prepare_stored_embedding_cache(payload, facts) == ({}, True)
