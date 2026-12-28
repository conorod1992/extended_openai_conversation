"""Verify the statistics preset and light actions against genuine HA services."""

from __future__ import annotations

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.extended_openai_conversation_responses import (
    model_tool_results,
    native_action_plan,
    recorder_budget,
    statistics_report,
)
from custom_components.extended_openai_conversation_responses.built_in_functions import (
    built_in_function_catalog,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.native_action_plan import (
    async_prepare_native_plan,
)
from custom_components.extended_openai_conversation_responses.native_read_scope import (
    collect_history_reads,
    native_read_scope,
)
from homeassistant.components import conversation, recorder
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.light import ColorMode, LightEntity
from homeassistant.components.light.const import DATA_COMPONENT as LIGHT_COMPONENT
from homeassistant.components.recorder import statistics
from homeassistant.components.recorder.models.statistics import StatisticMeanType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests_real_ha.test_exact_action_timing import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    DATA_DELAYED_TOOL_MANAGER,
    DOMAIN,
    _converse,
    _install_wire,
    _timed_agent,
    _timing_light_action,
    _wire_formats,
    _wire_result,
)

_TEMP = "sensor.study_temperature"
_START = datetime(2026, 1, 7, tzinfo=UTC)
_REPORT = {
    "type": "native",
    "name": "get_statistics",
    "statistics_format": "measurements",
}


def _preset():
    return next(
        item["tool"]
        for item in built_in_function_catalog()
        if item["implementation"] == "get_statistics"
    )


async def _start(hass, tmp_path, zone="UTC"):
    await hass.config.async_set_time_zone(zone)
    assert await async_setup_component(
        hass,
        "recorder",
        {"recorder": {"db_url": f"sqlite:///{tmp_path / 'measured.db'}"}},
    )


def _seed(
    hass, key, readings, *, unit="°C", unit_class="temperature", total=False, live=None
):
    external = statistics.valid_statistic_id(key)
    if not external:
        hass.states.async_set(
            key, "20", {"unit_of_measurement": unit if live is None else live}
        )
        async_expose_entity(hass, conversation.DOMAIN, key, True)
    meta = {
        "statistic_id": key,
        "source": key.partition(":")[0] if external else "recorder",
        "name": "Private series label",
        "unit_of_measurement": unit,
        "unit_class": unit_class,
        "mean_type": StatisticMeanType.NONE if total else StatisticMeanType.ARITHMETIC,
        "has_sum": total,
    }
    rows = [
        {
            "start": start,
            **(
                {"sum": value, "state": value}
                if total
                else {"mean": value, "min": value - 1, "max": value + 1}
            ),
        }
        for start, value in readings
    ]
    add = (
        statistics.async_add_external_statistics
        if external
        else statistics.async_import_statistics
    )
    add(hass, meta, rows)


async def _read(
    hass, *ids, start=_START, end=_START + timedelta(days=1), config=None, **options
):
    keys = list(ids) or [_TEMP]
    return await NativeFunction().get_statistics(
        hass,
        config if config is not None else _REPORT,
        {
            "statistic_ids": keys,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            **options,
        },
        None,
        [{"entity_id": key} for key in keys],
    )


