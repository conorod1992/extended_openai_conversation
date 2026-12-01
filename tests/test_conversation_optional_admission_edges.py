"""Cover conversation admission when optional capabilities are incomplete."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import conversation
from custom_components.extended_openai_conversation_responses.const import CONF_SKILLS
from homeassistant.core import Context

Agent = conversation.ExtendedOpenAIAgentEntity


@pytest.mark.parametrize(
    ("vector", "model", "message"),
    [
        ({"invalid": 1.0}, "embeddings-model", "invalid vector"),
        ([1.0], 42, "invalid model identity"),
    ],
)
async def test_embedding_payload_rejects_malformed_vector_or_model(
    vector, model, message
):
    agent = Agent.__new__(Agent)
    agent.subentry = SimpleNamespace(data={})
    create = AsyncMock(
        return_value=SimpleNamespace(
            data=[SimpleNamespace(index=0, embedding=vector)],
            model=model,
        )
    )
    agent.entry = SimpleNamespace(
        runtime_data=SimpleNamespace(embeddings=SimpleNamespace(create=create))
    )

    with pytest.raises(ValueError, match=message):
        await agent._async_create_embeddings(["remember this"], model="requested-model")
    create.assert_awaited_once_with(model="requested-model", input=["remember this"])


def test_configured_skills_are_hidden_until_manager_loads(monkeypatch):
    agent = Agent.__new__(Agent)
    agent.subentry = SimpleNamespace(data={CONF_SKILLS: ["example"]})
    monkeypatch.setattr(
        agent, "_effective_guest_policy", lambda: SimpleNamespace(skills=True)
    )
    monkeypatch.setattr(conversation.SkillManager, "get_loaded_instance", lambda: None)
    assert agent._get_enabled_skills() == []


@pytest.mark.parametrize("user_id", ["alice", None])
def test_direct_personal_memory_scope_requires_an_authenticated_identity(user_id):
    agent = Agent.__new__(Agent)
    llm_context = SimpleNamespace(context=Context(user_id=user_id))
    assert agent._personal_memory_scope_id(llm_context) == user_id


@pytest.mark.parametrize("mixed", [False, True])
async def test_explicit_memory_scope_does_not_permit_mixed_owner_deletion(mixed):
    agent = Agent.__new__(Agent)
    shared = conversation.SHARED_HOUSEHOLD_SCOPE_ID
    inventory = AsyncMock(
        return_value=[
            SimpleNamespace(user_id="alice"),
            SimpleNamespace(user_id=shared if mixed else "alice"),
        ]
    )
    agent._memory = SimpleNamespace(async_get_many=inventory)
    scopes = ["alice", shared]

    if mixed:
        with pytest.raises(ValueError, match="separate scope-specific calls"):
            await agent._async_memory_mutation_scope("personal", ["one", "two"], scopes)
    else:
        assert (
            await agent._async_memory_mutation_scope("personal", ["one", "two"], scopes)
            == "personal"
        )
    inventory.assert_awaited_once_with(
        [("alice", "one"), ("alice", "two"), (shared, "one"), (shared, "two")], scopes
    )
