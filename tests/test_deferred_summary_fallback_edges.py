"""Check deferred compaction preserves valid history and provider route identity."""

import asyncio

from custom_components.extended_openai_conversation_responses import (
    context_summary as summary,
)
from custom_components.extended_openai_conversation_responses.provider_content import (
    RoutedReasoning,
)
from homeassistant.components import conversation


async def test_summary_deadline_cancels_worker_and_applies_recent_fallback():
    manager = summary.DeferredContextSummaryManager()
    loop = asyncio.get_running_loop()
    worker = loop.create_future()
    active_prompt = conversation.SystemContent(content="current prompt")
    old_turn = conversation.UserContent(content="old")
    recent_turn = conversation.UserContent(content="kept")
    current_turn = conversation.UserContent(content="new")
    content = [active_prompt, old_turn, current_turn]
    manager._pending["chat"] = summary.PendingContextSummary(
        snapshot_length=2,
        snapshot_signature=summary._history_signature([old_turn]),
        fallback_content=[recent_turn],
        task=worker,
        created_at=loop.time() - 3,
        deadline=loop.time() - 1,
    )

    assert await manager.async_apply("chat", content)
    assert worker.cancelled()
    assert content == [active_prompt, recent_turn, current_turn]
    assert "chat" not in manager._pending


def test_reasoning_route_changes_the_prior_history_fingerprint():
    item = {"type": "reasoning", "id": "test-item"}
    left = conversation.AssistantContent(
        agent_id="agent", native=RoutedReasoning("route-a", item)
    )
    right = conversation.AssistantContent(
        agent_id="agent", native=RoutedReasoning("route-b", item)
    )
    assert summary._history_signature([left]) != summary._history_signature([right])
