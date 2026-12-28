"""Conversation pipeline orchestration regressions."""

from __future__ import annotations

from dataclasses import replace

from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation as conversation_module,
    debug,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CONTINUE_CONVERSATION,
    CONF_CONVERSATION_CONTINUITY,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONTINUE_CONVERSATION_ALWAYS,
    CONTINUE_CONVERSATION_CONDITIONAL,
    CONVERSATION_CONTINUITY_DEVICE,
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
    DEFAULT_CONTINUE_CONVERSATION,
)
from custom_components.extended_openai_conversation_responses.continuity import (
    ContinuityResolution,
    ConversationContinuity,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    ExtendedOpenAIAgentEntity,
    _ACTIVE_TURN,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    LocalIntentResult,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    RequestRuleRuntime,
    RuleEvaluation,
    RuleMatch,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.helpers import intent
from homeassistant.util import dt as dt_util


def _rule_runtime(**overrides):
    """Keep actual request ownership while isolating option assembly in tests."""
    runtime = RequestRuleRuntime()
    for name, value in overrides.items():
        setattr(runtime, name, value)
    return runtime


class _UsageRecorder:
    """Minimal deterministic usage context for orchestration assertions."""

    def __init__(self, *, successful: bool = True) -> None:
        self.calls: list[dict[str, object]] = []
        self.successful = successful
        self._run = None

    def current_run(self):
        return self._run

    @asynccontextmanager
    async def async_run(self, **kwargs):
        self.calls.append(dict(kwargs))
        self._run = SimpleNamespace(run_id="run-1", successful=self.successful)
        try:
            yield self._run
        finally:
            self._run = None


def _pipeline_fixture(monkeypatch, *, text: str = "hello"):
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = SimpleNamespace(data={}, bus=SimpleNamespace(async_fire=MagicMock()))
    entity.entry = SimpleNamespace(entry_id="entry", data={})
    entity.subentry = SimpleNamespace(subentry_id="agent", data={})
    entity._attr_entity_id = "conversation.agent"
    entity._continuity = SimpleNamespace(async_record_success=AsyncMock())
    entity._function_groups_runtime = None
    entity._request_rules = None
    entity._request_rule_runtime = None
    entity._usage = None
    entity._archive = None
    entity._async_begin_archive_session = AsyncMock(return_value=None)
    entity._async_handle_message_with_ha_tools = AsyncMock()

    user_input = conversation.ConversationInput(
        text=text,
        language="en",
        conversation_id=None,
        context=Context(user_id="alice"),
        agent_id="conversation.agent",
        device_id=None,
        satellite_id=None,
    )
    chat_log = SimpleNamespace(
        extra_system_prompt=None,
        content=[
            conversation.SystemContent(content="system"),
            conversation.UserContent(content=text),
        ],
        conversation_id="conversation-1",
    )
    resolution = ContinuityResolution(
        resumed=False,
        extra_system_prompt=None,
        conversation_id="conversation-1",
        key="device:kitchen",
        claim_token="claim-token",
        history=[],
    )
    policy = GuestCapabilityPolicy.unrestricted()
    scope = user_scope("alice", source="test", device_id="kitchen")
    llm_context = SimpleNamespace(context=user_input.context)

    monkeypatch.setattr(
        conversation_module,
        "async_get_chat_session",
        lambda *_args, **_kwargs: nullcontext(
            SimpleNamespace(conversation_id=chat_log.conversation_id)
        ),
    )
    monkeypatch.setattr(
        conversation_module,
        "async_get_chat_log",
        lambda *_args, **_kwargs: nullcontext(chat_log),
    )

    async def process(*, turn_scope=scope, continuity=resolution, continuity_device_id=None):
        return await entity._async_process_claimed(
            user_input,
            llm_context,
            policy,
            turn_scope,
            "kitchen",
            15,
            continuity,
            continuity_device_id=continuity_device_id,
        )

    return entity, user_input, chat_log, policy, process


@pytest.mark.parametrize(("mode", "expected"), [
    ("native-live", True), ("native-recreated", False), ("native-awaiting-cleanup", True),
    ("managed-resumed", True), ("managed-new", False),
])
async def test_archive_liveness_checks_the_preexisting_conversation(monkeypatch, mode, expected):
    from datetime import timedelta
    from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
    from homeassistant.helpers.chat_session import CONVERSATION_TIMEOUT, DATA_CHAT_SESSION
    from homeassistant.util import dt as dt_util
    from custom_components.extended_openai_conversation_responses import conversation_id_ownership

    entity, request, log, policy, _ = _pipeline_fixture(monkeypatch)
    scope = user_scope("alice", source="test")
    conversation_id = log.conversation_id
    now = dt_util.utcnow()
    prior = SimpleNamespace(conversation_id=conversation_id, last_updated=now, async_on_cleanup=lambda _: None)
    active = prior
    if mode == "native-awaiting-cleanup":
        prior.last_updated -= CONVERSATION_TIMEOUT + timedelta(seconds=1)
    if mode == "native-recreated":
        active = SimpleNamespace(conversation_id=conversation_id, last_updated=now, async_on_cleanup=lambda _: None)
    entity.hass.data[DATA_CHAT_SESSION] = {conversation_id: active}
    conversation_id_ownership.claim_conversation_id(entity.hass, "agent", scope, conversation_id, guest_active=False)
    entity.hass.data[DATA_CHAT_LOGS] = {conversation_id: log}
    conversation_id_ownership.register_conversation_id_cleanup(prior, entity.hass, conversation_id, ("agent", scope.scope_id))

    def enter(*_args, **_kwargs):
        active.last_updated = now
        return nullcontext(active)

    monkeypatch.setattr(conversation_module, "async_get_chat_session", enter)
    resolution = ContinuityResolution(conversation_id, scope.scope_id if mode.startswith("managed") else None,
        [], mode == "managed-resumed")
    entity._async_begin_archive_session.side_effect = RuntimeError("archive admission witness")
    with pytest.raises(RuntimeError, match="archive admission witness"):
        await entity._async_process_claimed(request, SimpleNamespace(context=request.context), policy, scope, None, 30, resolution)
    assert entity._async_begin_archive_session.call_args.kwargs["live_logical_conversation"] is expected


@pytest.mark.parametrize(
    "mode",
    [
        DEFAULT_CONTINUE_CONVERSATION,
        CONTINUE_CONVERSATION_ALWAYS,
        CONTINUE_CONVERSATION_CONDITIONAL,
    ],
)
@pytest.mark.parametrize("successful", [False, True])
@pytest.mark.parametrize("with_usage", [False, True])
@pytest.mark.parametrize("speech", ["Handled locally", ""])
async def test_consumed_request_rule_bypasses_local_intent_and_provider(
    monkeypatch, mode, successful, with_usage, speech
):
    entity, _user_input, _chat_log, _policy, process = _pipeline_fixture(
        monkeypatch, text="good night"
    )
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = mode
    if with_usage:
        entity._usage = _UsageRecorder()
        entity._usage.mark_current_run_failed = MagicMock()
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(effective_options=MagicMock())

    evaluation = RuleEvaluation(
        match=RuleMatch(
            {"id": "good-night", "name": "Good night"},
            "good night",
            False,
            100.0,
        ),
        consume=True,
        response=speech,
        successful=successful,
    )
    evaluate_rule = AsyncMock(return_value=evaluation)
    try_local_intent = AsyncMock()
    monkeypatch.setattr(conversation_module, "async_evaluate_rule", evaluate_rule)
    monkeypatch.setattr(
        conversation_module, "async_try_handle_local_intent", try_local_intent
    )

    manager = debug.get_debug_manager(entity.hass, "entry", "agent")
    manager.configure(enabled=True)
    with debug.conversation_debug_trace(entity, _user_input):
        result = await process()

    [summary] = manager.summaries()
    assert summary["usage_run_id"] == ("run-1" if with_usage else None)
    assert summary["successful"] is successful
    assert summary["error_type"] == (None if successful else "RequestRuleExecutionFailed")
    assert summary["provider_request_count"] == 0

    assert result.response.speech["plain"]["speech"] == speech
    assert result.continue_conversation is (
        successful and mode == CONTINUE_CONVERSATION_ALWAYS
    )
    evaluate_rule.assert_awaited_once()
    try_local_intent.assert_not_awaited()
    entity._async_handle_message_with_ha_tools.assert_not_awaited()
    assert entity._continuity.async_record_success.await_count == int(successful)
    assert not entity._request_rule_runtime._requests
    payload = entity.hass.bus.async_fire.call_args.args[1]
    assert payload["status"] == ("local" if successful else "error")
    assert result.response.error_code == (
        None if successful else intent.IntentResponseErrorCode.UNKNOWN
    )
    assert payload["handled_locally"] is True


async def test_debug_records_admitted_chat_id_before_archive_preparation(monkeypatch):
    entity, user_input, chat_log, _, process = _pipeline_fixture(monkeypatch)
    entity._async_begin_archive_session.side_effect = RuntimeError("archive preparation failed")
    manager = debug.get_debug_manager(entity.hass, "entry", "agent")
    manager.configure(enabled=True)

    with pytest.raises(RuntimeError, match="archive preparation failed"):
        with debug.conversation_debug_trace(entity, user_input):
            await process(continuity=ContinuityResolution(None, None, [], False))

    [summary] = manager.summaries()
    assert summary["resolved_conversation_id"] == chat_log.conversation_id
    assert summary["usage_run_id"] is None
    capture = manager.get(summary["debug_id"])
    assert capture["continuity"]["admitted_conversation_id"] == chat_log.conversation_id


@pytest.mark.parametrize("native_response", ["Native response", "Done"])
async def test_native_terminal_rule_never_calls_provider(monkeypatch, native_response):
    entity, _, _, _, process = _pipeline_fixture(monkeypatch)
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(effective_options=MagicMock())
    evaluation = RuleEvaluation(
        RuleMatch(
            {"id": "native", "name": "Native", "action": {"continue_to_ai": True}},
            "hello",
            False,
            100.0,
        ),
        consume=True,
        response=native_response,
        terminal=True,
    )
    monkeypatch.setattr(
        conversation_module, "async_evaluate_rule", AsyncMock(return_value=evaluation)
    )
    result = await process()
    assert result.response.speech["plain"]["speech"] == native_response
    entity._async_handle_message_with_ha_tools.assert_not_awaited()


async def test_successful_local_rule_continuation_calls_provider_once(monkeypatch):
    entity, user_input, _chat_log, _policy, process = _pipeline_fixture(
        monkeypatch, text="check the battery"
    )
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(
        effective_options=MagicMock(return_value={})
    )
    evaluation = RuleEvaluation(
        match=RuleMatch(
            {"id": "battery", "name": "Battery"}, "check the battery", False, 100.0
        ),
        consume=False,
    )
    monkeypatch.setattr(
        conversation_module, "async_evaluate_rule", AsyncMock(return_value=evaluation)
    )
    local_intent = AsyncMock()
    monkeypatch.setattr(
        conversation_module, "async_try_handle_local_intent", local_intent
    )
    response = intent.IntentResponse(language="en")
    response.async_set_speech("Battery checked")
    expected = conversation.ConversationResult(
        response=response, conversation_id="conversation-1"
    )
    entity._async_handle_message_with_ha_tools = AsyncMock(return_value=expected)
    result = await process()
    assert result is expected
    entity._async_handle_message_with_ha_tools.assert_awaited_once()
    assert (
        entity._async_handle_message_with_ha_tools.call_args.args[0].text
        == user_input.text
    )
    local_intent.assert_not_awaited()


async def test_routing_rule_hands_captured_provider_input_to_ai(monkeypatch):
    entity, user_input, chat_log, _policy, process = _pipeline_fixture(
        monkeypatch, text="ask why the sky is blue"
    )
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(
        effective_options=MagicMock(return_value={})
    )
    evaluation = RuleEvaluation(
        match=RuleMatch(
            {"id": "explain", "name": "Explain"},
            "ask why the sky is blue",
            False,
            100.0,
        ),
        consume=False,
        provider_input="why the sky is blue",
    )
    monkeypatch.setattr(
        conversation_module, "async_evaluate_rule", AsyncMock(return_value=evaluation)
    )
    monkeypatch.setattr(
        conversation_module, "async_try_handle_local_intent", AsyncMock()
    )
    expected = conversation.ConversationResult(
        response=intent.IntentResponse(language="en"),
        conversation_id="conversation-1",
    )
    entity._async_handle_message_with_ha_tools = AsyncMock(return_value=expected)

    assert await process() is expected
    assert chat_log.content[-1].content == "why the sky is blue"
    assert user_input.text == "ask why the sky is blue"
    model_input, model_log, _ = entity._async_handle_message_with_ha_tools.call_args.args
    assert model_log is chat_log
    assert model_input.text == "why the sky is blue"
    assert model_input.context is user_input.context


@pytest.mark.parametrize(
    "mode",
    [
        DEFAULT_CONTINUE_CONVERSATION,
        CONTINUE_CONVERSATION_ALWAYS,
        CONTINUE_CONVERSATION_CONDITIONAL,
    ],
)
@pytest.mark.parametrize("successful", [False, True])
@pytest.mark.parametrize(
    ("intent_name", "speech"),
    [
        ("HassGetState", "The kitchen light is on."),
        ("HassTurnOn", None),
        ("HassNevermind", None),
        ("HassNevermind", "Cancelled"),
    ],
)
async def test_local_intent_bypasses_provider_and_records_continuity(
    monkeypatch, mode, successful, intent_name, speech
):
    entity, _user_input, chat_log, _policy, process = _pipeline_fixture(
        monkeypatch, text="is the kitchen light on"
    )
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = mode
    local_response = intent.IntentResponse(language="en")
    if not successful:
        local_response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, "Failed")
    if speech is not None:
        local_response.async_set_speech(speech)
    original_response = local_response.as_dict()
    try_local_intent = AsyncMock(
        return_value=LocalIntentResult(
            response=local_response,
            intent_name=intent_name,
        )
    )
    monkeypatch.setattr(
        conversation_module, "async_try_handle_local_intent", try_local_intent
    )

    metadata = {}
    token = conversation_module._ACTIVE_INVOCATION.set(
        replace(conversation_module._ACTIVE_INVOCATION.get(), metadata=metadata)
    )
    try:
        result = await process()
    finally:
        conversation_module._ACTIVE_INVOCATION.reset(token)

    assert result.response is local_response
    assert result.response.as_dict() == original_response
    assert result.conversation_id == chat_log.conversation_id
    assert metadata == {"handled_locally": True, "matched_intent": intent_name}
    assert result.continue_conversation is (
        successful
        and intent_name != "HassNevermind"
        and mode == CONTINUE_CONVERSATION_ALWAYS
    )
    try_local_intent.assert_awaited_once()
    assert try_local_intent.call_args.kwargs["guest_active"] is False
    entity._async_handle_message_with_ha_tools.assert_not_awaited()
    if successful:
        entity._continuity.async_record_success.assert_awaited_once()
        assert chat_log.content[-1].content == (speech or "")
        assert chat_log.content[-1].agent_id == conversation.HOME_ASSISTANT_AGENT
        assert entity._continuity.async_record_success.call_args.args == (
            "device:kitchen",
            "claim-token",
            chat_log.content,
        )
    else:
        entity._continuity.async_record_success.assert_not_awaited()
    payload = entity.hass.bus.async_fire.call_args.args[1]
    assert payload["status"] == ("local" if successful else "error")
    assert payload["handled_locally"] is True


