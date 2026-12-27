"""Real-HA acceptance for persisted legacy entry startup and migration."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_CONTEXT_TRUNCATE_STRATEGY,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_FUNCTION_TOOLS,
    CONF_MEMORY_AUTO_CREATE,
    CONF_MEMORY_ENABLED,
    CONF_MEMORY_MODE,
    CONF_PROMPT,
    CONF_REASONING_EFFORT,
    CONF_SKIP_AUTHENTICATION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    LEGACY_CONTEXT_TRUNCATE_STRATEGY,
    MEMORY_MODE_AUTOMATIC,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    RequestRules,
    _request_rule_store,
)
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context, HomeAssistant
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _install_wire,
    _responses_sse_text,
    _speech,
)

_LEGACY_PROMPT = "Legacy persisted startup marker."
_LEGACY_MODEL = "gpt-5.6"


def _legacy_entry() -> MockConfigEntry:
    """Return the storage shape used before conversation/AI-task subentries."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Persisted Legacy Assistant",
        data={
            CONF_API_KEY: "sk-persisted-migration-acceptance",
            CONF_SKIP_AUTHENTICATION: True,
        },
        options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: _LEGACY_MODEL,
            CONF_REASONING_EFFORT: "none",
            CONF_PROMPT: _LEGACY_PROMPT,
            # Exercise the compatibility conversion from the historical booleans to
            # the modern canonical memory mode rather than seeding the new field.
            CONF_MEMORY_ENABLED: True,
            CONF_MEMORY_AUTO_CREATE: True,
        },
        version=1,
    )


def _conversation_subentry(entry: MockConfigEntry) -> Any:
    return next(
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == "conversation"
    )


async def _say(hass: HomeAssistant, agent: Any, text: str):
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=None,
        context=Context(),
        language="en",
        agent_id=agent.entry.entry_id,
    )


def _assert_migrated_entry(entry: MockConfigEntry, subentry_id: str | None = None) -> str:
    """Require the persisted legacy shape to be fully modernized."""
    assert entry.version == CONFIG_ENTRY_VERSION
    assert dict(entry.options) == {}
    assert {item.subentry_type for item in entry.subentries.values()} == {
        "conversation",
        "ai_task_data",
    }

    subentry = _conversation_subentry(entry)
    if subentry_id is not None:
        assert subentry.subentry_id == subentry_id
    data = dict(subentry.data)
    assert data[CONF_API_MODE] == API_MODE_CHAT_COMPLETIONS
    assert data[CONF_CHAT_MODEL] == _LEGACY_MODEL
    assert data[CONF_PROMPT] == _LEGACY_PROMPT
    assert data[CONF_MEMORY_MODE] == MEMORY_MODE_AUTOMATIC
    assert data[CONF_MEMORY_ENABLED] is True
    assert data[CONF_MEMORY_AUTO_CREATE] is True
    # These two defaults are deliberately compatibility values for migrated users,
    # not the defaults applied to a newly-created modern agent.
    assert data[CONF_CONTEXT_TRUNCATE_STRATEGY] == LEGACY_CONTEXT_TRUNCATE_STRATEGY
    assert data[CONF_EXPOSED_ENTITIES_ENABLED] is False
    return subentry.subentry_id


