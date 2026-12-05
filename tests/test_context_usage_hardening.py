from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.extended_openai_conversation_responses import (
    context_usage_hardening,
)
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
    _capture_provider_usage,
    _serialized_characters,
    estimate_provider_input_tokens,
    measure_provider_input,
)
from custom_components.extended_openai_conversation_responses.usage import RequestUsage


def test_request_measurement_accepts_plain_text_and_legacy_content_parts():
    classify = context_usage_hardening._attachment_aware_input
    assert classify("Plain input") == ("Plain input", 0)
    original = [
        {
            "role": "user",
            "content": ["legacy", 3, {"type": "image_url", "image_url": "fixture"}],
        }
    ]
    projected, attachments = classify(original)
    assert projected[0]["content"] == ["legacy", "3"]
    assert attachments > 0
    assert original[0]["content"][-1]["image_url"] == "fixture"


async def test_usage_recovery_does_not_read_when_its_owner_is_already_cancelling():
    reached = False

    async def untouched():
        nonlocal reached
        reached = True
        yield object()

    async def owner():
        asyncio.current_task().cancel()
        await context_usage_hardening.async_recover_trailing_usage(
            untouched(), RequestTokenMeasurements()
        )

    with pytest.raises(asyncio.CancelledError):
        await asyncio.create_task(owner())
    assert not reached


def test_optional_provider_details_have_bounded_work_and_retention():
    from custom_components.extended_openai_conversation_responses.usage import (
        MAX_PROVIDER_USAGE_DETAIL_FIELDS,
    )

    class DetailCounts(dict):
        visited = 0

        def items(self):
            for entry in super().items():
                self.visited += 1
                yield entry

    measurements = RequestTokenMeasurements()
    for batch in range(3):
        details = DetailCounts({f"custom_{batch}_{i}": i + 1 for i in range(512)})
        details["cached_tokens"] = 2 if batch == 0 else 0
        _capture_provider_usage(
            measurements, {"input_tokens": 10, "input_tokens_details": details}
        )
        assert details.visited <= 2 * MAX_PROVIDER_USAGE_DETAIL_FIELDS
    assert measurements.reported.input_tokens == 10
    assert measurements.reported.cached_input_tokens == 0
    assert len(measurements.reported.details) <= 2 * MAX_PROVIDER_USAGE_DETAIL_FIELDS
    assert measurements.reported.details["input_custom_0_0"] == 1


def test_optional_omission_alone_does_not_make_zero_placeholder_mergeable():
    from custom_components.extended_openai_conversation_responses.usage import (
        MAX_PROVIDER_USAGE_DETAIL_FIELDS,
        OMITTED_PROVIDER_USAGE_DETAILS,
    )

    measurements = RequestTokenMeasurements()
    _capture_provider_usage(measurements, {
        "input_tokens": 40, "output_tokens": 20, "total_tokens": 60,
        "input_tokens_details": {"cached_tokens": 6},
    })
    previous = measurements.reported
    placeholder = {
        "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        "input_tokens_details": {
            f"unsupported_{n}": "unknown"
            for n in range(MAX_PROVIDER_USAGE_DETAIL_FIELDS + 1)
        },
    }
    _capture_provider_usage(measurements, placeholder)
    assert measurements.reported.details[OMITTED_PROVIDER_USAGE_DETAILS] == 1
    assert OMITTED_PROVIDER_USAGE_DETAILS not in previous.details
    assert (
        measurements.reported.input_tokens,
        measurements.reported.output_tokens,
        measurements.reported.total_tokens,
        measurements.reported.cached_input_tokens,
    ) == (40, 20, 60, 6)

    # A supported, explicitly reported detail zero makes the correction usable.
    placeholder["input_tokens_details"]["cached_tokens"] = 0
    _capture_provider_usage(measurements, placeholder)
    assert (
        measurements.reported.input_tokens,
        measurements.reported.output_tokens,
        measurements.reported.total_tokens,
        measurements.reported.cached_input_tokens,
    ) == (0, 0, 0, 0)
    assert measurements.reported.details == {OMITTED_PROVIDER_USAGE_DETAILS: 1}


@pytest.mark.parametrize(
    ("alias", "direction"),
    [
        ("input_tokens_details", "input"),
        ("prompt_tokens_details", "input"),
        ("output_tokens_details", "output"),
        ("completion_tokens_details", "output"),
    ],
)
def test_late_explicit_audio_zero_clears_previous_count(alias, direction):
    from custom_components.extended_openai_conversation_responses.usage import (
        MAX_PROVIDER_USAGE_DETAIL_FIELDS,
    )

    measurements = RequestTokenMeasurements()
    key = f"{direction}_audio_tokens"
    _capture_provider_usage(measurements, {alias: {"audio_tokens": 6}})
    assert measurements.reported.details[key] == 6

    correction = {
        f"unsupported_{index}": "unknown"
        for index in range(MAX_PROVIDER_USAGE_DETAIL_FIELDS)
    }
    correction["audio_tokens"] = 0
    _capture_provider_usage(measurements, {alias: correction})

    assert key not in measurements.reported.details


