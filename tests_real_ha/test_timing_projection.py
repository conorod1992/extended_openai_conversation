"""Timing admission must distinguish authored business inputs from unsafe actions."""

from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    timing_dispatch as timing,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template


def _template(source, variable="list"):
    return {
        "type": "template",
        "value_template": source,
        "response_variable": variable,
        "parse_result": True,
    }


def _composite(source, variable="list"):
    native = "execute_service" if variable == "list" else "execute_service_single"
    return {
        "function": {
            "type": "composite",
            "sequence": [
                _template(source, variable),
                {"type": "native", "name": native},
            ],
        },
        "spec": {
            "name": "switch",
            "parameters": {
                "type": "object",
                "properties": {"local_time": {"type": "string"}},
            },
        },
    }


async def _classify(hass, tool, arguments, spec=None):
    held, _, _ = await timing.async_classify_model_timing(
        hass, tool, arguments, timing_spec=spec, legacy_delay=False
    )
    return held


@pytest.mark.parametrize(
    "source",
    [
        "{{ local_time ",
        "{#" + "x" * timing._MAX_TEMPLATE_SOURCE + "#}{{ local_time }}",
        "{{ [" + "local_time," * (timing._MAX_TEMPLATE_NODES + 1) + "] }}",
        "{% set local_time = '23:00' %}{{ local_time }}",
        "{% for local_time in items %}{{ local_time }}{% endfor %}",
        "{% macro local_time() %}12:00{% endmacro %}{{ local_time() }}",
        "{% import 'x.jinja' as local_time %}{{ local_time }}",
        "{% from 'x.jinja' import local_time %}{{ local_time }}",
        "{% from 'x.jinja' import clock as local_time %}{{ local_time }}",
    ],
    ids=[
        "syntax",
        "source-limit",
        "node-limit",
        "assignment",
        "loop",
        "macro",
        "import",
        "from",
        "alias",
    ],
)
async def test_unreadable_or_shadowed_template_cannot_claim_model_time(hass, source):
    assert await _classify(hass, _composite(source), {"local_time": "19:30"})


@pytest.mark.parametrize(
    ("expression", "arguments"),
    [
        ("value | default('other')", {"value": []}),
        ("value | default('other', true)", {"value": []}),
        ("value | default('other')", {}),
        ("payload[5] | default('none')", {"payload": [0, 1]}),
        ("payload[-1]", {"payload": ["first", "last"]}),
        ("payload.actions", {"payload": {"actions": [{"service": "turn_on"}]}}),
        ("a if is_state('sensor.x','on') else b", {"a": "a", "b": "b"}),
        (
            "(a if is_state('sensor.x','on') else b) | default('other')",
            {"a": "a", "b": "b"},
        ),
    ],
)
async def test_exact_or_enumerated_outputs_agree_with_ha(hass, expression, arguments):
    source = "{{ " + expression + " }}"
    template = timing._template_arguments(hass, _template(source))
    plan = timing._TemplateOutput(template.exact, {}, template.globals)
    projected = timing._InputEvaluation(arguments).project(plan)
    actual = Template(source, hass).async_render(arguments, parse_result=True)
    if isinstance(projected, timing._UnresolvedInput):
        assert not projected.truncated and actual in projected.choices
    else:
        assert actual == projected


@pytest.mark.parametrize(
    "source",
    [
        "{{ [{key_name: domain, 'service': service}] }}",
        "{{ payload | default(x, value=y) }}",
        "{{ payload | default(x, default_value=y) }}",
        "{{ " + "[" * 40 + "payload" + "]" * 40 + " }}",
        "{{ payload.a.b.c.d.e.f.g.h.i }}",
        "{{ text[keys] }}",
        "{{ missing | upper }}",
    ],
)
async def test_unresolved_expression_cannot_certify_a_pure_data_operation(hass, source):
    access = timing.action_timing_access(
        hass, {"function": _template(source), "spec": {}}, {"text": "abc", "keys": [0]}
    )
    assert access.writes is timing.TimingEffectScope.UNKNOWN


async def test_forwarding_known_model_data_neither_reads_nor_writes_ha(hass):
    tool = {"function": _template("{{ payload }}"), "spec": {}}
    access = timing.action_timing_access(hass, tool, {"payload": [1, 2]})
    assert access.writes == timing.NO_TIMING_WRITES and not access.reads


@pytest.mark.parametrize(
    "function",
    [
        {"type": "script", "sequence": []},
        {
            "type": "ha_llm",
            "source_type": "integration",
            "source_id": "assist",
            "api_id": "assist",
            "tool_name": "HassTurnOn",
        },
    ],
)
async def test_undeclared_delay_is_held_even_without_parameters(hass, function):
    tool = {"function": function, "spec": {"name": "lights"}}
    if function["type"] == "ha_llm":
        tool["spec"]["parameters"] = {"type": "object", "properties": {}}
    assert await _classify(hass, tool, {"delay": "00:10:00"})