async def test_persisted_v1_entry_migrates_before_agent_start_and_survives_reload(
    hass: HomeAssistant,
    monkeypatch: Any,
) -> None:
    """Cold startup must migrate persisted data before exposing a usable agent."""
    entry = _legacy_entry()
    entry.add_to_hass(hass)

    # Enter only through HA's config-entry lifecycle. Integration async_setup performs
    # the migration before platform forwarding; the test does not call migration code.
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    subentry_id = _assert_migrated_entry(entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert isinstance(agent, ExtendedOpenAIAgentEntity)

    # Join persistence/migration to the real runtime boundary: the values moved out of
    # legacy entry.options must be the values serialized by the real OpenAI SDK.
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Migrated startup works.")])
    result = await _say(hass, agent, "Check the migrated assistant")
    assert _speech(result) == "Migrated startup works."
    assert [request["path"] for request in wire.requests] == ["/v1/chat/completions"]
    first_body = wire.requests[0]["body"]
    assert first_body["model"] == _LEGACY_MODEL
    system_text = "\n".join(
        item.get("content", "")
        for item in first_body["messages"]
        if item.get("role") == "system"
    )
    assert _LEGACY_PROMPT in system_text

    # Cross a genuine unload/setup boundary. The migrated subentry itself—not an
    # in-process compatibility view—must now be durable and load identically.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    _assert_migrated_entry(entry, subentry_id)
    reloaded_agent = conversation.async_get_agent(hass, entry.entry_id)
    assert isinstance(reloaded_agent, ExtendedOpenAIAgentEntity)
    assert reloaded_agent is not agent

    reloaded_wire = _install_wire(
        monkeypatch,
        reloaded_agent,
        [_chat_sse_text("Persisted migration works after reload.")],
    )
    reloaded = await _say(hass, reloaded_agent, "Check the persisted migrated assistant")
    assert _speech(reloaded) == "Persisted migration works after reload."
    assert reloaded_wire.requests[0]["body"]["model"] == _LEGACY_MODEL
    assert _LEGACY_PROMPT in "\n".join(
        item.get("content", "")
        for item in reloaded_wire.requests[0]["body"]["messages"]
        if item.get("role") == "system"
    )


@pytest.mark.parametrize("effort", ["minimal", "low"])
async def test_inherited_model_startup_migration_preserves_saved_rule(
    hass, monkeypatch, caplog, effort
):
    from custom_components.extended_openai_conversation_responses.agent_test import (
        async_test_agent,
    )
    from custom_components.extended_openai_conversation_responses.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    entry = _make_entry(
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_RESPONSES,
            CONF_FUNCTION_TOOLS: [],
        },
    )
    subentry = _conversation_subentry(entry)
    rules = RequestRules(
        _request_rule_store(hass, entry.entry_id, subentry.subentry_id)
    )
    await rules.async_initialize()
    created = await rules.async_create(
        {
            "name": "Careful answer",
            "phrases": ["Use my saved reasoning setting"],
            "match_type": "equals",
            "action_type": "model_routing",
            "action": {
                "reasoning_effort": effort,
                "scope": "request",
                "continue_to_ai": True,
            },
        }
    )
    saved = rules.snapshot()["rules"]
    # Diagnose the committed rules before startup pins a compatible replacement.
    # An unreadable generation is not evidence that the rule blocks migration.
    from custom_components.extended_openai_conversation_responses.agent_maintenance import (
        get_agent_maintenance_gate,
    )
    from custom_components.extended_openai_conversation_responses.model_lifecycle import (
        async_inherited_openai_model_notice,
    )

    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    gate.recovery_required = True
    try:
        assert await async_inherited_openai_model_notice(hass, entry, subentry) is None
    finally:
        gate.recovery_required = False
    notice = await async_inherited_openai_model_notice(hass, entry, subentry)
    if effort == "minimal":
        assert "Request Rule" in notice
    else:
        assert notice is None
    assert CONF_CHAT_MODEL not in subentry.data
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    model = "gpt-5-mini" if effort == "minimal" else "gpt-6.1-terra"
    if effort == "minimal":
        assert CONF_CHAT_MODEL not in _conversation_subentry(entry).data
        assert "Careful answer" in caplog.text
    else:
        assert _conversation_subentry(entry).data[CONF_CHAT_MODEL] == model
    assert agent._request_rules.snapshot()["rules"] == saved
    wire = _install_wire(
        monkeypatch, agent, [_responses_sse_text("Matched saved rule.")]
    )
    assert (
        _speech(await _say(hass, agent, "Use my saved reasoning setting"))
        == "Matched saved rule."
    )
    (request,) = wire.requests
    assert request["body"]["model"] == model
    assert request["body"]["reasoning"]["effort"] == effort

    _install_wire(monkeypatch, agent, [_responses_sse_text("Diagnostic reply.")])
    subentry = _conversation_subentry(entry)
    test = await async_test_agent(hass, entry, subentry)
    checks = [check for check in test.checks if check.name == "Inherited model"]
    exported = await async_get_config_entry_diagnostics(hass, entry)
    notices = exported.get("model_selection_notices", [])
    if effort == "minimal":
        (check,) = checks
        assert check.status == "Warning"
        assert "Request Rule" in check.message
        assert notices == [
            {
                "subentry_id": subentry.subentry_id,
                "subentry_type": subentry.subentry_type,
                "message": check.message,
            }
        ]
        assert created["id"] not in str(exported)
        assert "Careful answer" not in str(exported)
        assert "Use my saved reasoning setting" not in str(exported)
    else:
        assert checks == notices == []


async def test_cold_template_validation_does_not_change_live_ownership(hass, monkeypatch):
    """Cold diagnostics, repairs and migration must agree on valid templates."""
    import asyncio
    import threading

    from custom_components.extended_openai_conversation_responses import (
        agent_config,
        function_configuration_repair as repair,
        management_function_repair as health,
    )
    from custom_components.extended_openai_conversation_responses.model_lifecycle import (
        async_inherited_openai_model_notice,
    )

    tool = {
        "spec": {
            "name": "read_temperature",
            "description": "Get a sample reading",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "value_template": "{{ 10 + 3 }}"},
    }
    options = {
        CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
        CONF_REASONING_EFFORT: "medium",
        CONF_FUNCTION_TOOLS: [tool],
    }
    # An unowned validator may be unable to hydrate templates. Its result
    # must never be treated as this instance's live status.
    await asyncio.to_thread(repair.isolated_function_tools, options)
    await asyncio.to_thread(health.management_function_tool_health, options)
    assert health.peek_function_tool_health(options) is None
    assert repair.isolated_function_tools(options) == ([tool], [], None)
    assert health.management_function_tool_health(options)["usable_count"] == 1

    entry = _make_entry(include_ai_task=False, conversation_options=options)
    subentry = _conversation_subentry(entry)
    main_thread = threading.get_ident()
    observed = []
    validate = agent_config._validate_configured_tools

    def track(raw):
        tools = validate(raw)
        for item in tools:
            if item["spec"]["name"] == "read_temperature":
                template = item["function"]["value_template"]
                observed.append((threading.get_ident(), template.hass))
        return tools

    monkeypatch.setattr(agent_config, "_validate_configured_tools", track)
    assert await async_inherited_openai_model_notice(hass, entry, subentry) is None
    assert observed and all(t != main_thread and owner is hass for t, owner in observed)
    assert CONF_CHAT_MODEL not in subentry.data
    observed.clear()
    await _setup_entry(hass, entry)
    assert any(t != main_thread for t, _ in observed)
    assert all(owner is hass for _, owner in observed)
    assert _conversation_subentry(entry).data[CONF_CHAT_MODEL] == "gpt-5.2"
    runtime = agent_config.configured_function_tools_from_data(options)
    assert runtime[0]["function"]["value_template"].hass is hass
