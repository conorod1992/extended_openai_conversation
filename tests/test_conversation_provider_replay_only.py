"""Verify the assistant reports a failed handoff if Responses only returns reasoning."""

from types import SimpleNamespace

from custom_components.extended_openai_conversation_responses import (
    entity as provider_entity,
)
from homeassistant.components import conversation
from tests.test_conversation_provider_loop_contracts import (
    FakeStream,
    _completed_event,
    _event,
    _function_call,
    _provider_fixture,
    _result,
    _tool,
    _tool_stream,
)


async def test_reasoning_only_completion_after_tools_does_not_repeat_the_effect(
    hass, monkeypatch
):
    item = SimpleNamespace(type="reasoning", id="reasoning-only", summary=[])
    replay_only = FakeStream(
        [
            _event("response.output_item.added", item=item),
            _event("response.output_item.done", item=item),
            _completed_event(),
        ]
    )
    agent, client, _, _, invoke = _provider_fixture(
        hass,
        monkeypatch,
        [_tool_stream(_function_call("lookup", "{}", "call-1")), replay_only],
        tools=[_tool("lookup")],
    )

    async def lookup(_tool, tool_input, *_args):
        return _result(agent, tool_input, "result already available")

    agent._execute_function_tool.side_effect = lookup
    result = await invoke()
    assert result.response.error_code is not None
    assert (
        "completed without assistant output after tool results"
        in result.response.speech["plain"]["speech"]
    )
    assert client.responses.create.await_count == 2
    agent._execute_function_tool.assert_awaited_once()


async def test_summary_skips_replay_only_native_reasoning_with_no_transcript():
    instance = object.__new__(provider_entity.ExtendedOpenAIBaseLLMEntity)
    reason = conversation.AssistantContent(
        agent_id="agent", native={"type": "reasoning"}
    )
    assert (
        await instance._async_summarize_history([reason], "fixture", "responses")
        is None
    )