@pytest.mark.parametrize("successful", [False, True])
async def test_provider_result_records_usage_archive_and_successful_continuity(
    monkeypatch, successful
):
    entity, user_input, chat_log, policy, process = _pipeline_fixture(monkeypatch)
    usage = _UsageRecorder(successful=successful)
    archive = SimpleNamespace(async_record_turn=AsyncMock())
    archive_session = SimpleNamespace(session_id="archive-1")
    entity._usage = usage
    entity._archive = archive
    entity._async_begin_archive_session = AsyncMock(return_value=archive_session)
    entity._effective_guest_policy = MagicMock(return_value=policy)

    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )

    provider_response = intent.IntentResponse(language="en")
    provider_response.async_set_speech("Provider response")
    expected = conversation.ConversationResult(
        response=provider_response,
        conversation_id="conversation-1",
    )

    async def provider_success(_user_input, log, _request_options):
        log.content.append(
            conversation.AssistantContent(
                agent_id=entity.entity_id,
                content="Provider response",
            )
        )
        return expected

    entity._async_handle_message_with_ha_tools = AsyncMock(side_effect=provider_success)

    result = await process()

    assert result is expected
    assert usage.calls == [
        {
            "home_assistant_conversation_id": "conversation-1",
            "source_device_id": "kitchen",
        }
    ]
    archive.async_record_turn.assert_awaited_once_with(
        "archive-1",
        run_id="run-1",
        user_text=user_input.text,
        assistant_text="Provider response",
        successful=successful,
    )
    if successful:
        entity._continuity.async_record_success.assert_awaited_once_with(
            "device:kitchen",
            "claim-token",
            chat_log.content,
            extra_system_prompt=None,
            memory_use=None,
        )
    else:
        entity._continuity.async_record_success.assert_not_awaited()


