"""Exercise real HA Recorder SQL/conversion against a SQLite database."""

import asyncio
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
import json
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, insert, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from custom_components.extended_openai_conversation_responses import (
    recorder_budget as budget,
    statistics_report as report,
)
from custom_components.extended_openai_conversation_responses.functions.native import (
    NativeFunction,
)
from homeassistant.components import recorder
from homeassistant.components.recorder import history, statistics
from homeassistant.components.recorder.db_schema import (
    StateAttributes,
    States,
    StatesMeta,
    Statistics,
    StatisticsMeta,
    StatisticsShortTerm,
)
from homeassistant.components.recorder.table_managers.states_meta import (
    StatesMetaManager,
)
from homeassistant.components.recorder.table_managers.statistics_meta import (
    StatisticsMetaManager,
)
from homeassistant.exceptions import HomeAssistantError

START = datetime(2026, 1, 1, tzinfo=UTC)
ENTITY = "sensor.temperature"


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'recorder.db'}")
    for table in (
        StatesMeta.__table__,
        StatisticsMeta.__table__,
        StateAttributes.__table__,
        States.__table__,
        Statistics.__table__,
        StatisticsShortTerm.__table__,
    ):
        table.create(engine)
    with engine.begin() as connection:
        connection.execute(insert(StatesMeta), {"metadata_id": 1, "entity_id": ENTITY})
        connection.execute(
            insert(StatisticsMeta),
            {
                "id": 1,
                "statistic_id": ENTITY,
                "source": "recorder",
                "has_mean": True,
                "has_sum": True,
                "mean_type": 1,
            },
        )
    instance = SimpleNamespace(
        database_engine=SimpleNamespace(
            optimizer=SimpleNamespace(slow_dependent_subquery=False)
        ),
        max_bind_vars=999,
        thread_id=-1,
        schema_version=100,
    )
    instance.states_meta_manager = StatesMetaManager(instance)
    instance.statistics_meta_manager = StatisticsMetaManager(instance)
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _: None))
    monkeypatch.setattr(history, "get_instance", lambda _: instance)
    monkeypatch.setattr(statistics, "get_instance", lambda _: instance)
    monkeypatch.setattr(
        history, "_get_oldest_possible_ts", lambda *_: START.timestamp() - 100
    )

    @contextmanager
    def scope(**kwargs):
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(budget, "session_scope", scope)
    yield engine, hass
    engine.dispose()


def states(engine, count, attributes="{}", offset=1):
    with engine.begin() as connection:
        connection.execute(
            insert(StateAttributes), {"attributes_id": 1, "shared_attrs": attributes}
        )
        # Avoid building a second 500,000-record Python collection in the test.
        connection.execute(
            text("""WITH RECURSIVE seq(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM seq WHERE x < :count)
            INSERT INTO states(state_id, metadata_id, state, attributes_id, last_updated_ts, last_changed_ts)
            SELECT x, 1, CAST(x AS TEXT), 1, :start+x+:offset, :start+x+:offset FROM seq"""),
            {"count": count, "start": START.timestamp(), "offset": offset - 1},
        )


def read_history(
    hass, *, include_start=False, minimal=True, no_attributes=True, end=None
):
    return budget.bounded_history(
        hass,
        START,
        end or START + timedelta(days=30),
        [ENTITY],
        None,
        include_start,
        True,
        minimal,
        no_attributes,
    )


@pytest.mark.parametrize("include_start", [False, True])
@pytest.mark.parametrize(
    "minimal,no_attributes", [(True, True), (True, False), (False, False)]
)
def test_history_keeps_real_ha_shapes_and_start_state(
    database, include_start, minimal, no_attributes
):
    engine, hass = database
    states(engine, 3, '{"friendly_name":"Room"}', offset=0)
    expected = None
    with Session(engine) as session:
        raw = history.get_significant_states_with_session(
            hass,
            session,
            START,
            START + timedelta(days=30),
            [ENTITY],
            None,
            include_start,
            True,
            minimal,
            no_attributes,
        )
        expected = [
            [item.as_dict() if hasattr(item, "as_dict") else item for item in values]
            for values in raw.values()
        ]
    assert (
        read_history(
            hass,
            include_start=include_start,
            minimal=minimal,
            no_attributes=no_attributes,
        )
        == expected
    )
    # A cached HA lambda must retain this request's time-bound parameters.
    assert read_history(hass, end=START + timedelta(seconds=1)) == []


