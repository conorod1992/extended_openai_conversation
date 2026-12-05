"""Cross-feature journeys through HA conversation and the real provider/tool loop."""

from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from openai.types.chat import ChatCompletionChunk

from custom_components.extended_openai_conversation_responses import continuity
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_CONTINUITY,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_POLICY_VERSION,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_MODE,
    CONF_REASONING_EFFORT,
    CONVERSATION_CONTINUITY_DEVICE,
    CONVERSATION_CONTINUITY_USER,
    GUEST_POLICY_VERSION,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GUEST_MODE_UNAVAILABLE,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    DEFAULT_MATCHING,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context
from homeassistant.util import dt as dt_util
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry


async def _agent(hass, *, title="Acceptance", **options):
    entry = _make_entry(
        title=title,
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: "chat_completions",
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_REASONING_EFFORT: "none",
            CONF_FUNCTION_TOOLS: [],
            **options,
        },
    )
    await _setup_entry(hass, entry)
    return conversation.async_get_agent(hass, entry.entry_id)


async def _say(hass, agent, text, conversation_id=None, *, device_id=None):
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=conversation_id,
        context=Context(),
        language="en",
        agent_id=agent.entry.entry_id,
        device_id=device_id,
    )


async def _converse_across_core_owner_boundary(hass, provider_requests, **kwargs):
    """Prove Core denied any foreign ID before retrying as a fresh native turn."""
    before = len(provider_requests)
    result = await conversation.async_converse(hass=hass, **kwargs)
    if result.response.error_code is not None:
        assert kwargs["conversation_id"] is not None
        assert result.response.as_dict()["speech"]["plain"]["speech"] == "Unauthorized"
        assert len(provider_requests) == before
        result = await conversation.async_converse(
            hass=hass, **{**kwargs, "conversation_id": None}
        )
    assert result.response.error_code is None
    return result


def _speech(result, *, successful=True):
    assert (result.response.error_code is None) == successful
    return result.response.as_dict()["speech"]["plain"]["speech"]


def _rule(action_type, action, *, match_type="equals", phrase="good night"):
    return {
        "name": "Acceptance rule",
        "enabled": True,
        "phrases": [phrase],
        "match_type": match_type,
        "action_type": action_type,
        "action": action,
        "matching_behavior": "defaults",
        "matching": dict(DEFAULT_MATCHING),
        "order": 0,
    }


def _action(entity_id):
    return {
        "domain": "light",
        "service": "turn_off",
        "target": {"entity_id": [entity_id]},
        "data": {},
    }


def _provider(monkeypatch, agent, replies):
    """Script only external transport; retain HA streaming and integration dispatch."""
    sent = []

    async def create(**kwargs):
        sent.append(deepcopy(kwargs))
        assert len(sent) <= len(replies), "Unexpected extra provider request"
        reply = replies[len(sent) - 1]
        delta = (
            {"content": reply} if isinstance(reply, str) else {"tool_calls": [reply]}
        )
        chunk = ChatCompletionChunk.model_validate(
            {
                "id": f"chat-{len(sent)}",
                "created": 0,
                "model": kwargs["model"],
                "object": "chat.completion.chunk",
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": "stop"
                        if isinstance(reply, str)
                        else "tool_calls",
                    }
                ],
            }
        )

        async def stream():
            yield chunk

        return stream()

    monkeypatch.setattr(agent._client.chat.completions, "create", create)
    return sent


