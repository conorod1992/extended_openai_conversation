"""Adapt completed OpenAI responses to the existing stream consumers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace
from typing import Any

from .context_usage_hardening import RequestTokenMeasurements, _capture_provider_usage
from .provider_chat_filter import (
    chat_prompt_filter_metadata,
    validate_azure_responses_filters,
)
from .provider_errors import ProviderStreamError, raise_for_provider_error
from .provider_output_budget import (
    MAX_OUTPUT_ITEMS,
    ProviderOutputBudget,
    provider_array,
    provider_record,
    provider_string,
)


async def completed_responses_events(
    response: Any,
    request_usage: RequestTokenMeasurements | None = None,
    *,
    moderate_azure: bool = False,
) -> AsyncIterator[Any]:
    """Emit only the events consumed by EOAI's Responses transformer."""
    _capture_provider_usage(request_usage, getattr(response, "usage", None))
    provider_record(response, "response")
    if getattr(response, "error", None) is not None:
        # Ignore contradictory content and tool calls in a failed response.
        yield SimpleNamespace(type="response.failed", response=response)
        return
    if moderate_azure:
        validate_azure_responses_filters(response, ProviderOutputBudget())
    status = getattr(response, "status", None)
    if status is not None:
        provider_string(status, "response status")
    for event in completed_responses_output_events(response):
        yield event
    event_type = {
        "completed": "response.completed",
        "incomplete": "response.incomplete",
        "failed": "response.failed",
    }.get("completed" if status is None else status, "response.failed")
    yield SimpleNamespace(type=event_type, response=response)


def completed_responses_output_events(response: Any) -> Iterator[Any]:
    """Adapt completed output without emitting another request terminal."""
    for output_index, item in enumerate(
        provider_array(
            getattr(response, "output", ()),
            "response output",
            max_items=MAX_OUTPUT_ITEMS,
        )
    ):
        provider_record(item, "output item")
        yield SimpleNamespace(
            type="response.output_item.added", item=item, output_index=output_index
        )
        if getattr(item, "type", None) == "message":
            for content_index, part in enumerate(
                provider_array(getattr(item, "content", ()), "message content")
            ):
                part_type = getattr(part, "type", None)
                if part_type == "output_text":
                    text = getattr(part, "text", "")
                    if text:
                        yield SimpleNamespace(
                            type="response.output_text.delta",
                            delta=text,
                            output_index=output_index,
                            content_index=content_index,
                        )
                    for annotation in provider_array(
                        getattr(part, "annotations", ()), "output text annotations"
                    ):
                        yield SimpleNamespace(
                            type="response.output_text.annotation.added",
                            annotation=annotation,
                            output_index=output_index,
                            content_index=content_index,
                        )
                elif part_type == "refusal":
                    yield SimpleNamespace(
                        type="response.refusal.done",
                        refusal=getattr(part, "refusal", ""),
                        output_index=output_index,
                        content_index=content_index,
                    )
        yield SimpleNamespace(
            type="response.output_item.done", item=item, output_index=output_index
        )


async def completed_chat_chunks(
    response: Any, request_usage: RequestTokenMeasurements | None = None
) -> AsyncIterator[Any]:
    """Emit one completed choice and its usage through the existing chat parser."""
    _capture_provider_usage(request_usage, getattr(response, "usage", None))
    provider_record(response, "Chat response")
    raise_for_provider_error(response)
    response_choices = provider_array(getattr(response, "choices", ()), "Chat choices")
    if len(response_choices) > 1:
        raise ProviderStreamError("Expected exactly one Chat Completions choice")
    if metadata := chat_prompt_filter_metadata(response):
        yield SimpleNamespace(choices=[], usage=None, **metadata)
    for choice in response_choices:
        message = provider_record(getattr(choice, "message", None), "Chat message")
        raw_calls = getattr(message, "tool_calls", None)
        if raw_calls is None:
            raw_calls = ()
        raw_calls = provider_array(
            raw_calls, "Chat tool calls", max_items=MAX_OUTPUT_ITEMS
        )
        tool_calls = [
            SimpleNamespace(
                index=index,
                id=getattr(provider_record(tool, "Chat tool call"), "id", None),
                function=getattr(tool, "function", None),
                type=getattr(tool, "type", None),
            )
            for index, tool in enumerate(raw_calls)
        ]
        delta = SimpleNamespace(
            content=getattr(message, "content", None),
            refusal=getattr(message, "refusal", None),
            reasoning_content=getattr(message, "reasoning_content", None),
            tool_calls=tool_calls,
            # Preserve deprecated payload evidence so the shared parser can
            # reject it explicitly. Omitting it would silently accept a call.
            function_call=getattr(message, "function_call", None),
        )
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(
                    index=getattr(choice, "index", None),
                    delta=delta,
                    finish_reason=getattr(choice, "finish_reason", None),
                    model_extra=getattr(choice, "model_extra", None),
                )
            ],
            usage=None,
        )
    if (usage := getattr(response, "usage", None)) is not None:
        yield SimpleNamespace(choices=[], usage=usage)