def test_half_million_states_are_bounded_in_sql_before_conversion(
    database, monkeypatch
):
    engine, hass = database
    states(engine, 500_000)
    limits = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            limits.append((statement, parameters))

    def no_conversion(*args, **kwargs):
        pytest.fail("HA conversion must not receive an overflowing result")

    monkeypatch.setattr(history, "_sorted_states_to_dict", no_conversion)
    with pytest.raises(HomeAssistantError, match="safety budget"):
        read_history(hass)
    assert limits and all("LIMIT" in sql for sql, _ in limits)
    assert all(values[-2] <= budget.MAX_RECORDER_ROWS + 1 for _, values in limits)


def test_giant_attribute_is_capped_in_sql_before_json_decoding(database, monkeypatch):
    engine, hass = database
    states(engine, 1, json.dumps({"huge": "x" * 2_000_000}))

    def no_conversion(*args, **kwargs):
        pytest.fail("oversized attribute must fail before conversion/JSON decoding")

    monkeypatch.setattr(history, "_sorted_states_to_dict", no_conversion)
    with pytest.raises(HomeAssistantError, match="safety budget"):
        read_history(hass, no_attributes=False)


def test_cumulative_raw_bytes_and_utf8_result_budget(database):
    engine, hass = database
    states(engine, 70, json.dumps({"text": "x" * 5000}))
    with pytest.raises(HomeAssistantError, match="safety budget"):
        read_history(hass, no_attributes=False)
    assert budget._checked_result({"small": ["answer"]}) == {"small": ["answer"]}
    with pytest.raises(HomeAssistantError, match="safety budget"):
        budget._checked_result({"text": "é" * (budget.MAX_RECORDER_RESULT_BYTES // 2)})


@pytest.mark.parametrize(
    "period,table",
    [
        ("hour", Statistics),
        ("day", Statistics),
        ("month", Statistics),
        ("5minute", StatisticsShortTerm),
    ],
)
@pytest.mark.parametrize("types", [{"mean", "min", "max"}, {"change"}])
def test_real_statistics_aggregation_and_change_queries(database, period, table, types):
    engine, hass = database
    with engine.begin() as connection:
        connection.execute(
            insert(table),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=START.timestamp() + (i - 1) * 3600,
                    mean=10 + i,
                    min=5 + i,
                    max=15 + i,
                    mean_weight=3600,
                    state=i,
                    sum=i,
                )
                for i in range(5)
            ],
        )
    args = (START, START + timedelta(days=1), {ENTITY}, period, None, types)
    with Session(engine) as session:
        expected = statistics._statistics_during_period_with_session(
            hass, session, *args
        )
    assert budget.bounded_statistics(hass, *args) == expected


def test_statistics_cardinality_is_bounded_before_aggregation(database, monkeypatch):
    engine, hass = database
    reads = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            reads.append((statement, parameters))

    with engine.begin() as connection:
        connection.execute(
            insert(Statistics),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=START.timestamp() + i * 3600,
                    mean=i,
                    mean_weight=3600,
                )
                for i in range(budget.MAX_STATISTICS_AGGREGATION_ROWS + 1)
            ],
        )

    class ReductionStarted(Exception):
        pass

    def no_aggregation(*args, **kwargs):
        raise ReductionStarted("oversized raw data must fail before aggregation")

    # New Core streams bounded rows through conversion before reducing each
    # statistic. Probe calendar reduction itself rather than converter entry.
    reducer = (
        "_reduce_statistic"
        if hasattr(statistics, "_reduce_statistic")
        else "_sorted_statistics_to_dict"
    )
    monkeypatch.setattr(statistics, reducer, no_aggregation)
    with pytest.raises(HomeAssistantError, match="safety budget"):
        budget.bounded_statistics(
            hass, START, START + timedelta(days=1500), {ENTITY}, "month", None, {"mean"}
        )

    assert reads and all("LIMIT" in sql for sql, _ in reads)
    assert all(
        values[-2] <= budget.MAX_STATISTICS_AGGREGATION_ROWS + 1 for _, values in reads
    )
    # A small query must reach the selected hook; an obsolete probe cannot make
    # the oversized-query assertion pass without guarding real reduction.
    with pytest.raises(ReductionStarted):
        budget.bounded_statistics(
            hass, START, START + timedelta(hours=1), {ENTITY}, "month", None, {"mean"}
        )


