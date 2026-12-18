"""Side-effect-free Request Rule management preview tests."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import management_ui
from custom_components.extended_openai_conversation_responses.request_rule_match_preview import (
    async_request_rule_match_preview,
    request_rule_match_preview,
)
from custom_components.extended_openai_conversation_responses.request_rule_patterns import (
    SentenceMatchLimitError,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    RuleMatch,
)
from homeassistant.exceptions import HomeAssistantError


def _local_match() -> RuleMatch:
    return RuleMatch(
        rule={
            "id": "good-night",
            "name": "Good night",
            "match_type": "sentence_pattern",
            "action_type": "local_action",
            "action": {"actions": [{"action": "script.turn_on"}, {"delay": 1}]},
        },
        phrase="good night {room}",
        fuzzy=False,
        score=100.0,
        slots={"room": "kitchen"},
    )


def test_preview_summarizes_match_without_action_payloads() -> None:
    result = request_rule_match_preview(_local_match())
    assert result == {
        "matched": True,
        "rule": {
            "id": "good-night",
            "name": "Good night",
            "match_type": "sentence_pattern",
            "action_type": "local_action",
        },
        "matched_phrase": "good night {room}",
        "fuzzy": False,
        "score": 100.0,
        "captured_values": {"room": "kitchen"},
        "would_do": {
            "type": "local_action",
            "action_count": 2,
            "consumed": True,
            "provider_input": "none",
        },
    }
    assert "actions" not in result["would_do"]


def test_preview_lists_function_without_executing_or_inventing_result() -> None:
    match = _local_match()
    match.rule["action"] = {
        "actions": [
            {
                "action": "extended_openai_conversation_responses.call_function",
                "data": {
                    "function": "get_battery",
                    "arguments": {},
                },
            }
        ],
        "continue_to_ai": True,
    }
    preview = request_rule_match_preview(match)
    assert preview["would_do"] == {
        "type": "local_action",
        "action_count": 1,
        "consumed": None,
        "provider_input": "conditional",
        "conditional": True,
        "functions": [{"name": "get_battery"}],
    }
    assert preview["conditional"] is True
    assert "result" not in preview["would_do"]


async def test_preview_reports_currently_unavailable_services_without_claiming_failure():
    match = _local_match()
    match.rule["action"]["actions"] = [
        {"action": "test.available"},
        {"action": "test.absent"},
        {"action": "test.disabled", "enabled": False},
        {"action": "test.{room}"},
    ]

    class Rules:
        async def async_match(self, _hass, _text):
            return match

    hass = SimpleNamespace(services=SimpleNamespace(
        has_service=lambda domain, service: (domain, service) == ("test", "available"),
    ))
    result = await async_request_rule_match_preview(hass, Rules(), "good night kitchen")
    assert result["matched"]
    assert result["execution"]["status"] == "unchecked"
    assert result["execution"]["diagnostics"] == ["Service test.absent is currently unavailable."]


async def test_preview_reports_disabled_function_group_from_current_configuration(hass):
    match = _local_match()
    match.rule["action"]["actions"] = [{
        "action": "extended_openai_conversation_responses.call_function",
        "data": {"function": "probe", "arguments": {"opaque": "{{ 1 / 0 }}"}},
    }]
    options = {
        "functions": [{"spec": {"name": "probe", "description": "Probe",
            "parameters": {"type": "object", "properties": {}}},
            "function": {"type": "native", "name": "get_user_from_user_id"}}],
        "function_groups": [{"id": "test", "name": "Test", "description": "Probe",
            "enabled": False, "loading_mode": "on_demand", "functions": ["probe"]}],
    }

    class Rules:
        async def async_match(self, _hass, _text):
            return match

    async def diagnostics():
        result = await async_request_rule_match_preview(
            hass, Rules(), "good night kitchen", request_options=options,
        )
        assert result["matched"] and result["execution"]["status"] == "unchecked"
        return result["execution"]["diagnostics"]

    assert "Function Group `test` is disabled" in (await diagnostics())[0]
    options["function_groups"][0]["enabled"] = True
    assert await diagnostics() == []
    options["functions"][0]["enabled"] = False
    assert await diagnostics() == ["Function Tool probe is unavailable or disabled."]


@pytest.mark.parametrize("match_type,handoff", [("equals", False), ("starts_with", True)])
async def test_single_legacy_routing_summary_and_chain_agree(hass, match_type, handoff):
    match = RuleMatch(
        rule={
            "id": "legacy", "name": "Legacy", "match_type": match_type,
            "action_type": "model_routing", "action": {"model": "gpt-5"},
        },
        phrase="think", fuzzy=False, score=100,
    )

    class Rules:
        async def async_match(self, _hass, _text):
            return match

    result = await async_request_rule_match_preview(hass, Rules(), "think carefully")
    assert result["would_do"]["consumed"] is (not handoff)
    assert result["would_do"]["provider_input"] == ("original" if handoff else "none")
    item = result["matched_rules"][0]
    assert item["would_do"] == result["would_do"]
    assert item["status"] == ("would_send_to_ai" if handoff else "stopped")
    assert item["ai_input"] == (
        {"mode": "original", "capture": None, "provider_input": "think carefully"}
        if handoff else None
    )


def test_preview_summarizes_model_routing_and_no_match() -> None:
    match = RuleMatch(
        rule={
            "id": "think",
            "name": "Think carefully",
            "match_type": "starts_with",
            "action_type": "model_routing",
            "action": {
                "reset": False,
                "model": "gpt-5",
                "reasoning_effort": "high",
                "scope": "conversation",
            },
        },
        phrase="think carefully",
        fuzzy=True,
        score=93.47,
    )
    assert request_rule_match_preview(match)["would_do"] == {
        "type": "model_routing",
        "reset": False,
        "model": "gpt-5",
        "reasoning_effort": "high",
        "scope": "conversation",
        "consumed": False,
        "provider_input": "original",
    }
    assert request_rule_match_preview(match)["score"] == 93.5
    assert request_rule_match_preview(None) == {"matched": False}


@pytest.mark.parametrize("action", ["test_match"])
async def test_management_test_actions_never_delegate_to_real_processing(
    monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    matched_text: list[str] = []

    class Rules:
        async def async_match(self, _hass, text: str):
            matched_text.append(text)
            return _local_match()

    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda _hass, _entry_id, _subentry_id: (object(), SimpleNamespace(data={})),
    )

    async def get_rules(_hass, _entry_id, _subentry_id):
        return Rules()

    monkeypatch.setattr(management_ui, "async_get_request_rules", get_rules)
    command = management_ui.async_management_command
    hass = SimpleNamespace(
        data={},
        services=SimpleNamespace(
            async_call=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("Home Assistant services must not be called")
            )
        ),
    )
    result = await command(
        hass,
        "admin-user",
        True,
        {
            "section": "request_rules",
            "action": action,
            "entry_id": "entry",
            "subentry_id": "agent",
            "text": "  good night kitchen  ",
        },
    )
    assert result["matched"] is True
    assert result["rule"]["name"] == "Good night"
    assert matched_text == ["  good night kitchen  "]


async def test_match_preview_reports_bounded_match_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preview should surface limits and never fall through to real processing."""

    class Rules:
        async def async_match(self, _hass, _text: str):
            raise SentenceMatchLimitError(
                "Request Rule matching supports at most 2048 characters"
            )

    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda _hass, _entry_id, _subentry_id: (object(), SimpleNamespace(data={})),
    )

    async def get_rules(_hass, _entry_id, _subentry_id):
        return Rules()

    monkeypatch.setattr(management_ui, "async_get_request_rules", get_rules)
    command = management_ui.async_management_command
    with pytest.raises(HomeAssistantError, match="2048 characters"):
        await command(
            SimpleNamespace(data={}),
            "admin-user",
            True,
            {
                "section": "request_rules",
                "action": "test_match",
                "entry_id": "entry",
                "subentry_id": "agent",
                "text": "oversized",
            },
        )


