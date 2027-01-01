"""Memory acceptance through Home Assistant and the real OpenAI SDK wire."""

from __future__ import annotations

from datetime import timedelta
import json
from typing import Any

import pytest

from custom_components.extended_openai_conversation_responses import (
    continuity as continuity_module,
    conversation as conversation_module,
    memory as memory_module,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_CONTINUITY,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_MODE,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_SHARED_MEMORY_MODE,
    CONF_TEMPORARY_MEMORY,
    CONF_VOICE_SCOPE_POLICY,
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
    MEMORY_MODE_MANUAL,
    MEMORY_RETRIEVAL_HYBRID,
    SHARED_MEMORY_EXPLICIT,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.debug import (
    get_debug_manager,
    request_debug_trace,
)
from custom_components.extended_openai_conversation_responses.memory import memory_revision
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    MAX_INJECT_RECORDS,
    TemporaryMemoryRecord,
)
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockUser
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
)

_USER_ID = "memory-provider-wire-user"
_FOREIGN_USER_ID = "memory-provider-wire-foreign"
_TEMP_SCOPE = f"user:{_USER_ID}"
_FOREIGN_TEMP_SCOPE = f"user:{_FOREIGN_USER_ID}"
_TOOL_CALL_ID = "call-memory-provider-wire"
_NEW_MEMORY = "The user's project codename is lattice-quartz."