async def test_statistics_preset_reports_the_unit_and_actual_window(hass, tmp_path):
    await _start(hass, tmp_path)
    _seed(
        hass,
        _TEMP,
        [
            (_START + timedelta(hours=h), v)
            for h, v in [(3, 20), (11, 24), (24, 17), (25, 19)]
        ],
    )
    await recorder.get_instance(hass).async_block_till_done()
    preset = _preset()
    assert NativeFunction().validate_schema(preset["function"]) == _REPORT
    default = await _read(hass, config=preset["function"])
    series = default["series"][_TEMP]
    assert series["unit"] == "°C"
    assert series["status"] == "ok"
    assert series["types"] == ["mean"]
    assert [row["mean"] for row in series["rows"]] == [22]
    assert "Private series label" not in str(default)
    assert default["window"]["start"] == _START.isoformat()
    assert (
        default["window"]["end_exclusive"] == (_START + timedelta(days=1)).isoformat()
    )
    for period, values in (("hour", [68, 75.2]), ("day", [71.6])):
        data = await _read(
            hass, period=period, types=["mean"], units={"temperature": "°F"}
        )
        series = data["series"][_TEMP]
        assert series["unit"] == "°F"
        assert [row["mean"] for row in series["rows"]] == pytest.approx(values)
    requested = await _read(hass, types=["change"])
    series = requested["series"][_TEMP]
    assert series["status"] == "unsupported"
    assert series["unavailable_types"] == ["change"]
    assert "mean" in series["available_types"]
    assert series["rows"] == []
    legacy = await _read(hass, config={}, types=["mean"])
    assert [row["mean"] for row in legacy[_TEMP]] == [22, 18]
    assert all(set(row) == {"start", "end", "mean"} for row in legacy[_TEMP])
    exclusive = await _read(hass, config={}, types=["mean"], end_mode="exclusive")
    assert exclusive == {_TEMP: legacy[_TEMP][:1]}
    included = await _read(hass, end_mode="include_period")
    assert included["series"][_TEMP]["rows"] == legacy[_TEMP]
    assert (
        included["window"]["end_exclusive"] == (_START + timedelta(days=2)).isoformat()
    )


@pytest.mark.parametrize(
    ("period", "first", "stop", "hours"),
    [
        ("day", "2026-03-29", "2026-03-30", 23),
        ("day", "2026-10-25", "2026-10-26", 25),
        ("day", "2026-09-22", "2026-09-23", 24),
        ("week", "2026-03-23", "2026-03-30", 167),
        ("month", "2026-10-01", "2026-11-01", 745),
        ("year", "2025-01-01", "2026-01-01", 8760),
    ],
)
async def test_exclusive_period_selects_intersecting_local_buckets(
    hass, tmp_path, period, first, stop, hours
):
    zone = "Europe/Dublin"
    await _start(hass, tmp_path, zone)
    tz = ZoneInfo(zone)
    a = datetime.fromisoformat(first).replace(tzinfo=tz)
    b = datetime.fromisoformat(stop).replace(tzinfo=tz)
    end = b.astimezone(UTC)
    _seed(
        hass,
        _TEMP,
        [(a.astimezone(UTC), 12), (end - timedelta(hours=1), 16), (end, 29)],
    )
    await recorder.get_instance(hass).async_block_till_done()

    async def read(stop_at):
        return await _read(hass, start=a, end=stop_at, period=period, types=["mean"])

    for boundary in (
        b,
        end,
        end - timedelta(microseconds=1),
        end - timedelta(seconds=1),
    ):
        report = await read(boundary)
        assert report["window"]["time_zone"] == zone
        assert report["window"]["start"] == a.isoformat()
        assert report["window"]["end_exclusive"] == b.isoformat()
        (row,) = report["series"][_TEMP]["rows"]
        assert row["mean"] == 14
        assert row["end"] - row["start"] == hours * 3600
    partial = await read(end + timedelta(microseconds=1))
    assert [row["mean"] for row in partial["series"][_TEMP]["rows"]] == [14, 29]
    assert datetime.fromisoformat(partial["window"]["end_exclusive"]) > b
    if period != "year":
        hourly = await _read(hass, start=a, end=b, period="hour")
        assert [row["mean"] for row in hourly["series"][_TEMP]["rows"]] == [12, 16]


async def _install_kelvin_light(hass):
    calls = []

    class Light(LightEntity):
        _attr_is_on = True
        _attr_should_poll = False
        _attr_color_mode = ColorMode.COLOR_TEMP
        _attr_supported_color_modes = frozenset({ColorMode.COLOR_TEMP})
        _attr_min_color_temp_kelvin = 2000
        _attr_max_color_temp_kelvin = 6500
        _attr_color_temp_kelvin = 2700
        _attr_unique_id = "lit"
        _attr_name = "Lab fixture"

        async def async_turn_on(self, **kwargs):
            calls.append(kwargs)
            self.async_write_ha_state()

    assert await async_setup_component(hass, "light", {})
    light = Light()
    await hass.data[LIGHT_COMPONENT].async_add_entities([light])
    async_expose_entity(hass, conversation.DOMAIN, light.entity_id, True)
    return light, calls


