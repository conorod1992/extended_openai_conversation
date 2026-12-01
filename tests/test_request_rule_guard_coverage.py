"""Stable coverage for Request Rule guard and Guest Mode helper branches."""

from __future__ import annotations

from dataclasses import replace

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import request_rules
from custom_components.extended_openai_conversation_responses.const import (
    DOMAIN,
    SERVICE_CALL_FUNCTION,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize(
    "conditions",
    [None, {"enabled": False, "options": {"for": 10}}, {"conditions": [False]}],
)
def test_disabled_and_incomplete_conditions_do_not_require_duration_tracking(
    conditions,
):
    assert request_rules._has_tracked_duration(conditions) is False


def test_legacy_capture_without_source_offsets_preserves_the_matched_text():
    match = request_rules.RuleMatch(
        rule={"ai_input_mode": "capture", "ai_input_capture": "question"},
        phrase="ask {question}",
        fuzzy=False,
        score=1,
        slots={"question": "next reminder"},
    )
    assert (
        request_rules.rule_provider_input(match, "Ask next reminder?")
        == "next reminder"
    )


@pytest.mark.parametrize("value", [1, "true", None])
def test_rule_matching_settings_require_actual_booleans(value):
    field = next(iter(request_rules.DEFAULT_MATCHING))
    with pytest.raises(ValueError, match=f"{field} must be true or false"):
        request_rules.validate_matching_settings({field: value})


def test_route_peek_does_not_extend_idle_retention(monkeypatch):
    now = 0.0
    monkeypatch.setattr(request_rules, "monotonic", lambda: now)
    runtime = request_rules.RequestRuleRuntime()
    runtime.set("session", {"model": "fixture"}, timeout_minutes=1)
    now = 30
    assert runtime.peek("session") == {"model": "fixture"}
    now = 60
    assert runtime.peek("session") == {}
    assert runtime.get("session") == {}


def test_guard_native_actions_instruments_nested_effects_and_preserves_enabled() -> (
    None
):
    actions = [
        {
            "choose": [
                {
                    "conditions": [],
                    "sequence": [
                        {
                            "event": "example",
                            "event_data": {"literal": "{{ 1 / 0 }}"},
                            "enabled": False,
                        }
                    ],
                }
            ],
            "default": [{"scene": "scene.evening"}],
        },
        {"variables": {"unchanged": True}},
    ]

    guarded = request_rules._guard_native_actions(actions)

    nested = guarded[0]["choose"][0]["sequence"]
    assert nested[0] == {
        "action": f"{DOMAIN}.{request_rules._GUARD_SERVICE}",
        "data": {"pending_action": {"event": True}},
        "enabled": False,
    }
    assert nested[1] == actions[0]["choose"][0]["sequence"][0]
    default = guarded[0]["default"]
    assert default == [{"scene": "scene.evening"}]
    assert guarded[1] == {"variables": {"unchanged": True}}


def test_guard_native_actions_handles_non_list_container_values() -> None:
    actions = [{"repeat": {"count": 1, "sequence": None}}]

    assert request_rules._guard_native_actions(actions) == actions


@pytest.mark.parametrize(
    "rule",
    [
        {"action_type": "local_action", "action": {}},
        {"action_type": "model_routing", "action": {"reset": True}},
        {"action_type": "model_routing", "action": {"model": "{captured}"}},
    ],
)
def test_rule_model_validation_skips_non_routes_resets_and_retired_captures(
    monkeypatch, rule
) -> None:
    validate = Mock(side_effect=AssertionError("no static route validation expected"))
    monkeypatch.setattr(request_rules, "validate_routed_request_options", validate)

    request_rules.validate_rule_model_request(rule, {}, {})

    validate.assert_not_called()


@pytest.mark.asyncio
async def test_action_guard_service_requires_active_authorizer(hass) -> None:
    registered = {}

    def register(domain, service, handler):
        registered[(domain, service)] = handler

    hass.services.has_service.return_value = False
    hass.services.async_register.side_effect = register

    request_rules._ensure_action_guard_service(hass)

    handler = registered[(DOMAIN, request_rules._GUARD_SERVICE)]
    with pytest.raises(HomeAssistantError, match="No active Request Rule"):
        await handler(
            SimpleNamespace(data={"pending_action": {"action": "light.turn_on"}})
        )


@pytest.mark.asyncio
async def test_action_guard_service_calls_active_authorizer_and_registers_once(
    hass,
) -> None:
    registered = {}
    hass.services.has_service.return_value = False
    hass.services.async_register.side_effect = lambda domain, service, handler: (
        registered.__setitem__((domain, service), handler)
    )
    request_rules._ensure_action_guard_service(hass)
    authorizer = Mock()
    token = request_rules._ACTIVE_RULE_ACTION.set(
        replace(request_rules._ACTIVE_RULE_ACTION.get(), authorize_action=authorizer)
    )
    try:
        pending = {"action": "light.turn_on"}
        await registered[(DOMAIN, request_rules._GUARD_SERVICE)](
            SimpleNamespace(data={"pending_action": pending})
        )
    finally:
        request_rules._ACTIVE_RULE_ACTION.reset(token)

    authorizer.assert_called_once_with(pending)

    hass.services.has_service.return_value = True
    request_rules._ensure_action_guard_service(hass)
    assert hass.services.async_register.call_count == 1


def test_guest_script_function_action_respects_configured_tool_policy(hass) -> None:
    allowed = GuestCapabilityPolicy(
        guest_active=True,
        configured_tool_names=frozenset({"safe_tool"}),
    )
    denied = GuestCapabilityPolicy(
        guest_active=True,
        configured_tool_names=frozenset(),
    )
    sequence = [
        {
            "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
            "data": {"function": "safe_tool", "arguments": {}},
        }
    ]

    assert request_rules._guest_script_allowed(hass, sequence, allowed)
    assert not request_rules._guest_script_allowed(hass, sequence, denied)


@pytest.mark.parametrize(
    "action",
    [
        {
            "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
            "data": "bad",
        },
        {
            "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
            "data": {"function": 123},
        },
        {"action": 123},
        {"device_id": "device-private"},
        {"event": "private_event"},
    ],
)
def test_guest_script_rejects_malformed_or_unbounded_effects(hass, action) -> None:
    policy = GuestCapabilityPolicy(
        guest_active=True,
        configured_tool_names=frozenset({"safe_tool"}),
    )

    assert not request_rules._guest_script_allowed(hass, [action], policy)


def test_guest_script_scene_is_checked_as_scene_turn_on(hass, monkeypatch) -> None:
    policy = GuestCapabilityPolicy(guest_active=True)
    check = Mock(return_value=True)
    monkeypatch.setattr(request_rules, "guest_arguments_allowed_runtime", check)

    assert request_rules._guest_script_allowed(
        hass,
        [{"scene": "scene.evening"}],
        policy,
    )
    pending = check.call_args.args[1]
    assert pending == {
        "action": "scene.turn_on",
        "target": {"entity_id": "scene.evening"},
    }


def test_rule_provider_input_preserves_trailing_sentence_punctuation() -> None:
    match = request_rules.RuleMatch(
        {"ai_input_mode": "capture", "ai_input_capture": "query"},
        "ask {query}",
        False,
        100,
        {"query": "weather tomorrow"},
        {"query": (4, len("ask weather tomorrow"))},
    )

    assert request_rules.rule_provider_input(match, "ask weather tomorrow?!  ") == (
        "weather tomorrow?!  "
    )


@pytest.mark.parametrize(
    ("capture", "slots"),
    [(None, {"query": "hello"}), ("query", {}), ("query", {"query": "  "})],
)
def test_rule_provider_input_rejects_missing_capture_values(
    capture: str | None, slots: dict[str, str]
) -> None:
    match = request_rules.RuleMatch(
        {"ai_input_mode": "capture", "ai_input_capture": capture},
        "say {query}",
        False,
        100,
        slots,
    )

    with pytest.raises(HomeAssistantError, match="Captured AI input is unavailable"):
        request_rules.rule_provider_input(match, "say hello")


def test_rule_group_validation_cleans_values_and_rejects_duplicate_ids() -> None:
    assert request_rules.validate_rule_groups(
        [{"id": " kitchen ", "name": " Kitchen Lights "}]
    ) == [{"id": "kitchen", "name": "Kitchen Lights"}]
    with pytest.raises(ValueError, match="group ids must be unique"):
        request_rules.validate_rule_groups(
            [{"id": "same", "name": "One"}, {"id": "same", "name": "Two"}]
        )
    with pytest.raises(ValueError, match="each group needs an id and name"):
        request_rules.validate_rule_groups([{"id": "missing-name"}])
