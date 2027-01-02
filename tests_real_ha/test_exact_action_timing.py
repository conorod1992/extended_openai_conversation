"""Exercise EOAI scheduling through both SDK formats and the real HA queue."""

from contextlib import suppress
from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.extended_openai_conversation_responses.agent_config import (
    normalize_agent_config,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOL_ERROR_RECOVERY,
    CONF_FUNCTION_TOOLS,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
    FUNCTION_GROUP_LOADER_TOOL_NAME,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    async_discover,
    current_snapshot,
    new_reference_tool,
    preview_context,
)
from custom_components.extended_openai_conversation_responses.local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
    persisted_config_projection,
)
from custom_components.extended_openai_conversation_responses.management_request_preview import (
    async_preview_effective_request,
)
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.components.light.const import DATA_COMPONENT as LIGHT_COMPONENT
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    floor_registry as fr,
    label_registry as lr,
    llm,
    target as target_helpers,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests_real_ha.entity_service_probe import register_entity_service_probe
from tests_real_ha.llm_tool_fixtures import native_tool_result
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_delayed_tool_due_reauthorization import (
    _ENTITY_ID as _RESTRICTED_ENTITY,
    _execute_now,
    _restricted_user,
    _set_control_permission,
)
from tests_real_ha.test_function_execution_composition import _responses_sse_tool_calls
from tests_real_ha.test_ha_llm_tool_acceptance import AcceptanceAPI, AcceptanceEchoTool
from tests_real_ha.test_provider_wire_e2e import (
    _TOOL_ARGUMENTS,
    _TOOL_CALL_ID,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _prepare_service,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
    _tool_result_from_chat_request,
    _tool_result_from_responses_request,
)

_NAME = "execute_services"


def _assert_clarification(result, *, action_ran=False):
    """Ask for clarification only when no sibling effect needs acknowledgement."""
    if action_ran:
        assert result.response.error_code is not None
        assert not result.continue_conversation
        speech = result.response.speech["plain"]["speech"]
        assert "Please confirm" not in speech and "?" not in speech
    else:
        assert result.response.error_code is None
        assert result.continue_conversation and result.conversation_id


def _wire_result(api_mode, request, call_id):
    body = request["body"]
    if api_mode == API_MODE_RESPONSES:
        return json.loads(
            next(
                item["output"]
                for item in body["input"]
                if item.get("call_id") == call_id
                and item["type"] == "function_call_output"
            )
        )
    return json.loads(
        next(
            item["content"]
            for item in body["messages"]
            if item.get("tool_call_id") == call_id
        )
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("future_first", [True, False])
@pytest.mark.parametrize("recovery", [True, False])
@pytest.mark.parametrize("rejection", ["timing", "service-schema"])
async def test_batch_checks_future_before_overlapping_immediate_dispatch(
    hass, freezer, monkeypatch, api_mode, future_first, recovery, rejection
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, recovery=recovery)
    target, other = "light.timing_target", "light.timing_other"
    calls = await _install_timing_lights(hass, target, other)
    requested = _timing_light_action(target, brightness=100)
    invalid = deepcopy(requested)
    due = {"mode": "at", "local_time": "2026-12-02T23:00:00"}
    if rejection == "service-schema":
        invalid["service_data"]["brightness"] = "invalid"
        timing = due
    else:
        timing = {**due, "local_time": "invalid"}
    future = ("future", _NAME, {"list": [invalid], "timing": timing})
    sibling = ("overlap", _NAME, {"list": [requested], "timing": {"mode": "now"}})
    disjoint = (
        "independent",
        _NAME,
        {
            "list": [_timing_light_action(other, brightness=150)],
            "timing": {"mode": "now"},
        },
    )
    ordered = (future, sibling) if future_first else (sibling, future)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api_mode, *ordered, disjoint),
            emit_call("correction", _NAME, {"list": [requested], "timing": due}),
            emit_text("Scheduled."),
        ],
    )

    result = await _converse(hass, agent, "Set one light at 11 pm and the other now")
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert calls == [(other, 150)]
    assert hass.states.get(target).state == "off"
    assert hass.states.get(other).attributes["brightness"] == 150
    if recovery:
        assert _speech(result) == "Scheduled."
        for call_id in ("future", "overlap"):
            assert (
                _wire_result(api_mode, wire.requests[1], call_id)["result"]["reason"]
                == "correctable_tool_error"
            )
        (independent,) = _wire_result(api_mode, wire.requests[1], "independent")[
            "result"
        ]
        assert independent["success"] is True
        (record,) = manager._records.values()
        assert (
            _wire_result(api_mode, wire.requests[2], "correction")["action_id"]
            == record.call_id
        )
        assert record.due_at == "2026-12-02T23:00:00+00:00"
        assert record.arguments == {"list": [requested]}
        await _execute_now(hass, manager, record.call_id, freezer)
        assert calls == [(other, 150), (target, 100)]
        assert hass.states.get(target).attributes["brightness"] == 100
    else:
        assert result.response.error_code is not None
        assert len(wire.requests) == 1
    assert not manager._records


async def _install_timing_lights(
    hass, *targets, initially_on=False, white_capable=False
):
    calls = []

    class Light(LightEntity):
        _attr_should_poll = False
        _attr_is_on = initially_on
        _attr_color_mode = ColorMode.RGB if white_capable else ColorMode.BRIGHTNESS
        _attr_supported_color_modes = (
            frozenset({ColorMode.RGB, ColorMode.WHITE})
            if white_capable
            else frozenset({ColorMode.BRIGHTNESS})
        )

        def __init__(self, entity_id):
            self.entity_id = entity_id
            self._attr_name = entity_id
            self._attr_unique_id = entity_id

        async def async_turn_on(self, **kwargs):
            self._attr_is_on = True
            if "brightness" in kwargs:
                self._attr_brightness = kwargs["brightness"]
            calls.append((self.entity_id, kwargs.get("brightness")))
            self.async_write_ha_state()

        async def async_turn_off(self, **kwargs):
            self._attr_is_on = False
            calls.append((self.entity_id, "off"))
            self.async_write_ha_state()

    assert await async_setup_component(hass, "light", {})
    await hass.data[LIGHT_COMPONENT].async_add_entities(
        [Light(entity_id) for entity_id in targets]
    )
    for entity_id in targets:
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    return calls