async def test_real_light_accepts_kelvin_and_refuses_legacy_fields_before_dispatch(
    hass,
):
    light, calls = await _install_kelvin_light(hass)
    scope = [{"entity_id": light.entity_id}]
    native = NativeFunction()

    def action(**fields):
        return {
            "domain": "light",
            "service": "turn_on",
            "service_data": {"entity_id": [light.entity_id], **fields},
        }

    good = action(color_temp_kelvin=2500)
    with patch.object(
        type(hass.services), "async_call", wraps=hass.services.async_call
    ) as dispatch:
        for bad in (
            action(color_temp=400),
            action(color_temp=400, color_temp_kelvin=2500),
            action(kelvin=2500),
            {**action(color_temp=250), "service": "toggle"},
        ):
            with pytest.raises(HomeAssistantError, match="color_temp_kelvin"):
                await native.execute_service_single(hass, {}, bad, None, scope)
            with pytest.raises(HomeAssistantError, match="color_temp_kelvin"):
                await async_prepare_native_plan(
                    hass, "execute_service", {"list": [good, bad]}, None, scope
                )
            with pytest.raises(HomeAssistantError, match="color_temp_kelvin"):
                await native.async_authorize_scheduled_services(
                    hass, bad, None, scope, admission_checks=[], single=True
                )
        dispatch.assert_not_called()
    assert not calls
    assert (await native.execute_service_single(hass, {}, good, None, scope))["success"]
    assert len(calls) == 1 and calls[0]["color_temp_kelvin"] == 2500
    assert all(field not in calls[0] for field in ("kelvin", "color_temp"))

    custom = []

    async def color(call):
        custom.append(call.data["color_temp"])

    hass.services.async_register("example", "turn_on", color)
    other = {**action(color_temp=44), "domain": "example"}
    assert (await native.execute_service_single(hass, {}, other, None, scope))[
        "success"
    ]
    assert custom == [44]


async def test_mixed_measurements_do_not_borrow_units_or_defaults(hass, tmp_path):
    await _start(hass, tmp_path)
    second = "sensor.other_temperature"
    meter = "energy:meter"
    ratio = "sensor.ratio"
    custom = "sensor.inventory"
    absent = "energy:missing"
    _seed(hass, _TEMP, [(_START, 20)])
    _seed(hass, second, [(_START, 20)], live="°F")
    _seed(
        hass,
        meter,
        [
            (_START - timedelta(hours=1), 0.5),
            (_START, 2),
            (_START + timedelta(hours=1), 2),
        ],
        unit="kWh",
        unit_class="energy",
        total=True,
    )
    _seed(hass, ratio, [(_START, 0)], unit=None, unit_class="unitless")
    _seed(hass, custom, [(_START, 12)], unit="widgets", unit_class=None)
    await recorder.get_instance(hass).async_block_till_done()
    with collect_history_reads() as reads:
        report = await _read(
            hass, _TEMP, second, ratio, meter, custom, absent, _TEMP, period="hour"
        )
    assert reads == {_TEMP, second, ratio, custom}
    series = report["series"]
    assert set(series) == {_TEMP, second, ratio, custom, meter, absent}
    assert [series[k]["unit"] for k in (_TEMP, second, ratio, meter, custom)] == [
        "°C",
        "°F",
        None,
        "kWh",
        "widgets",
    ]
    assert [series[k]["rows"][0]["mean"] for k in (_TEMP, second, ratio, custom)] == [
        20,
        68,
        0,
        12,
    ]
    assert series[ratio]["unit_status"] == "unitless"
    assert series[ratio]["status"] == "ok"
    assert series[absent] == {
        "unit": None,
        "status": "metadata_unavailable",
        "rows": [],
    }
    assert series[meter]["types"] == ["change"]
    assert [row["change"] for row in series[meter]["rows"]] == [1.5, 0]
    assert "Private series label" not in str(report)
    converted = (
        await _read(
            hass,
            _TEMP,
            second,
            meter,
            units={"temperature": "°F", "energy": "Wh"},
            types=["mean", "change", "sum", "state"],
        )
    )["series"]
    for key in (_TEMP, second):
        assert converted[key]["unit"] == "°F"
        assert converted[key]["unavailable_types"] == ["change", "state", "sum"]
        assert converted[key]["rows"][0]["mean"] == 68
    assert converted[meter]["unit"] == "Wh"
    assert converted[meter]["unavailable_types"] == ["mean"]
    (row,) = converted[meter]["rows"]
    assert (row["sum"], row["change"], row["state"]) == (2000, 1500, 2000)
    missing = (await _read(hass, start=_START - timedelta(days=1), end=_START))[
        "series"
    ][_TEMP]
    assert missing["status"] == "no_data" and missing["rows"] == []
    reset = (await _read(hass, meter, types=["last_reset"], period="hour"))["series"][
        meter
    ]
    assert reset["status"] == "no_value"
    assert all(r.get("last_reset") is None for r in reset["rows"])
    with pytest.raises(HomeAssistantError, match="does not match"):
        await _read(hass, units={"energy": "Wh"})