async def test_unexpected_failure_restores_request_scoped_context(monkeypatch):
    entity, _user_input, _chat_log, _policy, process = _pipeline_fixture(monkeypatch)
    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )
    entity._async_handle_message_with_ha_tools = AsyncMock(
        side_effect=RuntimeError("provider wrapper failed")
    )

    outer_scope = user_scope("outer", source="test", device_id="hall")
    outer_function_group = object()
    tokens = [
        (_ACTIVE_TURN, _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), scope=outer_scope))),
        (_ACTIVE_TURN, _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), archive=("outer", "archive")))),
        (
            conversation_module._ACTIVE_TURN,
            conversation_module._ACTIVE_TURN.set(replace(conversation_module._ACTIVE_TURN.get(), archive_turn_private=True)),
        ),
        (_ACTIVE_TURN, _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), temporary_scope="outer-temp"))),
        (
            _ACTIVE_TURN,
            _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), function_group_session=outer_function_group)),
        ),
        (_ACTIVE_TURN, _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), memory_session=("outer-memory", 5)))),
    ]
    try:
        with pytest.raises(RuntimeError, match="provider wrapper failed"):
            await process()

        assert _ACTIVE_TURN.get().scope is outer_scope
        assert _ACTIVE_TURN.get().archive == ("outer", "archive")
        assert conversation_module._ACTIVE_TURN.get().archive_turn_private is True
        assert _ACTIVE_TURN.get().temporary_scope == "outer-temp"
        assert _ACTIVE_TURN.get().function_group_session is outer_function_group
        assert _ACTIVE_TURN.get().memory_session == ("outer-memory", 5)
    finally:
        for context_var, token in reversed(tokens):
            context_var.reset(token)