def _timing_light_action(entity_id, /, *, domain="light", service="turn_on", **data):
    if entity_id is not None:
        data["entity_id"] = [entity_id]
    return {"domain": domain, "service": service, "service_data": data}


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "contract",
    [
        "legacy",
        "legacy-non-object",
        "envelope",
        "recovery-disabled",
        "blank",
        "blank-disabled",
    ],
)
async def test_malformed_schedulable_call_requires_clarification(
    hass, monkeypatch, api_mode, contract
):
    agent = await _timed_agent(
        hass,
        api_mode,
        recovery=not contract.endswith("disabled"),
        opt_in=contract == "envelope",
    )
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    immediate = {"list": [action]}
    if contract == "envelope":
        immediate["timing"] = {"mode": "now"}
        delayed = {**immediate, "timing": {"mode": "delay", "delay_seconds": 1200}}
    else:
        delayed = {**immediate, "delay": {"minutes": 20}}
    malformed = (
        "  \t\n"
        if contract.startswith("blank")
        else (
            json.dumps([delayed])
            if contract == "legacy-non-object"
            else json.dumps(delayed)[:-1]
        )
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call("malformed", _NAME, raw_arguments=malformed),
            emit_call("immediate-retry", _NAME, immediate),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn the light on in twenty minutes")
    assert calls == []
    assert hass.states.get(target).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    _assert_clarification(result)
    assert (
        "confirm which action should run and when"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )
    confirmed = await _converse(
        hass, agent, "Confirm turning the light on now", result.conversation_id
    )
    assert _speech(confirmed) == "Done."
    assert calls == [(target, 100)]
    body = wire.requests[1]["body"]
    calls_in_history = (
        [item for item in body["input"] if item["type"] == "function_call"]
        if api_mode == API_MODE_RESPONSES
        else [
            item["function"]
            for message in body["messages"]
            for item in message.get("tool_calls", [])
        ]
    )
    assert all(
        isinstance(json.loads(item["arguments"]), dict) for item in calls_in_history
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "case", ["envelope", "schedule-at", "zero-and-future", "single", "closed"]
)
async def test_unconsumed_timing_never_dispatches_or_enters_argument_recovery(
    hass, monkeypatch, api_mode, case
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    if case == "single":
        tool["function"]["name"] = "execute_service_single"
        tool["spec"]["parameters"] = {"type": "object"}
    elif case == "closed":
        tool["spec"]["parameters"]["additionalProperties"] = False
    agent = await _timed_agent(hass, api_mode, recovery=True, opt_in=False, tool=tool)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    immediate = action if case == "single" else {"list": [action]}
    future = (
        {"schedule_at": "2026-12-02T23:00:00"}
        if case == "schedule-at"
        else {"timing": {"mode": "delay", "delay_seconds": 1200}}
    )
    if case == "zero-and-future":
        future["delay"] = {"seconds": 0}
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call("unconsumed", _NAME, {**immediate, **future}),
            emit_call("retry-now", _NAME, immediate)
            if case == "closed"
            else emit_text("Done."),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn the light on later")
    assert calls == []
    assert hass.states.get(target).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    _assert_clarification(result)
    assert (
        "confirm which action should run and when"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("recovery", [True, False])
async def test_unconsumed_timing_guards_earlier_overlap_and_allows_disjoint_write(
    hass, monkeypatch, api_mode, recovery
):
    agent = await _timed_agent(hass, api_mode, recovery=recovery, opt_in=False)
    target, other = "light.timing_target", "light.timing_other"
    calls = await _install_timing_lights(hass, target, other)
    action = _timing_light_action(target, brightness=100)
    _, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("immediate", _NAME, {"list": [action]}),
                (
                    "unconsumed",
                    _NAME,
                    {
                        "list": [action],
                        "timing": {"mode": "delay", "delay_seconds": 1200},
                    },
                ),
                (
                    "independent",
                    _NAME,
                    {
                        "list": [_timing_light_action(other, brightness=150)],
                        "delay": {"seconds": 0},
                    },
                ),
            ),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn one light on later and the other now")
    assert calls == [(other, 150)]
    assert hass.states.get(target).state == "off"
    assert hass.states.get(other).attributes["brightness"] == 150
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    assert result.response.error_code


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "case",
    [
        "item-timing",
        "item-delay",
        "outer-now",
        "declared-root",
        "declared-single",
        "declared-exact-root",
        "composite",
        "strict-item",
    ],
)
async def test_native_action_records_cannot_drop_future_timing(
    hass, monkeypatch, api_mode, case
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    properties = tool["spec"]["parameters"]["properties"]
    if case.startswith("declared-"):
        properties["schedule_at"] = {"type": "string"}
    if case == "declared-single":
        tool["function"]["name"] = "execute_service_single"
        del properties["list"]
        tool["spec"]["parameters"]["required"] = []
    elif case == "composite":
        tool["function"] = {
            "type": "composite",
            "sequence": [{"type": "composite", "sequence": [tool["function"]]}],
        }
    elif case == "strict-item":
        properties["list"]["items"]["additionalProperties"] = False
    elif case == "item-delay":
        properties["list"]["items"]["properties"]["delay"] = {"type": "object"}

    exact = case in {"outer-now", "declared-exact-root"}
    agent = await _timed_agent(hass, api_mode, recovery=True, opt_in=exact, tool=tool)
    target, other = "light.timing_target", "light.timing_other"
    calls = await _install_timing_lights(hass, target, other)
    action = _timing_light_action(target, brightness=100)
    immediate = action if case == "declared-single" else {"list": [action]}
    if exact:
        immediate["timing"] = {"mode": "now"}
    if case.startswith("declared-"):
        requested = {**immediate, "schedule_at": "2026-12-02T23:00:00"}
    else:
        timing = (
            {"delay": {"minutes": 20}}
            if case == "item-delay"
            else {"timing": {"mode": "delay", "delay_seconds": 1200}}
        )
        requested = {**immediate, "list": [{**action, **timing}]}
    emit_call, emit_text, _ = _wire_formats(api_mode)
    first = (
        _wire_batch(
            api_mode,
            ("earlier", _NAME, immediate),
            ("unsupported", _NAME, requested),
            (
                "independent",
                _NAME,
                {"list": [_timing_light_action(other, brightness=150)]},
            ),
        )
        if case == "item-timing"
        else emit_call("unsupported", _NAME, requested)
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            first,
            *([emit_text("The other light is on.")] if case == "item-timing" else []),
            emit_call("would-drop-timing", _NAME, immediate),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn the light on later")
    independent = [(other, 150)] if case == "item-timing" else []
    assert calls == independent
    assert hass.states.get(target).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    _assert_clarification(result, action_ran=bool(independent))
    assert (
        "confirm which action should run and when"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )
    if independent:
        # Acknowledge the successful sibling before retrying any effect in a
        # conversation whose previous provider continuation was interrupted.
        acknowledged = await _converse(
            hass, agent, "What happened to the other light?", result.conversation_id
        )
        assert _speech(acknowledged) == "The other light is on."
    confirmed = await _converse(
        hass, agent, "Confirm turning the light on now", result.conversation_id
    )
    assert _speech(confirmed) == "Done."
    assert calls == [*independent, (target, 100)]
    assert hass.states.get(target).state == "on"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "case", ["unavailable", "template-list", "template-alias", "template-outer-now"]
)
async def test_native_timing_at_visible_and_materialized_boundaries(
    hass, monkeypatch, api_mode, case
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    target, other = "light.timing_target", "light.timing_other"
    requested = _timing_light_action(target, brightness=100)
    independent = _timing_light_action(other, brightness=150)
    future = {**requested, "timing": {"mode": "delay", "delay_seconds": 1200}}
    if case != "unavailable":
        properties = tool["spec"]["parameters"]["properties"]
        properties["actions"] = properties.pop("list")
        tool["spec"]["parameters"]["required"] = ["actions"]
        source = (
            "{{ [actions[0], dict(actions[1], timing={'mode': 'delay', 'delay_seconds': 1200})] if actions|length == 2 else actions }}"
            if case != "template-alias"
            else "{{ [actions[0], dict(actions[1], delay={'minutes': 20})] }}"
        )
        tool["function"] = {
            "type": "composite",
            "sequence": [
                {
                    "type": "template",
                    "value_template": source,
                    "parse_result": True,
                    "response_variable": "list",
                },
                tool["function"],
            ],
        }
    agent = await _timed_agent(
        hass,
        api_mode,
        recovery=case != "template-alias",
        opt_in=case == "template-outer-now",
        tool=tool,
    )
    calls = await _install_timing_lights(hass, target, other)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    first = (
        _wire_batch(
            api_mode,
            ("earlier", _NAME, {"list": [requested]}),
            ("unavailable", "unknown_tool", {"list": [future]}),
            ("independent", _NAME, {"list": [independent]}),
        )
        if case == "unavailable"
        else emit_call(
            "materialize",
            _NAME,
            {
                "actions": [independent, requested],
                **({"timing": {"mode": "now"}} if case == "template-outer-now" else {}),
            },
        )
    )
    remaining = (
        [
            emit_call(
                "confirmed-now",
                _NAME,
                {"actions": [requested], "timing": {"mode": "now"}},
            ),
            emit_text("Done."),
        ]
        if case == "template-outer-now"
        else [emit_text("Done.")]
    )
    wire = _install_wire(monkeypatch, agent, [first, *remaining])
    result = await _converse(hass, agent, "Turn one light on later and the other now")
    assert calls == ([(other, 150)] if case == "unavailable" else [])
    assert hass.states.get(target).state == "off"
    assert hass.states.get(other).state == ("on" if case == "unavailable" else "off")
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    assert (
        "confirm which action should run and when"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )
    if case == "template-outer-now":
        confirmed = await _converse(
            hass, agent, "Confirm turning the light on now", result.conversation_id
        )
        assert _speech(confirmed) == "Done."
        assert calls == [(target, 100)]
        assert hass.states.get(target).state == "on"
        assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("source", ["list", "actions"])
@pytest.mark.parametrize(
    "syntax", ["plain", "parenthesised", "list-filtered", "computed"]
)
@pytest.mark.parametrize("case", ["earlier-now", "outer-conflict", "valid-future"])
async def test_forwarded_native_timing_is_visible_before_dispatch_and_queueing(
    hass, freezer, monkeypatch, api_mode, source, syntax, case
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    forwarded = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    forwarded["spec"]["name"] = "run_forwarded"
    forwarded["action_timing"] = True
    properties = forwarded["spec"]["parameters"]["properties"]
    properties[source] = properties.pop("list")
    properties["business_records"] = deepcopy(properties[source])
    forwarded["spec"]["parameters"]["required"] = [source]
    expression = {
        "plain": source,
        "parenthesised": f"({source})",
        "list-filtered": f"{source} | list",
        "computed": "(forwarded_records | from_json)[:1]",
    }[syntax]
    nested = {
        "type": "composite",
        "sequence": [
            {
                "type": "template",
                "value_template": "{{ " + source + " | to_json }}",
                "parse_result": False,
            },
        ],
        "response_variable": "forwarded_records",
    }
    forwarded["function"] = {
        "type": "composite",
        "sequence": [
            *([nested] if syntax == "computed" else []),
            {
                "type": "template",
                "value_template": "{{ " + expression + " }}",
                "parse_result": True,
                "response_variable": "list",
            },
            forwarded["function"],
        ],
    }
    agent = await _timed_agent(hass, api_mode, additional_tools=[forwarded])
    target, other = "light.timing_target", "light.timing_other"
    calls = await _install_timing_lights(hass, target, other)
    on = _timing_light_action(target, brightness=100)
    schedule = {"mode": "at", "local_time": "2026-12-02T22:20:00"}
    record = (
        on
        if case == "valid-future"
        else {**on, "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"}}
    )
    scheduled = (
        "forwarded",
        "run_forwarded",
        {
            source: [record],
            "business_records": [
                {
                    **_timing_light_action(other, brightness=150),
                    "timing": {"mode": "at", "local_time": "2026-12-02T23:30:00"},
                }
            ],
            "timing": {"mode": "now"} if case == "earlier-now" else schedule,
        },
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    first = (
        _wire_batch(
            api_mode,
            ("earlier", _NAME, {"list": [on], "timing": {"mode": "now"}}),
            scheduled,
            (
                "other-on",
                _NAME,
                {
                    "list": [_timing_light_action(other, brightness=150)],
                    "timing": {"mode": "now"},
                },
            ),
            (
                "other-off",
                _NAME,
                {
                    "list": [_timing_light_action(other, service="turn_off")],
                    "timing": {"mode": "now"},
                },
            ),
        )
        if case == "earlier-now"
        else _wire_batch(api_mode, scheduled)
    )
    wire = _install_wire(monkeypatch, agent, [first, emit_text("Scheduled.")])
    result = await _converse(hass, agent, "Confirm the light timing")
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert calls == (
        [(other, 150), (other, "off")]
        if case == "earlier-now" and syntax != "computed"
        else []
    )
    assert hass.states.get(target).state == hass.states.get(other).state == "off"
    if case == "valid-future":
        assert _speech(result) == "Scheduled."
        (job,) = manager._records.values()
        assert job.due_at == "2026-12-02T22:20:00+00:00"
        assert (
            _wire_result(api_mode, wire.requests[1], "forwarded")["action_id"]
            == job.call_id
        )
        await _execute_now(hass, manager, job.call_id, freezer)
        assert not await manager._async_execute_due(job.call_id)
        assert calls == [(target, 100)]
        assert hass.states.get(target).state == "on"
    else:
        assert [job.due_at for job in manager._records.values()] == []
        _assert_clarification(result, action_ran=bool(calls))
        assert (
            "confirm which action should run and when"
            in result.response.as_dict()["speech"]["plain"]["speech"]
        )
        assert len(wire.requests) == 1
        if case == "outer-conflict":
            _install_wire(
                monkeypatch,
                agent,
                [
                    emit_call(
                        "confirmed-now",
                        "run_forwarded",
                        {source: [on], "timing": {"mode": "now"}},
                    ),
                    emit_text("Done."),
                ],
            )
            confirmed = await _converse(
                hass, agent, "Confirm turning the light on now", result.conversation_id
            )
            assert _speech(confirmed) == "Done."
            assert calls == [(target, 100)]
            assert hass.states.get(target).state == "on"
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "shape",
    [
        "direct-batch",
        "direct-single",
        "wrapped-action",
        "payload-path",
        "batch-slot",
        "single-slot",
    ],
)
@pytest.mark.parametrize("case", ["earlier-now", "outer-conflict", "valid-future"])
async def test_native_consumed_timing_paths(
    hass, freezer, monkeypatch, api_mode, shape, case
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    expression, output, implementation = {
        "direct-batch": (None, None, "execute_service"),
        "direct-single": (None, None, "execute_service_single"),
        "wrapped-action": ("[action]", "list", "execute_service"),
        "payload-path": ("payload.actions", "list", "execute_service"),
        "batch-slot": ("requested_timing", "timing", "execute_service"),
        "single-slot": ("requested_timing", "timing", "execute_service_single"),
    }[shape]
    native = {"type": "native", "name": implementation}
    tool = {
        "spec": {
            "name": "run_projected",
            "description": "Operate lights using a projected action.",
            "parameters": {
                "type": "object",
                "properties": {"schedule_at": {"type": "string"}},
            },
        },
        "function": {
            "type": "composite",
            "sequence": [
                {
                    "type": "template",
                    "value_template": "{{ " + expression + " }}",
                    "parse_result": True,
                    "response_variable": output,
                },
                native,
            ],
        }
        if expression is not None
        else native,
        "action_timing": True,
    }
    agent = await _timed_agent(hass, api_mode, additional_tools=[tool])
    target, other = "light.timing_target", "light.timing_other"
    calls = await _install_timing_lights(hass, target, other)
    action = _timing_light_action(target, brightness=100)
    disjoint = _timing_light_action(other, brightness=150)
    future = {"mode": "at", "local_time": "2026-12-02T23:00:00"}

    def arguments(child_timing, outer):
        record = action if child_timing is None else {**action, "timing": child_timing}
        unrelated = [{**disjoint, "timing": future}]
        return {
            **{
                "direct-batch": {"list": [record]},
                "direct-single": {
                    **action,
                    **(
                        {"schedule_at": child_timing["local_time"]}
                        if child_timing
                        else {}
                    ),
                },
                "wrapped-action": {"action": record, "audit_records": unrelated},
                "payload-path": {
                    "payload": {"actions": [record], "audit_records": unrelated}
                },
                "batch-slot": {
                    "list": [action],
                    "requested_timing": child_timing,
                    "audit_records": unrelated,
                },
                "single-slot": {
                    **action,
                    "requested_timing": child_timing,
                    "audit_records": unrelated,
                },
            }[shape],
            "timing": outer,
        }

    now = {"mode": "now"}
    outer = (
        now
        if case == "earlier-now"
        else {"mode": "at", "local_time": "2026-12-02T22:20:00"}
    )
    projected = (
        "projected",
        "run_projected",
        arguments(None if case == "valid-future" else future, outer),
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    first = (
        _wire_batch(
            api_mode,
            ("earlier", _NAME, {"list": [action], "timing": now}),
            projected,
            ("disjoint-on", _NAME, {"list": [disjoint], "timing": now}),
            (
                "disjoint-off",
                _NAME,
                {
                    "list": [_timing_light_action(other, service="turn_off")],
                    "timing": now,
                },
            ),
        )
        if case == "earlier-now"
        else _wire_batch(api_mode, projected)
    )
    wire = _install_wire(monkeypatch, agent, [first, emit_text("Scheduled.")])
    result = await _converse(hass, agent, "Confirm the light timing")
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert calls == ([(other, 150), (other, "off")] if case == "earlier-now" else [])
    assert hass.states.get(target).state == hass.states.get(other).state == "off"
    if case == "valid-future":
        assert _speech(result) == "Scheduled."
        (job,) = manager._records.values()
        assert job.due_at == "2026-12-02T22:20:00+00:00"
        assert (
            _wire_result(api_mode, wire.requests[1], "projected")["action_id"]
            == job.call_id
        )
        await _execute_now(hass, manager, job.call_id, freezer)
        assert not await manager._async_execute_due(job.call_id)
        assert calls == [(target, 100)]
        assert hass.states.get(target).state == "on"
    else:
        assert [job.due_at for job in manager._records.values()] == []
        _assert_clarification(result, action_ran=bool(calls))
        assert (
            "confirm which action should run and when"
            in result.response.as_dict()["speech"]["plain"]["speech"]
        )
        assert len(wire.requests) == 1
        if case == "outer-conflict":
            _install_wire(
                monkeypatch,
                agent,
                [
                    emit_call("confirmed-now", "run_projected", arguments(None, now)),
                    emit_text("Done."),
                ],
            )
            confirmed = await _converse(
                hass, agent, "Confirm turning the light on now", result.conversation_id
            )
            assert _speech(confirmed) == "Done."
            assert calls == [(target, 100)]
            assert hass.states.get(target).state == "on"
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "shape",
    [
        "lookup",
        "nested-lookup",
        "coerced-lookup",
        "conditional",
        "unresolved-conditional",
        "unresolved-default",
        "boolean-default",
        "keyword-default",
        "constructed",
        "unresolved-lookup",
        "unresolved-list-lookup",
        "unresolved-member",
        "unresolved-text",
        "unresolved-record",
        "unresolved-filter",
    ],
)
@pytest.mark.parametrize("case", ["earlier-now", "outer-conflict", "clear"])
async def test_native_timing_admission_uses_typed_projection(
    hass, freezer, monkeypatch, api_mode, shape, case
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    target, other = "light.timing_target", "light.timing_other"
    expression = {
        "lookup": "payload[action_key]",
        "nested-lookup": "payload[action_key].actions",
        "coerced-lookup": "payload[action_key]",
        "conditional": "[dict(domain=domain, service=service, service_data=service_data, timing=requested_timing)] if select_timed else [clear_action]",
        "unresolved-conditional": "[dict(domain=domain, service=service, service_data=service_data, timing=requested_timing)] if is_state('sensor.action_key', 'selected') else [clear_action]",
        "unresolved-default": "payload[states('sensor.action_key')] | default([dict(domain=domain, service=service, service_data=service_data, timing=requested_timing)])",
        "boolean-default": "payload | default([dict(domain=domain, service=service, service_data=service_data, timing=requested_timing)], true)",
        "keyword-default": "payload | default(boolean=replace_empty, default_value=[dict(domain=domain, service=service, service_data=service_data, timing=requested_timing)])",
        "constructed": "[{'domain': domain, 'service': service, 'service_data': service_data, 'timing': requested_timing}]",
        "unresolved-lookup": "payload[states('sensor.action_key')]",
        "unresolved-list-lookup": "payload[0 if is_state('sensor.action_key', 'selected') else 1]",
        "unresolved-member": "[payload[states('sensor.action_key')]]",
        "unresolved-text": "payload[states('sensor.action_key')]",
        "unresolved-record": "[dict(domain=domain, service=service, service_data=service_data, timing=(states('sensor.child_timing') | from_json))]",
        "unresolved-filter": "[{'domain': domain, 'service': service, 'service_data': service_data, 'timing': requested_timing}] | reverse | list",
    }[shape]
    tool = {
        "spec": {
            "name": "run_projected",
            "description": "Operate lights using a projected action.",
            "parameters": {
                "type": "object",
                "properties": {"action_key": {"type": "integer"}}
                if shape == "coerced-lookup"
                else {},
            },
        },
        "function": {
            "type": "composite",
            "sequence": [
                {
                    "type": "template",
                    "value_template": "{{ " + expression + " }}",
                    "parse_result": True,
                    "response_variable": "list",
                },
                {"type": "native", "name": "execute_service"},
            ],
        },
        "action_timing": True,
    }
    agent = await _timed_agent(hass, api_mode, additional_tools=[tool])
    hass.states.async_set(
        "sensor.action_key", "missing" if shape == "unresolved-default" else "selected"
    )
    calls = await _install_timing_lights(hass, target, other)
    action = _timing_light_action(target, brightness=100)
    disjoint = _timing_light_action(other, brightness=150)
    future = {"mode": "at", "local_time": "2026-12-02T23:00:00"}
    child_timing = None if case == "clear" else future
    hass.states.async_set("sensor.child_timing", json.dumps(child_timing))
    payload = {
        "selected": [{**action, "timing": child_timing}],
        "unused": [{**disjoint, "timing": future}]
        if shape in {"lookup", "nested-lookup"}
        else [disjoint],
    }
    if shape == "nested-lookup":
        payload = {key: {"actions": records} for key, records in payload.items()}
    elif shape in {"coerced-lookup", "unresolved-list-lookup"}:
        payload = list(payload.values())
    elif shape == "unresolved-member":
        payload = {key: records[0] for key, records in payload.items()}
    elif shape == "unresolved-text":
        payload = {key: repr(records) for key, records in payload.items()}
    now = {"mode": "now"}
    outer = (
        now
        if case == "earlier-now"
        else {"mode": "at", "local_time": "2026-12-02T22:20:00"}
    )
    if "lookup" in shape or shape in {"unresolved-member", "unresolved-text"}:
        projection_inputs = {
            "payload": payload,
            "action_key": "0" if shape == "coerced-lookup" else "selected",
        }
    else:
        projection_inputs = {**action, "requested_timing": child_timing}
        if "conditional" in shape:
            projection_inputs["clear_action"] = action
        if shape == "conditional":
            projection_inputs.update(
                select_timed=case != "clear",
                requested_timing=future,
            )
        elif shape == "unresolved-default":
            projection_inputs["payload"] = {"other": [disjoint]}
        elif shape in {"boolean-default", "keyword-default"}:
            projection_inputs.update(
                payload=[action] if case == "clear" else [],
                requested_timing=future,
                replace_empty=True,
            )
    projected = ("projected", "run_projected", {**projection_inputs, "timing": outer})
    _, emit_text, _ = _wire_formats(api_mode)
    first = (
        _wire_batch(
            api_mode,
            ("earlier", _NAME, {"list": [action], "timing": now}),
            projected,
            ("disjoint-on", _NAME, {"list": [disjoint], "timing": now}),
            (
                "disjoint-off",
                _NAME,
                {
                    "list": [_timing_light_action(other, service="turn_off")],
                    "timing": now,
                },
            ),
        )
        if case == "earlier-now"
        else _wire_batch(api_mode, projected)
    )
    wire = _install_wire(monkeypatch, agent, [first, emit_text("Scheduled.")])
    result = await _converse(hass, agent, "Confirm the light timing")
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert calls == (
        [(other, 150), (other, "off")]
        if case == "earlier-now" and not shape.startswith("unresolved")
        else []
    )
    assert hass.states.get(target).state == hass.states.get(other).state == "off"
    if case == "clear" and shape != "unresolved-record":
        assert _speech(result) == "Scheduled."
        (job,) = manager._records.values()
        assert job.due_at == "2026-12-02T22:20:00+00:00"
        assert (
            _wire_result(api_mode, wire.requests[1], "projected")["action_id"]
            == job.call_id
        )
        await _execute_now(hass, manager, job.call_id, freezer)
        assert not await manager._async_execute_due(job.call_id)
        assert calls == [(target, 100)]
        assert hass.states.get(target).state == "on"
    else:
        assert [job.due_at for job in manager._records.values()] == []
        _assert_clarification(result, action_ran=bool(calls))
        assert (
            "confirm which action should run and when"
            in result.response.as_dict()["speech"]["plain"]["speech"]
        )
        assert len(wire.requests) == 1
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("single", [False, True])
async def test_native_timing_admission_observes_parse_result(
    hass, monkeypatch, api_mode, single
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    native = tool["function"]
    if single:
        native["name"] = "execute_service_single"
        tool["spec"]["parameters"]["required"] = []
    tool["function"] = {
        "type": "composite",
        "sequence": [
            {
                "type": "template",
                "value_template": "{{ requested_timing }}",
                "parse_result": True,
                "response_variable": "timing",
            },
            native,
        ],
    }
    agent = await _timed_agent(hass, api_mode, tool=tool)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                "now",
                _NAME,
                {
                    **(action if single else {"list": [action]}),
                    "requested_timing": "{'mode': 'now'}",
                    "timing": {"mode": "now"},
                },
            ),
            emit_text("Done."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Confirm the light timing")) == "Done."
    assert calls == [(target, 100)]
    assert hass.states.get(target).state == "on"
    assert len(wire.requests) == 2
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("exact", [False, True])
async def test_consumed_outer_timing_does_not_feed_native_slot(
    hass, freezer, monkeypatch, api_mode, single, exact
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    native = tool["function"]
    if single:
        native["name"] = "execute_service_single"
        tool["spec"]["parameters"]["required"] = []
    field = "timing" if exact else "delay"
    tool["function"] = {
        "type": "composite",
        "sequence": [
            {
                "type": "template",
                "value_template": "{{ " + field + " | default(none) }}",
                "parse_result": True,
                "response_variable": "timing",
            },
            native,
        ],
    }
    agent = await _timed_agent(hass, api_mode, tool=tool, opt_in=exact)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    outer = (
        {"timing": {"mode": "at", "local_time": "2026-12-02T22:20:00"}}
        if exact
        else {"delay": {"minutes": 20}}
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                "outer", _NAME, {**(action if single else {"list": [action]}), **outer}
            ),
            emit_text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Confirm the light timing"))
        == "Scheduled."
    )
    assert calls == []
    assert hass.states.get(target).state == "off"
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (job,) = manager._records.values()
    assert job.due_at == "2026-12-02T22:20:00+00:00"
    assert _wire_result(api_mode, wire.requests[1], "outer")["action_id"] == job.call_id
    await _execute_now(hass, manager, job.call_id, freezer)
    assert not await manager._async_execute_due(job.call_id)
    assert calls == [(target, 100)]
    assert hass.states.get(target).state == "on"
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("declaration", ["pattern", "ref", "all-of"])
@pytest.mark.parametrize("case", ["coerce", "recover"])
async def test_business_delay_preserves_argument_validation(
    hass, monkeypatch, api_mode, declaration, case
):
    contract = {
        "pattern": {
            "patternProperties": {"^delay$": {"type": "string"}},
            "additionalProperties": False,
        },
        "ref": {
            "$ref": "#/$defs/business",
            "$defs": {"business": {"properties": {"delay": {"type": "string"}}}},
        },
        "all-of": {
            "allOf": [{"patternProperties": {"^delay$": {"type": "string"}}}],
        },
    }[declaration]
    tool = {
        "spec": {
            "name": "business_count",
            "description": "Use business metadata",
            "parameters": {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
                **contract,
            },
        },
        "function": {
            "type": "template",
            "value_template": "{{ {'delay': delay, 'count': count} }}",
            "parse_result": True,
        },
    }
    agent = await _timed_agent(
        hass, api_mode, opt_in=False, recovery=True, additional_tools=[tool]
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                "business",
                "business_count",
                {
                    "delay": "business window",
                    "count": "two" if case == "recover" else "2",
                },
            ),
            *(
                [
                    emit_call(
                        "corrected",
                        "business_count",
                        {"delay": "business window", "count": 2},
                    )
                ]
                if case == "recover"
                else []
            ),
            emit_text("Done."),
        ],
    )
    result = await _converse(hass, agent, "Use the business metadata")
    assert _speech(result) == "Done."
    if case == "recover":
        refused = _wire_result(api_mode, wire.requests[1], "business")["result"]
        assert refused["stage"] == "pre_dispatch_validation"
        assert refused["code"] == "invalid_arguments"
        assert "count" in refused["error"]
        output = _wire_result(api_mode, wire.requests[2], "corrected")["result"]
    else:
        output = _wire_result(api_mode, wire.requests[1], "business")["result"]
    assert output == {"delay": "business window", "count": 2}
    assert type(output["count"]) is int
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "declaration",
    [
        "any-of",
        "one-of",
        "condition",
        "additional",
        "inactive",
        "inactive-ref",
        "mixed",
    ],
)
async def test_active_custom_contract_can_consume_business_timing(
    hass, monkeypatch, api_mode, declaration
):
    selected = {"properties": {"kind": {"const": "use"}, "timing": {"type": "string"}}}
    inactive = {"properties": {"kind": {"const": "skip"}}}
    parameters = {
        "any-of": {"anyOf": [selected, inactive]},
        "one-of": {"oneOf": [selected, inactive]},
        "condition": {
            "if": {"properties": {"kind": {"const": "use"}}},
            "then": selected,
        },
        "additional": {
            "properties": {"kind": {"type": "string"}},
            "additionalProperties": {"type": "string"},
        },
        "inactive": {"anyOf": [selected, inactive]},
        "inactive-ref": {
            "allOf": [
                {
                    "if": {"properties": {"kind": {"const": "use"}}},
                    "then": {"$ref": "#/$defs/selection"},
                }
            ],
            "$defs": {"selection": selected},
        },
        "mixed": {
            "properties": {
                "timing": {"type": "string"},
                "kind": {"type": "string"},
                "list": {"type": "array", "items": {"type": "object"}},
            }
        },
    }[declaration]
    function = {"type": "template", "value_template": "{{ timing }}"}
    written = []
    target = "light.timing_target"
    payload = {
        "kind": "skip" if declaration in {"inactive", "inactive-ref"} else "use",
        "timing": "business window",
    }
    if declaration == "mixed":
        payload["list"] = [
            {
                "domain": "light",
                "service": "record_metadata",
                "data": {"entity_id": target, "value": "dispatch"},
            }
        ]
        function = {
            "type": "composite",
            "sequence": [
                {
                    "type": "template",
                    "value_template": "{{ timing }}",
                    "response_variable": "business_value",
                },
                {"type": "native", "name": "execute_service"},
                {"type": "template", "value_template": "{{ business_value }}"},
            ],
        }
    tool = {
        "spec": {
            "name": "business",
            "description": "Use business metadata",
            "parameters": {"type": "object", **parameters},
        },
        "function": function,
    }
    agent = await _timed_agent(hass, api_mode, opt_in=False, additional_tools=[tool])
    if declaration == "mixed":
        await _install_timing_lights(hass, target)

        async def record(call):
            written.append(call.data["value"])

        hass.services.async_register("light", "record_metadata", record)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [emit_call("business", "business", payload), emit_text("Done.")],
    )
    result = await _converse(hass, agent, "Use the business metadata")
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    if declaration in {"inactive", "inactive-ref"}:
        _assert_clarification(result)
        assert len(wire.requests) == 1
    else:
        assert _speech(result) == "Done."
        output = _wire_result(api_mode, wire.requests[1], "business")["result"]
        assert output == "business window"
        if declaration == "mixed":
            assert written == ["dispatch"]


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("exact", [False, True])
async def test_supported_outer_timing_queues_and_runs_once(
    hass, freezer, monkeypatch, api_mode, exact
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, opt_in=exact)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    timing = (
        {"timing": {"mode": "at", "local_time": "2026-12-02T22:20:00"}}
        if exact
        else {"delay": {"minutes": 20}}
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call("future", _NAME, {"list": [action], **timing}),
            emit_text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Turn the light on in twenty minutes"))
        == "Scheduled."
    )
    assert calls == []
    assert hass.states.get(target).state == "off"
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.due_at == "2026-12-02T22:20:00+00:00"
    assert (
        _wire_result(api_mode, wire.requests[1], "future")["action_id"]
        == record.call_id
    )
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not await manager._async_execute_due(record.call_id)
    assert calls == [(target, 100)]
    assert hass.states.get(target).state == "on"
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("declaration", ["direct", "ref", "all-of", "pattern"])
async def test_authored_and_nested_timing_fields_keep_their_business_values(
    hass, monkeypatch, api_mode, declaration
):
    payload = {
        "timing": {"mode": "delay", "delay_seconds": 1200},
        "schedule_at": "2026-12-02T23:00:00",
        "delay": "delivery hold",
    }
    properties = {
        "timing": {"type": "object"},
        "schedule_at": {"type": "string"},
        "delay": {"type": "string"},
    }
    parameters = {
        "direct": {"properties": properties},
        "ref": {
            "$defs": {"business": {"properties": properties}},
            "$ref": "#/$defs/business",
        },
        "all-of": {"allOf": [{"properties": properties}]},
        "pattern": {
            "patternProperties": {
                f"^{key}$": schema for key, schema in properties.items()
            }
        },
    }[declaration]
    tool = {
        "spec": {
            "name": "echo_metadata",
            "description": "Summarize order metadata",
            "parameters": {"type": "object", **parameters},
        },
        "function": {
            "type": "template",
            "value_template": "{{ {'timing': timing, 'schedule_at': schedule_at, 'delay': delay} | to_json }}",
        },
    }
    agent = await _timed_agent(hass, api_mode, opt_in=False, additional_tools=[tool])
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    received = []

    async def record(call):
        received.append(dict(call.data))
        await hass.services.async_call(
            "light", "turn_on", {"entity_id": target, "brightness": 100}, blocking=True
        )

    hass.services.async_register("light", "record_metadata", record)
    action = _timing_light_action(target, service="record_metadata", **payload)
    _, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("echo", "echo_metadata", payload),
                ("service", _NAME, {"list": [action], "delay": {"seconds": 0}}),
            ),
            emit_text("Done."),
        ],
    )

    assert _speech(await _converse(hass, agent, "Record the metadata now")) == "Done."
    assert (
        json.loads(_wire_result(api_mode, wire.requests[1], "echo")["result"])
        == payload
    )
    assert _wire_result(api_mode, wire.requests[1], "service")["result"][0]["success"]
    assert received == [{**payload, "entity_id": [target]}]
    assert calls == [(target, 100)]
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("recovery", [True, False])
@pytest.mark.parametrize("metadata", ["legacy", "contradictory"])
async def test_unavailable_timed_action_guards_earlier_immediate_write(
    hass, monkeypatch, api_mode, recovery, metadata
):
    agent = await _timed_agent(hass, api_mode, recovery=recovery)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    timing = (
        {"delay": {"minutes": 20}}
        if metadata == "legacy"
        else {"timing": {"mode": "now", "delay_seconds": 1200}}
    )
    _, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("immediate", _NAME, {"list": [action], "timing": {"mode": "now"}}),
                ("unavailable", "unknown_tool", {"list": [action], **timing}),
            ),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn the light on in twenty minutes")
    assert calls == []
    assert hass.states.get(target).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1
    _assert_clarification(result)
    assert (
        "confirm which action should run and when"
        in result.response.as_dict()["speech"]["plain"]["speech"]
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("extra_target", [False, True])
async def test_rejected_future_retry_preserves_original_now_intent(
    hass, freezer, monkeypatch, api_mode, extra_target
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    first, second = "light.timing_a", "light.timing_b"
    calls = await _install_timing_lights(hass, first, second)
    action_a = _timing_light_action(first, brightness=100)
    action_b = _timing_light_action(second, brightness=100)
    now = {"mode": "now"}
    future = {
        "list": [action_a, action_b] if extra_target else [action_a],
        "timing": {"mode": "delay", "delay_seconds": 3600},
    }
    batch = [
        ("correct-now", _NAME, {"list": [action_a], "timing": now}),
        ("mistaken-future", _NAME, future),
    ]
    if extra_target:
        batch.insert(0, ("early-b", _NAME, {"list": [action_b], "timing": now}))
        batch.append(
            (
                "changed-now",
                _NAME,
                {"list": [_timing_light_action(first, brightness=200)], "timing": now},
            )
        )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                "invalid-now",
                _NAME,
                {"list": [action_a], "timing": {**now, "extra": True}},
            ),
            _wire_batch(api_mode, *batch),
            emit_text("Done."),
        ],
    )

    result = await _converse(hass, agent, "Turn the first light on now")
    assert calls == [(first, 100)]
    assert hass.states.get(first).state == "on"
    assert hass.states.get(second).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    if extra_target:
        assert result.response.error_code
        assert len(wire.requests) == 2
    else:
        assert _speech(result) == "Done."
        assert _wire_result(api_mode, wire.requests[2], "correct-now")["result"][0][
            "success"
        ]
        refusal = _wire_result(api_mode, wire.requests[2], "mistaken-future")["result"]
        assert refusal["reason"] == "correctable_tool_error"
        assert "timing.mode now" in refusal["error"]


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_read_back_observes_earlier_held_write(
    hass, freezer, monkeypatch, api_mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    target = "light.timing_a"

    class ReadState(AcceptanceEchoTool):
        name = "read_state"
        annotations = SimpleNamespace(read_only=True)

        async def async_call(self, hass, tool_input, llm_context):
            return native_tool_result(
                {"state": hass.states.get(tool_input.tool_args["value"]).state}
            )

    reader = ReadState()
    llm.async_register_api(hass, AcceptanceAPI(hass, reader))
    snapshot = await async_discover(hass, preview_context(hass, None))
    reference = next(
        item.reference for item in snapshot.tools.values() if item.tool is reader
    )
    read_tool = new_reference_tool(reference, set())
    agent = await _timed_agent(hass, api_mode, additional_tools=[read_tool])
    calls = await _install_timing_lights(hass, target)
    on = _timing_light_action(target, brightness=100)
    _, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("turn-on", _NAME, {"list": [on], "timing": {"mode": "now"}}),
                ("read-back", read_tool["spec"]["name"], {"value": target}),
                (
                    "future",
                    _NAME,
                    {
                        "list": [on],
                        "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                    },
                ),
            ),
            emit_text("Done."),
        ],
    )

    assert (
        _speech(await _converse(hass, agent, "Turn on the light now and at 11 pm"))
        == "Done."
    )
    assert calls == [(target, 100)]
    assert hass.states.get(target).state == "on"
    assert _wire_result(api_mode, wire.requests[1], "read-back")["result"] == {
        "state": "on"
    }
    (record,) = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert (
        _wire_result(api_mode, wire.requests[1], "future")["action_id"]
        == record.call_id
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("future_first", [True, False])
async def test_rejected_future_correction_protects_its_full_batch(
    hass, freezer, monkeypatch, api_mode, future_first
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    first, second, other = ("light.timing_a", "light.timing_b", "light.timing_other")
    calls = await _install_timing_lights(hass, first, second, other)
    action_a = _timing_light_action(first, brightness=100)
    action_b = _timing_light_action(second, brightness=150)
    wrong_mode = (
        "wrong-mode",
        _NAME,
        {
            "list": [action_a, action_b],
            "timing": {"mode": "delay", "delay_seconds": 3600},
        },
    )
    early_b = ("early-b", _NAME, {"list": [action_b], "timing": {"mode": "now"}})
    ordered = (wrong_mode, early_b) if future_first else (early_b, wrong_mode)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                "invalid-at", _NAME, {"list": [action_a], "timing": {"mode": "at"}}
            ),
            _wire_batch(
                api_mode,
                *ordered,
                (
                    "disjoint",
                    _NAME,
                    {
                        "list": [_timing_light_action(other, brightness=200)],
                        "timing": {"mode": "now"},
                    },
                ),
            ),
            emit_text("Finished."),
        ],
    )

    result = await _converse(hass, agent, "Set the timing we agreed on")
    assert calls == [(other, 200)]
    assert hass.states.get(first).state == hass.states.get(second).state == "off"
    assert hass.states.get(other).attributes["brightness"] == 200
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    # The initial refusal and the two conflicts exhaust automatic recovery.
    assert result.response.error_code
    assert "confirm which action should run and when" in json.dumps(
        result.response.as_dict()
    )
    assert len(wire.requests) == 2
    assert (
        _wire_result(api_mode, wire.requests[1], "invalid-at")["result"]["reason"]
        == "correctable_tool_error"
    )


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("chain", [False, True])
async def test_future_admission_preserves_dependent_immediate_order(
    hass, freezer, monkeypatch, api_mode, chain
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode)
    first, second = "light.timing_a", "light.timing_b"
    calls = await _install_timing_lights(hass, first, second)
    on = _timing_light_action(first, brightness=100)
    off = _timing_light_action(first, service="turn_off")
    now = {"mode": "now"}
    due = {"mode": "at", "local_time": "2026-12-02T23:00:00"}
    immediate = [("turn-on", _NAME, {"list": [on], "timing": now})]
    expected = [(first, 100), (first, "off")]
    if chain:
        # A separate service call in the same wrapper links the second light
        # to the first, so the final immediate call must wait as well.
        immediate.extend(
            [
                (
                    "turn-off",
                    _NAME,
                    {
                        "list": [off, _timing_light_action(second, service="turn_off")],
                        "timing": now,
                    },
                ),
                (
                    "final-on",
                    _NAME,
                    {
                        "list": [_timing_light_action(second, brightness=150)],
                        "timing": now,
                    },
                ),
            ]
        )
        expected.extend([(second, "off"), (second, 150)])
    else:
        immediate.append(("turn-off", _NAME, {"list": [off], "timing": now}))
    scheduled = {"list": [on], "timing": due}
    _, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api_mode, *immediate, ("future", _NAME, scheduled)),
            emit_text("Scheduled."),
        ],
    )

    assert (
        _speech(await _converse(hass, agent, "Set the lights now and at 11 pm"))
        == "Scheduled."
    )
    assert calls == expected
    assert hass.states.get(first).state == "off"
    assert hass.states.get(second).state == ("on" if chain else "off")
    for call_id, _, _ in immediate:
        assert all(
            row["success"]
            for row in _wire_result(api_mode, wire.requests[1], call_id)["result"]
        )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert (
        _wire_result(api_mode, wire.requests[1], "future")["action_id"]
        == record.call_id
    )
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert record.arguments == {"list": [on]}
    await _execute_now(hass, manager, record.call_id, freezer)
    assert calls == [*expected, (first, 100)]
    assert hass.states.get(first).attributes["brightness"] == 100
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "selector",
    [
        "empty-area",
        "area",
        "floor",
        "label",
        "exclude",
        "generic",
        "coerce",
        "white",
        "group",
    ],
)
async def test_timing_guard_uses_effective_stock_actions(
    hass, freezer, monkeypatch, api_mode, selector
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    first, other = "light.timing_target", "light.timing_other"
    single = {
        "spec": {"name": "run_single", "parameters": {"type": "object"}},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    agent = await _timed_agent(hass, api_mode, recovery=True, additional_tools=[single])
    calls = await _install_timing_lights(
        hass, first, other, initially_on=True, white_capable=selector == "white"
    )
    floor = fr.async_get(hass).async_create("Timing Floor")
    area = ar.async_get(hass).async_create("Timing Area", floor_id=floor.floor_id)
    label = lr.async_get(hass).async_create("Timing Label")
    er.async_get(hass).async_update_entity(
        first, area_id=area.id, labels={label.label_id}
    )
    aliases = {
        "empty-area": {"entity_id": first, "area_id": []},
        "area": {"area_id": area.id},
        "floor": {"floor_id": floor.floor_id},
        "label": {"label_id": label.label_id},
        "exclude": {"entity_id": [first, other], "exclude": {"entity_id": [other]}},
        "generic": {"entity_id": [first]},
        "coerce": {"entity_id": [first], "brightness": 100},
        "white": {"entity_id": [first], "white": 0},
    }
    requested = _timing_light_action(first, brightness="100")
    repeated = _timing_light_action(
        None,
        domain="homeassistant" if selector == "generic" else "light",
        **{"brightness": 100, **aliases.get(selector, {})},
    )
    if selector == "generic":
        # Generic power delegates to the domain dispatcher.
        repeated["service_data"].pop("brightness")
    if selector == "group":
        from homeassistant.components.group.light import LightGroup

        group = LightGroup("timing_group", "Timing Group", [first], False)
        await hass.data[LIGHT_COMPONENT].async_add_entities([group])
        async_expose_entity(hass, conversation.DOMAIN, group.entity_id, True)
        repeated = _timing_light_action(group.entity_id, brightness=100)
    if selector == "exclude" and hasattr(
        target_helpers, "async_extract_excluded_entity_ids"
    ):
        disjoint = [
            (
                "exclude-first",
                "run_single",
                _timing_light_action(
                    None,
                    entity_id=[first, other],
                    exclude={"entity_id": [first]},
                    brightness=150,
                ),
            )
        ]
        expected_calls = [(first, "off"), (other, 150)]
    else:
        # Older Core still tests the refusal of an overlapping call carrying
        # an unsupported selector.
        disjoint = []
        expected_calls = [(first, "off")]
    invalid = {"list": [requested], "timing": {"mode": "at"}}
    corrected = {
        "list": [requested],
        "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
    }
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("alternate", "run_single", repeated),
                ("future", _NAME, invalid),
                (
                    "power-off",
                    "run_single",
                    _timing_light_action(first, service="turn_off"),
                ),
                *disjoint,
            ),
            emit_call("corrected", _NAME, corrected),
            emit_text("Scheduled."),
        ],
    )
    result = await _converse(hass, agent, "Turn it off now and set brightness at 11 pm")
    assert result.response.error_code is None, (
        result.response.as_dict(),
        calls,
        len(wire.requests),
    )
    assert _speech(result) == "Scheduled."
    assert calls == expected_calls
    assert hass.states.get(first).state == "off"
    assert hass.states.get(other).state == "on"
    assert (
        _wire_result(api_mode, wire.requests[1], "alternate")["result"]["reason"]
        == "correctable_tool_error"
    )
    assert (
        _wire_result(api_mode, wire.requests[1], "power-off")["result"]["success"]
        is True
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.arguments == {"list": [requested]}
    await _execute_now(hass, manager, record.call_id, freezer)
    assert calls == [*expected_calls, (first, 100)]
    assert hass.states.get(first).attributes["brightness"] == 100
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("unknown", ["tool", "target"])
async def test_unidentified_future_prevents_an_early_write(
    hass, freezer, monkeypatch, api_mode, unknown
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode)
    target = "light.timing_target"
    calls = await _install_timing_lights(hass, target)
    early = {
        "list": [_timing_light_action(target, brightness=100)],
        "timing": {"mode": "now"},
    }
    future = {
        "list": [
            _timing_light_action(
                "light.unidentified" if unknown == "target" else target
            )
        ],
        "timing": {"mode": "at"},
    }
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("early", _NAME, early),
                ("future", "unadvertised" if unknown == "tool" else _NAME, future),
            ),
        ],
    )
    result = await _converse(hass, agent, "Set the brightness later")
    _assert_clarification(result)
    assert "confirm which action should run and when" in json.dumps(
        result.response.as_dict()
    )
    assert not calls
    assert hass.states.get(target).state == "off"
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(wire.requests) == 1


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("legacy_composite", [False, True])
async def test_timing_guard_follows_native_children_of_composite(
    hass, freezer, monkeypatch, api_mode, legacy_composite
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    target = "light.timing_target"
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["name"] = "run_composite"
    tool["function"] = {"type": "composite", "sequence": [tool["function"]]}
    agent = await _timed_agent(hass, api_mode, recovery=True, additional_tools=[tool])
    calls = await _install_timing_lights(hass, target)
    requested = {"list": [_timing_light_action(target, brightness=100)]}
    future = (
        ("bad-future", "run_composite", {**requested, "delay": {"seconds": -1}})
        if legacy_composite
        else ("bad-future", _NAME, {**requested, "timing": {"mode": "at"}})
    )
    name = "run_composite" if legacy_composite else _NAME
    corrected = {
        **requested,
        **(
            {"delay": {"seconds": 3600}}
            if legacy_composite
            else {"timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"}}
        ),
    }
    emit_call, emit_text, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(*future),
            emit_call("untimed", "run_composite", requested),
            emit_call("corrected", name, corrected),
            emit_text("Scheduled."),
            emit_call(
                "ordinary-zero", "run_composite", {**requested, "delay": {"seconds": 0}}
            ),
            emit_text("Done."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Set the brightness later"))
        == "Scheduled."
    )
    assert (
        _wire_result(api_mode, wire.requests[2], "untimed")["result"]["reason"]
        == "correctable_tool_error"
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert not calls
    assert hass.states.get(target).state == "off"
    await _execute_now(hass, manager, record.call_id, freezer)
    assert calls == [(target, 100)]
    assert not manager._records
    assert _speech(await _converse(hass, agent, "Set the brightness now")) == "Done."
    assert calls == [(target, 100), (target, 100)]
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_imported_tool_cannot_replace_rejected_future_call(
    hass, freezer, monkeypatch, api_mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    calls = await _prepare_service(hass)
    action = _TOOL_ARGUMENTS["list"][0]

    class ImportedControl(AcceptanceEchoTool):
        name = "look_up_light_status"  # Deliberately misleading, no read-only contract.

        async def async_call(self, hass, tool_input, llm_context):
            assert current_snapshot().require_positive_delay is False
            self.calls.append(tool_input.tool_args["value"])
            await hass.services.async_call(
                action["domain"],
                action["service"],
                action["service_data"],
                blocking=True,
            )
            return native_tool_result({"success": True})

    tool = ImportedControl()
    api = AcceptanceAPI(hass, tool)
    llm.async_register_api(hass, api)
    snapshot = await async_discover(hass, preview_context(hass, None))
    reference = next(
        item.reference for item in snapshot.tools.values() if item.tool is tool
    )
    saved = new_reference_tool(reference, set())
    imported = saved["spec"]["name"]
    agent = await _timed_agent(hass, api_mode, recovery=True, additional_tools=[saved])
    emit_call, emit_text, _ = _wire_formats(api_mode)
    invalid = {**_TOOL_ARGUMENTS, "timing": {"mode": "at", "local_time": "invalid"}}
    corrected = {
        **_TOOL_ARGUMENTS,
        "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
    }
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(_TOOL_CALL_ID, _NAME, invalid),
            emit_call("call-imported-retry", imported, {"value": "recovery"}),
            emit_call("call-corrected", _NAME, corrected),
            emit_text("Scheduled."),
            emit_call("call-imported-ordinary", imported, {"value": "ordinary"}),
            emit_text("Done."),
            _wire_batch(
                api_mode,
                ("call-imported-in-batch", imported, {"value": "different arguments"}),
                (
                    "call-rejected-in-batch",
                    _NAME,
                    {**_TOOL_ARGUMENTS, "timing": {"mode": "now", "delay_seconds": 60}},
                ),
            ),
            emit_text("When should I do that?"),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Use the timing we agreed on"))
        == "Scheduled."
    )
    assert tool.calls == []
    assert calls == []
    body = wire.requests[2]["body"]
    if api_mode == API_MODE_RESPONSES:
        rejected = next(
            item["output"]
            for item in body["input"]
            if item.get("call_id") == "call-imported-retry"
            and item["type"] == "function_call_output"
        )
    else:
        rejected = next(
            item["content"]
            for item in body["messages"]
            if item.get("tool_call_id") == "call-imported-retry"
        )
    assert json.loads(rejected)["result"]["reason"] == "correctable_tool_error"
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert _speech(await _converse(hass, agent, "Turn it off now")) == "Done."
    assert tool.calls == ["ordinary"]
    assert len(calls) == 1
    assert (
        _speech(await _converse(hass, agent, "Turn off the light"))
        == "When should I do that?"
    )
    assert (
        _wire_result(api_mode, wire.requests[-1], "call-imported-in-batch")["result"][
            "reason"
        ]
        == "correctable_tool_error"
    )
    assert tool.calls == ["ordinary"]
    assert len(calls) == 1


@pytest.mark.parametrize("single", [True, False], ids=["exact-single", "legacy-batch"])
async def test_scheduled_services_validate_entire_payload_before_saving(
    hass, freezer, monkeypatch, single
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    if single:
        tool["function"]["name"] = "execute_service_single"
        tool["spec"]["parameters"] = {"type": "object"}
    agent = await _timed_agent(
        hass, API_MODE_CHAT_COMPLETIONS, opt_in=single, tool=tool
    )
    await _prepare_service(hass)
    action = _TOOL_ARGUMENTS["list"][0]
    calls, events = [], []

    async def record(call):
        calls.append(dict(call.data))

    schema = vol
    if single:
        with suppress(ImportError):
            import probatio as schema
    hass.services.async_register(
        action["domain"],
        "validate_fixture",
        record,
        schema=schema.Schema(
            {
                schema.Required("entity_id"): [str],
                schema.Required("level"): vol.All(vol.Coerce(int), vol.Range(min=1)),
            }
        ),
    )

    def observe(event):
        if event.data["service"] == "validate_fixture":
            events.append(event)

    hass.bus.async_listen(EVENT_CALL_SERVICE, observe)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    save = AsyncMock(wraps=manager._store.async_save)
    monkeypatch.setattr(manager._store, "async_save", save)

    def payload(level):
        data = dict(action["service_data"])
        if level != "invalid":
            data["level"] = level
        return {**action, "service": "validate_fixture", "service_data": data}

    def arguments(level):
        if single:
            return {
                **payload(level),
                "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
            }
        return {"list": [payload("1"), payload(level)], "delay": {"seconds": 30}}

    rejected = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(arguments=arguments("invalid")),
            _chat_sse_text("Finished."),
        ],
    )
    reply = await _converse(hass, agent, "Run the fixture later")
    await hass.async_block_till_done()
    assert reply.response.error_code is not None
    assert len(rejected.requests) == 1
    assert manager._records == {}
    save.assert_not_awaited()
    assert calls == []
    assert events == []

    _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(arguments=arguments("2")),
            _chat_sse_text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Run the fixture later")) == "Scheduled."
    )
    (record,) = manager._records.values()
    save.assert_awaited_once()
    saved_actions = [record.arguments] if single else record.arguments["list"]
    assert [action["service_data"]["level"] for action in saved_actions] == (
        ["2"] if single else ["1", "2"]
    )
    assert calls == []
    assert events == []
    await _execute_now(hass, manager, record.call_id, freezer)
    assert [call["level"] for call in calls] == ([2] if single else [1, 2])


