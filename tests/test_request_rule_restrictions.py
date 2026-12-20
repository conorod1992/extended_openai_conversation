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
            "memory_mode": "automatic",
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


async def test_explicit_native_action_authorizes_against_current_exposure(
    hass, monkeypatch
):
    from dataclasses import replace
    from unittest.mock import Mock

    from custom_components.extended_openai_conversation_responses import tool_exchange
    from custom_components.extended_openai_conversation_responses.action_timing import (
        model_timing_spec,
    )
    from custom_components.extended_openai_conversation_responses.function_call_budget import (
        FunctionCallBudget,
    )
    from tests.test_action_timing import _TARGETED_ACTION, _preset
    from tests.test_function_tool_error_recovery import (
        _call,
        _chat_log,
        _entity,
        _result,
        _retain_calls,
    )

    agent = _entity(hass)
    visible = [{"entity_id": "light.timing_test"}]
    agent._get_exposed_entities = Mock(return_value=visible)
    agent._execute_function_tool.side_effect = lambda _tool, call, *_: _result(
        agent, call
    )
    prepare = AsyncMock(return_value=SimpleNamespace(effects=None))
    monkeypatch.setattr(tool_exchange, "async_prepare_native_plan", prepare)
    tool = _preset()
    name = tool["spec"]["name"]
    calls = [_call("now", name, {**_TARGETED_ACTION, "timing": {"mode": "now"}})]
    log = _chat_log(hass)
    _retain_calls(log, calls)
    token = conv._ACTIVE_TURN.set(
        replace(conv._ACTIVE_TURN.get(), request_skips=frozenset({"exposed_states"}))
    )
    try:
        await tool_exchange.async_execute_tool_exchange(
            agent,
            log,
            calls,
            [tool],
            FunctionCallBudget(1),
            None,
            [],
            timing_specs={name: model_timing_spec(tool["spec"])},
            timing_zone="UTC",
        )
    finally:
        conv._ACTIVE_TURN.reset(token)
    assert prepare.await_args.args[4] == visible
    agent._get_exposed_entities.assert_called_once_with()


async def _load_group_in_conversation(hass, monkeypatch):
    """Complete one turn that makes lookup available through a Function Group."""
    from dataclasses import replace

    from custom_components.extended_openai_conversation_responses import entity
    from custom_components.extended_openai_conversation_responses.agent_config import (
        agent_config_defaults,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        FUNCTION_GROUP_LOADER_TOOL_NAME,
    )
    from custom_components.extended_openai_conversation_responses.function_groups import (
        FunctionGroupRuntime,
    )
    from custom_components.extended_openai_conversation_responses.function_tool_policy import (
        CONTINUE_CONVERSATION_TOOL_NAME,
    )
    from custom_components.extended_openai_conversation_responses.guest_mode import (
        GuestCapabilityPolicy,
    )
    from custom_components.extended_openai_conversation_responses.request import (
        ProviderRequestSnapshot,
    )
    from tests.test_function_groups import _group, _tool
    from tests.test_tool_exchange_protocol import (
        _chat_log,
        _entity,
        _function_call_stream,
    )

    snapshot = ProviderRequestSnapshot(
        api_mode="responses",
        api_kwargs={"model": "test"},
        provider_tools=(),
        tool_limit=32,
    )
    monkeypatch.setattr(
        entity, "build_provider_request_snapshot", lambda *_a, **_kw: snapshot
    )
    wire = _entity(
        hass,
        [
            _function_call_stream(
                [("load", FUNCTION_GROUP_LOADER_TOOL_NAME, {"groups": ["wanted"]})]
            ),
            _function_call_stream(
                [
                    (
                        "final",
                        CONTINUE_CONVERSATION_TOOL_NAME,
                        {"response": "Done", "continue_conversation": False},
                    )
                ]
            ),
        ],
    )
    options = agent_config_defaults()
    options.update(
        functions=[_tool("lookup")],
        function_groups=[_group("wanted", ["lookup"])],
        knowledge_enabled=True,
        memory_mode="automatic",
        current_datetime_enabled=False,
        prompt="Be helpful",
        exposed_entities_enabled=True,
        exposed_entities_template="AUTOMATIC STATES",
    )
    agent = conv.ExtendedOpenAIAgentEntity(
        wire.entry, SimpleNamespace(subentry_id="agent-1", title="Agent", data=options)
    )
    agent.hass = hass
    agent.entity_id = "conversation.test"
    agent._usage = None
    agent._knowledge = SimpleNamespace(source_count=1)
    agent._memory = SimpleNamespace(initialized=True)
    agent._current_memory_scope_id = lambda: "alice"
    monkeypatch.setattr(
        agent, "_effective_guest_policy", GuestCapabilityPolicy.unrestricted
    )
    session = FunctionGroupRuntime().begin("conversation", 30)
    token = conv._ACTIVE_TURN.set(
        replace(
            conv._ACTIVE_TURN.get(),
            function_group_session=session,
            request_skips=frozenset({"saved_memories", "knowledge", "exposed_states"}),
        )
    )
    try:
        log = _chat_log(hass)
        prompt = agent._build_system_prompt(
            [],
            SimpleNamespace(device_id=None),
            SimpleNamespace(satellite_id=None),
            include_skills=False,
        )
        assert "AUTOMATIC STATES" not in prompt
        await agent._async_handle_chat_log(
            log,
            [],
            [],
            conditional_continue=True,
            function_tools_factory=agent._get_function_tools,
            function_group_loader=agent._load_function_groups,
            function_group_catalogue=agent._preview_function_group_catalogue,
        )
    finally:
        conv._ACTIVE_TURN.reset(token)
    return agent, session, log, wire._client.responses.create


