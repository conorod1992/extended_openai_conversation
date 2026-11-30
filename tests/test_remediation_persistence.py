"""Persistence regressions independently observe data and provider accounting."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import conversation
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.debug import (
    DebugOpenAIClientProxy,
    get_debug_manager,
    request_debug_trace,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    usage_requests_page,
    usage_runs_page,
)
from homeassistant.util import dt as dt_util
from tests.test_memory import FakeStorage
from tests.test_usage_detail_lifecycle import DetailStorage, _manager, _request, _run


async def test_disabled_archive_still_prunes_existing_storage(monkeypatch):
    archive = SimpleNamespace(async_prune=AsyncMock())
    get_archive = AsyncMock(return_value=archive)
    monkeypatch.setattr(conversation, "async_get_archive", get_archive)

    @asynccontextmanager
    async def lease(_entity):
        yield

    monkeypatch.setattr(conversation, "conversation_request_lease", lease)
    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = SimpleNamespace()
    entity.entry = SimpleNamespace(entry_id="entry")
    entity.subentry = SimpleNamespace(
        subentry_id="agent", data={"archive_retention_days": 2}
    )
    entity._archive = None
    await entity._async_prune_archive_retention()
    archive.async_prune.assert_awaited_once_with(2)
    assert entity._archive is None  # cleanup does not enable collection


@pytest.mark.parametrize("debugging", [False, True])
@pytest.mark.parametrize(
    "outcome",
    ["success", "transport", "malformed", "cancelled", "boolean", "string",
     "nonfinite", "zero", "empty", "mixed_width"],
)
async def test_embedding_requests_account_for_usage_and_failures(debugging, outcome):
    usage = _manager(DetailStorage())
    await usage.async_initialize()
    vectors = {
        "boolean": [[True, 1.0]],
        "string": [["1.0", 1.0]],
        "nonfinite": [[float("inf"), 1.0]],
        "zero": [[0.0, 0.0]],
        "empty": [[]],
        "mixed_width": [[1.0], [1.0, 0.0]],
    }.get(outcome, [[1.0, 0.0]])
    inputs = ["tea", "coffee"] if len(vectors) == 2 else ["tea"]
    create = AsyncMock(
        return_value=SimpleNamespace(
            data=[
                SimpleNamespace(index=index + int(outcome == "malformed"), embedding=vector)
                for index, vector in enumerate(vectors)
            ],
            usage=SimpleNamespace(prompt_tokens=123, total_tokens=123),
        )
    )
    if outcome == "transport":
        create.side_effect = RuntimeError("provider unavailable")
    elif outcome == "cancelled":
        create.side_effect = asyncio.CancelledError("embedding request cancelled")
    entity = ExtendedOpenAIAgentEntity.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = SimpleNamespace(data={})
    entity.subentry = SimpleNamespace(subentry_id="agent", data={})
    entity.entry = SimpleNamespace(entry_id="entry", data={"api_provider": "openai"})
    entity.entry.runtime_data = DebugOpenAIClientProxy(
        SimpleNamespace(
            responses=SimpleNamespace(),
            chat=SimpleNamespace(completions=SimpleNamespace()),
            embeddings=SimpleNamespace(create=create),
        )
    )
    entity._usage = usage
    get_debug_manager(entity.hass, "entry", "agent").configure(enabled=debugging)
    error = {
        "transport": RuntimeError,
        "success": None,
        "cancelled": asyncio.CancelledError,
    }.get(outcome, ValueError)

    with request_debug_trace(entity, {"text": "tea"}, None) as trace:
        async with usage.async_run():
            if error is None:
                result = await entity._async_create_embeddings(
                    inputs, model="embedding-test"
                )
                assert result.vectors == [[1.0, 0.0]]
            else:
                with pytest.raises(error) as caught:
                    await entity._async_create_embeddings(
                        inputs, model="embedding-test"
                    )
                if outcome == "cancelled":
                    assert caught.value is create.side_effect

    create.assert_awaited_once_with(input=inputs, model="embedding-test")
    assert usage.as_dict()["api_request_count"] == 1
    assert usage.latest_run.request_count == 1
    assert usage.latest_run.successful
    total_tokens = 0 if outcome in {"transport", "cancelled"} else 123
    assert (
        usage.as_dict()["total_tokens"] == usage.latest_run.total_tokens == total_tokens
    )
    (record,) = usage.requests
    assert record.api_mode == record.request_stage == "embeddings"
    assert record.successful == (error is None)
    assert record.error_type == (error.__name__ if error is not None else None)
    if debugging:
        (captured,) = trace.provider_requests
        assert captured.purpose == "memory_embedding"
        assert captured.successful == record.successful
        assert captured.error_type == record.error_type
        assert captured.usage.get("total_tokens", 0) == total_tokens


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        ("base_url", "https://provider-b.example/v1"),
        ("api_provider", "azure"),
        ("api_version", "next-version"),
    ],
)
async def test_same_model_different_embedding_spaces_rebuild_cache_after_restart(
    restart, field, value
):
    storage, cache = FakeStorage(), FakeStorage()
    from custom_components.extended_openai_conversation_responses.memory import (
        PersistentMemory,
    )

    memory = PersistentMemory(storage, cache)
    await memory.async_initialize()
    await memory.async_add("user", "Tea preference", "preference", "explicit")
    provider_a = AsyncMock(return_value=[[1.0, 0.0]])
    from custom_components.extended_openai_conversation_responses.agent_configuration import (
        sync_memory_embedding_provider,
    )

    entity = SimpleNamespace(
        _memory=memory,
        entry=SimpleNamespace(
            data={"api_provider": "openai", "base_url": "https://provider-a.example/v1"}
        ),
        subentry=SimpleNamespace(
            data={
                "memory_retrieval_mode": "hybrid",
                "memory_embedding_model": "same-model",
            }
        ),
        _async_create_embeddings=provider_a,
    )
    sync_memory_embedding_provider(entity)
    await memory.async_prepare_hybrid(["user"], "tea")
    restarted = PersistentMemory(storage, cache) if restart else memory
    await restarted.async_initialize()
    provider_b = AsyncMock(return_value=[[0.0, 1.0]])
    entity._memory = restarted
    entity.entry.data[field] = value
    entity._async_create_embeddings = provider_b
    sync_memory_embedding_provider(entity)
    await restarted.async_prepare_hybrid(["user"], "tea")
    assert provider_b.await_count == 2  # stored content and query both use B
    assert all(item.get("space_id") for item in cache.data["embeddings"].values())


async def test_idle_usage_read_paths_hide_expired_details(monkeypatch):
    manager = _manager(DetailStorage(), request_retention_days=1, run_retention_days=1)
    await manager.async_initialize()
    now = dt_util.utcnow()
    manager.runs = [_run("run-one", now.isoformat())]
    manager.requests = [_request("one", now.isoformat())]
    assert usage_runs_page(manager)["runs"]
    monkeypatch.setattr(dt_util, "utcnow", lambda: now + timedelta(days=2))
    assert usage_runs_page(manager)["runs"] == []
    assert usage_requests_page(manager, "run-one")["requests"] == []
    assert manager.latest_run is None


async def test_legacy_embedding_cache_regenerates_and_unchanged_space_reuses_it():
    from custom_components.extended_openai_conversation_responses.memory import (
        PersistentMemory,
    )

    storage, cache = FakeStorage(), FakeStorage()
    memory = PersistentMemory(storage, cache)
    await memory.async_initialize()
    await memory.async_add("user", "Tea preference", "preference", "explicit")
    provider = AsyncMock(return_value=[[1.0, 0.0]])
    memory.set_embedding_provider(provider, "same-model", space_id="known-space")
    await memory.async_prepare_hybrid(["user"], "tea")
    provider.reset_mock()
    await memory.async_prepare_hybrid(["user"], "tea")
    assert provider.await_count == 1
    for item in cache.data["embeddings"].values():
        item.pop("space_id")
    restarted = PersistentMemory(storage, cache)
    await restarted.async_initialize()
    restarted.set_embedding_provider(provider, "same-model", space_id="known-space")
    provider.reset_mock()
    await restarted.async_prepare_hybrid(["user"], "tea")
    assert provider.await_count == 2
