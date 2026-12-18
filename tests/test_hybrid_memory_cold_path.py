"""Hybrid-memory on-demand embedding tests."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import errno
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    memory as memory_module,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.memory import (
    EMBEDDING_CACHE_BATCH_SIZE,
    EmbeddingBatch,
    PersistentMemory,
)


class FakeStorage:
    """Detached in-memory storage."""

    def __init__(self, data=None) -> None:
        self.data = deepcopy(data)

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data):
        self.data = deepcopy(data)

    async def async_remove(self):
        self.data = None


class CountingCacheStorage(FakeStorage):
    """Embedding cache that records persistence frequency."""

    def __init__(self, data=None) -> None:
        super().__init__(data)
        self.save_calls = 0

    async def async_save(self, data):
        self.save_calls += 1
        await super().async_save(data)


class FailingCacheStorage(FakeStorage):
    """Embedding cache that cannot persist generated data."""

    async def async_save(self, data):
        raise OSError("cache unavailable")


async def _memory(cache=None) -> PersistentMemory:
    memory = PersistentMemory(FakeStorage(), cache or FakeStorage())
    await memory.async_initialize()
    return memory


async def test_elapsed_preparation_deadline_does_not_dispatch_provider():
    provider = AsyncMock()
    with pytest.raises(memory_module._EmbeddingPreparationTimedOut):
        await memory_module._async_embed_until(
            provider, ["check"], asyncio.get_running_loop().time()
        )
    provider.assert_not_awaited()


async def test_provider_timeout_before_local_deadline_remains_a_provider_failure():
    timeout = TimeoutError("provider timed out")
    provider = AsyncMock(side_effect=timeout)
    with pytest.raises(TimeoutError) as caught:
        await memory_module._async_embed_until(
            provider, ["check"], asyncio.get_running_loop().time() + 10
        )
    assert caught.value is timeout
    provider.assert_awaited_once_with(["check"])


@pytest.mark.parametrize("change_during", ["documents", "query", "refresh"])
async def test_inflight_preparation_can_never_reinstall_a_disabled_embedding_binding(
    change_during,
):
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    count = 0

    async def provider(inputs):
        nonlocal count
        count += 1
        if change_during == (
            "query" if inputs == ["breed"] else "documents" if count == 1 else "refresh"
        ):
            memory.set_embedding_provider(None)
        # A query with a different width prompts a scoped document refresh.
        return EmbeddingBatch(
            [[1.0, 0.0] if count == 1 else [1.0, 0.0, 0.0] for _ in inputs],
            None,
        )

    memory.set_embedding_provider(provider, "alias")
    assert (
        await memory.async_prepare_hybrid(["alice"], "breed", category="pets") is None
    )
    assert count == {"documents": 1, "query": 2, "refresh": 3}[change_during]
    assert memory.hybrid_status()["reason"] == "provider_changed"
    assert memory._embedding_provider is None


async def test_hybrid_search_drops_last_document_if_removed_during_query():
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")

    async def provider(inputs):
        if inputs == ["breed"]:
            assert await memory.async_clear("alice", category="pets") == 1
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "alias")
    assert (
        await memory.async_prepare_hybrid(["alice"], "breed", category="pets") is None
    )
    assert memory.hybrid_status()["reason"] == "no_document_embeddings"
    assert await memory.async_search(["alice"], "Oscar") == []


async def test_refill_rejects_document_vectors_incompatible_with_query_width():
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    calls = []

    async def provider(inputs):
        calls.append(inputs)
        return [[1.0, 0.0, 0.0] if inputs == ["breed"] else [1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "alias")
    assert (
        await memory.async_prepare_hybrid(["alice"], "breed", category="pets") is None
    )
    assert calls == [
        ["pets | Oscar is a Cavachon."],
        ["breed"],
        ["pets | Oscar is a Cavachon."],
    ]
    assert memory.hybrid_status()["status"] == "lexical_fallback"
    assert memory._query_embedding_model is None


def test_embedding_conversion_rejects_integers_too_large_for_floats():
    with pytest.raises(ValueError, match="embedding is invalid") as caught:
        memory_module.clean_embedding_vectors([[1 << 2048]])
    assert isinstance(caught.value.__cause__, OverflowError)


async def test_category_scopes_hybrid_cold_preparation_and_alias_refill():
    memory = await _memory()
    await memory.async_add("alice", "Alice likes tea.", "preferences", "explicit")
    await memory.async_add("alice", "Alice rides a bike.", "hobbies", "explicit")
    await memory.async_add("bob", "Bob likes coffee.", "preferences", "explicit")
    calls = []
    backend = "before"

    async def provider(texts):
        calls.extend(texts)
        return EmbeddingBatch([[1.0, 0.0] for _ in texts], backend)

    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(
        ["alice"], "tea", category=" Preferences "
    ) == [1.0, 0.0]
    assert calls == ["preferences | Alice likes tea.", "tea"]

    # Populate the unrelated category as well, then repoint the same alias.
    assert await memory.async_prepare_hybrid(["alice"], "catch up")
    calls.clear()
    backend = "after"
    assert await memory.async_prepare_hybrid(
        ["alice"], "tea", category="preferences"
    ) == [1.0, 0.0]
    assert calls == ["tea", "preferences | Alice likes tea."]


@pytest.mark.parametrize("previous_model", ["backend-a", None])
async def test_repointed_alias_refreshes_only_readable_vectors_after_restart(
    previous_model,
):
    facts, cache = FakeStorage(), FakeStorage()
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    await memory.async_add("alice", "Alice likes tea.", "preferences", "explicit")
    await memory.async_add("bob", "Bob likes bread.", "preferences", "explicit")
    backend, vector = previous_model, [1.0, 0.0]
    calls = []

    async def create(*, model, input):
        assert model == "alias"
        calls.extend(input)
        return SimpleNamespace(
            model=backend,
            data=[
                SimpleNamespace(index=index, embedding=vector)
                for index in range(len(input))
            ],
        )

    entity = SimpleNamespace(
        _client=SimpleNamespace(embeddings=SimpleNamespace(create=create)), _usage=None
    )

    async def provider(texts):
        return await ExtendedOpenAIAgentEntity._async_create_embeddings(
            entity, texts, model="alias"
        )

    memory.set_embedding_provider(provider, "alias", space_id="same")
    assert await memory.async_prepare_hybrid(["alice", "bob"], "first")
    if previous_model is None:
        for entry in cache.data["embeddings"].values():
            entry.pop("provider_model")
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    memory.set_embedding_provider(provider, "alias", space_id="same")
    backend, vector = "backend-b", [0.0, 1.0]
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "second") == vector
    assert calls == ["second", "preferences | Alice likes tea."]
    assert {entry.provider_model for entry in memory._embedding_cache.values()} == {
        "backend-b",
    }
    saved_facts = deepcopy(facts.data)
    await memory.async_rebuild_embedding_cache()
    assert cache.data is None
    assert facts.data == saved_facts
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "third") == vector
    assert calls == ["preferences | Alice likes tea.", "third"]


async def test_inconsistent_model_during_alias_refresh_uses_lexical_fallback(
    monkeypatch,
):
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.memory.EMBEDDING_CACHE_BATCH_SIZE",
        1,
    )
    memory = await _memory()
    await memory.async_add("alice", "Alice likes tea.", "preferences", "explicit")
    await memory.async_add("alice", "Alice has a bicycle.", "hobbies", "explicit")

    async def initial(texts):
        return EmbeddingBatch([[1.0, 0.0] for _ in texts], "before")

    memory.set_embedding_provider(initial, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "first")
    results = iter(["after", "after", "another-backend"])

    async def changed(texts):
        return EmbeddingBatch([[0.0, 1.0] for _ in texts], next(results))

    memory.set_embedding_provider(changed, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert memory.hybrid_status()["status"] == "lexical_fallback"
    assert (await memory.async_search("alice", "tea"))[0].content == "Alice likes tea."


async def test_provider_configuration_does_not_prewarm_existing_memories() -> None:
    memory = await _memory()
    await memory.async_add(
        "alice",
        "Oscar is a Cavachon.",
        "pets",
        "explicit",
        subject="Oscar",
    )
    await memory.async_add(
        "bob",
        "Milo is a Labrador.",
        "pets",
        "explicit",
        subject="Milo",
    )
    calls: list[list[str]] = []

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append(inputs)
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(embeddings, "test-model")
    await asyncio.sleep(0)

    assert calls == []
    assert await memory.async_prepare_hybrid(["alice"], "What breed is Oscar?")
    assert calls == [
        ["Oscar | pets | Oscar is a Cavachon."],
        ["What breed is Oscar?"],
    ]


async def test_scope_warmup_batches_only_requested_scope() -> None:
    cache = CountingCacheStorage()
    memory = await _memory(cache)
    memory_count = EMBEDDING_CACHE_BATCH_SIZE + 1
    for index in range(memory_count):
        await memory.async_add(
            "alice",
            f"Unique memory {index} records code value-{index}.",
            "test",
            "explicit",
        )
    await memory.async_add(
        "bob", "Bob has an unrelated private memory.", "test", "explicit"
    )
    calls: list[list[str]] = []

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append(inputs)
        return [[1.0, float(index + 1)] for index, _ in enumerate(inputs)]

    memory.set_embedding_provider(embeddings, "test-model")

    assert await memory.async_prepare_hybrid(["alice"], "code")
    assert [len(batch) for batch in calls] == [EMBEDDING_CACHE_BATCH_SIZE, 1, 1]
    assert all(
        "Bob has an unrelated private memory." not in text
        for batch in calls
        for text in batch
    )
    assert cache.save_calls == 1
    assert len(cache.data["embeddings"]) == memory_count


async def test_embedding_relevant_write_waits_for_next_scope_query() -> None:
    memory = await _memory()
    calls: list[list[str]] = []

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append(inputs)
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(embeddings, "test-model")
    created = await memory.async_add(
        "alice", "Tea is kept in the pantry.", "home", "explicit"
    )
    await asyncio.sleep(0)
    assert calls == []

    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert calls == [["home | Tea is kept in the pantry."], ["tea"]]
    calls.clear()

    await memory.async_update(
        "alice",
        created["memory"]["memory_id"],
        content="Tea is kept in the kitchen cupboard.",
    )
    await asyncio.sleep(0)
    assert calls == []

    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert calls == [["home | Tea is kept in the kitchen cupboard."], ["tea"]]


async def test_model_change_reembeds_requested_scope_on_demand() -> None:
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    await memory.async_add("bob", "Milo is a Labrador.", "pets", "explicit")
    calls: list[tuple[str, list[str]]] = []
    model = "first-model"

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append((model, inputs))
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(embeddings, model)
    assert await memory.async_prepare_hybrid(["alice"], "breed")
    calls.clear()

    model = "second-model"
    memory.set_embedding_provider(embeddings, model)
    await asyncio.sleep(0)
    assert calls == []

    assert await memory.async_prepare_hybrid(["alice"], "breed")
    assert calls == [
        ("second-model", ["pets | Oscar is a Cavachon."]),
        ("second-model", ["breed"]),
    ]


async def test_failed_request_time_warmup_falls_back_cleanly() -> None:
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    calls: list[list[str]] = []

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append(inputs)
        raise OSError("provider unavailable")

    memory.set_embedding_provider(embeddings, "test-model")

    assert await memory.async_prepare_hybrid(["alice"], "breed") is None
    assert calls == [["pets | Oscar is a Cavachon."]]


async def test_failed_cache_save_keeps_in_memory_semantic_retrieval() -> None:
    memory = await _memory(FailingCacheStorage())
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    calls: list[list[str]] = []

    async def embeddings(inputs: list[str]) -> list[list[float]]:
        calls.append(inputs)
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(embeddings, "test-model")

    assert await memory.async_prepare_hybrid(["alice"], "breed") == [1.0, 0.0]
    assert calls == [["pets | Oscar is a Cavachon."], ["breed"]]


async def test_pending_query_discarded_after_same_dimension_model_replacement() -> None:
    """An old query cannot use the newly populated, incompatible model space."""
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    started, release = asyncio.Event(), asyncio.Event()

    async def old(inputs):
        if inputs == ["old query"]:
            started.set()
            await release.wait()
        return [[1.0, 0.0] for _ in inputs]

    async def replacement(inputs):
        return [[0.0, 1.0] for _ in inputs]

    memory.set_embedding_provider(old, "model-a")
    pending = asyncio.create_task(memory.async_prepare_hybrid(["alice"], "old query"))
    try:
        await asyncio.wait_for(started.wait(), 5)
        memory.set_embedding_provider(replacement, "model-b")
        assert await memory.async_prepare_hybrid(["alice"], "new query") == [0.0, 1.0]
        release.set()
        assert await pending is None
        assert all(
            entry.model == "model-b" for entry in memory._embedding_cache.values()
        )
        assert await memory.async_prepare_hybrid(["alice"], "healthy") == [0.0, 1.0]
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)


async def test_remote_failure_backoff_expiry_reset_and_preserved_vectors(monkeypatch):
    from unittest.mock import AsyncMock

    from custom_components.extended_openai_conversation_responses import (
        memory as module,
    )

    clock = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon", "pets", "explicit")
    await memory.async_add("bob", "Private sibling fact", "test", "explicit")
    provider = AsyncMock(
        side_effect=[
            [[1.0, 0.0]],
            OSError("unavailable"),
            OSError("unavailable"),
            [[1.0, 0.0]],
        ]
    )
    memory.set_embedding_provider(provider, "model", retry_identity="client-a")
    assert await memory.async_prepare_hybrid(["alice"], "puppy") is None
    cache = dict(memory._embedding_cache)
    assert len(cache) == 1
    assert memory.hybrid_status()["retry_after_seconds"] == 30
    for _ in range(3):
        assert await memory.async_prepare_hybrid(["alice"], "puppy") is None
    assert provider.await_count == 2
    # Recreating a provider wrapper must not reset the failure or discard vectors.
    memory.set_embedding_provider(provider, "model", retry_identity="client-a")
    assert memory.hybrid_status()["retry_after_seconds"] == 30
    clock[0] += 30
    assert await memory.async_prepare_hybrid(["alice"], "puppy") is None
    assert provider.await_count == 3
    assert memory.hybrid_status()["retry_after_seconds"] == 60
    clock[0] += 60
    assert await memory.async_prepare_hybrid(["alice"], "puppy") == [1.0, 0.0]
    assert provider.await_count == 4
    assert memory._embedding_cache == cache
    assert memory.hybrid_status()["retry_after_seconds"] == 0
    assert memory.hybrid_status()["status"] == "active"


async def test_meaningful_retry_identity_change_retries_immediately(monkeypatch):
    from unittest.mock import AsyncMock

    memory = await _memory()
    await memory.async_add("alice", "Alice likes tea", "preferences", "explicit")
    provider = AsyncMock(side_effect=OSError("unavailable"))
    memory.set_embedding_provider(
        provider, "model", space_id="space", retry_identity="client-a"
    )
    await memory.async_prepare_hybrid(["alice"], "query")
    replacement = AsyncMock(return_value=[[1.0, 0.0]])
    memory.set_embedding_provider(
        replacement, "model", space_id="space", retry_identity="client-a"
    )
    assert await memory.async_prepare_hybrid(["alice"], "query") is None
    replacement.assert_not_awaited()
    memory.set_embedding_provider(
        replacement, "model", space_id="space", retry_identity="client-b"
    )
    assert await memory.async_prepare_hybrid(["alice"], "query") == [1.0, 0.0]
    assert "client-b" not in str(memory.hybrid_status())


async def test_backoff_is_bounded_and_cancellation_does_not_start_it(monkeypatch):
    from unittest.mock import AsyncMock

    import pytest

    from custom_components.extended_openai_conversation_responses import (
        memory as module,
    )

    clock = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: clock[0])
    memory = await _memory()
    await memory.async_add("alice", "Alice likes tea", "preferences", "explicit")
    provider = AsyncMock(side_effect=asyncio.CancelledError())
    memory.set_embedding_provider(provider)
    with pytest.raises(asyncio.CancelledError):
        await memory.async_prepare_hybrid(["alice"], "query")
    assert memory.hybrid_status()["retry_after_seconds"] == 0
    provider.side_effect = OSError("unavailable")
    for _ in range(10):
        await memory.async_prepare_hybrid(["alice"], "query")
        delay = memory.hybrid_status()["retry_after_seconds"]
        assert 30 <= delay <= 300
        clock[0] += delay
    assert delay == 300


async def test_local_cache_write_failure_does_not_backoff_remote_provider():
    memory = await _memory(FailingCacheStorage())
    await memory.async_add("alice", "Oscar is a Cavachon", "pets", "explicit")
    from unittest.mock import AsyncMock

    provider = AsyncMock(return_value=[[1.0, 0.0]])
    memory.set_embedding_provider(provider)
    assert await memory.async_prepare_hybrid(["alice"], "query") == [1.0, 0.0]
    assert memory.hybrid_status()["reason"] == "embedding_cache_not_persisted"
    assert memory.hybrid_status()["retry_after_seconds"] == 0
    assert await memory.async_prepare_hybrid(["alice"], "query") == [1.0, 0.0]
    assert provider.await_count == 3
    assert memory._embedding_cache_dirty

async def test_oscillating_embedding_alias_limits_rebuilds_and_recovers(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    memory = await _memory()
    await memory.async_add("alice", "Alice prefers green tea.", "preferences", "explicit")
    await memory.async_add("bob", "Bob prefers black tea.", "preferences", "explicit")
    now, backend = 10.0, "a"
    monkeypatch.setattr(module, "monotonic", lambda: now)
    document_calls = []

    async def provider(texts):
        nonlocal now
        if texts != ["tea"]:
            document_calls.append(texts)
            now += 45  # A rebuild can outlast the stability window.
        vector = [1.0, 0.0] if backend == "a" else [0.0, 1.0]
        return EmbeddingBatch([vector for _ in texts], backend)

    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "tea") == [1.0, 0.0]
    backend = "b"
    assert await memory.async_prepare_hybrid(["alice"], "tea") == [0.0, 1.0]
    assert await memory.async_prepare_hybrid(["alice"], "tea") == [0.0, 1.0]
    backend = "a"
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert memory.hybrid_status()["reason"] == "embedding_model_unstable"
    backend = "b"
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert len(document_calls) == 2
    assert all("Bob" not in text for batch in document_calls for text in batch)
    now += 31
    backend = "a"
    assert await memory.async_prepare_hybrid(["alice"], "tea") == [1.0, 0.0]
    assert len(document_calls) == 3


@pytest.mark.parametrize("automatic", [True, False])
async def test_embedding_preparation_saves_batches_and_resumes(monkeypatch, automatic):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "EMBEDDING_CACHE_BATCH_SIZE", 1)
    monkeypatch.setattr(module, "INTERACTIVE_SEARCH_EMBEDDING_BATCHES", 2)
    cache = CountingCacheStorage()
    memory = await _memory(cache)
    for name in ("green", "black", "herbal"):
        await memory.async_add("alice", f"Alice likes {name} tea.", "preferences", "explicit")
    await memory.async_add("bob", "Bob likes coffee.", "preferences", "explicit")
    calls = []

    async def provider(texts):
        calls.extend(texts)
        return EmbeddingBatch([[1.0, 0.0] for _ in texts], "a")

    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "tea", automatic_recall=automatic) is None
    assert memory.hybrid_status()["reason"] == "embedding_preparation_budget_exhausted"
    assert len(cache.data["embeddings"]) == 2
    assert len(calls) == 2
    assert await memory.async_search("alice", "tea")
    assert await memory.async_prepare_hybrid(["alice"], "tea", automatic_recall=automatic) == [1.0, 0.0]
    assert len(cache.data["embeddings"]) == 3
    assert len(calls) == 4
    assert calls[-1] == "tea"
    assert not any("Bob" in text for text in calls)


async def test_interactive_backfill_and_model_migration_share_allowance(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "EMBEDDING_CACHE_BATCH_SIZE", 1)
    monkeypatch.setattr(module, "INTERACTIVE_SEARCH_EMBEDDING_BATCHES", 2)
    cache = CountingCacheStorage()
    memory = await _memory(cache)
    await memory.async_add("alice", "Black tea", "general", "explicit")
    backend, calls = "old", []

    async def provider(texts):
        calls.extend(texts)
        return EmbeddingBatch([[1.0, 0.0] for _ in texts], backend)

    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    for content in ("Green tea", "White tea"):
        await memory.async_add("alice", content, "general", "explicit")
    backend = "new"
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert calls == ["general | Green tea", "general | White tea", "tea"]
    assert len(cache.data["embeddings"]) == 2
    assert len(await memory.async_search("alice", "tea")) == 3
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert calls == ["general | Black tea", "tea"]


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.ENOSPC])
async def test_native_cache_write_failure_retries_on_demand(
    hass, monkeypatch, error_number
):
    from custom_components.extended_openai_conversation_responses import (
        memory as module,
    )
    from homeassistant.helpers import storage
    from homeassistant.util.file import WriteError

    cache = module.HomeAssistantEmbeddingCacheStorage(hass, "entry", "agent")
    memory = await _memory(cache)
    await memory.async_add("alice", "Oscar is a Cavachon", "pets", "explicit")

    async def embed(texts):
        return [[1.0, 0.0] for _ in texts]

    memory.set_embedding_provider(embed)
    now = 1.0
    attempts = 0
    native_write = storage.write_utf8_file_atomic

    def write(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            try:
                raise OSError(error_number, "injected disk failure")
            except OSError as cause:
                raise WriteError("injected atomic write failure") from cause
        return native_write(*args, **kwargs)

    monkeypatch.setattr(module, "monotonic", lambda: now)
    monkeypatch.setattr(storage, "write_utf8_file_atomic", write)
    assert await memory.async_prepare_hybrid(["alice"], "Oscar") == [1.0, 0.0]
    assert memory.hybrid_status()["reason"] == "embedding_cache_not_persisted"
    assert memory._embedding_cache_dirty
    assert attempts == 1
    now += 1
    assert await memory.async_prepare_hybrid(["alice"], "Oscar") == [1.0, 0.0]
    assert attempts == 1
    now += module.EMBEDDING_CACHE_RETRY_SECONDS
    assert await memory.async_prepare_hybrid(["alice"], "Oscar") == [1.0, 0.0]
    assert attempts == 2
    assert not memory._embedding_cache_dirty
    assert (await cache.async_load())["embeddings"]


async def test_full_embedding_cache_reserves_each_owner_and_admits_later_facts(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as memory_module

    monkeypatch.setattr(memory_module, "MAX_CACHED_EMBEDDING_VALUES", 4)
    facts, cache = FakeStorage(), FakeStorage()
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    old = await memory.async_add("alice", "An old fact about tea.", "preferences", "explicit")
    await memory.async_add("alice", "Tea every morning.", "preferences", "explicit")
    bob = await memory.async_add("bob", "Bread every morning.", "preferences", "explicit")
    calls = []

    async def provider(texts):
        calls.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    memory.set_embedding_provider(provider, "old")
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert memory.hybrid_status()["capacity_limited"]
    assert not any("Bread" in call for call in calls)
    assert old["memory"]["memory_id"] not in memory._embedding_cache

    calls.clear()
    assert await memory.async_prepare_hybrid(["bob"], "bread")
    assert calls == ["preferences | Bread every morning.", "bread"]
    new = await memory.async_add("alice", "A new fact about tea.", "preferences", "explicit")
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert calls == ["preferences | A new fact about tea.", "tea"]
    assert set(memory._embedding_cache) == {row["memory"]["memory_id"] for row in (bob, new)}

    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    memory.set_embedding_provider(provider, "old")
    calls.clear()
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    assert await memory.async_prepare_hybrid(["bob"], "bread")
    assert calls == ["tea", "bread"]

    calls.clear()
    memory.set_embedding_provider(provider, "new")
    assert await memory.async_prepare_hybrid(["bob"], "bread")
    assert calls == ["preferences | Bread every morning.", "bread"]
    assert {entry.model for entry in memory._embedding_cache.values()} == {"new"}


async def test_legacy_anonymous_facts_and_cached_vectors_do_not_reserve_embedding_slots(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 4)
    facts, cache = FakeStorage(), FakeStorage()
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    for owner in ("alice", "bob", module.ANONYMOUS_USER_ID):
        await memory.async_add(owner, f"Fact for {owner}", "general", "explicit")
    (legacy,) = await memory.async_list(module.ANONYMOUS_USER_ID)
    cache.data = {"embeddings": {legacy.memory_id: {
        "model": "model", "fingerprint": module._embedding_fingerprint(legacy),
        "vector": [1.0, 0.0],
    }}}
    memory = PersistentMemory(facts, cache)
    await memory.async_initialize()
    assert cache.data == {"embeddings": {}}
    calls = []

    async def provider(inputs):
        calls.extend(inputs)
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model")
    assert await memory.async_prepare_hybrid([module.ANONYMOUS_USER_ID], "legacy") is None
    assert calls == []
    assert await memory.async_prepare_hybrid(
        ["alice", "bob", module.ANONYMOUS_USER_ID], "fact"
    ) == [1.0, 0.0]
    assert calls == ["general | Fact for bob", "general | Fact for alice", "fact"]
    assert len(cache.data["embeddings"]) == 2
    assert "capacity_limited" not in memory.hybrid_status()
    assert await memory.async_list(module.ANONYMOUS_USER_ID) == [legacy]
    assert len((await memory.async_backup_data())["memories"]) == 3


@pytest.mark.parametrize("automatic", [True, False])
@pytest.mark.parametrize("warm", [True, False])
async def test_repeated_deadlines_without_progress_cool_only_the_affected_mode(
    monkeypatch, automatic, warm
):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "AUTO_RECALL_EMBEDDING_SECONDS", 0.03)
    monkeypatch.setattr(module, "INTERACTIVE_SEARCH_EMBEDDING_SECONDS", 0.03)
    now = 100.0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    memory = await _memory()
    await memory.async_add("alice", "Keep this fact", "general", "explicit")
    calls = []
    stalled = not warm

    async def provider(inputs):
        calls.append(inputs)
        if stalled:
            await asyncio.Future()
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model")
    if warm:
        assert await memory.async_prepare_hybrid(["alice"], "prime")
    calls.clear()
    stalled = True
    key = f"{'automatic' if automatic else 'interactive'}_preparation_retry_after_seconds"
    for _ in range(2):
        assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=automatic) is None
    assert len(calls) == 2
    assert memory.hybrid_status()[key] == module.HYBRID_RETRY_INITIAL_SECONDS
    assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=automatic) is None
    assert len(calls) == 2

    stalled = False
    assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=not automatic)
    before = len(calls)
    assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=automatic) is None
    assert len(calls) == before
    now += module.HYBRID_RETRY_INITIAL_SECONDS
    assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=automatic)
    assert key not in memory.hybrid_status()


async def test_repeated_deadlines_with_new_vectors_keep_warming_without_cooldown(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "EMBEDDING_CACHE_BATCH_SIZE", 1)
    monkeypatch.setattr(module, "AUTO_RECALL_EMBEDDING_SECONDS", 0.03)
    cache = CountingCacheStorage()
    memory = await _memory(cache)
    for number in range(3):
        await memory.async_add("alice", f"Fact {number}", "general", "explicit")
    calls = []
    attempt_calls = 0

    async def provider(inputs):
        nonlocal attempt_calls
        attempt_calls += 1
        calls.extend(inputs)
        if attempt_calls > 1:
            await asyncio.Future()
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model")
    for count in range(1, 4):
        attempt_calls = 0
        assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=True) is None
        assert len(cache.data["embeddings"]) == count
        assert "automatic_preparation_retry_after_seconds" not in memory.hybrid_status()
    attempt_calls = 0
    assert await memory.async_prepare_hybrid(["alice"], "fact", automatic_recall=True)
    assert calls[-1] == "fact"


async def test_preparation_deadline_preserves_completed_batch(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "EMBEDDING_CACHE_BATCH_SIZE", 1)
    monkeypatch.setattr(module, "AUTO_RECALL_EMBEDDING_SECONDS", 0.05)
    cache = CountingCacheStorage()
    memory = await _memory(cache)
    for content in ("First fact about tea", "Second fact about tea"):
        await memory.async_add("alice", content, "general", "explicit")
    calls = []
    cancelled = asyncio.Event()

    async def provider(inputs):
        calls.extend(inputs)
        if len(calls) == 2:
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return [[1.0, 0.0] for _ in inputs]

    memory.set_embedding_provider(provider, "model")
    assert await memory.async_prepare_hybrid(["alice"], "tea", automatic_recall=True) is None
    assert cancelled.is_set()
    assert memory.hybrid_status()["reason"] == "embedding_preparation_timeout"
    assert len(cache.data["embeddings"]) == 1
    assert await memory.async_prepare_hybrid(["alice"], "tea") == [1.0, 0.0]
    assert len(cache.data["embeddings"]) == 2
    assert calls.count("general | First fact about tea") == 1


@pytest.mark.parametrize(
    "vectors",
    [[[True, 1.0], [1.0, 0.0]], [["1", 1.0], [1.0, 0.0]],
     [[1.0, 0.0], [1.0, 0.0, 0.0]], {0: [1.0, 0.0], 1: [1.0, 0.0]}],
)
async def test_malformed_provider_batch_never_changes_facts_or_cache(vectors):
    memory = await _memory()
    for content in ("First fact about tea", "Second fact about tea"):
        await memory.async_add("alice", content, "general", "explicit")
    facts = await memory.async_backup_data()

    async def provider(_inputs):
        return vectors

    memory.set_embedding_provider(provider, "model")
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert memory.hybrid_status()["status"] == "lexical_fallback"
    assert not memory._embedding_cache
    assert await memory.async_backup_data() == facts


async def test_unknown_query_identity_cannot_use_known_document_vectors():
    memory = await _memory()
    await memory.async_add("alice", "Tea every morning.", "preferences", "explicit")
    backend = "known"

    async def provider(texts):
        return EmbeddingBatch([[1.0, 0.0] for _ in texts], backend)

    memory.set_embedding_provider(provider, "alias")
    assert await memory.async_prepare_hybrid(["alice"], "tea")
    backend = None
    assert await memory.async_prepare_hybrid(["alice"], "tea") is None
    assert {entry.provider_model for entry in memory._embedding_cache.values()} == {"known"}


async def test_partial_coverage_preserves_lexical_and_semantic_matches(monkeypatch):
    from custom_components.extended_openai_conversation_responses import memory as module

    monkeypatch.setattr(module, "MAX_CACHED_EMBEDDING_VALUES", 4)
    memory = await _memory()
    for content in ("basement heating", "Laundry detergent", "Boiler schedule"):
        await memory.async_add("alice", content, "general", "explicit")
    query = "basement heating"

    async def provider(texts):
        return [[0.0, 1.0] if "Laundry" in text else [1.0, 0.0] for text in texts]

    memory.set_embedding_provider(provider, "model")
    vector = await memory.async_prepare_hybrid(["alice"], query)
    assert [row.content for row in await memory.async_search(
        "alice", query, query_embedding=vector, hybrid=True,
    )] == ["basement heating", "Boiler schedule"]


@pytest.mark.parametrize(
    "failure",
    [
        memory_module._EmbeddingPreparationBudgetExhausted,
        memory_module._EmbeddingPreparationTimedOut,
        TimeoutError,
    ],
)
async def test_stale_preparation_failure_does_not_throttle_replacement_provider(
    failure,
):
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    replacement = AsyncMock(side_effect=lambda inputs: [[1.0, 0.0] for _ in inputs])

    async def old_provider(inputs):
        memory.set_embedding_provider(replacement, "new", space_id="new-space")
        raise failure()

    memory.set_embedding_provider(old_provider, "old", space_id="old-space")
    assert (
        await memory.async_prepare_hybrid(["alice"], "breed", category="pets") is None
    )
    replacement.assert_not_awaited()
    assert not memory._preparation_retry_at
    assert await memory.async_prepare_hybrid(["alice"], "breed", category="pets") == [
        1.0,
        0.0,
    ]
    assert replacement.await_count == 2
    assert {entry.space_id for entry in memory._embedding_cache.values()} == {
        "new-space"
    }


async def test_embedding_capacity_smaller_than_one_vector_keeps_lexical_recall(
    monkeypatch,
):
    memory = await _memory()
    await memory.async_add("alice", "Oscar is a Cavachon.", "pets", "explicit")
    provider = AsyncMock(side_effect=lambda inputs: [[1.0, 0.0] for _ in inputs])
    memory.set_embedding_provider(provider, "alias")
    monkeypatch.setattr(memory_module, "MAX_CACHED_EMBEDDING_VALUES", 1)
    assert (
        await memory.async_prepare_hybrid(["alice"], "breed", category="pets") is None
    )
    assert not memory._embedding_cache
    assert len(await memory.async_search(["alice"], "Oscar")) == 1
