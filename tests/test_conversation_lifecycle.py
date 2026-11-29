"""Focused tests for the start-fresh conversation lifecycle."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation as conversation_module,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
)
from custom_components.extended_openai_conversation_responses.continuity import (
    ConversationContinuity,
)
from custom_components.extended_openai_conversation_responses.conversation_lifecycle import (
    async_reset_conversation_context,
    begin_conversation_lifecycle,
    end_conversation_lifecycle,
    request_fresh_conversation,
    requested_conversation_reset,
)
from custom_components.extended_openai_conversation_responses.function_groups import (
    reset_function_group_runtime,
)
from custom_components.extended_openai_conversation_responses.request import (
    assemble_integration_function_tools,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    get_request_rule_runtime,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from homeassistant.core import Context
from homeassistant.components import conversation
from homeassistant.helpers import intent
from homeassistant.exceptions import HomeAssistantError


async def test_failed_agent_initialization_returns_retryable_assist_error() -> None:
    """Requests queued during startup fail safely after initialization fails."""
    agent = object.__new__(conversation_module.ExtendedOpenAIAgentEntity)
    agent._agent_registration = conversation_module.AgentRegistration(ready=asyncio.Event(), failed=True)
    agent._agent_registration.ready.set()
    user_input = SimpleNamespace(
        language="en", conversation_id="conversation-1", text="hello"
    )

    result = await agent._async_process(user_input)

    assert result.conversation_id == "conversation-1"
    assert result.response.error_code is intent.IntentResponseErrorCode.UNKNOWN
    assert "not ready to process requests" in result.response.speech["plain"]["speech"]


async def test_empty_assist_input_returns_empty_speech_without_starting_request() -> None:
    """Whitespace-only input is handled locally before runtime managers are needed."""
    agent = object.__new__(conversation_module.ExtendedOpenAIAgentEntity)
    agent._agent_registration = None
    user_input = SimpleNamespace(
        language="en", conversation_id="conversation-empty", text="  \t"
    )

    result = await agent._async_process(user_input)

    assert result.conversation_id == "conversation-empty"
    assert result.response.speech["plain"]["speech"] == ""
    assert result.continue_conversation is False


async def test_missing_continuity_manager_returns_retryable_assist_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An optional continuity manager outage does not enter provider processing."""
    agent = object.__new__(conversation_module.ExtendedOpenAIAgentEntity)
    agent._continuity = None
    agent.subentry = SimpleNamespace(data={}, subentry_id="agent")
    agent._resolve_live_guest_policy = lambda: SimpleNamespace(guest_active=False)
    monkeypatch.setattr(
        conversation_module, "voice_source_device_id", lambda _input: None
    )
    monkeypatch.setattr(
        conversation_module,
        "resolve_data_scope",
        lambda *_args: SimpleNamespace(device_id=None),
    )
    user_input = SimpleNamespace(
        context=Context(),
        as_llm_context=lambda _domain: SimpleNamespace(context=None),
        conversation_id="conversation-2",
        language="en",
    )

    result = await agent._async_process_with_continuity(user_input)

    assert result.conversation_id == "conversation-2"
    assert result.response.error_code is intent.IntentResponseErrorCode.UNKNOWN


