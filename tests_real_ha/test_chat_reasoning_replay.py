"""Provider reasoning replay through Assist and the real Chat Completions SDK."""

from copy import deepcopy
import json

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import (
    debug,
    entity,
    provider_output_budget,
    request,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_CHAT_MODEL,
    CONF_CONTINUE_CONVERSATION,
    CONF_FUNCTION_TOOLS,
    CONTINUE_CONVERSATION_CONDITIONAL,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
    update_live_subentry,
)
from homeassistant.components import conversation
from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
from homeassistant.core import Context
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _prepare_service,
    _raw_client,
    _responses_sse_text,
    _say,
    _speech,
    _tool_result_from_chat_request,
)


def _reply(body, *fragments, streaming):
    frame = json.loads(body.decode().splitlines()[0].removeprefix("data: "))
    choice = frame["choices"][0]
    if not streaming:
        frame["object"] = "chat.completion"
        message = choice["message"] = choice.pop("delta")
        if fragments:
            message["reasoning_content"] = "".join(fragments)
        return 200, frame

    frames = [
        {
            **frame,
            "choices": [
                {
                    "index": 0,
                    "delta": {"reasoning_content": fragment},
                    "finish_reason": None,
                }
            ],
        }
        for fragment in fragments
    ]
    return (
        "".join(f"data: {json.dumps(item)}\n\n" for item in [*frames, frame])
        + "data: [DONE]\n\n"
    ).encode()


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
async def test_reasoning_replays_only_to_origin_and_stays_out_of_public_output(
    hass, monkeypatch, streaming
):
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request,
            "request_model_capabilities",
            lambda *args, **kwargs: {
                **capabilities(*args, **kwargs),
                "streaming": False,
            },
        )
    entry = _make_entry(
        include_ai_task=False,
        base_url="https://reasoning-provider.test/v1",
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
            CONF_ARCHIVE_ENABLED: True,
        },
    )
    user = MockUser(is_owner=True).add_to_hass(hass)
    calls = await _prepare_service(hass)
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    manager = debug.get_debug_manager(hass, entry.entry_id, agent.subentry.subentry_id)
    manager.configure(enabled=True)
    fragments = ("  Private first fragment\n", "", "Second fragment 🧩  ")
    final_reasoning = "Private answer reasoning"
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _reply(_chat_sse_tool_call(), *fragments, streaming=streaming),
            _reply(
                _chat_sse_text("The light is off."),
                final_reasoning,
                streaming=streaming,
            ),
            _reply(_chat_sse_text("Still off."), streaming=streaming),
            _reply(_chat_sse_text("New endpoint."), streaming=streaming),
            _responses_sse_text("New API."),
        ],
    )

    async def say(text, conversation_id=None):
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=conversation_id,
            context=Context(user_id=user.id),
            language="en",
            agent_id=entry.entry_id,
        )

    first = await say("Turn off the light")
    assert _speech(first) == "The light is off."
    initial, followup = (item["body"] for item in wire.requests)
    assert initial["stream"] is followup["stream"] is streaming
    assert followup["tools"]
    tool_result = _tool_result_from_chat_request(followup)
    assert len(calls) == 1, tool_result
    assert tool_result["result"][0]["success"]
    [tool_message] = [item for item in followup["messages"] if item.get("tool_calls")]
    assert tool_message["reasoning_content"] == "".join(fragments)

    assert _speech(await say("Is it still off?", first.conversation_id)) == "Still off."
    retained = wire.requests[2]["body"]
    assert retained["tools"]
    assert [
        item["reasoning_content"]
        for item in retained["messages"]
        if "reasoning_content" in item
    ] == ["".join(fragments), final_reasoning]

    client = _raw_client(agent)
    origin = client.base_url
    client.base_url = "https://different-provider.test/other/v1"
    assert _speech(await say("New endpoint?", first.conversation_id)) == "New endpoint."
    assert wire.requests[3]["path"] == "/other/v1/chat/completions"
    assert "reasoning_content" not in json.dumps(wire.requests[3]["body"])
    assert "The light is off." in json.dumps(wire.requests[3]["body"])
    client.base_url = origin

    update_live_subentry(
        hass,
        entry,
        agent.subentry,
        data={**agent.subentry.data, CONF_API_MODE: API_MODE_RESPONSES},
    )
    if not streaming:
        monkeypatch.setattr(request, "request_model_capabilities", capabilities)
    assert _speech(await say("New API?", first.conversation_id)) == "New API."
    assert wire.requests[4]["path"].endswith("/responses")
    assert "reasoning_content" not in json.dumps(wire.requests[4]["body"])
    assert "The light is off." in json.dumps(wire.requests[4]["body"])
    assert len(calls) == 1

    log = hass.data[DATA_CHAT_LOGS][first.conversation_id]
    archive = await agent._archive.async_backup_data()
    captures = [manager.get(item["debug_id"]) for item in manager.summaries()]
    assert archive["turns"] and captures
    public = json.dumps(
        [[item.as_dict() for item in log.content], archive, captures], default=str
    )
    assert all(
        value not in public
        for value in (
            "reasoning_content",
            "Private first fragment",
            "Second fragment",
            final_reasoning,
        )
    )


