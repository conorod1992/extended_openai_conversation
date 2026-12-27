"""Targeted native history and device context on Home Assistant itself."""

import asyncio
import csv
from datetime import timedelta
from io import StringIO
import json
from unittest.mock import Mock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
from sqlalchemy import select

from ci.ha_surface import translation_resources
from custom_components.extended_openai_conversation_responses import (
    prompt,
    recorder_state_history as history,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_EXPOSED_ENTITY_ATTRIBUTES,
    CONF_PROMPT,
    DEFAULT_EXPOSED_ENTITIES_CONTEXT_TEMPLATE,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    async_setup_ha_permissions,
    bind_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.helpers import (
    get_exposed_entities,
)
from custom_components.extended_openai_conversation_responses.native_read_scope import (
    native_read_scope,
)
from custom_components.extended_openai_conversation_responses.prompt_cache import (
    prompt_cache_context,
)
from homeassistant.auth.models import Group
from homeassistant.auth.permissions.const import CAT_ENTITIES, POLICY_READ
from homeassistant.auth.permissions.entities import ENTITY_ENTITY_IDS
from homeassistant.components import conversation, recorder
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.recorder.db_schema import EventData, Events, EventTypes
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.components.recorder.util import session_scope
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
    translation,
)
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from tests_real_ha.recorder_queries import (
    ENTITY_LIST as _ENTITY_LIST,
    GARAGE as _GARAGE,
    commit_recorder as _commit,
    read_history as _read,
)

@pytest.fixture
def hass_config_dir(hass_config_dir, disable_translations_once):
    """Disable the shared translation cache before the HA fixture constructs it."""
    return hass_config_dir


async def _start_recorder(hass, config=None):
    await history.async_setup_recorder_pauses(hass)
    assert await async_setup_component(
        hass, "recorder", {"recorder": {"auto_purge": False, **(config or {})}}
    )
    await hass.async_start()
    instance = recorder.get_instance(hass)
    await _commit(hass, instance)
    async_expose_entity(hass, conversation.DOMAIN, _GARAGE, True)
    return instance


@pytest.mark.parametrize("withdraw", ["projection", "next_turn"])
async def test_history_visibility_rechecked_at_sdk_boundary(
    hass, freezer, monkeypatch, withdraw
):
    from custom_components.extended_openai_conversation_responses import model_tool_results
    from custom_components.extended_openai_conversation_responses.built_in_functions import (
        BUILT_IN_FUNCTION_PRESETS,
    )
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
    )

    name = "get_time_in_state"
    tool = next(item["tool"] for item in BUILT_IN_FUNCTION_PRESETS if item["implementation"] == name)
    agent = await _agent(hass, functions=[tool])
    await hass.async_start()
    hass.states.async_set(_GARAGE, "on")
    async_expose_entity(hass, conversation.DOMAIN, _GARAGE, True)
    start = dt_util.utcnow() + timedelta(seconds=1)
    end = start + timedelta(minutes=1)
    freezer.move_to(end + timedelta(seconds=1))
    args = {
        "entity_id": _GARAGE, "state": "on",
        "start_time": start.isoformat(), "end_time": end.isoformat(),
    }
    wire = _install_wire(monkeypatch, agent, [
        _chat_sse_tool_call(name=name, arguments=args),
        _chat_sse_text("One minute."), _chat_sse_text("No more data."),
    ])
    original = model_tool_results.project_tool_result_with_size
    projected = []

    async def project(content, **kwargs):
        result = await original(content, **kwargs)
        if content.tool_name == name and not projected:
            projected.append(model_tool_results.serialize_model_tool_result(result[0]))
            if withdraw == "projection":
                async_expose_entity(hass, conversation.DOMAIN, _GARAGE, False)
        return result

    monkeypatch.setattr(model_tool_results, "project_tool_result_with_size", project)
    result = await _say(hass, agent, "How long was the garage open?")
    assert "observed_seconds_in_state" in projected[0]
    if withdraw == "projection":
        assert result.response.error_code
        assert len(wire.requests) == 1
        return
    assert "observed_seconds_in_state" in str(wire.requests[1]["body"])
    async_expose_entity(hass, conversation.DOMAIN, _GARAGE, False)
    await _say(hass, agent, "And the previous hour?", result.conversation_id)
    body = str(wire.requests[2]["body"])
    assert "observed_seconds_in_state" not in body
    assert "Result withheld" in body