async def test_match_preview_requires_admin_and_text() -> None:

    command = management_ui.async_management_command
    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await command(
            SimpleNamespace(data={}),
            "user",
            False,
            {
                "section": "request_rules",
                "action": "test_match",
                "entry_id": "entry",
                "subentry_id": "agent",
                "text": "hello",
            },
        )


def test_preview_uses_explicit_routing_flow_not_match_type() -> None:
    match = RuleMatch(
        rule={
            "id": "standalone-broad-rule",
            "name": "Standalone broad rule",
            "match_type": "starts_with",
            "action_type": "model_routing",
            "action": {
                "reset": False,
                "model": "gpt-5",
                "reasoning_effort": "high",
                "scope": "conversation",
                "continue_to_ai": False,
            },
        },
        phrase="think carefully",
        fuzzy=False,
        score=100.0,
    )
    result = request_rule_match_preview(match)["would_do"]
    assert result["consumed"] is True
    assert result["provider_input"] == "none"


@pytest.mark.parametrize(
    ("actions", "provider_input"),
    [
        ([{"stop": "Stopped", "enabled": False}], "original"),
        ([{"stop": "Stopped", "enabled": "{{ enabled }}"}], "conditional"),
        ([{"stop": "{{ literal_stop_message }}"}], "none"),
        (
            [{"set_conversation_response": "Done"}, {"set_conversation_response": None}],
            "original",
        ),
        ([{"set_conversation_response": ""}], "none"),
        ([{"set_conversation_response": "{{ recorded }}"}], "conditional"),
    ],
)
def test_preview_respects_native_termination_before_ai_handoff(
    actions, provider_input
):
    match = _local_match()
    match.rule["action"].update(actions=actions, continue_to_ai=True)
    preview = request_rule_match_preview(match)["would_do"]
    assert preview["provider_input"] == provider_input
    assert preview.get("terminal", False) == (provider_input == "none")


async def test_dynamic_function_and_stopped_capture_preview_do_not_imply_ai_handoff(
    hass,
):
    """A runtime-only Function is unresolved, and stop still prevents handoff."""
    from unittest.mock import AsyncMock

    match = _local_match()
    match.rule.update(ai_input_mode="capture", ai_input_capture="room")
    match.rule["action"].update(
        continue_to_ai=True,
        actions=[
            {
                "action": "extended_openai_conversation_responses.call_function",
                "data": {"function": "{{ chosen_tool }}", "arguments": {}},
            },
            {"stop": "Finished locally"},
        ],
    )
    preview = await async_request_rule_match_preview(
        hass,
        SimpleNamespace(async_match=AsyncMock(return_value=match)),
        "good night kitchen",
        request_options={"functions": []},
    )
    assert preview["execution"]["diagnostics"] == []
    assert preview["would_do"]["terminal"]
    assert preview["would_do"]["provider_input"] == "none"
    (step,) = preview["matched_rules"]
    assert step["status"] == "stopped"
    assert step["ai_input"] is None
    hass.services.async_call.assert_not_called()
