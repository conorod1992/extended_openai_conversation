"""Genuine HA setup/reload and public request-entry ownership acceptance."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_maintenance,
    backup,
    conversation as agent_module,
    debug,
    ha_permissions,
    request_static_cache,
    voice_identity_runtime,
)
from custom_components.extended_openai_conversation_responses.const import (
    DOMAIN,
    SERVICE_PROCESS,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    ToolSnapshot,
    current_snapshot,
    tool_snapshot_scope,
)
from custom_components.extended_openai_conversation_responses.request_origin import (
    bind_request_satellite,
    get_request_satellite,
)
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry


async def test_request_entry_identity_and_public_paths_survive_real_setup_reload(
    hass, hass_admin_user, monkeypatch
):
    """Real startup/reload preserves ownership and both APIs complete without a model."""
    cls = agent_module.ExtendedOpenAIAgentEntity
    names = (
        "async_process",
        "async_process_direct",
        "_async_process",
        "_async_process_with_continuity",
        "_async_process_claimed",
        "_execute_function_tool",
        "_async_dispatch_function_tool",
        "_async_retrieve_memories",
        "_async_select_memories",
        "_async_rank_memories",
        "_async_retrieve_temporary_memories",
        "_async_load_temporary_memories",
        "_async_execute_memory_tool",
        "_async_execute_temporary_memory_tool",
        "_async_execute_archive_tool",
        "_async_execute_knowledge_tool",
    )
    base_executor = agent_module.ExtendedOpenAIBaseLLMEntity._execute_function_tool
    owners = {name: getattr(cls, name) for name in names}
    helpers = (
        agent_maintenance.conversation_request_lease,
        debug.conversation_debug_trace,
        request_static_cache.formatted_tool_cache,
        voice_identity_runtime.voice_identity_scope,
    )
    entry = _make_entry(
        "Owned Conversation Entry", include_ai_task=False, local_intents=True
    )
    await _setup_entry(hass, entry)
    caller = Context(user_id=hass_admin_user.id)
    outer = Context(user_id="outside-request")
    with ha_permissions.bind_active_ha_context(outer):
        for reloaded in (False, True):
            if reloaded:
                assert await hass.config_entries.async_reload(entry.entry_id)
                await hass.async_block_till_done()
            assert (
                agent_module.ExtendedOpenAIBaseLLMEntity._execute_function_tool
                is base_executor
            )
            for name, method in owners.items():
                assert getattr(cls, name) is method
                assert not hasattr(method, "__wrapped__")
            assert helpers == (
                agent_maintenance.conversation_request_lease,
                debug.conversation_debug_trace,
                request_static_cache.formatted_tool_cache,
                voice_identity_runtime.voice_identity_scope,
            )
            agent = conversation.async_get_agent(hass, entry.entry_id)
            assert isinstance(agent, cls)
            provider = AsyncMock(
                side_effect=AssertionError("Local request reached provider")
            )
            monkeypatch.setattr(agent, "_async_handle_message_with_ha_tools", provider)
            manager = debug.get_debug_manager(
                hass, entry.entry_id, agent.subentry.subentry_id
            )
            manager.configure(enabled=True)
            before = manager.status()["count"]
            result = await conversation.async_converse(
                hass=hass,
                text="what time is it",
                conversation_id=None,
                context=caller,
                language="en",
                agent_id=entry.entry_id,
            )
            assert result.response.error_code is None
            assert result.conversation_id
            assert ha_permissions.get_active_ha_context() is outer
            direct = await hass.services.async_call(
                DOMAIN,
                SERVICE_PROCESS,
                {
                    "agent_id": agent.entity_id,
                    "text": "what time is it",
                    "language": "en",
                },
                blocking=True,
                return_response=True,
                context=caller,
            )
            assert direct["handled_locally"] is True
            assert direct["response"]
            assert direct["conversation_id"]
            assert ha_permissions.get_active_ha_context() is outer
            assert manager.status()["count"] == before + 2
            provider.assert_not_awaited()


async def test_mutual_process_delegation_does_not_strand_backups(
    hass, hass_admin_user, monkeypatch
):
    """Exercise inherited reader ownership across HA service dispatch."""
    entries = [
        _make_entry(name, include_ai_task=False, local_intents=True)
        for name in ("North", "South")
    ]
    for entry in entries:
        await _setup_entry(hass, entry)
    agents = [conversation.async_get_agent(hass, entry.entry_id) for entry in entries]
    gates = [
        agent_maintenance.get_agent_maintenance_gate(
            hass, agent.entry.entry_id, agent.subentry.subentry_id
        )
        for agent in agents
    ]
    ready = asyncio.Barrier(3)
    delegate = asyncio.Event()
    attempted = asyncio.Barrier(2)
    prepare = agent_module.async_prepare_runtime_function_tools

    async def process(agent):
        return await hass.services.async_call(
            DOMAIN,
            SERVICE_PROCESS,
            {"agent_id": agent.entity_id, "text": "what time is it", "language": "en"},
            blocking=True,
            return_response=True,
            context=Context(user_id=hass_admin_user.id),
        )

    async def delegate_during_preparation(hass, data):
        index = next(i for i, agent in enumerate(agents) if agent.subentry.data is data)
        await ready.wait()
        await delegate.wait()
        with pytest.raises(HomeAssistantError, match="maintenance"):
            await process(agents[1 - index])
        await attempted.wait()
        return await prepare(hass, data)

    monkeypatch.setattr(
        agent_module, "async_prepare_runtime_function_tools", delegate_during_preparation
    )
    async with asyncio.timeout(15), asyncio.TaskGroup() as group:
        requests = [group.create_task(process(agent)) for agent in agents]
        await ready.wait()
        backups = [
            group.create_task(backup.async_create_backup(hass, agent.entry, agent.subentry))
            for agent in agents
        ]
        while not all(gate._waiting_writers for gate in gates):
            await asyncio.sleep(0)
        delegate.set()
    assert all(request.result()["handled_locally"] for request in requests)
    assert all(task.result()["json"] for task in backups)
    for gate in gates:
        assert not gate._reader_tasks and not gate._writer_active


@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("outcome", ["raised", "cancelled"])
async def test_snapshot_boundary_precedes_maintenance_and_restores_failed_entries(
    hass, hass_admin_user, monkeypatch, direct, outcome
):
    """Fault lower preparation seams while keeping the real entry owners/lease."""
    from tests_real_ha.test_cross_feature_acceptance import _agent

    agent = await _agent(hass)
    parent = ToolSnapshot(
        caller_provided=True, caller_prompt="parent", unavailable_sources=["retain"]
    )
    parent_tools = parent.tools
    outer_context, child_context = Context(), Context(user_id=hass_admin_user.id)
    request = conversation.ConversationInput(
        text="snapshot failure",
        context=child_context,
        conversation_id=None,
        device_id=None,
        satellite_id="assist_satellite.child",
        language="en",
        agent_id=agent.entity_id,
    )
    entered, hold = asyncio.Event(), asyncio.Event()
    snapshots, restored = [], []
    original_lease = agent_module.conversation_request_lease
    failure = RuntimeError("snapshot preparation failed")

    @asynccontextmanager
    async def inspect_lease(entity):
        snapshot = current_snapshot()
        snapshots.append(snapshot)
        assert snapshot is not parent and not snapshot.caller_provided
        assert snapshot.tools == {} and snapshot.unavailable_sources == []
        assert snapshot.caller_prompt == ""
        assert ha_permissions.get_active_ha_context() is child_context
        assert get_request_satellite() == "assist_satellite.child"
        async with original_lease(entity):
            yield

    async def fail_preparation(_hass, _data):
        entered.set()
        assert current_snapshot() is snapshots[0]
        if outcome == "raised":
            raise failure
        await hold.wait()

    monkeypatch.setattr(agent_module, "conversation_request_lease", inspect_lease)
    monkeypatch.setattr(
        agent_module, "async_prepare_runtime_function_tools", fail_preparation
    )

    async def invoke():
        try:
            method = agent.async_process_direct if direct else agent.async_process
            await method(request)
        finally:
            restored.append(
                (
                    current_snapshot(),
                    ha_permissions.get_active_ha_context(),
                    get_request_satellite(),
                )
            )
            entered.set()

    with (
        tool_snapshot_scope(parent),
        ha_permissions.bind_active_ha_context(outer_context),
        bind_request_satellite(hass, "assist_satellite.parent"),
    ):
        task = asyncio.create_task(invoke())
        await entered.wait()
        if outcome == "cancelled":
            task.cancel("snapshot cancellation")
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            assert caught.value.args == ("snapshot cancellation",)
        else:
            with pytest.raises(RuntimeError) as caught:
                await task
            assert caught.value is failure
        assert current_snapshot() is parent
    assert len(restored) == 1
    assert restored[0][0] is parent and restored[0][1] is outer_context
    assert restored[0][2] == "assist_satellite.parent"
    assert parent.tools is parent_tools and parent.tools == {}
    assert parent.caller_prompt == "parent" and parent.unavailable_sources == ["retain"]
    gate = agent_maintenance.get_agent_maintenance_gate(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    assert (
        gate._active_readers == 0
        and gate._reader_depth == {}
        and gate._reader_tasks == {}
    )


async def _process_rule(hass, admin, agent, text):
    return await hass.services.async_call(
        DOMAIN,
        SERVICE_PROCESS,
        {"agent_id": agent.entity_id, "text": text, "language": "en"},
        blocking=True,
        return_response=True,
        context=Context(user_id=admin.id),
    )


async def test_request_route_skipping_functions_uses_tool_free_wire(
    hass, hass_admin_user, monkeypatch
):
    from tests_real_ha.test_provider_wire_e2e import (
        _agent,
        _chat_sse_text,
        _install_wire,
    )

    agent = await _agent(
        hass,
        "chat_completions",
        model="gpt-5.6",
        reasoning_effort="none",
        web_search=False,
        max_function_calls_per_conversation=5,
        continue_conversation="ha_default",
    )
    await agent._request_rules.async_create(
        {
            "name": "Quick question",
            "phrases": ["quick question"],
            "action_type": "model_routing",
            "action": {
                "scope": "request",
                "continue_to_ai": True,
                "reasoning_effort": "high",
            },
            "request_skips": ["function_tools"],
        }
    )
    wire = _install_wire(
        monkeypatch, agent, [_chat_sse_text("First"), _chat_sse_text("Second")]
    )
    for text in ("quick question", "ordinary question"):
        await _process_rule(hass, hass_admin_user, agent, text)
    first, second = [request["body"] for request in wire.requests]
    assert first["reasoning_effort"] == "high" and not first.get("tools")
    assert second["reasoning_effort"] == "none" and second["tools"]


async def test_reciprocal_rule_maintenance_does_not_deadlock(hass, hass_admin_user):
    from tests_real_ha.test_conversation_sequence_journeys import _local

    entries = [
        _make_entry(name, include_ai_task=False, local_intents=True)
        for name in ["North", "South"]
    ]
    for entry in entries:
        await _setup_entry(hass, entry)
    agents = [conversation.async_get_agent(hass, e.entry_id) for e in entries]
    barrier = asyncio.Barrier(2)
    simultaneous = False

    async def join(call):
        if simultaneous:
            await barrier.wait()

    hass.services.async_register("probe", "join", join)
    for a, b in zip(agents, agents[::-1], strict=True):
        await a._request_rules.async_create(
            _local(
                "cross rebuild",
                [
                    {"action": "probe.join"},
                    {
                        "action": DOMAIN + ".rebuild_memory_embeddings",
                        "data": {
                            "config_entry": b.entry.entry_id,
                            "agent_id": b.entity_id,
                        },
                    },
                ],
                "Done",
            )
        )

    async def run(agent):
        return await _process_rule(hass, hass_admin_user, agent, "cross rebuild")

    control = await run(agents[0])
    simultaneous = True
    async with asyncio.timeout(15):
        results = await asyncio.gather(
            *(run(a) for a in agents), return_exceptions=True
        )
    simultaneous = False
    after = await run(agents[1])
    assert control["successful"] and after["successful"]
    assert all(result["handled_locally"] for result in results)
    assert any(not result["successful"] for result in results)
    for agent in agents:
        assert (await backup.async_create_backup(hass, agent.entry, agent.subentry))[
            "json"
        ]