async def test_native_history_runs_query_conversion_and_budget_in_executor(
    database, monkeypatch
):
    engine, hass = database
    hass.states.get = lambda _: SimpleNamespace(state="on")
    states(engine, 50)
    gaps = []

    async def beat():
        previous = time.perf_counter()
        while True:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - previous)
            previous = now

    async def executor(func, *args):
        return await asyncio.to_thread(func, *args)

    instance = SimpleNamespace(async_add_executor_job=executor)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.functions.native.recorder.get_instance",
        lambda _: instance,
    )
    original = budget._checked_result

    def slow_serialization(value):
        time.sleep(0.15)
        return original(value)

    monkeypatch.setattr(budget, "_checked_result", slow_serialization)
    heartbeat = asyncio.create_task(beat())
    await asyncio.sleep(0.01)
    try:
        result = await NativeFunction().get_history(
            hass,
            {},
            {
                "entity_ids": [ENTITY],
                "start_time": START.isoformat(),
                "end_time": (START + timedelta(days=1)).isoformat(),
            },
            None,
            [{"entity_id": ENTITY}],
        )
        assert result
        await asyncio.sleep(0.01)
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
    assert max(gaps) < 0.1


def test_budget_is_shared_across_helper_reads_and_preserves_smaller_sql_limits(
    database,
):
    engine, _ = database
    states(engine, 1200)
    with Session(engine) as session:
        guarded = budget._BoundedSession(session)
        assert (
            len(guarded.connection().execute(select(States.state).limit(5)).fetchall())
            == 5
        )
        with pytest.raises(HomeAssistantError, match="safety budget"):
            guarded.execute(select(States.state)).yield_per(10).all()
        assert guarded._budget.rows == budget.MAX_RECORDER_ROWS + 1
    with Session(engine) as session:
        guarded = budget._BoundedSession(session)
        assert guarded.execute(select(States.state).limit(1)).scalars().first() == "1"
        with pytest.raises(HomeAssistantError, match="SELECT"):
            guarded.execute(insert(States).values(state_id=2000))


def test_bounded_serialized_history_rejects_large_output_even_with_few_rows(database):
    engine, hass = database
    states(engine, 20, json.dumps({"text": "x" * 1500}))
    with pytest.raises(HomeAssistantError, match="safety budget"):
        read_history(hass, minimal=False, no_attributes=False)


@pytest.mark.parametrize("count", [1440, 8784])
@pytest.mark.parametrize("types", [{"mean", "min", "max"}, {"change", "sum", "state"}])
async def test_native_year_statistics_keeps_ha_aggregation(
    database, monkeypatch, count, types
):
    """Even a one-hour supplied interval reads and aggregates the full calendar year."""
    engine, hass = database
    start = datetime(2024, 1, 1, tzinfo=UTC)
    with engine.begin() as connection:
        connection.execute(
            insert(Statistics),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=start.timestamp() + i * 3600,
                    mean=10 + (i % 17),
                    mean_weight=900 + (i % 4) * 900,
                    min=5 + (i % 17),
                    max=20 + (i % 17),
                    state=i,
                    sum=i * 2,
                )
                for i in range(count)
            ],
        )
    args = (start, start + timedelta(hours=1), {ENTITY}, "year", None, types)
    with Session(engine) as session:
        expected = statistics._statistics_during_period_with_session(
            hass, session, *args
        )
    assert len(expected[ENTITY]) == 1

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.functions.native.recorder.get_instance",
        lambda _: SimpleNamespace(async_add_executor_job=executor),
    )
    result = await NativeFunction().get_statistics(
        hass,
        {},
        {
            "statistic_ids": [ENTITY],
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(hours=1)).isoformat(),
            "period": "year",
            "types": types,
        },
        None,
        [{"entity_id": ENTITY}],
    )
    assert result == expected