async def test_consumed_rule_commits_local_exchange_and_continues_to_provider(
    hass,
    monkeypatch,
):
    agent = await _agent(
        hass, **{CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_DEVICE}
    )
    calls = []

    async def turn_off(call):
        calls.append(call)

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set("light.bedroom", "on")
    await agent._request_rules.async_create(
        _rule(
            "local_action",
            {
                "actions": [_action("light.bedroom")],
                "success_response": "The bedroom is ready for sleep.",
                "failure_response": "Could not prepare the bedroom.",
            },
        )
    )
    # Observe the real commit as well as HA history: same-ID history alone could
    # pass even if integration-owned continuity stopped recording local turns.
    record = AsyncMock(wraps=agent._continuity.async_record_success)
    monkeypatch.setattr(agent._continuity, "async_record_success", record)
    sent = _provider(monkeypatch, agent, ["Sleep well."])

    first = await _say(hass, agent, "good night", device_id="bedroom")
    assert _speech(first) == "The bedroom is ready for sleep."
    assert len(calls) == 1
    assert calls[0].data["entity_id"] == ["light.bedroom"]
    assert sent == []
    record.assert_awaited_once()
    key, claim, history = record.call_args.args
    assert key is not None and claim is not None
    assert [(item.role, item.content) for item in history[-2:]] == [
        ("user", "good night"),
        ("assistant", "The bedroom is ready for sleep."),
    ]

    # A separate Assist invocation supplies only the device identity; continuity
    # must resolve the previous session without the caller returning its ID.
    second = await _say(hass, agent, "What did you just do?", device_id="bedroom")
    assert second.conversation_id == first.conversation_id
    assert _speech(second) == "Sleep well."
    assert len(sent) == 1
    assert [(item["role"], item["content"]) for item in sent[0]["messages"][-3:]] == [
        ("user", "good night"),
        ("assistant", "The bedroom is ready for sleep."),
        ("user", "What did you just do?"),
    ]


async def test_local_rule_extends_managed_memory_selection_until_conversation_expires(
    hass, monkeypatch
):
    owner = await hass.auth.async_create_user(
        "Persistent memory owner", group_ids=["system-admin"]
    )
    context = Context(user_id=owner.id)
    agent = await _agent(
        hass,
        **{
            CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_USER,
            CONF_CONVERSATION_TIMEOUT_MINUTES: 5,
            CONF_MEMORY_MODE: "manual",
            CONF_MEMORY_AUTO_RETRIEVE_LIMIT: 1,
        },
    )
    for fact in ("Orchid code is LILACWITNESS.", "Bonsai code is AMBERWITNESS."):
        await agent._memory.async_add_record(owner.id, fact, "general", "explicit")

    async def turn_off(_call):
        pass

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set("light.bedroom", "on")
    await agent._request_rules.async_create(
        _rule(
            "local_action",
            {
                "actions": [_action("light.bedroom")],
                "success_response": "Bedroom ready.",
            },
        )
    )
    sent = _provider(monkeypatch, agent, ["First.", "Resumed.", "Fresh."])
    now = dt_util.utcnow()
    monkeypatch.setattr(continuity, "dt_util", SimpleNamespace(utcnow=lambda: now))

    async def say(text):
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=None,
            context=context,
            language="en",
            agent_id=agent.entity_id,
        )

    first = await say("What is my orchid code?")
    assert _speech(first) == "First."
    assert "LILACWITNESS" in str(sent[0]["messages"])
    assert "AMBERWITNESS" not in str(sent[0]["messages"])

    now += timedelta(minutes=3)
    local = await say("good night")
    assert local.conversation_id == first.conversation_id
    assert _speech(local) == "Bedroom ready."
    assert len(sent) == 1

    now += timedelta(minutes=3)
    resumed = await say("What is my bonsai code?")
    assert resumed.conversation_id == first.conversation_id
    assert _speech(resumed) == "Resumed."
    assert "LILACWITNESS" in str(sent[1]["messages"])
    assert "AMBERWITNESS" not in str(sent[1]["messages"])

    now += timedelta(minutes=6)
    fresh = await say("What is my bonsai code?")
    assert fresh.conversation_id != first.conversation_id
    assert _speech(fresh) == "Fresh."
    assert "LILACWITNESS" not in str(sent[2]["messages"])
    assert "AMBERWITNESS" in str(sent[2]["messages"])


async def test_request_only_route_reaches_transport_without_leaking(hass, monkeypatch):
    agent = await _agent(hass, max_function_calls_per_conversation=0)
    await agent._request_rules.async_create(
        _rule(
            "model_routing",
            {
                "model": "gpt-6-astra",
                "reasoning_effort": "xhigh",
                "scope": "request",
                "reset": False,
                "success_response": "Route selected",
            },
            match_type="starts_with",
            phrase="think deeply",
        )
    )
    sent = _provider(monkeypatch, agent, ["Considered.", "Normal answer."])

    first = await _say(hass, agent, "think deeply about this puzzle")
    assert _speech(first) == "Considered."
    assert len(sent) == 1
    assert sent[0]["model"] == "gpt-6-astra"
    assert sent[0]["reasoning_effort"] == "xhigh"
    assert sent[0]["messages"][-1]["content"] == "think deeply about this puzzle"

    second = await _say(hass, agent, "Now tell me a joke", first.conversation_id)
    assert second.conversation_id == first.conversation_id
    assert _speech(second) == "Normal answer."
    assert len(sent) == 2
    assert sent[1]["model"] == "gpt-5.6"
    assert sent[1]["reasoning_effort"] == "none"