async def test_claimed_conversation_id_collision_is_replaced_and_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conflicting claimed ID gets a replacement before processing the turn."""
    agent = object.__new__(conversation_module.ExtendedOpenAIAgentEntity)
    original = SimpleNamespace(
        conversation_id="shared", key="key", claim_token="claim"
    )
    replaced = SimpleNamespace(
        conversation_id="replacement", key="key", claim_token="claim"
    )
    expected = object()
    continuity = SimpleNamespace(
        guest_namespace=lambda _: None,
        async_resolve=AsyncMock(return_value=original),
        async_replace_conversation_id=AsyncMock(return_value=replaced),
        async_release=AsyncMock(),
    )
    agent._continuity = continuity
    agent.subentry = SimpleNamespace(data={}, subentry_id="agent")
    agent._resolve_live_guest_policy = lambda: SimpleNamespace(guest_active=False)
    agent._async_process_claimed = AsyncMock(return_value=expected)
    monkeypatch.setattr(
        conversation_module, "voice_source_device_id", lambda _input: None
    )
    monkeypatch.setattr(
        conversation_module,
        "resolve_data_scope",
        lambda *_args: SimpleNamespace(device_id=None),
    )
    monkeypatch.setattr(
        conversation_module,
        "claim_conversation_id",
        lambda *_args, **_kwargs: "replacement",
    )
    user_input = SimpleNamespace(
        context=Context(),
        as_llm_context=lambda _domain: SimpleNamespace(context=None),
        conversation_id="shared",
    )

    result = await agent._async_process_with_continuity(user_input)

    assert result is expected
    continuity.async_replace_conversation_id.assert_awaited_once_with(
        original, "replacement"
    )
    agent._async_process_claimed.assert_awaited_once()
    continuity.async_release.assert_awaited_once_with("key", "claim")


def test_reset_request_is_scoped_to_current_execution_context() -> None:
    token = begin_conversation_lifecycle()
    try:
        for state_session_id, memory_session_id in (
            (None, "memory-1"),
            ("state-1", None),
        ):
            with pytest.raises(
                RuntimeError, match="No active conversation is available to reset"
            ):
                request_fresh_conversation(state_session_id, memory_session_id)
            assert requested_conversation_reset() is None

        request = request_fresh_conversation(
            "continuity:user:alice", "continuity:user:alice"
        )
        assert requested_conversation_reset() == request
    finally:
        end_conversation_lifecycle(token)

    assert requested_conversation_reset() is None
    with pytest.raises(RuntimeError, match="No active conversation"):
        request_fresh_conversation(None, None)


async def test_reset_clears_only_ephemeral_managed_session_state() -> None:
    hass = cast(Any, SimpleNamespace(data={}))
    continuity = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert first.key is not None
    await continuity.async_record_success(
        first.key,
        first.claim_token,
        [conversation.SystemContent(content="system")],
    )

    state_session_id = f"continuity:{first.key}"
    await continuity.async_set_memory_bundle(
        state_session_id, [("alice", "memory-1")], 30
    )
    function_groups = reset_function_group_runtime(hass, "entry", "agent")
    function_groups.begin(state_session_id, 30).loaded_group_ids.add("lights")
    request_rules = get_request_rule_runtime(hass, "entry", "agent")
    request_rules.set(state_session_id, {"model": "test-model"}, 30)

    await async_reset_conversation_context(
        hass,
        continuity,
        "entry",
        "agent",
        continuity_key=first.key,
        state_session_id=state_session_id,
        memory_session_id=state_session_id,
    )

    assert function_groups.stats()["active_function_group_sessions"] == 0
    assert request_rules.get(state_session_id, 30) == {}
    assert await continuity.async_get_memory_bundle(state_session_id, 30) is None
    fresh = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert fresh.conversation_id != first.conversation_id
    assert fresh.history == []
    assert fresh.resumed is False


async def test_user_reset_does_not_erase_newer_in_flight_claim() -> None:
    continuity = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert first.key is not None
    await continuity.async_record_success(
        first.key,
        first.claim_token,
        [conversation.SystemContent(content="old")],
    )

    newer = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert newer.key == first.key
    assert await continuity.async_request_end(first.key) is True

    overlap = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert overlap.key is None
    assert overlap.conversation_id != first.conversation_id

    await continuity.async_record_success(
        newer.key,
        newer.claim_token,
        [conversation.SystemContent(content="newer")],
    )
    fresh = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    assert fresh.key == first.key
    assert fresh.conversation_id != first.conversation_id
    assert fresh.history == []
    assert fresh.resumed is False


async def test_ha_default_reset_retires_returned_conversation_id() -> None:
    from homeassistant.helpers.chat_session import ChatSession

    hass = cast(Any, SimpleNamespace(data={}))
    session = ChatSession("incoming")
    continuity = ConversationContinuity("agent")
    await async_reset_conversation_context(
        hass,
        continuity,
        "entry",
        "agent",
        continuity_key=None,
        state_session_id="conversation:incoming",
        memory_session_id="conversation:incoming",
        chat_session=session,
    )

    fresh = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        user_scope("alice", source="test"),
        "kitchen",
        "incoming",
        30,
    )
    assert fresh.conversation_id is None

    later = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        user_scope("alice", source="test"),
        "kitchen",
        "incoming",
        30,
    )
    assert later.conversation_id is None


def test_lifecycle_tool_is_builtin_and_reserved() -> None:
    token = begin_conversation_lifecycle()
    try:
        tools = assemble_integration_function_tools(
            {},
            set(),
            memory_scope_available=False,
            temporary_scope_available=False,
            knowledge_available=False,
            archive_available=False,
        )
    finally:
        end_conversation_lifecycle(token)

    lifecycle = next(
        tool
        for tool in tools
        if tool.get("spec", {}).get("name") == "start_fresh_conversation"
    )
    assert lifecycle["function"] == {
        "type": "conversation_lifecycle",
        "operation": "start_fresh",
    }
    assert lifecycle["spec"]["parameters"]["additionalProperties"] is False

    with pytest.raises(HomeAssistantError, match="Reserved conversation lifecycle"):
        assemble_integration_function_tools(
            {},
            {"start_fresh_conversation"},
            memory_scope_available=False,
            temporary_scope_available=False,
            knowledge_available=False,
            archive_available=False,
        )


@pytest.mark.parametrize("state_session_id", ["opaque-session", "conversation:"])
async def test_reset_without_conversation_id_skips_ignore(
    monkeypatch: pytest.MonkeyPatch,
    state_session_id: str,
) -> None:
    """Only a non-empty HA conversation id should be ignored after reset."""
    continuity = Mock()
    continuity.async_request_end = AsyncMock()
    continuity.async_retire_chat_session = AsyncMock()
    continuity.async_clear_memory_bundle = AsyncMock()

    request_rules = Mock()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.conversation_lifecycle.get_function_group_runtime",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.conversation_lifecycle.get_request_rule_runtime",
        lambda *_args: request_rules,
    )

    hass = Mock()
    await async_reset_conversation_context(
        hass,
        continuity,
        "entry-1",
        "subentry-1",
        continuity_key=None,
        state_session_id=state_session_id,
        memory_session_id="memory-1",
    )

    continuity.async_request_end.assert_not_awaited()
    continuity.async_retire_chat_session.assert_not_awaited()
    continuity.async_clear_memory_bundle.assert_awaited_once_with("memory-1")
    request_rules.reset.assert_called_once_with(state_session_id)
