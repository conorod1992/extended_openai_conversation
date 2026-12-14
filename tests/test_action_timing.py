"""Function Tool timing, schema compatibility and pre-write boundaries."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.action_timing import (
    ActionTimingError,
    TimingIntent,
    model_timing_spec,
    parse_action_timing,
    scheduling_evidence_fields,
    timing_intent,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.built_in_functions import (
    BUILT_IN_FUNCTION_PRESETS,
)
from custom_components.extended_openai_conversation_responses.const import (
    _LEGACY_DEFAULT_CONF_FUNCTION_TOOLS,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolManager,
    tool_definition_fingerprint,
)
from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    execution_attempt,
)
from custom_components.extended_openai_conversation_responses.function_call_budget import (
    FunctionCallBudget,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    split_legacy_execution_delay,
)
from custom_components.extended_openai_conversation_responses.function_tool_recovery import (
    ToolRecoveryState,
)
from custom_components.extended_openai_conversation_responses.ha_llm_tools import (
    ToolSnapshot,
    tool_snapshot_scope,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from custom_components.extended_openai_conversation_responses.native_function_schema_migration import (
    migrate_legacy_stock_native_function_tools,
)
from custom_components.extended_openai_conversation_responses.request import (
    format_function_tools,
)
from custom_components.extended_openai_conversation_responses.request_static_cache import (
    cached_format_tools,
    formatted_tool_cache,
)
from custom_components.extended_openai_conversation_responses.tool_exchange import (
    async_execute_tool_exchange,
)
from homeassistant.exceptions import HomeAssistantError
from tests.test_delayed_tools import _entity as _queue_entity
from tests.test_function_tool_error_recovery import (
    _call,
    _chat_log,
    _entity,
    _result,
    _results,
    _retain_calls,
)

_TARGETED_ACTION = {
    "list": [
        {"domain": "light", "service": "turn_off", "service_data": {"entity_id": ["light.timing_test"]}}
    ]
}


def _preset():
    return deepcopy(
        next(
            preset["tool"]
            for preset in BUILT_IN_FUNCTION_PRESETS
            if preset["implementation"] == "execute_service"
        )
    )


@pytest.mark.parametrize("stock", ["current-preset", "older-default", "custom"])
def test_opt_in_only_projects_the_model_schema(stock):
    match stock:
        case "current-preset":
            tool = _preset()
            del tool["action_timing"]
        case "older-default":
            tool = deepcopy(_LEGACY_DEFAULT_CONF_FUNCTION_TOOLS[0])
        case "custom":
            tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
            tool["spec"]["parameters"]["properties"]["delay"] = {"type": "string"}
            tool["spec"]["parameters"]["properties"]["schedule_at"] = {"type": "string"}
    original = deepcopy(tool)
    persisted, migrated = migrate_legacy_stock_native_function_tools([tool])
    assert tool == original
    assert migrated == (stock == "older-default")
    tool = persisted[0]
    assert validate_function_tools([tool]) == [tool]
    tool["enabled"] = False
    tool["guest_allowed"] = True
    opt_in = {**tool, "action_timing": True}
    assert validate_function_tools([opt_in]) == [opt_in]
    assert tool_definition_fingerprint(tool) == tool_definition_fingerprint(opt_in)

    for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS):
        with formatted_tool_cache():
            (plain,) = cached_format_tools([tool], api, format_function_tools)
            (adapted,) = cached_format_tools([opt_in], api, format_function_tools)
            assert plain != adapted
            assert cached_format_tools([tool], api, format_function_tools) == [plain]
        if api == API_MODE_CHAT_COMPLETIONS:
            plain, adapted = plain["function"], adapted["function"]
        assert plain["name"] == adapted["name"] == tool["spec"]["name"]
        properties = adapted["parameters"]["properties"]
        assert "timing" not in plain["parameters"]["properties"]
        assert "timing" in adapted["parameters"]["required"]
        assert properties["list"]["items"]["properties"]["service_data"][
            "additionalProperties"
        ]
        assert ("delay" in properties) == (stock == "custom")
        if stock == "custom":
            assert properties["schedule_at"] == {"type": "string"}
            assert split_legacy_execution_delay(
                tool["spec"], {"delay": "action-input"}
            ) == ({"delay": "action-input"}, None)
        if stock == "older-default":
            assert "delay" in tool["spec"]["parameters"]["properties"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"properties": {"timing": {"type": "string"}}}, "reserves"),
        ({"required": ["delay"]}, "Make 'delay' optional"),
        ({"maxProperties": 4}, "root constraints"),
    ],
)
def test_unsafe_opt_in_rejected_with_actionable_error(change, error):
    tool = {**deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0]), "action_timing": True}
    tool["spec"]["parameters"].update(change)
    with pytest.raises(AgentConfigError, match=error):
        validate_function_tools([tool])


def test_legacy_delay_in_immediate_envelope_requires_clarification():
    spec = model_timing_spec(_preset()["spec"])
    args = {"timing": {"mode": "now", "delay": {"seconds": 30}}}
    assert timing_intent(args, spec) is TimingIntent.UNCLEAR
    assert scheduling_evidence_fields(args) == {"timing"}
    with pytest.raises(ActionTimingError):
        parse_action_timing(args, spec, "UTC")
    # A legacy field also contradicts an otherwise valid delayed action.
    args["timing"].update(mode="delay", delay_seconds=60)
    assert timing_intent(args, spec) is TimingIntent.UNCLEAR
    with pytest.raises(ActionTimingError):
        parse_action_timing(args, spec, "UTC")
    assert scheduling_evidence_fields(None) == set()
    assert timing_intent(None, spec) is TimingIntent.UNCLEAR


def test_timing_projection_preserves_unrelated_local_reference():
    tool = deepcopy(_LEGACY_DEFAULT_CONF_FUNCTION_TOOLS[0])
    ref = {"$ref": "#/properties/list"}
    tool["spec"]["parameters"]["properties"]["other"] = ref
    projected = model_timing_spec(tool["spec"])["parameters"]["properties"]
    assert projected["other"] == ref
    assert "delay" not in projected


@pytest.mark.parametrize("reference", ["#/properties/delay", "#/properties/del%61y"])
def test_timing_opt_in_rejects_references_to_removed_legacy_delay(reference):
    from jsonschema import Draft202012Validator

    tool = deepcopy(_LEGACY_DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["parameters"]["properties"]["duration"] = {"$ref": reference}
    for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS):
        (wire,) = format_function_tools([tool], api)
        if api == API_MODE_CHAT_COMPLETIONS:
            wire = wire["function"]
        schema = wire["parameters"]
        Draft202012Validator.check_schema(schema)
        assert Draft202012Validator(schema).is_valid({"list": [], "duration": {"seconds": 8}})
    tool["action_timing"] = True
    with pytest.raises(AgentConfigError, match=r"action_timing.*references.*'delay'"):
        validate_function_tools([tool])


@pytest.mark.parametrize(
    ("wall", "utc"),
    [
        ("2026-12-02T23:00:00", datetime(2026, 12, 2, 23, tzinfo=UTC)),
        ("2026-07-01T00:15:00", datetime(2026, 6, 30, 23, 15, tzinfo=UTC)),
    ],
)
def test_dublin_fixed_instant(wall, utc):
    timing = parse_action_timing(
        {"timing": {"mode": "at", "local_time": wall}},
        model_timing_spec(_preset()["spec"]),
        "Europe/Dublin",
    )
    assert timing.due_at == utc


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"timing": None},
        {"timing": {"delay_seconds": 30}},
        {"timing": {"mode": "later"}},
        {"timing": {"mode": "now", "local_time": "2026-12-02T23:00:00"}},
        {"timing": {"mode": "delay", "delay_seconds": 0}},
        {"timing": {"mode": "delay", "delay_seconds": -1}},
        {"timing": {"mode": "delay", "delay_seconds": 999_999_999_999_999_999}},
        {"timing": {"mode": "delay", "delay_seconds": "20"}},
        {"timing": {"mode": "delay", "delay_seconds": True}},
        {
            "timing": {
                "mode": "delay",
                "delay_seconds": 20,
                "local_time": "2026-12-02T23:00:00",
            }
        },
        {"timing": {"mode": "at", "local_time": "2026-12-02T23:00"}},
        {"timing": {"mode": "at", "local_time": "2026-12-02T23:00:00Z"}},
        {"timing": {"mode": "at", "local_time": "2026-02-29T23:00:00"}},
        {"timing": {"mode": "at", "local_time": "2026-03-29T01:30:00"}},
        {"timing": {"mode": "at", "local_time": "2026-10-25T01:30:00"}},
        {"timing": {"mode": "at", "local_time": "2026-12-02T22:00:00"}},
        {"timing": {"mode": "at", "local_time": "2026-12-02T21:59:59"}},
        {"timing": {"mode": "now", "unused": None}},
        {"timing": {"mode": "now"}, "delay": {"seconds": 20}},
        {"timing": {"mode": "now"}, "schedule_at": "2026-12-02T23:00:00"},
        {"timing": {"mode": "now"}},
    ],
)
async def test_bad_timing_cannot_dispatch_or_enqueue(hass, freezer, extra):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    tool = _preset()
    name = tool["spec"]["name"]
    entity = _entity(hass)
    log = _chat_log(hass)
    call = _call(
        "invalid",
        name,
        {
            **_TARGETED_ACTION,
            **extra,
        },
    )
    budget = FunctionCallBudget(1)
    manager = DelayedToolManager(hass)
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    manager._store.async_save = AsyncMock()
    with tool_snapshot_scope(
        ToolSnapshot(require_positive_delay=extra == {"timing": {"mode": "now"}})
    ):
        await async_execute_tool_exchange(
            entity,
            log,
            [call],
            [tool],
            budget,
            None,
            [],
            recovery_state=ToolRecoveryState(enabled=True),
            timing_specs={name: model_timing_spec(tool["spec"])},
            timing_zone="Europe/Dublin",
        )
    assert (
        tool_result_data(_results(log)[0])["result"]["reason"]
        == "correctable_tool_error"
    )
    assert not budget.exhausted
    entity._execute_function_tool.assert_not_awaited()
    manager._store.async_save.assert_not_awaited()


async def test_bad_timing_cannot_be_corrected_to_now(hass, freezer, monkeypatch):
    _mock_native_plan(monkeypatch)
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    tool = _preset()
    name = tool["spec"]["name"]
    entity = _entity(hass)
    log = _chat_log(hass)
    arguments = _TARGETED_ACTION
    state = ToolRecoveryState(enabled=True)
    budget = FunctionCallBudget(1)
    for mode in ("at", "now"):
        call = _call(mode, name, {**arguments, "timing": {"mode": mode}})
        await async_execute_tool_exchange(
            entity,
            log,
            [call],
            [tool],
            budget,
            None,
            [],
            recovery_state=state,
            timing_specs={name: model_timing_spec(tool["spec"])},
            timing_zone="Europe/Dublin",
        )
    assert state.used == 2
    assert not budget.exhausted
    entity._execute_function_tool.assert_not_awaited()


async def test_mixed_batch_applies_timing_failure_to_overlapping_sibling(hass, monkeypatch):
    _mock_native_plan(monkeypatch)
    tool = _preset()
    name = tool["spec"]["name"]
    entity = _entity(hass)
    entity._execute_function_tool.side_effect = lambda _tool, call, *_: _result(
        entity, call
    )
    log = _chat_log(hass)
    arguments = _TARGETED_ACTION
    state = ToolRecoveryState(enabled=True)
    await async_execute_tool_exchange(
        entity,
        log,
        [
            _call("future", name, {**arguments, "timing": {"mode": "at"}}),
            _call("overlapping-now", name, {**arguments, "timing": {"mode": "now"}}),
        ],
        [tool],
        FunctionCallBudget(1),
        None,
        [],
        recovery_state=state,
        timing_specs={name: model_timing_spec(tool["spec"])},
        timing_zone="Europe/Dublin",
    )
    assert state.used == 2
    entity._execute_function_tool.assert_not_awaited()


def _mock_native_plan(monkeypatch):
    """These exchange units replace execution and have no registered HA services."""
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.tool_exchange.async_prepare_native_plan",
        AsyncMock(return_value=SimpleNamespace(effects=None)),
    )


@pytest.mark.parametrize("changed", ["clock", "zone", "config"])
async def test_scheduler_rechecks_after_authorization(
    hass, monkeypatch, freezer, changed
):
    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "Europe/Dublin"
    tool = _preset()
    timing = parse_action_timing(
        {"timing": {"mode": "at", "local_time": "2026-12-02T22:01:00"}},
        model_timing_spec(tool["spec"]),
        "Europe/Dublin",
    )
    entity = _queue_entity(hass)
    entity.subentry.data = {"revision": 1}
    hass.config_entries.async_get_entry.return_value = None
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    manager._store.async_save = AsyncMock()

    async def authorize(_self, _hass, arguments, *_args, **_kwargs):
        assert "timing" not in arguments
        match changed:
            case "clock":
                freezer.tick(timedelta(minutes=1))
            case "zone":
                hass.config.time_zone = "Europe/Paris"
            case "config":
                entity.subentry.data = {"revision": 2}

    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )

    monkeypatch.setattr(NativeFunction, "async_authorize_scheduled_services", authorize)
    with pytest.raises(
        HomeAssistantError,
        match=r"still in the future|time zone changed|access changed",
    ):
        await manager.async_schedule(
            entity,
            tool["spec"]["name"],
            {"list": []},
            None,
            function_tool=tool,
            action_timing=timing,
        )
    manager._store.async_save.assert_not_awaited()
    assert not manager._records


async def test_exact_effect_identity_uses_due_instant_without_global_dedup(
    hass, freezer
):
    freezer.move_to("2026-12-02T22:00:00Z")
    tool = {
        "action_timing": True,
        "spec": {"name": "announce_later"},
        "function": {"type": "script", "sequence": [{"stop": "Done"}]},
    }
    spec = model_timing_spec(tool["spec"])
    entity = _queue_entity(hass)
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    signatures = []
    for zone, time in [
        ("Europe/Dublin", "2026-12-02T23:00:00"),
        ("Europe/Paris", "2026-12-03T00:00:00"),
        ("Europe/Dublin", "2026-12-02T23:01:00"),
    ]:
        hass.config.time_zone = zone
        timing = parse_action_timing(
            {"timing": {"mode": "at", "local_time": time}}, spec, zone
        )
        call = _call("exact", tool["spec"]["name"])
        with execution_attempt(entity, call, tool) as attempt:
            await manager.async_schedule(
                entity,
                tool["spec"]["name"],
                {},
                None,
                function_tool=tool,
                action_timing=timing,
            )
        signatures.append(attempt.receipts[0].signature)

    assert signatures[0] == signatures[1] != signatures[2]
    assert len(manager._records) == 3


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("implementation", "native implementation changed"),
        ("caller", "caller changed after preparation"),
        ("expired", "due time passed before saving"),
    ],
)
async def test_scheduling_rechecks_the_prepared_plan_before_writing(
    hass, freezer, change, message
):
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeActionPlan,
        PreparedNativePlan,
    )
    from homeassistant.core import Context

    freezer.move_to("2026-12-02T22:00:00Z")
    entity = _queue_entity(hass)
    entity.subentry.data = {}
    hass.config_entries.async_get_entry.return_value = None
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    manager._store.async_save = AsyncMock()
    tool = _preset()
    implementation = (
        "execute_service_single" if change == "implementation" else "execute_service"
    )
    plan = NativeActionPlan(implementation, "2026-12-02T22:01:00+00:00", ())
    prepared = PreparedNativePlan(plan, (), None, "owner")
    if change == "expired":
        freezer.tick(timedelta(minutes=1))
    caller = "other" if change == "caller" else "owner"
    with pytest.raises(HomeAssistantError, match=message):
        await manager.async_schedule(
            entity,
            tool["spec"]["name"],
            {"list": []},
            SimpleNamespace(context=Context(user_id=caller)),
            function_tool=tool,
            native_plan=prepared,
            execution_delay=timedelta(minutes=1),
            exposed_entities=[],
        )
    manager._store.async_save.assert_not_awaited()
    assert not manager._records


@pytest.mark.parametrize(
    ("active", "message"),
    [(False, "caller is no longer active"), (True, "due time passed before saving")],
)
async def test_deferred_workflow_rechecks_time_after_looking_up_caller(
    hass, freezer, active, message
):
    from homeassistant.core import Context

    freezer.move_to("2026-12-02T22:00:00Z")
    entity = _queue_entity(hass)
    entity.subentry.data = {}
    hass.config_entries.async_get_entry.return_value = None
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    manager._store.async_save = AsyncMock()
    tool = {
        "spec": {"name": "workflow"},
        "function": {
            "type": "composite",
            "scheduling": {"mode": "deferred"},
            "sequence": [{"type": "template", "value_template": "{{ now() }}"}],
        },
    }

    async def lookup(user_id):
        assert user_id == "owner"
        freezer.tick(timedelta(seconds=10))
        return SimpleNamespace(is_active=active)

    hass.auth.async_get_user = AsyncMock(side_effect=lookup)
    with pytest.raises(HomeAssistantError, match=message):
        await manager.async_schedule(
            entity,
            "workflow",
            {},
            SimpleNamespace(context=Context(user_id="owner")),
            function_tool=tool,
            execution_delay=timedelta(seconds=5),
        )
    hass.auth.async_get_user.assert_awaited_once()
    manager._store.async_save.assert_not_awaited()
    assert not manager._records


@pytest.mark.parametrize("failure", ["configuration", "ordinary", "uncertain"])
async def test_future_batch_stops_on_config_change_and_prioritizes_uncertain_effects(
    hass, freezer, monkeypatch, failure
):
    from custom_components.extended_openai_conversation_responses import tool_exchange
    from custom_components.extended_openai_conversation_responses.exceptions import (
        EffectOutcomeUnknown,
    )

    freezer.move_to("2026-12-02T22:00:00Z")
    hass.config.time_zone = "UTC"
    tool = _preset()
    name = tool["spec"]["name"]
    entity = _entity(hass)
    log = _chat_log(hass)
    original = current = {}

    async def prepare(*args, **kwargs):
        nonlocal current
        if failure == "configuration":
            current = {"revision": 2}
        return SimpleNamespace(effects=None)

    monkeypatch.setattr(tool_exchange, "async_prepare_native_plan", prepare)
    monkeypatch.setattr(tool_exchange, "current_configuration_data", lambda _: current)
    first = HomeAssistantError("first scheduling failure")
    second = EffectOutcomeUnknown() if failure == "uncertain" else OSError("second")
    entity._execute_function_tool.side_effect = [first, second]
    calls = [
        _call(
            str(hour),
            name,
            {
                **_TARGETED_ACTION,
                "timing": {"mode": "at", "local_time": f"2026-12-02T{hour}:30:00"},
            },
        )
        for hour in (22, 23)
    ]
    _retain_calls(log, calls)
    with pytest.raises(HomeAssistantError) as caught:
        await async_execute_tool_exchange(
            entity,
            log,
            calls,
            [tool],
            FunctionCallBudget(2),
            None,
            [],
            request_config_data=original,
            timing_specs={name: model_timing_spec(tool["spec"])},
            timing_zone="UTC",
        )
    if failure == "configuration":
        assert "configuration changed" in str(caught.value)
        entity._execute_function_tool.assert_not_awaited()
    else:
        assert caught.value is (second if failure == "uncertain" else first)
        assert entity._execute_function_tool.await_count == 2
    assert [row.tool_call_id for row in _results(log)] == ["22", "23"]