@pytest.mark.parametrize("period", ["day", "week", "month", "year"])
def test_coarse_statistics_preserve_weighted_units_and_calendar_boundaries(
    database, period
):
    from zoneinfo import ZoneInfo

    from sqlalchemy import update

    from homeassistant.util import dt as dt_util

    engine, hass = database
    # Includes the spring DST transition and deliberately unequal mean weights.
    start = datetime(2024, 3, 1, tzinfo=UTC)
    with engine.begin() as connection:
        connection.execute(
            update(StatisticsMeta).values(
                unit_of_measurement="°C", unit_class="temperature"
            )
        )
        connection.execute(
            insert(Statistics),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=start.timestamp() + i * 3600,
                    mean=i % 21,
                    mean_weight=900 + (i % 4) * 900,
                    min=-2,
                    max=25,
                )
                for i in range(1440)
            ],
        )
    old_zone = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
    try:
        args = (
            start,
            start + timedelta(days=59),
            {ENTITY},
            period,
            {"temperature": "°F"},
            {"mean", "min", "max"},
        )
        with Session(engine) as session:
            expected = statistics._statistics_during_period_with_session(
                hass, session, *args
            )
        assert expected[ENTITY]
        assert budget.bounded_statistics(hass, *args) == expected
    finally:
        dt_util.set_default_time_zone(old_zone)


def test_statistics_hourly_budget_remains_strict(database):
    engine, hass = database
    with engine.begin() as connection:
        connection.execute(
            insert(Statistics),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=START.timestamp() + i * 3600,
                    mean=1,
                    mean_weight=3600,
                )
                for i in range(1440)
            ],
        )
    with pytest.raises(HomeAssistantError, match="safety budget"):
        budget.bounded_statistics(
            hass, START, START + timedelta(days=60), {ENTITY}, "hour", None, {"mean"}
        )


@pytest.mark.parametrize("kind", ["rows", "bytes"])
def test_statistics_output_budget_applies_after_reduction(database, monkeypatch, kind):
    _engine, hass = database
    result = {
        ENTITY: (
            [{}] * (budget.MAX_RECORDER_ROWS + 1)
            if kind == "rows"
            else [{"text": "é" * budget.MAX_RECORDER_RESULT_BYTES}]
        )
    }
    monkeypatch.setattr(
        statistics, "_statistics_during_period_with_session", lambda *_: result
    )
    with pytest.raises(HomeAssistantError, match="safety budget"):
        budget.bounded_statistics(
            hass, START, START + timedelta(hours=1), {ENTITY}, "year", None, {"mean"}
        )


def test_aggregate_work_budget_is_shared_and_retains_byte_limits(database):
    engine, _hass = database
    states(engine, budget.MAX_STATISTICS_AGGREGATION_ROWS + 1)
    work = budget._ReadBudget(budget.MAX_STATISTICS_AGGREGATION_ROWS, aggregation=True)
    with Session(engine) as session:
        guarded = budget._BoundedSession(session, work)
        assert len(guarded.execute(select(States.state).limit(10)).all()) == 10
        with pytest.raises(HomeAssistantError, match="fewer calendar periods"):
            guarded.connection().execute(select(States.state)).all()
    work = budget._ReadBudget(budget.MAX_STATISTICS_AGGREGATION_ROWS, aggregation=True)
    with pytest.raises(HomeAssistantError, match="safety budget"):
        work.consume(("x" * (budget.MAX_RECORDER_CELL_CHARACTERS + 1),))
    work = budget._ReadBudget(budget.MAX_STATISTICS_AGGREGATION_ROWS, aggregation=True)
    with pytest.raises(HomeAssistantError, match="safety budget"):
        for _ in range(40):
            work.consume(("x" * 8000,))