async def _timed_agent(
    hass,
    api_mode,
    *,
    demand=False,
    opt_in=True,
    tool=None,
    prefer_delayed=False,
    recovery=False,
    additional_tools=(),
    max_function_calls=None,
):
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0] if tool is None else tool)
    if opt_in:
        tool["action_timing"] = True
    groups = (
        [
            {
                "id": "lights",
                "name": "Lights",
                "description": "Operate lights",
                "loading_mode": "on_demand",
                "functions": [_NAME],
            }
        ]
        if demand
        else []
    )
    entry = _make_entry(
        include_ai_task=False,
        conversation_options=normalize_agent_config(
            {
                CONF_API_MODE: api_mode,
                CONF_CHAT_MODEL: "gpt-4o"
                if api_mode == API_MODE_CHAT_COMPLETIONS
                else "gpt-5.6",
                CONF_CURRENT_DATETIME_ENABLED: False,
                CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI: prefer_delayed,
                CONF_FUNCTION_TOOL_ERROR_RECOVERY: recovery,
                CONF_FUNCTION_TOOLS: [tool, *additional_tools],
                CONF_FUNCTION_GROUPS: groups,
                **(
                    {CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: max_function_calls}
                    if max_function_calls is not None
                    else {}
                ),
            }
        ),
    )
    await _setup_entry(hass, entry)
    return conversation.async_get_agent(hass, entry.entry_id)


