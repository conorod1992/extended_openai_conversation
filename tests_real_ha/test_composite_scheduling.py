"""Verify explicit Composite scheduling with real HA rendering and dispatch."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    normalize_agent_config,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.composite_scheduling import (
    async_prepare_composite_plan,
    composite_scheduling_preview,
    render_composite_actions,
    validate_composite_scheduling,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
    ScheduledActionOwner,
)
from custom_components.extended_openai_conversation_responses.native_action_plan import (
    NativeActionInputError,
)
from custom_components.extended_openai_conversation_responses.yaml_serialization import (
    dump_yaml,
)
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.helpers.template import Template
from tests_real_ha.test_delayed_tool_due_reauthorization import _execute_now
from tests_real_ha.test_exact_action_timing import (
    _NAME as _NATIVE_TOOL,
    _converse,
    _install_timing_lights,
    _timed_agent,
    _timing_light_action,
    _wire_batch,
    _wire_formats,
    _wire_result,
)
from tests_real_ha.test_management_backend_acceptance import (
    _admin_client,
    _entry,
    _management_call,
    _setup_entry,
)
from tests_real_ha.test_native_action_plan import (
    _APIS,
    _LATER,
    _NOW,
    _OTHER,
    _TARGET,
    _close_waiters,
)
from tests_real_ha.test_provider_wire_e2e import _install_wire, _speech

_NAME = "run_custom_lights"
_AT = "2026-12-02T22:00:00Z"
_DEFAULT = "{{ records | default(fallback, choose_fallback) }}"
_CONDITION = "{{ records if choose_records else fallback }}"
_LIVE_SELECTOR = (
    "{{ records if is_state('input_boolean.composite_pick', 'on') else fallback }}"
)


@pytest.fixture
def real_store_io():
    """Keep the Home Assistant Store and physical queue writes in the test."""


def _tool(source=_DEFAULT, mode="prepared"):
    function = {
        "type": "composite",
        "sequence": [
            {
                "type": "template",
                "value_template": source,
                "parse_result": True,
                "response_variable": "list",
            },
            {"type": "native", "name": "execute_service"},
        ],
    }
    if mode is not None:
        function["scheduling"] = {
            "mode": mode,
            "targets": "fixed" if mode == "prepared" else "dynamic",
        }
    return {
        "action_timing": True,
        "spec": {
            "name": _NAME,
            "description": "Set the fixture lights.",
            "parameters": {
                "type": "object",
                "properties": {
                    "records": {"type": "array"},
                    "fallback": {"type": "array"},
                    "choose_fallback": {"type": "boolean"},
                    "choose_records": {"type": "boolean"},
                    "delay": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
        "function": function,
    }


def _arguments():
    return {
        "records": [_timing_light_action(_TARGET, brightness=60)],
        "fallback": [_timing_light_action(_OTHER, brightness=90)],
        "choose_fallback": True,
        "choose_records": True,
        "delay": "invoice delivery window",
    }


def _install_call(monkeypatch, agent, api, arguments, timing):
    _, text, _ = _wire_formats(api)
    return _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(api, ("composite", _NAME, {**arguments, "timing": timing})),
            text("Accepted."),
        ],
    )


@pytest.mark.parametrize(
    ("source", "change"),
    [
        (_DEFAULT, {}),
        (_DEFAULT, {"records": []}),
        (_DEFAULT, {"records": [], "choose_fallback": False}),
        (_DEFAULT, {"choose_fallback": False, "records": None}),
        (_CONDITION, {"choose_records": False}),
        (
            "{{ records if delay == 'invoice delivery window' else fallback }}",
            {},
        ),
    ],
    ids=[
        "present",
        "falsey-default",
        "falsey-kept",
        "null-kept",
        "conditional",
        "business-delay",
    ],
)
async def test_prepared_expression_matches_home_assistant_render(hass, source, change):
    arguments = {**_arguments(), **change}
    expected = Template(source, hass).async_render(arguments, parse_result=True)
    implementation, actual = render_composite_actions(hass, _tool(source), arguments)
    assert implementation == "execute_service"
    assert type(actual["list"]) is type(expected)
    assert actual["list"] == expected


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("future", [False, True])
async def test_prepared_uses_only_selected_actions_and_renders_once(
    hass, monkeypatch, freezer, real_store_io, api, future
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    source = "{{ records if delay == 'invoice delivery window' else fallback }}"
    agent = await _timed_agent(hass, api, tool=_tool(source))
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    original = Template.async_render
    renders = []

    def render(self, variables=None, **kwargs):
        if self.template == source:
            assert "timing" not in variables
            assert variables["delay"] == "invoice delivery window"
            renders.append(kwargs)
        return original(self, variables, **kwargs)

    monkeypatch.setattr(Template, "async_render", render)
    arguments = _arguments()
    arguments["fallback"][0]["timing"] = {"mode": "delay", "delay_seconds": 91}
    wire = _install_call(monkeypatch, agent, api, arguments, _LATER if future else _NOW)
    reply = await _converse(hass, agent, "Run the light workflow")
    assert reply.response.error_code is None, reply.response.as_dict()
    assert _speech(reply) == "Accepted."
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    assert renders == [{"parse_result": True, "limited": True}]
    if future:
        assert not effects
        (record,) = manager._records.values()
        assert record.due_at == "2026-12-02T23:00:00+00:00"
        assert record.native_plan is not None
        assert [action.scope[0][0] for action in record.native_plan.actions] == [
            _TARGET
        ]
        assert (
            _wire_result(api, wire.requests[1], "composite")["action_id"]
            == record.call_id
        )
        await _close_waiters(manager)
        assert Path(manager._store.path).is_file()
        restored = DelayedToolManager(hass)
        await restored.async_setup()
        assert restored._records == {record.call_id: record}
        owner = ScheduledActionOwner(record.entry_id, record.subentry_id, administrator=True)
        actions = (await restored.async_list_scheduled_actions(owner))["actions"]
        assert actions[0]["description"] == f"light.turn_on ({_TARGET}, brightness 60/255)"
        await _execute_now(hass, restored, record.call_id, freezer)
        assert not await restored._async_execute_due(record.call_id)
        assert (await restored._store.async_load())["calls"] == []
    else:
        assert not manager._records
    assert effects == [(_TARGET, 60)]
    assert len(renders) == 1


@pytest.mark.parametrize("api", _APIS)
async def test_prepared_rejects_selected_malformed_record_before_any_effect(
    hass, monkeypatch, api
):
    agent = await _timed_agent(hass, api, tool=_tool(), recovery=True)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    arguments = _arguments()
    arguments["records"] += [
        {**arguments["fallback"][0], "timing": {"mode": "delay", "delay_seconds": 60}}
    ]
    wire = _install_call(monkeypatch, agent, api, arguments, _NOW)
    await _converse(hass, agent, "Run the light workflow now")
    assert not effects
    assert "accept only domain, service and service_data" in str(
        _wire_result(api, wire.requests[1], "composite")
    )


@pytest.mark.parametrize("api", _APIS)
async def test_deferred_decides_targets_using_state_at_due_time(
    hass, monkeypatch, freezer, api
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    hass.states.async_set("input_boolean.composite_pick", "on")
    agent = await _timed_agent(hass, api, tool=_tool(_LIVE_SELECTOR, "deferred"))
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    original = Template.async_render
    renders = []

    def render(self, variables=None, **kwargs):
        if self.template == _LIVE_SELECTOR:
            assert "timing" not in variables
            renders.append(hass.states.get("input_boolean.composite_pick").state)
        return original(self, variables, **kwargs)

    monkeypatch.setattr(Template, "async_render", render)
    wire = _install_call(monkeypatch, agent, api, _arguments(), _LATER)
    assert (
        _speech(await _converse(hass, agent, "Start the light workflow at 11 pm"))
        == "Accepted."
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.native_plan is None
    assert "timing" not in record.arguments
    assert record.arguments["delay"] == "invoice delivery window"
    assert not effects and not renders
    assert (
        _wire_result(api, wire.requests[1], "composite")["execution_scope"]
        == "workflow_start"
    )
    hass.states.async_set("input_boolean.composite_pick", "off")
    await _execute_now(hass, manager, record.call_id, freezer)
    assert renders == ["off"]
    assert effects == [(_OTHER, 90)]
    assert not await manager._async_execute_due(record.call_id)


async def test_fixed_target_scope_change_settles_without_dispatch(
    hass, monkeypatch, freezer
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    api = _APIS[0]
    agent = await _timed_agent(hass, api, tool=_tool())
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    area = ar.async_get(hass).async_create("Fixed scope")
    registry = er.async_get(hass)
    registry.async_update_entity(_TARGET, area_id=area.id)
    arguments = _arguments()
    arguments["records"] = [
        _timing_light_action(None, area_id=[area.id], brightness=60)
    ]
    _install_call(monkeypatch, agent, api, arguments, _LATER)
    assert (
        _speech(await _converse(hass, agent, "Set the area lights at 11 pm"))
        == "Accepted."
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.native_plan.actions[0].scope == (
        (_TARGET, registry.async_get(_TARGET).id),
    )
    registry.async_update_entity(_OTHER, area_id=area.id)
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not effects
    assert not await manager._async_execute_due(record.call_id)


@pytest.mark.parametrize("action_timing", [True, False], ids=["opt-in", "legacy-only"])
async def test_prepared_request_rule_retains_legacy_duration_arguments(
    hass, freezer, monkeypatch, action_timing
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    tool = _tool()
    if not action_timing:
        del tool["action_timing"]
    tool["spec"]["parameters"]["properties"]["delay"] = {
        "type": "object",
        "properties": {"seconds": {"type": "integer"}},
        "additionalProperties": False,
    }
    agent = await _timed_agent(hass, _APIS[0], tool=tool, opt_in=action_timing)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    original = Template.async_render
    renders = []

    def render(self, variables=None, **kwargs):
        if self.template == _DEFAULT:
            assert "delay" not in variables
            renders.append(self.template)
        return original(self, variables, **kwargs)

    monkeypatch.setattr(Template, "async_render", render)
    result = await agent._async_execute_request_rule_function(
        _NAME,
        {**_arguments(), "delay": {"seconds": 45}},
        SimpleNamespace(context=Context(), device_id=None),
    )
    assert not effects
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    record = manager._records[result["action_id"]]
    assert record.native_plan is not None
    assert record.arguments["delay"] == {"seconds": 45}
    assert record.due_at == "2026-12-02T22:00:45+00:00"
    await _execute_now(hass, manager, record.call_id, freezer)
    assert effects == [(_TARGET, 60)]
    assert renders == [_DEFAULT]


@pytest.mark.parametrize("mode", ["prepared", "deferred"])
async def test_composite_admission_failure_holds_dependent_write(
    hass, monkeypatch, freezer, mode
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    api = _APIS[0]
    agent = await _timed_agent(hass, api, additional_tools=[_tool(mode=mode)])
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    saves = []

    async def refuse(payload):
        assert effects == ([(_OTHER, 80)] if mode == "prepared" else [])
        saves.append(payload)
        raise OSError("fixture refuses durable admission")

    monkeypatch.setattr(manager._store, "async_save", refuse)
    _install_wire(
        monkeypatch,
        agent,
        [
            _wire_batch(
                api,
                (
                    "dependent",
                    _NATIVE_TOOL,
                    {
                        "list": [_timing_light_action(_TARGET, service="turn_off")],
                        "timing": _NOW,
                    },
                ),
                (
                    "other",
                    _NATIVE_TOOL,
                    {
                        "list": [_timing_light_action(_OTHER, brightness=80)],
                        "timing": _NOW,
                    },
                ),
                ("composite", _NAME, {**_arguments(), "timing": _LATER}),
            )
        ],
    )
    assert (
        await _converse(hass, agent, "Run this workflow at 11 pm")
    ).response.error_code
    assert saves and not manager._records
    assert effects == ([(_OTHER, 80)] if mode == "prepared" else [])


async def test_deferred_script_does_not_start_before_its_due_time(
    hass, monkeypatch, freezer
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    api = _APIS[0]
    tool = _tool(mode="deferred")
    tool["function"]["sequence"] = [
        {
            "type": "script",
            "sequence": [
                {
                    "action": "composite_probe.observe",
                    "data": {
                        "observed": "{{ states('input_boolean.composite_pick') }}"
                    },
                }
            ],
        }
    ]
    observed = []

    async def record(call):
        observed.append(call.data["observed"])

    hass.services.async_register("composite_probe", "observe", record)
    hass.states.async_set("input_boolean.composite_pick", "on")
    agent = await _timed_agent(hass, api, tool=tool)
    _install_call(monkeypatch, agent, api, {}, _LATER)
    assert (
        _speech(await _converse(hass, agent, "Start the script at 11 pm"))
        == "Accepted."
    )
    assert not observed
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (job,) = manager._records.values()
    hass.states.async_set("input_boolean.composite_pick", "off")
    await _execute_now(hass, manager, job.call_id, freezer)
    assert observed == ["off"]


async def test_legacy_job_keeps_id_time_and_workflow_after_opt_in(
    hass, monkeypatch, freezer
):
    await _legacy_job_after_opt_in(
        hass, monkeypatch, freezer, _APIS[0], _tool(mode=None), _tool()
    )


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("depth", [1, 3])
async def test_nested_legacy_job_runs_once_after_deferred_opt_in(
    hass, monkeypatch, freezer, api, depth
):
    """Retain the exact old job and avoid applying new timing to its children."""
    old_tool = _tool(mode=None)
    for _ in range(depth):
        old_tool["function"] = {
            "type": "composite",
            "sequence": [old_tool["function"]],
        }
    deferred = {
        **old_tool,
        "function": {
            **old_tool["function"],
            "scheduling": {"mode": "deferred", "targets": "dynamic"},
        },
    }
    await _legacy_job_after_opt_in(hass, monkeypatch, freezer, api, old_tool, deferred)


async def _legacy_job_after_opt_in(
    hass, monkeypatch, freezer, api, old_tool, updated_tool
):
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    agent = await _timed_agent(hass, api, tool=old_tool)
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    arguments = _arguments()
    del arguments["delay"]
    _install_call(monkeypatch, agent, api, arguments, _LATER)
    assert (
        _speech(await _converse(hass, agent, "Run the light workflow at 11 pm"))
        == "Accepted."
    )
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert record.native_plan is None
    entry_id = agent.entry.entry_id
    data = normalize_agent_config(
        {**agent.subentry.data, CONF_FUNCTION_TOOLS: [updated_tool]}
    )
    hass.config_entries.async_update_subentry(agent.entry, agent.subentry, data=data)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_reload(entry_id)
    await hass.async_block_till_done()
    assert manager._records == {record.call_id: record}
    assert record.due_at == "2026-12-02T23:00:00+00:00"
    assert not effects
    await _execute_now(hass, manager, record.call_id, freezer)
    assert effects == [(_TARGET, 60)]
    assert not manager._records


@pytest.mark.parametrize(
    "source",
    [
        _LIVE_SELECTOR,
        "{{ range(90000) | list }}",
        # HA compiles legacy templates and Jinja folds this into a literal.
        # Exceed the prepared value budget without allocating a gigabyte.
        "{{ 'a' * 10000 }}",
        "{{ (" + "'a'" * 1024 + ") }}",
    ],
    ids=["live-state", "loop-helper", "multiplication", "template-size"],
)
def test_unsafe_preparation_is_rejected_without_rendering(source, monkeypatch):
    legacy = _tool(source, mode=None)
    validate_function_tools([legacy])

    def reject_compilation(self):
        pytest.fail("Unsafe preparation reached the HA template compiler")

    monkeypatch.setattr(Template, "ensure_valid", reject_compilation)
    assert composite_scheduling_preview(legacy)["suggested_mode"] == "deferred"
    with pytest.raises(AgentConfigError, match="Preparation template"):
        validate_function_tools([_tool(source)])


async def test_preparation_value_bounds_and_typed_contract(hass):
    tool = _tool("{{ records }}")
    with pytest.raises(NativeActionInputError, match="size limit"):
        render_composite_actions(hass, tool, {**_arguments(), "delay": "x" * 8193})
    expanding = _tool("{{ [delay, delay, delay, delay] }}")
    with pytest.raises(NativeActionInputError, match="size limit"):
        render_composite_actions(hass, expanding, {**_arguments(), "delay": "x" * 3000})
    missing_parse = _tool()
    missing_parse["function"]["sequence"][0]["parse_result"] = False
    with pytest.raises(AgentConfigError, match="native action list needs parse_result"):
        validate_function_tools([missing_parse])
    tool["function"]["scheduling"]["targets"] = "dynamic"
    with pytest.raises(AgentConfigError, match="prepared with fixed targets"):
        validate_function_tools([tool])


async def test_management_yaml_previews_migration_without_editing_saved_tool(
    hass, hass_ws_client
):
    entry = _entry("Composite scheduling preview")
    await _setup_entry(hass, entry)
    client = await _admin_client(
        hass, hass_ws_client, user_id="composite-preview", name="Composite Preview"
    )
    before = dict(entry.subentries)
    for tool, suggested in [
        (_tool(mode=None), "prepared"),
        (_tool(_LIVE_SELECTOR, mode=None), "deferred"),
        (_tool(), "prepared"),
        (_tool(_LIVE_SELECTOR, mode="deferred"), "deferred"),
    ]:
        result = await _management_call(
            client,
            entry=entry,
            section="tools",
            action="validate_yaml",
            yaml=dump_yaml(tool),
        )
        assert result["valid"]
        assert result["scheduling_preview"]["suggested_mode"] == suggested
        assert result["scheduling_preview"]["mode"] == tool["function"].get(
            "scheduling", {}
        ).get("mode", "legacy")
        assert result["scheduling_preview"]["message"]
        assert result["config"] == tool
    assert entry.subentries == before


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("{{ records[0] ", "syntax is invalid"),
        ("{{ undeclared }}", "declared inputs"),
        ("{{ records" + "[0]" * 25 + " }}", "deeply nested"),
        ("{{ [" + "1," * 128 + "] }}", "syntax nodes"),
    ],
    ids=["syntax", "undeclared", "depth", "node-count"],
)
def test_invalid_preparation_templates_do_not_offer_fixed_targets(source, message):
    """The preview and the save path agree before any template can be run."""
    assert (
        composite_scheduling_preview(_tool(source, mode=None))["suggested_mode"]
        == "deferred"
    )
    with pytest.raises(HomeAssistantError, match=message):
        validate_composite_scheduling(_tool(source))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("empty", "eight Template"),
        ("backend", "runs a backend"),
        ("terminal", "End the sequence"),
        ("invalid_alias", "named response_variable"),
        ("timing", "reserved scheduling field"),
        ("missing_list", "native action fields"),
        ("unscheduled", "Enable action_timing"),
    ],
    ids=[
        "empty",
        "backend",
        "terminal",
        "alias",
        "timing",
        "missing-list",
        "unscheduled",
    ],
)
def test_prepared_workflows_reject_incomplete_or_executable_preparation(
    change, message
):
    tool = _tool()
    steps = tool["function"]["sequence"]
    if change == "empty":
        steps.clear()
    elif change == "backend":
        steps.insert(0, {"type": "native", "name": "execute_service"})
    elif change == "terminal":
        steps.pop()
    elif change == "unscheduled":
        tool["action_timing"] = False
        del tool["spec"]["parameters"]["properties"]["delay"]
    else:
        steps[0]["response_variable"] = (
            "invalid alias" if change == "invalid_alias" else change
        )
    with pytest.raises(HomeAssistantError, match=message):
        validate_composite_scheduling(tool)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([None] * 1024, "node limit"),
        (1 << 4097, "integer"),
        ({"bad": {1, 2}}, "bounded JSON"),
        (float("nan"), "JSON values"),
        ("🍊" * 2048, "8,192 bytes"),
        (json.loads("[" * 25 + "]" * 25), "deeply nested"),
    ],
    ids=["nodes", "integer", "set", "nan", "byte-size", "depth"],
)
async def test_prepared_input_bounds_before_rendering(hass, value, message):
    # Reject the input even when the template would ignore it.
    with pytest.raises(NativeActionInputError, match=message):
        render_composite_actions(hass, _tool("{{ [] }}"), {"fallback": value})


async def test_prepared_action_shape_and_render_failure_do_not_dispatch(hass):
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    for template, message in (
        ("{{ delay }}", "must produce a list"),
        ("{{ records[99]['private-argument'] }}", "could not render"),
    ):
        with pytest.raises(NativeActionInputError, match=message) as caught:
            await async_prepare_composite_plan(
                hass, _tool(template), _arguments(), Context(), [], due_at=None
            )
        assert "private-argument" not in str(caught.value)
    assert not effects


async def test_prepared_single_service_extracts_only_the_declared_action(hass):
    tool = _tool()
    tool["function"]["sequence"] = [
        {"type": "native", "name": "execute_service_single"}
    ]
    tool["spec"]["parameters"]["properties"].update(
        {
            "domain": {"type": "string"},
            "service": {"type": "string"},
            "entity_id": {"type": "string"},
        }
    )
    action = {"domain": "light", "service": "turn_on", "entity_id": _TARGET}
    assert render_composite_actions(hass, tool, {**_arguments(), **action}) == (
        "execute_service_single",
        action,
    )


@pytest.mark.parametrize("api", _APIS)
async def test_deferred_nested_timing_rejects_entire_batch_at_execution(
    hass, monkeypatch, freezer, api
):
    """Live selection introduces conflicting timing after the job was admitted."""
    freezer.move_to(_AT)
    hass.config.time_zone = "UTC"
    hass.states.async_set("input_boolean.composite_pick", "on")
    agent = await _timed_agent(hass, api, tool=_tool(_LIVE_SELECTOR, "deferred"))
    effects = await _install_timing_lights(hass, _TARGET, _OTHER)
    arguments = _arguments()
    arguments["fallback"].append({**arguments["records"][0], "timing": _LATER})
    _install_call(monkeypatch, agent, api, arguments, _LATER)
    await _converse(hass, agent, "Start the light workflow at 11 pm")
    manager = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]
    (record,) = manager._records.values()
    assert not effects
    hass.states.async_set("input_boolean.composite_pick", "off")
    await _execute_now(hass, manager, record.call_id, freezer)
    assert not effects
    assert not await manager._async_execute_due(record.call_id)
    assert not manager._records and not effects