async def test_rejected_request_rule_does_not_continue_in_always_mode(monkeypatch):
    entity, _, _, _, process = _pipeline_fixture(monkeypatch)
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = CONTINUE_CONVERSATION_ALWAYS
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(effective_options=MagicMock())
    monkeypatch.setattr(
        conversation_module,
        "async_evaluate_rule",
        AsyncMock(side_effect=conversation_module.HomeAssistantError("Rejected")),
    )
    result = await process()
    assert "Rejected" in result.response.speech["plain"]["speech"]
    assert result.continue_conversation is False
    entity._async_handle_message_with_ha_tools.assert_not_awaited()
    entity._continuity.async_record_success.assert_not_awaited()


def _assist_fixture(monkeypatch):
    """Keep selection, claims and result construction real; recreate HA logs."""
    entity, _, _, policy, _ = _pipeline_fixture(monkeypatch)
    # Optional managers are already represented by the lightweight fixture.
    # Mark this options object reconciled, as HA setup does before requests.
    entity._extended_openai_runtime_config_data = entity.subentry.data
    entity._continuity = ConversationContinuity("agent")
    entity._resolve_live_guest_policy = MagicMock(return_value=policy)
    del entity._async_handle_message_with_ha_tools
    entity._configured_function_tools_from_data = MagicMock(return_value=[])
    entity._get_exposed_entities = MagicMock(return_value=[])
    entity._get_function_tools = MagicMock(return_value=[])
    entity._async_retrieve_memories = AsyncMock(return_value=[])
    entity._async_retrieve_temporary_memories = AsyncMock(return_value=[])
    entity._build_system_prompt = MagicMock(return_value="system")
    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )
    logs = []
    seen = []

    def new_log(_hass, _session, user_input):
        log = SimpleNamespace(
            extra_system_prompt=None,
            content=[
                conversation.SystemContent(content="system"),
                conversation.UserContent(content=user_input.text),
            ],
            conversation_id=user_input.conversation_id or f"ha-{len(logs)}",
            continue_conversation=False,
        )
        logs.append(log)
        return nullcontext(log)

    monkeypatch.setattr(conversation_module, "async_get_chat_log", new_log)

    async def model(log, **kwargs):
        seen.append([item.content for item in log.content])
        log.content.append(
            conversation.AssistantContent(
                agent_id=entity.entity_id, content="Model reply"
            )
        )
        return False

    entity._async_handle_chat_log = AsyncMock(side_effect=model)

    async def invoke(
        text="hello",
        *,
        device="kitchen",
        satellite=None,
        incoming=None,
        direct=False,
    ):
        request = conversation.ConversationInput(
            text=text,
            language="en",
            conversation_id=incoming,
            context=Context(user_id="alice"),
            agent_id=entity.entity_id,
            device_id=device,
            satellite_id=satellite,
        )
        if direct:
            return await entity.async_process_direct(request)
        return await entity._async_process(request)

    return entity, invoke, logs, seen


