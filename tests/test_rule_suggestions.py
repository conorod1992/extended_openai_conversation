"""Request Rule creation policy fails closed for invalid settings and callers."""

import pytest

from custom_components.extended_openai_conversation_responses.shortcut_policy import (
    creation_mode,
    shortcut_policy_allows,
)
from homeassistant.core import Context


@pytest.mark.parametrize(
    "config",
    [
        {"shortcut_creation": ["anyone"]},
        {"shortcut_creation": "anyone", "shortcut_creation_mode": None},
        {"shortcut_creation": "anyone", "shortcut_creation_mode": "unknown"},
    ],
)
def test_invalid_saved_policy_never_grants_unsigned_creation(config):
    assert creation_mode(config) == "disabled"
    assert not shortcut_policy_allows(config, Context(), None)


def test_unsigned_shortcut_requires_a_real_request_context():
    config = {"shortcut_creation": "anyone"}
    assert not shortcut_policy_allows(config, None, None)
    assert shortcut_policy_allows(config, Context(), None)
    assert not shortcut_policy_allows(config, Context(user_id="missing"), None)
