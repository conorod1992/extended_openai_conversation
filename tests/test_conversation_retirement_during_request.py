"""Verify a queued conversation never proceeds using a retired registration."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import conversation
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    CONF_LOCAL_INTENTS_ENABLED,
)


@pytest.mark.parametrize("stage", ["lease", "preparation"])
async def test_request_returns_not_ready_if_registration_retires_during_admission(
    entry_agent, entry_input, monkeypatch, stage
):
    registration = conversation.AgentRegistration()
    entry_agent._agent_registration = registration
    entered, finish = asyncio.Event(), asyncio.Event()
    gate = get_agent_maintenance_gate(entry_agent.hass, "entry", "agent")
    real_shared = type(gate).shared

    def observe_shared(owner, *args, **kwargs):
        if owner is gate:
            entered.set()
        return real_shared(owner, *args, **kwargs)

    async def hold_preparation(*_args):
        entered.set()
        await finish.wait()

    if stage == "lease":
        monkeypatch.setattr(type(gate), "shared", observe_shared)
        async with gate.exclusive():
            task = asyncio.create_task(entry_agent.async_process(entry_input))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                registration.retire()
                entry_agent._agent_registration = conversation.AgentRegistration()
            except BaseException:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
    else:
        monkeypatch.setattr(
            conversation, "async_prepare_runtime_function_tools", hold_preparation
        )
        task = asyncio.create_task(entry_agent.async_process(entry_input))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            registration.retire()
            entry_agent._agent_registration = conversation.AgentRegistration()
        finally:
            finish.set()
    result = await asyncio.wait_for(task, 5)
    assert result.response.error_code is not None
    assert "assistant is not ready" in result.response.speech["plain"]["speech"]
    entry_agent._async_process_with_continuity.assert_not_awaited()


async def test_delay_recognition_can_run_when_local_intents_are_disabled(
    entry_agent, entry_input, monkeypatch
):
    chat_log = SimpleNamespace()
    options = {
        CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI: True,
        CONF_LOCAL_INTENTS_ENABLED: True,
    }
    broadcast = AsyncMock()
    monkeypatch.setattr(conversation, "async_try_broadcast_command", broadcast)
    model = entry_agent._async_handle_message_with_ha_tools = AsyncMock(
        return_value="scheduled"
    )

    async def detect_delay(
        _hass, request, chat, local_options, *, guest_active, on_delayed_action
    ):
        assert request is entry_input and chat is chat_log
        assert (
            local_options[CONF_LOCAL_INTENTS_ENABLED] is False and guest_active is False
        )
        on_delayed_action()
        return None

    monkeypatch.setattr(conversation, "async_try_handle_local_intent", detect_delay)
    assert (
        await entry_agent._async_dispatch_message(
            entry_input, chat_log, options, try_locally=False, guest_active=False
        )
        == "scheduled"
    )
    model.assert_awaited_once_with(
        entry_input, chat_log, options, recognized_delayed=True
    )
    broadcast.assert_not_awaited()