@pytest.mark.parametrize("blank", ["   ", "\t", "\n", " \t\n "])
async def test_blank_assist_input_is_ignored_before_conversation_processing(
    monkeypatch, blank
):
    entity, invoke, logs, seen = _assist_fixture(monkeypatch)
    resolve = AsyncMock(wraps=entity._continuity.async_resolve)
    monkeypatch.setattr(entity._continuity, "async_resolve", resolve)
    entity._usage = SimpleNamespace(async_run=MagicMock())
    entity._archive = SimpleNamespace(async_record_turn=AsyncMock())

    result = await invoke(blank, incoming="existing-conversation")

    assert result.conversation_id == "existing-conversation"
    assert result.continue_conversation is False
    assert result.response.speech["plain"]["speech"] == ""
    assert logs == []
    assert seen == []
    resolve.assert_not_awaited()
    entity._usage.async_run.assert_not_called()
    entity._archive.async_record_turn.assert_not_awaited()


async def test_blank_assist_input_does_not_replay_established_history(monkeypatch):
    entity, invoke, logs, seen = _assist_fixture(monkeypatch)
    entity.subentry.data[CONF_CONVERSATION_CONTINUITY] = CONVERSATION_CONTINUITY_DEVICE

    first = await invoke("Remember the blue mug")
    assert len(logs) == 1
    assert len(seen) == 1

    resolve = AsyncMock(wraps=entity._continuity.async_resolve)
    monkeypatch.setattr(entity._continuity, "async_resolve", resolve)
    provider_calls = entity._async_handle_chat_log.await_count

    blank = await invoke("   ", incoming=first.conversation_id)

    assert blank.conversation_id == first.conversation_id
    assert blank.response.speech["plain"]["speech"] == ""
    assert len(logs) == 1
    assert len(seen) == 1
    assert entity._async_handle_chat_log.await_count == provider_calls
    resolve.assert_not_awaited()


@pytest.mark.parametrize(
    ("mode", "second_device", "expired", "resumes"),
    [
        (CONVERSATION_CONTINUITY_DEVICE, "kitchen", False, True),
        (CONVERSATION_CONTINUITY_DEVICE, "bedroom", False, False),
        (CONVERSATION_CONTINUITY_USER, "bedroom", False, True),
        (CONVERSATION_CONTINUITY_DEVICE, "kitchen", True, False),
    ],
)
async def test_separate_assist_calls_reinject_saved_history_into_recreated_chat_log(
    monkeypatch, mode, second_device, expired, resumes
):
    entity, invoke, logs, seen = _assist_fixture(monkeypatch)
    entity.subentry.data.update(
        {CONF_CONVERSATION_CONTINUITY: mode, CONF_CONVERSATION_TIMEOUT_MINUTES: 37}
    )
    first = await invoke("Remember the blue mug")
    if expired:
        for session in entity._continuity._sessions.values():
            session.last_active = dt_util.utcnow() - timedelta(minutes=38)
    second = await invoke("What colour?", device=second_device)
    assert logs[0] is not logs[1]
    assert (first.conversation_id == second.conversation_id) is resumes
    assert seen[0] == ["system", "Remember the blue mug"]
    assert seen[1] == (
        ["system", "Remember the blue mug", "Model reply", "What colour?"]
        if resumes
        else ["system", "What colour?"]
    )


@pytest.mark.parametrize(
    "mode",
    [
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        CONVERSATION_CONTINUITY_DEVICE,
        CONVERSATION_CONTINUITY_USER,
    ],
)
@pytest.mark.parametrize("guest", [False, True])
@pytest.mark.parametrize("satellite", [None, "assist.kitchen"])
async def test_assist_passes_configured_continuity_scope_timeout_and_guest_namespace(
    monkeypatch, mode, guest, satellite
):
    entity, invoke, _, _ = _assist_fixture(monkeypatch)
    entity.subentry.data.update(
        {CONF_CONVERSATION_CONTINUITY: mode, CONF_CONVERSATION_TIMEOUT_MINUTES: 37}
    )
    entity._resolve_live_guest_policy.return_value = GuestCapabilityPolicy(guest)
    resolve = AsyncMock(wraps=entity._continuity.async_resolve)
    monkeypatch.setattr(entity._continuity, "async_resolve", resolve)
    await invoke(satellite=satellite, incoming="incoming-ha-id")
    args = resolve.await_args.args
    assert args[0] == mode
    assert args[1].user_id == "alice"
    # Production Voice Identity has always preferred HA's registry device ID when
    # Assist supplies both device_id and satellite_id. The explicit owner now makes
    # that installed runtime behavior visible to this orchestration fixture too.
    assert args[1].device_id == "kitchen"
    assert args[2:] == ("kitchen", "incoming-ha-id", 37)
    assert resolve.await_args.kwargs == {
        "namespace": entity._continuity.guest_namespace(
            entity._guest_continuity_access(GuestCapabilityPolicy(guest))
        ),
        "native_authenticated": True,
    }


async def test_assist_owner_and_guest_histories_are_isolated_in_both_directions(
    monkeypatch,
):
    entity, invoke, _, seen = _assist_fixture(monkeypatch)
    entity.subentry.data[CONF_CONVERSATION_CONTINUITY] = CONVERSATION_CONTINUITY_DEVICE
    owner = await invoke("Owner secret")
    entity._resolve_live_guest_policy.return_value = GuestCapabilityPolicy(True)
    guest = await invoke("Guest secret", incoming=owner.conversation_id)
    await invoke("Guest follow-up")
    entity._resolve_live_guest_policy.return_value = (
        GuestCapabilityPolicy.unrestricted()
    )
    resumed_owner = await invoke("Owner follow-up", incoming=guest.conversation_id)
    assert owner.conversation_id != guest.conversation_id
    assert resumed_owner.conversation_id == owner.conversation_id
    assert seen[1] == ["system", "Guest secret"]
    assert seen[2] == ["system", "Guest secret", "Model reply", "Guest follow-up"]
    assert seen[3] == ["system", "Owner secret", "Model reply", "Owner follow-up"]


