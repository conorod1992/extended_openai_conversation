"""Captured AI handoff and backup contracts."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.ha_typing_compat import (
    UNDEFINED,
)
from custom_components.extended_openai_conversation_responses.request_rule_match_preview import (
    async_request_rule_match_preview,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    RequestRuleRuntime,
    RequestRules,
    async_evaluate_rule,
    validate_rule,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_request_rules import FakeServices, MemoryStore, local_rule


def captured_routing_rule():
    rule = local_rule("Deep think", ["deep think {question}"], "sentence_pattern")
    rule["action_type"] = "model_routing"
    rule["action"] = {
        "model": "gpt-5",
        "reasoning_effort": "",
        "scope": "request",
        "reset": False,
        "continue_to_ai": True,
    }
    rule["ai_input_mode"] = "capture"
    rule["ai_input_capture"] = "question"
    return rule


def test_captured_ai_input_requires_every_variant_and_branch() -> None:
    rule = captured_routing_rule()
    assert validate_rule(rule)["ai_input_capture"] == "question"
    rule["phrases"].append("think carefully")
    with pytest.raises(ValueError, match=r"every trigger|same slots"):
        validate_rule(rule)
    rule["phrases"] = ["deep think [{question}]"]
    with pytest.raises(ValueError, match="every match"):
        validate_rule(rule)
    rule["phrases"] = ["deep think {question}"]
    rule["ai_input_capture"] = "stale"
    with pytest.raises(ValueError, match="every trigger"):
        validate_rule(rule)


@pytest.mark.parametrize(
    ("pattern", "text", "provider_input"),
    [
        (
            "deep think {question}",
            "deep think why is the sky blue?",
            "why is the sky blue?",
        ),
        ("deep think {question} then sky", "deep think sky then sky?", "sky"),
        ("deep think sky then {question}", "deep think sky then sky？", "sky？"),
    ],
)
async def test_captured_ai_handoff_and_preview_share_resolved_input(
    hass, pattern, text, provider_input
) -> None:
    rule = captured_routing_rule()
    rule["phrases"] = [pattern]
    stored = RequestRules(MemoryStore({"rules": [rule]}))
    await stored.async_initialize()
    evaluated = await async_evaluate_rule(
        hass, stored, RequestRuleRuntime(), text, "session"
    )
    preview = await async_request_rule_match_preview(hass, stored, text)
    assert evaluated is not None and not evaluated.consume
    assert evaluated.provider_input == provider_input
    assert preview["matched_rules"][0]["ai_input"] == {
        "mode": "capture",
        "capture": "question",
        "provider_input": evaluated.provider_input,
    }


async def test_captured_ai_input_survives_backup_and_old_rules_default_original() -> (
    None
):
    stored = RequestRules(MemoryStore({"rules": [captured_routing_rule()]}))
    await stored.async_initialize()
    backup = await stored.async_backup_data()
    restored = RequestRules.validate_backup_data(backup)
    assert restored["rules"][0]["ai_input_mode"] == "capture"
    assert restored["rules"][0]["ai_input_capture"] == "question"
    old = RequestRules.validate_backup_data({"rules": [local_rule()]})
    assert old["rules"][0]["ai_input_mode"] == "original"
    assert old["rules"][0]["ai_input_capture"] is None


async def test_local_captured_handoff_only_after_success(hass, monkeypatch) -> None:
    from custom_components.extended_openai_conversation_responses import request_rules

    class FakeScript:
        def __init__(self, home_assistant, sequence, *_args, **_kwargs):
            self.hass = home_assistant
            self.sequence = sequence

        async def async_run(self, _variables, _context=None):
            variables = dict(_variables)
            for action in self.sequence:
                if "variables" in action:
                    values = action["variables"]
                    variables.update(
                        values.async_simple_render(variables)
                        if hasattr(values, "async_simple_render")
                        else values
                    )
                    continue
                domain, service = action["action"].split(".", 1)
                await self.hass.services.async_call(domain, service)
            return SimpleNamespace(variables=variables, conversation_response=UNDEFINED)

        async def async_unload(self):
            pass

    async def validate_actions(_hass, actions):
        return actions

    monkeypatch.setattr(request_rules, "Script", FakeScript)
    monkeypatch.setattr(
        request_rules, "async_validate_actions_config", validate_actions
    )
    rule = local_rule("Ask", ["ask {question}"], "sentence_pattern")
    rule["action"]["continue_to_ai"] = True
    rule["ai_input_mode"] = "capture"
    rule["ai_input_capture"] = "question"
    stored = RequestRules(MemoryStore({"rules": [rule]}))
    await stored.async_initialize()
    services = FakeServices()
    hass.services = services
    success = await async_evaluate_rule(
        hass, stored, RequestRuleRuntime(), "ask why", "session"
    )
    assert success is not None and not success.consume
    assert success.provider_input == "why"
    assert len(services.calls) == 1
    hass.services = FakeServices(fail=True)
    failed = await async_evaluate_rule(
        hass, stored, RequestRuleRuntime(), "ask why", "session"
    )
    assert failed is not None and failed.consume and not failed.successful
    assert failed.provider_input is None


def custom_rule(prompt, phrases=None):
    phrases = phrases or ["morning briefing"]
    rule = local_rule("Custom request", phrases, "sentence_pattern" if "{" in phrases[0] else "equals")
    rule.update(
        action_type="model_routing",
        action={"continue_to_ai": True, "scope": "conversation"},
        ai_input_mode="custom",
        ai_input_custom=prompt,
    )
    return rule


@pytest.mark.parametrize(
    ("phrases", "prompt", "error"),
    [
        (["ask {topic}"], "Explain {missing}", "every trigger"),
        (["ask {topic}", "explain [{topic}]"], "Explain {topic}", "every match"),
        (["ask [{topic}]"], "Explain {topic}", "every match"),
        (["morning briefing"], "Explain {topic}", "every trigger"),
        (None, "  ", "required"),
        (None, "\ud800", "Unicode"),
        (None, "a" * 2049, "too long"),
    ],
)
def test_custom_input_requires_valid_authored_text_and_guaranteed_captures(phrases, prompt, error):
    with pytest.raises(ValueError, match=error):
        validate_rule(custom_rule(prompt, phrases))


async def test_custom_ai_only_uses_effective_settings_without_retaining_a_route(hass):
    rule = custom_rule("Explain {topic}\nKeep {{ 1 / 0 }} literal.", ["ask {topic}"])
    store = RequestRules(MemoryStore())
    await store.async_initialize()
    saved = await store.async_create(rule)
    runtime = RequestRuleRuntime()
    raw = "ask {other} and {{ its value }}"
    expected = "Explain {other} and {{ its value }}\nKeep {{ 1 / 0 }} literal."
    for keep_route in (False, True):
        if keep_route:
            runtime.set("session", {"chat_model": "gpt-5"}, rule_id="previous")
        before = runtime._conversation_overrides.copy()
        result = await async_evaluate_rule(hass, store, runtime, raw, "session")
        assert not result.consume
        assert result.provider_input == expected
        assert result.request_override is None
        assert runtime._conversation_overrides == before
    preview = await async_request_rule_match_preview(hass, store, raw)
    assert preview["matched_rules"][0]["ai_input"]["provider_input"] == expected
    duplicate = await store.async_duplicate(saved["id"])
    assert duplicate["ai_input_custom"] == rule["ai_input_custom"]
    restored = RequestRules(MemoryStore())
    await restored.async_initialize()
    await restored.async_replace_backup(await store.async_backup_data())
    assert restored.match(raw).rule["ai_input_custom"] == rule["ai_input_custom"]


@pytest.mark.parametrize("route", ["local_action", "model_routing"])
async def test_oversized_custom_expansion_fails_before_actions_or_reset(hass, monkeypatch, route):
    from custom_components.extended_openai_conversation_responses import request_rules as rr

    rule = custom_rule("{topic}" * 5, ["ask {topic}"])
    if route == "local_action":
        rule["action_type"] = route
        rule["action"] = {**local_rule()["action"], "continue_to_ai": True}
    else:
        rule["action"]["reset"] = True
    stored = RequestRules(MemoryStore())
    await stored.async_initialize()
    await stored.async_create(rule)
    runtime = RequestRuleRuntime()
    runtime.set("session", {"chat_model": "gpt-5"})
    monkeypatch.setattr(rr, "Script", lambda *_a, **_kw: pytest.fail("Native Script started"))
    text = "ask " + "x" * 900
    with pytest.raises(HomeAssistantError, match="Expanded custom AI input is too long"):
        await async_evaluate_rule(hass, stored, runtime, text, "session")
    assert runtime.peek("session") == {"chat_model": "gpt-5"}
    preview = await async_request_rule_match_preview(hass, stored, text)
    assert preview["matched"] and preview["execution"]["status"] == "blocked"
    assert preview["matched_rules"][0]["ai_input"] is None


@pytest.mark.parametrize("length", [1024, 1025])
async def test_custom_expansion_respects_exact_character_boundary(hass, length):
    stored = RequestRules(MemoryStore())
    await stored.async_initialize()
    await stored.async_create(custom_rule("{topic}" * 4, ["ask {topic}"]))
    text = "ask " + "é" * length
    if length == 1024:
        result = await async_evaluate_rule(hass, stored, RequestRuleRuntime(), text, "session")
        assert result.provider_input == "é" * 4096
    else:
        with pytest.raises(HomeAssistantError, match="maximum 4096 characters"):
            await async_evaluate_rule(hass, stored, RequestRuleRuntime(), text, "session")