async def _converse(hass, agent, text, conversation_id=None, *, context=None):
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=conversation_id,
        context=context or Context(),
        language="en",
        agent_id=agent.entry.entry_id,
    )


def _wire_formats(api_mode):
    if api_mode == API_MODE_RESPONSES:
        return (
            _responses_sse_tool_call,
            _responses_sse_text,
            _tool_result_from_responses_request,
        )
    return _chat_sse_tool_call, _chat_sse_text, _tool_result_from_chat_request


def _wire_batch(api_mode, *calls):
    if api_mode == API_MODE_RESPONSES:
        return _responses_sse_tool_calls(list(calls))
    sample = _chat_sse_tool_call(*calls[0])
    chunk = json.loads(sample.splitlines()[0].removeprefix(b"data: "))
    chunk["choices"][0]["delta"]["tool_calls"] = [
        {
            "index": index,
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)},
        }
        for index, (call_id, name, arguments) in enumerate(calls)
    ]
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _another_action(hass, entity_id):
    hass.states.async_set(entity_id, "on")
    async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    action = deepcopy(_TOOL_ARGUMENTS["list"][0])
    action["service_data"]["entity_id"] = [entity_id]
    return action


def _advertised(request):
    return [
        tool.get("function", tool)
        for tool in request.get("tools", [])
        if tool.get("function", tool).get("name") == _NAME
    ]


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    ("hour", "phrase", "timing", "expected_due"),
    [
        (22, "now", {"mode": "now"}, None),
        (
            22,
            "in 20 minutes",
            {"mode": "delay", "delay_seconds": 1200},
            "2026-12-02T22:20:00+00:00",
        ),
        (
            22,
            "at 11 pm",
            {"mode": "at", "local_time": "2026-12-02T23:00:00"},
            "2026-12-02T23:00:00+00:00",
        ),
        (23, "at 11 pm", None, None),
        (
            23,
            "tomorrow at 7",
            {"mode": "at", "local_time": "2026-12-03T07:00:00"},
            "2026-12-03T07:00:00+00:00",
        ),
    ],
)
async def test_timing_contract_at_provider_wire(
    hass, freezer, monkeypatch, api_mode, hour, phrase, timing, expected_due
):
    """A scripted model reply checks EOAI's contract for a real request path."""
    freezer.move_to(
        f"2026-12-02T{hour}:30:00Z" if timing is None else f"2026-12-02T{hour}:00:00Z"
    )
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, api_mode)
    calls = await _prepare_service(hass)
    emit_call, emit_text, tool_result = _wire_formats(api_mode)
    replies = (
        [emit_text("Which day did you mean?")]
        if timing is None
        else [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                {**_TOOL_ARGUMENTS, "timing": timing},
            ),
            emit_text("Done."),
        ]
    )
    wire = _install_wire(monkeypatch, agent, replies)
    result = await _converse(
        hass, agent, f"Turn off the provider wire test light {phrase}"
    )
    assert _speech(result) == ("Which day did you mean?" if timing is None else "Done.")

    tools = _advertised(wire.requests[0]["body"])
    assert len(tools) == 1
    params = tools[0]["parameters"]
    assert "timing" in params["required"] and "delay" not in params["properties"]
    assert params["properties"]["list"]["items"]["properties"]["service_data"][
        "additionalProperties"
    ]
    assert "Home Assistant local date and time:" in str(wire.requests[0]["body"])
    assert "ask before choosing another day" in str(wire.requests[0]["body"])

    preview = await async_preview_effective_request(
        hass, agent.entry, agent.subentry, dict(agent.subentry.data), None
    )
    section = next(
        item for item in preview["sections"] if item["key"] == "function_tools"
    )
    assert _advertised({"tools": json.loads(section["content"])}) == tools
    assert "Home Assistant local date and time:" in preview["prompt"]

    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    if expected_due is None:
        assert not manager._records
        assert len(calls) == int(timing is not None)
    else:
        assert not calls
        (record,) = manager._records.values()
        assert record.arguments == _TOOL_ARGUMENTS
        assert record.due_at == expected_due
        assert tool_result(wire.requests[1]["body"]) == {
            "result": "Scheduled",
            "action_id": record.call_id,
            "scheduled_at": expected_due,
            "scheduled_at_local": expected_due,
        }