@pytest.mark.parametrize(
    ("mode", "ha_default", "decision", "expected"),
    [
        (DEFAULT_CONTINUE_CONVERSATION, False, None, False),
        (DEFAULT_CONTINUE_CONVERSATION, True, None, True),
        (CONTINUE_CONVERSATION_ALWAYS, False, None, True),
        (CONTINUE_CONVERSATION_ALWAYS, True, None, True),
        (CONTINUE_CONVERSATION_CONDITIONAL, True, False, False),
        (CONTINUE_CONVERSATION_CONDITIONAL, False, True, True),
    ],
)
async def test_assist_continue_mode_reaches_final_conversation_result(
    monkeypatch, mode, ha_default, decision, expected
):
    entity, invoke, _, _ = _assist_fixture(monkeypatch)
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = mode
    reply = "Reply?" if ha_default else "Reply"

    async def model(log, **kwargs):
        assert kwargs["conditional_continue"] is (
            mode == CONTINUE_CONVERSATION_CONDITIONAL
        )
        log.continue_conversation = not ha_default
        log.content.append(
            conversation.AssistantContent(agent_id=entity.entity_id, content=reply)
        )
        return decision

    entity._async_handle_chat_log.side_effect = model
    result = await invoke()
    assert result.response.speech["plain"]["speech"] == reply
    assert result.continue_conversation is expected


async def test_assist_malformed_control_output_returns_error_without_listening(
    monkeypatch,
):
    """Adapter parse failures remain safe even if HA would keep listening."""
    from custom_components.extended_openai_conversation_responses.exceptions import (
        ParseArgumentsFailed,
    )

    entity, invoke, logs, _ = _assist_fixture(monkeypatch)
    entity.subentry.data[CONF_CONTINUE_CONVERSATION] = CONTINUE_CONVERSATION_CONDITIONAL

    async def invalid_finalizer(log, **kwargs):
        log.continue_conversation = True
        raise ParseArgumentsFailed('{"response":"Done","continue_conversation":"yes"}')

    entity._async_handle_chat_log.side_effect = invalid_finalizer
    result = await invoke()
    assert logs[0].continue_conversation is True
    assert result.response.error_code is intent.IntentResponseErrorCode.UNKNOWN
    assert result.continue_conversation is False


async def test_direct_assist_returns_consumed_rule_metadata(monkeypatch):
    """Direct callers receive the routing decision alongside the local response."""
    entity, invoke, _, _ = _assist_fixture(monkeypatch)
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(
        effective_options=MagicMock(return_value={})
    )
    evaluation = RuleEvaluation(
        match=RuleMatch(
            {"id": "scene", "name": "Set scene"},
            "set evening scene",
            False,
            100.0,
            slots={"scene": "evening"},
        ),
        consume=True,
        response="Evening scene set",
        successful=True,
    )
    monkeypatch.setattr(
        conversation_module,
        "async_evaluate_rule",
        AsyncMock(return_value=evaluation),
    )

    result, metadata = await invoke("set evening scene", direct=True)

    assert result.response.speech["plain"]["speech"] == "Evening scene set"
    assert metadata == {
        "handled_locally": True,
        "matched_rule": {"id": "scene", "name": "Set scene"},
        "captured_values": {"scene": "evening"},
    }


async def test_direct_assist_returns_local_intent_metadata(monkeypatch):
    """Direct local-intent responses identify the Home Assistant intent used."""
    _entity, invoke, _, _ = _assist_fixture(monkeypatch)
    local_response = intent.IntentResponse(language="en")
    local_response.async_set_speech("The kitchen light is on.")
    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(
            return_value=LocalIntentResult(
                response=local_response,
                intent_name="HassGetState",
            )
        ),
    )

    result, metadata = await invoke("is the kitchen light on", direct=True)

    assert result.response is local_response
    assert metadata == {
        "handled_locally": True,
        "matched_intent": "HassGetState",
    }


async def test_fresh_conversation_request_resets_owned_state_after_response(
    monkeypatch,
):
    """A model-requested reset is finalized after the current response completes."""
    entity, _, chat_log, _, process = _pipeline_fixture(monkeypatch)
    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )
    reset_context = AsyncMock()
    monkeypatch.setattr(
        conversation_module, "async_reset_conversation_context", reset_context
    )

    async def schedule_reset(*_args):
        conversation_module.request_fresh_conversation(
            "state-session", "memory-session"
        )
        chat_log.content.append(
            conversation.AssistantContent(
                agent_id=entity.entity_id,
                content="I will start fresh next time.",
            )
        )
        return conversation.ConversationResult(
            response=intent.IntentResponse(language="en"),
            conversation_id="conversation-1",
        )

    entity._async_handle_message_with_ha_tools = AsyncMock(side_effect=schedule_reset)

    await process()

    reset_context.assert_awaited_once_with(
        entity.hass,
        entity._continuity,
        "entry",
        "agent",
        continuity_key="device:kitchen",
        state_session_id="state-session",
        memory_session_id="memory-session",
        chat_session=SimpleNamespace(conversation_id=chat_log.conversation_id),
    )


