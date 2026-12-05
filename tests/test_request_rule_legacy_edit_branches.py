"""Verify archived Request Rule triggers are preserved only for safe disable edits."""

from copy import deepcopy

from custom_components.extended_openai_conversation_responses import (
    script_payload,
    script_structure,
)
from tests.test_request_rule_matching_contracts import manager, rule


async def test_invalid_action_edit_cannot_reuse_inactive_legacy_trigger_allowance():
    legacy = rule("legacy", "(on; downstairs)", "sentence_pattern")
    rules = await manager(legacy)
    retained = rules.rule_snapshot("legacy")
    unchanged_disable = {**deepcopy(retained), "enabled": False}
    assert rules.preserves_inactive_pattern("legacy", unchanged_disable)
    assert not rules.preserves_inactive_pattern(
        "legacy", {**unchanged_disable, "action": ["invalid"]}
    )
    assert rules.rule_snapshot("legacy") == retained


def test_rewriting_new_service_field_preserves_templated_sibling_values():
    action = {
        "action": "test.notify",
        "data": {"title": "{{ subject }}"},
        "data_template": {"message": "{{ message }}"},
    }
    script_payload.set_effective_service_field(action, "severity", "info")
    assert script_payload.effective_service_payload(action) == {
        "title": "{{ subject }}",
        "message": "{{ message }}",
        "severity": "info",
    }


def test_normalized_script_does_not_promote_scalar_yaml_to_an_action():
    assert (
        script_structure.normalize_script_containers("invalid action")
        == "invalid action"
    )