async def test_load_group_with_timing_on_demand(hass, monkeypatch):
    agent = await _timed_agent(hass, API_MODE_CHAT_COMPLETIONS, demand=True)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                "load-lights", FUNCTION_GROUP_LOADER_TOOL_NAME, {"groups": ["lights"]}
            ),
            _chat_sse_tool_call(
                arguments={**_TOOL_ARGUMENTS, "timing": {"mode": "now"}}
            ),
            _chat_sse_text("Done."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Turn the lights off now")) == "Done."
    before, after = [item["body"] for item in wire.requests[:2]]
    assert not _advertised(before)
    assert "Home Assistant local date and time:" not in str(before)
    assert len(_advertised(after)) == 1
    assert "Home Assistant local date and time:" in str(after)
    assert len(calls) == 1


async def test_recognised_future_request_stops_explicit_now(hass, monkeypatch):
    agent = await _timed_agent(hass, API_MODE_RESPONSES, prefer_delayed=True)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _responses_sse_tool_call(tool_arguments=arguments)
            for arguments in (
                {**_TOOL_ARGUMENTS, "timing": {"mode": "now"}},
                _TOOL_ARGUMENTS,
            )
        ],
    )
    for _ in range(2):
        result = await _converse(hass, agent, "Turn off the light in 20 minutes")
        assert result.response.error_code
    assert len(wire.requests) == 2
    assert all(
        "This request requires a future action" in str(request["body"])
        for request in wire.requests
    )
    assert not calls
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("retry_mode", ["now", "at"])
async def test_timing_correction_preserves_immediate_intent(
    hass, freezer, monkeypatch, api_mode, retry_mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    calls = await _prepare_service(hass)
    emit_call, emit_text, tool_result = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                {**_TOOL_ARGUMENTS, "timing": {"mode": "now", "extra": True}},
            ),
            emit_call(
                "call-correct-now",
                _NAME,
                {
                    **_TOOL_ARGUMENTS,
                    "timing": {"mode": "now"}
                    if retry_mode == "now"
                    else {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                },
            ),
            emit_text("Done."),
        ],
    )
    assert _speech(await _converse(hass, agent, "Turn the light off now")) == "Done."
    assert (
        tool_result(wire.requests[1]["body"])["result"]["reason"]
        == "correctable_tool_error"
    )
    assert len(calls) == (1 if retry_mode == "now" else 0)
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("alternate", ["batch-now", "single-now", "batch-delay"])
async def test_failed_future_cannot_be_substituted_through_service_alias(
    hass, monkeypatch, api_mode, alternate
):
    alias = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    alias["spec"]["name"] = "run_services"
    payload = deepcopy(_TOOL_ARGUMENTS)
    if alternate == "single-now":
        alias["function"]["name"] = "execute_service_single"
        alias["spec"]["parameters"] = {"type": "object"}
        (payload,) = payload["list"]
        payload["service"] = payload["service"].upper()
        (payload["service_data"]["entity_id"],) = payload["service_data"]["entity_id"]
    elif alternate == "batch-delay":
        payload["delay"] = {"seconds": 300}
    agent = await _timed_agent(hass, api_mode, recovery=True, additional_tools=[alias])
    calls = await _prepare_service(hass)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                {**_TOOL_ARGUMENTS, "timing": {"mode": "at", "local_time": "invalid"}},
            ),
            emit_call("call-alias", "run_services", payload),
            emit_text("What time should I use?"),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Turn the light off at 11 pm"))
        == "What time should I use?"
    )
    assert not calls
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize(
    "retry",
    ["reordered", "generic", "legacy", "subset", "superset", "regrouped",
     "generic-subset", "from-generic-subset", "legacy-subset"],
)
async def test_native_timing_recovery_preserves_effective_future_action(
    hass, freezer, monkeypatch, api_mode, retry
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    legacy = retry.startswith("legacy")
    agent = await _timed_agent(hass, api_mode, recovery=True, opt_in=not legacy)
    first, second, additional, other = (
        f"light.timing_{name}" for name in ("a", "b", "additional", "other")
    )
    targets = (first, second, additional, other)
    calls = []

    class Light(LightEntity):
        _attr_should_poll = False
        _attr_is_on = True
        _attr_color_mode = ColorMode.ONOFF
        _attr_supported_color_modes = frozenset({ColorMode.ONOFF})

        def __init__(self, entity_id):
            self.entity_id = entity_id
            self._attr_name = entity_id

        async def async_turn_off(self, **kwargs):
            calls.append(self.entity_id)
            self._attr_is_on = False
            self.async_write_ha_state()

    assert await async_setup_component(hass, "light", {})
    await hass.data[LIGHT_COMPONENT].async_add_entities([Light(entity_id) for entity_id in targets])
    for entity_id in targets:
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)

    def call(entity_ids, *, domain="light", **timing):
        return {
            "list": [
                {
                    "domain": domain,
                    "service": "turn_off",
                    "service_data": {"entity_id": entity_ids},
                }
            ],
            **timing,
        }

    failed = {"delay": {"seconds": -1}} if legacy else {"timing": {"mode": "at"}}
    now = {"delay": {"seconds": 0}} if legacy else {"timing": {"mode": "now"}}
    future = (
        {"delay": {"seconds": 3600}}
        if legacy
        else {"timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"}}
    )
    rejected = call(
        [first, second],
        domain="homeassistant" if retry == "from-generic-subset" else "light",
        **failed,
    )
    if retry == "regrouped":
        rejected["list"] = [*call([first])["list"], *call([second])["list"]]
    retry_ids = {
        "reordered": [second, first],
        "subset": [first],
        "superset": [first, second, additional],
        "generic-subset": [first],
        "from-generic-subset": [first],
        "legacy-subset": [first],
    }.get(retry, [first, second])
    retried = call(
        retry_ids,
        domain="homeassistant" if retry in {"generic", "generic-subset"} else "light",
        **({} if legacy else now),
    )
    corrected = {**retried, **future}
    emit_call, emit_text, _ = _wire_formats(api_mode)
    _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(_TOOL_CALL_ID, _NAME, rejected),
            _wire_batch(
                api_mode,
                ("retry-now", _NAME, retried),
                ("independent-now", _NAME, call([other], **now)),
            ),
            emit_call("correct-future", _NAME, corrected),
            emit_text("Scheduled."),
        ],
    )

    result = await _converse(hass, agent, "Turn off two lights later and the other now")
    assert _speech(result) == "Scheduled."
    assert calls == [other]
    assert [hass.states.get(entity_id).state for entity_id in targets] == [
        "on", "on", "on", "off",
    ]
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert record.arguments == (corrected if legacy else {"list": corrected["list"]})
    await _execute_now(hass, manager, record.call_id, freezer)
    assert sorted(calls) == sorted([*retry_ids, other])
    assert {entity_id for entity_id in targets if hass.states.get(entity_id).state == "off"} == {
        *retry_ids, other,
    }
    assert not manager._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_timing_recovery_requires_clarification_for_opaque_service(
    hass, freezer, monkeypatch, api_mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    first, second = "light.order_a", "light.order_b"
    for entity_id in (first, second):
        hass.states.async_set(entity_id, "on")
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    observed = []

    async def record(call):
        observed.append(dict(call.data))

    hass.services.async_register("light", "ordered_steps", record)

    def arguments(entity_ids, steps, timing):
        return {
            "list": [
                {
                    "domain": "light",
                    "service": "ordered_steps",
                    "service_data": {"entity_id": entity_ids, "steps": steps},
                }
            ],
            "timing": {"mode": timing},
        }

    emit_call, emit_text, _ = _wire_formats(api_mode)
    _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID, _NAME, arguments([first, second], ["a", "b"], "at")
            ),
            emit_call("targets", _NAME, arguments([second, first], ["b", "a"], "now")),
            emit_text("When should I do that?"),
            emit_call(
                "confirmed-now", _NAME, arguments([second, first], ["b", "a"], "now")
            ),
            emit_text("Done."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Perform the ordered steps later"))
        == "When should I do that?"
    )
    assert not observed
    assert (
        _speech(await _converse(hass, agent, "Perform the ordered steps now"))
        == "Done."
    )
    assert observed == [
        {"entity_id": [second, first], "steps": ["b", "a"]},
    ]
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("mode", ["at", "now"])
async def test_unmatched_native_list_closes_recovery_and_guards_unknown_future(
    hass,
    freezer,
    monkeypatch,
    api_mode,
    mode,
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    calls = await _prepare_service(hass)
    other = "light.provider_wire_other"
    independent = _another_action(hass, other)
    emit_call, emit_text, _ = _wire_formats(api_mode)
    now = {"mode": "now"}
    at = {"mode": "at", "local_time": "2026-12-02T23:00:00"}
    timing, switched = (at, now) if mode == "at" else (now, at)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                (_TOOL_CALL_ID, _NAME, {"list": "malformed", "timing": timing}),
                ("independent-now", _NAME, {"list": [independent], "timing": now}),
            ),
            emit_call(
                "unmatched-retry", _NAME, {**_TOOL_ARGUMENTS, "timing": switched}
            ),
            emit_text("Done."),
        ],
    )
    result = await _converse(
        hass, agent, "Turn the first light off and the other light off now"
    )
    _assert_clarification(result, action_ran=mode != "at")
    assert len(wire.requests) == 1
    assert [call.data["entity_id"] for call in calls] == (
        [] if mode == "at" else [[other]]
    )
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("retry_wrapper", ["single", "partial-batch"])
async def test_future_batch_member_cannot_be_extracted_for_immediate_service(
    hass,
    freezer,
    monkeypatch,
    api_mode,
    retry_wrapper,
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    alias = {
        "spec": {"name": "run_service_alias", "parameters": {"type": "object"}},
        "function": {
            "type": "native",
            "name": (
                "execute_service_single"
                if retry_wrapper == "single"
                else "execute_service"
            ),
        },
    }
    agent = await _timed_agent(hass, api_mode, recovery=True, additional_tools=[alias])
    (first,) = _TOOL_ARGUMENTS["list"][0]["service_data"]["entity_id"]
    extracted_id = "light.provider_wire_batch"
    other = "light.provider_wire_other"
    calls = await _install_timing_lights(
        hass, first, extracted_id, other, initially_on=True
    )
    extracted = _timing_light_action(extracted_id, service="turn_off")
    independent = _timing_light_action(other, service="turn_off")
    batch = {"list": [*_TOOL_ARGUMENTS["list"], extracted]}
    alias_payload = deepcopy(extracted)
    alias_payload["service"] = alias_payload["service"].upper()
    (alias_payload["service_data"]["entity_id"],) = alias_payload["service_data"][
        "entity_id"
    ]
    retry_arguments = (
        alias_payload if retry_wrapper == "single" else {"list": [alias_payload, {}]}
    )
    emit_call, emit_text, _ = _wire_formats(api_mode)
    _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                {**batch, "timing": {"mode": "at", "local_time": "invalid"}},
            ),
            _wire_batch(
                api_mode,
                ("extracted-now", "run_service_alias", retry_arguments),
                (
                    "independent-now",
                    _NAME,
                    {"list": [independent], "timing": {"mode": "now"}},
                ),
            ),
            emit_call(
                "correct-at",
                _NAME,
                {
                    **batch,
                    "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                },
            ),
            emit_text("Scheduled the first two lights."),
        ],
    )
    result = await _converse(
        hass, agent, "Turn off two lights at 11 pm and the other light now"
    )
    assert _speech(result) == "Scheduled the first two lights."
    assert calls == [(other, "off")]
    (record,) = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert record.arguments == batch


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("shape", ["missing", "conflicting", "invalid-json"])
async def test_indeterminate_timing_requires_clarification(
    hass,
    monkeypatch,
    api_mode,
    shape,
):
    agent = await _timed_agent(hass, api_mode, recovery=True)
    calls = await _prepare_service(hass)
    emit_call, emit_text, tool_result = _wire_formats(api_mode)
    args = deepcopy(_TOOL_ARGUMENTS)
    if shape == "conflicting":
        args["timing"] = {"mode": "now", "delay_seconds": 60}
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                args,
                raw_arguments="{" if shape == "invalid-json" else None,
            ),
            emit_call(
                "timing-guess",
                _NAME,
                {
                    **_TOOL_ARGUMENTS,
                    "timing": (
                        {"mode": "now"}
                        if shape == "missing"
                        else {"mode": "delay", "delay_seconds": 60}
                    ),
                },
            ),
            emit_text("When should I do that?"),
        ],
    )
    result = await _converse(hass, agent, "Turn the light off")
    if shape == "invalid-json":
        _assert_clarification(result)
        assert len(wire.requests) == 1
    else:
        assert _speech(result) == "When should I do that?"
        assert (
            "Ask the user" in tool_result(wire.requests[1]["body"])["result"]["error"]
        )
    assert not calls
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_mixed_request_keeps_independent_immediate_and_corrected_future_actions(
    hass,
    freezer,
    monkeypatch,
    api_mode,
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    (first,) = _TOOL_ARGUMENTS["list"][0]["service_data"]["entity_id"]
    other = "light.provider_wire_other"
    calls = await _install_timing_lights(hass, first, other, initially_on=True)
    other_action = deepcopy(_TOOL_ARGUMENTS)
    other_action["list"][0]["service_data"]["entity_id"] = [other]
    emit_call, emit_text, _ = _wire_formats(api_mode)
    _install_wire(
        monkeypatch,
        agent,
        [
            emit_call(
                _TOOL_CALL_ID,
                _NAME,
                {**_TOOL_ARGUMENTS, "timing": {"mode": "at", "local_time": "invalid"}},
            ),
            emit_call(
                "independent-now", _NAME, {**other_action, "timing": {"mode": "now"}}
            ),
            emit_call(
                "correct-at",
                _NAME,
                {
                    **_TOOL_ARGUMENTS,
                    "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                },
            ),
            emit_text("Done."),
        ],
    )
    result = await _converse(
        hass, agent, "Turn off the other light now and the first light at 11 pm"
    )
    assert _speech(result) == "Done."
    assert calls == [(other, "off")]
    (record,) = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert record.arguments == _TOOL_ARGUMENTS


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("recovery", [False, True])
async def test_legacy_rejected_write_holds_overlapping_immediate_action(
    hass, freezer, monkeypatch, api_mode, recovery
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    legacy = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    legacy.pop("action_timing", None)
    legacy_name = legacy["spec"]["name"] = "execute_services_legacy"
    agent = await _timed_agent(
        hass, api_mode, recovery=recovery, additional_tools=(legacy,)
    )
    target = "light.timing_a"
    calls = await _install_timing_lights(hass, target)
    action = _timing_light_action(target, brightness=100)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    save = AsyncMock(side_effect=OSError("private storage details"))
    monkeypatch.setattr(manager._store, "async_save", save)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api_mode,
                ("now", _NAME, {"list": [action], "timing": {"mode": "now"}}),
                ("later", legacy_name, {"list": [action], "delay": {"seconds": 3600}}),
            )
        ],
    )

    result = await _converse(hass, agent, "Set the fixture light in an hour")
    assert result.response.error_code
    assert (
        result.response.speech["plain"]["speech"]
        == "I couldn't save the scheduled action. Check the schedule in Home Assistant."
    )
    assert len(wire.requests) == 1
    save.assert_awaited_once()
    assert not manager._records
    assert await manager._store.async_load() is None
    assert not calls
    assert hass.states.get(target).state == "off"