async def test_archive_turn_with_empty_chat_log_records_empty_assistant_text(hass) -> None:
    """Archive recording remains best-effort when the provider produced no text."""
    record_turn = AsyncMock()
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity.hass = hass
    entity.entry = SimpleNamespace(entry_id="entry")
    entity.subentry = SimpleNamespace(subentry_id="agent", data={})
    entity._archive = SimpleNamespace(async_record_turn=record_turn)
    entity._effective_guest_policy = MagicMock(
        return_value=SimpleNamespace(archive_retention=True)
    )

    await entity._async_archive_turn(
        SimpleNamespace(session_id="session-1"),
        "run-1",
        SimpleNamespace(text="Hello"),
        SimpleNamespace(content=[]),
        successful=False,
    )

    record_turn.assert_awaited_once_with(
        "session-1",
        run_id="run-1",
        user_text="Hello",
        assistant_text="",
        successful=False,
    )


@pytest.mark.parametrize("initial_private", [False, True])
@pytest.mark.parametrize(
    "operations",
    [
        ("resume",),
        ("resume", "private"),
        ("private", "resume"),
        ("resume", "private", "resume"),
    ],
)
async def test_archive_privacy_transitions_do_not_save_the_current_private_turn(
    monkeypatch, initial_private, operations
):
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_ARCHIVE_ENABLED,
    )
    from custom_components.extended_openai_conversation_responses.conversation_archive import (
        ConversationArchive,
    )
    from tests.test_conversation_archive import FakeArchiveStorage

    entity, request, log, _, process = _pipeline_fixture(monkeypatch)
    entity.subentry.data[CONF_ARCHIVE_ENABLED] = True
    entity._usage = _UsageRecorder()
    storage = FakeArchiveStorage()
    archive = entity._archive = ConversationArchive(storage, "agent")
    await archive.async_initialize()
    scope = user_scope("alice", source="test")
    original = await archive.async_begin_session(
        "browser",
        scope,
        "conversation-1",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    if initial_private:
        await archive.async_make_private(original.session_id)
    entity._async_begin_archive_session.return_value = original
    final_ids = []

    async def handle(*_args, **_kwargs):
        for operation in operations:
            await entity._async_execute_archive_tool(operation, {})
        final_ids.append(_ACTIVE_TURN.get().archive[1])
        log.content.append(
            conversation.AssistantContent(agent_id="agent", content="Current answer")
        )
        return conversation.ConversationResult(
            response=intent.IntentResponse(language="en"),
            conversation_id="conversation-1",
        )

    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )
    entity._async_handle_message_with_ha_tools = AsyncMock(side_effect=handle)
    request.text = "Current private request"
    await process()
    should_save = not initial_private and "private" not in operations
    assert archive.stats()["turn_count"] == int(should_save)
    if not should_save:
        assert request.text not in str(storage.partitions)
        assert "Current answer" not in str(storage.partitions)
    # The next request owns a fresh privacy flag and follows the active session.
    active = archive._sessions[final_ids[0]]
    entity._async_begin_archive_session.return_value = active

    async def future(*_args, **_kwargs):
        log.content.append(
            conversation.AssistantContent(
                agent_id="agent", content="Future public answer"
            )
        )
        return conversation.ConversationResult(
            response=intent.IntentResponse(language="en"),
            conversation_id="conversation-1",
        )

    entity._async_handle_message_with_ha_tools = AsyncMock(side_effect=future)
    request.text = "Future public request"
    log.content.append(conversation.UserContent(content=request.text))
    await process()
    assert archive.stats()["turn_count"] == int(should_save) + int(
        active.retention_state == "retained"
    )

    if not should_save:
        assert "Current private request" not in str(storage.partitions)
        assert "Current answer" not in str(storage.partitions)


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("with_usage", [False, True])
async def test_broadcast_shortcut_uses_local_completion_and_never_retries(monkeypatch, failure, with_usage):
    from custom_components.extended_openai_conversation_responses import broadcast_command
    from homeassistant.exceptions import HomeAssistantError
    entity, user_input, chat_log, policy, process = _pipeline_fixture(monkeypatch, text="Broadcast Dinner")
    entity._effective_guest_policy = MagicMock(return_value=policy)
    manager = SimpleNamespace(enabled=True, builtin_voice_command=True, async_send=AsyncMock(side_effect=HomeAssistantError("admission failed") if failure else None))
    monkeypatch.setattr(broadcast_command, "async_get_intercom", AsyncMock(return_value=manager))
    local = AsyncMock(side_effect=AssertionError("shortcut must consume the request"))
    monkeypatch.setattr(conversation_module, "async_try_handle_local_intent", local)
    archive = SimpleNamespace(async_record_turn=AsyncMock())
    if with_usage:
        entity._usage = _UsageRecorder(successful=not failure)
        entity._usage.mark_current_run_failed = MagicMock()
        entity._archive = archive
        entity._async_begin_archive_session = AsyncMock(return_value=SimpleNamespace(session_id="archive-1"))
    result = await process()
    assert (result.response.error_code is not None) is failure
    assert manager.async_send.await_count == 1
    entity._async_handle_message_with_ha_tools.assert_not_awaited()
    local.assert_not_awaited()
    assert entity._continuity.async_record_success.await_count == int(not failure)
    if with_usage:
        archive.async_record_turn.assert_awaited_once()
    event = entity.hass.bus.async_fire.call_args.args[1]
    assert event["handled_locally"] is True
    assert event["status"] == ("error" if failure else "local")


