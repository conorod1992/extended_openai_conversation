"""Runtime reconciliation adopts repaired managers and respects retirement."""

from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    agent_configuration,
    knowledge,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_ENABLED,
)
from tests.test_configuration_lifecycle_hardening import (
    RuntimeEntity,
    _disabled_runtime_config,
)


async def test_runtime_adopts_knowledge_loaded_elsewhere_during_retry_cooldown(
    hass, monkeypatch
):
    agent = RuntimeEntity(_disabled_runtime_config())
    agent.hass = hass
    monkeypatch.setattr(agent_configuration, "monotonic", lambda: 100.0)
    unavailable = AsyncMock(side_effect=OSError("temporary storage failure"))

    assert not await agent_configuration.async_ensure_knowledge_manager(
        agent, unavailable
    )
    assert not await agent_configuration.async_ensure_knowledge_manager(
        agent, unavailable
    )
    unavailable.assert_awaited_once()

    # Management initialization has recovered the real shared library.
    shared = await knowledge.async_get_knowledge(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    await shared.async_create("Manual", "", "Water the tomatoes")

    assert await agent_configuration.async_ensure_knowledge_manager(agent, unavailable)
    unavailable.assert_awaited_once()
    assert agent._knowledge is shared
    [source] = await agent._knowledge.async_list()
    assert source["title"] == "Manual"


async def test_archive_initializer_cannot_publish_reconciled_configuration_after_retirement():
    agent = RuntimeEntity({**_disabled_runtime_config(), CONF_ARCHIVE_ENABLED: True})
    registration = agent_configuration.AgentRegistration()
    agent._agent_registration = registration

    async def initialize(enabled):
        assert enabled
        registration.retire()

    agent._async_initialize_archive = AsyncMock(side_effect=initialize)
    with pytest.raises(agent_configuration.AgentRegistrationRetired):
        await agent_configuration.async_reconcile_runtime_configuration(
            agent, force=True
        )
    agent._async_initialize_archive.assert_awaited_once_with(True)
    assert agent._archive is None
