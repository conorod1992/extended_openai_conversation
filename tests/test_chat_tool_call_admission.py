"""Verify malformed Chat tool metadata is rejected before use."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses.chat_tool_calls import (
    ChatToolCallResolver,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    ProviderStreamError,
)


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        ({"index": 0}, "invalid Chat tool call object"),
        (
            SimpleNamespace(index=0, function={"name": "check"}),
            "invalid Chat tool call object",
        ),
        (SimpleNamespace(index=0, type="unknown"), "unsupported Chat tool call type"),
        (SimpleNamespace(index=0, id=1), "invalid Chat tool call fields"),
        (
            SimpleNamespace(index=0, function=SimpleNamespace(name=1)),
            "invalid Chat tool call fields",
        ),
        (
            SimpleNamespace(index=0, function=SimpleNamespace(arguments={})),
            "invalid Chat tool call fields",
        ),
    ],
)
def test_invalid_chat_call_metadata_is_never_charged_or_assigned(call, reason):
    resolver = ChatToolCallResolver(2)
    charge = Mock()
    with pytest.raises(ProviderStreamError, match=reason):
        resolver.resolve([call], charge)
    charge.assert_not_called()
    with pytest.raises(ProviderStreamError, match="ambiguous unindexed Chat"):
        resolver.resolve(
            [SimpleNamespace(function=SimpleNamespace(arguments="{}"))], charge
        )


@pytest.mark.parametrize("field", ["id", "name"])
def test_surrogate_chat_identity_is_rejected_after_work_is_charged(field):
    call = SimpleNamespace(
        index=0, id="call", function=SimpleNamespace(name="name", arguments="{}")
    )
    setattr(
        call if field == "id" else call.function,
        field if field == "id" else "name",
        "\ud800",
    )
    resolver = ChatToolCallResolver(2)
    charge = Mock()
    with pytest.raises(
        ProviderStreamError, match="identity contains malformed Unicode"
    ):
        resolver.resolve([call], charge)
    charge.assert_called_once_with(7)