def test_ascii_serialization_skips_python_character_scan(monkeypatch) -> None:
    """ASCII payloads return exact counts without calling ord per character."""

    def fail_ord(_value):
        raise AssertionError("ASCII fast path should not scan characters")

    monkeypatch.setattr(context_usage_hardening, "ord", fail_ord, raising=False)

    characters, non_ascii = _serialized_characters(
        [{"role": "user", "content": "plain ascii text"}]
    )

    assert characters > 0
    assert non_ascii == 0


def test_shared_provider_measurement_matches_estimator() -> None:
    input_value = [{"role": "user", "content": "Hello café"}]
    tools = [{"type": "function", "name": "lookup"}]

    input_characters, tool_characters, conservative_tokens = measure_provider_input(
        input_value,
        tools,
    )

    assert input_characters == _serialized_characters(input_value)[0]
    assert tool_characters == _serialized_characters(tools)[0]
    assert conservative_tokens == estimate_provider_input_tokens(input_value, tools)


def test_estimate_counts_input_and_tools_conservatively() -> None:
    input_value = [
        {"role": "system", "content": "You are a home assistant."},
        {"role": "user", "content": "Which lights are on?"},
    ]
    without_tools = estimate_provider_input_tokens(input_value)
    with_tools = estimate_provider_input_tokens(
        input_value,
        [
            {
                "type": "function",
                "name": "get_state",
                "description": "Read the current state of an entity",
                "parameters": {
                    "type": "object",
                    "properties": {"entity_id": {"type": "string"}},
                },
            }
        ],
    )

    assert without_tools > 0
    assert with_tools > without_tools


def test_estimate_is_more_conservative_for_non_ascii_text() -> None:
    ascii_estimate = estimate_provider_input_tokens(
        [{"role": "user", "content": "a" * 120}]
    )
    unicode_estimate = estimate_provider_input_tokens(
        [{"role": "user", "content": "界" * 120}]
    )

    assert unicode_estimate > ascii_estimate


def test_missing_provider_usage_keeps_local_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=500)
    original = usage.reported

    captured = _capture_provider_usage(usage, None)

    assert captured is None
    assert usage.reported is original
    assert usage.reported == RequestUsage()
    assert usage.context_tokens == 500
    assert usage.context_estimate == 500


def test_provider_usage_replaces_local_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=999)

    captured = _capture_provider_usage(
        usage,
        {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
            "prompt_tokens_details": {"cached_tokens": 20},
        },
    )

    assert captured is not None
    assert usage.reported == RequestUsage(
        input_tokens=120,
        output_tokens=30,
        total_tokens=150,
        cached_input_tokens=20,
        details={"input_cached_tokens": 20},
    )
    assert usage.context_tokens == 120
    assert usage.context_estimate is None


def test_unusable_zero_provider_usage_keeps_local_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=500)
    original = usage.reported

    captured = _capture_provider_usage(
        usage,
        {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    )

    assert captured == RequestUsage()
    assert usage.reported is original
    assert usage.reported == RequestUsage()
    assert usage.context_tokens == 500
    assert usage.context_estimate == 500


def test_output_only_provider_usage_keeps_estimate_for_context() -> None:
    usage = RequestTokenMeasurements(context_estimate=800)

    captured = _capture_provider_usage(
        usage,
        {"completion_tokens": 30, "total_tokens": 30},
    )

    assert captured is not None
    assert usage.reported == RequestUsage(output_tokens=30, total_tokens=30)
    assert usage.context_tokens == 800
    assert usage.context_estimate == 800


def test_reasoning_only_provider_usage_keeps_estimate_for_context() -> None:
    usage = RequestTokenMeasurements(context_estimate=900)

    captured = _capture_provider_usage(
        usage,
        {"output_tokens_details": {"reasoning_tokens": 17}},
    )

    assert captured is not None
    assert usage.reported == RequestUsage(
        reasoning_tokens=17,
        details={"output_reasoning_tokens": 17},
    )
    assert usage.context_tokens == 900
    assert usage.context_estimate == 900


def test_partial_usage_preserves_active_context_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=700)

    captured = _capture_provider_usage(
        usage,
        {"completion_tokens": 25, "total_tokens": 25},
    )

    assert captured is not None
    assert usage.reported == RequestUsage(output_tokens=25, total_tokens=25)
    assert usage.context_tokens == 700
    assert usage.context_estimate == 700


def test_terminal_zero_usage_cannot_erase_local_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=700)

    _capture_provider_usage(
        usage, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )

    assert usage.reported == RequestUsage()
    assert usage.context_tokens == 700
    assert usage.context_estimate == 700


def test_real_usage_is_never_replaced_by_local_estimate() -> None:
    reported = RequestUsage(input_tokens=123, output_tokens=10, total_tokens=133)
    usage = RequestTokenMeasurements(reported=reported)

    _capture_provider_usage(
        usage, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    )

    assert usage.reported is reported
    assert usage.reported == RequestUsage(
        input_tokens=123, output_tokens=10, total_tokens=133
    )
    assert usage.context_tokens == 123
    assert usage.context_estimate is None


