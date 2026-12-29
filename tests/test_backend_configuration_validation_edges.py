"""Check backend validation stops malformed configuration before execution."""

from unittest.mock import Mock

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses import (
    helpers,
    public_errors,
)
from custom_components.extended_openai_conversation_responses.functions import composite
from homeassistant.exceptions import HomeAssistantError


def test_composite_preflight_walk_leaves_scalar_validation_to_schema():
    config = {"type": "composite", "sequence": [None]}
    assert composite.composite_backends_available(config)
    with pytest.raises(HomeAssistantError, match="expected dictionary"):
        composite.CompositeFunction().validate_schema(config)


def test_composite_response_variable_must_be_a_string():
    with pytest.raises(vol.Invalid, match="response_variable must be a string"):
        composite.CompositeFunction().function_schema(
            {"type": "template", "value_template": "value", "response_variable": 12}
        )


async def test_composite_dispatch_rejects_empty_prevalidated_sequence(
    hass, monkeypatch
):
    function = composite.CompositeFunction()
    monkeypatch.setattr(
        function, "validate_schema", Mock(return_value={"sequence": []})
    )
    with pytest.raises(HomeAssistantError, match="must contain at least one function"):
        await function.execute(
            hass, {"type": "composite", "sequence": []}, {}, None, []
        )


def test_invalid_native_endpoint_and_empty_environment_override_disallow_hosted_tools(
    monkeypatch,
):
    assert not helpers.supports_openai_hosted_tools(
        None, {"url": "https://api.openai.com"}
    )
    monkeypatch.setenv("OPENAI_BASE_URL", "")
    assert not helpers.is_native_openai_connection({})


def test_operational_errors_return_safe_explanations():
    redirect = public_errors.CrossOriginRedirectBlocked()
    assert "Capabilities > Function Tools" in str(redirect)
    bad_result = public_errors.SQLiteResultValueError()
    assert public_errors.safe_operational_explanation(redirect) == str(
        public_errors.CrossOriginRedirectBlocked()
    )
    assert "finite number" in public_errors.safe_operational_explanation(bad_result)