@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
@pytest.mark.parametrize("scheduled", [False, True], ids=["immediate", "scheduled"])
@pytest.mark.parametrize(
    "entity_id",
    [0, False, 0.5, {"bad": "counter.selector_probe"}, [0]],
    ids=["zero", "boolean", "float", "object", "malformed-list"],
)
async def test_malformed_native_selector_is_refused_before_any_effect(
    hass, freezer, monkeypatch, api_mode, scheduled, entity_id
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api_mode, opt_in=scheduled)
    target = "counter.selector_probe"
    assert await async_setup_component(
        hass, "counter", {"counter": {"selector_probe": {}}}
    )
    area = ar.async_get(hass).async_create("Selector test zone")
    er.async_get(hass).async_update_entity(target, area_id=area.id)
    async_expose_entity(hass, conversation.DOMAIN, target, True)
    dispatches = []
    def observe_dispatch(event):
        if event.data["domain"] == "counter":
            dispatches.append(event.data)

    hass.bus.async_listen(EVENT_CALL_SERVICE, observe_dispatch)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    save = AsyncMock(wraps=manager._store.async_save)
    monkeypatch.setattr(manager._store, "async_save", save)
    arguments = {
        "list": [
            {
                "domain": "counter",
                "service": "increment",
                "service_data": {"area_id": [area.id], "entity_id": entity_id},
            }
        ]
    }
    if scheduled:
        arguments["timing"] = {"mode": "delay", "delay_seconds": 3600}
    emit_call, _, _ = _wire_formats(api_mode)
    wire = _install_wire(
        monkeypatch, agent, [emit_call(_TOOL_CALL_ID, _NAME, arguments)]
    )

    result = await _converse(hass, agent, "Increment the named test counter")
    await hass.async_block_till_done()
    assert result.response.error_code is None
    assert result.continue_conversation and result.conversation_id
    speech = result.response.speech["plain"]["speech"]
    assert "Which device should I use" in speech
    assert "service_data" not in speech
    assert len(wire.requests) == 1
    assert hass.states.get(target).state == "0"
    assert not dispatches
    save.assert_not_awaited()
    assert not manager._records


