"""Function configuration and rendered arguments retain their validation contracts."""

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    _cached_function_groups,
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.functions.composite import (
    CompositeFunction,
)
from custom_components.extended_openai_conversation_responses.functions.file import (
    _parse_file_page_offset,
)


@pytest.mark.parametrize("users", ["a" * 32, ["user:invalid"], [None], {}])
def test_creator_selection_requires_a_list_of_user_ids(users):
    with pytest.raises(
        AgentConfigError, match="must contain Home Assistant user IDs"
    ) as exc:
        normalize_agent_config({"shortcut_creators": users}, apply_defaults=False)
    assert exc.value.field == "shortcut_creators"


@pytest.mark.usefixtures("hass")
def test_creator_selection_preserves_first_occurrence_and_defaults_to_empty():
    a, b = "a" * 32, "b" * 32
    assert normalize_agent_config({"shortcut_creators": [b, a, b]})[
        "shortcut_creators"
    ] == [b, a]
    assert normalize_agent_config({})["shortcut_creators"] == []


def test_invalid_group_yaml_identifies_the_configuration_field():
    with pytest.raises(AgentConfigError, match="invalid YAML") as exc:
        _cached_function_groups("groups: [", ())
    assert exc.value.field == "function_groups"


@pytest.mark.parametrize(
    "text", ["abc", "Infinity", "NaN", "1e99999999999999999999999999999999"]
)
def test_file_offset_rejects_non_integral_or_unrepresentable_text(text):
    with pytest.raises(ValueError, match="finite integer"):
        _parse_file_page_offset(text)


def test_nested_composite_cannot_declare_independent_scheduling():
    with pytest.raises(vol.Invalid, match="Only the top-level Composite"):
        CompositeFunction().function_schema(
            {"type": "composite", "scheduling": {}, "sequence": []}
        )


@pytest.mark.parametrize("actions", [None, {}, [], [{}] * 6])
def test_shortcuts_require_a_bounded_nonempty_sequence(actions):
    from custom_components.extended_openai_conversation_responses.shortcut_actions import (
        shortcut_records,
    )

    with pytest.raises(ValueError, match="Provide 1 to 5 immediate actions"):
        shortcut_records(actions)


@pytest.mark.parametrize(
    "reference", ["#/properties/bad~2escape", 42, "https://example.org/schema"]
)
def test_malformed_reference_does_not_hide_a_second_delay_reference(reference):
    from custom_components.extended_openai_conversation_responses.action_timing import (
        _references_legacy_delay,
    )

    assert _references_legacy_delay(
        {"allOf": [{"$ref": "#/properties/delay"}, {"$ref": reference}]}
    )
    assert not _references_legacy_delay({"$ref": reference})


@pytest.mark.usefixtures("hass")
def test_missing_legacy_creator_list_grants_no_selected_accounts():
    """A selected policy in an older complete document must not invent owners."""
    from custom_components.extended_openai_conversation_responses.agent_config import (
        agent_config_defaults,
    )
    from custom_components.extended_openai_conversation_responses.shortcut_policy import (
        shortcut_creator_ids,
    )

    legacy = agent_config_defaults()
    legacy.update(shortcut_creation="selected", shortcut_creation_mode="on_request")
    del legacy["shortcut_creators"]
    normalized = normalize_agent_config(legacy, apply_defaults=False)
    assert "shortcut_creators" not in normalized
    assert not shortcut_creator_ids(normalized)
    assert not shortcut_creator_ids(normalize_agent_config(normalized))


def test_unrepresentable_file_offset_is_rejected_with_decimal_traps_disabled():
    from decimal import InvalidOperation, localcontext

    # Without the trap the Decimal constructor returns NaN instead of raising.
    with localcontext() as context:
        context.traps[InvalidOperation] = False
        with pytest.raises(ValueError, match="finite integer"):
            _parse_file_page_offset("1e99999999999999999999999999999999")
        assert _parse_file_page_offset("1.2e2") == 120
