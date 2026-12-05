"""Cache durability is independent of usable current semantic vectors."""

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import memory as module
from custom_components.extended_openai_conversation_responses.memory import (
    EMBEDDING_CACHE_BATCH_SIZE,
    EMBEDDING_CACHE_RETRY_SECONDS,
    MemoryRecord,
    PersistentMemory,
)
from tests.test_memory import FakeStorage


async def collection(count=1):
    base = MemoryRecord(
        "0",
        "alice",
        "Unique fact 0",
        "general",
        "explicit",
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:00:00Z",
    )
    rows = [
        asdict(replace(base, memory_id=str(i), content=f"Unique fact {i}"))
        for i in range(count)
    ]
    durable, cache = FakeStorage({"memories": rows}), FakeStorage()
    cache.async_save = AsyncMock(side_effect=OSError("cache unavailable"))
    memory = PersistentMemory(durable, cache)
    await memory.async_initialize()
    return memory, durable, cache


async def test_cancelled_backup_replacement_clears_durable_memory_repair():
    durable = FakeStorage({"memories": [{"damaged": True}]})
    memory = PersistentMemory(durable)
    await memory.async_initialize()
    assert memory._repair_required
    saving, finish = asyncio.Event(), asyncio.Event()
    original_save = durable.async_save

    async def save(data):
        saving.set()
        await finish.wait()
        await original_save(data)

    durable.async_save = save
    task = asyncio.create_task(memory.async_replace_backup([]))
    try:
        await asyncio.wait_for(saving.wait(), 2)
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        finish.set()
        await asyncio.gather(task, return_exceptions=True)

    assert durable.data == {"memories": []}
    assert not memory._repair_required
    added = await memory.async_add("alice", "Replaceable fact", "general", "explicit")
    assert added["status"] == "created"


async def test_failed_memory_write_reads_legacy_data_without_rewriting_either_store():
    memory, durable, cache = await collection()
    durable.data["memories"][0]["importance"] = 0.5
    legacy = deepcopy(durable.data)
    cache.data = {"embeddings": []}
    durable.async_save = AsyncMock(side_effect=OSError("facts unavailable"))

    with pytest.raises(OSError, match="facts unavailable"):
        await memory.async_add("alice", "New fact", "general", "explicit")
    durable.async_save.assert_awaited_once()
    cache.async_save.assert_not_awaited()
    assert durable.data == legacy
    assert [record.content for record in await memory.async_list("alice")] == [
        "Unique fact 0"
    ]


async def test_failure_finishes_all_batches_and_retries_only_after_cooldown(
    monkeypatch, caplog
):
    now = 100.0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    count = 2 * EMBEDDING_CACHE_BATCH_SIZE + 1
    memory, durable, cache = await collection(count)
    provider = AsyncMock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    memory.set_embedding_provider(provider, "model", space_id="space")
    saves = durable.save_count
    assert await memory.async_prepare_hybrid(["alice"], "unrelated words") == [1.0, 0.0]
    assert [len(call.args[0]) for call in provider.call_args_list] == [64, 64, 1, 1]
    assert len(memory._embedding_cache) == count
    assert cache.async_save.call_count == 1 and memory._embedding_cache_dirty
    assert memory.hybrid_status()["status"] == "active"
    assert memory.hybrid_status()["reason"] == "embedding_cache_not_persisted"
    assert "using lexical retrieval" not in caplog.text
    found = await memory.async_search(
        "alice", "unrelated words", query_embedding=[1.0, 0.0], hybrid=True
    )
    assert found  # No lexical overlap: the in-memory semantic vectors are used.
    for _ in range(3):
        assert await memory.async_prepare_hybrid(["alice"], "again") == [1.0, 0.0]
    assert cache.async_save.call_count == 1 and provider.call_count == 7
    now += EMBEDDING_CACHE_RETRY_SECONDS
    await memory.async_prepare_hybrid(["alice"], "still failing")
    assert cache.async_save.call_count == 2 and memory._embedding_cache_dirty
    now += EMBEDDING_CACHE_RETRY_SECONDS
    cache.async_save.side_effect = None
    await memory.async_prepare_hybrid(["alice"], "recovered")
    assert cache.async_save.call_count == 3 and not memory._embedding_cache_dirty
    assert "reason" not in memory.hybrid_status()
    assert len(cache.async_save.call_args.args[0]["embeddings"]) == count
    assert durable.save_count == saves