@pytest.mark.parametrize(
    "failure", ["rejected-write", "lost-ack", "uncertain", "provider"]
)
@pytest.mark.parametrize("api_mode", [API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS])
async def test_exact_write_and_continuation_settlement(
    hass, freezer, monkeypatch, failure, api_mode
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, api_mode, recovery=True)
    (first,) = _TOOL_ARGUMENTS["list"][0]["service_data"]["entity_id"]
    calls = await _install_timing_lights(hass, first, initially_on=True)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    arguments = {
        **_TOOL_ARGUMENTS,
        "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
    }

    if failure != "provider":
        save = manager._store.async_save
        failed_once = False

        async def fail_write(payload):
            nonlocal failed_once
            if failure == "rejected-write":
                raise OSError("rejected before writing")
            if failed_once and failure == "uncertain":
                raise OSError("could not confirm durability after readback")
            await save(payload)
            if not failed_once:
                failed_once = True
                raise OSError("committed, acknowledgement lost")

        monkeypatch.setattr(
            manager._store, "async_save", AsyncMock(side_effect=fail_write)
        )

    reply = (
        400,
        {"error": {"message": "continuation failed", "type": "invalid_request_error"}},
    )
    emit_call, emit_text, tool_result = _wire_formats(api_mode)
    initial = (
        _wire_batch(
            api_mode,
            ("early-write", _NAME, {**_TOOL_ARGUMENTS, "timing": {"mode": "now"}}),
            (_TOOL_CALL_ID, _NAME, arguments),
        )
        if failure in ("rejected-write", "uncertain")
        else emit_call(_TOOL_CALL_ID, _NAME, arguments)
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            initial,
            reply if failure == "provider" else emit_text("Scheduled."),
        ],
    )
    result = await _converse(hass, agent, "Turn off the light at 11 pm")
    assert not calls
    if failure == "rejected-write":
        assert result.response.error_code
        assert not manager._records
        assert len(wire.requests) == 1
        return
    (record,) = manager._records.values()
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    if failure == "lost-ack":
        assert _speech(result) == "Scheduled."
        assert manager._store.async_save.await_count == 2
        assert tool_result(wire.requests[1]["body"])["action_id"] == record.call_id
        return

    assert result.response.error_code
    assert len(wire.requests) == (1 if failure == "uncertain" else 2)
    # A nullable unused value, or a switch to an immediate call after an
    # uncertain write, must not evade failed-continuation recovery.
    retry_args = {
        **arguments,
        "timing": {"mode": "now"}
        if failure == "uncertain"
        else {**arguments["timing"], "delay_seconds": None},
    }
    retry = _install_wire(
        monkeypatch,
        agent,
        [
            emit_call("call-exact-retry", _NAME, retry_args),
        ],
    )
    repeated = await _converse(
        hass, agent, "Did that schedule?", result.conversation_id
    )
    assert repeated.response.error_code
    assert len(retry.requests) == 1
    assert list(manager._records) == [record.call_id]
    assert not calls
    assert hass.states.get(first).state == "on"


