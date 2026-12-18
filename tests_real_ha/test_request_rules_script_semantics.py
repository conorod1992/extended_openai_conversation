"""Request Rules executed by Home Assistant's real script engine."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.extended_openai_conversation_responses import services
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
    DOMAIN,
    SERVICE_CALL_FUNCTION,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    _ACTIVE_RULE_ACTION,
)
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_cross_feature_acceptance import (
    _agent,
    _provider,
    _rule,
    _say,
    _speech,
)


def _local(
    actions,
    *,
    phrase="run rule",
    match_type="equals",
    success="Done",
    failure="Failed safely",
):
    return _rule(
        "local_action",
        {
            "actions": actions,
            "success_response": success,
            "failure_response": failure,
        },
        match_type=match_type,
        phrase=phrase,
    )


def _record_action(message):
    return {"action": "rule_probe.record", "data": {"message": message}}


@pytest.mark.parametrize("continue_on_error", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "already_denied",
        "read_only",
        "removed_user",
        "deactivated",
        "target_replaced",
        "guest",
        "unsigned_guest",
        "unchanged",
        "unsigned",
        "service_error",
    ],
)
async def test_script_rule_rechecks_the_invoker_at_service_submission(
    hass, monkeypatch, change, continue_on_error
):
    """Only ordinary service failures can be recovered by continue_on_error."""
    from custom_components.extended_openai_conversation_responses import (
        ha_service_compat,
    )
    from custom_components.extended_openai_conversation_responses.guest_mode import (
        GUEST_MODE_UNAVAILABLE,
    )
    from custom_components.extended_openai_conversation_responses.ha_schema import (
        schema_for_ha,
    )
    from tests_real_ha.test_delayed_tool_due_reauthorization import (
        _ENTITY_ID,
        _restricted_user,
        _set_control_permission,
    )
    from tests_real_ha.test_user_permission_acceptance import _say_as_user

    user = _restricted_user()
    user.add_to_hass(hass)
    agent = await _agent(hass, guest_excluded_entities=[_ENTITY_ID])
    sent = _provider(monkeypatch, agent, [])
    validations, calls = [], []

    def schema(data):
        validations.append(dict(data))
        if change == "read_only":
            _set_control_permission(user, allowed=False)
        return data

    async def turn_off(call):
        calls.append(call.context.user_id)
        if change == "service_error":
            raise HomeAssistantError("Recoverable service failure")

    hass.states.async_set(_ENTITY_ID, "on")
    hass.services.async_register(
        "light", "turn_off", turn_off, schema=schema_for_ha(schema)
    )
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": "light.turn_off",
                    "target": {"entity_id": [_ENTITY_ID]},
                    "continue_on_error": continue_on_error,
                },
                {"set_conversation_response": "Reached the next step"},
            ]
        )
    )
    if change == "already_denied":
        _set_control_permission(user, allowed=False)

    if change in {
        "guest",
        "unsigned_guest",
        "removed_user",
        "deactivated",
        "target_replaced",
    }:
        prepare = ha_service_compat._entity_target_identity

        async def change_during_preparation(*args, **kwargs):
            result = await prepare(*args, **kwargs)
            if args[3:5] == ("light", "turn_off"):
                if change in {"guest", "unsigned_guest"}:
                    await agent._guest_mode.async_update_trusted(indefinite=True)
                elif change == "removed_user":
                    await hass.auth.async_remove_user(user)
                elif change == "deactivated":
                    await hass.auth.async_update_user(user, is_active=False)
                else:
                    hass.states.async_remove(_ENTITY_ID)
                    hass.states.async_set(_ENTITY_ID, "on")
            return result

        monkeypatch.setattr(
            ha_service_compat, "_entity_target_identity", change_during_preparation
        )
    unsigned = change in {"unsigned", "unsigned_guest"}
    result = (
        await _say(hass, agent, "run rule")
        if unsigned
        else await _say_as_user(hass, agent, user, "run rule")
    )
    assert sent == []
    assert validations == (
        [] if change == "already_denied" else [{"entity_id": [_ENTITY_ID]}]
    )
    submitted = change in {"unchanged", "unsigned", "service_error"}
    assert calls == ([None if unsigned else user.id] if submitted else [])
    if submitted and (change != "service_error" or continue_on_error):
        assert _speech(result) == "Reached the next step"
    elif change in {"guest", "unsigned_guest"}:
        assert _speech(result, successful=False) == GUEST_MODE_UNAVAILABLE
    else:
        assert _speech(result, successful=False) == "Failed safely"


async def test_captured_selector_text_cannot_redirect_a_native_condition(hass, monkeypatch):
    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, [])
    received = []
    hass.services.async_register("rule_probe", "record", lambda call: received.append(call.data["message"]))
    hass.states.async_set("light.kitchen", "on")
    await agent._request_rules.async_create(_local(
        [
            {"condition": "state", "entity_id": "light.{room}", "state": "on"},
            _record_action("{{ request.slots.other | upper }}: {room}"),
        ],
        phrase="check {room} using {other}", match_type="sentence_pattern",
    ))
    result = await _say(hass, agent, "check {{ other }} using kitchen")
    assert _speech(result, successful=False) == "Failed safely"
    assert received == []
    assert _speech(await _say(hass, agent, "check kitchen using kitchen")) == "Done"
    assert received == ["KITCHEN: kitchen"]
    assert sent == []


async def test_exhausted_matching_stops_before_lower_rule_and_provider(hass, monkeypatch):
    import inspect

    agent = await _agent(hass)
    rr = inspect.getmodule(type(agent._request_rules))
    assert rr is not None
    sent = _provider(monkeypatch, agent, ["Ordinary provider reply"])
    effects = []
    hass.services.async_register("rule_probe", "record", lambda call: effects.append(call.data["message"]))
    await agent._request_rules.async_create(_local(
        [_record_action("first")], phrase="do {task} now", match_type="sentence_pattern",
    ))
    await agent._request_rules.async_create({
        **_local([_record_action("second")], phrase="do this now but later"),
        "order": 1,
    })
    budget_type = rr.MatchBudget
    monkeypatch.setattr(rr, "MatchBudget", lambda: budget_type(maximum=0))
    result = await _say(hass, agent, "do this now but later")
    assert "safe work limit" in result.response.speech.get("plain", {}).get("speech", "")
    assert result.response.error_code is not None
    assert not effects and not sent
    assert _speech(await _say(hass, agent, "a" * 2049)) == "Ordinary provider reply"
    assert not effects and len(sent) == 1


async def test_custom_ai_only_uses_retained_model_and_preserves_original_archive(hass, hass_admin_user, monkeypatch):
    from custom_components.extended_openai_conversation_responses.request_context import _ACTIVE_INVOCATION

    agent = await _agent(hass, archive_enabled=True)
    retained = await agent._request_rules.async_create(_rule(
        "model_routing", {"model": "gpt-4o", "scope": "conversation", "continue_to_ai": False},
        phrase="switch model",
    ))
    await agent._request_rules.async_create({
        **_rule("model_routing", {"continue_to_ai": True}, phrase="morning briefing"),
        "order": 1, "ai_input_mode": "custom", "ai_input_custom": "Summarise the household.",
    })
    await agent._request_rules.async_create({
        **_local([{"stop": "unreachable"}], phrase="Summarise the household.", success="Wrong rule"),
        "order": 2,
    })
    sent = _provider(monkeypatch, agent, ["Briefing answer", "Follow-up answer"])
    create = agent._client.chat.completions.create
    sources = []

    async def observe_create(**kwargs):
        state = _ACTIVE_INVOCATION.get()
        sources.append((state.routing_rule, state.retained_routing_rules))
        return await create(**kwargs)

    monkeypatch.setattr(agent._client.chat.completions, "create", observe_create)
    retrieve = AsyncMock(wraps=agent._async_retrieve_memories)
    monkeypatch.setattr(agent, "_async_retrieve_memories", retrieve)

    async def say(text, conversation_id=None):
        return await conversation.async_converse(
            hass=hass, text=text, conversation_id=conversation_id,
            context=Context(user_id=hass_admin_user.id), language="en",
            agent_id=agent.entry.entry_id,
        )

    first = await say("switch model")
    assert _speech(first) == "Updated"
    result = await say("morning briefing", first.conversation_id)
    assert _speech(result) == "Briefing answer"
    assert sent[0]["model"] == "gpt-4o"
    assert sent[0]["messages"][-1]["content"] == "Summarise the household."
    assert retrieve.await_args.args[1] == "Summarise the household."
    assert sources == [(None, (retained["id"],))]
    assert _speech(await say("what next", result.conversation_id)) == "Follow-up answer"
    assert any(item.get("content") == "Summarise the household." for item in sent[1]["messages"])
    saved = await agent._archive.async_backup_data()
    assert [turn["user_text"] for turn in saved["turns"]] == ["switch model", "morning briefing", "what next"]


async def test_rule_script_cannot_wait_for_its_own_embedding_rebuild(hass, monkeypatch):
    from contextlib import asynccontextmanager
    from custom_components.extended_openai_conversation_responses.agent_maintenance import (
        get_agent_maintenance_gate,
    )

    agent = await _agent(hass, title="Embeddings rule")
    service_data = {"config_entry": agent.entry.entry_id, "agent_id": agent.subentry.subentry_id}
    await agent._request_rules.async_create(_local(
        [{"action": f"{DOMAIN}.rebuild_memory_embeddings", "data": service_data}],
        phrase="rebuild embeddings",
    ))
    await agent._request_rules.async_create(_local(
        [{"variables": {"ok": True}}], phrase="another command", success="Still responsive",
    ))
    _provider(monkeypatch, agent, [])
    gate = get_agent_maintenance_gate(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    exclusive = gate.exclusive
    failures = []

    @asynccontextmanager
    async def observed_exclusive():
        try:
            async with exclusive():
                yield
        except HomeAssistantError as err:
            failures.append(str(err))
            raise

    monkeypatch.setattr(gate, "exclusive", observed_exclusive)
    result = await asyncio.wait_for(_say(hass, agent, "rebuild embeddings"), timeout=3)
    assert _speech(result, successful=False) == "Failed safely"
    assert len(failures) == 1
    assert "Run it outside the active conversation or Request Rule" in failures[0]
    assert _speech(await asyncio.wait_for(_say(hass, agent, "another command"), timeout=3)) == "Still responsive"
    await asyncio.wait_for(
        hass.services.async_call(DOMAIN, "rebuild_memory_embeddings", service_data, blocking=True),
        timeout=3,
    )


async def _safe_match_preview(hass, agent):
    from custom_components.extended_openai_conversation_responses.management_ui import (
        async_management_command,
    )
    from homeassistant.helpers.script import Script
    from homeassistant.helpers.template import Template

    # The public preview may match text/evaluate Only when conditions. It must
    # never enter the Script engine or dispatch even one action service.
    with (
        # These rules have no Only when conditions; every authored template is
        # an action template, including enabled, branch and response templates.
        patch.object(Template, "async_render", side_effect=AssertionError("preview rendered action template")) as render,
        patch.object(
            Script,
            "async_run",
            AsyncMock(side_effect=AssertionError("preview ran Script")),
        ) as run,
        patch.object(
            type(hass.services),
            "async_call",
            AsyncMock(side_effect=AssertionError("preview dispatched action")),
        ) as call,
    ):
        result = await async_management_command(
            hass,
            None,
            True,
            {
                "section": "request_rules",
                "action": "test_match",
                "text": "run rule",
                "entry_id": agent.entry.entry_id,
                "subentry_id": agent.subentry.subentry_id,
            },
        )
        run.assert_not_called()
        call.assert_not_called()
        render.assert_not_called()
    return result


@pytest.mark.parametrize(
    "actions,certainty,reply,markers",
    [
        pytest.param(
            [{"stop": "finished"}], "terminal", "First complete", [], id="stop"
        ),
        pytest.param(
            [{"stop": "{{ 1 / 0 }}"}],
            "terminal",
            "First complete",
            [],
            id="literal-stop-message",
        ),
        pytest.param(
            [{"stop": "failed", "error": True}],
            "terminal",
            "Failed safely",
            [],
            id="error-stop",
        ),
        pytest.param(
            [{"set_conversation_response": "Script answer"}],
            "terminal",
            "Script answer",
            [],
            id="response",
        ),
        pytest.param(
            [{"stop": "disabled", "enabled": False}],
            "continue",
            "Provider answer",
            [],
            id="disabled-stop",
        ),
        pytest.param(
            [{"stop": "maybe", "enabled": "{{ false }}"}],
            "conditional",
            "Provider answer",
            [],
            id="template-disabled-stop",
        ),
        pytest.param(
            [{"stop": "maybe", "enabled": "{{ true }}"}],
            "conditional",
            "First complete",
            [],
            id="template-enabled-stop",
        ),
        pytest.param(
            [{"if": "{{ false }}", "then": [{"stop": "nested"}]}],
            "conditional",
            "Provider answer",
            [],
            id="unreachable-nested-stop",
        ),
        pytest.param(
            [{"if": "{{ true }}", "then": [{"stop": "nested"}]}],
            "conditional",
            "First complete",
            [],
            id="reached-nested-stop",
        ),
        pytest.param(
            [{"parallel": [{"stop": "branch only"}]}],
            "conditional",
            "First complete",
            [],
            id="parallel-stop-scope",
        ),
        pytest.param(
            [{"set_conversation_response": "old"}, {"set_conversation_response": None}],
            "continue",
            "Provider answer",
            [],
            id="cleared-response",
        ),
        pytest.param(
            [
                {"set_conversation_response": "old"},
                {"set_conversation_response": "new"},
            ],
            "terminal",
            "new",
            [],
            id="overwritten-response",
        ),
        pytest.param(
            [
                {"set_conversation_response": "kept"},
                {"set_conversation_response": None, "enabled": False},
            ],
            "terminal",
            "kept",
            [],
            id="disabled-clear",
        ),
        pytest.param(
            [
                {"set_conversation_response": "kept"},
                {"set_conversation_response": None, "enabled": "{{ false }}"},
            ],
            "conditional",
            "kept",
            [],
            id="conditional-clear",
        ),
        pytest.param(
            [{"set_conversation_response": "{{ 'Rendered answer' }}"}],
            "conditional",
            "Rendered answer",
            [],
            id="templated-response",
        ),
        pytest.param(
            [_record_action("ordinary")],
            "conditional",
            "Provider answer",
            ["ordinary"],
            id="ordinary-continuation",
        ),
        pytest.param(
            [_record_action("before"), {"set_conversation_response": "Final answer"}],
            "terminal",
            "Final answer",
            ["before"],
            id="final-response-after-service",
        ),
        pytest.param(
            [{"set_conversation_response": "Final answer"}, _record_action("after")],
            "conditional",
            "Final answer",
            ["after"],
            id="opaque-action-after-response",
        ),
    ],
)
async def test_safe_preview_matches_native_termination_without_executing_actions(
    hass, monkeypatch, actions, certainty, reply, markers
):
    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, ["Provider answer"])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    first = _local(actions, success="First complete")
    first["name"] = "First"
    first["action"]["continue_to_ai"] = True
    await agent._request_rules.async_create(first)
    await agent._request_rules.async_create(
        {
            **_rule(
                "model_routing",
                {"model": "gpt-5.6", "scope": "request", "continue_to_ai": True},
                phrase="run rule",
            ),
            "name": "Second",
            "order": 1,
        }
    )
    snapshot = agent._request_rules.snapshot()
    revision = agent._request_rules.revision()
    preview = await _safe_match_preview(hass, agent)
    assert agent._request_rules.snapshot() == snapshot
    assert agent._request_rules.revision() == revision
    assert sent == [] and calls == []
    assert preview["rule"]["name"] == "First"
    assert len(preview["matched_rules"]) == 1
    selected = preview["matched_rules"][0]
    if certainty == "terminal":
        assert selected["status"] == "stopped" and selected["ai_input"] is None
        assert preview["would_do"]["consumed"] is True
        assert preview["would_do"]["provider_input"] == "none"
        assert preview["would_do"]["terminal"] is True
    else:
        assert selected["ai_input"]["provider_input"] == "run rule"
        if certainty == "conditional":
            assert preview["conditional"] is True
            assert selected["status"] == "conditional"
            assert preview["would_do"]["consumed"] is None
            assert preview["would_do"]["provider_input"] == "conditional"
            assert selected["ai_input"]["conditional"] is True
        else:
            assert selected["status"] == "would_send_to_ai"
            assert "conditional" not in preview

    # Real Assist execution uses HA Script, not a preview helper or fake executor.
    result = await _say(hass, agent, "run rule")
    assert _speech(result, successful=reply != "Failed safely") == reply
    assert calls == markers
    assert len(sent) == (1 if reply == "Provider answer" else 0)
    if sent:
        assert sent[0]["model"] == agent.subentry.data["chat_model"]


@pytest.mark.parametrize(
    "actions,expected",
    [
        ([{"stop": "finished"}], "Done"),
        ([{"set_conversation_response": "Script answer"}], "Script answer"),
        ([{"set_conversation_response": ""}], ""),
    ],
)
@pytest.mark.parametrize("continue_to_ai", [False, True])
async def test_single_rule_preview_and_native_script_suppress_terminal_ai_input(
    hass, monkeypatch, actions, expected, continue_to_ai
):
    from custom_components.extended_openai_conversation_responses.request_rules import (
        RequestRuleRuntime,
        async_evaluate_rule,
    )

    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, [])
    rule = _local(actions)
    rule["action"]["continue_to_ai"] = continue_to_ai
    await agent._request_rules.async_create(rule)
    preview = await _safe_match_preview(hass, agent)
    assert preview["would_do"]["terminal"] is True
    assert preview["would_do"]["consumed"] is True
    assert preview["would_do"]["provider_input"] == "none"
    assert preview["matched_rules"][0]["status"] == "stopped"
    assert preview["matched_rules"][0]["ai_input"] is None
    outcome = await async_evaluate_rule(
        hass,
        agent._request_rules,
        RequestRuleRuntime(),
        "run rule",
        "preview-terminal",
    )
    assert outcome.consume and outcome.successful and outcome.terminal
    assert outcome.response == expected
    assert outcome.provider_input is None
    assert sent == []


@pytest.mark.parametrize("stop_enabled", [False, True])
@pytest.mark.parametrize("legacy_continue_matching", [False, True])
async def test_conditional_local_handoff_keeps_capture_and_excludes_later_rules(
    hass, monkeypatch, stop_enabled, legacy_continue_matching
):
    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, ["Provider answer"])
    rule = _local(
        [{"stop": "maybe", "enabled": "{{ true }}" if stop_enabled else "{{ false }}"}],
        phrase="run {question}", match_type="sentence_pattern", success="First complete",
    )
    rule.update(
        name="First",
        ai_input_mode="capture", ai_input_capture="question",
    )
    rule["action"]["continue_to_ai"] = True
    if legacy_continue_matching:
        rule["continue_matching"] = True
    saved = await agent._request_rules.async_create(rule)
    assert "continue_matching" not in saved
    await agent._request_rules.async_create({
        **_local([_record_action("unreachable")]), "name": "Second", "order": 1,
    })
    preview = await _safe_match_preview(hass, agent)
    assert preview["rule"]["name"] == "First" and preview["conditional"] is True
    assert len(preview["matched_rules"]) == 1
    item = preview["matched_rules"][0]
    assert item["status"] == "conditional"
    assert item["ai_input"] == {
        "mode": "capture", "capture": "question", "provider_input": "rule", "conditional": True,
    }
    assert preview["would_do"]["consumed"] is None
    assert preview["would_do"]["provider_input"] == "conditional"
    assert sent == []
    result = await _say(hass, agent, "run rule")
    assert _speech(result) == ("First complete" if stop_enabled else "Provider answer")
    assert len(sent) == (0 if stop_enabled else 1)
    if sent:
        assert sent[0]["messages"][-1]["content"] == "rule"
        assert sent[0]["model"] == agent.subentry.data["chat_model"]


@pytest.mark.parametrize("match_type", ["equals", "starts_with", "ends_with", "contains"])
@pytest.mark.parametrize("negative_first", [False, True])
async def test_signed_request_rule_dispatches_the_correct_ha_argument(
    hass, monkeypatch, match_type, negative_first
):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    captured = []

    async def set_offset(call):
        captured.append(call.data["offset"])

    hass.services.async_register("rule_probe", "set_offset", set_offset)
    cases = [("5.25", 5.25), ("-5.25", -5.25)]
    if negative_first:
        cases.reverse()
    for order, (phrase_value, offset) in enumerate(cases):
        await agent._request_rules.async_create(
            {
                **_local(
                    [{"action": "rule_probe.set_offset", "data": {"offset": offset}}],
                    phrase=f"set offset to {phrase_value}",
                    match_type=match_type,
                ),
                "order": order,
            }
        )

    prefix = "please " if match_type in {"ends_with", "contains"} else ""
    suffix = " now" if match_type in {"starts_with", "contains"} else ""
    for command_value in ("5.25", "-5.25", "\u22125.25"):
        result = await _say(hass, agent, f"{prefix}set offset to {command_value}{suffix}")
        assert _speech(result) == "Done"
    assert captured == [5.25, -5.25, -5.25]


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("text", ["123456", "false", '{"level":62}'])
async def test_configured_text_result_stays_text_through_rule_action_and_speech(
    hass, monkeypatch, legacy, text
):
    hass.config.legacy_templates = legacy
    tool = {
        "spec": {"name": "text_result", "description": "Text result", "parameters": {"type": "object", "properties": {}}},
        "function": {"type": "template", "value_template": text, "parse_result": False},
    }
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    _provider(monkeypatch, agent, [])
    captured = []

    async def record(call):
        captured.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    await agent._request_rules.async_create(_local([
        {
            "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
            "data": {"function": "text_result", "arguments": {}},
            "response_variable": "reply",
        },
        _record_action("{{ reply.result is string }}"),
        {"set_conversation_response": "Value {{ reply.result }}"},
    ]))
    assert _speech(await _say(hass, agent, "run rule")) == f"Value {text}"
    assert captured == ["True" if legacy else True]


async def test_variables_delay_and_action_keep_one_ha_script_context(hass, monkeypatch):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append((call.data["message"], call.context.user_id))

    hass.services.async_register("rule_probe", "record", record)
    owner = await hass.auth.async_create_user("Request Rule Owner")
    await agent._request_rules.async_create(
        _local(
            [
                {"variables": {"marker": "from variables"}},
                {"delay": {"milliseconds": 10}},
                _record_action("{{ marker }}"),
            ]
        )
    )
    result = await conversation.async_converse(
        hass=hass,
        text="run rule",
        conversation_id=None,
        context=Context(user_id=owner.id),
        language="en",
        agent_id=agent.entry.entry_id,
    )
    assert _speech(result) == "Done"
    assert calls == [("from variables", owner.id)]
    await hass.async_block_till_done()


async def test_removed_service_stops_later_request_rule_action(hass, monkeypatch):
    """HA Script resolves each service at execution, after prior steps complete."""
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    first_actions = []
    later_actions = []

    async def remove_later_service(call):
        first_actions.append(call.data["step"])
        hass.services.async_remove("rule_probe", "later")

    async def later_service(call):
        later_actions.append(call.data["step"])

    hass.services.async_register("rule_probe", "remove_later", remove_later_service)
    hass.services.async_register("rule_probe", "later", later_service)
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": "rule_probe.remove_later",
                    "data": {"step": "first"},
                },
                {"action": "rule_probe.later", "data": {"step": "second"}},
            ],
            failure="The second action stopped safely.",
        )
    )

    result = await _say(hass, agent, "run rule")

    assert _speech(result, successful=False) == "The second action stopped safely."
    assert first_actions == ["first"]
    assert later_actions == []


async def test_wait_template_blocks_then_resumes_once_with_variables(hass, monkeypatch):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    entered = asyncio.Event()
    calls = []

    async def enter(_call):
        entered.set()

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "enter", enter)
    hass.services.async_register("rule_probe", "record", record)
    hass.states.async_set("sensor.rule_gate", "closed")
    await agent._request_rules.async_create(
        _local(
            [
                {"variables": {"marker": "kept"}},
                {"action": "rule_probe.enter"},
                {
                    "wait_template": "{{ is_state('sensor.rule_gate', 'open') }}",
                    "timeout": "00:00:05",
                    "continue_on_timeout": False,
                },
                _record_action("{{ marker }}"),
            ]
        )
    )
    running = asyncio.create_task(_say(hass, agent, "run rule"))
    await asyncio.wait_for(entered.wait(), 2)
    assert not running.done()
    assert calls == []
    hass.states.async_set("sensor.rule_gate", "open")
    assert _speech(await asyncio.wait_for(running, 2)) == "Done"
    assert calls == ["kept"]


async def test_concurrent_rules_keep_ha_variables_request_local(hass, monkeypatch):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    await agent._request_rules.async_create(
        _local(
            [
                {"variables": {"label": "{{ marker }}"}},
                {"delay": {"milliseconds": 10}},
                _record_action("{{ label }}"),
            ],
            phrase="run {marker}",
            match_type="sentence_pattern",
        )
    )
    results = await asyncio.wait_for(
        asyncio.gather(
            _say(hass, agent, "run alpha"),
            _say(hass, agent, "run beta"),
        ),
        3,
    )
    assert [_speech(result) for result in results] == ["Done", "Done"]
    assert sorted(calls) == ["alpha", "beta"]


async def test_function_capture_preserves_ha_variables_and_survives_reload(
    hass, monkeypatch
):
    tool = {
        "spec": {
            "name": "rule_battery",
            "description": "Return a deterministic battery reading.",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "parse_result": True, "value_template": '{"level": 62}'},
    }
    hass.config.legacy_templates = False
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    _provider(monkeypatch, agent, [])
    function_calls = AsyncMock(wraps=services.async_call_active_function)
    monkeypatch.setattr(services, "async_call_active_function", function_calls)
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    await agent._request_rules.async_create(
        _local(
            [
                {"variables": {"marker": "kitchen"}},
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {
                        "function": "rule_battery",
                        "arguments": {},
                    },
                    "response_variable": "battery_data",
                },
                {
                    "if": [
                        {
                            "condition": "template",
                            "value_template": "{{ battery_data.result.level < 70 }}",
                        }
                    ],
                    "then": [
                        _record_action("{{ marker }}:{{ battery_data.result.level }}"),
                        {"set_conversation_response": "Battery {{ battery_data.result.level }}"},
                    ],
                },
            ],
        )
    )
    assert _speech(await _say(hass, agent, "run rule")) == "Battery 62"
    assert calls == ["kitchen:62"]
    assert function_calls.await_count == 1
    assert _ACTIVE_RULE_ACTION.get().function_executor is None

    entry_id = agent.entry.entry_id
    assert await hass.config_entries.async_reload(entry_id)
    agent = conversation.async_get_agent(hass, entry_id)
    _provider(monkeypatch, agent, [])
    assert _speech(await _say(hass, agent, "run rule")) == "Battery 62"
    assert calls == ["kitchen:62", "kitchen:62"]
    assert function_calls.await_count == 2
    assert _ACTIVE_RULE_ACTION.get().function_executor is None
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {
                        "function": "rule_battery",
                        "arguments": {},
                    },
                    "response_variable": "battery_data",
                },
                {"set_conversation_response": "{{ battery_data.result.missing + 1 }}"},
                _record_action("must not run"),
            ],
            phrase="missing battery field",
        )
    )
    assert _speech(
        await _say(hass, agent, "missing battery field"), successful=False
    ) == "Failed safely"
    assert calls == ["kitchen:62", "kitchen:62"]
    assert function_calls.await_count == 3
    assert _ACTIVE_RULE_ACTION.get().function_executor is None


async def test_wait_timeout_stops_actions_and_next_request_works(hass, monkeypatch):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    hass.states.async_set("sensor.rule_gate", "closed")
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "wait_template": "{{ is_state('sensor.rule_gate', 'open') }}",
                    "timeout": {"milliseconds": 10},
                    "continue_on_timeout": False,
                },
                _record_action("late"),
            ],
            phrase="timeout rule",
        )
    )
    await agent._request_rules.async_create(
        _local([_record_action("healthy")], phrase="healthy rule")
    )
    assert (
        _speech(await _say(hass, agent, "timeout rule"), successful=False)
        == "Failed safely"
    )
    assert calls == []
    assert _speech(await _say(hass, agent, "healthy rule")) == "Done"
    assert calls == ["healthy"]
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "wait_template": "{{ is_state('sensor.rule_gate', 'open') }}",
                    "timeout": {"milliseconds": 10},
                    "continue_on_timeout": True,
                },
                _record_action("after nonfatal timeout"),
            ],
            phrase="nonfatal timeout rule",
        )
    )
    assert _speech(await _say(hass, agent, "nonfatal timeout rule")) == "Done"
    assert calls == ["healthy", "after nonfatal timeout"]


async def test_failing_ha_action_stops_without_replaying_previous_steps(
    hass, monkeypatch
):
    from custom_components.extended_openai_conversation_responses.debug import (
        get_debug_manager,
    )

    agent = await _agent(hass)
    debug = get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    async def fail(_call):
        raise HomeAssistantError("deterministic service failure")

    hass.services.async_register("rule_probe", "record", record)
    hass.services.async_register("rule_probe", "fail", fail)
    await agent._request_rules.async_create(
        _local(
            [
                _record_action("before"),
                {"action": "rule_probe.fail"},
                _record_action("after"),
            ],
            phrase="failing rule",
        )
    )
    await agent._request_rules.async_create(
        _local([_record_action("healthy")], phrase="healthy rule")
    )
    assert (
        _speech(await _say(hass, agent, "failing rule"), successful=False)
        == "Failed safely"
    )
    assert calls == ["before"]
    assert debug.summaries()[0]["successful"] is False
    assert debug.summaries()[0]["error_type"] == "RequestRuleExecutionFailed"
    assert agent._usage.runs[-1].successful is False
    assert _speech(await _say(hass, agent, "healthy rule")) == "Done"
    assert calls == ["before", "healthy"]
    assert debug.summaries()[0]["successful"] is True


@pytest.mark.parametrize(
    "expression,expected",
    [
        pytest.param("battery_data.result.level", 9, id="direct"),
        pytest.param("battery_data.result.current.level", 62, id="nested"),
        pytest.param("battery_data.result['items'][0].level", 73, id="array"),
        pytest.param("battery_data.result.map['0'].level", 84, id="numeric-key"),
        pytest.param("battery_data.result['result'].level", 37, id="business-result-key"),
        pytest.param(None, 62, id="whole-data-template"),
    ],
)
async def test_nested_function_results_agree_in_native_action_and_speech(
    hass,
    monkeypatch,
    expression,
    expected,
):
    tool = {
        "spec": {
            "name": "rule_battery",
            "description": "Battery",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {
            "type": "template",
            "parse_result": True,
            "value_template": (
                '{"level":9,"current":{"level":62},"items":[{"level":73}],'
                '"map":{"0":{"level":84}},"result":{"level":37}}'
            ),
        },
    }
    hass.config.legacy_templates = False
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    capture = {
        "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
        "data": {"function": "rule_battery", "arguments": {}},
        "response_variable": "battery_data",
    }
    if expression is None:
        expression = "battery_data.result['current']['level']"
        action = {
            "action": "rule_probe.record",
            "data": "{{ {'message': battery_data.result['current']['level']} }}",
        }
    else:
        action = _record_action("{{ " + expression + " }}")
    response = {"set_conversation_response": "Battery {{ " + expression + " }}"}
    await agent._request_rules.async_create(_local([capture, action, response]))

    assert _speech(await _say(hass, agent, "run rule")) == f"Battery {expected}"
    assert calls == [expected]


@pytest.mark.parametrize(
    "value_template,parse_result,condition",
    [
        pytest.param("{{ false }}", True, "reply.result is sameas false", id="false"),
        pytest.param("{{ 0 }}", True, "reply.result is integer and reply.result == 0", id="zero"),
        pytest.param("", False, "reply.result is string and reply.result == ''", id="empty-text"),
        pytest.param("{{ none }}", True, "reply.result is none", id="null"),
    ],
)
async def test_native_function_response_preserves_falsy_values(
    hass, monkeypatch, value_template, parse_result, condition
):
    hass.config.legacy_templates = False
    tool = {
        "spec": {
            "name": "test_falsy",
            "description": "Return a valid falsy value.",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {
            "type": "template",
            "value_template": value_template,
            "parse_result": parse_result,
        },
    }
    agent = await _agent(hass, **{CONF_FUNCTION_TOOLS: [tool]})
    _provider(monkeypatch, agent, [])
    await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {"function": "test_falsy"},
                    "response_variable": "reply",
                },
                {
                    "if": [{"condition": "template", "value_template": "{{ " + condition + " }}"}],
                    "then": [{"set_conversation_response": "Native value matched"}],
                },
            ],
            success="Native value changed",
        )
    )

    assert _speech(await _say(hass, agent, "run rule")) == "Native value matched"


@pytest.mark.parametrize(
    "stop_kind", ["removed", "disabled", "template-disabled", "enabled", "error", "text-false", "text-true", "nested-zero"]
)
@pytest.mark.parametrize("abort_kind", ["condition", "fatal-wait", "nonfatal-wait"])
async def test_native_stop_enabled_decision_does_not_mask_later_abort(
    hass,
    monkeypatch,
    stop_kind,
    abort_kind,
):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    actions = [_record_action("before")]
    if stop_kind != "removed":
        stop = {"stop": "finish"}
        if stop_kind == "disabled":
            stop["enabled"] = False
        elif stop_kind == "template-disabled":
            stop["enabled"] = "{{ false }}"
        elif stop_kind == "enabled":
            stop["enabled"] = "{{ true }}"
        elif stop_kind in {"text-false", "text-true", "nested-zero"}:
            stop["error"] = {"text-false": "false", "text-true": "on", "nested-zero": 0}[stop_kind]
        else:
            stop.update(enabled=True, error=True)
        actions.append({"sequence": [stop]} if stop_kind == "nested-zero" else stop)
    if abort_kind == "condition":
        actions.append({"condition": "template", "value_template": "{{ false }}"})
    else:
        actions.append(
            {
                "wait_template": "{{ false }}",
                "timeout": {"milliseconds": 1},
                "continue_on_timeout": abort_kind == "nonfatal-wait",
            }
        )
    actions.append(_record_action("after"))
    await agent._request_rules.async_create(_local(actions))
    await agent._request_rules.async_create(
        _local([_record_action("healthy")], phrase="healthy rule")
    )
    successful = stop_kind in {"enabled", "text-false", "nested-zero"} or (
        stop_kind not in {"error", "text-true"} and abort_kind == "nonfatal-wait"
    )
    assert _speech(await _say(hass, agent, "run rule"), successful=successful) == (
        "Done" if successful else "Failed safely"
    )
    continued = (
        stop_kind in {"removed", "disabled", "template-disabled"}
        and abort_kind == "nonfatal-wait"
    )
    assert calls == (["before", "after"] if continued else ["before"])
    assert _speech(await _say(hass, agent, "healthy rule")) == "Done"
    assert calls == (
        ["before", "after", "healthy"] if continued else ["before", "healthy"]
    )


@pytest.mark.parametrize("scope", ["sequence", "choose"])
@pytest.mark.parametrize(
    "ending", ["disabled-condition", "disabled-fatal-wait", "enabled", "error"]
)
async def test_instrumented_stops_preserve_native_nested_scope(
    hass, monkeypatch, scope, ending
):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    inner = [
        _record_action("inside"),
        {
            "stop": "nested",
            "enabled": "{{ false }}" if ending.startswith("disabled") else "{{ true }}",
            "error": ending == "error",
        },
    ]
    if ending == "disabled-fatal-wait":
        inner.append(
            {
                "wait_template": "{{ false }}",
                "timeout": {"milliseconds": 1},
                "continue_on_timeout": False,
            }
        )
    else:
        inner.append({"condition": "template", "value_template": "{{ false }}"})
    inner.append(_record_action("late inside"))
    container = (
        {"sequence": inner}
        if scope == "sequence"
        else {
            "choose": [
                {
                    "conditions": [
                        {"condition": "template", "value_template": "{{ true }}"}
                    ],
                    "sequence": inner,
                }
            ]
        }
    )
    await agent._request_rules.async_create(
        _local([container, _record_action("outside")])
    )
    result = await _say(hass, agent, "run rule")
    assert _speech(
        result, successful=ending not in {"disabled-fatal-wait", "error"}
    ) == ("Failed safely" if ending in {"disabled-fatal-wait", "error"} else "Done")
    assert calls == (
        ["inside", "outside"] if ending == "disabled-condition" else ["inside"]
    )


async def test_nested_repeat_condition_stop_matches_uninstrumented_native_script(
    hass, monkeypatch
):
    from copy import deepcopy

    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.script import Script, async_validate_actions_config

    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    actions = [
        {"variables": {"outer": "root"}},
        {
            "repeat": {
                "count": 3,
                "sequence": [
                    {"variables": {"outer_index": "{{ repeat.index }}"}},
                    {
                        "repeat": {
                            "for_each": ["alpha", "beta"],
                            "sequence": [
                                {
                                    "condition": "template",
                                    "value_template": "{{ repeat.item in ['alpha', 'beta'] }}",
                                },
                                _record_action(
                                    "{{ outer }}:{{ outer_index }}:{{ repeat.item }}"
                                ),
                            ],
                        }
                    },
                    {
                        "choose": [
                            {
                                "conditions": [
                                    {
                                        "condition": "template",
                                        "value_template": "{{ outer_index == 2 }}",
                                    }
                                ],
                                "sequence": [{"stop": "finished"}],
                            }
                        ]
                    },
                ],
            }
        },
        _record_action("unreachable"),
    ]
    await Script(
        hass,
        await async_validate_actions_config(hass, cv.SCRIPT_SCHEMA(deepcopy(actions))),
        "baseline",
        "rule_probe",
    ).async_run({}, Context())
    baseline = list(calls)
    assert baseline == ["root:1:alpha", "root:1:beta", "root:2:alpha", "root:2:beta"]
    calls.clear()
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    await agent._request_rules.async_create(_local(actions))
    assert _speech(await _say(hass, agent, "run rule")) == "Done"
    assert calls == baseline


async def test_parallel_branches_and_variables_match_native_script_with_event_barriers(
    hass, monkeypatch
):
    from copy import deepcopy

    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.script import Script, async_validate_actions_config

    calls = []
    entered = [asyncio.Event(), asyncio.Event()]

    async def barrier(call):
        index = call.data["index"]
        entered[index].set()
        await entered[1 - index].wait()

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "barrier", barrier)
    hass.services.async_register("rule_probe", "record", record)
    actions = [
        {"variables": {"marker": "parent"}},
        {
            "parallel": [
                {
                    "sequence": [
                        {"variables": {"branch_" + name: name}},
                        {"action": "rule_probe.barrier", "data": {"index": index}},
                        _record_action("{{ branch_" + name + " }}:first"),
                        {
                            "condition": "template",
                            "value_template": "{{ branch_" + name + " != 'parent' }}",
                        },
                        _record_action("{{ branch_" + name + " }}:second"),
                    ]
                }
                for index, name in enumerate(["alpha", "beta"])
            ]
        },
        _record_action("{{ marker }}:after"),
    ]
    await asyncio.wait_for(
        Script(
            hass,
            await async_validate_actions_config(
                hass, cv.SCRIPT_SCHEMA(deepcopy(actions))
            ),
            "baseline",
            "rule_probe",
        ).async_run({}, Context()),
        3,
    )
    baseline = list(calls)
    assert sorted(baseline) == [
        "alpha:first",
        "alpha:second",
        "beta:first",
        "beta:second",
        "parent:after",
    ]
    calls.clear()
    entered = [asyncio.Event(), asyncio.Event()]
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    await agent._request_rules.async_create(_local(actions))
    assert _speech(await asyncio.wait_for(_say(hass, agent, "run rule"), 3)) == "Done"
    assert sorted(calls) == sorted(baseline)
    assert calls[-1] == "parent:after"
    for name in ("alpha", "beta"):
        assert calls.index(name + ":first") < calls.index(name + ":second")


async def test_cancelled_event_wait_removes_listener_and_next_public_request_recovers(
    hass, monkeypatch
):
    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    calls = []

    async def record(call):
        calls.append(call.data["message"])

    hass.services.async_register("rule_probe", "record", record)
    event_type = "rule_probe_release"
    entered = asyncio.Event()
    bus_type = type(hass.bus)
    listen = bus_type.async_listen

    def observe(bus, event_name, listener, *args, **kwargs):
        remove = listen(bus, event_name, listener, *args, **kwargs)
        if event_name == event_type:
            entered.set()
        return remove

    monkeypatch.setattr(bus_type, "async_listen", observe)
    baseline_count = hass.bus.async_listeners().get(event_type, 0)
    await agent._request_rules.async_create(
        _local(
            [
                {"variables": {"marker": "never after cancellation"}},
                {"wait_for_trigger": [{"trigger": "event", "event_type": event_type}]},
                _record_action("{{ marker }}"),
            ],
            phrase="wait for event",
        )
    )
    await agent._request_rules.async_create(
        _local([_record_action("healthy")], phrase="healthy")
    )
    task = asyncio.create_task(_say(hass, agent, "wait for event"))
    await asyncio.wait_for(entered.wait(), 3)
    assert hass.bus.async_listeners().get(event_type, 0) > baseline_count
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await hass.async_block_till_done()
    assert hass.bus.async_listeners().get(event_type, 0) == baseline_count
    assert not agent._function_groups_runtime._requests
    assert not agent._request_rule_runtime._requests
    hass.bus.async_fire(event_type)
    await hass.async_block_till_done()
    assert calls == []
    assert _speech(await _say(hass, agent, "healthy")) == "Done"
    assert calls == ["healthy"]


@pytest.mark.parametrize("form", ["list", "and", "or", "not"])
async def test_condition_shorthand_captures_survive_create_reload_and_execute(
    hass, monkeypatch, form
):
    from copy import deepcopy
    from custom_components.extended_openai_conversation_responses.request_rules import (
        _validate_script_sequence,
    )

    agent = await _agent(hass)
    _provider(monkeypatch, agent, [])
    hass.states.async_set("light.kitchen", "on")
    child = {
        "condition": "state",
        "entity_id": "{device}",
        "state": "off" if form == "not" else "on",
    }
    guard = {"condition": [child]} if form == "list" else {form: [child]}
    action = (
        guard
        if form == "list"
        else {"if": [guard], "then": [{"event": "shorthand_accepted"}]}
    )
    sequence = [action, {"event": "shorthand_completed"}]
    saved = await agent._request_rules.async_create(
        _local(sequence, phrase="run {device}", match_type="sentence_pattern")
    )
    assert saved["enabled"]
    # Compilation of persistence-shaped rules must retain the same capture scope.
    agent._request_rules._sort_and_compile()
    events = []
    unsubscribe = hass.bus.async_listen(
        "shorthand_completed", lambda event: events.append(event)
    )
    try:
        assert _speech(await _say(hass, agent, "run light.kitchen")) == "Done"
        await hass.async_block_till_done()
        assert len(events) == 1
    finally:
        unsubscribe()
    # Selectors inside every native condition-bearing container resolve, while
    # event payload fields with the same names stay ordinary script data.
    for container in (
        [{"choose": [{"conditions": [guard], "sequence": [{"event": "selected"}]}]}],
        [{"repeat": {"while": [guard], "sequence": [{"stop": "done"}]}}],
        [{"repeat": {"until": [guard], "sequence": [{"stop": "done"}]}}],
    ):
        assert _validate_script_sequence(deepcopy(container), capture_names={"device"})

@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
@pytest.mark.parametrize("cancel", [True, False])
@pytest.mark.parametrize("fail_cleanup", [True, False])
@pytest.mark.parametrize("route", ["function", "local_rule"])
async def test_script_cleanup_does_not_mask_public_cancellation(
    hass, monkeypatch, api_mode, cancel, fail_cleanup, route
):
    from homeassistant.helpers.script import Script
    from custom_components.extended_openai_conversation_responses.public_errors import SanitizedUnexpectedBackendError
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_tool_call, _chat_sse_text, _responses_sse_tool_call,
        _responses_sse_text, _install_wire,
    )

    entered = asyncio.Event()
    effects = []
    cleanups = []

    async def effect(call):
        effects.append(call.context.id)
        entered.set()

    hass.services.async_register("script_probe", "effect", effect)
    tool = {
        "spec": {"name": "perform_once", "description": "Execute once", "parameters": {"type": "object", "properties": {}}},
        "function": {"type": "script", "sequence": [
            {"action": "script_probe.effect"},
            {"wait_for_trigger": [{"trigger": "event", "event_type": "script_probe_release"}]},
        ]},
    }
    agent = await _agent(hass, api_mode=api_mode, function_tool_error_recovery=False, **{CONF_FUNCTION_TOOLS: [tool] if route == "function" else []})
    call = _chat_sse_tool_call if api_mode == "chat_completions" else _responses_sse_tool_call
    text = _chat_sse_text if api_mode == "chat_completions" else _responses_sse_text
    replies = [text("Healthy"), text("Healthy")]
    if route == "function":
        replies.insert(0, call("perform-once", "perform_once", {}))
    else:
        await agent._request_rules.async_create(_local(tool["function"]["sequence"], phrase="perform once", success="Healthy"))
    _install_wire(monkeypatch, agent, replies)
    unload = Script.async_unload

    async def finish_cleanup(script):
        await unload(script)
        cleanups.append(True)
        if fail_cleanup:
            raise RuntimeError("PRIVATE_SCRIPT_CLEANUP_FAILURE")

    monkeypatch.setattr(Script, "async_unload", finish_cleanup)
    task = asyncio.create_task(_say(hass, agent, "perform once"))
    await asyncio.wait_for(entered.wait(), 5)
    await hass.async_block_till_done()
    if cancel:
        task.cancel("cancel script after effect")
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        hass.bus.async_fire("script_probe_release")
        if fail_cleanup and route == "function":
            with pytest.raises(SanitizedUnexpectedBackendError):
                await task
        else:
            assert _speech(await task) == "Healthy"
    assert len(effects) == 1
    assert cleanups == [True]
    assert hass.bus.async_listeners().get("script_probe_release", 0) == 0
    assert _speech(await _say(hass, agent, "independent healthy turn")) == "Healthy"
    assert len(effects) == 1


@pytest.mark.parametrize("pattern,text", [("what's the time", "What’s the time?"), ("what’s the time", "What's the time!")], ids=["straight-pattern", "curly-pattern"])
async def test_apostrophe_sentence_rule_consumes_without_provider(hass, monkeypatch, pattern, text):
    agent = await _agent(hass)
    sent = _provider(monkeypatch, agent, [])
    await agent._request_rules.async_create(_local([{"variables": {"local": True}}], phrase=pattern, match_type="sentence_pattern", success="Local answer"))
    assert _speech(await _say(hass, agent, text)) == "Local answer"
    assert sent == []


async def test_native_worker_render_preserves_slot_text_and_guest_check(hass):
    """HA's synchronous Template.render passes parse_result and limited positionally."""
    from custom_components.extended_openai_conversation_responses import (
        request_rules as rr,
    )
    from homeassistant.helpers.template import Template

    slots = {"code": "123456"}
    actions = rr._native_action_sequence([{"variables": {"capture": "{code}"}}], slots)
    source = Template(actions[0]["variables"]["capture"], hass)
    policy = rr.GuestCapabilityPolicy(True, readable_entity_ids=frozenset())
    wrapped = rr._preserve_slot_text(rr._guard_template_reads(source, lambda: policy))
    variables = {"request": {"slots": slots}}
    assert (
        await hass.async_add_executor_job(wrapped.render, variables, True, False)
        == "123456"
    )
    assert wrapped.async_render_to_info(variables, False, None).result() == "123456"
    assert variables == {"request": {"slots": slots}}

    # A nested capture must still consult the live Guest policy at render time.
    entity = "sensor.rule_suffix"
    hass.states.async_set(entity, "ok")
    policy = rr.GuestCapabilityPolicy(True, readable_entity_ids=frozenset({entity}))
    combined = Template(source.template + " {{ states('sensor.rule_suffix') }}", hass)
    wrapped = rr._preserve_slot_text(rr._guard_template_reads(combined, lambda: policy))
    assert await hass.async_add_executor_job(wrapped.render, variables) == "123456 ok"
    policy = rr.GuestCapabilityPolicy(True, readable_entity_ids=frozenset())
    with pytest.raises(rr._GuestTemplateDenied):
        await hass.async_add_executor_job(wrapped.render, variables)


async def test_native_worker_render_preserves_limited_environment(hass):
    """An allowed Guest read is still unavailable inside a limited HA template."""
    from custom_components.extended_openai_conversation_responses import (
        request_rules as rr,
    )
    from homeassistant.exceptions import TemplateError
    from homeassistant.helpers.template import Template

    entity = "sensor.rule_render_test"
    hass.states.async_set(entity, "42")
    policy = rr.GuestCapabilityPolicy(True, readable_entity_ids=frozenset({entity}))
    source = "{{ states('sensor.rule_render_test') }}"

    def guarded():
        return rr._guard_template_reads(Template(source, hass), lambda: policy)

    with pytest.raises(TemplateError):
        await hass.async_add_executor_job(Template(source, hass).render, {}, True, True)
    with pytest.raises(TemplateError):
        await hass.async_add_executor_job(guarded().render, {}, True, True)
    assert await hass.async_add_executor_job(guarded().render, {}, False, False) == "42"
    assert await hass.async_add_executor_job(guarded().render, {}, True, False) == 42
