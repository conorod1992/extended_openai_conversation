"""Verify provider boundaries preserve tool identity and bounded public data."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    chat_tool_calls,
    model_catalog,
    model_tool_results as results,
    provider_errors,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    make_tool_result_content,
)
from custom_components.extended_openai_conversation_responses.runtime_hardening import (
    MAX_MODEL_TOOL_RESULT_CHARACTERS,
)


@pytest.mark.parametrize(
    ("index", "name"), [(True, "tool"), (-1, "tool"), ("0", "tool"), (None, None)]
)
def test_first_chat_tool_fragment_requires_a_valid_index_or_a_named_identity(
    index, name
):
    resolve = chat_tool_calls.ChatToolCallResolver(3)
    fragment = SimpleNamespace(
        index=index, id="first", function=SimpleNamespace(name=name, arguments="{")
    )
    with pytest.raises(
        provider_errors.ProviderStreamError, match="ambiguous unindexed Chat tool calls"
    ):
        resolve.resolve([fragment], Mock())


def test_response_status_must_be_scalar():
    with pytest.raises(
        provider_errors.ProviderStreamError, match="status is malformed"
    ):
        provider_errors.ensure_successful_responses_result(
            {"status": {"state": "completed"}}
        )


def test_catalogue_converts_parser_recursion_failure_to_validation_error(monkeypatch):
    decode = Mock(side_effect=RecursionError("decoder depth"))
    monkeypatch.setattr(model_catalog, "strict_json_loads", decode)
    with pytest.raises(ValueError, match="nesting exceeds the safety limit") as raised:
        model_catalog.parse_catalog(b"[]")
    assert isinstance(raised.value.__cause__, RecursionError)
    decode.assert_called_once_with("[]", reject_duplicate_keys=True)


def test_large_owned_tool_result_is_left_for_outer_size_limiter(monkeypatch):
    value = "x" * (MAX_MODEL_TOOL_RESULT_CHARACTERS + 1)
    response = make_tool_result_content(
        agent_id="agent",
        tool_call_id="call",
        tool_name="lookup",
        tool_result={"result": value},
    )
    parse = Mock(side_effect=AssertionError("should not parse oversized result"))
    monkeypatch.setattr(results, "json", SimpleNamespace(loads=parse))
    assert (
        results._compact_json_result_content(response, integration_owned=True)
        is response
    )
    parse.assert_not_called()


def test_result_projection_reencodes_owned_json_after_sanitizing_backend_failure():
    secret = "private backend diagnostic"
    source = results.OwnedJSONPayload(
        {"nested": results.BackendExecutionFailure({"error": secret})}
    )
    sanitized = results._public_backend_failures(source)
    decoded = json.loads(sanitized["result"])
    assert secret in source["result"]
    assert secret not in sanitized["result"]
    assert decoded["nested"]["error"]