@pytest.mark.parametrize("bad", [[], [[float("nan")]], [["bad"]]])
async def test_cache_failure_does_not_mask_provider_or_vector_failure(bad):
    memory, _, _ = await collection(EMBEDDING_CACHE_BATCH_SIZE + 1)
    provider = AsyncMock(side_effect=[[[1.0, 0.0]] * EMBEDDING_CACHE_BATCH_SIZE, bad])
    memory.set_embedding_provider(provider, "model")
    assert await memory.async_prepare_hybrid(["alice"], "query") is None
    assert memory.hybrid_status()["status"] == "lexical_fallback"
    (failed_input,) = provider.call_args.args[0]
    assert len(memory._embedding_cache) == EMBEDDING_CACHE_BATCH_SIZE
    assert all(
        module._embedding_text(memory._memories[memory_id]) != failed_input
        for memory_id in memory._embedding_cache
    )


@pytest.mark.parametrize(
    "mutation", ["edit", "delete", "move", "model", "provider", "space", "cancel"]
)
async def test_inflight_vectors_are_rejected_after_mutation_or_reconfiguration(
    mutation,
):
    memory, _, cache = await collection()
    entered, release = asyncio.Event(), asyncio.Event()

    async def provider(texts):
        entered.set()
        await release.wait()
        return [[1.0, 0.0] for _ in texts]

    memory.set_embedding_provider(provider, "model", space_id="space")
    pending = asyncio.create_task(memory.async_prepare_hybrid(["alice"], "query"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if mutation == "edit":
            await memory.async_update("alice", "0", content="Changed fact")
        elif mutation == "delete":
            await memory.async_delete("alice", ["0"])
        elif mutation == "move":
            await memory.async_update("alice", "0", target_user_id="bob")
        elif mutation in {"model", "provider", "space"}:
            memory.set_embedding_provider(
                AsyncMock() if mutation == "provider" else provider,
                "new" if mutation == "model" else "model",
                space_id="new" if mutation == "space" else "space",
            )
        else:
            pending.cancel()
        release.set()
        if mutation == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            vector = await pending
            if mutation in {"model", "provider", "space"}:
                assert vector is None
        assert not memory._embedding_cache and cache.async_save.call_count == 0
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_query_rejected_after_space_change_with_same_provider_and_model():
    memory, _, _ = await collection()

    async def provider(texts):
        if texts == ["query"]:
            memory.set_embedding_provider(provider, "model", space_id="new-space")
        return [[1.0, 0.0] for _ in texts]

    memory.set_embedding_provider(provider, "model", space_id="old-space")
    assert await memory.async_prepare_hybrid(["alice"], "query") is None


@pytest.mark.parametrize("last_fact_deleted", [False, True])
async def test_reload_scrubs_stale_embeddings_with_no_hybrid_provider(
    hass, monkeypatch, last_fact_deleted
):
    now = 100.0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    storage = module.HomeAssistantMemoryStorage(hass, "entry", "agent")
    cache = module.HomeAssistantEmbeddingCacheStorage(hass, "entry", "agent")
    manager = PersistentMemory(storage, cache)
    await manager.async_initialize()
    edited = (await manager.async_add("alice", "Old fact", "general", "explicit"))[
        "memory"
    ]["memory_id"]
    deleted = (await manager.async_add("alice", "Delete fact", "general", "explicit"))[
        "memory"
    ]["memory_id"]
    healthy = (await manager.async_add("alice", "Keep fact", "general", "explicit"))[
        "memory"
    ]["memory_id"]
    manager.set_embedding_provider(
        AsyncMock(side_effect=lambda texts: [[1.0, 2.0] for _ in texts]), "model"
    )
    assert await manager.async_prepare_hybrid(["alice"], "fact") == [1.0, 2.0]
    before = await cache.async_load()
    assert set(before["embeddings"]) == {edited, deleted, healthy}

    with monkeypatch.context() as fault:
        fault.setattr(
            cache, "async_save", AsyncMock(side_effect=OSError("cache unavailable"))
        )
        await manager.async_update("alice", edited, content="Revised fact")
        await manager.async_delete("alice", [deleted])
        if last_fact_deleted:
            await manager.async_delete("alice", [edited, healthy])

    reloaded_cache = module.HomeAssistantEmbeddingCacheStorage(hass, "entry", "agent")
    assert await reloaded_cache.async_load() == before
    reloaded = PersistentMemory(
        module.HomeAssistantMemoryStorage(hass, "entry", "agent"), reloaded_cache
    )
    with monkeypatch.context() as fault:
        fault.setattr(
            reloaded_cache,
            "async_save",
            AsyncMock(side_effect=OSError("cache unavailable")),
        )
        await reloaded.async_initialize()
    retained = {} if last_fact_deleted else {healthy: before["embeddings"][healthy]}
    assert set(reloaded._embedding_cache) == set(retained)
    assert reloaded._embedding_cache_dirty
    now += EMBEDDING_CACHE_RETRY_SECONDS
    records = await reloaded.async_search("alice", "Revised fact")
    assert bool(records) is not last_fact_deleted
    assert await reloaded_cache.async_load() == {"embeddings": retained}
    assert not reloaded._embedding_cache_dirty


async def test_cancelled_lexical_search_settles_pending_cache_cleanup(monkeypatch):
    now = 100.0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    cache = FakeStorage({"embeddings": {"deleted-id": {}}})
    save = cache.async_save
    with monkeypatch.context() as fault:
        fault.setattr(
            cache, "async_save", AsyncMock(side_effect=OSError("cache unavailable"))
        )
        memory = PersistentMemory(FakeStorage(), cache)
        await memory.async_initialize()
    now += EMBEDDING_CACHE_RETRY_SECONDS
    entered, release = asyncio.Event(), asyncio.Event()

    async def paused_save(data):
        entered.set()
        await release.wait()
        await save(data)

    monkeypatch.setattr(cache, "async_save", paused_save)
    search = asyncio.create_task(memory.async_search("alice", "fact"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        search.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await search
        assert cache.data == {"embeddings": {}}
        assert not memory._embedding_cache_dirty
    finally:
        release.set()
        await asyncio.gather(search, return_exceptions=True)


async def test_invalid_loaded_vectors_are_removed_and_refilled_selectively():
    storage = FakeStorage()
    cache = FakeStorage()
    manager = PersistentMemory(storage, cache)
    await manager.async_initialize()
    for content in ["Unusable vector", "Healthy vector"]:
        await manager.async_add("alice", content, "general", "explicit")
    provider = AsyncMock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    manager.set_embedding_provider(provider, "model")
    await manager.async_prepare_hybrid(["alice"], "query")
    records = {
        record.content: record.memory_id for record in await manager.async_list("alice")
    }
    zero, healthy = records["Unusable vector"], records["Healthy vector"]
    cache.data["embeddings"][zero]["vector"] = [0.0, -0.0]
    reloaded = PersistentMemory(storage, cache)
    await reloaded.async_initialize()
    assert set(cache.data["embeddings"]) == {healthy}
    provider.reset_mock()
    reloaded.set_embedding_provider(provider, "model")
    assert await reloaded.async_prepare_hybrid(["alice"], "query") == [1.0, 0.0]
    assert [call.args[0] for call in provider.call_args_list] == [
        ["general | Unusable vector"],
        ["query"],
    ]
    assert set(cache.data["embeddings"]) == {zero, healthy}


@pytest.mark.parametrize("failure", ["query", "document", "none"])
async def test_hybrid_rejects_zero_vectors_and_scores_extreme_finite_vectors(failure):
    memory = PersistentMemory(FakeStorage())
    await memory.async_initialize()
    await memory.async_add("alice", "Relevant word", "general", "explicit")

    async def provider(texts):
        if texts == ["unrelated"]:
            return [[0.0, 0.0] if failure == "query" else [1e308, 1e308]]
        return [[0.0, 0.0] if failure == "document" else [5e-324, 5e-324]]

    memory.set_embedding_provider(provider, "model")
    query = await memory.async_prepare_hybrid(["alice"], "unrelated")
    if failure == "none":
        assert query == [1e308, 1e308]
        assert await memory.async_search(
            "alice", "unrelated", query_embedding=query, hybrid=True
        )
        assert module._cosine_similarity(
            [1e308, 1e308], [-5e-324, -5e-324]
        ) == pytest.approx(-1.0)
    else:
        assert query is None
        assert memory.hybrid_status()["status"] == "lexical_fallback"
        assert await memory.async_search("alice", "Relevant")
        if failure == "document":
            assert not memory._embedding_cache


async def test_capacity_limited_cache_keeps_a_stable_subset_and_all_facts(monkeypatch):
    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 6)
    memory, facts, _ = await collection(5)
    cache = FakeStorage()
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    provider = AsyncMock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    memory.set_embedding_provider(provider, "model")

    assert await memory.async_prepare_hybrid(["alice"], "first") == [1.0, 0.0]
    assert memory.hybrid_status()["partial_coverage"] is True
    cached_ids = set(cache.data["embeddings"])
    assert len(cached_ids) == 3
    provider.reset_mock()
    oversized_query = "q" * (module.MAX_MEMORY_SEARCH_QUERY_CHARACTERS + 100)
    assert await memory.async_prepare_hybrid(["alice"], oversized_query) == [1.0, 0.0]
    provider.assert_awaited_once_with(["q" * module.MAX_MEMORY_SEARCH_QUERY_CHARACTERS])
    assert set(cache.data["embeddings"]) == cached_ids
    assert memory.memory_count == 5
    assert (await memory.async_search("alice", "unique fact 4"))[0].memory_id == "4"

    # Both the reload and serializer enforce an aggregate limit on valid vectors.
    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 4)
    serialized = module._embedding_cache_payload(
        memory._embedding_cache, frozenset(str(i) for i in range(5))
    )
    assert sum(len(entry["vector"]) for entry in serialized["embeddings"].values()) == 4
    reloaded = PersistentMemory(facts, cache)
    await reloaded.async_initialize()
    assert reloaded.memory_count == 5
    assert sum(len(entry.vector) for entry in reloaded._embedding_cache.values()) == 4
    assert len(cache.data["embeddings"]) == 2


async def test_hybrid_keeps_stronger_lexical_evidence_above_weak_semantic_matches(monkeypatch):
    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 2)
    memory, _, _ = await collection(2)

    async def embeddings(texts):
        return [
            [0.4, 0.92] if text == "probe" else [1.0, 0.0] for text in texts
        ]

    memory.set_embedding_provider(embeddings, "model")
    query = await memory.async_prepare_hybrid(["alice"], "probe")
    assert set(memory._embedding_cache) == {"1"}
    monkeypatch.setattr(
        module,
        "_score_prepared_bm25",
        lambda _query, terms, _length: 0.35 if "0" in terms else 0.30,
    )
    results = await memory.async_search("alice", "probe", query_embedding=query, hybrid=True)
    assert [item.memory_id for item in results] == ["0", "1"]


async def test_detaching_old_embedding_owner_keeps_replacement_binding():
    memory, _, _ = await collection(2)
    first, second = object(), object()
    first_provider, second_provider = AsyncMock(), AsyncMock()
    memory.set_embedding_provider(first_provider, "model", owner=first)
    memory.set_embedding_provider(second_provider, "model", owner=second)
    memory.detach_embedding_provider(first)
    assert memory._embedding_provider is second_provider
    memory.detach_embedding_provider(second)
    assert memory._embedding_provider is None


async def test_native_oversized_cache_is_replaced_before_decoding(hass, monkeypatch):
    monkeypatch.setattr(module, "MAX_EMBEDDING_CACHE_FILE_BYTES", 2048)
    monkeypatch.setattr(
        module.AcknowledgedWriteStore,
        "_async_load_data",
        AsyncMock(
            side_effect=AssertionError("oversized cache reached the JSON loader")
        ),
    )
    cache = module.HomeAssistantEmbeddingCacheStorage(hass, "entry", "agent")
    from pathlib import Path

    path = Path(cache._store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"[" + b"12," * 1000)
    memory, durable, _ = await collection()
    reloaded = PersistentMemory(durable, cache)
    await reloaded.async_initialize()
    module.AcknowledgedWriteStore._async_load_data.assert_not_awaited()
    assert path.stat().st_size < 2048
    assert not reloaded._embedding_cache
    assert (await reloaded.async_search("alice", "unique"))[0].memory_id == "0"
    assert reloaded.memory_count == memory.memory_count
