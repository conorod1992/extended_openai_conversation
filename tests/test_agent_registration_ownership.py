"""An asynchronous registration cannot publish or wake another registration."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_configuration,
    conversation,
    conversation_archive,
    guest_mode,
)
from tests.test_agent_configuration_lifecycle import startup as startup


def _remove(startup):
    callbacks = startup.removals[:]
    startup.removals.clear()
    for callback in callbacks:
        callback()


@pytest.mark.parametrize("stage", ["required", "optional"])
async def test_removed_initialization_cannot_publish_resources(startup, stage):
    entered = asyncio.Event()
    release = asyncio.Event()
    getter = startup.getters["usage" if stage == "required" else "archive"]
    result = getter.return_value

    async def initialize(*_args):
        entered.set()
        await release.wait()
        return result

    getter.side_effect = initialize
    task = asyncio.create_task(startup.agent.async_added_to_hass())
    await entered.wait()
    ready = startup.agent._agent_registration.ready
    _remove(startup)
    retired_while_initializing = startup.agent._agent_registration.retired
    assert not ready.is_set()
    release.set()
    await task
    try:
        assert retired_while_initializing
        assert startup.agent._agent_registration.retired
        assert startup.scheduled == []
        conversation.conversation.async_set_agent.assert_not_called()
    finally:
        _remove(startup)


@pytest.mark.parametrize("old_outcome", ["success", "failure", "cancellation"])
async def test_old_initialization_cannot_settle_new_registration(
    startup, monkeypatch, old_outcome
):
    hass = startup.agent.hass
    conversation_archive.async_start_archive_retention(hass)
    await startup.background[0]
    assert len(startup.scheduled) == 1
    _, prune, _, cancel = startup.scheduled[0]

    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def initialize():
        nonlocal calls
        index = calls
        calls += 1
        entered[index].set()
        await release[index].wait()
        if index == 0:
            if old_outcome == "failure":
                raise OSError("old initialization failed")
            if old_outcome == "cancellation":
                raise asyncio.CancelledError

    monkeypatch.setattr(startup.agent, "_async_initialize_agent_state", initialize)
    monkeypatch.setattr(
        startup.agent, "_async_initialize_optional_managers", AsyncMock()
    )
    old = asyncio.create_task(startup.agent.async_added_to_hass())
    await entered[0].wait()
    old_ready = startup.agent._agent_registration.ready
    old_callbacks = startup.removals[:]
    _remove(startup)
    new = asyncio.create_task(startup.agent.async_added_to_hass())
    await entered[1].wait()
    new_ready = startup.agent._agent_registration.ready
    release[0].set()
    old_result = await asyncio.gather(old, return_exceptions=True)
    try:
        if old_outcome == "failure":
            assert isinstance(old_result[0], OSError)
        elif old_outcome == "cancellation":
            assert isinstance(old_result[0], asyncio.CancelledError)
        else:
            assert old_result == [None]
        assert old_ready.is_set()
        assert startup.agent._agent_registration.ready is new_ready
        assert not new_ready.is_set()
        assert not startup.agent._agent_registration.failed
        for callback in old_callbacks:
            callback()
        assert not startup.agent._agent_registration.failed
        assert not new_ready.is_set()
        conversation.conversation.async_set_agent.assert_not_called()
        assert len(startup.scheduled) == 1
        cancel.assert_not_called()
    finally:
        release[1].set()
        await new
    try:
        assert new_ready.is_set()
        assert not startup.agent._agent_registration.failed
        conversation.conversation.async_set_agent.assert_called_once()
        assert len(startup.scheduled) == 1
    finally:
        _remove(startup)
        try:
            cancel.assert_not_called()
            archive = startup.getters["archive"].return_value
            archive.async_prune.reset_mock()
            await prune(None)
            archive.async_prune.assert_awaited_once()
        finally:
            conversation_archive.async_stop_archive_retention(hass)
    cancel.assert_called_once_with()


@pytest.mark.parametrize("replacements", [1, 2])
async def test_waiter_cannot_cross_registration_identity(startup, replacements):
    entered = asyncio.Event()

    class ObservedReady(asyncio.Event):
        async def wait(self):
            entered.set()
            return await super().wait()

    first = ObservedReady()
    startup.agent._agent_registration = conversation.AgentRegistration(ready=first)
    request = SimpleNamespace(text="", language="en", conversation_id=None)
    old = asyncio.create_task(startup.agent._async_process(request))
    await entered.wait()
    for _ in range(replacements):
        startup.agent._agent_registration = conversation.AgentRegistration(ready=asyncio.Event())
    startup.agent._agent_registration.ready.set()
    first.set()
    stale = await old
    assert stale.response.error_code is not None
    current = await startup.agent._async_process(request)
    assert current.response.error_code is None


async def test_retirement_during_maintenance_admission_skips_initialization(
    startup, monkeypatch
):
    entered, release = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def admission(_agent):
        entered.set()
        await release.wait()
        yield

    monkeypatch.setattr(conversation, "conversation_request_lease", admission)
    task = asyncio.create_task(startup.agent.async_added_to_hass())
    await entered.wait()
    _remove(startup)
    release.set()
    await task
    conversation.ConversationEntity.async_added_to_hass.assert_not_awaited()
    for getter in startup.getters.values():
        getter.assert_not_awaited()
    assert startup.scheduled == []
    assert startup.agent._agent_registration.ready.is_set()
    assert startup.agent._agent_registration.retired


async def test_retired_optional_load_cannot_publish_into_replacement(startup):
    entered, release = asyncio.Event(), asyncio.Event()
    previous, replacement = object(), object()
    getter = startup.getters["knowledge"]

    async def old_load(*_args):
        entered.set()
        await release.wait()
        return previous

    getter.side_effect = old_load
    retired = startup.agent._agent_registration = conversation.AgentRegistration()
    old = asyncio.create_task(
        conversation.async_ensure_optional_manager(
            startup.agent,
            attribute="_knowledge",
            subsystem="knowledge",
            loader=getter,
            failure_message="Unable to load Knowledge",
        )
    )
    await entered.wait()
    retired.retire()

    getter.side_effect = None
    getter.return_value = replacement
    try:
        await startup.agent.async_added_to_hass()
        current = startup.agent._agent_registration
        assert current is not retired and current.ready.is_set()
        assert startup.agent._knowledge is replacement
        assert retired.optional_loads["_knowledge"] is not None
        assert current.optional_loads == {}
    finally:
        release.set()
        with pytest.raises(conversation.AgentRegistrationRetired):
            await old
    assert startup.agent._knowledge is replacement
    assert current.optional_loads == {}
    conversation.conversation.async_set_agent.assert_called_once()
    _remove(startup)


async def test_timed_out_optional_load_is_reused_and_can_recover(startup, monkeypatch):
    agent = startup.agent
    registration = agent._agent_registration = conversation.AgentRegistration()
    monkeypatch.setattr(agent_configuration, "_OPTIONAL_LOAD_TIMEOUT", 0)
    entered, release = asyncio.Event(), asyncio.Event()
    manager = object()

    async def load():
        entered.set()
        await release.wait()
        return manager

    loader = AsyncMock(side_effect=load)
    try:
        with pytest.raises(TimeoutError, match="still loading"):
            await agent_configuration.async_load_optional(agent, "knowledge", loader)
        await entered.wait()
        running = registration.optional_loads["knowledge"]
        with pytest.raises(TimeoutError, match="still loading"):
            await agent_configuration.async_load_optional(agent, "knowledge", loader)
        assert registration.optional_loads["knowledge"] is running
        loader.assert_awaited_once()
        release.set()
        assert await running is manager
        assert (
            await agent_configuration.async_load_optional(agent, "knowledge", loader)
            is manager
        )
        assert not registration.optional_loads
        loader.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(*registration.optional_loads.values(), return_exceptions=True)


async def test_retired_reconciliation_waiter_leaves_replacement_settings_alone(
    startup, monkeypatch
):
    agent = startup.agent
    registration = agent._agent_registration = conversation.AgentRegistration()
    lock = asyncio.Lock()
    setattr(agent, agent_configuration._RUNTIME_CONFIG_LOCK, lock)
    refresh = Mock()
    monkeypatch.setattr(agent_configuration, "_refresh_non_manager_state", refresh)
    async with lock:
        reconcile = asyncio.create_task(
            agent_configuration.async_reconcile_runtime_configuration(agent, force=True)
        )
        await asyncio.sleep(0)
        assert not reconcile.done()
        registration.retire()
        replacement = agent._agent_registration = conversation.AgentRegistration()
    with pytest.raises(conversation.AgentRegistrationRetired):
        await reconcile
    assert agent._agent_registration is replacement
    refresh.assert_not_called()


async def test_retired_guest_recovery_cannot_replace_new_registrations_manager(
    startup, monkeypatch
):
    agent = startup.agent
    await agent.async_added_to_hass()
    old_manager = agent._guest_mode = SimpleNamespace(initialized=False)
    old_registration = agent._agent_registration
    entered, release = asyncio.Event(), asyncio.Event()
    stale_result = object()

    async def recover(*_args):
        entered.set()
        await release.wait()
        return stale_result

    monkeypatch.setattr(guest_mode, "async_get_guest_mode", recover)
    task = asyncio.create_task(
        agent_configuration.async_reconcile_runtime_configuration(agent, force=True)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert agent._guest_mode is old_manager
        _remove(startup)
        replacement = object()
        startup.getters["guest_mode"].return_value = replacement
        await agent.async_added_to_hass()
        assert old_registration.retired
        assert agent._agent_registration is not old_registration
        assert agent._guest_mode is replacement
        release.set()
        with pytest.raises(conversation.AgentRegistrationRetired):
            await task
        assert agent._guest_mode is replacement
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        _remove(startup)


@pytest.mark.parametrize("cancellations", [0, 2])
async def test_removal_drains_startup_before_cleanup_and_cancellation(
    startup, monkeypatch, cancellations
):
    initializing, release, removing = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    usage = startup.getters["usage"].return_value

    async def load_usage(*_args):
        initializing.set()
        await release.wait()
        return usage

    startup.getters["usage"].side_effect = load_usage
    initializing_task = asyncio.create_task(startup.agent.async_added_to_hass())
    await initializing.wait()
    ready = startup.agent._agent_registration.ready
    original_wait = ready.wait

    async def wait():
        removing.set()
        return await original_wait()

    monkeypatch.setattr(ready, "wait", wait)
    parent_cleanup = AsyncMock()
    unregister, remove_runtime = Mock(), Mock()
    monkeypatch.setattr(
        conversation.ConversationEntity, "async_will_remove_from_hass", parent_cleanup
    )
    monkeypatch.setattr(conversation, "unregister_legacy_agent", unregister)
    monkeypatch.setattr(conversation, "remove_function_group_runtime", remove_runtime)
    _remove(startup)
    task = asyncio.create_task(startup.agent.async_will_remove_from_hass())
    await removing.wait()
    try:
        assert not task.done()
        parent_cleanup.assert_not_awaited()
        for _ in range(cancellations):
            task.cancel()
            # Deliver each cancellation before the next one; no wall-clock delay.
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        await initializing_task
        if cancellations:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert ready.is_set()
        assert startup.scheduled == []
        unregister.assert_called_once()
        remove_runtime.assert_called_once()
        parent_cleanup.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(initializing_task, task, return_exceptions=True)