@pytest.mark.parametrize("before_sql", [True, False])
async def test_recorder_withholds_completed_read_after_unexpose(
    hass, freezer, monkeypatch, before_sql
):
    freezer.move_to("2026-11-02T12:00:00Z")
    instance = await _start_recorder(hass)
    hass.states.async_set(_GARAGE, "on")
    start = dt_util.utcnow() + timedelta(seconds=1)
    end = start + timedelta(minutes=1)
    freezer.move_to(end + timedelta(seconds=1))
    original = type(instance).async_add_executor_job
    observed = []

    async def read(self, fn, *args, **kwargs):
        if fn is not history._read_evidence:
            return await original(self, fn, *args, **kwargs)
        if before_sql:
            async_expose_entity(hass, conversation.DOMAIN, _GARAGE, False)
        result = await original(self, fn, *args, **kwargs)
        observed.append(result["observed_seconds_in_state"])
        if not before_sql:
            async_expose_entity(hass, conversation.DOMAIN, _GARAGE, False)
        return result

    monkeypatch.setattr(type(instance), "async_add_executor_job", read)
    with pytest.raises(EntityNotExposed):
        await _read(hass, "get_time_in_state", start, end)
    assert observed == [60]


@pytest.mark.parametrize("scenario", ["carried", "missing", "unavailable"])
async def test_real_recorder_full_day_with_a_carried_state_or_a_gap(
    hass, freezer, scenario
):
    freezer.move_to("2026-11-01T22:00:00Z")
    await _start_recorder(hass)
    start = dt_util.utcnow() + timedelta(hours=2)
    end = start + timedelta(days=1)
    freezer.move_to(start - timedelta(hours=1))
    if scenario != "missing":
        hass.states.async_set(_GARAGE, "on")
    if scenario == "unavailable":
        freezer.move_to(start + timedelta(hours=4))
        hass.states.async_set(_GARAGE, "unavailable")
    if scenario != "carried":
        freezer.move_to(start + timedelta(hours=8))
        hass.states.async_set(_GARAGE, "on")
    freezer.move_to(end + timedelta(seconds=1))

    duration = await _read(hass, "get_time_in_state", start, end)
    presence = await _read(hass, "state_occurred_within_range", start, end)
    entries = await _read(hass, "count_state_entries", start, end)
    last = await _read(hass, "get_last_state_change", start, end)
    expected_hours = {"carried": 24, "missing": 16, "unavailable": 20}[scenario]
    assert duration["observed_seconds_in_state"] == expected_hours * 3600, duration
    assert presence["occurred"] is True
    assert entries["observed_count"] == 0
    assert entries["coverage"]["status"] == (
        "complete" if scenario == "carried" else "partial"
    )
    assert last["change"] is None
    assert last["change_status"] == ("none" if scenario == "carried" else "unknown")