def test_sqlite_binary_values_share_the_byte_limit_across_connection_and_session(
    database, monkeypatch
):
    """Charge BLOBs by bytes even when helpers switch between SQLAlchemy views."""
    from sqlalchemy import literal, union_all

    engine, _ = database
    monkeypatch.setattr(budget, "MAX_RECORDER_RAW_BYTES", 6)
    with Session(engine) as session:
        guarded = budget._BoundedSession(session)
        connection = guarded.connection()
        assert connection.dialect.name == "sqlite"
        query = union_all(select(literal(b"\x00ab")), select(literal("€")))
        assert list(connection.execute(query).scalars()) == [b"\x00ab", "€"]
        with pytest.raises(HomeAssistantError, match="byte safety budget"):
            guarded.execute(select(literal(b"\xff"))).first()


@pytest.mark.parametrize(
    ("period", "table", "minutes"),
    [("5minute", StatisticsShortTerm, 5), ("hour", Statistics, 60)],
)
def test_subday_measurement_range_selects_by_bucket_start(
    database, monkeypatch, period, table, minutes
):
    """The end is exclusive even at a microsecond boundary, with no calendar rounding."""
    engine, hass = database
    monkeypatch.setattr(recorder, "get_instance", statistics.get_instance)
    step = timedelta(minutes=minutes)
    micro = timedelta(microseconds=1)
    with engine.begin() as connection:
        connection.execute(
            insert(table),
            [
                dict(
                    id=i + 1,
                    metadata_id=1,
                    start_ts=(START + i * step).timestamp(),
                    mean=i,
                    min=i,
                    max=i,
                    mean_weight=minutes * 60,
                )
                for i in range(4)
            ],
        )

    def read(start, end):
        request = report.statistics_request(
            dict(start_time=start, end_time=end, period=period, types=["mean"]),
            measurements=True,
        )
        assert request.recorder_end == end
        result = report.bounded_measurements(hass, {ENTITY}, request)
        return (
            datetime.fromisoformat(result["window"]["start"]),
            datetime.fromisoformat(result["window"]["end_exclusive"]),
            [row["mean"] for row in result["series"][ENTITY]["rows"]],
        )

    assert read(START, START + step) == (START, START + step, [0])
    assert read(START, START + step + micro) == (START, START + 2 * step, [0, 1])
    assert read(START + micro, START + 2 * step) == (
        START + step,
        START + 2 * step,
        [1],
    )
    assert read(START + micro, START + step - micro) == (START + step, START + step, [])


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"units": {"temperature": "furlongs"}}, "unit classes"),
        ({"units": {"temperature": None}}, "unit classes"),
        ({"units": {"unknown": "°F"}}, "unit classes"),
        ({"units": {"energy": ["Wh"]}}, "unit classes"),
        ({"units": {1: "Wh"}}, "unit classes"),
        ({"units": ["°F"]}, "unit classes"),
        ({"types": ["mean", "bogus"]}, "statistics types"),
        ({"types": ["mean", []]}, "statistics types"),
        ({"types": "mean"}, "statistics types"),
        ({"types": []}, "statistics types"),
        ({"period": []}, "statistics period"),
        ({"period": ""}, "statistics period"),
        ({"end_mode": []}, "end_mode"),
        ({"end_mode": "inclusive"}, "end_mode"),
        ({"end_mode": "include_period", "period": "hour"}, "end_mode"),
        ({"end_mode": "include_period", "period": "5minute"}, "end_mode"),
    ],
)
async def test_invalid_statistics_options_never_schedule_recorder_work(
    monkeypatch, options, message
):
    def unexpected(*args):
        pytest.fail("No Recorder worker should be scheduled for invalid options")

    monkeypatch.setattr(recorder, "get_instance", unexpected)
    arguments = {
        "statistic_ids": [ENTITY],
        "start_time": START.isoformat(),
        "end_time": (START + timedelta(hours=1)).isoformat(),
        **options,
    }
    for config in ({}, {"statistics_format": "measurements"}):
        with pytest.raises(HomeAssistantError, match=message):
            await NativeFunction().get_statistics(
                SimpleNamespace(), config, arguments, None, [{"entity_id": ENTITY}]
            )


