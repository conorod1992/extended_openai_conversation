"""Behavioral contracts discovered by targeted mutation testing."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses.exceptions import (
    FunctionNotFound,
    ParseArgumentsFailed,
)
from custom_components.extended_openai_conversation_responses.function_tool_policy import (
    is_integration_owned_read_only_tool,
    is_shortcut_creation_tool,
    runtime_function_tool_names,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
    bind_tool_recovery_state,
    correctable_validation_failure,
    provider_argument_text,
    recovery_tool_result,
    should_report_uncertain_effects,
    strict_execution_failures_enabled,
)
from custom_components.extended_openai_conversation_responses.function_tool_resolution import (
    configured_function_tool_for_execution,
    current_configuration_data,
    latest_function_tool_for_execution,
    require_enabled_function_group,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm


def _call(name: str, call_id: str) -> llm.ToolInput:
    return llm.ToolInput(
        id=call_id,
        tool_name=name,
        tool_args={},
        external=True,
    )


def _tool(
    name: str,
    function: dict[str, Any],
    *,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "enabled": True,
        "spec": {
            "name": name,
            "parameters": parameters
            or {"type": "object", "properties": {}, "additionalProperties": False},
        },
        "function": function,
    }


def _resolution_agent(
    current_tools: list[dict[str, Any]],
    *,
    groups: list[dict[str, Any]] | None = None,
) -> tuple[Any, Mock, Mock]:
    latest_data = {"function_groups": groups or []}
    latest_subentry = SimpleNamespace(data=latest_data)
    latest_entry = SimpleNamespace(subentries={"agent-1": latest_subentry})
    entry_lookup = Mock(return_value=latest_entry)
    resolver = Mock(return_value=current_tools)
    agent = SimpleNamespace(
        hass=SimpleNamespace(
            config_entries=SimpleNamespace(async_get_entry=entry_lookup)
        ),
        entry=SimpleNamespace(entry_id="entry-1"),
        subentry=SimpleNamespace(subentry_id="agent-1", data={"revision": 1}),
        _configured_function_tools_from_data=resolver,
    )
    return agent, entry_lookup, resolver


def test_strict_execution_failures_follow_bound_recovery_policy() -> None:
    """Strict runtime failures are enabled only for an enabled bound recovery state."""
    assert strict_execution_failures_enabled() is False

    with bind_tool_recovery_state(ToolRecoveryState(enabled=False)):
        assert strict_execution_failures_enabled() is False

    with bind_tool_recovery_state(ToolRecoveryState(enabled=True)):
        assert strict_execution_failures_enabled() is True

    assert strict_execution_failures_enabled() is False


def test_uncertain_effect_reporting_is_owned_by_the_bound_request() -> None:
    assert should_report_uncertain_effects() is False
    with bind_tool_recovery_state(
        ToolRecoveryState(enabled=False, report_uncertain_effects=True)
    ):
        assert should_report_uncertain_effects() is True
        with bind_tool_recovery_state(ToolRecoveryState(enabled=True)):
            assert should_report_uncertain_effects() is False
        assert should_report_uncertain_effects() is True
    assert should_report_uncertain_effects() is False


def test_recovery_feedback_has_bounded_text_and_stable_protocol_fields() -> None:
    """Recovery feedback preserves the model-visible boundary and result structure."""
    exactly_at_limit = "x" * 320
    exact_failure = correctable_validation_failure(ValueError(exactly_at_limit))
    assert exact_failure.message == exactly_at_limit

    over_limit = correctable_validation_failure(ValueError("x" * 321))
    assert len(over_limit.message) == 320
    assert over_limit.message.endswith("…")

    blank = correctable_validation_failure(ValueError(" \n\t "))
    assert blank.message
    assert "schema" in blank.message.lower()

    call = _call("action", "call-1")
    result = recovery_tool_result("conversation.mutation", call, over_limit)
    assert result.agent_id == "conversation.mutation"
    assert result.tool_call_id == "call-1"
    assert result.tool_name == "action"
    assert tool_result_data(result) == {
        "result": {
            "status": "error",
            "reason": "correctable_tool_error",
            "code": "invalid_arguments",
            "stage": "pre_dispatch_validation",
            "error": over_limit.message,
        }
    }


def test_malformed_arguments_keep_private_replay_and_safe_correction_separate() -> None:
    """Keep the original input for replay and never put it in model feedback."""
    state = ToolRecoveryState(enabled=True)
    raw = '{"private_input":"café'
    retained = state.remember_malformed("call-1", raw)
    assert provider_argument_text(retained) == raw
    assert state.pop_malformed("other") is None
    failure = state.pop_malformed("call-1")
    assert failure is not None
    assert failure.stage == "provider_argument_decoding"
    assert failure.code == "invalid_json"
    assert isinstance(failure.original, ParseArgumentsFailed)
    assert failure.original.arguments == raw
    assert "corrected JSON" in failure.message
    assert "private_input" not in failure.message
    assert state.pop_malformed("call-1") is None


def test_reserved_generated_tools_do_not_confuse_custom_namesakes() -> None:
    """Reserve each family independently and check operation before special handling."""
    assert runtime_function_tool_names("knowledge") == frozenset(
        {"knowledge_search", "knowledge_get", "knowledge_list"}
    )
    name = "create_request_rule"
    generated = {"type": "simple_request_rule", "operation": "create"}
    assert runtime_function_tool_names("simple_request_rule") == {name}
    assert is_shortcut_creation_tool(_tool(name, generated)) is True
    for changed in ({"type": "custom"}, {"operation": "delete"}):
        assert is_shortcut_creation_tool(_tool(name, generated | changed)) is False
    assert is_shortcut_creation_tool({"spec": {"name": name}}) is False


@pytest.mark.parametrize(
    "metadata",
    [
        {"type": ["native"], "name": "get_history"},
        {"type": "native", "name": ["get_history"]},
        {"type": "knowledge", "operation": ["search"]},
    ],
)
def test_unhashable_metadata_cannot_claim_read_access(metadata) -> None:
    assert is_integration_owned_read_only_tool(_tool("read", metadata)) is False


def test_read_only_classification_rejects_malformed_function_metadata() -> None:
    """Missing or malformed function metadata must never be classified as integration-owned reads."""
    assert is_integration_owned_read_only_tool({"spec": {"name": "missing"}}) is False
    assert (
        is_integration_owned_read_only_tool(
            {"spec": {"name": "bad"}, "function": "knowledge"}
        )
        is False
    )


def test_configured_resolution_uses_live_entry_and_allows_enabled_group() -> None:
    """Live config lookup and an explicitly enabled Function Group permit dispatch."""
    current = _tool("notify", {"type": "service", "service": "notify.current"})
    groups = [
        {
            "id": "notifications",
            "name": "Notifications",
            "description": "Enabled notification tools",
            "loading_mode": "always",
            "functions": ["notify"],
            "enabled": True,
        }
    ]
    agent, entry_lookup, _resolver = _resolution_agent([current], groups=groups)

    assert configured_function_tool_for_execution(agent, "notify") is current
    entry_lookup.assert_called_once_with("entry-1")


def test_changed_service_definition_reports_the_advertised_tool_name() -> None:
    advertised = _tool("notify", {"type": "service", "service": "notify.first"})
    changed = _tool("notify", {"type": "service", "service": "notify.second"})
    agent, lookup, resolver = _resolution_agent([changed])
    with pytest.raises(FunctionNotFound) as caught:
        latest_function_tool_for_execution(agent, advertised)
    assert caught.value.function == "notify"
    lookup.assert_called_once_with("entry-1")
    resolver.assert_called_once_with(lookup.return_value.subentries["agent-1"].data)


def test_live_group_resolves_only_the_healthy_member(hass) -> None:
    """Resolve the live group without widening it or losing the quarantined entry."""
    from tests.test_function_degraded_mode import _mixed_grouped_data

    persisted, valid, invalid = _mixed_grouped_data()
    agent, lookup, _ = _resolution_agent([valid])
    lookup.return_value.subentries["agent-1"].data = persisted
    valid_name = valid["spec"]["name"]
    invalid_name = invalid["spec"]["name"]
    assert configured_function_tool_for_execution(agent, valid_name) is valid
    with pytest.raises(FunctionNotFound):
        configured_function_tool_for_execution(agent, invalid_name)
    assert persisted["function_groups"][0]["functions"] == [valid_name, invalid_name]


def test_incomplete_candidates_do_not_match_a_named_tool() -> None:
    """An incomplete record cannot select a sibling's valid implementation."""
    valid = _tool("who", {"type": "native", "name": "get_user_from_user_id"})
    nameless = {"function": valid["function"]}
    agent, lookup, resolver = _resolution_agent([nameless, valid])
    lookup.return_value.subentries["agent-1"].data = {}
    assert latest_function_tool_for_execution(agent, nameless) is nameless
    resolver.assert_not_called()
    with pytest.raises(FunctionNotFound) as caught:
        configured_function_tool_for_execution(agent, "missing")
    assert caught.value.function == "missing"
    # A missing group list is expected on an older entry.
    resolver.return_value = [valid]
    assert configured_function_tool_for_execution(agent, "who") is valid


