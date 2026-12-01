"""Check credential redaction when payload and URL evidence differs by surface."""

import pytest

from custom_components.extended_openai_conversation_responses import (
    secret_redaction as redaction,
)


def test_debug_excerpts_redact_a_truncated_url_and_preserve_a_complete_public_url():
    complete = "Read https://example.test/public for the report."
    assert redaction.redact_debug_text(complete, ()) == complete
    partial = "Read https://example.test/pub"
    assert redaction.redact_debug_text(partial, (), partial=True) == (
        f"Read {redaction.DEBUG_REDACTED_CREDENTIAL}"
    )


@pytest.mark.parametrize(
    ("resource", "credential_expected"),
    [
        ("https://api.openweathermap.org/weather", True),
        ("https://[incomplete", False),
    ],
)
def test_appid_in_authored_rest_payload_is_credential_only_for_recognized_host(
    resource, credential_expected
):
    parameters = {"appid": "fixture-value", "unit": "metric"}
    config = {"type": "rest", "resource": resource, "params": parameters}
    reviewed = redaction.redact_secrets(config, for_export=True)
    assert reviewed["params"]["unit"] == "metric"
    assert reviewed["params"]["appid"] == (
        redaction.REDACTED_SECRET_SENTINEL if credential_expected else "fixture-value"
    )
    assert redaction.redact_secrets(config)["params"] == parameters


def test_export_redacts_credential_wrappers_in_arbitrary_script_variables():
    source = {
        "type": "script",
        "variables": {"x-functions-key": "fixture", "value": "visible"},
    }
    published = redaction.redact_secrets(source, for_export=True)
    assert published["variables"] == {
        "x-functions-key": redaction.REDACTED_SECRET_SENTINEL,
        "value": "visible",
    }


def test_historical_schema_projection_preserves_ordinary_literals_but_not_token_shapes():
    ordinary = "schema example"
    credential = "sk-" + "SyntheticFixture0123456789" * 2
    result = redaction.redact_secrets({"enum": [ordinary, credential]}, schema=True)
    assert result["enum"] == [ordinary, redaction.REDACTED_SECRET_SENTINEL]