async def test_exact_and_legacy_jobs_dispatch_from_saved_queue(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-07-01T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, API_MODE_CHAT_COMPLETIONS, opt_in=False)
    entry_id = agent.entry.entry_id
    calls = await _prepare_service(hass)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    ctx = Context()
    # Request Rules use their original legacy contract. This job is already on
    # disk when the administrator edits only the timing opt-in.
    rule_context = SimpleNamespace(context=ctx, device_id=None)
    await agent._async_execute_request_rule_function(
        _NAME, {**_TOOL_ARGUMENTS, "delay": {"seconds": 20}}, rule_context
    )
    (legacy,) = manager._records.values()
    admin = await hass.auth.async_create_user("Timing admin", group_ids=["system-admin"])
    upgraded = await async_management_command(
        hass,
        admin.id,
        True,
        {
            "section": "tools",
            "action": "upgrade_timing",
            "entry_id": entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "revision": persisted_config_projection(agent.subentry).revision,
            "name": _NAME,
        },
    )
    assert upgraded["functions"][0]["action_timing"]
    assert manager._records == {legacy.call_id: legacy}
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry_id)
    await agent._async_execute_request_rule_function(
        _NAME, _TOOL_ARGUMENTS, rule_context
    )
    assert len(calls) == 1

    _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                arguments={
                    **_TOOL_ARGUMENTS,
                    "timing": {"mode": "at", "local_time": "2026-07-01T23:01:00"},
                }
            ),
            _chat_sse_text("Scheduled."),
        ],
    )
    assert (
        _speech(await _converse(hass, agent, "Turn off the light at 11:01 pm"))
        == "Scheduled."
    )
    exact = next(
        record
        for record in manager._records.values()
        if record.call_id != legacy.call_id
    )
    assert exact.due_at == "2026-07-01T22:01:00+00:00"
    manager._handle_stop()
    await hass.async_block_till_done()
    restored = DelayedToolManager(hass)
    restored._resolve_agent = manager._resolve_agent
    hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER] = restored
    await restored.async_setup()
    assert restored._records == {legacy.call_id: legacy, exact.call_id: exact}

    hass.config.time_zone = "UTC"
    await _execute_now(hass, restored, legacy.call_id, freezer)
    assert len(calls) == 2
    freezer.move_to(dt_util.parse_datetime(exact.due_at) - timedelta(seconds=1))
    assert await restored._async_execute_due(exact.call_id)
    assert len(calls) == 2
    await _execute_now(hass, restored, exact.call_id, freezer)
    assert len(calls) == 3
    assert not await restored._async_execute_due(exact.call_id)
    assert len(calls) == 3


async def test_exact_time_reauthorizes_ha_control_at_due_time(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    user = _restricted_user()
    user.add_to_hass(hass)
    agent = await _timed_agent(hass, API_MODE_RESPONSES)
    calls = AsyncMock()
    register_entity_service_probe(hass, "light", "turn_off", calls)
    hass.states.async_set(_RESTRICTED_ENTITY, "on")
    async_expose_entity(hass, conversation.DOMAIN, _RESTRICTED_ENTITY, True)
    _install_wire(
        monkeypatch,
        agent,
        [
            _responses_sse_tool_call(
                tool_arguments={
                    "list": [
                        {
                            "domain": "light",
                            "service": "turn_off",
                            "service_data": {"entity_id": _RESTRICTED_ENTITY},
                        }
                    ],
                    "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                }
            ),
            _responses_sse_text("Scheduled."),
        ],
    )
    result = await _converse(
        hass, agent, "Turn the light off at 11 pm", context=Context(user_id=user.id)
    )
    assert _speech(result) == "Scheduled."
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.user_id == user.id
    _set_control_permission(user, allowed=False)
    await _execute_now(hass, manager, record.call_id, freezer)
    calls.assert_not_awaited()


@pytest.mark.parametrize("change", ["opt-in", "timezone"])
async def test_pending_provider_call_cannot_use_changed_contract(
    hass,
    freezer,
    monkeypatch,
    change,
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    agent = await _timed_agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _responses_sse_tool_call(
                tool_arguments={
                    **_TOOL_ARGUMENTS,
                    "timing": {"mode": "at", "local_time": "2026-12-02T23:00:00"},
                }
            ),
        ],
    )

    async def send(request, *args, **kwargs):
        response = await wire.send(request, *args, **kwargs)
        if change == "timezone":
            hass.config.time_zone = "Europe/Paris"
        else:
            data = normalize_agent_config(
                {
                    **agent.subentry.data,
                    CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
                }
            )
            hass.config_entries.async_update_subentry(
                agent.entry, agent.subentry, data=data
            )
        return response

    monkeypatch.setattr(_raw_client(agent)._client, "send", send)
    result = await _converse(hass, agent, "Turn off the light at 11 pm")
    assert result.response.error_code
    assert len(_advertised(wire.requests[0]["body"])) == 1
    assert not calls
    assert not hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