async def test_on_demand_group_loads_in_tool_loop_and_is_conversation_scoped(
    hass,
    monkeypatch,
):
    tool = {
        "spec": {
            "name": "bedtime_status",
            "description": "Return the deterministic bedtime status.",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "value_template": "Ready for sleep"},
    }
    agent = await _agent(
        hass,
        **{
            CONF_FUNCTION_TOOLS: [tool],
            CONF_FUNCTION_GROUPS: [
                {
                    "id": "bedtime",
                    "name": "Bedtime",
                    "description": "Check bedtime readiness",
                    "loading_mode": "on_demand",
                    "functions": ["bedtime_status"],
                    "enabled": True,
                }
            ],
        },
    )
    sent = _provider(
        monkeypatch,
        agent,
        [
            {
                "index": 0,
                "id": "load-bedtime",
                "type": "function",
                "function": {
                    "name": "load_function_groups",
                    "arguments": '{"groups":["bedtime"]}',
                },
            },
            "Loaded.",
            "Still available.",
            "Fresh conversation.",
        ],
    )

    first = await _say(hass, agent, "Prepare bedtime tools")
    assert _speech(first) == "Loaded."
    assert len(sent) == 2

    def schemas(request):
        return {
            item["function"]["name"]: item["function"]
            for item in request.get("tools", [])
        }

    initial = schemas(sent[0])
    assert "bedtime_status" not in initial
    loader = initial["load_function_groups"]
    assert loader["parameters"]["properties"]["groups"]["items"]["enum"] == ["bedtime"]
    assert "Check bedtime readiness" in loader["description"]
    assert (
        schemas(sent[1])["bedtime_status"]["parameters"] == tool["spec"]["parameters"]
    )
    results = [item for item in sent[1]["messages"] if item["role"] == "tool"]
    assert len(results) == 1
    assert results[0]["tool_call_id"] == "load-bedtime"
    loader_result = json.loads(json.loads(results[0]["content"])["result"])
    assert loader_result["status"] == "success"
    assert loader_result["loaded"] == ["bedtime"]

    second = await _say(hass, agent, "Check again", first.conversation_id)
    assert second.conversation_id == first.conversation_id
    assert _speech(second) == "Still available."
    assert len(sent) == 3  # No second loader round needed.
    assert "bedtime_status" in schemas(sent[2])

    other = await _say(hass, agent, "Start another bedtime conversation")
    assert other.conversation_id != first.conversation_id
    assert _speech(other) == "Fresh conversation."
    assert len(sent) == 4
    assert "bedtime_status" not in schemas(sent[3])
    assert schemas(sent[3])["load_function_groups"] == loader
    assert not any(item["role"] == "tool" for item in sent[3]["messages"])


async def test_guest_rule_preflights_whole_sequence_and_returns_generic_denial(
    hass,
    monkeypatch,
):
    for entity_id in ("light.hall", "light.private_bedroom"):
        hass.states.async_set(entity_id, "on")
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    agent = await _agent(
        hass,
        **{
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
            CONF_GUEST_EXCLUDED_ENTITIES: ["light.private_bedroom"],
        },
    )
    calls = []

    async def turn_off(call):
        calls.append(call.data["entity_id"])

    hass.services.async_register("light", "turn_off", turn_off)
    await agent._request_rules.async_create(
        _rule(
            "local_action",
            {
                "actions": [_action("light.hall"), _action("light.private_bedroom")],
                "success_response": "Both lights are off.",
                "failure_response": "Private bedroom action failed.",
            },
        )
    )
    sent = _provider(monkeypatch, agent, [])

    owner = await _say(hass, agent, "good night")
    assert _speech(owner) == "Both lights are off."
    assert calls == [["light.hall"], ["light.private_bedroom"]]
    calls.clear()
    await agent._guest_mode.async_update_trusted(indefinite=True)

    guest = await _say(hass, agent, "good night")
    assert _speech(guest, successful=False) == GUEST_MODE_UNAVAILABLE
    assert calls == []  # Even the permitted first action must not execute.
    assert sent == []