async def test_explicit_timing_preserves_script_business_delay(hass):
    spec = {
        "name": "wait",
        "parameters": {
            "type": "object",
            "required": ["timing"],
            "properties": {
                "delay_seconds": {"type": "integer"},
                "timing": {"type": "object"},
            },
        },
    }
    tool = {
        "function": {"type": "script", "sequence": []},
        "spec": spec,
        "action_timing": True,
    }
    assert not await _classify(
        hass, tool, {"delay_seconds": 30, "timing": {"mode": "now"}}, spec
    )


@pytest.mark.parametrize("composite", [False, True])
async def test_timing_validation_only_defers_ordinary_schema_errors(
    hass, monkeypatch, composite
):
    tool = (
        _composite("{{ payload }}")
        if composite
        else {
            "function": {"type": "script"},
            "spec": {
                "name": "switch",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    )
    args = {"payload": "oops"} if composite else {"delay": "00:10:00"}
    validate = AsyncMock(side_effect=HomeAssistantError("invalid input"))
    monkeypatch.setattr(timing, "async_validate_function_arguments", validate)
    assert await _classify(hass, tool, args) is (not composite)
    validate.assert_awaited_once()
    validate.side_effect = timing.FunctionValidationInfrastructureError(
        "worker unavailable"
    )
    with pytest.raises(timing.FunctionValidationInfrastructureError):
        await _classify(hass, tool, args)


def test_projection_limits_do_not_certify_unexamined_records():
    limit = timing._MAX_TEMPLATE_NODES
    values = [1] * limit + [timing._ABSENT]
    assert not timing._known_input(values)
    assert not timing._known_input(dict(enumerate(values)))
    assert timing._known_input(values[: limit - 1])
    assert not timing._known_input(values[:limit])
    unknown = timing._UnresolvedInput
    for candidate in (
        unknown(truncated=True),
        unknown(([{}] * (limit + 1),)),
        unknown(({},) * limit),
    ):
        assert timing._possible_native_record_timing(candidate, member=False)
    evaluation = timing._InputEvaluation({})
    evaluation.remaining = 1
    assert evaluation.parse_output(unknown(("a", "b")), 0).truncated


def test_default_selection_accounts_for_falsey_unknown_and_truncated_choices():
    choices = timing._UnresolvedInput
    assert not timing._may_select_default(choices(([],)), replace_falsey=False)
    assert timing._may_select_default(choices(([],)), replace_falsey=True)
    for value in (
        choices(),
        choices(truncated=True),
        choices((1,) * timing._MAX_TEMPLATE_NODES),
    ):
        assert timing._may_select_default(value, replace_falsey=False)


@pytest.mark.parametrize(
    ("expression", "variable", "overlaps"),
    [
        ("{{ target }}", "entity_id", False),
        ("{{ 'light.hall' }}", "entity_id", True),
        ("{{ 'light' }}", "domain", False),
        ("{{ states('sensor.domain') }}", "domain", True),
    ],
)
async def test_projected_single_action_only_reorders_provably_disjoint_writes(
    hass, expression, variable, overlaps
):
    from tests_real_ha.test_exact_action_timing import _install_timing_lights

    calls = await _install_timing_lights(hass, "light.hall", "light.study")
    direct = {
        "function": {"type": "native", "name": "execute_service_single"},
        "spec": {},
    }
    earlier = timing.action_timing_access(
        hass,
        direct,
        {"domain": "light", "service": "turn_on", "entity_id": "light.hall"},
    )
    assert earlier.writes and earlier.writes[0].entities == {"light.hall"}
    arguments = {
        "domain": "light",
        "service": "turn_on",
        "entity_id": "light.study",
        "target": "light.study",
    }
    arguments.pop(variable)
    access = timing.action_timing_access(
        hass, _composite(expression, variable), arguments
    )
    assert access.depends_on(earlier) is overlaps
    if not overlaps:
        assert access.writes and access.writes[0].entities == {"light.study"}
    assert calls == []


@pytest.mark.parametrize("domain", ["homeassistant", "light"])
async def test_timing_ignores_entities_without_a_matching_power_service(hass, domain):
    from tests_real_ha.test_exact_action_timing import _install_timing_lights

    calls = await _install_timing_lights(hass, "light.hall")
    hass.states.async_set("sensor.temperature", "15")
    effects = timing.native_service_timing_effects(
        hass, domain, "turn_on", {"entity_id": ["light.hall", "sensor.temperature"]}
    )
    assert effects and len(effects) == 1 and effects[0].entities == {"light.hall"}
    assert calls == []
