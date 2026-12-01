"""Verify the document cache cannot prepare a query on a retired binding."""

import asyncio
from unittest.mock import AsyncMock

from tests.test_hybrid_memory_cold_path import FakeStorage, _memory


async def test_embedding_provider_replaced_by_waiting_writer_skips_query_embedding():
    cache = FakeStorage()
    memory = await _memory(cache)
    await memory.async_add(
        "alice", "Alice prefers green tea.", "preferences", "explicit"
    )
    old = AsyncMock(side_effect=lambda texts: [[1.0, 0.0] for _ in texts])
    replacement = AsyncMock(side_effect=lambda texts: [[0.0, 1.0] for _ in texts])
    memory.set_embedding_provider(old, "old-model")
    saving, release, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    real_save = cache.async_save

    async def hold_save(value):
        saving.set()
        await release.wait()
        await real_save(value)

    cache.async_save = hold_save

    async def replace_provider():
        queued.set()
        async with memory._lock:
            memory.set_embedding_provider(replacement, "new-model")

    search = asyncio.create_task(memory.async_prepare_hybrid(["alice"], "tea"))
    writer = None
    try:
        await asyncio.wait_for(saving.wait(), 5)
        writer = asyncio.create_task(replace_provider())
        await asyncio.wait_for(queued.wait(), 5)
        release.set()
        await asyncio.wait_for(writer, 5)
        assert await asyncio.wait_for(search, 5) is None
        old.assert_awaited_once()
        assert old.await_args.args[0] != ["tea"]
        replacement.assert_not_awaited()
        assert [row.content for row in await memory.async_search("alice", "tea")] == [
            "Alice prefers green tea."
        ]
    finally:
        release.set()
        await asyncio.gather(
            search, *([writer] if writer is not None else []), return_exceptions=True
        )