def test_local_estimate_is_separate_from_provider_usage() -> None:
    estimated = RequestTokenMeasurements(context_estimate=2500)
    reported = estimated.reported

    assert reported == RequestUsage()
    assert estimated.reported is reported
    assert estimated.context_tokens == 2500
    assert estimated.context_estimate == 2500
    estimated.context_estimate = 3000
    assert estimated.reported is reported
    assert reported == RequestUsage()


def test_real_provider_usage_is_preserved_for_accounting() -> None:
    reported = RequestUsage(
        input_tokens=321,
        output_tokens=45,
        total_tokens=366,
        cached_input_tokens=100,
        details={"input_cached_tokens": 100},
    )
    usage = RequestTokenMeasurements(reported=reported)

    assert usage.reported is reported
    assert usage.context_tokens == 321
    assert usage.context_estimate is None


def test_positive_provider_input_permanently_retires_context_estimate() -> None:
    usage = RequestTokenMeasurements(context_estimate=900)
    _capture_provider_usage(
        usage, {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}
    )
    assert usage.context_tokens == 120
    assert usage.context_estimate is None

    _capture_provider_usage(usage, {"input_tokens": 0, "output_tokens": 40})

    assert usage.reported == RequestUsage(output_tokens=40, total_tokens=40)
    assert usage.context_tokens == 40
    assert usage.context_estimate is None


def test_provider_snapshots_and_details_remain_independent() -> None:
    usage = RequestTokenMeasurements(context_estimate=900)
    other = RequestTokenMeasurements()
    initial = usage.reported
    assert initial is not other.reported
    assert initial.details is not other.reported.details
    _capture_provider_usage(
        usage,
        {
            "input_tokens": 120,
            "output_tokens": 30,
            "input_tokens_details": {"cached_tokens": 20},
        },
    )
    first = usage.reported
    _capture_provider_usage(
        usage,
        {
            "output_tokens": 40,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 7},
        },
    )
    latest = usage.reported

    assert initial == RequestUsage()
    assert first == RequestUsage(
        input_tokens=120,
        output_tokens=30,
        total_tokens=150,
        cached_input_tokens=20,
        details={"input_cached_tokens": 20},
    )
    assert latest == RequestUsage(
        input_tokens=120,
        output_tokens=40,
        total_tokens=160,
        reasoning_tokens=7,
        details={"output_reasoning_tokens": 7},
    )
    assert initial is not first
    assert first is not latest
    assert first.details is not latest.details
    latest.details["output_reasoning_tokens"] = 8
    assert first.details == {"input_cached_tokens": 20}
    assert initial.details == other.reported.details == {}


def test_unrepresentable_streamed_usage_does_not_replace_valid_counts() -> None:
    usage = RequestTokenMeasurements()
    _capture_provider_usage(
        usage,
        {
            "input_tokens": 12,
            "total_tokens": 12,
            "input_tokens_details": {"cached_tokens": 3},
        },
    )
    _capture_provider_usage(
        usage,
        {
            "output_tokens": 6,
            "total_tokens": 10**255,
            "input_tokens_details": {"cached_tokens": 10**255},
        },
    )
    assert usage.reported == RequestUsage(
        input_tokens=12,
        output_tokens=6,
        total_tokens=18,
        cached_input_tokens=3,
        details={"input_cached_tokens": 3},
    )


def test_unrepresentable_total_from_streamed_components_is_missing() -> None:
    usage = RequestTokenMeasurements()
    maximum = (1 << 64) - 1
    _capture_provider_usage(usage, {"input_tokens": maximum})
    _capture_provider_usage(usage, {"output_tokens": 4})
    assert usage.reported == RequestUsage(input_tokens=maximum, output_tokens=4)


@pytest.mark.asyncio
async def test_chat_stream_traces_usage_attached_to_normal_choice(
    monkeypatch,
) -> None:
    usage = RequestTokenMeasurements()
    traces: list[dict[str, Any]] = []
    chat_log = SimpleNamespace(
        content=[],
        async_trace=lambda payload: traces.append(payload),
    )
    chunk = SimpleNamespace(
        usage={
            "prompt_tokens": 12,
            "completion_tokens": 3,
            "total_tokens": 15,
        },
        choices=[SimpleNamespace()],
    )

    async def stream():
        yield chunk

    transformed = context_usage_hardening.normalized_chat_stream(
        chat_log, stream(), usage
    )
    items = [item async for item in transformed]

    assert items == [chunk]
    assert usage.reported == RequestUsage(
        input_tokens=12, output_tokens=3, total_tokens=15
    )
    assert usage.context_tokens == 12
    assert traces == [{"stats": {"input_tokens": 12, "output_tokens": 3}}]


def test_streamed_detail_merge_rejects_surrogates_and_keeps_valid_zero_corrections():
    target = RequestTokenMeasurements()
    _capture_provider_usage(
        target, {"input_tokens": 10, "input_tokens_details": {"cached_tokens": 2}}
    )
    _capture_provider_usage(
        target, {"input_tokens_details": {"cached_tokens": 0, "broken_\ud800": 8}}
    )
    assert target.reported.cached_input_tokens == 0
    assert target.reported.details == {}