async def test_actual_recorder_boundary_updates_truncation_and_raw_timeline(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-11-01T22:00:00Z")
    await _start_recorder(hass)
    start = dt_util.utcnow() + timedelta(minutes=10)
    end = start + timedelta(minutes=10)
    freezer.move_to(start - timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "off")
    freezer.move_to(start)
    hass.states.async_set(_GARAGE, "on")
    freezer.move_to(start + timedelta(seconds=5))
    hass.states.async_set(_GARAGE, "on", {"test_value": 1})
    freezer.move_to(start + timedelta(seconds=10))
    hass.states.async_set(_GARAGE, "on", {"test_value": 1}, force_update=True)
    freezer.move_to(end)
    hass.states.async_set(_GARAGE, "off")
    freezer.move_to(end + timedelta(seconds=1))
    last = await _read(hass, "get_last_state_change", start, end)
    assert last["change_status"] == "confirmed", last
    assert last["change"] == {
        "time": start.isoformat(),
        "previous_state": "off",
        "new_state": "on",
    }
    assert (await _read(hass, "get_time_in_state", start, end))[
        "observed_seconds_in_state"
    ] == 600
    assert (await _read(hass, "count_state_entries", start, end))["observed_count"] == 1
    assert (await _read(hass, "state_occurred_within_range", start, end, "off"))[
        "occurred"
    ] is False

    raw = await NativeFunction().get_history(
        hass,
        {},
        {
            "entity_ids": [_GARAGE],
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "include_start_time_state": False,
            "significant_changes_only": False,
            "minimal_response": False,
            "no_attributes": False,
        },
        None,
        _ENTITY_LIST,
    )
    assert [row["state"] for row in raw[0]] == ["on", "on"]
    assert [row["attributes"]["test_value"] for row in raw[0]] == [1, 1]

    with monkeypatch.context() as patch:
        patch.setattr(history, "MAX_STATE_HISTORY_ROWS", 2)
        last = await _read(hass, "get_last_state_change", start, end)
    assert last["change_status"] == "latest_observed"
    assert last["coverage"]["issues"] == ["row_limit"]
    assert last["coverage"]["observed_seconds"] == 5

    # A bounded run read can fail while a committed target observation remains.
    monkeypatch.setattr(history, "_MAX_COVERAGE_ROWS", 0)
    observed = await _read(hass, "state_occurred_within_range", start, end)
    assert observed["occurred"] is True
    assert observed["coverage"]["issues"] == ["coverage_limit"]


async def test_recorder_commit_barrier_and_unverified_tail(hass, freezer, monkeypatch):
    freezer.move_to("2026-11-01T22:00:00Z")
    instance = await _start_recorder(hass, {"commit_interval": 60})
    start = dt_util.utcnow() + timedelta(minutes=1)
    freezer.move_to(start - timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "off")
    await _commit(hass, instance)
    freezer.move_to(start + timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "on")
    end = dt_util.utcnow() + timedelta(seconds=2)
    freezer.move_to(end + timedelta(seconds=1))
    queue_task = instance.queue_task
    with monkeypatch.context() as patch:
        patch.setattr(history, "_COMMIT_TIMEOUT_SECONDS", 0)
        patch.setattr(
            instance,
            "queue_task",
            lambda task: (
                None if isinstance(task, SynchronizeTask) else queue_task(task)
            ),
        )
        unverified = await _read(
            hass, "state_occurred_within_range", start, end, "other_raw_state"
        )
    assert unverified["occurred"] is None, unverified
    assert "unverified_tail" in unverified["coverage"]["issues"]
    committed = await _read(hass, "state_occurred_within_range", start, end)
    assert committed["occurred"] is True
    assert committed["coverage"]["status"] == "complete"
    absent = await _read(
        hass, "state_occurred_within_range", start, end, "other_raw_state"
    )
    assert absent["occurred"] is False


async def test_recorder_pause_and_reenable_cannot_invent_a_transition(hass, freezer):
    freezer.move_to("2026-11-01T22:00:00Z")
    instance = await _start_recorder(hass, {"commit_interval": 0})
    start = dt_util.utcnow() + timedelta(minutes=1)
    freezer.move_to(start - timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "off")
    await instance.async_block_till_done()
    freezer.move_to(start + timedelta(minutes=1))
    await hass.services.async_call("recorder", "disable", blocking=True)
    freezer.move_to(start + timedelta(minutes=2))
    hass.states.async_set(_GARAGE, "on")
    await instance.async_block_till_done()
    paused = await _read(hass, "state_occurred_within_range", start, dt_util.utcnow())
    assert paused["occurred"] is None
    freezer.move_to(start + timedelta(minutes=3))
    await hass.services.async_call("recorder", "enable", blocking=True)
    freezer.move_to(start + timedelta(minutes=4))
    hass.states.async_set(_GARAGE, "on", {"test_value": 1})
    freezer.move_to(start + timedelta(minutes=5))
    head = await _read(hass, "count_state_entries", start, dt_util.utcnow())
    assert head["observed_count"] == 0
    assert "recording_interrupted" in head["coverage"]["issues"], head
    assert (await _read(hass, "state_occurred_within_range", start, dt_util.utcnow()))[
        "occurred"
    ] is True


async def test_real_entity_purge_removes_the_carried_baseline(hass, freezer):
    freezer.move_to("2026-11-01T22:00:00Z")
    instance = await _start_recorder(hass)
    start = dt_util.utcnow() + timedelta(days=1)
    freezer.move_to(start - timedelta(hours=1))
    hass.states.async_set(_GARAGE, "on")
    freezer.move_to(start + timedelta(hours=6))
    hass.states.async_set(_GARAGE, "on", {"test_value": 1})
    end = start + timedelta(days=1)
    freezer.move_to(end + timedelta(seconds=1))
    complete = await _read(hass, "get_time_in_state", start, end)
    assert complete["observed_seconds_in_state"] == 86400
    await hass.services.async_call(
        "recorder",
        "purge_entities",
        {"entity_id": _GARAGE, "keep_days": 1},
        blocking=True,
    )
    await instance.async_block_till_done()
    purged = await _read(hass, "get_time_in_state", start, end)
    assert purged["observed_seconds_in_state"] == 18 * 3600, purged
    assert purged["coverage"]["status"] == "partial"
    assert "missing_baseline" in purged["coverage"]["issues"]
    count = await _read(hass, "count_state_entries", start, end)
    assert count["observed_count"] == 0
    assert count["coverage"]["status"] == "partial"


async def test_rejected_recorder_controls_preserve_live_and_retained_coverage(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-11-01T22:00:00Z")
    instance = await _start_recorder(hass)
    user = MockUser(
        is_owner=False, groups=[Group(id="recorder-reader", name="Reader", policy={})]
    )
    user.add_to_hass(hass)
    start = dt_util.utcnow() + timedelta(minutes=1)
    end = start + timedelta(seconds=80)
    freezer.move_to(start - timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "off")
    for service, offset in (("disable", 20), ("enable", 30)):
        freezer.move_to(start + timedelta(seconds=offset))
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                "recorder", service, blocking=True, context=Context(user_id=user.id)
            )
        assert instance.enabled and instance.recording
    change_time = start + timedelta(seconds=40)
    freezer.move_to(change_time)
    hass.states.async_set(_GARAGE, "on")
    freezer.move_to(end + timedelta(seconds=1))
    await _commit(hass, instance)

    def saved_attempts():
        with session_scope(session=instance.get_session(), read_only=True) as session:
            return session.scalars(
                select(Events.time_fired_ts)
                .join(EventData, Events.data_id == EventData.data_id)
                .join(EventTypes, Events.event_type_id == EventTypes.event_type_id)
                .where(
                    EventTypes.event_type == EVENT_CALL_SERVICE,
                    EventData.shared_data.contains('"domain":"recorder"'),
                    Events.time_fired_ts >= start.timestamp(),
                    Events.time_fired_ts < end.timestamp(),
                )
                .order_by(Events.time_fired_ts)
            ).all()

    assert await instance.async_add_executor_job(saved_attempts) == [
        (start + timedelta(seconds=offset)).timestamp() for offset in (20, 30)
    ]

    async def read_all():
        return [
            await _read(hass, "get_time_in_state", start, end),
            await _read(hass, "count_state_entries", start, end),
            await _read(hass, "get_last_state_change", start, end),
            await _read(hass, "state_occurred_within_range", start, end, "never_seen"),
        ]

    live = await read_all()
    assert all(
        item["coverage"] == {"status": "complete", "observed_seconds": 80, "issues": []}
        for item in live
    )
    assert live[0]["observed_seconds_in_state"] == 40
    assert live[1]["observed_count"] == 1
    assert live[2]["change_status"] == "confirmed"
    assert live[2]["change"]["time"] == change_time.isoformat()
    assert live[3]["occurred"] is False
    # A query with only retained evidence likewise sees both saved attempts.
    monkeypatch.delitem(hass.data, history._PAUSES_KEY)
    assert await read_all() == live


async def test_excluded_history_and_actual_assist_and_ha_read_boundaries(
    hass, freezer, monkeypatch
):
    freezer.move_to("2026-11-01T22:00:00Z")
    await _start_recorder(hass, {"exclude": {"entities": [_GARAGE]}})
    start = dt_util.utcnow() + timedelta(minutes=1)
    freezer.move_to(start - timedelta(seconds=1))
    hass.states.async_set(_GARAGE, "on")
    freezer.move_to(start + timedelta(minutes=1))
    result = await _read(hass, "state_occurred_within_range", start, dt_util.utcnow())
    assert result["occurred"] is None
    assert "excluded" in result["coverage"]["issues"]

    user = MockUser(
        is_owner=False,
        groups=[
            Group(
                id="history-reader",
                name="History reader",
                policy={
                    CAT_ENTITIES: {
                        ENTITY_ENTITY_IDS: {"sensor.other": {POLICY_READ: True}}
                    },
                },
            )
        ],
    )
    user.add_to_hass(hass)
    await async_setup_ha_permissions(hass)
    get_instance = Mock(wraps=recorder.get_instance)
    monkeypatch.setattr(history.recorder, "get_instance", get_instance)
    with (
        bind_active_ha_context(Context(user_id=user.id)),
        pytest.raises(EntityNotExposed),
    ):
        await _read(hass, "get_time_in_state", start, dt_util.utcnow())
    with native_read_scope(lambda: []), pytest.raises(EntityNotExposed):
        await _read(hass, "get_last_state_change", start, dt_util.utcnow())
    async_expose_entity(hass, conversation.DOMAIN, _GARAGE, False)
    with pytest.raises(EntityNotExposed):
        await _read(hass, "count_state_entries", start, dt_util.utcnow())
    get_instance.assert_not_called()


def _render_prompt(hass, options, exposed, **kwargs):
    return prompt.render_effective_prompt(
        hass,
        options,
        exposed_entities=exposed,
        current_device_id=None,
        user_input=None,
        skills=[],
        **kwargs,
    )


async def test_device_prompt_renders_live_floors_only_for_visible_areas(hass):
    floors = fr.async_get(hass)
    areas = ar.async_get(hass)
    entities = er.async_get(hass)
    ground = floors.async_create("Ground Floor")
    upper = floors.async_create('Upper Floor, "East"')
    private = floors.async_create("Private Floor")
    kitchen = areas.async_create("Kitchen")
    bedroom = areas.async_create("Bedroom")
    garage = areas.async_create("Garage")
    hidden = areas.async_create("Hidden Room", floor_id=private.floor_id)
    config_entry = MockConfigEntry(domain="floor_test")
    config_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("floor_test", "bedroom")}
    )
    dr.async_get(hass).async_update_device(device.id, area_id=bedroom.id)
    for name, area_id, device_id in (
        ("ceiling", kitchen.id, None),
        ("counter", kitchen.id, None),
        ("bedside", None, device.id),
        ("garage", garage.id, None),
        ("portable", None, None),
        ("guest_hidden", hidden.id, None),
        ("unexposed", hidden.id, None),
    ):
        entry = entities.async_get_or_create(
            "light", "floor_test", name, suggested_object_id=name, device_id=device_id
        )
        if area_id:
            entities.async_update_entity(entry.entity_id, area_id=area_id)
        hass.states.async_set(entry.entity_id, "on")
        async_expose_entity(
            hass, conversation.DOMAIN, entry.entity_id, name != "unexposed"
        )
    await hass.async_block_till_done()

    exposed = get_exposed_entities(hass)
    assert "light.unexposed" not in {row["entity_id"] for row in exposed}
    visible = [row for row in exposed if row["entity_id"] != "light.guest_hidden"]
    guest = GuestCapabilityPolicy(
        True, readable_entity_ids=frozenset(row["entity_id"] for row in visible)
    )
    options = {
        CONF_EXPOSED_ENTITIES_ENABLED: True,
        CONF_CURRENT_DATETIME_ENABLED: False,
        CONF_PROMPT: "Use the visible devices for this test.",
    }

    def render(config=options):
        return _render_prompt(hass, config, exposed, guest_policy=guest)

    def device_section(rendered):
        return next(s for s in rendered.sections if s.key == "exposed_entities_context")

    def rows(rendered):
        return list(csv.reader(StringIO(device_section(rendered).text)))

    before = render()
    before_cache = prompt_cache_context(before, options)
    assert before_cache is not None
    custom = {
        **options,
        CONF_PROMPT: "{{ exposed_entities | to_json }}",
        CONF_EXPOSED_ENTITIES_TEMPLATE: "{{ exposed_entities | to_json }}",
    }
    original_custom = render(custom)
    assert json.loads(device_section(original_custom).text) == visible
    legacy = {
        **options,
        CONF_EXPOSED_ENTITIES_TEMPLATE: DEFAULT_EXPOSED_ENTITIES_CONTEXT_TEMPLATE,
    }
    original_legacy = render(legacy)

    areas.async_update(kitchen.id, floor_id=ground.floor_id)
    areas.async_update(bedroom.id, floor_id=upper.floor_id)
    after = render()
    after_rows = rows(after)
    assert device_section(after).volatility == "volatile"
    assert prompt_cache_context(after, options) == before_cache
    assert [row for row in after_rows if row[0] != "floor_name"] == rows(before)
    assert [row for row in after_rows if row[0] == "floor_name"] == [
        ["floor_name", "Ground Floor"],
        ["floor_name", 'Upper Floor, "East"'],
    ]
    for label, floor in (
        ("Kitchen", "Ground Floor"),
        ("Bedroom", 'Upper Floor, "East"'),
    ):
        assert after_rows[after_rows.index(["area_name", label]) + 1] == [
            "floor_name",
            floor,
        ]
    assert "Hidden Room" not in after.text
    assert "Private Floor" not in after.text
    assert "light.portable" in after.text
    assert render(custom) == original_custom
    assert render(legacy) == original_legacy
    assert (
        "## Available Devices"
        not in render(
            {
                **options,
                CONF_EXPOSED_ENTITIES_ENABLED: False,
            }
        ).text
    )

    floors.async_update(upper.floor_id, name="First Floor")
    areas.async_update(kitchen.id, floor_id=upper.floor_id)
    renamed = render()
    assert rows(renamed).count(["floor_name", "First Floor"]) == 2
    assert "Ground Floor" not in renamed.text
    assert "Upper Floor" not in renamed.text
    assert prompt_cache_context(renamed, options) == before_cache

    floors.async_delete(upper.floor_id)
    await hass.async_block_till_done()
    assert rows(render()) == rows(before)
    assert render(custom) == original_custom


