"""Verify compatible and indexed Responses streams preserve the same ownership."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import entity
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ordered_output_events,
)
from tests.test_responses_stream_order import event, stream


async def test_empty_argument_delta_remains_a_noop_in_tool_call():
    item = SimpleNamespace(
        type="function_call", id="tool", name="lookup", call_id="call", arguments="{}"
    )
    opening = SimpleNamespace(**{**vars(item), "arguments": ""})
    wire = [
        event("response.output_item.added", output_index=0, item=opening),
        event(
            "response.function_call_arguments.delta",
            output_index=0,
            item_id="tool",
            delta="",
        ),
        event(
            "response.function_call_arguments.delta",
            output_index=0,
            item_id="tool",
            delta="{}",
        ),
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response=SimpleNamespace(output=[item])),
    ]
    assert [frame async for frame in ordered_output_events(stream(wire))] == wire


async def test_already_streamed_message_keeps_citations_if_terminal_omits_them():
    citations = [SimpleNamespace(type="url_citation", url="https://example.test")]
    body = {"type": "output_text", "text": "The answer."}
    identity = {"type": "message", "id": "message", "role": "assistant"}
    item = SimpleNamespace(
        **identity, content=[SimpleNamespace(**body, annotations=citations)]
    )
    terminal_item = SimpleNamespace(**identity, content=[SimpleNamespace(**body)])
    completed = event(
        "response.completed", response=SimpleNamespace(output=[terminal_item])
    )
    done = event("response.output_item.done", output_index=0, item=item)
    wire = [done, completed]
    assert [frame async for frame in ordered_output_events(stream(wire))][-2:] == wire
    assert item.content[0].annotations == citations


async def test_hosted_file_search_reconciles_with_completed_terminal_output():
    item = SimpleNamespace(
        type="file_search_call", id="search", status="completed", queries=["fixture"]
    )
    final = SimpleNamespace(**vars(item))
    wire = [
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response=SimpleNamespace(output=[final])),
    ]
    assert [frame async for frame in ordered_output_events(stream(wire))][-2:] == wire


async def test_terminal_message_is_recovered_by_wire_ordering_without_optional_validator():
    part = SimpleNamespace(type="output_text", text="Hello")
    answer = SimpleNamespace(
        type="message",
        id="answer",
        role="assistant",
        content=[part],
        status="completed",
    )
    first = event(
        "response.output_item.added",
        item=SimpleNamespace(type="message", id="answer", role="assistant"),
    )
    text = event("response.output_text.delta", item_id="answer", delta="Hello")
    terminal = event("response.completed", response=SimpleNamespace(output=[answer]))
    parsed = [
        frame async for frame in ordered_output_events(stream([first, text, terminal]))
    ]
    assert parsed[:2] == [first, text]
    assert parsed[2].type == "response.output_item.done"
    assert parsed[2].item is answer
    assert parsed[3] is terminal


async def test_new_indexed_item_after_legacy_completion_requires_its_own_done():
    item = SimpleNamespace(type="message", id="legacy", role="assistant", content=[])
    done = event("response.output_item.done", item=item)
    extension = event(
        "response.output_text.annotation.added",
        output_index=0,
        item_id="legacy",
        annotation=SimpleNamespace(type="url_citation"),
    )
    completed = event("response.completed", response=SimpleNamespace(output=[item]))
    with pytest.raises(ProviderStreamError, match="unfinished output item"):
        async for frame in ordered_output_events(stream([done, extension, completed])):
            assert frame is not completed


async def test_chat_usage_after_terminal_rejects_an_invalid_choice_index():
    instance = object.__new__(entity.ExtendedOpenAIBaseLLMEntity)
    valid = SimpleNamespace(
        choices=[
            SimpleNamespace(
                index=0, delta=SimpleNamespace(content="Answer"), finish_reason="stop"
            )
        ],
        usage=None,
    )
    invalid = SimpleNamespace(
        choices=[
            SimpleNamespace(
                index=2, delta=SimpleNamespace(content=None), finish_reason="stop"
            )
        ],
        usage=None,
    )
    with pytest.raises(ProviderStreamError, match="event after terminal response"):
        async for _ in instance._transform_chat_stream(
            SimpleNamespace(), stream([valid, invalid])
        ):
            pass
