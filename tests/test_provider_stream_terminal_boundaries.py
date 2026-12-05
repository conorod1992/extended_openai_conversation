"""Verify streamed provider items cannot invent a completed response."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import entity
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)


async def _stream(*events):
    for event in events:
        yield event


def _responses(*events):
    return entity.ExtendedOpenAIBaseLLMEntity._transform_responses_stream_events(
        None, SimpleNamespace(), _stream(*events)
    )


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("message", "unfinished assistant message"),
        ("function_call", "unfinished Function Tool call"),
    ],
)
async def test_item_done_with_in_progress_status_cannot_become_executable(
    kind, message
):
    item = SimpleNamespace(
        type=kind,
        id="unfinished",
        status="in_progress",
        name="probe",
        call_id="call",
        arguments="{}",
        content=[],
    )
    done = SimpleNamespace(type="response.output_item.done", output_index=0, item=item)
    with pytest.raises(ProviderStreamError, match=message):
        async for delta in _responses(done):
            assert "tool_calls" not in delta and "native" not in delta


@pytest.mark.parametrize("kind", ["message", "function_call"])
@pytest.mark.parametrize("claims_success", [False, True])
async def test_incomplete_item_without_matching_terminal_failure_is_rejected(
    kind, claims_success
):
    item = SimpleNamespace(
        type=kind,
        id="unfinished",
        status="incomplete",
        name="probe",
        call_id="call",
        arguments="{}",
        content=None,
    )
    events = [
        SimpleNamespace(type="response.output_item.done", output_index=0, item=item)
    ]
    if claims_success:
        events.append(
            SimpleNamespace(
                type="response.completed", response=SimpleNamespace(output=[])
            )
        )
    with pytest.raises(ProviderStreamError, match="marked an output item incomplete"):
        async for delta in _responses(*events):
            assert "tool_calls" not in delta and "native" not in delta


async def test_legacy_replay_preserves_commentary_on_done_without_content():
    item = SimpleNamespace(type="message", id="draft", phase="commentary")
    added = SimpleNamespace(
        type="response.output_item.added", item=item, output_index=0
    )
    done = SimpleNamespace(type="response.output_item.done", item=item, output_index=0)
    completed = SimpleNamespace(
        type="response.completed", response=SimpleNamespace(output=[])
    )
    result = [delta async for delta in _responses(added, done, completed)]
    assert result == [
        {"role": "assistant"},
        {"native": {"type": "message", "phase": "commentary"}},
    ]


def test_azure_annotation_and_generic_accounting_require_inert_delta_metadata():
    choice = SimpleNamespace(model_extra={"content_filter_offsets": {}}, delta=None)
    assert entity._is_azure_chat_filter_annotation_choice(choice)
    choice.delta = SimpleNamespace(model_extra={"unknown_field": "provider content"})
    assert not entity._is_azure_chat_filter_annotation_choice(choice)
    tail = SimpleNamespace(model_extra={"native_finish_reason": "stop"}, delta=None)
    assert not entity._is_post_terminal_chat_accounting_choice(
        tail, "stop", "stop", has_usage=True
    )


@pytest.mark.parametrize("index", [1, False, "0"])
async def test_chat_choice_index_must_be_the_single_assistant_lane(index):
    bad = SimpleNamespace(
        choices=[
            SimpleNamespace(index=index, delta=SimpleNamespace(content="inconsistent"))
        ],
        usage=None,
    )
    entity_instance = object.__new__(entity.ExtendedOpenAIBaseLLMEntity)
    with pytest.raises(ProviderStreamError, match="inconsistent completion choices"):
        async for _ in entity_instance._transform_chat_stream(
            SimpleNamespace(), _stream(bad)
        ):
            pytest.fail("Unowned output was emitted")