@pytest.mark.parametrize(
    "language,detected",
    [("en", "Detected"), ("de", "Erkannt")],
)
async def test_device_prompt_uses_real_cold_ha_translation_and_units(
    hass, language, detected
):
    resources = (await asyncio.to_thread(translation_resources))[language]
    missing = [component for component, present in resources.items() if not present]
    assert not missing, (
        f"Missing HA fixture prerequisite: compiled {language} translations for "
        f"{', '.join(missing)}. Use a Core build with compiled translations. "
        "Run test_missing_translations_preserve_raw_state_and_units separately "
        "to check the raw-state fallback."
    )
    hass.config.language = language
    components = {"binary_sensor", "sensor", "lock"}
    for component in components:
        hass.config.components.add(component)
    entry = er.async_get(hass).async_get_or_create(
        "sensor", "test", "temp", suggested_object_id="temp"
    )
    assert entry.entity_id == "sensor.temp"
    motion = "binary_sensor.motion"
    entities = {
        motion: ("on", {"device_class": "motion"}),
        "binary_sensor.bolt": ("on", {"device_class": "lock"}),
        "lock.front_door": ("on", {"device_class": "lock"}),
        "sensor.temp": (
            "70.20",
            {"unit_of_measurement": "°F", "device_class": "temperature"},
        ),
        "sensor.dead": ("unavailable", {"unit_of_measurement": "°F"}),
        "sensor.unknown": ("unknown", {"unit_of_measurement": "°F"}),
        "sensor.opaque": ("special_value", {}),
    }
    for entity_id, (value, attrs) in entities.items():
        hass.states.async_set(entity_id, value, attrs)
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    options = {
        CONF_EXPOSED_ENTITIES_ENABLED: True,
        CONF_CURRENT_DATETIME_ENABLED: False,
    }
    exposed = get_exposed_entities(hass)
    assert not translation.async_translations_loaded(hass, components)
    cold = _render_prompt(hass, options, exposed)
    assert f"on ({detected})" not in cold.text
    await prompt.async_prepare_exposed_entity_context(hass, options, exposed)
    assert translation.async_translations_loaded(hass, components)
    rendered = _render_prompt(hass, options, exposed)
    assert (
        Template("{{ state_translated('binary_sensor.motion') }}", hass).async_render()
        == detected
    )
    unlocked = Template(
        "{{ state_translated('binary_sensor.bolt') }}", hass
    ).async_render()
    assert (
        unlocked == "Unlocked"
        if language == "en"
        else unlocked not in {"on", "Unlocked"}
    )
    assert f"binary_sensor.motion,,on ({detected})," in rendered.text
    assert f"binary_sensor.bolt,,on ({unlocked})," in rendered.text
    assert "lock.front_door,,on," in rendered.text
    assert "sensor.temp,,70.20 °F," in rendered.text
    assert "sensor.dead,,unavailable," in rendered.text
    assert "sensor.unknown,,unknown," in rendered.text
    assert "sensor.opaque,,special_value," in rendered.text
    assert [entity["state"] for entity in exposed if entity["entity_id"] == motion] == [
        "on"
    ]
    assert [section for section in cold.sections if section.volatility == "stable"] == [
        section for section in rendered.sections if section.volatility == "stable"
    ]

    guest = GuestCapabilityPolicy(True, readable_entity_ids=frozenset({"sensor.temp"}))
    guest_prompt = _render_prompt(hass, options, exposed, guest_policy=guest)
    assert "70.20 °F" in guest_prompt.text
    assert motion not in guest_prompt.text
    options[CONF_EXPOSED_ENTITY_ATTRIBUTES] = {
        f"registry:{entry.id}": ["device_class", "unit_of_measurement"]
    }
    with_selected = _render_prompt(hass, options, exposed).text
    assert "70.20 °F" not in with_selected
    assert with_selected.count("°F") == 1
    assert "temperature" in with_selected
    custom = "{{ exposed_entities | selectattr('entity_id', 'eq', 'sensor.temp') | map(attribute='state') | first }}"
    options[CONF_EXPOSED_ENTITIES_TEMPLATE] = custom
    options[CONF_PROMPT] = (
        "Motion reports {{ exposed_entities | selectattr('entity_id', 'eq', 'binary_sensor.motion') | map(attribute='state') | first }}"
    )
    customised = _render_prompt(hass, options, exposed)
    assert "Motion reports on" in customised.text
    assert (
        next(
            section.text
            for section in customised.sections
            if section.key == "exposed_entities_context"
        )
        == "70.20"
    )
    options[CONF_EXPOSED_ENTITIES_ENABLED] = False
    assert not any(
        section.key == "exposed_entities_context"
        for section in _render_prompt(hass, options, exposed).sections
    )