@pytest.mark.parametrize("streaming", [True, False], ids=["streamed", "completed"])
async def test_conditional_replays_one_answer_with_same_round_reasoning(
    hass, monkeypatch, streaming
):
    if not streaming:
        capabilities = request.request_model_capabilities
        monkeypatch.setattr(
            request, "request_model_capabilities",
            lambda *args, **kwargs: {**capabilities(*args, **kwargs), "streaming": False},
        )
    entry = _make_entry(
        include_ai_task=False,
        base_url="https://reasoning-provider.test/v1",
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_CONTINUE_CONVERSATION: CONTINUE_CONVERSATION_CONDITIONAL,
            CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    answer, reasoning = "Would you like me to turn off the light?", "Private finalizer reason"

    def finalize(call_id, text, *fragments):
        return _reply(
            _chat_sse_tool_call(
                call_id, "set_continue_conversation",
                {"response": text, "continue_conversation": True},
            ),
            *fragments, streaming=streaming,
        )

    wire = _install_wire(
        monkeypatch, agent, [
            finalize("final-first", answer, reasoning),
            finalize("final-second", "The light is still on."),
            finalize("final-third", "I am using a different endpoint."),
        ],
    )
    user = MockUser(is_owner=True).add_to_hass(hass)
    context = Context(user_id=user.id)

    async def say(text, conversation_id=None):
        return await conversation.async_converse(
            hass=hass, text=text, conversation_id=conversation_id,
            context=context, language="en", agent_id=entry.entry_id,
        )

    first = await say("Check the light")
    assert _speech(first) == answer
    assert first.continue_conversation
    assert _speech(await say("Wait a moment", first.conversation_id)) == "The light is still on."
    retained = wire.requests[1]["body"]
    assert retained["tools"] and retained["stream"] is streaming
    assert [item for item in retained["messages"] if item["role"] == "assistant"] == [
        {"role": "assistant", "content": answer, "reasoning_content": reasoning},
    ]

    _raw_client(agent).base_url = "https://different-provider.test/other/v1"
    await say("Are you still there?", first.conversation_id)
    assert wire.requests[2]["path"] == "/other/v1/chat/completions"
    assert reasoning not in json.dumps(wire.requests[2]["body"])
    assert answer in json.dumps(wire.requests[2]["body"])
    log = hass.data[DATA_CHAT_LOGS][first.conversation_id]
    assert reasoning not in json.dumps([item.as_dict() for item in log.content], default=str)


@pytest.mark.parametrize(
    "limit_owner", [provider_output_budget, entity], ids=["output", "history"]
)
async def test_oversized_fragmented_reasoning_fails_before_action(
    hass, monkeypatch, limit_owner
):
    agent = await _agent(hass, API_MODE_CHAT_COMPLETIONS)
    calls = await _prepare_service(hass)
    monkeypatch.setattr(limit_owner, "MAX_OUTPUT_CHARACTERS", 1024)
    wire = _install_wire(
        monkeypatch,
        agent,
        [_reply(_chat_sse_tool_call(), "a" * 600, "b" * 600, streaming=True)],
    )

    result = await _say(hass, agent)

    assert result.response.error_code is not None
    assert len(wire.requests) == 1
    assert calls == []