async def test_read_budget_is_shared_by_statistics_groups_and_labels(
    hass, tmp_path, monkeypatch
):
    await _start(hass, tmp_path)
    second = "sensor.other_temperature"
    for key, live in ((_TEMP, "°C"), (second, "°F")):
        _seed(hass, key, [(_START, 20)], live=live)
    await recorder.get_instance(hass).async_block_till_done()
    # Pre-warm metadata to make the hourly limit sensitive to the second *value*.
    await _read(hass, _TEMP, second, period="hour")
    with monkeypatch.context() as m:
        m.setattr(recorder_budget, "MAX_RECORDER_ROWS", 1)
        for key in (_TEMP, second):
            assert (await _read(hass, key, period="day"))["series"][key][
                "status"
            ] == "ok"
        for period in ("hour", "day"):
            with pytest.raises(HomeAssistantError, match="safety budget"):
                await _read(hass, _TEMP, second, period=period)
    with monkeypatch.context() as m:
        m.setattr(recorder_budget, "MAX_RECORDER_RESULT_BYTES", 150)
        assert _TEMP in await _read(hass, config={}, types=["mean"])
        with pytest.raises(HomeAssistantError, match="safety budget"):
            await _read(hass, types=["mean"])


async def test_measurement_metadata_is_scoped_and_must_not_change(
    hass, tmp_path, monkeypatch
):
    await _start(hass, tmp_path)
    _seed(hass, _TEMP, [(_START, 20)])
    _seed(hass, "sensor.hidden", [(_START, 1234)])
    await recorder.get_instance(hass).async_block_till_done()
    original = statistics.get_metadata_with_session
    scopes = []

    def changed(*args, statistic_ids, **kwargs):
        scopes.append(set(statistic_ids))
        result = original(*args, statistic_ids=statistic_ids, **kwargs)
        if len(scopes) == 2:
            key, meta = result[_TEMP]
            return {_TEMP: (key + 1, meta)}
        return result

    monkeypatch.setattr(statistics, "get_metadata_with_session", changed)
    with native_read_scope(lambda: [{"entity_id": _TEMP}]):
        with pytest.raises(EntityNotExposed):
            await _read(hass, _TEMP, "sensor.hidden")
        assert not scopes
        with pytest.raises(HomeAssistantError, match="changed during the read"):
            await _read(hass)
    assert scopes == [{_TEMP}, {_TEMP}]


