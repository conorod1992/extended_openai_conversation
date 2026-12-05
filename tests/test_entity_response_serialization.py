"""Coverage for Responses API native-item serialization helpers."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
)
from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
    _serialize_response_item,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    TokenLengthExceededError,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)


def test_serialize_response_item_prefers_model_dump_and_filters_reasoning() -> None:
    """SDK models use model_dump and reasoning keeps only replay-safe fields."""

    class ModelDumpItem:
        def model_dump(self, *, exclude_none: bool) -> dict[str, object]:
            assert exclude_none is True
            return {
                "type": "reasoning",
                "id": "reasoning-1",
                "summary": [{"type": "summary_text", "text": "thinking"}],
                "encrypted_content": None,
                "status": "completed",
                "provider_extra": "discard-me",
            }

    assert _serialize_response_item(ModelDumpItem()) == {
        "type": "reasoning",
        "id": "reasoning-1",
        "summary": [{"type": "summary_text", "text": "thinking"}],
    }


def test_serialize_response_item_accepts_to_dict_and_plain_dict() -> None:
    """Older SDK objects and already-serialized dictionaries remain supported."""

    class ToDictItem:
        def to_dict(self) -> dict[str, object]:
            return {"type": "web_search_call", "id": "search-1", "status": "completed"}

    sdk_item = _serialize_response_item(ToDictItem())
    original = {"type": "message", "id": "message-1", "role": "assistant"}
    serialized = _serialize_response_item(original)

    assert sdk_item == {
        "type": "web_search_call",
        "id": "search-1",
        "status": "completed",
    }
    assert serialized == original
    assert serialized is not original


def test_serialize_response_item_rejects_unknown_object() -> None:
    """Unexpected provider objects fail explicitly instead of being silently coerced."""
    with pytest.raises(TypeError, match="Unsupported Responses item type"):
        _serialize_response_item(object())


@pytest.mark.parametrize(
    "native",
    [
        {"type": "reasoning", "summary": [{"text": "\ud800"}]},
        {"type": "reasoning", "encrypted_content": "\ud800"},
        {"type": "message", "content": [{"annotations": [{"url": "\ud800"}]}]},
    ],
)
def test_native_replay_rejects_nested_surrogates(native) -> None:
    with pytest.raises(ProviderStreamError, match="invalid native Responses data"):
        _serialize_response_item(native)


@pytest.mark.parametrize("kind", ["message", "function_call"])
async def test_incomplete_item_preserves_terminal_reason_and_usage(kind) -> None:
    async def stream():
        yield SimpleNamespace(
            type="response.output_item.done",
            output_index=0,
            item=SimpleNamespace(
                type=kind, id="item", status="incomplete", content=None
            ),
        )
        yield SimpleNamespace(
            type="response.incomplete",
            response=SimpleNamespace(
                status="incomplete",
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                usage=SimpleNamespace(input_tokens=3, output_tokens=8, total_tokens=11),
            ),
        )

    measurements = RequestTokenMeasurements()
    with pytest.raises(TokenLengthExceededError):
        async for (
            delta
        ) in ExtendedOpenAIBaseLLMEntity._transform_responses_stream_events(
            None,
            SimpleNamespace(async_trace=Mock()),
            stream(),
            measurements,
            effective_output_limit=8,
        ):
            assert "native" not in delta and "tool_calls" not in delta
    assert measurements.reported.total_tokens == 11


async def test_search_completion_is_recorded_when_stream_fails_before_item_done() -> (
    None
):
    async def stream():
        yield SimpleNamespace(
            type="response.web_search_call.completed", output_index=0, item_id="search"
        )
        yield SimpleNamespace(type="response.failed", response=None)

    measurements = RequestTokenMeasurements()
    with pytest.raises(ProviderStreamError, match="response failed"):
        async for _ in ExtendedOpenAIBaseLLMEntity._transform_responses_stream_events(
            None, SimpleNamespace(), stream(), measurements
        ):
            pass
    assert measurements.web_search_used