@pytest.mark.parametrize("consume", [False, True])
async def test_request_rules_precede_broadcast_even_for_ai_handoff(monkeypatch, consume):
    entity, _, _, _, process = _pipeline_fixture(monkeypatch, text="Broadcast Dinner")
    entity._request_rules = object()
    entity._request_rule_runtime = _rule_runtime(effective_options=MagicMock(return_value={}))
    evaluation = RuleEvaluation(match=RuleMatch({"id":"rule", "name":"Broadcast rule"}, "Broadcast Dinner", False, 100.0), consume=consume, response="Rule handled")
    monkeypatch.setattr(conversation_module, "async_evaluate_rule", AsyncMock(return_value=evaluation))
    shortcut = AsyncMock(side_effect=AssertionError("a rule already owns this request"))
    monkeypatch.setattr(conversation_module, "async_try_broadcast_command", shortcut)
    entity._async_handle_message_with_ha_tools.return_value = conversation.ConversationResult(response=intent.IntentResponse(language="en"), conversation_id="conversation-1")
    await process()
    shortcut.assert_not_awaited()
    assert entity._async_handle_message_with_ha_tools.await_count == int(not consume)


async def test_broadcast_failure_after_queue_insertion_never_repeats_effect(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses import broadcast_command
    from custom_components.extended_openai_conversation_responses.intercom import IntercomManager
    from homeassistant.exceptions import HomeAssistantError
    entity, _, _, _, process = _pipeline_fixture(monkeypatch, text="Broadcast Dinner")
    manager = IntercomManager(hass)
    manager._enabled = True
    monkeypatch.setattr(manager, "resolve_targets", lambda **_: ["assist_satellite.kitchen"])
    hass.async_create_task.side_effect = HomeAssistantError("delivery worker unavailable")
    monkeypatch.setattr(broadcast_command, "async_get_intercom", AsyncMock(return_value=manager))
    send = AsyncMock(wraps=manager.async_send)
    manager.async_send = send
    result = await process()
    assert result.response.speech["plain"]["speech"] == "Broadcast queued."
    send.assert_awaited_once()
    [item] = manager.history()
    delivery = item["deliveries"]["assist_satellite.kitchen"]
    assert (delivery["status"], delivery["detail"]) == ("failed", "worker_unavailable")
    assert not manager.pending() and not manager._expiry_by_message
    hass.services.async_call.assert_not_awaited()
    entity._async_handle_message_with_ha_tools.assert_not_awaited()
    assert entity.hass.bus.async_fire.call_args.args[1]["handled_locally"] is True


async def test_resumed_mapped_voice_archive_keeps_live_private_marker_through_restore(
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_ARCHIVE_ENABLED,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    )
    from custom_components.extended_openai_conversation_responses.conversation_archive import (
        ConversationArchive,
    )
    from tests.test_conversation_archive import FakeArchiveStorage
    from tests.test_selective_restore_concurrency import RestoreHarness

    tx = RestoreHarness(monkeypatch)
    entity, request, log, _, process = _pipeline_fixture(monkeypatch)
    config = {
        CONF_ARCHIVE_ENABLED: True,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 1,
        CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_DEVICE,
        CONF_CONVERSATION_TIMEOUT_MINUTES: 15,
    }
    entity.subentry.data.update(config)
    request.context = Context()
    entity._usage = _UsageRecorder()
    scope = user_scope(
        "alice", source="device_mapping", device_id="assist_satellite.kitchen"
    )
    device_id = "kitchen-registry-id"
    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    agent_id = tx.subentry.subentry_id
    continuity = entity._continuity = ConversationContinuity(agent_id)
    resolution = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        device_id,
        None,
        15,
        native_authenticated=False,
    )
    log.conversation_id = resolution.conversation_id
    archive = entity._archive = ConversationArchive(FakeArchiveStorage(), agent_id)
    await archive.async_initialize()

    async def begin(key, archive_scope, conversation_id, *_args, **_kwargs):
        assert archive_scope.device_id == device_id
        return await archive.async_begin_session(
            key,
            archive_scope,
            conversation_id,
            archive_enabled=True,
            shared_archive_enabled=False,
            inactivity_minutes=1,
        )

    async def handle(*_args, **_kwargs):
        assert _ACTIVE_TURN.get().scope.device_id == scope.device_id
        for operation in ("private", "resume", "private"):
            result = await entity._async_execute_archive_tool(operation, {})
            assert "error" not in result, result
        return conversation.ConversationResult(
            response=intent.IntentResponse(language="en"),
            conversation_id=log.conversation_id,
        )

    entity._async_begin_archive_session.side_effect = begin
    entity._async_handle_message_with_ha_tools.side_effect = handle
    monkeypatch.setattr(
        conversation_module,
        "async_try_handle_local_intent",
        AsyncMock(return_value=None),
    )
    await process(
        turn_scope=scope, continuity=resolution, continuity_device_id=device_id
    )
    await continuity.async_release(resolution.key, resolution.claim_token)

    current = replace(
        tx.state,
        config=config,
        archive_sessions=list(archive._sessions.values()),
        archive_active=dict(archive._active),
    )
    target = replace(current, archive_sessions=[], archive_active=None)
    monkeypatch.setattr(restore_recovery, "_active_agent", lambda *_: entity)
    now += timedelta(minutes=2)
    verified = await restore_recovery._async_destination_archive_liveness(
        tx.hass, tx.entry.entry_id, agent_id, current, target
    )
    prepared = restore_recovery._with_destination_archive_privacy(
        target, current, agent_id, verified_live=verified
    )
    assert prepared.archive_active == current.archive_active
    [private] = prepared.archive_sessions
    assert private.retention_state == "private"
    assert private.source_device_id == device_id