def test_incomplete_group_metadata_preserves_default_and_disabled_membership() -> None:
    """Empty records cannot hide a later explicitly disabled membership."""
    groups = [
        {"id": "empty"},
        {"id": "enabled_by_default", "functions": ["lookup"]},
        {"id": "off", "functions": ["notify"], "enabled": False},
    ]
    require_enabled_function_group("lookup", groups)
    with pytest.raises(HomeAssistantError, match="off"):
        require_enabled_function_group("notify", groups)


def test_bound_read_only_settings_survive_absent_live_entry() -> None:
    """The bound access restriction remains visible when Core lookup is unavailable."""
    bound = {"read_only": True}
    agent, lookup, resolver = _resolution_agent([])
    agent.subentry.data = bound
    lookup.return_value.subentries.clear()
    assert current_configuration_data(agent) is bound
    lookup.return_value = None
    assert current_configuration_data(agent) is bound
    del agent.hass
    assert current_configuration_data(agent) is bound
    del agent.entry
    assert current_configuration_data(agent) is bound
    with pytest.raises(HomeAssistantError, match="read-only"):
        latest_function_tool_for_execution(agent, _tool("notify", {"type": "service"}))
    resolver.assert_not_called()


def test_missing_entry_id_avoids_an_unscoped_core_lookup() -> None:
    agent, lookup, _ = _resolution_agent([])
    del agent.entry
    assert current_configuration_data(agent) is agent.subentry.data
    lookup.assert_not_called()
    agent.entry = SimpleNamespace(entry_id="entry-1")
    del agent.subentry.data
    lookup.return_value.subentries.clear()
    assert current_configuration_data(agent) is None


