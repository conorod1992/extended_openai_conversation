"""Only explicit, well-formed Azure filter evidence is accepted."""

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.provider_chat_filter import (
    validate_azure_responses_filters,
)
from custom_components.extended_openai_conversation_responses.provider_output_budget import (
    ProviderOutputBudget,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    "results",
    [
        {},
        ["invalid"],
        [{"blocked": "true"}],
        [{"blocked": None}],
        [{"blocked": 0}],
        [{"error": {"code": "unavailable"}}],
    ],
)
@pytest.mark.parametrize("extra", [True, False])
def test_malformed_filter_result_prevents_delivery(results, extra):
    response = {"content_filters": results}
    if extra:
        response = SimpleNamespace(model_extra=response)
    with pytest.raises(HomeAssistantError, match="filtering failed"):
        validate_azure_responses_filters(response, ProviderOutputBudget())


def test_each_filter_entry_must_allow_delivery():
    response = {"content_filters": [{"blocked": False}]}
    validate_azure_responses_filters(response, ProviderOutputBudget())
    response["content_filters"].append({"blocked": True})
    with pytest.raises(HomeAssistantError, match="blocked by the provider"):
        validate_azure_responses_filters(response, ProviderOutputBudget())
