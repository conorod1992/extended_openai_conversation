"""Validate bounded Azure content-filter decisions from Chat Completions."""

from collections.abc import Iterable, Mapping
from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .provider_errors import malformed_provider_output
from .provider_output_budget import ProviderOutputBudget


def _azure_filter_signal(results: Any) -> str | None:
    """Inspect filtering decisions, including nested Azure category results."""
    if results is None:
        return None
    if isinstance(results, Mapping):
        if "error" in results and results["error"] is not None:
            return "error"
        if "filtered" in results and results["filtered"] is not False:
            return "blocked"
        for value in results.values():
            if isinstance(value, (Mapping, list)) and (
                signal := _azure_filter_signal(value)
            ):
                return signal
    elif isinstance(results, list):
        for value in results:
            if signal := _azure_filter_signal(value):
                return signal
    else:
        return "error"
    return None


def chat_choice_metadata(choice: Any) -> Mapping[str, Any]:
    """Read extra provider fields from one Chat choice."""
    if isinstance(choice, Mapping):
        return choice
    extras = getattr(choice, "model_extra", None)
    if extras is not None and not isinstance(extras, Mapping):
        raise malformed_provider_output("invalid Chat choice metadata")
    return extras or {}


def validate_azure_chat_filter_results(
    results: Any, budget: ProviderOutputBudget
) -> None:
    """Reject blocked or failed filtering before exposing provider output."""
    if results is None:
        return
    budget.inspect(results)
    if signal := _azure_filter_signal(results):
        raise HomeAssistantError(
            "OpenAI response was blocked by the provider content filter"
            if signal == "blocked"
            else "Provider content filtering failed; response cannot be trusted"
        )


def validate_chat_completion_filters(response: Any, choices: Iterable[Any]) -> None:
    """Validate prompt and choice filtering for a complete Chat response."""
    budget = ProviderOutputBudget()
    validate_chat_prompt_filters(response, budget)
    for choice in choices:
        validate_azure_chat_filter_results(
            chat_choice_metadata(choice).get("content_filter_results"), budget
        )


def chat_prompt_filter_metadata(response: Any) -> dict[str, Any]:
    """Keep both Azure prompt metadata names used on the Chat wire."""
    metadata = {}
    for field in ("prompt_filter_results", "prompt_annotations"):
        value = (
            response.get(field)
            if isinstance(response, Mapping)
            else getattr(response, field, None)
        )
        if value is not None:
            metadata[field] = value
    return metadata


def validate_chat_prompt_filters(response: Any, budget: ProviderOutputBudget) -> None:
    """Apply the shared filter inspection to a Chat response or stream chunk."""
    for value in chat_prompt_filter_metadata(response).values():
        validate_azure_chat_filter_results(value, budget)
