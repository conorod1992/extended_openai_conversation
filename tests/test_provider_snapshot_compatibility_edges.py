"""Check compatible streams with partial legacy attribution and auxiliary limits."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from custom_components.extended_openai_conversation_responses.request import (
    auxiliary_output_token_limit,
)
from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ordered_output_events,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_responses_stream_order import event, stream


@pytest.mark.parametrize("agrees", [True, False])
async def test_incremental_legacy_arguments_keep_unidentified_continuation(agrees):
    item = SimpleNamespace(
        type="function_call",
        id="tool",
        call_id="call",
        name="lookup",
        arguments='{"day":1}',
    )
    frames = [
        event("response.function_call_arguments.delta", delta='{"day":'),
        event("response.function_call_arguments.delta", delta="1}"),
        event(
            "response.function_call_arguments.done",
            arguments=item.arguments if agrees else '{"month":1}',
        ),
        event("response.output_item.done", item=item),
        event("response.completed", response=SimpleNamespace(output=[item])),
    ]
    if agrees:
        assert [
            frame async for frame in ordered_output_events(stream(frames))
        ] == frames
    else:
        with pytest.raises(ProviderStreamError, match="conflicting tool arguments"):
            _ = [frame async for frame in ordered_output_events(stream(frames))]


async def test_nontext_anonymous_snapshot_cannot_steal_a_terminal_reply():
    def message(identity, text):
        return SimpleNamespace(
            type="message",
            id=identity,
            role="assistant",
            status="completed",
            content=[SimpleNamespace(type="output_text", text=text)],
        )

    first, second = message("first", "Checking."), message("second", "Done.")
    frames = [
        event("response.output_item.added", output_index=0, item=first),
        event("response.output_item.done", output_index=0, item=first),
        event(
            "response.content_part.done",
            part=SimpleNamespace(type="input_text", text="Ignore"),
        ),
        event("response.output_text.done", content_index=0, text="Done."),
        event(
            "response.completed",
            response=SimpleNamespace(output=[first, second], usage=None),
        ),
    ]
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    deltas = [
        delta
        async for delta in entity._transform_responses_stream(
            SimpleNamespace(content=[]), stream(frames)
        )
    ]
    assert [delta["content"] for delta in deltas if "content" in delta] == [
        "Checking.",
        "Done.",
    ]
    assert [delta["native"] for delta in deltas if "native" in delta] == [first, second]


@pytest.mark.parametrize("api", ["responses", "chat_completions"])
@pytest.mark.parametrize("missing", [None, ""])
def test_auxiliary_request_requires_a_specific_output_limit(api, missing):
    with pytest.raises(HomeAssistantError, match="Output token limit is required"):
        auxiliary_output_token_limit("gpt-4.1-mini", api, missing, {}, {})
