"""Provider output limits fail before executable calls or retained replay data."""

from types import SimpleNamespace as NS

import pytest

from custom_components.extended_openai_conversation_responses import (
    provider_output_budget as limits,
)
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
)
from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
)
from custom_components.extended_openai_conversation_responses.non_streaming import (
    completed_chat_chunks,
    completed_responses_events,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)
from custom_components.extended_openai_conversation_responses.responses_stream_order import (
    ordered_output_events,
)
from custom_components.extended_openai_conversation_responses.usage import RequestUsage
from tests.test_function_tool_error_recovery import _chat_log


def chunk(arguments=None, finish=None, content=None):
    calls = (
        [
            NS(
                index=0,
                id="call" if finish else None,
                function=NS(name="effect" if finish else None, arguments=arguments),
            )
        ]
        if arguments is not None
        else None
    )
    return NS(
        choices=[
            NS(
                delta=NS(content=content, refusal=None, tool_calls=calls),
                finish_reason=finish,
            )
        ],
        usage=None,
    )


async def source(values):
    for value in values:
        yield value


def events(arguments):
    item = NS(
        type="function_call",
        id="item",
        call_id="call",
        name="effect",
        arguments=arguments,
    )
    return [
        NS(
            type="response.output_item.added",
            output_index=0,
            item=NS(**{**vars(item), "arguments": ""}),
        ),
        NS(
            type="response.function_call_arguments.delta",
            output_index=0,
            item_id="item",
            delta=arguments,
        ),
        NS(type="response.output_item.done", output_index=0, item=item),
        NS(type="response.completed", response=NS(usage=None)),
    ]


async def parse(hass, mode, values):
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = NS(data={})
    log = _chat_log(hass)
    parser = (
        entity._transform_chat_stream
        if mode == "chat"
        else entity._transform_responses_stream
    )
    return [value async for value in parser(log, values)]


@pytest.mark.parametrize(
    ("mode", "malformed"),
    [
        ("chat", NS(choices={"0": "bad"})),
        ("chat", NS(choices=[NS(finish_reason=[])])),
        ("chat", NS(choices=[NS(delta=[])])),
        ("chat", chunk(content="malformed \ud800")),
        ("chat", chunk(content=[{"type": "output_text", "text": "\ud800"}])),
        ("chat", NS(choices=[NS(delta=NS(refusal="\ud800"))])),
        (
            "chat",
            NS(choices=[NS(delta=NS(tool_calls=[NS(index=0, function=NS(arguments={}))]))]),
        ),
        (
            "chat",
            NS(
                choices=[
                    NS(delta=NS(tool_calls=[NS(index=0, id="\ud800", function=NS())]))
                ]
            ),
        ),
        ("responses", NS(type=[], usage={"output_tokens": 3})),
        ("responses", NS(type="response.output_item.added", item=NS(type="message", id=[]))),
        (
            "responses",
            NS(type="response.output_text.delta", output_index=0, delta="\ud800"),
        ),
        (
            "responses",
            NS(type="response.refusal.done", output_index=0, refusal="\ud800"),
        ),
        (
            "responses",
            NS(
                type="response.output_item.done",
                output_index=0,
                item=NS(type="function_call", call_id="\ud800", name="test", arguments="{}"),
            ),
        ),
        ("responses", NS(type="response.incomplete", response=[])),
        (
            "responses",
            NS(type="response.output_item.done", output_index=0,
               item=NS(type="function_call", call_id="c", arguments="{}")),
        ),
    ],
)
async def test_malformed_envelope_keeps_usage_and_raises_provider_error(hass, mode, malformed):
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = NS(data={})
    measurement = RequestTokenMeasurements()
    first_usage = {"input_tokens": 12, "output_tokens": 2}
    tail_usage = {"output_tokens": 5}
    if mode == "chat":
        parser = entity._transform_chat_stream
        first = NS(choices=[], usage=first_usage)
        tail = NS(choices=[], usage=tail_usage)
    else:
        parser = entity._transform_responses_stream
        first = NS(type="response.usage", usage=first_usage)
        tail = NS(type="response.usage.updated", usage=tail_usage)
    result = source([first, malformed, tail])
    with pytest.raises(ProviderStreamError) as failure:
        async for event in parser(_chat_log(hass), result, measurement):
            assert "tool_calls" not in event
    assert failure.value.type == "invalid_event_sequence"
    assert measurement.reported == RequestUsage(12, 5, 17)