async def test_group_load_cannot_restore_skipped_sources_on_next_provider_round(
    hass, monkeypatch
):
    from dataclasses import replace

    agent, session, _, create = await _load_group_in_conversation(hass, monkeypatch)
    first, second = [
        {tool["name"] for tool in call.kwargs["tools"]}
        for call in create.await_args_list
    ]
    assert "lookup" not in first and "lookup" in second
    assert not (first | second) & {"knowledge_search", "memory_search"}
    token = conv._ACTIVE_TURN.set(
        replace(conv._ACTIVE_TURN.get(), function_group_session=session)
    )
    try:
        assert {"lookup", "knowledge_search", "memory_search"} <= {
            tool["spec"]["name"] for tool in agent._get_function_tools()
        }
    finally:
        conv._ACTIVE_TURN.reset(token)


async def test_skip_rejects_attempted_call_to_previously_available_function(
    hass, monkeypatch
):
    from dataclasses import replace

    from custom_components.extended_openai_conversation_responses.exceptions import (
        FunctionNotFound,
    )
    from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
        tool_result_data,
    )
    from homeassistant.components import conversation
    from tests.test_tool_exchange_protocol import (
        _function_call_stream,
        _retained_results,
    )

    agent, session, log, create = await _load_group_in_conversation(hass, monkeypatch)
    assert "lookup" in {tool["name"] for tool in create.await_args.kwargs["tools"]}
    log.async_add_user_content(conversation.UserContent(content="Quick question"))
    # Simulate a provider returning the old name despite its omission on this turn.
    create.side_effect = [_function_call_stream([("attempt", "lookup", {})])]
    agent._execute_function_tool = AsyncMock()
    token = conv._ACTIVE_TURN.set(
        replace(
            conv._ACTIVE_TURN.get(),
            function_group_session=session,
            request_skips=frozenset({"function_tools"}),
        )
    )
    try:
        assert agent._get_function_tools() == []
        with pytest.raises(FunctionNotFound):
            await agent._async_handle_chat_log(
                log, [], [], function_tools_factory=agent._get_function_tools
            )
        assert not create.await_args.kwargs.get("tools")
        agent._execute_function_tool.assert_not_awaited()
        result = _retained_results(log)[-1]
        assert result.tool_call_id == "attempt"
        assert tool_result_data(result)["result"]["status"] == "error"
    finally:
        conv._ACTIVE_TURN.reset(token)


async def test_skip_functions_only_relaxes_request_routes(hass):
    from custom_components.extended_openai_conversation_responses import (
        request_rule_match_preview as preview,
        request_rules as rr,
    )

    base = {
        "chat_model": "gpt-5.6",
        "api_mode": "chat_completions",
        "reasoning_effort": "none",
        "web_search": False,
        "max_function_calls_per_conversation": 5,
        "continue_conversation": "ha_default",
    }
    action = {"scope": "request", "continue_to_ai": True, "reasoning_effort": "high"}
    rule = validate_rule({**RULE, "action": action, "request_skips": ALL})
    # Effort-only rules inherit the current model, whereas explicit routes
    # must also pass the write-time check below.
    assert (
        rr.incompatible_inherited_model_rule(
            [rule], base, {**base, "chat_model": "gpt-4o"}, {}
        )
        is rule
    )
    action["model"] = "gpt-5.6"
    rule = validate_rule({**RULE, "action": action, "request_skips": ALL})
    rr.validate_rule_model_request(rule, base, {})
    for changes, options in [
        ({"request_skips": ["knowledge"]}, base),
        ({"action": {**action, "scope": "conversation"}}, base),
        ({}, {**base, "continue_conversation": "conditional"}),
        ({}, {**base, "web_search": True}),
    ]:
        other = validate_rule({**rule, **changes})
        with pytest.raises(rr.HomeAssistantError):
            rr.validate_rule_model_request(other, options, {})
    rules = SimpleNamespace(
        async_match=AsyncMock(
            return_value=RuleMatch(rule, "quick question", False, 100)
        )
    )
    result = await preview.async_request_rule_match_preview(
        hass, rules, "quick question", request_options=base
    )
    assert result["would_do"]["request_skips"] == ALL
    assert result["matched_rules"][0]["would_do"]["request_skips"] == ALL


@pytest.mark.parametrize("stop", [True, False])
async def test_local_preview_only_lists_skips_for_possible_handoff(hass, stop):
    from custom_components.extended_openai_conversation_responses import (
        request_rule_match_preview as preview,
    )

    action = {
        "actions": [{"stop": "done"} if stop else {"delay": 1}],
        "continue_to_ai": True,
    }
    rule = validate_rule(
        {**RULE, "action_type": "local_action", "action": action, "request_skips": ALL}
    )
    rules = SimpleNamespace(
        async_match=AsyncMock(
            return_value=RuleMatch(rule, "quick question", False, 100)
        )
    )
    result = await preview.async_request_rule_match_preview(
        hass, rules, "quick question"
    )
    assert result["would_do"].get("request_skips") == (None if stop else ALL)
