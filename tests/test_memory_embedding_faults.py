"""Generated embeddings must never replace durable or differently scoped facts."""

import asyncio
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import memory as runtime
from tests.test_memory import FakeStorage, _memory


async def test_full_cache_never_sends_query_for_scope_without_embeddings(monkeypatch):
    monkeypatch.setattr(runtime, "MAX_CACHED_EMBEDDING_VALUES", 2)
    facts, cached = FakeStorage(), FakeStorage()
    memory = runtime.PersistentMemory(facts, cached)
    await memory.async_initialize()
    provider = AsyncMock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    memory.set_embedding_provider(provider, "m")
    await memory.async_add("alice", "Alice prefers tea", "general", "explicit")
    await memory.async_add("bob", "Bob keeps blue mugs", "general", "explicit")
    assert await memory.async_prepare_hybrid(["bob"], "mugs") == [1.0, 0.0]
    before = deepcopy(cached.data)
    provider.reset_mock()

    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert memory.hybrid_status()["reason"] == "embedding_cache_capacity"
    provider.assert_not_called()
    found = await memory.async_search("alice", "tea")
    assert [item.content for item in found] == ["Alice prefers tea"]
    assert cached.data == before


async def test_unnamed_query_embedding_cannot_choose_between_saved_model_spaces():
    facts, cached = FakeStorage(), FakeStorage()
    memory = runtime.PersistentMemory(facts, cached)
    await memory.async_initialize()
    await memory.async_add("alice", "Coffee filter bought", "general", "explicit")
    await memory.async_add("bob", "Coffee was brewed", "general", "explicit")
    provider = AsyncMock(
        side_effect=[
            runtime.EmbeddingBatch([[1.0, 0.0]], "alias-v1"),
            runtime.EmbeddingBatch([[1.0, 0.0]], "alias-v1"),
            runtime.EmbeddingBatch([[0.0, 1.0]], "alias-v2"),
            runtime.EmbeddingBatch([[0.0, 1.0]], "alias-v2"),
        ]
    )
    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "filter") == [1.0, 0.0]
    assert await memory.async_prepare_hybrid(["bob"], "brewed") == [0.0, 1.0]
    assert {
        entry["provider_model"] for entry in cached.data["embeddings"].values()
    } == {"alias-v1", "alias-v2"}

    replay = runtime.PersistentMemory(facts, cached)
    await replay.async_initialize()
    query = AsyncMock(return_value=[[0.0, 1.0]])
    replay.set_embedding_provider(query, "alias")
    before = deepcopy(cached.data)
    assert await replay.async_prepare_hybrid(["alice", "bob"], "coffee") is None
    query.assert_awaited_once_with(["coffee"])
    assert replay.hybrid_status()["status"] == "lexical_fallback"
    assert cached.data == before
    assert [item.content for item in await replay.async_search("alice", "coffee")] == [
        "Coffee filter bought"
    ]


async def test_document_deleted_while_embedding_cannot_leak_into_search_or_cache():
    facts, cached = FakeStorage(), FakeStorage()
    memory = runtime.PersistentMemory(facts, cached)
    await memory.async_initialize()
    result = await memory.async_add(
        "alice", "Expiring tea preference", "general", "explicit"
    )
    identity = result["memory"]["memory_id"]
    doc_started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def embed(texts):
        calls.append(texts)
        doc_started.set()
        await release.wait()
        return [[1.0, 0.0]]

    memory.set_embedding_provider(embed, "alias")
    search = asyncio.create_task(memory.async_prepare_hybrid(["alice"], "tea"))
    try:
        await asyncio.wait_for(doc_started.wait(), timeout=5)
        assert await memory.async_delete("alice", [identity]) == 1
        release.set()
        assert await search is None
        assert memory.hybrid_status()["reason"] == "no_document_embeddings"
        assert await memory.async_search("alice", "tea") == []
        assert len(calls) == 1 and "Expiring tea preference" in calls[0][0]
        assert identity not in (cached.data or {}).get("embeddings", {})
    finally:
        release.set()
        await asyncio.gather(search, return_exceptions=True)


@pytest.mark.parametrize(
    ("original_source", "new_source", "expected_status"),
    [("explicit", "implicit", "duplicate"), ("implicit", "explicit", "updated")],
)
async def test_key_promotion_keeps_explicit_provenance_and_original_record(
    original_source, new_source, expected_status
):
    store = FakeStorage()
    memory = await _memory(store)
    _, original = await memory.async_add_record(
        "alice", "Likes tea", "general", original_source
    )
    status, current = await memory.async_add_record(
        "alice", "Likes tea", "general", new_source, subject="drinks", key="drink"
    )
    assert status == expected_status
    assert current.memory_id == original.memory_id
    assert current.source == "explicit"
    assert (current.key, current.subject) == (
        (None, None) if expected_status == "duplicate" else ("drink", "drinks")
    )
    assert current.created_at == original.created_at
    assert (await (await _memory(store)).async_search("alice", "tea")) == [current]


@pytest.mark.parametrize(
    ("ids", "allow_explicit_delete", "message"),
    [
        ([""], True, "non-empty strings"),
        (["existing"], False, "requires expected_revisions"),
    ],
)
async def test_invalid_memory_deletion_keeps_authoritative_fact(
    ids, allow_explicit_delete, message
):
    store = FakeStorage()
    memory = await _memory(store)
    _, fact = await memory.async_add_record("alice", "Likes tea", "general", "explicit")
    original = deepcopy(store.data)
    ids = [fact.memory_id if value == "existing" else value for value in ids]
    with pytest.raises(ValueError, match=message):
        await memory.async_delete(
            "alice", ids, allow_explicit_delete=allow_explicit_delete
        )
    assert store.data == original
    assert await memory.async_search("alice", "tea") == [fact]