def _chat_sse_memory_upsert() -> bytes:
    """Return one real Chat Completions function-call stream for memory_upsert."""
    chunk = {
        "id": "chatcmpl-memory-provider-wire-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": _TOOL_CALL_ID,
                            "type": "function",
                            "function": {
                                "name": "memory_upsert",
                                "arguments": json.dumps(
                                    {
                                        "content": _NEW_MEMORY,
                                        "category": "projects",
                                        "source": "explicit",
                                        "intent": "user_request",
                                    },
                                    separators=(",", ":"),
                                ),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


async def _memory_agent(
    hass: HomeAssistant, api_mode: str, *, shared_mode: str | None = None,
    memory_mode: str = MEMORY_MODE_MANUAL,
    voice_scope: str | None = None,
    hybrid: bool = False,
    continuity: str = CONVERSATION_CONTINUITY_USER,
):
    """Load a genuine conversation agent with both Memory systems enabled."""
    options = {
        CONF_API_MODE: api_mode,
        CONF_CHAT_MODEL: "gpt-5.6",
        CONF_CONVERSATION_CONTINUITY: continuity,
        CONF_MEMORY_MODE: memory_mode,
        CONF_MEMORY_AUTO_RETRIEVE_LIMIT: 3,
        CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
    }
    if hybrid:
        options[CONF_MEMORY_RETRIEVAL_MODE] = MEMORY_RETRIEVAL_HYBRID
    if shared_mode is not None:
        options[CONF_SHARED_MEMORY_MODE] = shared_mode
    if voice_scope is not None:
        options[CONF_VOICE_SCOPE_POLICY] = voice_scope
    entry = _make_entry(
        "Memory Provider Wire",
        include_ai_task=False,
        conversation_options=options,
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    assert agent._memory is not None
    assert agent._temporary_memory is not None
    return entry, agent


async def _say(
    hass: HomeAssistant,
    agent: Any,
    text: str,
    *,
    conversation_id: str | None = None,
) -> conversation.ConversationResult:
    """Enter through Home Assistant's public conversation API as the test user."""
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=conversation_id,
        context=Context(user_id=_USER_ID),
        language="en",
        agent_id=agent.entry.entry_id,
    )


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("component", [True, "1.0", 1.0])
async def test_embedding_wire_validates_before_sdk_numeric_coercion(
    hass, monkeypatch, api_mode, component
):
    _, agent = await _memory_agent(hass, api_mode)
    get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id).configure(
        enabled=True
    )
    body = {
        "object": "list",
        "data": [{"object": "embedding", "index": 0, "embedding": [component, 1.0]}],
        "model": "embedding-test",
        "usage": {"prompt_tokens": 1, "total_tokens": 1},
    }
    wire = _install_wire(monkeypatch, agent, [(200, body)])
    valid = type(component) is float
    with request_debug_trace(agent, {"text": "query"}, None) as trace:
        if valid:
            batch = await agent._async_create_embeddings(["query"], model="embedding-test")
            assert batch.vectors == [[1.0, 1.0]]
        else:
            with pytest.raises(ValueError, match="real numbers"):
                await agent._async_create_embeddings(["query"], model="embedding-test")
    (usage,) = agent._usage.requests
    (debug,) = trace.provider_requests
    assert usage.successful is debug.successful is valid
    assert usage.total_tokens == debug.usage["total_tokens"] == 1
    assert len(wire.requests) == 1
    assert wire.requests[0]["path"].endswith("/embeddings")


def _request_text(body: dict[str, Any]) -> str:
    """Flatten the SDK-serialized request only for inclusion/exclusion assertions."""
    return json.dumps(body, ensure_ascii=False)


def _memory_tool_result(
    body: dict[str, Any], api_mode: str = API_MODE_CHAT_COMPLETIONS
) -> dict[str, Any]:
    """Decode the production Memory tool result from the second provider request."""
    if api_mode == API_MODE_RESPONSES:
        output = next(
            item["output"]
            for item in body["input"]
            if item.get("type") == "function_call_output"
            and item.get("call_id") == _TOOL_CALL_ID
        )
        return json.loads(json.loads(output)["result"])
    tool_message = next(
        item
        for item in body["messages"]
        if item.get("role") == "tool" and item.get("tool_call_id") == _TOOL_CALL_ID
    )
    outer = json.loads(tool_message["content"])
    return json.loads(outer["result"])


async def _seed_memories(agent: Any) -> None:
    """Create relevant, irrelevant and differently-owned durable facts."""
    assert agent._memory is not None
    await agent._memory.async_add(
        _USER_ID,
        "The user's calibration token is cobalt-zebra.",
        "preferences",
        "explicit",
    )
    await agent._memory.async_add(
        _USER_ID,
        "The user's favourite soup is minestrone.",
        "food",
        "explicit",
    )
    await agent._memory.async_add(
        _FOREIGN_USER_ID,
        "The user's calibration token is amber-lynx.",
        "preferences",
        "explicit",
    )


async def _seed_temporary_memories(agent: Any) -> None:
    """Create one active owned fact plus expired and foreign exclusions."""
    temporary = agent._temporary_memory
    assert temporary is not None
    now = dt_util.utcnow()
    await temporary.async_add(
        _TEMP_SCOPE,
        "Temporary owned marker is active-saffron.",
        (now + timedelta(hours=1)).isoformat(),
        "acceptance",
        owner_scope_id=_TEMP_SCOPE,
    )
    await temporary.async_add(
        _FOREIGN_TEMP_SCOPE,
        "Temporary foreign marker is foreign-violet.",
        (now + timedelta(hours=1)).isoformat(),
        "acceptance",
        owner_scope_id=_FOREIGN_TEMP_SCOPE,
    )
    expired = TemporaryMemoryRecord(
        memory_id="expired-memory-provider-wire",
        scope_id=_TEMP_SCOPE,
        content="Temporary expired marker is expired-crimson.",
        category="acceptance",
        source="automatic",
        expires_at=(now - timedelta(minutes=1)).isoformat(),
        created_at=(now - timedelta(hours=1)).isoformat(),
        updated_at=(now - timedelta(hours=1)).isoformat(),
        owner_scope_id=_TEMP_SCOPE,
    )
    # Normal production writes reject a past expiry. Seed only that impossible state
    # directly so the request still exercises production prune/filter/inject behavior.
    async with temporary._lock:
        temporary._records[expired.memory_id] = expired


async def _fresh_agent_from_durable_memory(hass: HomeAssistant, entry: Any) -> Any:
    """Cross a restart-like boundary while retaining only durable Memory storage."""
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    hass.data.pop(memory_module._MEMORY_MANAGERS, None)
    hass.data.pop(continuity_module._MANAGERS, None)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    assert agent._memory is not None
    return agent


async def test_chat_memory_crosses_provider_tool_and_durable_retrieval_boundaries(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    """Memory retrieval, model write, tool replay and restart retrieval stay joined."""
    MockUser(id=_USER_ID, name="Memory Provider Wire User", is_owner=True).add_to_hass(
        hass
    )
    entry, agent = await _memory_agent(hass, API_MODE_CHAT_COMPLETIONS)
    await _seed_memories(agent)
    await _seed_temporary_memories(agent)

    # Pinpoint the temporary-memory seam without bypassing production retrieval.
    # The snapshot proves the fixture is visible under the intended scope while
    # leaving the deliberately expired record in place for the real request to prune.
    seeded_active = await agent._temporary_memory.async_active_snapshot(
        _TEMP_SCOPE, owner_scope_id=_TEMP_SCOPE
    )
    assert [item.content for item in seeded_active] == [
        "Temporary owned marker is active-saffron."
    ]
    runtime_scopes: list[str | None] = []
    retrieved_temporary: list[list[str]] = []
    original_retrieve_temporary = agent._async_retrieve_temporary_memories

    async def _capture_temporary_retrieval() -> list[TemporaryMemoryRecord]:
        runtime_scopes.append(conversation_module._ACTIVE_TURN.get().temporary_scope)
        records = await original_retrieve_temporary()
        retrieved_temporary.append([item.content for item in records])
        return records

    monkeypatch.setattr(
        agent, "_async_retrieve_temporary_memories", _capture_temporary_retrieval
    )

    wire = _install_wire(
        monkeypatch,
        agent,
        [_chat_sse_memory_upsert(), _chat_sse_text("I remembered the project codename.")],
    )
    result = await _say(
        hass,
        agent,
        "What is my calibration token? Remember that my project codename is lattice-quartz.",
    )

    assert runtime_scopes == [_TEMP_SCOPE]
    assert retrieved_temporary == [["Temporary owned marker is active-saffron."]]
    assert _speech(result) == "I remembered the project codename."
    assert [request["path"] for request in wire.requests] == [
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    first_request = _request_text(wire.requests[0]["body"])
    assert "cobalt-zebra" in first_request
    assert "minestrone" not in first_request
    assert "amber-lynx" not in first_request
    assert "active-saffron" in first_request
    assert "expired-crimson" not in first_request
    assert "foreign-violet" not in first_request
    assert any(
        tool["function"]["name"] == "memory_upsert"
        for tool in wire.requests[0]["body"]["tools"]
    )

    tool_result = _memory_tool_result(wire.requests[1]["body"])
    assert tool_result["status"] == "created"
    assert tool_result["memory"]["content"] == _NEW_MEMORY

    # Discard both the live manager and its continuity bundle. The next manager must
    # reconstruct the provider-written fact from Home Assistant's durable Store.
    reloaded_agent = await _fresh_agent_from_durable_memory(hass, entry)
    stored = await reloaded_agent._memory.async_search(
        _USER_ID, "lattice-quartz project codename"
    )
    assert [item.content for item in stored] == [_NEW_MEMORY]

    later_wire = _install_wire(
        monkeypatch,
        reloaded_agent,
        [_chat_sse_text("Your project codename is lattice-quartz.")],
    )
    later = await _say(hass, reloaded_agent, "What is my project codename?")

    assert _speech(later) == "Your project codename is lattice-quartz."
    assert len(later_wire.requests) == 1
    later_request = _request_text(later_wire.requests[0]["body"])
    assert "lattice-quartz" in later_request
    assert "amber-lynx" not in later_request


async def test_responses_memory_prompt_injection_uses_real_sdk_wire(
    hass: HomeAssistant, monkeypatch: Any
) -> None:
    """Spot-check the same owned retrieval contract through the Responses API."""
    MockUser(id=_USER_ID, name="Memory Responses User", is_owner=True).add_to_hass(hass)
    _entry, agent = await _memory_agent(hass, API_MODE_RESPONSES)
    await _seed_memories(agent)

    wire = _install_wire(
        monkeypatch,
        agent,
        [_responses_sse_text("Your calibration token is cobalt-zebra.")],
    )
    result = await _say(hass, agent, "What is my calibration token?")

    assert _speech(result) == "Your calibration token is cobalt-zebra."
    assert [request["path"] for request in wire.requests] == ["/v1/responses"]
    request = _request_text(wire.requests[0]["body"])
    assert "cobalt-zebra" in request
    assert "minestrone" not in request
    assert "amber-lynx" not in request


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_memory_search_with_only_query_remains_optional_on_provider_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Check the SDK wire and backend dispatch without synthetic null arguments."""
    MockUser(id=_USER_ID, name="Optional Memory Wire User", is_owner=True).add_to_hass(
        hass
    )
    _, agent = await _memory_agent(hass, api_mode)
    await agent._memory.async_add(
        _USER_ID,
        "The lounge heating target is 19 C.",
        "heating",
        "explicit",
    )
    minimal = {"query": "lounge"}
    first = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "memory_search", minimal)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "memory_search", minimal)
    )
    final = (
        _chat_sse_text("The lounge target is 19 C.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("The lounge target is 19 C.")
    )
    wire = _install_wire(monkeypatch, agent, [first, final])
    result = await _say(hass, agent, "Find my lounge settings.")

    assert _speech(result) == "The lounge target is 19 C."
    assert len(wire.requests) == 2
    request_tools = [
        tool if api_mode == API_MODE_RESPONSES else tool["function"]
        for tool in wire.requests[0]["body"]["tools"]
    ]
    memory_search = next(
        tool for tool in request_tools if tool["name"] == "memory_search"
    )
    if api_mode == API_MODE_RESPONSES:
        assert memory_search["strict"] is False
    else:
        assert "strict" not in memory_search
    assert memory_search["parameters"]["required"] == ["query"]
    fields = memory_search["parameters"]["properties"]
    assert "Omit ranking on the first page" in fields["ranking"]["description"]
    assert "next_offset" in fields["ranking"]["description"]
    assert "only when continuing a hybrid page" in fields["ranking_revision"]["description"]
    returned = _memory_tool_result(wire.requests[1]["body"], api_mode)
    assert [item["content"] for item in returned["memories"]] == [
        "The lounge heating target is 19 C."
    ]


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_temporary_memory_search_reaches_beyond_injection_on_provider_wire(
    hass, monkeypatch, api_mode
):
    MockUser(id=_USER_ID, name="Temporary Memory Wire User", is_owner=True).add_to_hass(hass)
    _, agent = await _memory_agent(hass, api_mode)
    temporary = agent._temporary_memory
    expiry = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    await temporary.async_add_owned(_TEMP_SCOPE, "Orchid label is forest-green", expiry)
    for index in range(MAX_INJECT_RECORDS):
        await temporary.async_add_owned(_TEMP_SCOPE, f"Recent note {index}", expiry)
    await temporary.async_add_owned(_FOREIGN_TEMP_SCOPE, "Orchid label is winter-white", expiry)

    arguments = {"query": "orchid"}
    first = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "temporary_memory_search", arguments)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "temporary_memory_search", arguments)
    )
    final = (
        _chat_sse_text("The label is forest-green.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("The label is forest-green.")
    )
    wire = _install_wire(monkeypatch, agent, [first, final])
    assert _speech(await _say(hass, agent, "What color is my orchid label?")) == "The label is forest-green."
    assert "forest-green" not in json.dumps(wire.requests[0]["body"])
    returned = _memory_tool_result(wire.requests[1]["body"], api_mode)
    assert [item["content"] for item in returned["memories"]] == ["Orchid label is forest-green"]
    assert "updated_at" in returned["memories"][0]


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("tool_search", [False, True], ids=["automatic", "tool"])
@pytest.mark.parametrize(
    "reminder",
    [
        "short", "padded", "paired-framing", "last-time-prefix",
        "jog-prefix", "jog-suffix", "recall-prefix", "recall-suffix",
        "jog-bare-prefix", "jog-comma-suffix",
        "recall-bare-prefix", "recall-comma-suffix",
        "retained-reminder",
        "punctuated-reminder",
    ],
)
async def test_reminder_request_preserves_memory_recall_on_provider_wire(
    hass: HomeAssistant,
    monkeypatch: Any,
    api_mode: str,
    tool_search: bool,
    reminder: str,
) -> None:
    """Recall finds the authored fact even with a standalone reminder request."""
    MockUser(id=_USER_ID, name="Memory Recall Wire User", is_owner=True).add_to_hass(
        hass
    )
    _, agent = await _memory_agent(hass, api_mode)
    fact = "The Selene indigo laboratory envelope is in the locked lower drawer."
    query = "Where is the Selene indigo laboratory envelope?"
    answer = "It's in the locked lower drawer."
    if reminder in {"paired-framing", "last-time-prefix"}:
        fact = "The Avery violet station badge is in the locked lower drawer."
        query = "Where is the Avery violet station badge?"
        if reminder == "paired-framing":
            query = (
                "When you have a moment, could you help me think back to this? "
                f"{query} Could you tell me what you remember about that?"
            )
        else:
            query = f"Can you remind me what we went over the last time we spoke? {query}"
        for distractor in (
            "Avery collects violet pigments.",
            "The station sells day passes.",
            "Observatory visitor badges are yellow.",
        ):
            await agent._memory.async_add(_USER_ID, distractor, "general", "explicit")
    elif reminder == "padded":
        query += " I would appreciate a quick reminder of something from before."
    elif reminder == "punctuated-reminder":
        fact = "The spare garage keys are in the kitchen drawer."
        answer = "They're in the kitchen drawer."
        query = (
            "Where are the spare garage keys? "
            "Can you help me recall what we said about this before?!"
        )
    elif reminder == "retained-reminder":
        fact = "Avery amber harbor permit: cedar cabinet, locker 44."
        query = (
            "Let me ask again about something I would like to remember. "
            "Where is the Avery amber harbor permit? "
            "I would appreciate a reminder, thank you."
        )
        await agent._memory.async_add(
            _USER_ID, "Avery: permit calendar inventory.", "general", "explicit"
        )
    elif reminder != "short":
        kind, position = reminder.split("-", 1)
        clause = {
            "jog": "Could you jog my memory and help me think of what we discussed?",
            "recall": "Can you help me recall what we said about this before?",
        }[kind]
        if position == "bare-prefix":
            clause = clause.removesuffix("?")
        if position.endswith("prefix"):
            query = f"{clause} {query}"
        elif position == "comma-suffix":
            query = f"{query.removesuffix('?')}, {clause}"
        else:
            query = f"{query} {clause}"
    await agent._memory.async_add(_USER_ID, fact, "general", "explicit")
    text_reply, tool_reply = (
        (_chat_sse_text, _chat_sse_tool_call)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else (_responses_sse_text, _responses_sse_tool_call)
    )
    final = text_reply(answer)
    if tool_search:
        first = tool_reply(_TOOL_CALL_ID, "memory_search", {"query": query})
        wire = _install_wire(monkeypatch, agent, [first, final])
        result = await _say(hass, agent, "Find my saved records.")
        assert _speech(result) == answer
        first_request, second_request = wire.requests
        assert fact not in _request_text(first_request["body"])
        returned = _memory_tool_result(second_request["body"], api_mode)
        assert [item["content"] for item in returned["memories"]] == [fact]
    else:
        wire = _install_wire(monkeypatch, agent, [final])
        result = await _say(hass, agent, query)
        assert _speech(result) == answer
        (request,) = wire.requests
        assert fact in _request_text(request["body"])


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_model_upsert_conflict_has_no_write_and_exposes_revision_on_real_sdk_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Both provider APIs receive the actual versioned tool contract and conflict."""
    MockUser(id=_USER_ID, name="Memory Conflict Wire User", is_owner=True).add_to_hass(
        hass
    )
    _, agent = await _memory_agent(hass, api_mode)
    created = await agent._memory.async_add(
        _USER_ID,
        "The lounge heating target is 19 C.",
        "heating",
        "explicit",
        key="heating.lounge.target",
    )
    original_id = created["memory"]["memory_id"]
    original = (await agent._memory.async_list(_USER_ID))[0]
    revision = memory_revision(original)

    proposed = {
        "content": "The lounge heating target is 21 C.",
        "category": "heating",
        "source": "explicit",
        "intent": "user_request",
        "key": "heating.lounge.target",
    }
    first = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "memory_upsert", proposed)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "memory_upsert", proposed)
    )
    final = (
        _chat_sse_text("The existing memory needs review.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("The existing memory needs review.")
    )
    wire = _install_wire(monkeypatch, agent, [first, final])
    result = await _say(hass, agent, "Remember: change the lounge target to 21 C.")

    assert _speech(result) == "The existing memory needs review."
    assert len(wire.requests) == 2
    request = wire.requests[0]["body"]
    if api_mode == API_MODE_CHAT_COMPLETIONS:
        schemas = {
            item["function"]["name"]: item["function"]["parameters"]
            for item in request["tools"]
        }
    else:
        schemas = {item["name"]: item["parameters"] for item in request["tools"]}
    assert "expected_revision" in schemas["memory_update"]["required"]
    assert schemas["memory_delete"]["required"] == ["targets"]
    assert schemas["memory_delete"]["properties"]["targets"]["items"]["required"] == [
        "memory_id", "expected_revision"
    ]
    descriptions = (
        {item["function"]["name"]: item["function"]["description"] for item in request["tools"]}
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else {item["name"]: item["description"] for item in request["tools"]}
    )
    assert "needs_resolution" in descriptions["memory_upsert"]
    assert "not proof" in descriptions["memory_search"]
    assert "facts for answers" in descriptions["memory_search"]
    assert "revision" in descriptions["memory_update"]
    assert "intent=user_request" in descriptions["memory_update"]
    assert "intent=user_request" in descriptions["memory_delete"]
    assert "Confirm before broad deletion" in descriptions["memory_delete"]
    assert "Confirm before broad deletion" in _request_text(request)
    assert "Opening retrieval is fixed" in _request_text(request)
    assert "use memory_search for later context" in _request_text(request)
    assert "memory_add" not in descriptions
    tool_round_trip = json.dumps(wire.requests[1]["body"], ensure_ascii=False)
    assert "needs_resolution" in tool_round_trip
    assert revision in tool_round_trip
    assert original_id in tool_round_trip
    assert "The lounge heating target is 19 C." in tool_round_trip

    after = await agent._memory.async_list(_USER_ID)
    assert len(after) == 1 and after[0] == original
    assert memory_revision(after[0]) == revision



@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_model_selected_inferred_revision_update_persists_through_provider_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Controlled model action: both APIs may correct exactly one inferred fact."""
    MockUser(id=_USER_ID, name="Memory Revision Wire User", is_owner=True).add_to_hass(hass)
    _, agent = await _memory_agent(hass, api_mode)
    await agent._memory.async_add(
        _USER_ID, "The lounge heating target is 19 C.", "heating",
        "implicit", key="heating.lounge.target",
    )
    original = (await agent._memory.async_list(_USER_ID))[0]
    revision = memory_revision(original)
    proposed = {
        "memory_id": original.memory_id,
        "expected_revision": revision,
        "intent": "user_request",
        "content": "The lounge heating target is 21 C.",
    }
    first = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "memory_update", proposed)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "memory_update", proposed)
    )
    final = (
        _chat_sse_text("The lounge target was updated.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("The lounge target was updated.")
    )
    wire = _install_wire(monkeypatch, agent, [first, final])
    result = await _say(hass, agent, "Correct my lounge target from 19 C to 21 C.")
    assert _speech(result) == "The lounge target was updated."
    assert len(wire.requests) == 2
    assert revision in _request_text(wire.requests[0]["body"])
    published = _request_text(wire.requests[1]["body"])
    assert "updated" in published
    refreshed = (await agent._memory.async_list(_USER_ID))[0]
    assert refreshed.memory_id == original.memory_id
    assert refreshed.content == "The lounge heating target is 21 C."
    assert memory_revision(refreshed) != revision


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_related_model_proposals_can_coexist_on_both_provider_wires(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """A semantic overlap is not a backend veto for a different canonical key."""
    MockUser(id=_USER_ID, name="Memory Coexist Wire User", is_owner=True).add_to_hass(
        hass
    )
    _, agent = await _memory_agent(hass, api_mode)
    await agent._memory.async_add(
        _USER_ID, "Oscar likes chicken.", "pets", "explicit",
        subject="Oscar", key="oscar.food.chicken",
    )
    before = (await agent._memory.async_list(_USER_ID))[0]
    first = (
        _chat_sse_tool_call(
            _TOOL_CALL_ID, "memory_upsert",
            {
                "content": "Oscar likes beef.",
                "category": "pets",
                "source": "explicit",
                "intent": "user_request",
                "subject": "Oscar",
                "key": "oscar.food.beef",
            },
        )
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(
            _TOOL_CALL_ID, "memory_upsert",
            {
                "content": "Oscar likes beef.",
                "category": "pets",
                "source": "explicit",
                "intent": "user_request",
                "subject": "Oscar",
                "key": "oscar.food.beef",
            },
        )
    )
    final = (
        _chat_sse_text("Saved Oscar's additional food preference.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("Saved Oscar's additional food preference.")
    )
    wire = _install_wire(monkeypatch, agent, [first, final])
    response = await _say(hass, agent, "Remember that Oscar also likes beef.")

    assert _speech(response) == "Saved Oscar's additional food preference."
    assert len(wire.requests) == 2
    tool_return = _request_text(wire.requests[1]["body"])
    assert "created" in tool_return
    assert "Oscar likes beef." in tool_return
    records = await agent._memory.async_list(_USER_ID)
    assert len(records) == 2
    assert any(record == before for record in records)
    assert {record.content for record in records} == {
        "Oscar likes chicken.", "Oscar likes beef."
    }


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_direct_explicit_correction_is_authorized_on_actual_provider_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Scripted model interpretation admits a requested correction on either API."""
    MockUser(id=_USER_ID, name="Explicit Correction Wire User", is_owner=True).add_to_hass(hass)
    _, agent = await _memory_agent(hass, api_mode)
    await agent._memory.async_add(
        _USER_ID, "The lounge heating target is 19 C.", "heating",
        "explicit", key="heating.lounge.target",
    )
    original = (await agent._memory.async_list(_USER_ID))[0]
    revision = memory_revision(original)
    args = {
        "memory_id": original.memory_id,
        "expected_revision": revision,
        "intent": "user_request",
        "content": "The lounge heating target is 21 C.",
    }
    call = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "memory_update", args)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "memory_update", args)
    )
    final = (
        _chat_sse_text("Corrected the stored lounge target.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("Corrected the stored lounge target.")
    )
    wire = _install_wire(monkeypatch, agent, [call, final])
    reply = await _say(
        hass, agent, "Update your memory: the lounge target is 21 C."
    )
    assert _speech(reply) == "Corrected the stored lounge target."
    assert len(wire.requests) == 2
    assert revision in _request_text(wire.requests[0]["body"])
    updated = (await agent._memory.async_list(_USER_ID))[0]
    assert updated.memory_id == original.memory_id
    assert updated.content == "The lounge heating target is 21 C."
    assert updated.source == "explicit"
    assert memory_revision(updated) != revision


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_direct_household_save_works_in_shared_explicit_mode_on_provider_wire(
    hass: HomeAssistant, monkeypatch: Any, api_mode: str
) -> None:
    """Only the user's explicit household request admits a shared write."""
    MockUser(id=_USER_ID, name="Shared Explicit Wire User", is_owner=True).add_to_hass(hass)
    _, agent = await _memory_agent(
        hass, api_mode, shared_mode=SHARED_MEMORY_EXPLICIT
    )
    args = {
        "content": "The pantry shelves are green.",
        "category": "household",
        "source": "explicit",
        "intent": "user_request",
        "scope": "household",
    }
    call = (
        _chat_sse_tool_call(_TOOL_CALL_ID, "memory_upsert", args)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_tool_call(_TOOL_CALL_ID, "memory_upsert", args)
    )
    final = (
        _chat_sse_text("Stored the household pantry note.")
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else _responses_sse_text("Stored the household pantry note.")
    )
    wire = _install_wire(monkeypatch, agent, [call, final])
    reply = await _say(
        hass, agent, "Please remember for the household that the pantry shelves are green."
    )
    assert _speech(reply) == "Stored the household pantry note."
    assert len(wire.requests) == 2
    stored = await agent._memory.async_list("shared:household")
    assert len(stored) == 1
    assert stored[0].content == "The pantry shelves are green."
    assert stored[0].source == "explicit"
    assert await agent._memory.async_list(_USER_ID) == []


@pytest.mark.parametrize("api_mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("hybrid", [False, True])
async def test_short_memory_topic_reaches_only_the_owners_provider_requests(
    hass, monkeypatch, api_mode, hybrid
):
    """Check automatic prompts and actual memory_search results on fresh turns."""
    from uuid import uuid4

    from custom_components.extended_openai_conversation_responses.memory import (
        EmbeddingBatch,
    )

    MockUser(id=_USER_ID, is_owner=True).add_to_hass(hass)
    _, agent = await _memory_agent(
        hass, api_mode, hybrid=hybrid, continuity=CONVERSATION_CONTINUITY_HA_DEFAULT
    )
    fact = "The spare key is under the blue flowerpot"
    private = "The spare key is in the private red box"
    await agent._memory.async_add(_USER_ID, fact, "home", "explicit")
    await agent._memory.async_add(_FOREIGN_USER_ID, private, "home", "explicit")
    embedded = []

    async def embed(batch, *, model):
        embedded.extend(batch)
        return EmbeddingBatch(
            [[1.0, 0.0] if fact in text else [0.0, 1.0] for text in batch], "fixture"
        )

    if hybrid:
        monkeypatch.setattr(agent, "_async_create_embeddings", embed)
    text, tool = (
        (_chat_sse_text, _chat_sse_tool_call)
        if api_mode == API_MODE_CHAT_COMPLETIONS
        else (_responses_sse_text, _responses_sse_tool_call)
    )
    question = "Where is the spare key?"
    reminder = "Can you help me recall what we said about this before?"
    explicit = tool(_TOOL_CALL_ID, "memory_search", {"query": f"{question} {reminder}"})
    prompts = (
        f"{question} Thanks, you're a star!",
        f"Hello there! I hope you slept well. {question}",
        f"{question} I need to make a note.",
        f"{question} {reminder}",
        f"“{question}”",
        "Where is the spare key ?!",
        f"Hello there! {question} I need to make a note. Thank you!",
    )
    final = text("Done.")
    wire = _install_wire(
        monkeypatch, agent, [final] * (len(prompts) + 1) + [explicit, final]
    )
    for prompt in (*prompts, f"Where is the umbrella? {reminder}"):
        result = await _say(hass, agent, prompt, conversation_id=uuid4().hex)
        assert _speech(result) == "Done."
        assert (fact in _request_text(wire.requests[-1]["body"])) == (prompt in prompts)
    result = await _say(
        hass, agent, "Find my saved records.", conversation_id=uuid4().hex
    )
    assert _speech(result) == "Done."
    assert len(wire.requests) == len(prompts) + 3
    assert fact not in _request_text(wire.requests[-2]["body"])
    returned = _memory_tool_result(wire.requests[-1]["body"], api_mode)
    assert [item["content"] for item in returned["memories"]] == [fact]
    assert all(
        private not in _request_text(request["body"]) for request in wire.requests
    )
    assert all(private not in text for text in embedded)
    if hybrid:
        assert all(prompt in embedded for prompt in prompts)
