"""Only supported, successful calls can prompt a Request Rule suggestion."""

from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    make_tool_result_content,
)
from custom_components.extended_openai_conversation_responses.shortcut_policy import (
    creation_mode,
    shortcut_policy_allows,
)
from custom_components.extended_openai_conversation_responses.simple_request_rules import (
    shortcut_creation_tool,
    suggestion_candidate,
)
from homeassistant.core import Context
from homeassistant.helpers import llm

_LIGHT = {
    "domain": "light",
    "service": "turn_on",
    "service_data": {"entity_id": "light.lamp", "brightness_pct": 40},
}
_TV = {
    "domain": "media_player",
    "service": "turn_off",
    "service_data": {"entity_id": ["media_player.tv"]},
}
_SUCCESS = {"success": True}
_TOOLS = [
    shortcut_creation_tool(),
    {
        "spec": {"name": "lights"},
        "function": {"type": "native", "name": "execute_service"},
    },
    {
        "spec": {"name": "control"},
        "function": {"type": "native", "name": "execute_service_single"},
    },
]


def _exchange(args, receipt, *, name="lights", number="c1", error=False):
    return llm.ToolInput(
        id=number, tool_name=name, tool_args=args
    ), make_tool_result_content(
        agent_id="assistant",
        tool_call_id=number,
        tool_name=name,
        error=error,
        tool_result={"result": receipt},
    )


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


def test_native_aliases_and_receipts_from_only_the_current_round():
    first, a = _exchange({"list": [_TV], "timing": {"mode": "now"}}, [_SUCCESS])
    second, b = _exchange(_LIGHT, _SUCCESS, name="control", number="c2")
    check = Mock(return_value=True)
    assert suggestion_candidate(_TOOLS, [first, second], [object(), a, b], check)
    check.assert_called_once_with(
        [_TV | {"service_data": {"entity_id": "media_player.tv"}}, _LIGHT]
    )
    assert not suggestion_candidate(_TOOLS, [first, second], [a], check)
    assert not suggestion_candidate(_TOOLS, [first, second], [b, a], check)
    assert not suggestion_candidate(_TOOLS, [first, second], [a, b, object()], check)
    assert not suggestion_candidate(_TOOLS[1:], [second], [b], check)
    assert not suggestion_candidate(_TOOLS, [second] * 6, [b] * 6, check)
    assert not suggestion_candidate(_TOOLS, [], [], check)
    check.assert_called_once()


@pytest.mark.parametrize(
    "args,receipt",
    [
        ({"list": [_TV]}, [_SUCCESS]),
        ({"list": [_LIGHT, _LIGHT]}, [_SUCCESS, _SUCCESS]),
        ({"list": [_LIGHT], "timing": {"mode": "delay", "seconds": 2}}, [_SUCCESS]),
        ({"list": [_LIGHT], "delay": 1}, [_SUCCESS]),
        ({"list": [_LIGHT | {"timing": {}}]}, [_SUCCESS]),
        ({"list": [_LIGHT | {"service": "toggle"}]}, [_SUCCESS]),
        (
            {
                "list": [
                    _LIGHT | {"service_data": {"entity_id": ["light.a", "light.b"]}}
                ]
            },
            [_SUCCESS],
        ),
        (
            {
                "list": [
                    _LIGHT
                    | {"service_data": {"entity_id": "light.a", "brightness_pct": True}}
                ]
            },
            [_SUCCESS],
        ),
        ({"list": [_LIGHT]}, []),
        ({"list": [_LIGHT]}, [{"success": 1}]),
        ({"list": [_LIGHT, _TV]}, [_SUCCESS, {"success": False}]),
        ({"list": [_LIGHT]}, [{"scheduled": True}]),
        ({"list": [_LIGHT]}, {"success": True}),
        ({"list": [_LIGHT] * 6}, [_SUCCESS] * 6),
        ({"list": []}, []),
    ],
)
def test_ineligible_results_never_consult_saved_rules(args, receipt):
    call, result = _exchange(args, receipt)
    check = Mock()
    assert not suggestion_candidate(_TOOLS, [call], [result], check)
    check.assert_not_called()


def test_no_suggestions_with_a_custom_implementation_or_a_ha_failure():
    call, result = _exchange(_LIGHT, _SUCCESS, name="control")
    custom = {"spec": {"name": "control"}, "function": {"type": "template"}}
    check = Mock()
    assert not suggestion_candidate(
        [shortcut_creation_tool(), custom], [call], [result], check
    )
    call, failure = _exchange(_LIGHT, _SUCCESS, name="control", error=True)
    assert not suggestion_candidate(_TOOLS, [call], [failure], check)
    check.assert_not_called()
