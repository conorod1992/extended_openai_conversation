"""Run the public examples through HA import, reload, Assist and provider serialization."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
import json
from pathlib import Path

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_CONF_FUNCTION_TOOLS,
    DEFAULT_WORKING_DIRECTORY,
    DOMAIN,
)
from homeassistant.components import calendar, conversation, todo, weather
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import UnitOfTemperature
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar, entity_registry as er
from homeassistant.setup import async_setup_component
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
    _tool_result_from_chat_request,
    _tool_result_from_responses_request,
)
from tests_real_ha.test_read_only_assistant import _manage, _offered, _reloaded, _say

pytestmark = pytest.mark.asyncio

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
RECIPES = EXAMPLES / "recipes"
MODES = ("chat_completions", "responses")
LOOKUP_FAILURE = "I couldn't retrieve the data from Home Assistant. Check for earlier changes before retrying."
ACTION_FAILURE = "The action may have taken effect. Check the result before retrying."
RANGE = {
    "window_start": "2026-03-29T00:00:00+00:00",
    "window_end": "2026-03-30T00:00:00+01:00",
}
SHOP = {"list_name": "groceries", "item_name": "Tea"}
CASES = {
    "estimate-energy": (
        "estimate_energy",
        {"watts": 1200, "minutes": 30},
        "script.eoai_energy_estimate",
    ),
    "shopping-list": ("add_shopping_item_once", SHOP, "todo.groceries"),
    "area-playlist": (
        "play_area_playlist",
        {"room": "kitchen"},
        "media_player.kitchen_ma",
    ),
    "calendar-window": ("family_calendar_window", RANGE, "calendar.family"),
    "daily-forecast": ("next_daily_forecast", {}, "weather.home"),
}


async def install(hass, admin, recipe, *, mode=MODES[0], preview=False, skills=False):
    loaders = (
        [
            deepcopy(
                next(
                    tool
                    for tool in DEFAULT_CONF_FUNCTION_TOOLS
                    if tool["spec"]["name"] == "load_skill"
                )
            )
        ]
        if skills
        else []
    )
    agent = await _agent(
        hass,
        mode,
        functions=loaders,
        skills=["weather_brief"] if skills else [],
        exposed_entities_enabled=False,
        max_function_calls_per_conversation=3,
    )
    source = await hass.async_add_executor_job(
        (RECIPES / f"{recipe}.yaml").read_text, "utf-8"
    )
    assert source.count("preview_only: true") == 1
    if not preview:
        source = source.replace("preview_only: true", "preview_only: false")
    current = await _manage(agent, admin, "get")
    result = await _manage(agent, admin, "validate_yaml", section="tools", yaml=source)
    assert result["valid"], result
    saved = await _manage(
        agent, admin, "save", section="tools", yaml=source, revision=current["revision"]
    )
    assert saved["functions"][-1]["spec"]["name"] == CASES[recipe][0], saved
    agent = await _reloaded(hass, agent.entry.entry_id)
    current = await _manage(agent, admin, "get")
    loaded = await _manage(
        agent,
        admin,
        "serialize",
        section="tools",
        name=CASES[recipe][0],
        revision=current["revision"],
    )
    assert yaml.safe_load(loaded["yaml"]) == yaml.safe_load(source)
    return agent


async def run(
    agent,
    admin,
    monkeypatch,
    recipe,
    *,
    arguments=None,
    mode=MODES[0],
    expect_error=False,
    expect_clarification=False,
):
    name, args, _ = CASES[recipe]
    chat = mode == MODES[0]
    call, text, decode = (
        (_chat_sse_tool_call, _chat_sse_text, _tool_result_from_chat_request)
        if chat
        else (
            _responses_sse_tool_call,
            _responses_sse_text,
            _tool_result_from_responses_request,
        )
    )
    args = args if arguments is None else arguments
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call(
                name=name, **({"arguments": args} if chat else {"tool_arguments": args})
            ),
            text("Example complete."),
        ],
    )
    answer = await _say(agent, "Try the selected example.", admin)
    assert name in _offered(wire.requests[0]["body"]["tools"])
    if expect_clarification:
        assert len(wire.requests) == 1
        assert answer.response.error_code is None
        assert answer.continue_conversation and answer.conversation_id
        assert _speech(answer) == (
            "I couldn't use those details. Please clarify your request."
        )
        return answer
    if expect_error:
        if answer.response.error_code:
            return answer
        result = decode(wire.requests[1]["body"])
        assert "error" in result or (
            isinstance(result.get("result"), dict)
            and result["result"].get("status") == "error"
        ), result
        return result
    assert _speech(answer) == "Example complete.", answer.response.as_dict()
    assert len(wire.requests) == 2
    result = decode(wire.requests[1]["body"])
    assert isinstance(result.get("result"), dict), result
    return result["result"]


def service(hass, action, calls, *, response=None, fail=False):
    domain, name = action.split(".")

    async def handle(call):
        calls.append((action, dict(call.data)))
        if fail:
            raise HomeAssistantError("Fixture service interrupted")
        return deepcopy(response)

    if response is not None:
        hass.services.async_register(
            domain, name, handle, supports_response=SupportsResponse.ONLY
        )
    else:
        hass.services.async_register(domain, name, handle)


def expose(hass, entity_id, state="on", **attributes):
    hass.states.async_set(entity_id, state, attributes)
    async_expose_entity(hass, "conversation", entity_id, True)


@pytest.mark.parametrize("recipe", CASES)
@pytest.mark.parametrize("mode", MODES)
async def test_default_preview_reports_the_exact_target_without_a_service(
    hass, hass_admin_user, monkeypatch, recipe, mode
):
    calls = []
    agent = await install(hass, hass_admin_user, recipe, mode=mode, preview=True)
    for service_name in (
        "todo.get_items",
        "todo.add_item",
        "music_assistant.play_media",
        "calendar.get_events",
        "weather.get_forecasts",
        "script.eoai_energy_estimate",
    ):
        service(hass, service_name, calls, response={})
    result = await run(agent, hass_admin_user, monkeypatch, recipe, mode=mode)
    assert result["status"] == "preview"
    assert result["target"] == CASES[recipe][2] and result["unverified"]
    assert calls == []
    await run(
        agent,
        hass_admin_user,
        monkeypatch,
        recipe,
        arguments={**CASES[recipe][1], "preview_only": False},
        mode=mode,
        expect_clarification=True,
    )
    assert calls == []


@pytest.mark.parametrize("mode", MODES)
async def test_native_script_fields_return_measurement(
    hass, hass_admin_user, monkeypatch, mode
):
    agent = await install(hass, hass_admin_user, "estimate-energy", mode=mode)
    source = await hass.async_add_executor_job(
        (RECIPES / "energy-script.yaml").read_text, "utf-8"
    )
    assert await async_setup_component(
        hass, "script", {"script": yaml.safe_load(source)}
    )
    await hass.async_block_till_done()
    entity_id = CASES["estimate-energy"][2]
    assert hass.states.get(entity_id)
    async_expose_entity(hass, "conversation", entity_id, False)
    await run(
        agent,
        hass_admin_user,
        monkeypatch,
        "estimate-energy",
        mode=mode,
        expect_error=True,
    )
    assert hass.states.get(entity_id).attributes.get("last_triggered") is None
    async_expose_entity(hass, "conversation", entity_id, True)
    result = await run(
        agent, hass_admin_user, monkeypatch, "estimate-energy", mode=mode
    )
    assert result == {"status": "estimate", "energy": 0.6, "unit": "kWh"}
    assert hass.states.get(entity_id).attributes.get("last_triggered") is not None


async def test_shopping_list_selection_and_duplicate_detection(
    hass, hass_admin_user, monkeypatch
):
    agent = await install(hass, hass_admin_user, "shopping-list")
    calls = []
    for entity in ("todo.hardware", "todo.groceries"):
        expose(hass, entity, "1")
    service(
        hass,
        "todo.get_items",
        calls,
        response={
            "todo.groceries": {
                "items": [{"summary": " tEA ", "status": "needs_action"}]
            },
            "todo.hardware": {
                "items": [{"summary": "Brush", "status": "needs_action"}]
            },
        },
    )
    service(hass, "todo.add_item", calls)
    assert (await run(agent, hass_admin_user, monkeypatch, "shopping-list")) == {
        "status": "already_listed",
        "target": "todo.groceries",
    }
    assert [action for action, data in calls] == ["todo.get_items"]
    assert (
        await run(
            agent,
            hass_admin_user,
            monkeypatch,
            "shopping-list",
            arguments={**SHOP, "list_name": "hardware"},
        )
    )["status"] == "submitted"
    assert [action for action, data in calls] == [
        "todo.get_items",
        "todo.get_items",
        "todo.add_item",
    ]
    assert (
        calls[-1][1]["item"] == "Tea" and "todo.hardware" in calls[-1][1]["entity_id"]
    )


async def test_area_routes_to_exact_player_and_refuses_a_moved_one(
    hass, hass_admin_user, monkeypatch
):
    agent = await install(hass, hass_admin_user, "area-playlist")
    calls = []
    service(hass, "music_assistant.play_media", calls)
    registry = er.async_get(hass)
    kitchen = ar.async_get(hass).async_create("Kitchen")
    study = ar.async_get(hass).async_create("Study")
    entity = registry.async_get_or_create(
        "media_player", "music_assistant", "fixture", suggested_object_id="kitchen_ma"
    )
    registry.async_update_entity(entity.entity_id, area_id=kitchen.id)
    expose(hass, entity.entity_id, "idle")
    assert (await run(agent, hass_admin_user, monkeypatch, "area-playlist"))[
        "status"
    ] == "submitted"
    assert len(calls) == 1 and entity.entity_id in calls[0][1]["entity_id"]
    assert calls[0][1]["media_type"] == "playlist" and calls[0][1]["enqueue"] == "play"
    registry.async_update_entity(entity.entity_id, area_id=study.id)
    assert (await run(agent, hass_admin_user, monkeypatch, "area-playlist"))[
        "status"
    ] == "check_player_and_area"
    assert len(calls) == 1


async def test_offset_window_preserves_all_day_dates_and_omits_private_fields(
    hass, hass_admin_user, monkeypatch
):
    agent = await install(hass, hass_admin_user, "calendar-window")
    calls = []
    expose(hass, "calendar.family", "off")
    items = [
        {
            "summary": "Long weekend",
            "start": "2026-03-28",
            "end": "2026-03-31",
            "description": "Private",
        },
        {
            "summary": "Tea",
            "start": "2026-03-29T09:00:00+01:00",
            "end": "2026-03-29T10:00:00+01:00",
            "location": "Private",
        },
    ]
    service(
        hass,
        "calendar.get_events",
        calls,
        response={"calendar.family": {"events": items}},
    )
    result = await run(agent, hass_admin_user, monkeypatch, "calendar-window")
    assert result == {
        "status": "ok",
        "events": [
            {
                "title": item["summary"],
                "start": item["start"],
                "end_exclusive": item["end"],
                "all_day": index == 0,
            }
            for index, item in enumerate(items)
        ],
    }
    assert (
        len(calls) == 1
        and calls[0][1]["start_date_time"] == RANGE["window_start"]
        and calls[0][1]["end_date_time"] == RANGE["window_end"]
    )


async def test_daily_temperature_and_unit(hass, hass_admin_user, monkeypatch):
    agent = await install(hass, hass_admin_user, "daily-forecast")
    calls = []
    expose(hass, "weather.home", "snowy", temperature_unit="°C")
    time = "2026-12-27T00:00:00+00:00"
    service(
        hass,
        "weather.get_forecasts",
        calls,
        response={
            "weather.home": {
                "forecast": [{"datetime": time, "temperature": 0, "templow": -7}]
            }
        },
    )
    result = await run(agent, hass_admin_user, monkeypatch, "daily-forecast")
    assert result == {
        "status": "ok",
        "datetime": time,
        "high": 0,
        "low": -7,
        "unit": "°C",
    }
    assert len(calls) == 1 and calls[0][1]["type"] == "daily"


@pytest.mark.parametrize("recipe", CASES)
async def test_missing_or_unexposed_target_has_no_effect(
    hass, hass_admin_user, monkeypatch, recipe
):
    calls = []
    agent = await install(hass, hass_admin_user, recipe)
    entity = CASES[recipe][2]
    action = {
        "shopping-list": "todo.get_items",
        "area-playlist": "music_assistant.play_media",
        "estimate-energy": "script.eoai_energy_estimate",
        "daily-forecast": "weather.get_forecasts",
        "calendar-window": "calendar.get_events",
    }[recipe]
    service(hass, action, calls, response={})
    if recipe == "area-playlist":
        assert (await run(agent, hass_admin_user, monkeypatch, recipe))[
            "status"
        ] == "check_player_and_area"
    else:
        await run(agent, hass_admin_user, monkeypatch, recipe, expect_error=True)
        hass.states.async_set(entity, "off")
        async_expose_entity(hass, "conversation", entity, False)
        await run(agent, hass_admin_user, monkeypatch, recipe, expect_error=True)
    assert calls == []


@pytest.mark.parametrize(
    "reply,expected",
    [
        ({}, "unavailable"),
        ({"status": "estimate", "energy": 1}, "unavailable"),
        ({"status": "estimate", "energy": True, "unit": "kWh"}, "unavailable"),
        (
            {
                "status": "estimate",
                "energy": 1,
                "unit": "kWh",
                "notes": "private notes",
            },
            "estimate",
        ),
    ],
)
async def test_check_script_result_before_reporting(
    hass, hass_admin_user, monkeypatch, reply, expected
):
    agent = await install(hass, hass_admin_user, "estimate-energy")
    calls = []
    target = CASES["estimate-energy"][2]
    expose(hass, target, "off")
    service(hass, target, calls, response=reply)
    result = await run(agent, hass_admin_user, monkeypatch, "estimate-energy")
    assert result["status"] == expected
    assert "private notes" not in json.dumps(result)
    assert (
        len(calls) == 1
        and calls[0][1]["watts"] == 1200
        and calls[0][1]["minutes"] == 30
    )


@pytest.mark.parametrize(
    "rows",
    [
        None,
        {},
        "invalid",
        [{"summary": "Tea"}],
        [{"status": "needs_action"}],
        [{"summary": None, "status": "needs_action"}],
        ["wrong"],
        [{"summary": "Tea", "status": "completed"}],
    ],
)
async def test_partial_list_never_triggers_an_add(
    hass, hass_admin_user, monkeypatch, rows
):
    agent = await install(hass, hass_admin_user, "shopping-list")
    calls = []
    expose(hass, "todo.groceries", "1")
    service(hass, "todo.get_items", calls, response={"todo.groceries": {"items": rows}})
    service(hass, "todo.add_item", calls)
    result = await run(agent, hass_admin_user, monkeypatch, "shopping-list")
    assert result == {"status": "list_unavailable"}
    assert [action for action, data in calls] == ["todo.get_items"]


@pytest.mark.parametrize("fail_at", ["todo.get_items", "todo.add_item"])
async def test_interrupted_list_operation_never_replays_the_add(
    hass, hass_admin_user, monkeypatch, fail_at
):
    agent = await install(hass, hass_admin_user, "shopping-list")
    calls = []
    expose(hass, "todo.groceries", "0")
    service(
        hass,
        "todo.get_items",
        calls,
        response={"todo.groceries": {"items": []}},
        fail=fail_at == "todo.get_items",
    )
    service(hass, "todo.add_item", calls, fail=fail_at == "todo.add_item")
    result = await run(
        agent, hass_admin_user, monkeypatch, "shopping-list", expect_error=True
    )
    assert result.response.error_code
    assert result.response.as_dict()["speech"]["plain"]["speech"] == (
        LOOKUP_FAILURE if fail_at == "todo.get_items" else ACTION_FAILURE
    )
    expected = ["todo.get_items"] + (
        ["todo.add_item"] if fail_at == "todo.add_item" else []
    )
    assert [action for action, data in calls] == expected


@pytest.mark.parametrize(
    "recipe,arguments",
    [
        ("shopping-list", {"item_name": "Tea"}),
        ("shopping-list", {"item_name": "Tea", "list_name": "todo.another"}),
        (
            "shopping-list",
            {"item_name": "Tea", "list_name": "groceries", "selected": "todo.another"},
        ),
        ("area-playlist", {"room": "media_player.study_ma"}),
        ("area-playlist", {"room": "study", "playlist": "unapproved"}),
        ("estimate-energy", {"watts": 0, "minutes": 2}),
        ("estimate-energy", {"watts": 100, "minutes": 2000}),
        (
            "estimate-energy",
            {"watts": 100, "minutes": 20, "selected": "script.another"},
        ),
        ("daily-forecast", {"selected": "weather.another"}),
        ("calendar-window", {**RANGE, "target": "calendar.work"}),
    ],
)
async def test_model_cannot_override_the_reviewed_mapping(
    hass, hass_admin_user, monkeypatch, recipe, arguments
):
    agent = await install(hass, hass_admin_user, recipe)
    calls = []
    for action in (
        "todo.get_items",
        "todo.add_item",
        "music_assistant.play_media",
        "calendar.get_events",
        "weather.get_forecasts",
        "script.eoai_energy_estimate",
    ):
        service(hass, action, calls, response={})
    for _, _, entity in CASES.values():
        expose(hass, entity)
    await run(
        agent,
        hass_admin_user,
        monkeypatch,
        recipe,
        arguments=arguments,
        expect_clarification=True,
    )
    assert not calls


async def test_shopping_empty_item(hass, hass_admin_user, monkeypatch):
    agent = await install(hass, hass_admin_user, "shopping-list")
    calls = []
    expose(hass, "todo.groceries", "0")
    service(hass, "todo.get_items", calls, response={"todo.groceries": {"items": []}})
    assert (
        await run(
            agent,
            hass_admin_user,
            monkeypatch,
            "shopping-list",
            arguments={**SHOP, "item_name": "   "},
        )
    ) == {"status": "invalid_item"}
    assert not calls


async def test_interrupted_player_does_not_retry(hass, hass_admin_user, monkeypatch):
    calls = []
    agent = await install(hass, hass_admin_user, "area-playlist")
    service(hass, "music_assistant.play_media", calls, fail=True)
    registry = er.async_get(hass)
    study = ar.async_get(hass).async_create("Study")
    entity = registry.async_get_or_create(
        "media_player",
        "music_assistant",
        "study-fixture",
        suggested_object_id="study_ma",
    )
    registry.async_update_entity(entity.entity_id, area_id=study.id)
    expose(hass, entity.entity_id, "idle")
    await run(
        agent,
        hass_admin_user,
        monkeypatch,
        "area-playlist",
        arguments={"room": "study"},
        expect_error=True,
    )
    assert len(calls) == 1 and entity.entity_id in calls[0][1]["entity_id"]


@pytest.mark.parametrize(
    "start,end",
    [
        ("2026-03-29", "2026-03-30"),
        ("2026-03-29T00:00:00", "2026-03-30T00:00:00+01:00"),
        ("2026-03-29T00:00:00Z", "2026-03-29T01:00:00+01:00"),
        ("wrong", "2026-03-30T00:00:00+00:00"),
        ("1970", "3000"),
        ("2026-03-29T00:00:00Z", "2026-04-15T00:00:00+01:00"),
    ],
)
async def test_calendar_rejects_an_ambiguous_or_unbounded_range(
    hass, hass_admin_user, monkeypatch, start, end
):
    agent = await install(hass, hass_admin_user, "calendar-window")
    calls = []
    expose(hass, "calendar.family", "off")
    service(
        hass, "calendar.get_events", calls, response={"calendar.family": {"events": []}}
    )
    result = await run(
        agent,
        hass_admin_user,
        monkeypatch,
        "calendar-window",
        arguments={"window_start": start, "window_end": end},
    )
    assert result == {"status": "check_range_and_offsets"}
    assert not calls


@pytest.mark.parametrize(
    "items,expected,count",
    [
        (None, "unavailable", 0),
        ({}, "unavailable", 0),
        ([], "ok", 0),
        ([{}], "partial", 0),
        (
            [
                {
                    "summary": "no offset",
                    "start": "2026-10-25T01:00:00",
                    "end": "2026-10-25T02:00:00",
                },
                {"summary": "Missing end", "start": "2026-10-25"},
                {
                    "summary": "Clocks back",
                    "start": "2026-10-25T01:10:00+01:00",
                    "end": "2026-10-25T01:10:00Z",
                },
            ],
            "partial",
            1,
        ),
        (
            [{"summary": "Team", "start": "2026-10-25", "end": "2026-10-26"}] * 11,
            "partial",
            10,
        ),
    ],
)
async def test_calendar_preserves_offsets_marks_partial_or_empty_results(
    hass, hass_admin_user, monkeypatch, items, expected, count
):
    agent = await install(hass, hass_admin_user, "calendar-window")
    calls = []
    expose(hass, "calendar.family", "off")
    service(
        hass,
        "calendar.get_events",
        calls,
        response={"calendar.family": {"events": items}},
    )
    result = await run(
        agent,
        hass_admin_user,
        monkeypatch,
        "calendar-window",
        arguments={
            "window_start": "2026-10-25T00:00:00+01:00",
            "window_end": "2026-10-26T00:00:00Z",
        },
    )
    assert result["status"] == expected and len(result.get("events", [])) == count
    assert len(calls) == 1


@pytest.mark.parametrize(
    "unit,rows,expected",
    [
        ("°C", [], "unavailable"),
        ("°F", None, "unavailable"),
        ("°C", [{}], "unavailable"),
        (None, [{"temperature": 0}], "missing_unit"),
        ("unknown", [{"temperature": 3}], "missing_unit"),
        ("°C", [{"temperature": True}], "unavailable"),
        ("°C", [{"temperature": "13"}], "unavailable"),
        ("°C", [{"datetime": "2026-03-29", "temperature": 0}], "partial"),
        ("°C", [{"datetime": "1970", "temperature": 0}], "unavailable"),
        ("°C", [{"datetime": "2026-03-29T04:30:00", "temperature": 6}], "unavailable"),
        ("°C", [{"datetime": "2026-02-29", "temperature": 6}], "unavailable"),
        ("°C", [{"datetime": None, "temperature": 0}], "unavailable"),
        ("°C", [{"temperature": 12, "templow": 14}], "partial"),
        ("°F", [{"temperature": 27, "templow": 0}], "ok"),
        ("K", [{"temperature": 273.15}], "partial"),
    ],
)
async def test_weather_never_invents_missing_units_or_extremes(
    hass, hass_admin_user, monkeypatch, unit, rows, expected
):
    agent = await install(hass, hass_admin_user, "daily-forecast")
    calls = []
    expose(hass, "weather.home", "cloudy", temperature_unit=unit)
    if rows:
        rows = [{"datetime": "2026-12-27T00:00:00+00:00", **row} for row in rows]
    service(
        hass,
        "weather.get_forecasts",
        calls,
        response={"weather.home": {"forecast": rows}},
    )
    result = await run(agent, hass_admin_user, monkeypatch, "daily-forecast")
    assert result["status"] == expected
    if expected == "ok":
        assert result["unit"] == unit and result["low"] == 0 and result["high"] == 27
    elif expected == "partial":
        assert "low" not in result and "high" not in result and result["unit"] == unit
    else:
        assert set(result) == {"status"}
    assert len(calls) == 1


@pytest.mark.parametrize("mode", MODES)
async def test_weather_skill_import_reload_and_paired_forecast(
    hass, hass_admin_user, monkeypatch, mode
):
    """The shipped Skill is discovered and passed to the actual SDK on demand."""
    filename = Path("skills") / "weather_brief" / "SKILL.md"
    target = Path(hass.config.config_dir) / DEFAULT_WORKING_DIRECTORY / filename

    def write_skill():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((EXAMPLES / filename).read_bytes())

    await hass.async_add_executor_job(write_skill)
    agent = await install(
        hass, hass_admin_user, "daily-forecast", mode=mode, skills=True
    )
    assert await hass.services.async_call(
        DOMAIN, "reload_skills", blocking=True, return_response=True
    ) == {"loaded_skills": 1}
    calls = []
    expose(hass, "weather.home", "snowy", temperature_unit="°F")
    when = "2026-12-27T00:00:00-05:00"
    service(
        hass,
        "weather.get_forecasts",
        calls,
        response={
            "weather.home": {
                "forecast": [
                    {
                        "datetime": when,
                        "temperature": 0,
                        "templow": -7,
                        "extra": "private note",
                    },
                    {
                        "datetime": "2026-12-28T00:00:00-05:00",
                        "temperature": 88,
                        "more": "private row",
                    },
                ]
            }
        },
    )
    chat = mode == MODES[0]
    call, text = (
        (_chat_sse_tool_call, _chat_sse_text)
        if chat
        else (_responses_sse_tool_call, _responses_sse_text)
    )
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            call("skill", "load_skill", {"name": "weather_brief", "file": "SKILL.md"}),
            call("forecast", "next_daily_forecast", {}),
            text("Zero to minus seven degrees Fahrenheit."),
        ],
    )
    answer = await _say(agent, "Read the weather brief.", hass_admin_user)
    assert _speech(answer) == "Zero to minus seven degrees Fahrenheit.", (
        answer.response.as_dict()
    )
    assert len(wire.requests) == 3 and len(calls) == 1
    before, skill, final = [step["body"] for step in wire.requests]
    assert {"load_skill", "next_daily_forecast"} <= set(_offered(before["tools"]))
    assert "weather_brief" in json.dumps(before)
    assert "Keep zero and negative values" not in json.dumps(before)
    assert "Keep zero and negative values" in json.dumps(skill)
    rows = final["messages"] if chat else final["input"]
    forecast = next(
        row
        for row in rows
        if row.get("tool_call_id" if chat else "call_id") == "forecast"
        and (row.get("role") == "tool" or row.get("type") == "function_call_output")
    )
    assert json.loads(forecast["content" if chat else "output"])["result"] == {
        "status": "ok",
        "datetime": when,
        "high": 0,
        "low": -7,
        "unit": "°F",
    }
    assert "private note" not in json.dumps(final) and "private row" not in json.dumps(
        final
    )


@pytest.mark.parametrize(
    ("recipe", "action"),
    [
        ("calendar-window", "calendar.get_events"),
        ("daily-forecast", "weather.get_forecasts"),
        ("estimate-energy", "script.eoai_energy_estimate"),
    ],
)
async def test_interrupted_response_is_not_a_success(
    hass, hass_admin_user, monkeypatch, recipe, action
):
    agent = await install(hass, hass_admin_user, recipe)
    calls = []
    expose(hass, CASES[recipe][2], "off")
    service(hass, action, calls, response={}, fail=True)
    result = await run(agent, hass_admin_user, monkeypatch, recipe, expect_error=True)
    assert result.response.error_code
    assert result.response.as_dict()["speech"]["plain"]["speech"] == (
        ACTION_FAILURE if recipe == "estimate-energy" else LOOKUP_FAILURE
    )
    assert [name for name, _ in calls] == [action]


async def test_returned_unit_tracks_live_entity_in_the_same_home(
    hass, hass_admin_user, monkeypatch
):
    agent = await install(hass, hass_admin_user, "daily-forecast")
    calls = []
    service(
        hass,
        "weather.get_forecasts",
        calls,
        response={
            "weather.home": {
                "forecast": [
                    {
                        "datetime": "2026-12-27T00:00:00Z",
                        "temperature": 12,
                        "templow": 0,
                    }
                ]
            }
        },
    )
    for unit in ["°C", "°F", None]:
        expose(hass, "weather.home", "cloudy", temperature_unit=unit)
        result = await run(agent, hass_admin_user, monkeypatch, "daily-forecast")
        if unit is None:
            assert result == {"status": "missing_unit"}
        else:
            assert result["unit"] == unit and result["low"] == 0
    assert len(calls) == 3


async def attach_native_entity(hass, domain, entity):
    """Use Core's registered entity handlers, including their response conversions."""
    assert await async_setup_component(hass, domain.DOMAIN, {})
    await hass.data[domain.DATA_COMPONENT].async_add_entities([entity])
    assert hass.states.get(entity.entity_id) is not None
    async_expose_entity(hass, conversation.DOMAIN, entity.entity_id, True)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "attempt", ["distinct", "repeat", "uncertain", "first_exists", "first_uncertain"]
)
async def test_native_list_in_one_assist_turn(
    hass, hass_admin_user, monkeypatch, mode, attempt
):
    """Three proposed items, each with a separate lookup and possible write."""
    from tests_stress.test_function_provider_wire_remaining import _multicall_reply

    agent = await install(hass, hass_admin_user, "shopping-list", mode=mode)
    saved = []
    interrupted = {"uncertain": "Milk", "first_uncertain": "Tea"}.get(attempt)

    class Groceries(todo.TodoListEntity):
        entity_id = "todo.groceries"
        _attr_should_poll = False
        _attr_unique_id = "food-list"
        _attr_name = "Groceries"
        _attr_supported_features = todo.TodoListEntityFeature.CREATE_TODO_ITEM

        async def async_create_todo_item(self, item):
            saved.append(item.summary)
            self._attr_todo_items = [
                *self.todo_items,
                replace(item, uid=str(len(saved))),
            ]
            self.async_write_ha_state()
            if item.summary == interrupted:
                # The actual change can precede a failure to acknowledge it.
                raise HomeAssistantError("Save interrupted")

    entity = Groceries()
    entity._attr_todo_items = []
    if attempt == "first_exists":
        entity._attr_todo_items.append(
            todo.TodoItem(
                summary=" tEa ", uid="old", status=todo.TodoItemStatus.NEEDS_ACTION
            )
        )
    await attach_native_entity(hass, todo, entity)
    items = ["Tea", "Milk", " tea " if attempt == "repeat" else "Apples"]
    name, _, target = CASES["shopping-list"]
    calls = [
        (f"call_food_{i}", name, {**SHOP, "item_name": item})
        for i, item in enumerate(items)
    ]
    text = _chat_sse_text if mode == MODES[0] else _responses_sse_text
    wire = _install_wire(
        monkeypatch, agent, [_multicall_reply(mode, calls), text("Check the list.")]
    )
    result = await _say(
        agent, "Add " + ", ".join(items) + " to the groceries list.", hass_admin_user
    )
    assert name in _offered(wire.requests[0]["body"]["tools"])
    if interrupted:
        assert saved == items[: items.index(interrupted) + 1]
        assert len(wire.requests) == 1
        assert result.response.error_code
        speech = result.response.as_dict()["speech"]["plain"]["speech"]
        prefix = (
            ""
            if attempt == "first_uncertain"
            else "Home Assistant accepted one command. "
        )
        assert speech == prefix + ACTION_FAILURE
        return
    assert _speech(result) == "Check the list."
    assert (
        saved
        == {
            "distinct": items,
            "repeat": ["Tea", "Milk"],
            "first_exists": ["Milk", "Apples"],
        }[attempt]
    )
    assert len(wire.requests) == 2
    body = wire.requests[1]["body"]
    outputs = (
        [
            (row["tool_call_id"], row["content"])
            for row in body["messages"]
            if row["role"] == "tool"
        ]
        if mode == MODES[0]
        else [
            (row["call_id"], row["output"])
            for row in body["input"]
            if row.get("type") == "function_call_output"
        ]
    )
    assert [call_id for call_id, _ in outputs] == [call_id for call_id, _, _ in calls]
    results = [json.loads(payload)["result"] for _, payload in outputs]
    assert all(value["target"] == target for value in results)
    assert [value["status"] for value in results] == {
        "distinct": ["submitted"] * 3,
        "repeat": ["submitted", "submitted", "already_listed"],
        "first_exists": ["already_listed", "submitted", "submitted"],
    }[attempt]