@pytest.mark.parametrize("language", ["en", "de"])
async def test_missing_translations_preserve_raw_state_and_units(
    hass, monkeypatch, language
):
    """Exercise a real missing-resource build or simulate a failed cold load."""
    resources = await asyncio.to_thread(translation_resources)
    hass.config.language = language
    components = {"binary_sensor", "sensor", "lock"}
    for domain in components:
        hass.config.components.add(domain)
    for entity_id, value, attrs in (
        ("binary_sensor.motion", "on", {"device_class": "motion"}),
        ("lock.front_door", "locked", {}),
        ("sensor.temp", "22.50", {"unit_of_measurement": "°C"}),
        ("sensor.dead", "unavailable", {"unit_of_measurement": "°C"}),
    ):
        hass.states.async_set(entity_id, value, attrs)
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    # HA may fall back to English if only the selected locale is missing.
    use_real_loader = not any(
        resources[locale]["binary_sensor"] for locale in {"en", language}
    )
    load = translation.async_load_integrations
    calls = []

    async def cold_load(app, requested):
        calls.append(set(requested))
        if use_real_loader:
            return await load(app, requested)
        raise FileNotFoundError("missing translation fixture")

    monkeypatch.setattr(translation, "async_load_integrations", cold_load)
    options = {
        CONF_EXPOSED_ENTITIES_ENABLED: True,
        CONF_CURRENT_DATETIME_ENABLED: False,
    }
    exposed = get_exposed_entities(hass)
    assert not translation.async_translations_loaded(hass, components)
    await prompt.async_prepare_exposed_entity_context(hass, options, exposed)
    assert calls == [components]
    rendered = _render_prompt(hass, options, exposed).text
    assert "binary_sensor.motion,,on," in rendered
    assert "lock.front_door,,locked," in rendered
    assert "sensor.temp,,22.50 °C," in rendered
    assert "sensor.dead,,unavailable," in rendered
    guest = GuestCapabilityPolicy(True, readable_entity_ids=frozenset({"sensor.temp"}))
    limited = _render_prompt(hass, options, exposed, guest_policy=guest).text
    assert "22.50 °C" in limited and "binary_sensor.motion" not in limited


async def test_prompt_does_not_mix_old_readings_with_new_units(hass):
    """A state can change while HA loads translations for the device prompt."""
    sensor = "sensor.samples"
    missing = "sensor.no_reading"
    for entity_id, value in ((sensor, "25"), (missing, "NaN")):
        hass.states.async_set(entity_id, value, {"unit_of_measurement": "°C"})
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    options = {
        CONF_EXPOSED_ENTITIES_ENABLED: True,
        CONF_CURRENT_DATETIME_ENABLED: False,
    }
    snapshot = get_exposed_entities(hass)
    hass.states.async_set(sensor, "77", {"unit_of_measurement": "°F"})
    await prompt.async_prepare_exposed_entity_context(hass, options, snapshot)
    earlier = _render_prompt(hass, options, snapshot).text
    assert "sensor.samples,,25," in earlier
    assert "sensor.no_reading,,NaN," in earlier
    assert "°F" not in earlier
    fresh = _render_prompt(hass, options, get_exposed_entities(hass)).text
    assert "sensor.samples,,77 °F," in fresh