@pytest.mark.parametrize("config", [_REPORT, {}], ids=["measurements", "legacy"])
async def test_statistics_recheck_scope_after_executor_and_before_release(
    hass, tmp_path, monkeypatch, config
):
    await _start(hass, tmp_path)
    _seed(hass, _TEMP, [(_START, 20)])
    instance = recorder.get_instance(hass)
    await instance.async_block_till_done()
    original = type(instance).async_add_executor_job
    calls = []

    async def read_then_hide(self, func, *args):
        result = await original(self, func, *args)
        if func in (
            statistics_report.bounded_measurements,
            recorder_budget.bounded_statistics,
        ):
            calls.append(result)
            async_expose_entity(hass, conversation.DOMAIN, _TEMP, False)
        return result

    monkeypatch.setattr(type(instance), "async_add_executor_job", read_then_hide)
    with collect_history_reads() as reads:
        with pytest.raises(EntityNotExposed):
            await _read(hass, config=config, types=["mean"])
        with pytest.raises(EntityNotExposed):
            await _read(hass, config=config, types=["mean"])
    assert not reads
    assert len(calls) == 1 and "mean" in str(calls[0])


@pytest.mark.parametrize("withdraw", ["projection", "next_turn"])
async def test_measurements_withheld_after_access_changes_at_sdk_boundary(
    hass, tmp_path, monkeypatch, withdraw
):
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say
    from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _chat_sse_tool_call

    await _start(hass, tmp_path)
    agent = await _agent(hass, functions=[_preset()])
    await hass.async_start()
    _seed(hass, _TEMP, [(_START, 20)])
    await recorder.get_instance(hass).async_block_till_done()
    name = "get_statistics"
    args = {
        "statistic_ids": [_TEMP],
        "start_time": _START.isoformat(),
        "end_time": (_START + timedelta(days=1)).isoformat(),
        "units": {"temperature": "°F"},
    }
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(name=name, arguments=args),
            _chat_sse_text("Done."),
            _chat_sse_text("No data."),
        ],
    )
    original = model_tool_results.project_tool_result_with_size
    projected = []

    async def project(content, **kwargs):
        result = await original(content, **kwargs)
        if content.tool_name == name and not projected:
            projected.append(model_tool_results.serialize_model_tool_result(result[0]))
            if withdraw == "projection":
                async_expose_entity(hass, conversation.DOMAIN, _TEMP, False)
        return result

    monkeypatch.setattr(model_tool_results, "project_tool_result_with_size", project)
    response = await _say(hass, agent, "How warm was the study on January 7?")
    assert (
        "end_exclusive" in projected[0]
        and "68" in projected[0]
        and "°F" in projected[0]
    )
    assert "Private series label" not in projected[0]
    if withdraw == "projection":
        assert response.response.error_code
        assert len(wire.requests) == 1
        return
    assert "end_exclusive" in str(wire.requests[1]["body"])
    async_expose_entity(hass, conversation.DOMAIN, _TEMP, False)
    await _say(hass, agent, "And the previous day?", response.conversation_id)
    body = str(wire.requests[2]["body"])
    assert "Result withheld" in body
    assert "end_exclusive" not in body