@pytest.mark.parametrize("mode", MODES)
async def test_native_calendar_spring_transition(
    hass, hass_admin_user, monkeypatch, mode
):
    agent = await install(hass, hass_admin_user, "calendar-window", mode=mode)
    seen = []

    class Events(calendar.CalendarEntity):
        entity_id = "calendar.family"
        _attr_should_poll = False
        _attr_name = "Family"
        _attr_unique_id = "family"

        @property
        def event(self):
            return None

        async def async_get_events(self, hass, start_date, end_date):
            seen.append((start_date.timestamp(), end_date.timestamp()))
            return [
                calendar.CalendarEvent(
                    date(2026, 3, 28),
                    date(2026, 3, 31),
                    "Weekend",
                    description="Personal",
                ),
                calendar.CalendarEvent(
                    datetime.fromisoformat("2026-03-29T09:00:00+01:00"),
                    datetime.fromisoformat("2026-03-29T10:00:00+01:00"),
                    "Tea",
                    location="Personal",
                ),
            ]

    await attach_native_entity(hass, calendar, Events())
    info = await run(agent, hass_admin_user, monkeypatch, "calendar-window", mode=mode)
    start, end = [
        datetime.fromisoformat(RANGE[key]).timestamp()
        for key in ("window_start", "window_end")
    ]
    assert seen == [(start, end)]
    assert end - start == 23 * 3600
    assert info == {
        "status": "ok",
        "events": [
            {
                "title": "Weekend",
                "all_day": True,
                "start": "2026-03-28",
                "end_exclusive": "2026-03-31",
            },
            {
                "title": "Tea",
                "all_day": False,
                "start": "2026-03-29T09:00:00+01:00",
                "end_exclusive": "2026-03-29T10:00:00+01:00",
            },
        ],
    }


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "native_unit,high,low",
    [(UnitOfTemperature.CELSIUS, 0, -7), (UnitOfTemperature.FAHRENHEIT, 32, 19.4)],
    ids=["native-celsius", "native-fahrenheit"],
)
async def test_native_daily_forecast_uses_display_unit(
    hass, hass_admin_user, monkeypatch, mode, native_unit, high, low
):
    """Older Core versions expose the display unit as an enum in the template."""
    agent = await install(hass, hass_admin_user, "daily-forecast", mode=mode)
    calls = []
    stamp = "2026-12-27T00:00:00+00:00"

    class Report(weather.WeatherEntity):
        entity_id = "weather.home"
        _attr_should_poll = False
        _attr_unique_id = "forecast"
        _attr_name = "Home"
        _attr_condition = "snowy"
        _attr_supported_features = weather.WeatherEntityFeature.FORECAST_DAILY
        _attr_native_temperature_unit = native_unit
        _attr_native_temperature = high

        async def async_forecast_daily(self):
            calls.append("daily")
            return [
                {"datetime": stamp, "native_temperature": high, "native_templow": low}
            ]

    await attach_native_entity(hass, weather, Report())
    info = await run(agent, hass_admin_user, monkeypatch, "daily-forecast", mode=mode)
    assert calls == ["daily"]
    assert hass.states.get("weather.home").attributes["temperature_unit"] == "°C"
    assert info == {
        "status": "ok",
        "datetime": stamp,
        "high": 0,
        "low": -7,
        "unit": "°C",
    }