def test_repeated_snapshots_charge_work_without_increasing_retention(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_WORK", 190)
    budget = limits.ProviderOutputBudget()
    snapshot = NS(type="response.output_text.done", output_index=0, text="x" * 100)
    budget.responses_event(snapshot)
    assert budget.total == 100
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        budget.responses_event(snapshot)
    assert budget.total == 100


@pytest.mark.parametrize("shape", ["depth", "breadth"])
async def test_unbounded_sdk_annotation_is_rejected_before_being_presented(
    monkeypatch, shape
):
    if shape == "depth":
        monkeypatch.setattr(limits, "MAX_OUTPUT_DEPTH", 8)
        annotation = []
        annotation.append(annotation)
    else:
        monkeypatch.setattr(limits, "MAX_OUTPUT_NODES", 16)
        annotation = {"sources": [None] * 20}
    piece = NS(
        type="response.output_text.annotation.added",
        output_index=0,
        annotation=annotation,
    )
    with pytest.raises(ProviderStreamError) as failure:
        async for frame in ordered_output_events(source([piece])):
            pytest.fail(f"unsafe provider annotation was presented as {frame.type}")
    assert failure.value.type == "output_limit_exceeded"


@pytest.mark.parametrize("kind", ["annotation", "argument-snapshot"])
async def test_inadmissible_stream_snapshot_never_reaches_tool_or_text_consumer(
    monkeypatch, kind
):
    if kind == "annotation":
        offending = NS(type="response.output_text.annotation.added", output_index=0)
        reason = "output text annotation missing"
    else:
        monkeypatch.setattr(limits, "MAX_ARGUMENT_CHARACTERS", 12)
        offending = NS(
            type="response.function_call_arguments.done",
            output_index=0,
            arguments='{"filter":"too long"}',
        )
        reason = "local safety limits"
    with pytest.raises(ProviderStreamError, match=reason):
        async for frame in ordered_output_events(source([offending])):
            pytest.fail(f"invalid frame was presented as {frame.type}")


def test_chat_tool_identity_has_its_own_character_limit(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 40)
    budget = limits.ProviderOutputBudget()
    oversized = NS(index=0, id="c" * 41, function=NS(name="read", arguments="{}"))
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        budget.chat_delta(NS(tool_calls=[oversized]))
    assert not budget.items


def test_unnamed_responses_items_cannot_allocate_separate_content_slots_forever(
    monkeypatch,
):
    monkeypatch.setattr(limits, "MAX_OUTPUT_ITEMS", 2)
    budget = limits.ProviderOutputBudget()
    for index in (0, 1):
        budget.reserve_response_item(index)
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        budget.reserve_response_item(2)
    assert len(budget.items) == 2


def test_oversized_responses_text_is_rejected_before_unicode_scan(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 100)
    monkeypatch.setattr(
        limits, "has_surrogate", lambda _: pytest.fail("Oversized text was scanned")
    )
    budget = limits.ProviderOutputBudget()
    event = NS(type="response.output_text.delta", output_index=0, delta="é" * 101)
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        budget.responses_event(event)


async def test_terminal_metadata_is_admitted_before_reconciling_streamed_items(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 1024)
    original = NS(type="output_text", text="hello", annotations=[])
    streamed = NS(type="message", id="message", role="assistant", content=[original])
    terminal = NS(
        type="message", id="message", role="assistant",
        content=[NS(type="output_text", text="hello", annotations=["x" * 2000])],
    )
    values = source([
        NS(type="response.output_item.added", output_index=0, item=streamed),
        NS(type="response.output_item.done", output_index=0, item=streamed),
        NS(type="response.completed", response=NS(output=[terminal])),
    ])
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [event async for event in ordered_output_events(values)]
    assert original.annotations == []


def test_empty_chat_tool_fragments_still_consume_the_normalization_budget(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_NODES", 2)
    fragments = [NS(index=0, id=None, function=NS(name=None, arguments=None))] * 3
    budget = limits.ProviderOutputBudget()
    with pytest.raises(ProviderStreamError, match="safety limits"):
        budget.chat_delta(NS(content=None, refusal=None, tool_calls=fragments))
    assert not budget.items


def test_distinct_responses_content_parts_cannot_bypass_item_budget(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_ITEMS", 2)
    budget = limits.ProviderOutputBudget()
    for part in (0, 1):
        budget.responses_event(
            NS(type="response.output_text.delta", output_index=0, content_index=part, delta="a")
        )
    with pytest.raises(ProviderStreamError, match="safety limits"):
        budget.responses_event(
            NS(type="response.output_text.delta", output_index=0, content_index=2, delta="a")
        )
    assert budget.total == 2


def test_streaming_message_accepts_a_content_placeholder_only_at_opening():
    budget = limits.ProviderOutputBudget()
    item = NS(type="message", id="item-1", content=None)
    budget.responses_event(NS(type="response.output_item.added", output_index=0, item=item))
    with pytest.raises(ProviderStreamError, match="message content must be an array"):
        budget.responses_event(NS(type="response.output_item.done", output_index=0, item=item))


@pytest.mark.parametrize("mode", ["chat", "responses"])
@pytest.mark.parametrize("streaming", [False, True])
async def test_oversized_arguments_never_become_executable(
    hass, monkeypatch, mode, streaming
):
    monkeypatch.setattr(limits, "MAX_ARGUMENT_CHARACTERS", 64)
    arguments = '{"payload":"' + "x" * 100 + '"}'
    if streaming:
        values = source(
            [chunk(arguments, "tool_calls")] if mode == "chat" else events(arguments)
        )
    elif mode == "chat":
        values = completed_chat_chunks(
            NS(
                choices=[
                    NS(
                        message=NS(
                            content=None,
                            refusal=None,
                            tool_calls=[
                                NS(
                                    id="call",
                                    function=NS(name="effect", arguments=arguments),
                                )
                            ],
                        ),
                        finish_reason="tool_calls",
                    )
                ],
                usage=None,
            )
        )
    else:
        values = completed_responses_events(
            NS(output=[events(arguments)[2].item], status="completed", usage=None)
        )
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        await parse(hass, mode, values)


@pytest.mark.parametrize("fragments", [1, 10, 100])
@pytest.mark.parametrize("mode", ["chat", "responses"])
async def test_chunk_boundaries_preserve_logical_argument_admission(
    hass, monkeypatch, mode, fragments
):
    arguments = '{"payload":"' + "x" * 1000 + '"}'
    monkeypatch.setattr(limits, "MAX_ARGUMENT_CHARACTERS", len(arguments))
    parts = [arguments[i : i + fragments] for i in range(0, len(arguments), fragments)]
    if mode == "chat":
        values = [chunk(part) for part in parts] + [chunk("", "tool_calls")]
    else:
        template = events(arguments)
        values = (
            [template[0]]
            + [
                NS(
                    type="response.function_call_arguments.delta",
                    output_index=0,
                    item_id="item",
                    delta=part,
                )
                for part in parts
            ]
            + template[2:]
        )
    result = await parse(hass, mode, source(values))
    calls = [call for value in result for call in value.get("tool_calls", [])]
    assert len(calls) == 1
    assert calls[0].tool_args == {"payload": "x" * 1000}


@pytest.mark.parametrize(
    "ceiling",
    [
        "MAX_BUFFERED_CHARACTERS",
        "MAX_BUFFERED_EVENTS",
        "MAX_OUTPUT_ITEMS",
        "MAX_OUTPUT_EVENTS",
    ],
)
async def test_unfinished_leader_cannot_retain_unbounded_backlog(monkeypatch, ceiling):
    monkeypatch.setattr(
        limits, ceiling, 512 if ceiling == "MAX_BUFFERED_CHARACTERS" else 4
    )
    closed = []
    consumed = []

    async def input_events():
        try:
            yield NS(
                type="response.output_item.added",
                output_index=0,
                item=NS(type="message", id="first"),
            )
            for index in range(1, 20):
                consumed.append(index)
                yield NS(
                    type="response.output_item.added",
                    output_index=index,
                    item=NS(type="message", id=f"later{index}"),
                )
                yield NS(
                    type="response.output_text.delta",
                    output_index=index,
                    delta="x" * 100,
                )
        finally:
            closed.append(True)

    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [event async for event in ordered_output_events(input_events())]
    assert closed == [True]
    assert len(consumed) < 20


async def test_native_reasoning_is_bounded_before_replay_retention(hass, monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 512)
    item = NS(type="reasoning", id="reasoning", encrypted_content="secret" * 1000)
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        await parse(
            hass,
            "responses",
            source([NS(type="response.output_item.done", output_index=0, item=item)]),
        )


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("prior", [None, "synthetic-small"])
@pytest.mark.parametrize("large", [1600, 2300])
async def test_reconciled_reasoning_is_counted_once_per_item(
    monkeypatch, indexed, prior, large
):
    def reasoning(id_, ciphertext):
        return NS(type="reasoning", id=id_, summary=[], encrypted_content=ciphertext)

    before = [reasoning("test-a", "a" * large), reasoning("test-b", prior)]
    after = [reasoning("test-a", None), reasoning("test-b", "b" * large)]
    ceiling = 4096
    assert limits.output_weight(before, ceiling) < ceiling
    assert limits.output_weight(after, ceiling) < ceiling
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", ceiling)
    frames = [
        NS(
            type="response.output_item.done",
            item=item,
            **({"output_index": i} if indexed else {}),
        )
        for i, item in enumerate(before)
    ]
    terminal = NS(type="response.completed", response=NS(output=after))
    ordered = ordered_output_events(source([*frames, terminal]))
    if large == 2300:
        with pytest.raises(ProviderStreamError, match="local safety limits"):
            _ = [frame async for frame in ordered]
    else:
        assert [frame async for frame in ordered][-1] is terminal
        assert [item.encrypted_content for item in before] == ["a" * large, "b" * large]


async def test_reasoning_replacement_still_charges_both_wire_snapshots(monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 4096)
    monkeypatch.setattr(limits, "MAX_OUTPUT_WORK", 4096)
    before = NS(
        type="reasoning", id="test-reason", summary=[], encrypted_content="a" * 2300
    )
    after = NS(
        type="reasoning", id="test-reason", summary=[], encrypted_content="b" * 2300
    )
    frames = [
        NS(type="response.output_item.done", item=before, output_index=0),
        NS(type="response.completed", response=NS(output=[after])),
    ]
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [frame async for frame in ordered_output_events(source(frames))]


def test_repeated_native_snapshots_and_refusal_completion_are_not_new_content():
    budget = limits.ProviderOutputBudget()
    item = NS(
        type="message", id="msg", content=[NS(type="refusal", refusal="x" * 1000)]
    )
    budget.responses_event(
        NS(type="response.output_item.added", output_index=0, item=item)
    )
    before = budget.total
    for delta in ["x" * 500, "x" * 500]:
        budget.responses_event(
            NS(
                type="response.refusal.delta",
                output_index=0,
                content_index=0,
                delta=delta,
            )
        )
    budget.responses_event(
        NS(
            type="response.refusal.done",
            output_index=0,
            content_index=0,
            refusal="x" * 1000,
        )
    )
    budget.responses_event(
        NS(type="response.output_item.done", output_index=0, item=item)
    )
    assert budget.total == before


async def test_argument_oracle_detects_removed_ceiling(hass, monkeypatch):
    original = limits.ProviderOutputBudget._account

    def bypass(self, key, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(limits, "MAX_ARGUMENT_CHARACTERS", 10**9)
            return original(self, key, **kwargs)

    monkeypatch.setattr(limits.ProviderOutputBudget, "_account", bypass)
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        await test_oversized_arguments_never_become_executable(
            hass, monkeypatch, "chat", True
        )


async def test_backlog_reservation_is_released_before_later_interleaving(monkeypatch):
    monkeypatch.setattr(limits, "MAX_BUFFERED_EVENTS", 2)

    def item(kind, index):
        return NS(
            type=kind, output_index=index, item=NS(type="message", id=f"msg{index}")
        )

    values = [
        item("response.output_item.added", 0),
        item("response.output_item.added", 1),
        NS(type="response.output_text.delta", output_index=1, delta="a"),
        item("response.output_item.done", 0),
        item("response.output_item.added", 2),
        NS(type="response.output_text.delta", output_index=2, delta="b"),
        item("response.output_item.done", 1),
        item("response.output_item.done", 2),
        NS(type="response.completed"),
    ]
    result = [event async for event in ordered_output_events(source(values))]
    assert [
        event.delta for event in result if event.type == "response.output_text.delta"
    ] == ["a", "b"]
    assert [
        event.output_index
        for event in result
        if event.type == "response.output_item.done"
    ] == [0, 1, 2]


async def test_backlog_oracle_detects_missing_admission(monkeypatch):
    monkeypatch.setattr(limits.ProviderOutputBudget, "buffer", lambda *_: 0)
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        await test_unfinished_leader_cannot_retain_unbounded_backlog(
            monkeypatch, "MAX_BUFFERED_CHARACTERS"
        )


async def test_real_provider_loop_closes_oversized_source_without_dispatch(
    hass, monkeypatch
):
    from tests.test_conversation_provider_loop_contracts import _provider_fixture

    monkeypatch.setattr(limits, "MAX_ARGUMENT_CHARACTERS", 64)
    closed = []

    class Stream:
        def __aiter__(self):
            return source(events('{"payload":"' + "secret" * 100 + '"}'))

        async def close(self):
            closed.append(True)

    agent, client, _, _, invoke = _provider_fixture(hass, monkeypatch, [Stream()])
    result = await invoke()
    assert result.response.error_code is not None
    agent._execute_function_tool.assert_not_awaited()
    assert client.responses.create.await_count == 1
    assert closed == [True]


async def test_native_empty_scalar_flood_is_not_zero_cost(hass, monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 512)
    item = NS(type="reasoning", id="item", summary=[""] * 1000)
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        await parse(
            hass,
            "responses",
            source([NS(type="response.output_item.done", output_index=0, item=item)]),
        )


@pytest.mark.parametrize("has_identity", [False, True])
async def test_unindexed_starts_cannot_bypass_item_ceiling(monkeypatch, has_identity):
    monkeypatch.setattr(limits, "MAX_OUTPUT_ITEMS", 4)
    values = [
        NS(type=kind, item=NS(type="message", id=str(index) if has_identity else None))
        for index in range(5)
        for kind in ("response.output_item.added", "response.output_item.done")
    ]
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [event async for event in ordered_output_events(source(values))]


async def test_chat_reasoning_and_visible_text_share_the_output_limit(hass, monkeypatch):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 1024)
    entity = ExtendedOpenAIBaseLLMEntity.__new__(ExtendedOpenAIBaseLLMEntity)
    entity.subentry = NS(data={})
    first = chunk()
    first.choices[0].delta.reasoning_content = "a" * 600
    stream = source([first, chunk(content="b" * 600), chunk(finish="stop")])
    output = entity._transform_chat_stream(
        _chat_log(hass), stream, reasoning_route="synthetic"
    )
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        _ = [item async for item in output]


@pytest.mark.parametrize("mode", ["chat", "responses"])
async def test_small_fragments_cannot_evade_aggregate_output_ceiling(
    hass, monkeypatch, mode
):
    monkeypatch.setattr(limits, "MAX_OUTPUT_CHARACTERS", 1024)
    if mode == "chat":
        values = [
            chunk(content="a" * 600),
            chunk(content="b" * 600),
            chunk(finish="stop"),
        ]
    else:
        item = NS(type="message", id="msg", content=[])
        values = [
            NS(type="response.output_item.added", output_index=0, item=item),
            NS(type="response.output_text.delta", output_index=0, delta="a" * 600),
            NS(type="response.output_text.delta", output_index=0, delta="b" * 600),
            NS(type="response.output_item.done", output_index=0, item=item),
            NS(type="response.completed", response=NS(usage=None)),
        ]
    with pytest.raises(ProviderStreamError, match="local safety limits"):
        await parse(hass, mode, source(values))


async def test_aggregate_oracle_detects_counter_reset_between_chunks(hass, monkeypatch):
    original = limits.ProviderOutputBudget.chat_delta

    def reset_per_chunk(self, delta):
        self.total = 0
        return original(self, delta)

    monkeypatch.setattr(limits.ProviderOutputBudget, "chat_delta", reset_per_chunk)
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        await test_small_fragments_cannot_evade_aggregate_output_ceiling(
            hass, monkeypatch, "chat"
        )


async def test_reasoning_content_part_does_not_replace_or_prepend_the_answer(hass):
    from openai.types.responses import ResponseContentPartDoneEvent

    reasoning = ResponseContentPartDoneEvent.model_validate(
        {
            "type": "response.content_part.done",
            "output_index": 0,
            "content_index": 0,
            "item_id": "reasoning",
            "sequence_number": 2,
            "part": {"type": "reasoning_text", "text": "not for speech"},
        }
    )
    thought = NS(id="reasoning", type="reasoning", summary=[])
    answer = NS(id="answer", type="message", role="assistant", content=[])
    final = NS(
        **{
            **vars(answer),
            "content": [NS(type="output_text", text="All clear.", annotations=[])],
        }
    )
    events = [
        NS(type="response.output_item.added", output_index=0, item=thought),
        reasoning,
        NS(type="response.output_item.done", output_index=0, item=thought),
        NS(type="response.output_item.added", output_index=1, item=answer),
        NS(type="response.output_item.done", output_index=1, item=final),
        NS(type="response.completed", response=NS(usage=None)),
    ]
    deltas = await parse(hass, "responses", source(events))
    assert "".join(item.get("content") or "" for item in deltas) == "All clear."
