"""Restrictions follow an AI handoff through every round of just that turn."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation as conv,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    RuleMatch,
    validate_rule,
)
from tests.test_conversation_orchestration import _assist_fixture, _rule_runtime

RULE = {
    "id": "quick",
    "name": "Quick question",
    "phrases": ["quick question"],
    "action_type": "model_routing",
    "action": {"continue_to_ai": True},
}
ALL = ["exposed_states", "function_tools", "knowledge", "saved_memories"]


@pytest.mark.parametrize("bad", [None, "knowledge", ["unknown"], [True], [{}]])
def test_only_known_request_restrictions(bad):
    with pytest.raises(ValueError, match="request_skips"):
        validate_rule({**RULE, "request_skips": bad})


def test_legacy_defaults_and_local_handoff():
    assert validate_rule(RULE) == validate_rule({**RULE, "request_skips": []})
    local = {**RULE, "action_type": "local_action", "request_skips": ALL + ALL}
    action = {"actions": [{"delay": 1}]}
    with pytest.raises(ValueError, match="Continue to AI"):
        validate_rule({**local, "action": action})
    saved = validate_rule({**local, "action": {**action, "continue_to_ai": True}})
    assert validate_rule(saved)["request_skips"] == ALL


@pytest.mark.parametrize("skips", [ALL, *[[key] for key in ALL]])
async def test_request_only_admission_and_context(monkeypatch, skips):
    agent, invoke, _, _ = _assist_fixture(monkeypatch)
    rule = validate_rule({**RULE, "request_skips": skips})
    agent._request_rules = SimpleNamespace(
        async_match=AsyncMock(
            side_effect=[RuleMatch(rule, "quick question", False, 100.0), None]
        )
    )
    agent._request_rule_runtime = _rule_runtime()
    agent._memory = SimpleNamespace(initialized=True)
    agent._temporary_memory = None
    agent._knowledge = SimpleNamespace(initialized=True, source_count=1)
    agent.subentry.data.update(
        {
            conv.CONF_KNOWLEDGE_ENABLED: True,
            "memory_enabled": True,
            conv.CONF_EXPOSED_ENTITIES_ENABLED: True,
        }
    )
    agent._current_memory_scope_id = lambda: "alice"
    del agent._get_function_tools
    prepare = AsyncMock()
    monkeypatch.setattr(conv, "async_prepare_exposed_entity_context", prepare)
    original = agent._async_handle_chat_log.side_effect
    rounds = []

    async def provider(log, **kwargs):
        names = []
        for _ in range(2):
            await asyncio.sleep(0)
            tools = kwargs["function_tools_factory"]()
            names.append({t["spec"]["name"] for t in tools})
        rounds.append((conv._ACTIVE_TURN.get().request_skips, names))
        return await original(log, **kwargs)

    agent._async_handle_chat_log.side_effect = provider
    await invoke("quick question")
    assert not conv._ACTIVE_TURN.get().request_skips
    assert (
        agent._get_exposed_entities.call_count
        == prepare.await_count
        == int("exposed_states" not in skips)
    )
    assert agent._async_retrieve_memories.await_count == int(
        "saved_memories" not in skips
    )
    await invoke("ordinary follow up")
    assert (
        agent._get_exposed_entities.call_count
        == prepare.await_count
        == 1 + int("exposed_states" not in skips)
    )
    assert agent._async_retrieve_memories.await_count == 1 + int(
        "saved_memories" not in skips
    )
    assert [turn for turn, _ in rounds] == [set(skips), set()]
    for turn, names in rounds:
        assert names[0] == names[1]
        if "function_tools" in turn:
            assert not names[0]
        else:
            assert ("knowledge_search" in names[0]) == ("knowledge" not in turn)
            assert ("memory_search" in names[0]) == ("saved_memories" not in turn)