@pytest.mark.parametrize(
    "domain", ["automation", "AUTOMATION", "ScEnE", "HOMEASSISTANT"]
)
@pytest.mark.parametrize("batch", [False, True])
async def test_guest_service_casing_cannot_dispatch_indirect_actions(
    hass, monkeypatch, domain, batch
):
    from custom_components.extended_openai_conversation_responses.built_in_functions import (
        BUILT_IN_FUNCTION_PRESETS,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_GUEST_FUNCTION_POLICY,
    )
    from tests.helpers import get_function_tool_from_yaml

    tool = (
        deepcopy(
            next(
                item["tool"]
                for item in BUILT_IN_FUNCTION_PRESETS
                if item["implementation"] == "execute_service"
            )
        )
        if batch
        else get_function_tool_from_yaml("legacy_execute_service_single.yaml")
    )
    effects = []

    async def apply(call):
        effects.append(call)

    for registered in ("automation", "scene"):
        hass.services.async_register(registered, "turn_on", apply)
    hass.states.async_set("scene.owner", "scening")
    async_expose_entity(hass, "conversation", "scene.owner", True)
    agent = await _agent(
        hass,
        **{
            CONF_FUNCTION_TOOLS: [tool],
            CONF_GUEST_FUNCTION_POLICY: "on",
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        },
    )
    await agent._guest_mode.async_update_trusted(indefinite=True)
    args = {
        "domain": domain,
        "service": "TURN_ON",
        "service_data": {"entity_id": "scene.owner"},
    }
    sent = _provider(
        monkeypatch,
        agent,
        [
            {
                "index": 0,
                "id": "guest-case",
                "type": "function",
                "function": {
                    "name": tool["spec"]["name"],
                    "arguments": json.dumps(
                        {"list": [args], "timing": {"mode": "now"}} if batch else args
                    ),
                },
            },
            "Denied safely.",
        ],
    )
    result = await _say(hass, agent, "Perform the action")
    assert _speech(result) == "Denied safely."
    assert not effects
    assert len(sent) == 2
    assert "guest_mode" in json.dumps(sent[-1]["messages"])


@pytest.mark.parametrize("initial_private", [False, True])
@pytest.mark.parametrize(
    "operations",
    [
        ("resume_saving",),
        ("resume_saving", "private"),
        ("private", "resume_saving"),
        ("resume_saving", "private", "resume_saving"),
    ],
)
async def test_public_archive_privacy_transition_does_not_retain_private_turn(
    hass, monkeypatch, initial_private, operations
):
    from pytest_homeassistant_custom_component.common import MockUser

    user = MockUser(id="archive-owner").add_to_hass(hass)
    agent = await _agent(hass, archive_enabled=True)

    async def say(text, conversation_id=None):
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=conversation_id,
            context=Context(user_id=user.id),
            language="en",
            agent_id=agent.entry.entry_id,
        )

    seed_replies = []
    if initial_private:
        seed_replies.append(
            {
                "index": 0,
                "id": "seed-private",
                "type": "function",
                "function": {"name": "conversation_private", "arguments": "{}"},
            }
        )
    seed_replies.append("Seed answer")
    _provider(monkeypatch, agent, seed_replies)
    first = await say("Seed request")
    assert _speech(first) == "Seed answer"
    replies = [
        {
            "index": 0,
            "id": f"privacy-{i}",
            "type": "function",
            "function": {"name": "conversation_" + operation, "arguments": "{}"},
        }
        for i, operation in enumerate(operations)
    ]
    replies.append("Sensitive current answer")
    _provider(monkeypatch, agent, replies)
    second = await say("Sensitive current request", first.conversation_id)
    assert _speech(second) == "Sensitive current answer"
    exported = await agent._archive.async_backup_data()
    serialized = json.dumps(exported)
    should_retain = not initial_private and "private" not in operations
    assert ("Sensitive current request" in serialized) is should_retain
    assert ("Sensitive current answer" in serialized) is should_retain
    _provider(monkeypatch, agent, ["Future answer"])
    third = await say("Future request", second.conversation_id)
    assert _speech(third) == "Future answer"
    serialized = json.dumps(await agent._archive.async_backup_data())
    assert ("Future request" in serialized) is (operations[-1] == "resume_saving")
    if not should_retain:
        assert "Sensitive current request" not in serialized
        assert "Sensitive current answer" not in serialized
