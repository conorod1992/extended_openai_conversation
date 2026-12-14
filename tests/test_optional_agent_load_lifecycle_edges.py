"""Check optional subsystem initialization cannot escape registration ownership."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_configuration as config,
)


async def test_direct_optional_load_adopts_one_registration_for_later_calls():
    agent = SimpleNamespace()
    subsystem = object()
    load = AsyncMock(return_value=subsystem)
    assert await config.async_load_optional(agent, "archive", load) is subsystem
    registration = agent._agent_registration
    assert await config.async_load_optional(agent, "memory", load) is subsystem
    assert agent._agent_registration is registration
    assert registration.optional_loads == {}


async def test_retirement_before_optional_worker_starts_never_calls_loader(monkeypatch):
    registration = config.AgentRegistration()
    agent = SimpleNamespace(_agent_registration=registration)
    load = AsyncMock()
    original_create_task = asyncio.create_task
    with monkeypatch.context() as scoped:

        def retire_before_task(work):
            task = original_create_task(work)
            registration.retire()
            return task

        scoped.setattr(config.asyncio, "create_task", retire_before_task)
        with pytest.raises(config.AgentRegistrationRetired):
            await config.async_load_optional(agent, "archive", load)

    task = registration.optional_loads["archive"]
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
    load.assert_not_awaited()


async def test_cancelled_load_does_not_pop_replacement_task_for_same_subsystem():
    registration = config.AgentRegistration()
    agent = SimpleNamespace(_agent_registration=registration)
    started = asyncio.Event()
    parked = asyncio.Event()

    async def load():
        started.set()
        await parked.wait()

    caller = asyncio.create_task(config.async_load_optional(agent, "archive", load))
    await started.wait()
    retired = registration.optional_loads["archive"]
    replacement = asyncio.create_task(parked.wait())
    registration.optional_loads["archive"] = replacement
    try:
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert retired.cancelled()
        assert registration.optional_loads["archive"] is replacement
        assert not replacement.done()
    finally:
        parked.set()
        await asyncio.gather(replacement, caller, return_exceptions=True)


def test_noncallable_hybrid_binding_keeps_lexical_fallback_available(caplog):
    setter = Mock()
    agent = SimpleNamespace(
        _memory=SimpleNamespace(set_embedding_provider=setter),
        _async_create_embeddings=None,
        subentry=SimpleNamespace(
            data={config.CONF_MEMORY_RETRIEVAL_MODE: config.MEMORY_RETRIEVAL_HYBRID}
        ),
    )
    assert config.sync_memory_embedding_provider(agent) is False
    setter.assert_not_called()
    assert "Using lexical retrieval" in caplog.text


async def test_ready_optional_load_can_be_collected_before_starting_caller_resumes(
    monkeypatch,
):
    """Both callers get the same completed manager, even before HA registration."""

    class Agent:
        entry = SimpleNamespace(entry_id="entry")
        subentry = SimpleNamespace(subentry_id="agent")
        hass = object()

    agent = Agent()
    manager = object()
    loader = AsyncMock(return_value=manager)
    completed, resume = asyncio.Event(), asyncio.Event()

    async def hold_waiter(*args, **kwargs):
        result = await asyncio.wait(*args, **kwargs)
        completed.set()
        await resume.wait()
        return result

    monkeypatch.setattr(
        config, "asyncio", SimpleNamespace(**(vars(asyncio) | {"wait": hold_waiter}))
    )
    with config.agent_registration_scope(agent, None):
        first = asyncio.create_task(
            config.async_ensure_knowledge_manager(agent, loader)
        )
        try:
            await asyncio.wait_for(completed.wait(), 2)
            owner = agent._agent_registration
            assert await config.async_ensure_knowledge_manager(agent, loader)
            assert agent._knowledge is manager
            assert owner.optional_loads == {}
        finally:
            resume.set()
            result = await first
        assert result
    assert agent._agent_registration is owner
    assert agent._knowledge is manager
    loader.assert_awaited_once_with(agent.hass, "entry", "agent")
