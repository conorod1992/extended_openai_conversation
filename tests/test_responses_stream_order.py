"""Sequential HA assembly preserves indexed Responses output ownership."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ResponseMessageText,
    ordered_output_events,
)


def event(kind, **values):
    if kind in {"response.output_item.added", "response.output_item.done"}:
        values.setdefault(
            "item",
            SimpleNamespace(type="message", id=f"msg_{values.get('output_index', 0)}"),
        )
    return SimpleNamespace(type=kind, **values)


async def stream(events):
    for value in events:
        yield value


async def test_delta_only_commentary_does_not_replay_as_an_answer(hass):
    from openai.types.responses import ResponseOutputMessage, ResponseOutputText

    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
        _convert_content_to_responses_param,
    )
    from homeassistant.components import conversation

    commentary = SimpleNamespace(type="message", phase="commentary", id="msg_progress")
    answer = ResponseOutputMessage(
        type="message", phase="final_answer", id="msg_final", role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text="The kitchen light is on.", annotations=[])],
    )
    frames = [
        event("response.output_item.added", output_index=0, item=commentary),
        event("response.output_text.delta", output_index=0, delta="Checking the kitchen."),
        event("response.output_item.done", output_index=0, item=commentary),
        event("response.output_item.added", output_index=1, item=answer),
        event("response.output_item.done", output_index=1, item=answer),
        event("response.completed", response=SimpleNamespace(usage=None)),
    ]
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    log = conversation.ChatLog(hass, "commentary-replay")
    retained = [
        item async for item in log.async_add_delta_content_stream(
            "conversation.test", entity._transform_responses_stream(log, stream(frames))
        )
    ]
    assert [item.content for item in retained] == ["Checking the kitchen.", "The kitchen light is on."]
    assert _convert_content_to_responses_param(retained) == [answer.model_dump(exclude_none=True)]


async def test_leading_item_still_streams_before_completion():
    first = event("response.output_item.added", output_index=0)
    text = event("response.output_text.delta", output_index=0, delta="Live")
    ordered = ordered_output_events(stream([first, text]))
    assert await anext(ordered) is first
    assert await anext(ordered) is text
    await ordered.aclose()


async def test_partial_later_item_flushes_then_continues_live():
    events = [
        event("response.output_item.added", output_index=0),
        event("response.output_item.added", output_index=1),
        event("response.output_text.delta", output_index=1, delta="first"),
        event("response.output_item.done", output_index=0),
        event("response.output_text.delta", output_index=1, delta="second"),
        event("response.output_item.done", output_index=1),
    ]
    result = [value async for value in ordered_output_events(stream(events))]
    assert result == [events[i] for i in [0, 3, 1, 2, 4, 5]]


async def test_success_cannot_hide_unfinished_buffered_output():
    with pytest.raises(ProviderStreamError, match="unfinished output item"):
        _ = [
            value
            async for value in ordered_output_events(
                stream(
                    [
                        event("response.output_item.added", output_index=1),
                        event("response.completed"),
                    ]
                )
            )
        ]


@pytest.mark.parametrize("failure", ["response.incomplete", "response.failed", "error"])
async def test_failure_is_not_delayed_by_buffered_output(failure):
    terminal = event(failure)
    result = [
        value
        async for value in ordered_output_events(
            stream([event("response.output_item.added", output_index=1), terminal])
        )
    ]
    assert result == [terminal]


async def test_repeated_completion_reaches_existing_validation():
    done = event("response.output_item.done", output_index=0)
    with pytest.raises(ProviderStreamError, match="repeated completed output item"):
        _ = [value async for value in ordered_output_events(stream([done, done]))]


@pytest.mark.parametrize("first_indexed", [True, False])
async def test_mixed_indices_cannot_complete_the_same_item_twice(first_indexed):
    item = SimpleNamespace(type="reasoning", id="same", summary=[])
    indexed = event("response.output_item.done", item=item, output_index=0)
    unindexed = event("response.output_item.done", item=item)
    frames = [indexed, unindexed] if first_indexed else [unindexed, indexed]
    with pytest.raises(ProviderStreamError, match="repeated completed output item"):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize("opening_indexed", [True, False])
async def test_item_opener_and_completion_can_mix_indexing(opening_indexed):
    item = SimpleNamespace(type="reasoning", id="mixed", summary=[])
    indexed = {"output_index": 0}
    added = event("response.output_item.added", item=item, **(indexed if opening_indexed else {}))
    done = event("response.output_item.done", item=item, **({} if opening_indexed else indexed))
    terminal = event("response.completed", response=SimpleNamespace(output=[item]))
    result = [frame async for frame in ordered_output_events(stream([added, done, terminal]))]
    assert [frame.type for frame in result] == [added.type, done.type, terminal.type]


@pytest.mark.parametrize("opening_name", [None, "different"])
async def test_indexed_completion_may_fill_missing_legacy_tool_identity(opening_name):
    opener = SimpleNamespace(type="function_call", id="tool-item", name=opening_name)
    finished = SimpleNamespace(
        type="function_call", id="tool-item", call_id="call", name="test", arguments="{}"
    )
    added = event("response.output_item.added", item=opener)
    done = event("response.output_item.done", item=finished, output_index=0)
    terminal = event("response.completed", response=SimpleNamespace(output=[finished]))
    frames = ordered_output_events(stream([added, done, terminal]))
    if opening_name is None:
        assert [frame async for frame in frames] == [added, done, terminal]
    else:
        with pytest.raises(ProviderStreamError, match="conflicting output item"):
            _ = [frame async for frame in frames]


@pytest.mark.parametrize("fields", [{}, {"output_index": 0}])
async def test_terminal_function_item_cannot_contradict_completed_status(fields):
    item = SimpleNamespace(
        type="function_call", id="fn", call_id="call", name="test",
        arguments="{}", status="completed",
    )
    done = event("response.output_item.done", item=item, **fields)
    terminal_item = SimpleNamespace(**{**vars(item), "status": "incomplete"})
    terminal = event("response.completed", response=SimpleNamespace(output=[terminal_item]))
    with pytest.raises(ProviderStreamError, match="function call status"):
        _ = [frame async for frame in ordered_output_events(stream([done, terminal]))]


@pytest.mark.parametrize("indexed", [False, True])
async def test_terminal_reconciles_each_reasoning_item_in_a_text_response(indexed):
    encrypted_snapshots = [
        ("synthetic-stream", {"encrypted_content": "synthetic-final"}),
        (None, {"encrypted_content": "synthetic-filled"}),
        ("synthetic-omitted", {}),
        ("synthetic-null", {"encrypted_content": None}),
        ("synthetic-empty", {"encrypted_content": ""}),
    ]
    summary = [SimpleNamespace(type="summary_text", text="summary")]
    items = [
        SimpleNamespace(
            type="reasoning",
            id=f"test-reason-{i}",
            summary=[],
            encrypted_content=before,
        )
        for i, (before, _) in enumerate(encrypted_snapshots)
    ]
    output = [
        SimpleNamespace(type=item.type, id=item.id, summary=summary, **after)
        for item, (_, after) in zip(items, encrypted_snapshots, strict=True)
    ]
    answer = SimpleNamespace(
        type="message",
        id="test-answer",
        role="assistant",
        phase="final_answer",
        status="completed",
        content=[SimpleNamespace(type="output_text", text="Answer")],
    )
    done = [
        event(
            "response.output_item.done",
            item=item,
            **({"output_index": i} if indexed else {}),
        )
        for i, item in enumerate([*items, answer])
    ]
    terminal = event(
        "response.completed", response=SimpleNamespace(output=[*output, answer])
    )
    frames = [frame async for frame in ordered_output_events(stream([*done, terminal]))]
    assert [frame for frame in frames if frame.type.endswith(".done")] == done
    assert frames[-1] is terminal
    assert [item.summary for item in items] == [summary] * len(items)
    assert [item.encrypted_content for item in items] == [
        "synthetic-final",
        "synthetic-filled",
        "synthetic-omitted",
        "synthetic-null",
        "synthetic-empty",
    ]


@pytest.mark.parametrize(
    ("stream_id", "terminal_id", "summary", "error"),
    [
        (None, None, [], "ambiguous reasoning item id"),
        ("", "", [], "ambiguous reasoning item id"),
        ("test-first", "test-other", [], "terminal output conflicts"),
        ("test-stable", "test-stable", ["different"], "conflicting reasoning metadata"),
    ],
)
async def test_terminal_ciphertext_cannot_hide_other_reasoning_conflicts(
    stream_id, terminal_id, summary, error
):
    item = SimpleNamespace(
        type="reasoning", id=stream_id, summary=["summary"], encrypted_content="stream"
    )
    done = event("response.output_item.done", item=item, output_index=0)
    final = SimpleNamespace(
        type="reasoning", id=terminal_id, summary=summary, encrypted_content="final"
    )
    terminal = event("response.completed", response=SimpleNamespace(output=[final]))
    with pytest.raises(ProviderStreamError, match=error):
        _ = [frame async for frame in ordered_output_events(stream([done, terminal]))]


async def test_unknown_indexed_extension_does_not_claim_an_output_slot():
    extension = event("response.future_event", output_index=9, item_id="extension")
    item = SimpleNamespace(type="reasoning", id="reason", summary=[])
    done = event("response.output_item.done", item=item, output_index=0)
    terminal = event("response.completed", response=SimpleNamespace(output=[item]))
    frames = [frame async for frame in ordered_output_events(stream([extension, done, terminal]))]
    assert frames[-2:] == [done, terminal]


@pytest.mark.parametrize("phase", ["snapshot", "delta"])
async def test_mixed_index_tool_arguments_are_only_merged_after_both_snapshots(phase):
    item = SimpleNamespace(
        type="function_call", id="item-1", call_id="call-1", name="perform", arguments="{}"
    )
    kind = "response.function_call_arguments"
    # The unindexed snapshot arrives before the provider announces ownership.
    legacy = event(f"{kind}.done", item_id=item.id, arguments="{}")
    indexed = (
        event(f"{kind}.done", output_index=0, arguments="{}")
        if phase == "snapshot"
        else event(f"{kind}.delta", output_index=0, delta="{")
    )
    added = event("response.output_item.added", output_index=0, item=item)
    done = event("response.output_item.done", output_index=0, item=item)
    frames = ordered_output_events(stream([legacy, indexed, added, done]))
    if phase == "delta":
        with pytest.raises(ProviderStreamError, match="ambiguous mixed-index tool arguments"):
            _ = [frame async for frame in frames]
    else:
        presented = [frame async for frame in frames]
        assert presented.count(added) == presented.count(done) == 1
        assert presented[-1] is done


async def test_unindexed_snapshot_cannot_repeat_refusal_from_a_finished_indexed_item():
    item = SimpleNamespace(
        type="message", id="message-1", role="assistant",
        content=[SimpleNamespace(type="refusal", refusal="No.")],
    )
    added = event("response.output_item.added", item=item, output_index=0)
    done = event("response.output_item.done", item=item, output_index=0)
    late = event("response.refusal.done", item_id=item.id, refusal="No.", content_index=0)
    terminal = event("response.completed", response=SimpleNamespace(output=[item]))
    assert [
        frame async for frame in ordered_output_events(stream([added, done, late, terminal]))
    ] == [added, done, terminal]


@pytest.mark.parametrize("fields", [{}, {"output_index": 0}], ids=["legacy", "indexed"])
async def test_argument_snapshot_is_authoritative_without_preceding_deltas(fields):
    arguments = event(
        "response.function_call_arguments.done", arguments='{"value":1}', **fields
    )
    item = SimpleNamespace(
        type="function_call", call_id="call-1", name="test", arguments='{"value":2}'
    )
    done = event("response.output_item.done", item=item, **fields)
    with pytest.raises(ProviderStreamError, match="conflicting tool arguments"):
        _ = [frame async for frame in ordered_output_events(stream([arguments, done]))]
    # Providers that send arguments only in the final item are still supported.
    assert done in [frame async for frame in ordered_output_events(stream([done]))]


@pytest.mark.parametrize("mode", ["indexed", "legacy", "mixed", "mixed-no-id"])
@pytest.mark.parametrize("matches", [False, True])
async def test_late_argument_snapshot_must_agree_with_completed_item(mode, matches):
    item_fields = {} if mode == "legacy" else {"output_index": 0}
    argument_fields = {
        "indexed": {"output_index": 0},
        "legacy": {"item_id": "item-1"},
        "mixed": {"item_id": "item-1"},
        "mixed-no-id": {},
    }[mode]
    item = SimpleNamespace(
        type="function_call",
        id="item-1",
        call_id="call-1",
        name="test",
        arguments='{"value":1}',
    )
    frames = [
        event("response.output_item.added", item=item, **item_fields),
        event("response.output_item.done", item=item, **item_fields),
        event(
            "response.function_call_arguments.done",
            arguments=item.arguments if matches else "{}",
            **argument_fields,
        ),
        event("response.completed", response=SimpleNamespace(output=[item])),
    ]
    if matches:
        assert [
            frame async for frame in ordered_output_events(stream(frames))
        ] == frames
    else:
        with pytest.raises(ProviderStreamError, match="conflicting tool arguments"):
            _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize("matches", [False, True])
async def test_unindexed_snapshot_before_indexed_item_is_bound_by_identity(matches):
    item = SimpleNamespace(
        type="function_call", id="item-1", call_id="call-1", name="test", arguments="{}"
    )
    frames = [
        event(
            "response.function_call_arguments.done",
            item_id=item.id,
            arguments=item.arguments if matches else '{"value":1}',
        ),
        event("response.output_item.done", item=item, output_index=0),
        event("response.completed", response=SimpleNamespace(output=[item])),
    ]
    if matches:
        parsed = [frame async for frame in ordered_output_events(stream(frames))]
        assert parsed[-2:] == frames[-2:]
    else:
        with pytest.raises(ProviderStreamError, match="conflicting tool arguments"):
            _ = [frame async for frame in ordered_output_events(stream(frames))]


async def test_unindexed_snapshot_is_rejected_when_multiple_calls_could_own_it():
    frames = [
        event(
            "response.output_item.done",
            output_index=index,
            item=SimpleNamespace(
                type="function_call",
                id=f"item-{index}",
                call_id=f"call-{index}",
                name="test",
                arguments="{}",
            ),
        )
        for index in range(2)
    ]
    frames.append(event("response.function_call_arguments.done", arguments="{}"))
    with pytest.raises(ProviderStreamError, match="ambiguous unindexed tool arguments"):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize(
    "status,error", [("failed", None), ("completed", {"message": "failure"})]
)
async def test_completed_event_rejects_failure_in_embedded_response(status, error):
    done = event(
        "response.completed", response=SimpleNamespace(status=status, error=error)
    )
    with pytest.raises(ProviderStreamError):
        _ = [frame async for frame in ordered_output_events(stream([done]))]


@pytest.mark.parametrize(
    "kind,values",
    [
        ("response.function_call_arguments.delta", {"delta": 42}),
        ("response.function_call_arguments.done", {"arguments": None}),
        ("response.output_text.delta", {"delta": 42}),
        ("response.output_text.done", {"text": ["not text"]}),
    ],
)
async def test_invalid_string_fields_raise_structured_provider_error(kind, values):
    bad = event(kind, output_index=0, **values)
    with pytest.raises(ProviderStreamError, match="must be a string"):
        _ = [frame async for frame in ordered_output_events(stream([bad]))]


async def test_invalid_text_in_completed_message_raises_structured_provider_error():
    item = SimpleNamespace(
        type="message", content=[SimpleNamespace(type="output_text", text=42)]
    )
    frame = event("response.output_item.done", output_index=0, item=item)
    with pytest.raises(ProviderStreamError, match="output text must be a string"):
        _ = [value async for value in ordered_output_events(stream([frame]))]


@pytest.mark.parametrize("index", [[], -1, True, "0"])
async def test_invalid_content_index_raises_structured_provider_error(index):
    frame = event(
        "response.output_text.delta", output_index=0, content_index=index, delta="text"
    )
    with pytest.raises(ProviderStreamError, match="invalid content index"):
        _ = [value async for value in ordered_output_events(stream([frame]))]


@pytest.mark.parametrize("delivery", ["terminal-only", "non-streaming", "item"])
async def test_null_completed_message_content_raises_structured_provider_error(
    delivery,
):
    from custom_components.extended_openai_conversation_responses.non_streaming import (
        completed_responses_events,
    )

    item = SimpleNamespace(type="message", role="assistant", content=None)
    response = SimpleNamespace(output=[item])
    if delivery == "non-streaming":
        frames = completed_responses_events(response)
    elif delivery == "item":
        frames = stream([event("response.output_item.done", output_index=0, item=item)])
    else:
        frames = stream([event("response.completed", response=response)])
    with pytest.raises(ProviderStreamError, match="message content must be an array"):
        _ = [value async for value in ordered_output_events(frames)]


@pytest.mark.parametrize("identified", [False, True])
@pytest.mark.parametrize("completion_has_id", [False, True])
@pytest.mark.parametrize(
    "snapshot_kind", ["response.refusal.done", "response.content_part.done"]
)
async def test_late_unindexed_refusal_snapshot_cannot_repeat_a_finalized_message(
    identified,
    completion_has_id,
    snapshot_kind,
):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    frames = []
    for item_id, prefix, full in [
        ("first", "No", "No thanks."),
        ("second", "Later", "Later today."),
    ]:
        item = SimpleNamespace(
            type="message",
            id=item_id,
            content=[SimpleNamespace(type="refusal", refusal=full)],
        )
        identity = {"item_id": item_id} if identified else {}
        completed = (
            item
            if completion_has_id
            else SimpleNamespace(type=item.type, content=item.content)
        )
        frames.extend(
            [
                event("response.output_item.added", item=item),
                event(
                    "response.refusal.delta", delta=prefix, content_index=0, **identity
                ),
                event("response.output_item.done", item=completed),
                event(
                    snapshot_kind,
                    content_index=0,
                    **identity,
                    **(
                        {"part": item.content[0]}
                        if snapshot_kind == "response.content_part.done"
                        else {"refusal": full}
                    ),
                ),
            ]
        )
    frames.append(event("response.completed", response=SimpleNamespace(usage=None)))
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    parsed = entity._transform_responses_stream(
        SimpleNamespace(content=[]), stream(frames)
    )
    assert [delta["content"] async for delta in parsed if "content" in delta] == [
        "No",
        " thanks.",
        "Later",
        " today.",
    ]


async def test_consecutive_unindexed_messages_complete_their_own_text():
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    events = []
    for index, prefix, completion in [
        (0, "Long prefix", "Long prefix complete"),
        (1, "Next", "Next reply"),
    ]:
        item = SimpleNamespace(
            id=f"message_{index}",
            type="message",
            role="assistant",
            content=[SimpleNamespace(type="output_text", text=completion)],
        )
        events.extend(
            [
                event("response.output_item.added", item=item),
                event("response.output_text.delta", content_index=0, delta=prefix),
                event("response.output_text.done", content_index=0, text=completion),
                event("response.output_item.done", item=item),
            ]
        )
    events.append(event("response.completed", response=SimpleNamespace(usage=None)))
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    parsed = entity._transform_responses_stream(
        SimpleNamespace(content=[]), stream(events)
    )
    assert [delta["content"] async for delta in parsed if "content" in delta] == [
        "Long prefix",
        " complete",
        "Next",
        " reply",
    ]


async def test_closing_output_adapter_closes_all_owned_layers():
    closed = []

    async def source():
        try:
            yield event("response.output_item.added", output_index=0)
            yield event("response.output_item.done", output_index=0)
        finally:
            closed.append(True)

    ordered = ordered_output_events(source())
    await anext(ordered)
    await ordered.aclose()
    assert closed == [True]


@pytest.mark.parametrize("outcome", ["close", "error", "cancel"])
async def test_responses_parser_closes_source_on_every_exit(outcome):
    import asyncio
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    entered = asyncio.Event()
    closed = []

    class Source:
        async def __aiter__(self):
            try:
                yield event("response.output_item.added", output_index=0)
                entered.set()
                if outcome == "error":
                    raise RuntimeError("source failed")
                await asyncio.Event().wait()
            finally:
                closed.append(True)

    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = SimpleNamespace(data={})
    parsed = entity._transform_responses_stream(SimpleNamespace(content=[]), Source())
    assert await anext(parsed) == {"role": "assistant"}
    if outcome == "close":
        await parsed.aclose()
    elif outcome == "error":
        with pytest.raises(RuntimeError, match="source failed"):
            await anext(parsed)
    else:
        task = asyncio.create_task(anext(parsed))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == [True]


async def test_protocol_recovery_runs_before_owned_source_is_closed():
    order = []

    async def source():
        try:
            yield event("response.output_item.done", output_index=0)
            yield event("response.output_item.done", output_index=0)
        finally:
            order.append("closed")

    async def recover():
        order.append("recover")

    with pytest.raises(ProviderStreamError, match="repeated completed"):
        _ = [
            item
            async for item in ordered_output_events(source(), recover_usage=recover)
        ]
    assert order == ["recover", "closed"]


async def test_azure_responses_cancellation_discards_unmoderated_output():
    import asyncio

    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    entered = asyncio.Event()
    closed = asyncio.Event()
    rendered = []

    async def source():
        try:
            yield event("response.output_item.added", output_index=0)
            yield event("response.output_text.delta", output_index=0, delta="Unmoderated")
            entered.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    parsed = entity._transform_responses_stream(
        SimpleNamespace(content=[]), source(), moderate_azure=True
    )

    async def consume():
        async for delta in parsed:
            rendered.append(delta)

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert rendered == []
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed.is_set()


@pytest.mark.parametrize("index", [-1, True, []], ids=["negative", "bool", "unhashable"])
async def test_invalid_index_is_rejected_before_budget_accounting(index):
    delta = event("response.output_text.delta", output_index=index, delta="Waiting")
    with pytest.raises(ProviderStreamError, match="invalid output index"):
        _ = [frame async for frame in ordered_output_events(stream([delta]))]


async def test_preannouncement_delta_and_item_must_share_identity():
    events = [
        event("response.output_text.delta", output_index=0, item_id="msg_other", delta="Unowned"),
        event("response.output_item.done", output_index=0),
        event("response.completed"),
    ]
    with pytest.raises(ProviderStreamError, match="conflicting output item id"):
        _ = [frame async for frame in ordered_output_events(stream(events))]


async def test_late_annotation_does_not_reopen_completed_item():
    frames = [
        event("response.output_item.added", output_index=0),
        event("response.output_item.done", output_index=0),
        event("response.output_text.annotation.added", output_index=0, item_id="msg_0", annotation={}),
        event("response.completed"),
    ]
    assert [frame async for frame in ordered_output_events(stream(frames))] == frames


async def test_unannounced_content_uses_the_backlog_budget(monkeypatch):
    from custom_components.extended_openai_conversation_responses import provider_output_budget

    monkeypatch.setattr(provider_output_budget, "MAX_BUFFERED_EVENTS", 1)
    delta = event("response.output_text.delta", output_index=0, item_id="msg_0", delta="Waiting")
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [frame async for frame in ordered_output_events(stream([delta, delta]))]


@pytest.mark.parametrize(
    "case,reason",
    [
        ("duplicate-start", "repeated output item start"),
        ("late-delta", "content after completed output item"),
        ("changed-signature", "conflicting output item"),
        ("message-arguments", "non-function output item"),
        ("late-argument-delta", "tool argument delta after completion"),
        ("orphan-arguments", "no completed output item"),
        ("terminal-conflict", "terminal output conflicts"),
        ("legacy-duplicate", "repeated completed output item"),
    ],
)
async def test_conflicting_output_lifecycle_is_rejected(case, reason):
    message = SimpleNamespace(
        type="message", id="msg", role="assistant", content=[]
    )
    tool = SimpleNamespace(
        type="function_call", id="tool", call_id="call", name="test", arguments="{}"
    )
    added = "response.output_item.added"
    done = "response.output_item.done"
    arguments_done = "response.function_call_arguments.done"
    arguments_delta = "response.function_call_arguments.delta"
    if case == "duplicate-start":
        frames = [event(added, output_index=0, item=message)] * 2
    elif case == "late-delta":
        frames = [
            event(done, output_index=0, item=message),
            event("response.output_text.delta", output_index=0, delta="late"),
        ]
    elif case == "changed-signature":
        frames = [
            event(added, output_index=0, item=tool),
            event(
                done,
                output_index=0,
                item=SimpleNamespace(**{**vars(tool), "name": "other"}),
            ),
        ]
    elif case == "message-arguments":
        frames = [
            event(added, output_index=0, item=message),
            event(arguments_done, output_index=0, arguments="{}"),
        ]
    elif case == "late-argument-delta":
        frames = [
            event(added, output_index=0, item=tool),
            event(arguments_done, output_index=0, arguments="{}"),
            event(arguments_delta, output_index=0, delta=" "),
        ]
    elif case == "orphan-arguments":
        frames = [
            event(arguments_done, item_id="orphan", arguments="{}"),
            event("response.completed"),
        ]
    elif case == "terminal-conflict":
        frames = [
            event(done, output_index=0, item=tool),
            event("response.completed", response=SimpleNamespace(output=[message])),
        ]
    else:
        frames = [event(done, item=tool)] * 2
    with pytest.raises(ProviderStreamError, match=reason):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


async def test_terminal_only_output_replays_text_but_never_local_tools():
    message = SimpleNamespace(
        type="message",
        id="message",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="Recovered answer")],
    )
    terminal = event("response.completed", response=SimpleNamespace(output=[message]))
    parsed = [frame async for frame in ordered_output_events(stream([terminal]))]
    assert [frame.type for frame in parsed] == [
        "response.output_item.added",
        "response.output_text.delta",
        "response.output_item.done",
        "response.completed",
    ]
    assert parsed[1].delta == "Recovered answer"
    assert parsed[-1] is terminal

    for output, reason in [
        ([message, message], "duplicate terminal output item id"),
        (
            [
                message,
                SimpleNamespace(
                    type="function_call",
                    id="tool",
                    name="test",
                    call_id="call",
                    arguments="{}",
                ),
            ],
            "ambiguous terminal-only output",
        ),
    ]:
        bad = event("response.completed", response=SimpleNamespace(output=output))
        with pytest.raises(ProviderStreamError, match=reason):
            _ = [frame async for frame in ordered_output_events(stream([bad]))]


async def test_mixed_index_arguments_share_one_accumulation_limit(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        provider_output_budget,
        responses_stream_order,
    )

    monkeypatch.setattr(provider_output_budget, "MAX_ARGUMENT_CHARACTERS", 4)
    monkeypatch.setattr(responses_stream_order, "MAX_ARGUMENT_CHARACTERS", 4)
    item = SimpleNamespace(
        type="function_call", id="tool", name="test", call_id="call", arguments=""
    )
    frames = [
        event("response.output_item.added", output_index=0, item=item),
        event("response.function_call_arguments.delta", output_index=0, delta="abc"),
        event("response.function_call_arguments.delta", item_id="tool", delta="def"),
    ]
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


async def test_late_legacy_argument_snapshot_without_id_uses_completed_call():
    item = SimpleNamespace(
        type="function_call", id="tool", name="test", call_id="call", arguments="{}"
    )
    frames = [
        event("response.output_item.done", item=item),
        event("response.function_call_arguments.done", arguments="{}"),
        event("response.completed", response=SimpleNamespace(output=[item])),
    ]
    assert [frame async for frame in ordered_output_events(stream(frames))] == frames
    frames[1].arguments = '{"other":1}'
    with pytest.raises(ProviderStreamError, match="conflicting tool arguments"):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize("owner", ["index", "id", "anonymous"])
@pytest.mark.parametrize("part_kind", ["output_text", "refusal", "content_part"])
@pytest.mark.parametrize("buffered", [False, True])
async def test_late_indexed_part_snapshot_is_not_presented_again(
    owner, part_kind, buffered
):
    index = int(buffered)
    field = "refusal" if part_kind == "refusal" else "text"
    part = SimpleNamespace(
        type="refusal" if field == "refusal" else "output_text",
        **{field: "Already complete"},
    )
    item = SimpleNamespace(type="message", id="message", role="assistant", content=[part])
    identity = {"index": {"output_index": index}, "id": {"item_id": item.id}}.get(
        owner, {}
    )
    opener = event("response.output_item.added", output_index=index, item=item)
    done = event("response.output_item.done", output_index=index, item=item)
    snapshot = event(
        f"response.{part_kind}.done",
        content_index=0,
        **identity,
        **({"part": part} if part_kind == "content_part" else {field: "Already complete"}),
    )
    output = [item]
    wire = [opener, done]
    presentation = wire.copy()
    if buffered:
        earlier = SimpleNamespace(type="reasoning", id="reasoning")
        earlier_open = event("response.output_item.added", output_index=0, item=earlier)
        earlier_done = event("response.output_item.done", output_index=0, item=earlier)
        wire.extend([earlier_open, earlier_done])
        presentation[:0] = [earlier_open, earlier_done]
        output.insert(0, earlier)
    terminal = event("response.completed", response=SimpleNamespace(output=output))
    assert [
        frame async for frame in ordered_output_events(stream([*wire, snapshot, terminal]))
    ] == [*presentation, terminal]


@pytest.mark.parametrize("part_kind", ["output_text", "refusal", "content_part"])
@pytest.mark.parametrize(
    "resolution", ["late", "terminal", "same-text", "mixed", "item", "conflicting"]
)
async def test_anonymous_snapshot_after_indexed_completion_uses_message_evidence(
    part_kind, resolution
):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    field = "refusal" if part_kind == "refusal" else "text"
    content_type = "refusal" if field == "refusal" else "output_text"

    def message(identity, text):
        return SimpleNamespace(
            type="message",
            id=identity,
            role="assistant",
            status="completed",
            content=[SimpleNamespace(type=content_type, **{field: text})],
        )

    def snapshot(item):
        part = item.content[0]
        return event(
            f"response.{part_kind}.done",
            content_index=0,
            **(
                {"part": part}
                if part_kind == "content_part"
                else {field: getattr(part, field)}
            ),
        )

    first = message("first", "First answer.")
    second = message(
        "second", "First answer." if resolution == "same-text" else "Second answer."
    )
    output = [first] if resolution == "late" else [first, second]
    frames = [
        event("response.output_item.added", output_index=0, item=first),
        event("response.output_item.done", output_index=0, item=first),
    ]
    if resolution in {"late", "mixed"}:
        frames.append(snapshot(first))
    if resolution != "late":
        candidate = (
            message("unknown", "Conflicting text.")
            if resolution == "conflicting"
            else second
        )
        frames.append(snapshot(candidate))
    if resolution == "item":
        frames.append(event("response.output_item.done", item=second))
    frames.append(
        event("response.completed", response=SimpleNamespace(output=output, usage=None))
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    parsed = entity._transform_responses_stream(
        SimpleNamespace(content=[]), stream(frames)
    )
    seen = []
    if resolution == "conflicting":
        with pytest.raises(ProviderStreamError, match="terminal output conflicts"):
            async for delta in parsed:
                seen.append(delta)
        output = [first]
    else:
        seen = [delta async for delta in parsed]
    assert [delta["native"] for delta in seen if "native" in delta] == output
    assert [delta["content"] for delta in seen if "content" in delta] == [
        getattr(item.content[0], field) for item in output
    ]


@pytest.mark.parametrize("separate_messages", [False, True])
async def test_deferred_snapshots_share_the_output_buffer_budget(
    monkeypatch, separate_messages
):
    from custom_components.extended_openai_conversation_responses import (
        provider_output_budget,
    )

    monkeypatch.setattr(provider_output_budget, "MAX_BUFFERED_EVENTS", 1)
    first = event("response.output_item.done", output_index=0)
    late = event("response.output_text.done", content_index=0, text="Late snapshot")
    frames = [first, late]
    if separate_messages:
        second = event("response.output_item.done", output_index=1)
        frames.append(second)
    terminal = event("response.completed")
    frames.extend([late, terminal])
    if separate_messages:
        presented = [frame async for frame in ordered_output_events(stream(frames))]
        assert presented[1::2] == [first, second]
        assert presented[-1] is terminal
    else:
        with pytest.raises(ProviderStreamError, match="local safety limits"):
            _ = [frame async for frame in ordered_output_events(stream(frames))]


async def test_terminal_output_count_is_bounded_before_replay(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        responses_stream_order,
    )

    monkeypatch.setattr(responses_stream_order, "MAX_OUTPUT_ITEMS", 1)
    items = [
        SimpleNamespace(type="message", id=str(index), role="assistant", content=[])
        for index in range(2)
    ]
    frame = event("response.completed", response=SimpleNamespace(output=items))
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [value async for value in ordered_output_events(stream([frame]))]


@pytest.mark.parametrize("terminal_has_snapshot", [False, True])
@pytest.mark.parametrize("introduction", ["opener", "item-id", "part-index"])
async def test_legacy_introduced_message_requires_completion(
    terminal_has_snapshot, introduction
):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    opening = SimpleNamespace(type="message", id="message")
    complete = SimpleNamespace(
        type="message",
        id="message",
        status="completed",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="Light is on")],
    )
    frames = []
    if introduction == "opener":
        frames.append(event("response.output_item.added", item=opening))
    metadata = {
        "opener": {},
        "item-id": {"item_id": "message"},
        "part-index": {"content_index": 0},
    }[introduction]
    frames.extend(
        [
            event("response.output_text.delta", delta="Light is ", **metadata),
            event(
                "response.completed",
                response=SimpleNamespace(
                    usage=None,
                    output=[complete] if terminal_has_snapshot else [],
                ),
            ),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    seen = []
    parser = entity._transform_responses_stream(
        SimpleNamespace(content=[]), stream(frames)
    )
    if terminal_has_snapshot:
        seen = [delta.get("content", "") async for delta in parser]
        assert "".join(seen) == "Light is on"
    else:
        with pytest.raises(ProviderStreamError, match="unfinished legacy output item"):
            async for delta in parser:
                seen.append(delta.get("content", ""))
        assert not any(seen)


@pytest.mark.parametrize(
    "part_frame",
    [
        event("response.output_text.delta", content_index=0, delta="Light is "),
        event(
            "response.content_part.added",
            content_index=0,
            part=SimpleNamespace(type="output_text", text=""),
        ),
        event(
            "response.content_part.done",
            content_index=0,
            part=SimpleNamespace(type="output_text", text="Light is on"),
        ),
    ],
)
async def test_anonymous_numbered_part_can_complete_its_open_indexed_message(part_frame):
    previous = SimpleNamespace(
        type="message", id="previous", role="assistant", content=[]
    )
    item = SimpleNamespace(
        type="message",
        id="message",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="Light is on")],
    )
    frames = [
        event("response.output_item.added", output_index=0, item=previous),
        event("response.output_item.done", output_index=0, item=previous),
        event("response.output_item.added", output_index=1, item=item),
        part_frame,
        event("response.output_item.done", output_index=1, item=item),
        event("response.completed", response=SimpleNamespace(output=[previous, item])),
    ]
    assert [frame async for frame in ordered_output_events(stream(frames))] == frames


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("part_kind", ["output_text", "refusal"])
async def test_anonymous_fragments_share_one_item_and_reconcile_terminal(indexed, part_kind):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )
    from custom_components.extended_openai_conversation_responses.provider_output_budget import (
        MAX_OUTPUT_ITEMS,
    )

    field = "text" if part_kind == "output_text" else "refusal"
    count = MAX_OUTPUT_ITEMS + 1
    item = SimpleNamespace(
        type="message", role="assistant", id="answer", status="completed",
        content=[SimpleNamespace(type=part_kind, **{field: "x" * count + "!"})],
    )
    frames = []
    if indexed:
        frames.append(event("response.output_item.added", output_index=0, item=item))
    for _ in range(count):
        frames.append(event(f"response.{part_kind}.delta", delta="x"))
    if indexed:
        frames.append(event("response.output_item.done", output_index=0, item=item))
    frames.append(event("response.completed", response=SimpleNamespace(output=[item], usage=None)))
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    chunks = [
        delta["content"]
        async for delta in entity._transform_responses_stream(SimpleNamespace(content=[]), stream(frames))
        if "content" in delta
    ]
    assert "".join(chunks) == "x" * count + "!"


@pytest.mark.parametrize("case", ["conflict", "multiple", "non-assistant"])
async def test_implicit_anonymous_terminal_rejects_inconsistent_messages(case):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    item = SimpleNamespace(
        type="message", role="user" if case == "non-assistant" else "assistant", id="answer",
        content=[SimpleNamespace(type="output_text", text="off" if case == "conflict" else "online")],
    )
    output = [item, item] if case == "multiple" else [item]
    frames = [
        event("response.output_text.delta", delta="on"),
        event("response.completed", response=SimpleNamespace(output=output, usage=None)),
    ]
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    with pytest.raises(ProviderStreamError):
        _ = [delta async for delta in entity._transform_responses_stream(SimpleNamespace(content=[]), stream(frames))]


@pytest.mark.parametrize("completion", ["part", "item"])
@pytest.mark.parametrize("part_kind", ["output_text", "refusal"])
async def test_conflicting_text_snapshot_cannot_supply_a_suffix(completion, part_kind):
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    field = "text" if part_kind == "output_text" else "refusal"
    snapshot = {field: "Light is off"}
    item = SimpleNamespace(
        type="message",
        content=[SimpleNamespace(type=part_kind, **snapshot)],
    )
    frames = [
        event("response.output_item.added", output_index=0, item=item),
        event(
            f"response.{part_kind}.delta",
            output_index=0,
            content_index=0,
            delta="Light is on",
        ),
    ]
    if completion == "part":
        frames.append(
            event(
                f"response.{part_kind}.done",
                output_index=0,
                content_index=0,
                **snapshot,
            )
        )
    frames.extend(
        [
            event("response.output_item.done", output_index=0, item=item),
            event("response.completed", response=SimpleNamespace(usage=None)),
        ]
    )
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    seen = []
    with pytest.raises(ProviderStreamError, match="completed message text conflicts"):
        async for delta in entity._transform_responses_stream(
            SimpleNamespace(content=[]), stream(frames)
        ):
            seen.append(delta.get("content", ""))
    assert not any(seen)


async def test_later_part_waits_for_completed_earlier_text():
    from custom_components.extended_openai_conversation_responses.entity import (
        ExtendedOpenAIBaseLLMEntity,
    )

    item = SimpleNamespace(
        type="message",
        phase="final_answer",
        content=[
            SimpleNamespace(type="output_text", text="Status: "),
            SimpleNamespace(type="output_text", text="Off."),
        ],
    )
    frames = [
        event("response.output_item.added", output_index=0, item=item),
        event(
            "response.output_text.delta", output_index=0, content_index=0, delta="St"
        ),
        event(
            "response.output_text.delta", output_index=0, content_index=1, delta="Off"
        ),
        event(
            "response.output_text.done", output_index=0, content_index=1, text="Off."
        ),
        event("response.output_item.done", output_index=0, item=item),
        event("response.completed", response=SimpleNamespace(usage=None)),
    ]
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    deltas = [
        delta.get("content", "")
        async for delta in entity._transform_responses_stream(
            SimpleNamespace(content=[]),
            stream(frames),
        )
    ]
    assert "".join(deltas) == "Status: Off."


async def test_terminal_snapshot_conflicting_with_completed_message_is_rejected():
    completed = SimpleNamespace(
        id="message",
        type="message",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="Light is on")],
    )
    conflicting = SimpleNamespace(
        **{**vars(completed), "content": [SimpleNamespace(type="output_text", text="Light is off")]},
    )
    frames = [
        event("response.output_item.done", output_index=0, item=completed),
        event("response.completed", response=SimpleNamespace(output=[conflicting])),
    ]
    with pytest.raises(ProviderStreamError, match="terminal output conflicts"):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("conflict", [None, "status", "query", "url", "pattern"])
async def test_hosted_search_terminal_metadata_must_describe_the_same_search(
    indexed, conflict
):
    index = {"output_index": 0} if indexed else {}
    original_action = SimpleNamespace(
        type="search", query="weather", url=None, pattern=None
    )
    final_action = SimpleNamespace(**vars(original_action))
    fields = {"id": "search_1", "type": "web_search_call"}
    streamed = SimpleNamespace(**fields, status="completed", action=original_action)
    terminal = SimpleNamespace(**fields, status="completed", action=final_action)
    if conflict == "status":
        terminal.status = "failed"
    elif conflict is not None:
        setattr(original_action, conflict, "original")
        setattr(final_action, conflict, "changed")
    else:
        final_action.url = "https://example.test/weather"

    done = event("response.output_item.done", item=streamed, **index)
    completed = event("response.completed", response=SimpleNamespace(output=[terminal]))
    validations, searches = [], []
    parsed = ordered_output_events(
        stream([done, completed]),
        validate_native=lambda item: validations.append(getattr(item.action, "url", None)),
        record_web_search=lambda: searches.append(True),
    )
    if conflict:
        with pytest.raises(ProviderStreamError, match=f"hosted search {'status' if conflict == 'status' else 'action'}"):
            _ = [frame async for frame in parsed]
        assert streamed.action is original_action
        assert streamed.status == "completed"
    else:
        assert [frame async for frame in parsed][-2:] == [done, completed]
        assert streamed.action is final_action
        assert validations == [None, final_action.url]
    assert searches == [True]


@pytest.mark.parametrize("indexed", [False, True])
async def test_terminal_annotations_are_validated_without_replaying_message_text(
    indexed,
):
    index = {"output_index": 0} if indexed else {}
    fields = {"id": "answer", "type": "message", "role": "assistant"}
    text = "Weather from the forecast."
    streamed = SimpleNamespace(
        **fields, content=[SimpleNamespace(type="output_text", text=text)]
    )
    final = SimpleNamespace(
        **fields,
        content=[
            SimpleNamespace(
                type="output_text",
                text=text,
                annotations=[SimpleNamespace(type="url_citation", url="https://example.test")],
            )
        ],
    )
    validations = []
    done = event("response.output_item.done", item=streamed, **index)
    completed = event("response.completed", response=SimpleNamespace(output=[final]))
    parsed = [
        frame
        async for frame in ordered_output_events(
            stream([done, completed]),
            validate_native=lambda item: validations.append(
                getattr(item.content[0], "annotations", None)
            ),
        )
    ]
    assert [frame for frame in parsed if frame.type.endswith(".done")] == [done]
    assert parsed[-1] is completed
    assert streamed.content[0].annotations == final.content[0].annotations
    assert validations == [None, final.content[0].annotations]


@pytest.mark.parametrize(
    "case,reason",
    [
        ("ambiguous-parts", "ambiguous message part"),
        ("missing-part", "missing a streamed part"),
        ("unsupported-replacement", "conflicting completed message content part"),
        ("refusal-replacement", "conflicting completed message content part"),
        ("phase", "conflicting assistant message phase"),
    ],
)
def test_message_assembler_rejects_terminal_reinterpretation(case, reason):
    message = ResponseMessageText()
    message.start(SimpleNamespace(phase="commentary"))
    index = {} if case == "ambiguous-parts" else {
        "content_index": 1 if case == "missing-part" else 0
    }
    immediate = message.observe(event("response.output_text.delta", delta="Draft", **index))
    assert immediate == ("" if case == "missing-part" else "Draft")
    parts = [SimpleNamespace(type="output_text", text="Draft")]
    if case == "ambiguous-parts":
        parts.append(SimpleNamespace(type="output_text", text=" Extra"))
    elif case == "unsupported-replacement":
        parts[0] = SimpleNamespace(type="unknown_provider_part")
    elif case == "refusal-replacement":
        parts[0] = SimpleNamespace(type="refusal", refusal="Draft")
    terminal = SimpleNamespace(
        phase="final_answer" if case == "phase" else "commentary", content=parts
    )
    published = []
    with pytest.raises(ProviderStreamError, match=reason):
        published.extend(message.complete(terminal))
    assert published == []


def test_message_assembler_never_reopens_a_completed_part():
    message = ResponseMessageText()
    message.start(SimpleNamespace(phase="final_answer"))
    assert message.observe(event("response.output_text.delta", content_index=0, delta="")) == ""
    assert message.observe(event("response.content_part.done", content_index=0, part=SimpleNamespace(type="output_text", text="Ready."))) == ""
    with pytest.raises(ProviderStreamError, match="text delta after completed"):
        message.observe(event("response.output_text.delta", content_index=0, delta=" Changed"))
    assert list(message.complete(SimpleNamespace(phase=None))) == ["Ready."]


@pytest.mark.parametrize("repeat_opener", [True, False])
async def test_legacy_stream_cannot_reassign_an_active_item(repeat_opener):
    added = "response.output_item.added"
    message = SimpleNamespace(type="message", id="legacy", role="assistant")
    if repeat_opener:
        frames = [event(added, item=message), event(added, item=message)]
        expected = "unfinished legacy output item"
    else:
        tool = SimpleNamespace(
            type="function_call", id="legacy", name="probe", call_id="call", arguments="{}"
        )
        frames = [event(added, item=message), event("response.output_item.done", item=tool)]
        expected = "conflicting legacy output item"
    published = []
    with pytest.raises(ProviderStreamError, match=expected):
        async for frame in ordered_output_events(stream(frames)):
            published.append(frame)
    assert published == frames[:1]


@pytest.mark.parametrize("terminal_only", [False, True])
async def test_recovered_terminal_message_is_validated_before_presentation(
    terminal_only,
):
    item = SimpleNamespace(
        type="message",
        id="recovered",
        role="assistant",
        content=[
            SimpleNamespace(type="output_text", text="Arrived safely.", annotations=[])
        ],
    )
    delta = event("response.output_text.delta", delta="Arrived")
    terminal = event(
        "response.completed",
        response=SimpleNamespace(status="completed", output=[item]),
    )
    seen = []

    def validate(native):
        assert native is item
        seen.append(native)

    preceding = [] if terminal_only else [delta]
    frames = []
    async for frame in ordered_output_events(
        stream([*preceding, terminal]), validate_native=validate
    ):
        if frame.type == "response.output_item.done":
            assert seen == [item]
            assert frame.item is item
        frames.append(frame)
    assert seen == [item]
    assert frames[-1] is terminal
    assert [
        frame.item for frame in frames if frame.type == "response.output_item.done"
    ] == [item]


async def test_legacy_terminal_message_cannot_reuse_a_completed_message_id():
    item = SimpleNamespace(
        type="message",
        id="reused",
        role="assistant",
        content=[SimpleNamespace(type="output_text", text="First.", annotations=[])],
    )
    first = event("response.output_item.done", item=item)
    second = event("response.output_text.delta", delta="Second.")
    replayed = SimpleNamespace(
        **{
            **vars(item),
            "content": [
                SimpleNamespace(type="output_text", text="Second.", annotations=[])
            ],
        }
    )
    terminal = event(
        "response.completed",
        response=SimpleNamespace(status="completed", output=[item, replayed]),
    )
    validated = Mock()
    with pytest.raises(ProviderStreamError, match="repeated completed output item"):
        async for frame in ordered_output_events(
            stream([first, second, terminal]), validate_native=validated
        ):
            assert frame is not terminal
    validated.assert_called_once_with(item)


async def test_unindexed_hosted_search_completion_reports_provider_usage():
    completion = event("response.web_search_call.completed", item_id="search-1")
    record = Mock()
    assert [
        frame
        async for frame in ordered_output_events(
            stream([completion]), record_web_search=record
        )
    ] == [completion]
    record.assert_called_once_with()


async def test_provider_adapter_accepts_async_iterators_without_explicit_close():
    class Iterator:
        def __init__(self, frames):
            self._frames = iter(frames)

        def __aiter__(self):
            return self

        async def __anext__(self):
            value = next(self._frames, None)
            if value is None:
                raise StopAsyncIteration
            return value

    frames = [event("response.created"), event("response.completed")]
    assert [frame async for frame in ordered_output_events(Iterator(frames))] == frames


def test_message_assembly_ignores_unsupported_content_and_retains_text_offsets():
    message = ResponseMessageText()
    message.start(SimpleNamespace(phase="final_answer"))
    part = SimpleNamespace(type="provider_metadata")
    assert (
        message.observe(event("response.content_part.done", content_index=0, part=part))
        == ""
    )
    assert message.received_length(0) == 0
    assert (
        message.observe(
            event("response.output_text.delta", content_index=1, delta="Ready")
        )
        == ""
    )
    assert message.received_length(1) == 5
    assert list(
        message.complete(
            SimpleNamespace(
                phase="final_answer",
                content=[part, SimpleNamespace(type="output_text", text="Ready now.")],
            )
        )
    ) == ["Ready", " now."]


@pytest.mark.parametrize(
    ("conflict", "reason"),
    [
        ("restart", "started before"),
        ("type", "conflicting message content"),
        ("text", "invalid message text"),
    ],
)
def test_message_assembly_rejects_invalid_incremental_content(conflict, reason):
    message = ResponseMessageText()
    opened = SimpleNamespace(phase="final_answer")
    message.start(opened)
    assert (
        message.observe(event("response.output_text.delta", delta="Visible"))
        == "Visible"
    )
    with pytest.raises(ProviderStreamError, match=reason):
        if conflict == "restart":
            message.start(opened)
        elif conflict == "type":
            message.observe(event("response.refusal.delta", delta="I cannot"))
        else:
            message.observe(event("response.output_text.delta", delta=None))
    assert message.received_length(None) == len("Visible")


@pytest.mark.parametrize("kind", ["output_text", "refusal"])
def test_message_role_cannot_change_after_streaming(kind):
    message = ResponseMessageText()
    message.start(SimpleNamespace(phase="final_answer", role="assistant"))
    assert (
        message.observe(event(f"response.{kind}.delta", delta="Original")) == "Original"
    )
    with pytest.raises(ProviderStreamError, match="conflicting assistant message role"):
        list(message.complete(SimpleNamespace(phase="final_answer", role="user")))


def test_legacy_refusal_objects_are_converted_to_message_text():
    class Refused:
        def __str__(self):
            return "Requested action was refused."

    message = ResponseMessageText()
    message.start(SimpleNamespace(phase="final_answer", role="assistant"))
    part = SimpleNamespace(type="refusal", refusal=Refused())
    assert message.observe(event("response.content_part.done", part=part)) == ""
    terminal = SimpleNamespace(type="refusal", refusal=str(part.refusal))
    assert list(
        message.complete(
            SimpleNamespace(phase="final_answer", role="assistant", content=[terminal])
        )
    ) == ["Requested action was refused."]


@pytest.mark.parametrize("terminal_field", ["absent", "status_only", "action_only"])
async def test_hosted_search_can_omit_unchanged_terminal_metadata(terminal_field):
    base = {"id": "search_one", "type": "web_search_call"}
    original_action = SimpleNamespace(type="search", query="weather")
    streamed = SimpleNamespace(**base, status="completed", action=original_action)
    terminal = SimpleNamespace(**base)
    if terminal_field == "status_only":
        terminal.status = "completed"
    elif terminal_field == "action_only":
        streamed.action = None
        terminal.action = original_action
    frames = [
        event("response.output_item.done", output_index=0, item=streamed),
        event("response.completed", response=SimpleNamespace(output=[terminal])),
    ]
    result = [frame async for frame in ordered_output_events(stream(frames))]
    assert [frame.type for frame in result] == [
        "response.output_item.added",
        "response.output_item.done",
        "response.completed",
    ]
    assert result[1:] == frames
    assert streamed.status == "completed"
    assert streamed.action is original_action


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("in_progress", "unfinished terminal assistant message"),
        ("incomplete", "terminal output conflicts with streamed items"),
    ],
)
async def test_terminal_message_must_be_finished_even_when_content_matches(
    status, reason
):
    base = {"id": "msg", "type": "message", "role": "assistant", "content": []}
    frames = [
        event(
            "response.output_item.done", output_index=0, item=SimpleNamespace(**base)
        ),
        event(
            "response.completed",
            response=SimpleNamespace(output=[SimpleNamespace(**base, status=status)]),
        ),
    ]
    with pytest.raises(ProviderStreamError, match=reason):
        _ = [frame async for frame in ordered_output_events(stream(frames))]


@pytest.mark.parametrize(
    "late_kind", ["response.output_text.done", "response.function_call_arguments.done"]
)
async def test_late_indexed_frames_keep_legacy_completed_item_closed(late_kind):
    if late_kind == "response.output_text.done":
        part = SimpleNamespace(type="output_text", text="Ready.")
        finished = SimpleNamespace(
            type="message", id="legacy", role="assistant", content=[part]
        )
        payload = {"text": "Ready.", "content_index": 0}
    else:
        finished = SimpleNamespace(
            type="function_call",
            id="legacy",
            name="probe",
            call_id="call",
            arguments="{}",
        )
        payload = {"arguments": "{}"}
    done = event("response.output_item.done", item=finished)
    late = event(late_kind, item_id="legacy", output_index=0, **payload)
    terminal = event("response.completed", response=SimpleNamespace(output=[finished]))
    result = [
        frame async for frame in ordered_output_events(stream([done, late, terminal]))
    ]
    assert result == (
        [done, terminal] if "output_text" in late_kind else [done, late, terminal]
    )
