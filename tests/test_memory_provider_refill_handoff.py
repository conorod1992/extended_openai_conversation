"""An embedding generation change retires an in-flight multi-batch refill."""

import asyncio

import pytest

from custom_components.extended_openai_conversation_responses import memory as runtime
from tests.test_hybrid_memory_cold_path import FakeStorage


@pytest.mark.parametrize("replacement", ["disabled", "new-model"])
async def test_inflight_second_batch_cannot_publish_after_provider_replacement(
    monkeypatch, replacement
):
    monkeypatch.setattr(runtime, "EMBEDDING_CACHE_BATCH_SIZE", 1)
    facts, cache = FakeStorage(), FakeStorage()
    memory = runtime.PersistentMemory(facts, cache)
    await memory.async_initialize()
    await memory.async_add("alice", "Tomatoes need water.", "garden", "explicit")
    await memory.async_add("alice", "Basil needs sunlight.", "garden", "explicit")
    arrived = asyncio.Event()
    release = asyncio.Event()
    old_calls = []

    async def old_provider(texts):
        old_calls.append(texts)
        if len(old_calls) == 2:
            arrived.set()
            await release.wait()
        return runtime.EmbeddingBatch([[1.0, 0.0] for _ in texts], "retired-provider")

    async def new_provider(texts):
        return runtime.EmbeddingBatch([[0.0, 1.0] for _ in texts], "active-provider")

    memory.set_embedding_provider(old_provider, "first")
    refill = asyncio.create_task(memory.async_prepare_hybrid(["alice"], "tomatoes"))
    try:
        await asyncio.wait_for(arrived.wait(), timeout=5)
        first_batch = dict(memory._embedding_cache)
        assert len(first_batch) == 1
        memory.set_embedding_provider(
            new_provider if replacement == "new-model" else None, "second"
        )
        release.set()
        assert await refill is None
    finally:
        release.set()
        await asyncio.gather(refill, return_exceptions=True)

    assert len(old_calls) == 2
    assert memory._embedding_cache == first_batch
    assert "retired-provider" not in repr(cache.data)
    results = await memory.async_search("alice", "tomatoes")
    assert [item.content for item in results] == ["Tomatoes need water."]

    if replacement == "new-model":
        assert await memory.async_prepare_hybrid(["alice"], "tomatoes") == [0.0, 1.0]
        assert {entry.provider_model for entry in memory._embedding_cache.values()} == {
            "active-provider"
        }
        assert "retired-provider" not in repr(cache.data)