def test_local_statistics_window_overflow_is_actionable():
    query = report.statistics_request(
        dict(
            start_time=datetime(9999, 12, 31, 21, tzinfo=UTC),
            end_time=datetime(9999, 12, 31, 23, 59, tzinfo=UTC),
            period="hour",
        ),
        measurements=True,
    )
    with pytest.raises(HomeAssistantError, match="supported local dates"):
        report.bounded_measurements(None, {ENTITY}, query)


@pytest.mark.parametrize("operation", ["history", "rows", "measurements"])
@pytest.mark.parametrize("source", ["no_recorder", "worker", "database", "connection"])
async def test_recorder_read_failures_are_distinct_from_no_data(
    monkeypatch, operation, source
):
    """Report one failed read without disclosing driver diagnostics or retrying."""
    calls = []

    async def fail(*args):
        calls.append(args)
        error = {
            "database": SQLAlchemyError,
            "worker": RuntimeError,
            "connection": ConnectionError,
        }[source]
        raise error("driver diagnostics")

    def get_instance(_):
        if source == "no_recorder":
            raise KeyError("driver diagnostics")
        return SimpleNamespace(async_add_executor_job=fail)

    monkeypatch.setattr(recorder, "get_instance", get_instance)
    allowed = [{"entity_id": ENTITY}]
    if operation == "history":
        job = NativeFunction().get_history(
            SimpleNamespace(states={ENTITY: SimpleNamespace(state="0")}),
            {},
            {"entity_ids": [ENTITY]},
            None,
            allowed,
        )
        message = "History is temporarily unavailable"
    else:
        job = NativeFunction().get_statistics(
            SimpleNamespace(),
            {"statistics_format": operation},
            {
                "statistic_ids": [ENTITY],
                "start_time": START.isoformat(),
                "end_time": (START + timedelta(days=1)).isoformat(),
            },
            None,
            allowed,
        )
        message = "Statistics are temporarily unavailable"
    with pytest.raises(
        HomeAssistantError,
        match="Recorder is unavailable" if source == "no_recorder" else message,
    ) as exc:
        await job
    assert "driver diagnostics" not in str(exc.value)
    assert len(calls) == (0 if source == "no_recorder" else 1)


async def test_history_visibility_rechecked_after_worker_and_marked_for_later_turns(
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses.exceptions import (
        EntityNotExposed,
    )
    from custom_components.extended_openai_conversation_responses.native_read_scope import (
        collect_history_reads,
        native_read_scope,
    )

    hass = SimpleNamespace(data={}, states={ENTITY: SimpleNamespace(state="0")})
    scope = [{"entity_id": ENTITY}]
    admitted = list(scope)

    async def read(*args):
        if revoke:
            scope.clear()
        return [[{"entity_id": ENTITY, "state": "0"}]]

    monkeypatch.setattr(
        recorder, "get_instance", lambda _: SimpleNamespace(async_add_executor_job=read)
    )

    async def query():
        return await NativeFunction().get_history(
            hass, {}, {"entity_ids": [ENTITY]}, None, admitted
        )

    with native_read_scope(lambda: list(scope)):
        revoke = False
        with collect_history_reads() as reads:
            assert (await query())[0][0]["state"] == "0"
            assert reads == {ENTITY}
        revoke = True
        with collect_history_reads() as reads, pytest.raises(EntityNotExposed):
            await query()
        assert not reads