@pytest.mark.parametrize("api", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("scheduled", [False, True], ids=["now", "later"])
@pytest.mark.parametrize("correction", [False, True], ids=["stop", "correct"])
async def test_kelvin_feedback_precedes_dispatch_and_obeys_recovery(
    hass, monkeypatch, api, scheduled, correction
):
    await hass.config.async_set_time_zone("UTC")
    agent = await _timed_agent(hass, api, recovery=correction)
    light, calls = await _install_kelvin_light(hass)
    make, text, _ = _wire_formats(api)
    due = (
        (dt_util.utcnow() + timedelta(days=1))
        .replace(microsecond=0, tzinfo=None)
        .isoformat()
    )
    timing = {"mode": "at", "local_time": due} if scheduled else {"mode": "now"}

    def action(key, **values):
        return make(
            key,
            "execute_services",
            {
                "list": [_timing_light_action(light.entity_id, **values)],
                "timing": timing,
            },
        )

    wire = _install_wire(
        monkeypatch,
        agent,
        [
            action("retired", color_temp=400),
            action("corrected", color_temp_kelvin=2500),
            text("Accepted."),
        ],
    )
    result = await _converse(hass, agent, "Make the study light warmer.")
    records = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    if not correction:
        assert result.response.error_code
        assert len(wire.requests) == 1 and not calls and not records
        return
    feedback = _wire_result(api, wire.requests[1], "retired")["result"]
    assert feedback["reason"] == "correctable_tool_error"
    assert feedback["stage"] == "pre_dispatch_validation"
    assert "color_temp_kelvin" in feedback["error"]
    assert not result.response.error_code
    accepted = _wire_result(api, wire.requests[2], "corrected")
    if scheduled:
        (record,) = records.values()
        assert record.call_id == accepted["action_id"]
        assert record.arguments["list"][0]["service_data"]["color_temp_kelvin"] == 2500
        assert not calls
    else:
        assert accepted["result"][0]["success"]
        assert not records and len(calls) == 1 and calls[0]["color_temp_kelvin"] == 2500


@pytest.mark.parametrize("api", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("correction", [False, True], ids=["stop", "correct"])
async def test_statistics_unit_feedback_is_safe_and_correctable(
    hass, tmp_path, monkeypatch, api, correction
):
    await _start(hass, tmp_path)
    agent = await _timed_agent(
        hass, api, recovery=correction, additional_tools=[_preset()]
    )
    await hass.async_start()
    _seed(hass, _TEMP, [(_START, 20), (_START + timedelta(days=1), 40)])
    await recorder.get_instance(hass).async_block_till_done()
    make, text, _ = _wire_formats(api)

    def call(key, unit):
        return make(
            key,
            "get_statistics",
            {
                "statistic_ids": [_TEMP],
                "units": {"temperature": unit},
                "start_time": _START.isoformat(),
                "end_time": (_START + timedelta(days=1)).isoformat(),
            },
        )

    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call("badunit", "do-not-echo"),
            call("goodunit", "°F"),
            text("68 degrees Fahrenheit."),
        ],
    )
    with patch.object(
        statistics_report, "statistics_rows", wraps=statistics_report.statistics_rows
    ) as read:
        result = await _converse(hass, agent, "What was the study temperature?")
    if not correction:
        assert result.response.error_code and len(wire.requests) == 1
        read.assert_not_called()
        return
    read.assert_called_once()
    feedback = _wire_result(api, wire.requests[1], "badunit")["result"]
    assert feedback["stage"] == "pre_dispatch_validation"
    assert "unit classes" in feedback["error"]
    assert "do-not-echo" not in str(feedback)
    series = _wire_result(api, wire.requests[2], "goodunit")["result"]["series"][_TEMP]
    assert series["unit"] == "°F" and [v["mean"] for v in series["rows"]] == [68]


@pytest.mark.parametrize("api", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize("scheduled", [False, True], ids=["now", "later"])
@pytest.mark.parametrize("correction", [False, True], ids=["stop", "correct"])
async def test_failed_native_schema_validation_never_invites_another_call(
    hass, monkeypatch, api, scheduled, correction
):
    """Local validation failures cannot be fixed by changing the requested action."""
    await hass.config.async_set_time_zone("UTC")
    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    tool["spec"]["parameters"]["description"] = "Custom light configuration"
    agent = await _timed_agent(hass, api, recovery=correction, tool=tool)
    light, calls = await _install_kelvin_light(hass)
    make, text, _ = _wire_formats(api)
    due = (
        (dt_util.utcnow() + timedelta(days=1))
        .replace(microsecond=0, tzinfo=None)
        .isoformat()
    )
    timing = {"mode": "at", "local_time": due} if scheduled else {"mode": "now"}
    arguments = {
        "list": [_timing_light_action(light.entity_id, color_temp_kelvin=2700)],
        "timing": timing,
    }
    checks = []

    def interrupted(schema, instance, queries):
        checks.append(instance)
        raise HomeAssistantError("private worker detail")

    monkeypatch.setattr(native_action_plan, "match_native_schema_keys", interrupted)
    wire = _install_wire(
        monkeypatch,
        agent,
        [make("first", "execute_services", arguments), text("Made it warmer.")],
    )
    result = await _converse(hass, agent, "Make the study light warmer.")
    records = hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER]._records
    assert len(checks) == 1 and not records and not calls
    assert len(wire.requests) == 1 and result.response.error_code
    assert "private worker detail" not in str(result.response.as_dict())
