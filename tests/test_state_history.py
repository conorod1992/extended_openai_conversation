"""Wire contracts and interval semantics for the targeted Recorder tools."""

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
import math
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import OperationalError

from custom_components.extended_openai_conversation_responses import (
    recorder_state_history as history,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
    configured_function_tools_from_data,
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.built_in_functions import (
    built_in_function_catalog,
)
from custom_components.extended_openai_conversation_responses.exceptions import (
    EntityNotExposed,
)
from custom_components.extended_openai_conversation_responses.function_tool_policy import (
    is_integration_owned_read_only_tool,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from custom_components.extended_openai_conversation_responses.functions.security import (
    FunctionSecurity,
    classify_tool,
)
from custom_components.extended_openai_conversation_responses.native_read_scope import (
    native_read_scope,
)
from custom_components.extended_openai_conversation_responses.state_history_contract import (
    STATE_HISTORY_TOOLS,
    StateHistoryRequest,
    state_history_request,
)
from homeassistant.exceptions import HomeAssistantError

_ENTITY = "binary_sensor.garage"
_BASE = datetime(2026, 11, 1, tzinfo=UTC)
_START = _BASE.timestamp()
_ARGS = {
    "entity_id": _ENTITY,
    "state": "on",
    "start_time": _BASE.isoformat(),
    "end_time": (_BASE + timedelta(seconds=100)).isoformat(),
}
_SPAN = history.RecordingSpan(_START - 100, _START + 200)


def _row(id, at, state, old=None, changed=None):
    return history.StateRow(
        id, _START + at, state, old, None if changed is None else _START + changed
    )


def _result(name, rows=(), spans=(_SPAN,), **kwargs):
    return history._summarize(
        name, state_history_request(name, _ARGS), rows, spans, **kwargs
    )


@pytest.mark.parametrize(
    ("name", "key", "value"),
    [
        ("get_time_in_state", "observed_seconds_in_state", 100),
        ("get_last_state_change", "change_status", "none"),
        ("state_occurred_within_range", "occurred", True),
        ("count_state_entries", "observed_count", 0),
    ],
)
def test_unchanged_carried_in_state(name, key, value):
    result = _result(name, [_row(1, -60, "on")])
    assert result[key] == value
    assert result["coverage"] == {
        "status": "complete",
        "observed_seconds": 100,
        "issues": [],
    }


def test_first_observation_never_backfills_or_counts_as_an_entry():
    rows = [_row(1, 25, "on"), _row(2, 60, "off", 1)]
    assert _result("get_time_in_state", rows)["observed_seconds_in_state"] == 35
    assert _result("state_occurred_within_range", rows)["occurred"] is True
    count = _result("count_state_entries", rows)
    assert count["observed_count"] == 0
    assert count["coverage"] == {
        "status": "partial",
        "observed_seconds": 75,
        "issues": ["missing_baseline"],
    }
    assert _result("get_last_state_change", rows)["change_status"] == "unknown"


def test_attribute_update_uses_recorder_datetime_precision():
    changed = _START + 0.005
    raw = math.nextafter(changed, 0.0)
    assert raw != changed
    assert datetime.fromtimestamp(raw, UTC) == datetime.fromtimestamp(changed, UTC)
    request = StateHistoryRequest(
        _ENTITY,
        "on",
        _BASE + timedelta(milliseconds=3),
        _BASE + timedelta(milliseconds=13),
        False,
    )
    previous = history.StateRow(2, raw, "on", 1)
    update = _row(3, 0.010, "on", 2, changed=0.005)
    rows = [_row(1, 0.001, "off"), previous, update, _row(4, 0.015, "off", 3)]
    result = history._summarize("get_time_in_state", request, rows, [_SPAN])
    assert result["coverage"] == {
        "status": "complete",
        "observed_seconds": 0.010,
        "issues": [],
    }
    assert result["observed_seconds_in_state"] == 0.008
    last = history._summarize("get_last_state_change", request, rows, [_SPAN])
    assert last["change_status"] == "confirmed"

    # Even sub-microsecond differences can represent distinct datetimes.
    earlier = math.nextafter(math.nextafter(raw, 0.0), 0.0)
    assert datetime.fromtimestamp(earlier, UTC) != datetime.fromtimestamp(raw, UTC)
    assert not history.StateRow(3, update.time, "on", 2, earlier).follows(previous)
    assert not history.StateRow(3, update.time, "on", 2, math.inf).follows(previous)
    assert not _row(3, 0.010, "on", 1, changed=0.005).follows(previous)
    assert not _row(3, 0.010, "off", 2, changed=0.005).follows(previous)


def test_boundaries_and_same_state_rows():
    rows = [
        _row(1, -10, "off"),
        _row(2, 0, "on", 1),
        _row(3, 10, "on", 2, changed=0),
        _row(4, 20, "on", 3),  # Forced HA write advances last_changed.
        _row(5, 65, "off", 4),
        _row(6, 100, "on", 5),
    ]
    assert _result("get_time_in_state", rows)["observed_seconds_in_state"] == 65
    assert _result("count_state_entries", rows)["observed_count"] == 1
    last = _result("get_last_state_change", rows)
    assert last["change_status"] == "confirmed"
    assert last["change"] == {
        "time": _BASE.isoformat(),
        "previous_state": "off",
        "new_state": "on",
    }
    all_changes = history._summarize(
        "get_last_state_change",
        StateHistoryRequest(
            _ENTITY, None, _BASE, _BASE + timedelta(seconds=100), False
        ),
        rows,
        [_SPAN],
    )
    assert all_changes["change"]["new_state"] == "off"


def test_presence_is_tristate_and_start_point_needs_no_before_for_presence():
    stable_off = [_row(1, -1, "off")]
    first_off = [_row(1, 0, "off")]
    assert _result("state_occurred_within_range", stable_off)["occurred"] is False
    assert _result("state_occurred_within_range", first_off)["occurred"] is False
    assert _result("get_last_state_change", first_off)["change_status"] == "unknown"
    assert _result("state_occurred_within_range")["occurred"] is None
    assert (
        _result("state_occurred_within_range", [_row(1, 100, "on")])["occurred"] is None
    )
    assert (
        _result("state_occurred_within_range", [_row(1, 45, "on")], [])["occurred"]
        is True
    )


def test_presence_cannot_rule_out_a_state_at_an_unavailable_point():
    rows = [
        _row(1, -1, "off"),
        _row(2, 25, "unavailable", 1),
        _row(3, 25, "off", 2),
    ]
    result = _result("state_occurred_within_range", rows)
    assert result["occurred"] is None
    assert result["coverage"] == {
        "status": "partial",
        "observed_seconds": 100,
        "issues": ["unknown_or_unavailable"],
    }


@pytest.mark.parametrize("unusable", [None, "unknown", "unavailable"])
def test_unusable_state_leaves_an_explicit_gap(unusable):
    rows = [
        _row(1, -5, "off"),
        _row(2, 10, "on", 1),
        _row(3, 25, unusable, 2),
        _row(4, 60, "on", 3),
        _row(5, 70, "off", 4),
    ]
    assert _result("get_time_in_state", rows)["observed_seconds_in_state"] == 25
    assert _result("count_state_entries", rows)["observed_count"] == 1
    assert _result("state_occurred_within_range", rows)["occurred"] is True
    last = _result("get_last_state_change", rows)
    assert last["change_status"] == "latest_observed"
    assert last["change"]["time"] == (_BASE + timedelta(seconds=10)).isoformat()
    assert last["coverage"]["issues"] == ["unknown_or_unavailable"]


def test_earlier_gap_does_not_make_a_later_confirmed_transition_indefinite():
    rows = [_row(1, 20, "off"), _row(2, 30, "on", 1), _row(3, 40, "off", 2)]
    last = _result("get_last_state_change", rows)
    assert last["change_status"] == "confirmed"
    assert last["coverage"]["status"] == "partial"


def test_no_entry_at_restart_even_with_a_preceding_row_and_matching_recorder_link():
    spans = [
        history.RecordingSpan(_START - 50, _START + 20),
        history.RecordingSpan(_START + 60, _START + 200),
    ]
    rows = [_row(1, -9, "off"), _row(2, 70, "on", 1)]
    count = _result(
        "count_state_entries", rows, spans, issues={"outside_recorder_runs"}
    )
    assert count["observed_count"] == 0
    assert count["coverage"]["observed_seconds"] == 50
    assert _result("get_last_state_change", rows, spans)["change_status"] == "unknown"
    assert _result("state_occurred_within_range", rows, spans)["occurred"] is True
    assert _result("get_time_in_state", rows, spans)["observed_seconds_in_state"] == 30


def _at(offset):
    return _BASE + timedelta(seconds=offset)


class _Run(NamedTuple):
    start: datetime
    end: datetime | None
    closed_incorrect: bool


@pytest.mark.parametrize(
    "runs,markers,stopped,spans,issues",
    [
        ([], [], False, [], {"outside_recorder_runs"}),
        ([(_at(0), None, False)], [(100, "disable")], True, [(0, 100, None)], set()),
        (
            [(_at(0), None, False)],
            [(100, "disable"), (110, "enable")],
            False,
            [(0, 100, None), (110, 120, None)],
            set(),
        ),
        (
            [(_at(-30), None, False)],
            [(-30, "disable"), (0, "enable")],
            False,
            [(0, 120, None)],
            set(),
        ),
        (
            [(_at(0), None, False)],
            [(0, "disable")],
            True,
            [],
            {"recording_interrupted"},
        ),
        (
            [(_at(0), None, False)],
            [(0, "disable"), (100, "enable")],
            False,
            [(100, 120, None)],
            {"recording_interrupted"},
        ),
        (
            [(_at(-20), _at(20), True), (_at(40), _at(70), False)],
            [],
            False,
            [(-20, 20, "unclean_shutdown"), (40, 70, None)],
            {"outside_recorder_runs"},
        ),
        (
            [(_at(0), _at(45), False), (_at(30), None, False)],
            [],
            False,
            [],
            {"recorder_runs_unverified"},
        ),
        (
            [(_at(-20), None, False)],
            [(10, "disable"), (20, "disable"), (35, "enable")],
            False,
            [(-20, 10, None), (35, 120, None)],
            {"recording_interrupted"},
        ),
        (
            [(_at(-20), None, False)],
            [(35, "enable")],
            False,
            [(35, 120, None)],
            {"recording_interrupted"},
        ),
        (
            [(_at(-20), None, False)],
            [(35, "disable")],
            True,
            [(-20, 35, None)],
            {"recording_interrupted"},
        ),
        (
            [(_at(-20), None, False)],
            [],
            True,
            [],
            {"recording_interrupted"},
        ),
    ],
)
def test_recorder_run_and_pause_metadata(runs, markers, stopped, spans, issues):
    session = Mock()
    session.execute.return_value.all.return_value = [_Run(*run) for run in runs]
    snapshot = history.RecorderSnapshot(
        _at(120),
        True,
        stopped,
        False,
        tuple((_START + at, service) for at, service in markers),
    )
    expected = [
        history.RecordingSpan(_START + left, _START + right, issue)
        for left, right, issue in spans
    ]
    assert history._recording_spans(session, _BASE, _at(100), snapshot) == (
        expected,
        issues,
    )


def test_recorder_run_metadata_read_has_a_row_budget(monkeypatch):
    session = Mock()
    session.execute.return_value.all.return_value = [Mock(), Mock()]
    monkeypatch.setattr(history, "_MAX_COVERAGE_ROWS", 1)
    with pytest.raises(history._CoverageLimit):
        history._recording_spans(
            session,
            _BASE,
            _at(100),
            history.RecorderSnapshot(_at(120), True, False, False),
        )


def test_evicted_pause_boundaries_leave_coverage_unknown(monkeypatch):
    session = Mock()
    session.execute.return_value.all.return_value = [_Run(_at(-20), None, False)]
    monkeypatch.setattr(history, "_MAX_COVERAGE_ROWS", 2)
    snapshot = history.RecorderSnapshot(
        _at(120),
        True,
        False,
        False,
        ((_START + 1, "enable"), (_START + 10, "disable")),
        discarded_pause_through=_START,
    )
    assert history._recording_spans(session, _BASE, _at(100), snapshot) == (
        [],
        {"coverage_limit"},
    )


def test_unreadable_pause_history_cannot_establish_coverage():
    snapshot = history.RecorderSnapshot(
        _at(120), True, False, False, pause_history_available=False
    )
    assert history._recording_spans(Mock(), _BASE, _at(100), snapshot) == (
        [],
        {"pause_history_unavailable"},
    )


@pytest.mark.parametrize(
    "data",
    [
        {"markers": [[float("inf"), "disable"]]},
        {"markers": [[_START, "attempt"]]},
        {"markers": [_START]},
        {"markers": [], "discarded_through": True},
    ],
)
def test_invalid_retained_pause_history_is_rejected(data):
    with pytest.raises(history.StorageRepairRequired):
        history._RecorderPauses().restore(data)


def test_pause_journal_saves_only_observed_changes_and_retains_eviction_bound(
    monkeypatch,
):
    now = -10
    monkeypatch.setattr(history.dt_util, "utcnow", lambda: _at(now))
    store = Mock()
    instance = SimpleNamespace(enabled=True)
    pauses = history._RecorderPauses(markers=deque(maxlen=2), store=store)
    pauses.observe(instance)
    now = 0
    pauses.observe(instance)
    store.async_delay_save.assert_not_called()
    for at, enabled in [(1, False), (10, True), (11, False)]:
        now = at
        instance.enabled = enabled
        pauses.observe(instance)
    assert store.async_delay_save.call_count == 3
    payload = store.async_delay_save.call_args.args[0]()
    recovered = history._RecorderPauses()
    recovered.restore(payload)
    assert list(recovered.markers) == [
        (_START + 10, "enable"),
        (_START + 10, "disable"),
    ]
    assert recovered.discarded_through == _START


@pytest.mark.parametrize("data", [{"markers": "invalid"}, []])
async def test_bad_pause_store_is_unavailable_without_overwriting_it(
    hass, monkeypatch, data
):
    store = Mock(async_load=AsyncMock(return_value=data))
    constructor = Mock(return_value=store)
    monkeypatch.setattr(history, "_RecorderPauseStore", constructor)
    await history.async_setup_recorder_pauses(hass)
    await history.async_setup_recorder_pauses(hass)
    constructor.assert_called_once()
    pauses = hass.data[history._PAUSES_KEY]
    assert not pauses.available
    instance = SimpleNamespace(enabled=True)
    pauses.observe(instance)
    instance.enabled = False
    pauses.observe(instance)
    store.async_delay_save.assert_not_called()


def test_pause_sampler_bounds_transitions_and_resets_the_baseline_on_replacement(
    monkeypatch,
):
    now = -10
    monkeypatch.setattr(history.dt_util, "utcnow", lambda: _at(now))
    instance = SimpleNamespace(enabled=True)
    pauses = history._RecorderPauses()
    pauses.observe(instance)
    now = 5
    pauses.observe(instance)
    now = 20
    instance.enabled = False
    pauses.observe(instance)
    now = 30
    instance.enabled = True
    pauses.observe(instance)
    # A replacement Recorder has its own run and needs its own baseline.
    replacement = SimpleNamespace(enabled=False)
    now = 45
    pauses.observe(replacement)
    now = 55
    replacement.enabled = True
    pauses.observe(replacement)
    assert list(pauses.markers) == [
        (_START + 5, "disable"),
        (_START + 30, "enable"),
        (_START + 55, "enable"),
    ]


def test_future_window_has_an_unverified_tail_without_sql():
    instance = Mock()
    name = "state_occurred_within_range"
    result = history._read_evidence(
        instance,
        name,
        state_history_request(name, _ARGS),
        history.RecorderSnapshot(_at(-1), True, False, False),
    )
    assert result["occurred"] is None
    assert result["coverage"]["issues"] == ["unverified_tail"]
    instance.get_session.assert_not_called()


@pytest.mark.parametrize(
    "after", [_row(3, 110, "off"), _row(3, 110, "off", 2, changed=60)]
)
def test_lookahead_broken_link_or_attribute_update_refuses_unverified_tail(after):
    rows = [_row(1, -5, "off"), _row(2, 15, "on", 1), after]
    last = _result("get_last_state_change", rows)
    assert last["change_status"] == "latest_observed"
    assert last["coverage"] == {
        "status": "partial",
        "observed_seconds": 15,
        "issues": ["state_chain_gap"],
    }


@pytest.mark.parametrize("reason", ["unverified_tail", "unclean_shutdown"])
def test_unverified_recorder_end_preserves_observations_without_extending_them(reason):
    rows = [_row(1, -5, "off"), _row(2, 10, "on", 1), _row(3, 50, "on", 2, changed=10)]
    spans = [history.RecordingSpan(_START - 80, _START + 95, reason)]
    last = _result("get_last_state_change", rows, spans)
    assert last["change_status"] == "latest_observed"
    assert last["coverage"]["issues"] == [reason]
    assert _result("get_time_in_state", rows, spans)["observed_seconds_in_state"] == 40


def test_row_limit_keeps_the_observed_prefix_only():
    rows = [_row(1, -5, "off"), _row(2, 20, "on", 1), _row(3, 30, "off", 2)]
    last = _result("get_last_state_change", rows, truncated=True)
    assert last["change_status"] == "latest_observed"
    assert last["coverage"] == {
        "status": "partial",
        "observed_seconds": 30,
        "issues": ["row_limit"],
    }
    assert _result("count_state_entries", rows, truncated=True)["observed_count"] == 1


@pytest.mark.parametrize(
    ("start", "end", "elapsed"),
    [
        ("2026-03-29T00:00:00+00:00", "2026-03-30T00:00:00+01:00", 23 * 3600),
        ("2026-10-25T00:00:00+01:00", "2026-10-26T00:00:00+00:00", 25 * 3600),
    ],
)
def test_dst_uses_elapsed_time(start, end, elapsed):
    name = "get_time_in_state"
    request = state_history_request(
        name, {**_ARGS, "start_time": start, "end_time": end}
    )
    result = history._summarize(
        name,
        request,
        [history.StateRow(1, request.start.timestamp() - 10, "on", None)],
        [
            history.RecordingSpan(
                request.start.timestamp() - 100, request.end.timestamp() + 10
            )
        ],
    )
    assert result["observed_seconds_in_state"] == elapsed


@pytest.mark.parametrize(
    "overrides",
    [
        {"entity_id": ["binary_sensor.garage"]},
        {"state": 1},
        {"state": "a" * 256},
        {"start_time": "yesterday"},
        {"end_time": "1999-01-01T00:00:00Z"},
        {"end_time": "2026-12-03T00:00:00Z"},
    ],
)
def test_rejects_malformed_or_excessive_requests(overrides):
    with pytest.raises(HomeAssistantError):
        state_history_request("get_time_in_state", {**_ARGS, **overrides})


def test_last_change_bounded_default_and_partial_explicit_input(monkeypatch):
    monkeypatch.setattr(history.dt_util, "utcnow", lambda: _BASE)
    name = "get_last_state_change"
    request = state_history_request(name, {"entity_id": _ENTITY})
    assert request.start == _BASE - timedelta(days=7)
    assert request.end == _BASE
    assert history._summarize(name, request)["window"] == {
        "start_time": request.start.isoformat(),
        "end_time": _BASE.isoformat(),
        "defaulted": True,
    }
    with pytest.raises(HomeAssistantError, match="end_time"):
        state_history_request(
            name, {"entity_id": _ENTITY, "start_time": _BASE.isoformat()}
        )


@pytest.mark.parametrize("name", sorted(STATE_HISTORY_TOOLS))
async def test_live_scope_checked_before_asking_recorder(hass, monkeypatch, name):
    get_instance = Mock()
    monkeypatch.setattr(history.recorder, "get_instance", get_instance)
    with native_read_scope(lambda: []), pytest.raises(EntityNotExposed):
        await NativeFunction().execute(
            hass, {"name": name}, _ARGS, None, [{"entity_id": _ENTITY}]
        )
    get_instance.assert_not_called()


async def test_scope_revoked_during_commit_wait_prevents_sql(hass, monkeypatch):
    exposed = [{"entity_id": _ENTITY}]
    read = AsyncMock()
    hass.loop = asyncio.get_running_loop()

    def finish_commit(barrier):
        exposed.clear()
        barrier.future.set_result(None)

    instance = SimpleNamespace(
        recording=True,
        enabled=True,
        queue_task=finish_commit,
        async_add_executor_job=read,
    )
    monkeypatch.setattr(history.recorder, "get_instance", lambda _: instance)
    monkeypatch.setattr(history.recorder, "is_entity_recorded", lambda *_: True)
    with native_read_scope(lambda: exposed), pytest.raises(EntityNotExposed):
        await NativeFunction().execute(
            hass, {"name": "get_time_in_state"}, _ARGS, None, list(exposed)
        )
    read.assert_not_awaited()


@pytest.mark.parametrize("name", sorted(STATE_HISTORY_TOOLS))
@pytest.mark.parametrize("failed", [False, True])
async def test_scope_revoked_during_read_withholds_results(hass, monkeypatch, name, failed):
    exposed = [{"entity_id": _ENTITY}]

    async def read(*args):
        exposed.clear()
        if failed:
            raise OperationalError("read", {}, RuntimeError())
        return {"evidence": "withheld"}

    instance = SimpleNamespace(
        recording=False, enabled=True, async_add_executor_job=read
    )
    monkeypatch.setattr(history.recorder, "get_instance", lambda _: instance)
    monkeypatch.setattr(history.recorder, "is_entity_recorded", lambda *_: True)
    with native_read_scope(lambda: exposed), pytest.raises(EntityNotExposed):
        await NativeFunction().execute(
            hass, {"name": name}, _ARGS, None, list(exposed)
        )


@pytest.mark.parametrize(
    "name,key",
    [
        ("get_time_in_state", "observed_seconds_in_state"),
        ("count_state_entries", "observed_count"),
        ("state_occurred_within_range", "occurred"),
        ("get_last_state_change", "change"),
    ],
)
@pytest.mark.parametrize("missing_recorder", [False, True])
async def test_read_failure_returns_null_instead_of_zero(
    hass, monkeypatch, name, key, missing_recorder
):
    read = AsyncMock(side_effect=OperationalError("read", {}, RuntimeError()))
    get_instance = Mock(
        return_value=SimpleNamespace(
            recording=False, enabled=True, async_add_executor_job=read
        ),
        side_effect=KeyError if missing_recorder else None,
    )
    monkeypatch.setattr(history.recorder, "get_instance", get_instance)
    monkeypatch.setattr(history.recorder, "is_entity_recorded", lambda *_: True)
    result = await history.async_state_history(
        hass, name, state_history_request(name, _ARGS), Mock()
    )
    assert result[key] is None
    assert result["coverage"] == {
        "status": "failed",
        "observed_seconds": 0,
        "issues": ["recorder_unavailable" if missing_recorder else "read_failed"],
    }


@pytest.mark.usefixtures("hass")
def test_opt_in_presets_are_valid_read_only_and_keep_existing_history_schema():
    defaults = configured_function_tools_from_data(agent_config_defaults())
    assert not STATE_HISTORY_TOOLS.intersection(
        tool["function"].get("name") for tool in defaults
    )
    configured = [
        {
            "spec": {"name": "custom_duration"},
            "function": {"type": "native", "name": "get_time_in_state"},
        }
    ]
    presets = {
        item["implementation"]: item for item in built_in_function_catalog(configured)
    }
    assert presets["get_time_in_state"]["already_configured"] is True
    assert presets["get_last_state_change"]["already_configured"] is False
    for name in STATE_HISTORY_TOOLS:
        tool = presets[name]["tool"]
        assert validate_function_tools([tool])[0]["function"]["name"] == name
        assert classify_tool(tool) is FunctionSecurity.SAFE
        assert is_integration_owned_read_only_tool(tool)
    schema = presets["get_history"]["tool"]["spec"]["parameters"]
    assert schema["required"] == ["entity_ids"]
    assert set(schema["properties"]) == {
        "entity_ids",
        "start_time",
        "end_time",
        "include_start_time_state",
        "significant_changes_only",
        "minimal_response",
        "no_attributes",
    }


async def test_pause_event_before_recorder_setup_does_not_invent_a_gap(
    hass, monkeypatch
):
    store = Mock(async_load=AsyncMock(return_value=None))
    monkeypatch.setattr(history, "_RecorderPauseStore", Mock(return_value=store))
    monkeypatch.setattr(history.recorder, "get_instance", Mock(side_effect=KeyError))
    await history.async_setup_recorder_pauses(hass)
    observe = hass.bus.async_listen.call_args.args[1]
    observe(SimpleNamespace(data={"domain": "recorder", "service": "disable"}))
    history.recorder.get_instance.assert_called_once_with(hass)
    assert not hass.data[history._PAUSES_KEY].markers
    store.async_delay_save.assert_not_called()


def test_empty_interrupted_run_retains_both_gaps_only_inside_window():
    spans = [
        history.RecordingSpan(_START - 10, _START, "unclean_shutdown"),
        history.RecordingSpan(_START, _START + 100, "unverified_tail"),
    ]
    result = _result("state_occurred_within_range", spans=spans)
    assert result["occurred"] is None
    assert result["coverage"] == {
        "status": "partial",
        "observed_seconds": 0,
        "issues": ["missing_baseline", "unverified_tail"],
    }


async def test_history_refuses_unisolated_reads_on_server_database(hass, monkeypatch):
    """Failure to acquire a repeatable snapshot must not turn into zero matches."""
    from sqlalchemy.orm import Session

    session = Session()
    session.connection = Mock(
        side_effect=OperationalError("isolation", {}, RuntimeError())
    )
    session.execute = Mock(wraps=session.execute)

    async def read(fetch, *args):
        return fetch(*args)

    instance = SimpleNamespace(
        recording=False,
        enabled=True,
        dialect_name="postgresql",
        get_session=lambda: session,
        async_add_executor_job=read,
    )
    monkeypatch.setattr(history.dt_util, "utcnow", lambda: _at(120))
    monkeypatch.setattr(history.recorder, "get_instance", lambda _: instance)
    monkeypatch.setattr(history.recorder, "is_entity_recorded", lambda *_: True)
    name = "count_state_entries"
    result = await history.async_state_history(
        hass, name, state_history_request(name, _ARGS), Mock()
    )
    session.connection.assert_called_once_with(
        execution_options={"isolation_level": "REPEATABLE READ"}
    )
    session.execute.assert_not_called()
    assert result["coverage"]["issues"] == ["read_failed"]
    assert result["observed_count"] is None