def test_missing_resolver_fails_closed_with_requested_name() -> None:
    """A missing configured-tool resolver yields the public not-found contract."""
    agent = SimpleNamespace()

    with pytest.raises(FunctionNotFound) as caught:
        configured_function_tool_for_execution(agent, "notify")

    assert caught.value.function == "notify"


def test_missing_current_tool_preserves_requested_name() -> None:
    """A live deletion reports the Function Tool name that disappeared."""
    agent, _entry_lookup, _resolver = _resolution_agent([])

    with pytest.raises(FunctionNotFound) as caught:
        configured_function_tool_for_execution(agent, "notify")

    assert caught.value.function == "notify"


def test_truthy_non_string_tool_name_keeps_request_round_definition() -> None:
    """Malformed non-string names do not enter configured-tool resolution."""
    agent, _entry_lookup, resolver = _resolution_agent([])
    request_tool = _tool("placeholder", {"type": "service", "service": "test.call"})
    request_tool["spec"]["name"] = 123

    assert latest_function_tool_for_execution(agent, request_tool) is request_tool
    resolver.assert_not_called()


def test_read_only_live_revision_blocks_previously_advertised_write() -> None:
    """No schema resolver or dispatch runs after an access restriction."""
    advertised = _tool("notify", {"type": "service", "service": "notify.current"})
    agent, entry_lookup, resolver = _resolution_agent([advertised])
    entry_lookup.return_value.subentries["agent-1"].data["read_only"] = True
    with pytest.raises(HomeAssistantError, match="read-only"):
        latest_function_tool_for_execution(agent, advertised)
    resolver.assert_not_called()
    entry_lookup.assert_called_once_with("entry-1")
    with pytest.raises(HomeAssistantError, match="read-only"):
        configured_function_tool_for_execution(agent, "notify")
    allowed = _tool("who", {"type": "native", "name": "get_user_from_user_id"})
    resolver.return_value = [allowed]
    assert latest_function_tool_for_execution(agent, allowed) is allowed
    assert configured_function_tool_for_execution(agent, "who") is allowed


def test_ha_llm_reference_match_preserves_request_round_schema() -> None:
    """A stable saved HA reference keeps the schema emitted in this provider round."""
    reference = {
        "type": "ha_llm",
        "source_type": "platform",
        "source_id": "test",
        "api_id": "assist",
        "tool_name": "do_thing",
    }
    request_tool = _tool(
        "ha_saved",
        dict(reference),
        parameters={
            "type": "object",
            "properties": {"old_schema": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    current_tool = _tool(
        "ha_saved",
        dict(reference),
        parameters={
            "type": "object",
            "properties": {"new_schema": {"type": "string"}},
            "additionalProperties": False,
        },
    )
    agent, entry_lookup, _resolver = _resolution_agent([current_tool])

    assert latest_function_tool_for_execution(agent, request_tool) is request_tool
    entry_lookup.assert_called_once_with("entry-1")


def test_ha_llm_reference_change_fails_closed_with_tool_name() -> None:
    """Changing the saved HA reference after provider emission invalidates the call."""
    original_reference = {
        "type": "ha_llm",
        "source_type": "platform",
        "source_id": "test",
        "api_id": "assist",
        "tool_name": "do_thing",
    }
    changed_reference = dict(original_reference, tool_name="other_thing")
    request_tool = _tool("ha_saved", original_reference)
    current_tool = _tool("ha_saved", changed_reference)
    agent, _entry_lookup, _resolver = _resolution_agent([current_tool])

    with pytest.raises(FunctionNotFound) as caught:
        latest_function_tool_for_execution(agent, request_tool)

    assert caught.value.function == "ha_saved"
