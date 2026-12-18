"""Regression tests for Usage accounting persistence and initialization."""

import asyncio
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from random import Random
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

import custom_components.extended_openai_conversation_responses.usage as usage_module
from custom_components.extended_openai_conversation_responses.context_usage_hardening import (
    RequestTokenMeasurements,
    _capture_provider_usage,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    usage_daily_page,
    usage_requests_page,
    usage_runs_page,
    usage_summary,
)
from custom_components.extended_openai_conversation_responses.usage import (
    RequestUsage,
    UsageManager,
    UsageRequest,
    UsageRun,
    UsageTotals,
    _usage_request_from_backup,
    _usage_run_from_backup,
    async_get_usage,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util


class FakeStorage:
    """Small in-memory stand-in for Home Assistant Store."""

    def __init__(self, data=None) -> None:
        self.data = deepcopy(data)
        self.load_calls = 0
        self.save_calls = 0

    async def async_load(self):
        self.load_calls += 1
        return deepcopy(self.data)

    async def async_save(self, data):
        self.save_calls += 1
        self.data = deepcopy(data)


class FlakyLoadStorage(FakeStorage):
    def __init__(self, data=None) -> None:
        super().__init__(data)
        self.fail_next_load = True

    async def async_load(self):
        self.load_calls += 1
        if self.fail_next_load:
            self.fail_next_load = False
            raise HomeAssistantError("temporary maintenance failure")
        return deepcopy(self.data)


class FailingCheckpointStorage(FakeStorage):
    remaining_failures = 0
    attempted_writes = 0

    async def async_save(self, data):
        self.attempted_writes += 1
        if self.remaining_failures:
            self.remaining_failures -= 1
            raise OSError("checkpoint unavailable")
        await super().async_save(data)


async def _wait_for_checkpoint(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


async def test_usage_projection_generations_change_between_accounting_reads():
    stores = [FakeStorage({"total_tokens": 10}), FakeStorage(), FakeStorage()]
    manager = UsageManager(*stores)
    await manager.async_initialize()
    before = usage_summary(manager)
    await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=5))
    days = await usage_daily_page(manager, start_date="0000-01-01", end_date="9999-12-31")
    assert before["accounting_generation"] != days["accounting_generation"]
    after = usage_summary(manager)
    assert after["accounting_generation"] == days["accounting_generation"]
    assert after["lifetime"]["total_tokens"] == 15
    assert sum(day["total_tokens"] for day in days["days"]) == 5
    await manager.async_clear_details(confirm=True)
    assert usage_summary(manager)["accounting_generation"] == after["accounting_generation"]
    fresh = UsageManager(*stores)
    await fresh.async_initialize()
    assert fresh.accounting_generation != manager.accounting_generation
    await manager.async_prepare_for_deletion()


async def test_idle_aggregate_checkpoint_saves_the_latest_live_generation(monkeypatch):
    monkeypatch.setattr(usage_module, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.03)
    mirror, daily, details = FakeStorage(), FailingCheckpointStorage(), FakeStorage()
    manager = UsageManager(mirror, daily, details)
    await manager.async_initialize()
    # A busy worker can run the retry timer before the foreground writes
    # settle. Hold the retry at entry until both failures have been observed.
    release_retry = asyncio.Event()
    retry = manager._async_retry_checkpoints

    async def gated_retry():
        await release_retry.wait()
        await retry()

    monkeypatch.setattr(manager, "_async_retry_checkpoints", gated_retry)
    daily.remaining_failures = 2
    for tokens in (9, 17):
        await manager.async_record_request(
            successful=True, usage=RequestUsage(total_tokens=tokens)
        )
    assert daily.data is None
    assert manager.persistence_status()["aggregate_checkpoint_retry_pending"]
    assert len(details.data["requests"]) == 2
    release_retry.set()
    await _wait_for_checkpoint(lambda: daily.data is not None and manager._checkpoint_retry_task is None)
    assert daily.data["totals"]["total_tokens"] == 26
    assert mirror.data["totals_revision"] == daily.data["totals_revision"]
    assert manager.persistence_status()["survives_restart"]
    fresh = UsageManager(mirror, daily, details)
    await fresh.async_initialize()
    assert fresh.totals.total_tokens == 26
    assert fresh.totals.api_request_count == len(fresh.requests) == 2
    await manager.async_prepare_for_deletion()


async def test_checkpoint_retry_budget_ends_without_busy_loop(monkeypatch):
    monkeypatch.setattr(usage_module, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.01)
    storage = FailingCheckpointStorage()
    manager = UsageManager(storage)
    await manager.async_initialize()
    storage.remaining_failures = 20
    await manager.async_record_request(successful=False)
    writes = 1 + usage_module._USAGE_CHECKPOINT_MAX_RETRIES
    await _wait_for_checkpoint(
        lambda: storage.attempted_writes == writes
        and manager._checkpoint_retry_task is None
    )
    assert manager._checkpoint_retry_handle is None
    assert manager.persistence_status()["aggregate_checkpoint_failed"]
    assert "aggregate_checkpoint_retry_pending" not in manager.persistence_status()
    storage.remaining_failures = 0
    await manager.async_record_request(successful=True)
    assert storage.data["api_request_count"] == 2
    assert manager.persistence_status()["survives_restart"]
    await manager.async_prepare_for_deletion()


async def test_shutdown_reports_aggregate_failure_after_independent_detail_flush():
    mirror, daily, details = FakeStorage(), FailingCheckpointStorage(), FakeStorage()
    manager = UsageManager(mirror, daily, details)
    await manager.async_initialize()
    await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=7))
    saved_details = details.save_calls
    daily.remaining_failures = 1
    with pytest.raises(OSError, match="checkpoint unavailable"):
        await manager.async_shutdown()
    assert details.save_calls == saved_details + 1
    assert details.data["requests"][0]["total_tokens"] == 7
    assert manager.persistence_status()["aggregate_checkpoint_failed"]
    assert manager._checkpoint_retry_handle is None


async def test_late_inherited_run_context_records_one_independent_request():
    manager = UsageManager(FakeStorage(), FakeStorage(), FakeStorage())
    await manager.async_initialize()
    release = asyncio.Event()

    async def continue_in_background():
        await release.wait()
        assert manager.current_run() is None
        assert manager.current_primary_request_model() is None
        manager.mark_current_run_failed("late background failure")
        await manager.async_record_request(
            successful=False, usage=RequestUsage(total_tokens=11),
            request_stage="initial", tool_calls_requested=2,
        )

    async with manager.async_run() as run:
        await manager.async_record_request(
            successful=True, usage=RequestUsage(total_tokens=5)
        )
        task = asyncio.create_task(continue_in_background())
    finalized = asdict(run)
    release.set()
    await task
    assert asdict(run) == finalized
    assert manager.latest_run is run and run.successful
    assert [request.run_id for request in manager.requests] == [run.run_id, None]
    assert manager.totals.total_tokens == 16
    assert manager.today_summary()["run_total_tokens"] == 5
    assert manager.today_summary()["tool_call_count"] == 0
    await manager.async_prepare_for_deletion()


async def test_continuous_accounting_keeps_a_fixed_checkpoint_deadline(
    hass, monkeypatch
):
    clock = 10.0
    hass.loop = SimpleNamespace(time=lambda: clock)

    def delay_save(store, callback, delay):
        store.pending = callback
        store.due = clock + delay

    async def write_data(store, data):
        store.data = data["data"]

    class DelayedStorage(usage_module._UsageStore):
        def __init__(self):
            self.hass = hass
            self.data = None
            self._load_empty = False

        async def async_load(self):
            return deepcopy(self.data)

    monkeypatch.setattr(
        usage_module.PropagatingWriteStore, "async_delay_save", delay_save
    )
    monkeypatch.setattr(
        usage_module.PropagatingWriteStore, "_async_write_data", write_data
    )
    totals, daily, details = (DelayedStorage() for _ in range(3))
    historical_day = "2021-01-02"
    daily.data = {"days": {historical_day: {"total_tokens": 2}}}
    manager = UsageManager(totals, daily, details)
    await manager.async_initialize()
    previous = None
    for timestamp in (10.0, 12.0, 14.0):
        clock = timestamp
        await manager.async_record_request(
            successful=True, usage=RequestUsage(total_tokens=5)
        )
        assert [store.due for store in (totals, daily, details)] == [15.0] * 3
        # Reading pending data must leave the original checkpoint scheduled.
        details.pending()
        snapshot = daily.pending()
        if previous is not None:
            assert snapshot["days"][historical_day] is previous["days"][historical_day]
            assert (
                snapshot["totals"]["total_tokens"]
                == previous["totals"]["total_tokens"] + 5
            )
            current_day = next(
                date for date in snapshot["days"] if date != historical_day
            )
            assert (
                snapshot["days"][current_day]["total_tokens"]
                == previous["days"][current_day]["total_tokens"] + 5
            )
        previous = snapshot

    clock = 15.0
    for store in (totals, daily, details):
        await store._async_write_data({"data": store.pending()})
    assert manager._scheduled_daily_snapshot is None
    recovered = UsageManager(totals, daily, details)
    await recovered.async_initialize()
    assert recovered.totals.total_tokens == 15
    assert len(recovered.requests) == 3

    clock = 16.0
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5)
    )
    assert [store.due for store in (totals, daily, details)] == [21.0] * 3


@pytest.mark.parametrize("seed", [17, 91, 1313])
async def test_usage_sequence_matches_independent_accounting_and_retention_model(
    monkeypatch, seed
):
    rng = Random(seed)
    now = datetime(2026, 9, 20, 10, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    monkeypatch.setattr(dt_util, "as_local", lambda timestamp: timestamp)
    legacy = {"conversation_count": 2, "total_tokens": 13}
    stores = [FakeStorage(legacy), FakeStorage(), FakeStorage()]
    lifetime = Counter(legacy)
    days = defaultdict(Counter)
    requests = {}
    runs = {}
    saved = None

    async def open_manager():
        opened = UsageManager(
            *stores,
            agent_subentry_id="agent",
            request_retention_days=7,
            run_retention_days=30,
        )
        await opened.async_initialize()
        return opened

    manager = await open_manager()
    token_fields = (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    )
    observations = (
        ([None], (0, 0, 0, 0, 0)),
        ([{"input_tokens_details": {"cached_tokens": 8}}], (0, 0, 0, 8, 0)),
        ([{"output_tokens_details": {"reasoning_tokens": 5}}], (0, 0, 0, 0, 5)),
        (
            [
                {"input_tokens": 17, "output_tokens": 4, "total_tokens": 21},
                {"input_tokens": 17, "output_tokens": 4, "total_tokens": 21},
                {"output_tokens": 6, "total_tokens": 23},
            ],
            (17, 6, 23, 0, 0),
        ),
    )

    async def record(label, *, attached, stage, successful, requested=0):
        mode = rng.choice(("chat_completions", "responses"))
        raw_events, reported = rng.choice(observations)
        measurements = RequestTokenMeasurements(context_estimate=1000)
        for raw in raw_events:
            if raw is not None and mode == "chat_completions":
                raw = {
                    key.replace("input_tokens", "prompt_tokens").replace(
                        "output_tokens", "completion_tokens"
                    ): value
                    for key, value in raw.items()
                }
            _capture_provider_usage(measurements, raw)
        await manager.async_record_request(
            successful=successful,
            usage=measurements.reported,
            request_stage=stage,
            model=label,
            api_mode=mode,
            tool_calls_requested=requested,
        )
        requests[label] = (now, attached, successful, reported)
        delta = dict(zip(token_fields, reported, strict=True))
        delta.update(
            api_request_count=1,
            successful_request_count=int(successful),
            failed_request_count=int(not successful),
        )
        lifetime.update(delta)
        days[now.date().isoformat()].update(delta)
        return reported[2]

    actions = (
        "turn",
        "aux",
        "backup",
        "turn",
        "clear",
        "aux",
        "restart",
        "restore",
        "turn",
        "expire",
        "restart",
    )
    try:
        for step, action in enumerate(actions * 3):
            manager._last_prune_date = now.date().isoformat()
            if action == "turn":
                state = ("success", "failed", "cancelled")[step % 3]
                started = now
                try:
                    async with manager.async_run() as run:
                        token_total = await record(
                            f"primary-{step}",
                            attached=run.run_id,
                            stage="initial",
                            successful=state != "failed",
                            requested=1,
                        )
                        now += timedelta(days=1)
                        manager._last_prune_date = now.date().isoformat()
                        token_total += await record(
                            f"auxiliary-{step}",
                            attached=run.run_id,
                            stage="embeddings",
                            successful=False,
                        )
                        if state == "cancelled":
                            raise asyncio.CancelledError
                except asyncio.CancelledError:
                    assert state == "cancelled"
                successful = state == "success"
                runs[run.run_id] = (started, successful, token_total)
                lifetime.update(conversation_count=1)
                days[now.date().isoformat()].update(
                    run_count=1,
                    successful_run_count=int(successful),
                    failed_run_count=int(not successful),
                    tool_call_count=1,
                    run_total_tokens=token_total,
                    run_request_count=2,
                )
            elif action == "aux":
                await record(
                    f"detached-{step}",
                    attached=None,
                    stage="context_summary",
                    successful=bool(step % 2),
                )
            elif action == "backup":
                saved = (
                    await manager.async_backup_data(),
                    deepcopy((lifetime, days, requests, runs)),
                )
            elif action == "clear":
                await manager.async_clear_details(confirm=True)
                requests.clear()
                runs.clear()
            elif action == "restart":
                await manager.async_shutdown()
                manager = await open_manager()
            elif action == "restore":
                backup, model = saved
                lifetime, days, requests, runs = deepcopy(model)
                await manager.async_replace_backup(
                    *UsageManager.validate_backup_data(backup, "agent")
                )
            else:
                now += timedelta(days=31)

            await manager.async_prune_details()
            for history, retention in ((requests, 7), (runs, 30)):
                for key, entry in tuple(history.items()):
                    if entry[0] < now - timedelta(days=retention):
                        del history[key]
            assert {key: manager.as_dict()[key] for key in lifetime} == lifetime
            assert set(manager.daily) == days.keys()
            for date, counters in days.items():
                actual_day = manager.summary_for_date(date)
                assert {key: actual_day[key] for key in counters} == counters
            assert [
                (
                    row["model"],
                    row["run_id"],
                    row["successful"],
                    tuple(row[field] for field in token_fields),
                )
                for row in usage_requests_page(manager, None)["requests"]
            ] == [(key, *entry[1:]) for key, entry in reversed(requests.items())]
            assert [
                (row["run_id"], row["successful"], row["total_tokens"])
                for row in usage_runs_page(manager)["runs"]
            ] == [(key, *entry[1:]) for key, entry in reversed(runs.items())]
    finally:
        await manager.async_prepare_for_deletion()


@pytest.mark.parametrize("damaged", ["totals", "daily"])
async def test_partial_aggregate_damage_marks_both_usage_projections_unavailable(damaged):
    date = dt_util.now().date().isoformat()
    totals = {"total_tokens": "bad" if damaged == "totals" else 12}
    day = {**usage_module._empty_day(date), "total_tokens": 12}
    daily = {"days": {date: "bad" if damaged == "daily" else day}}
    manager = UsageManager(FakeStorage(totals), FakeStorage(daily))
    await manager.async_initialize()
    await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=8))
    assert not manager.lifetime_available
    assert not manager.daily_available


def _request(timestamp: str, request_id: str = "request-1") -> dict:
    return asdict(
        UsageRequest(
            request_id=request_id,
            run_id="run-1",
            timestamp=timestamp,
            agent_subentry_id="agent-1",
            provider="openai",
            model="gpt-test",
            api_mode="responses",
            successful=True,
            duration_ms=10,
            total_tokens=3,
        )
    )


async def test_concurrent_usage_acquisition_publishes_one_manager(monkeypatch) -> None:
    """Overlapping callers initialize and retain one authoritative manager."""
    started = asyncio.Event()
    release = asyncio.Event()
    stores = []

    class BlockingStore(FakeStorage):
        def bind_agent(self, entry_id, subentry_id):
            self.agent_identity = (entry_id, subentry_id)
            return self

        def __init__(self, _hass, _version, key, **_kwargs) -> None:
            super().__init__()
            self.key = key
            stores.append(self)

        async def async_load(self):
            self.load_calls += 1
            if self.key.endswith(".daily"):
                started.set()
                await release.wait()
            return deepcopy(self.data)

    monkeypatch.setattr(usage_module, "_UsageStore", BlockingStore)
    monkeypatch.setattr(usage_module, "async_track_time_interval", lambda *args: lambda: None)
    hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_get_entry=lambda _entry_id: None), bus=SimpleNamespace(async_listen_once=lambda *args: None))

    first = asyncio.create_task(async_get_usage(hass, "entry-1", "agent-1"))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(async_get_usage(hass, "entry-1", "agent-1"))
    await asyncio.sleep(0)

    assert len(stores) == 3
    assert all(store.agent_identity == ("entry-1", "agent-1") for store in stores)
    release.set()
    first_manager, second_manager = await asyncio.gather(first, second)

    assert first_manager is second_manager
    assert sum(store.load_calls for store in stores) == 3


async def test_initialization_failure_is_transactional_and_retryable() -> None:
    """A maintenance failure still aborts initialization without publishing partial state."""
    primary = FakeStorage(asdict(UsageTotals(api_request_count=4, total_tokens=12)))
    daily = FakeStorage({"days": {}})
    detail = FlakyLoadStorage(
        {
            "requests": [_request(usage_module.dt_util.utcnow().isoformat())],
            "runs": [],
        }
    )
    manager = UsageManager(primary, daily, detail, agent_subentry_id="agent-1")

    with pytest.raises(HomeAssistantError, match="temporary maintenance failure"):
        await manager.async_initialize()

    assert manager._initialized is False
    assert manager.totals == UsageTotals()
    assert manager.daily == {}
    assert manager.requests == []

    await manager.async_initialize()

    assert manager._initialized is True
    assert manager.totals.api_request_count == 4
    assert manager.totals.total_tokens == 12
    assert len(manager.requests) == 1
    assert detail.load_calls == 2


@pytest.mark.parametrize(("count", "tokens"), [(1, 5), (3, 30)])
async def test_unmarked_aggregate_remains_authoritative(count, tokens) -> None:
    """An unmarked pair cannot establish which generation wrote its mirror."""
    primary = FakeStorage(
        asdict(
            UsageTotals(
                api_request_count=count,
                successful_request_count=count,
                total_tokens=tokens,
            )
        )
    )
    daily = FakeStorage(
        {
            "totals": asdict(
                UsageTotals(
                    api_request_count=2,
                    successful_request_count=2,
                    total_tokens=17,
                )
            ),
            "days": {},
        }
    )
    manager = UsageManager(primary, daily)

    await manager.async_initialize()

    assert manager.totals.api_request_count == 2
    assert manager.totals.total_tokens == 17
    assert primary.load_calls == 1  # Read-only validation preserves damaged mirrors.


def _write_legacy_totals(primary, **changes):
    """Match the 6.8.3 writer's flat dataclass projection."""
    primary.data = {
        **{key: primary.data[key] for key in asdict(UsageTotals())},
        **changes,
    }


async def test_matching_legacy_mirror_recovers_standalone_usage_once():
    primary, daily = FakeStorage(), FakeStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=23, details={"input_audio": 2})
    )
    revision = daily.data["totals_revision"]
    marker = f"{usage_module._MIRROR_DETAIL_PREFIX}{revision}"
    assert primary.data["details"][marker] == 1
    assert marker not in daily.data["totals"]["details"]
    _write_legacy_totals(
        primary,
        api_request_count=3,
        successful_request_count=2,
        failed_request_count=1,
        total_tokens=42,
        details={**primary.data["details"], "input_audio": 4},
    )
    saved = deepcopy(daily.data)
    for _ in range(2):
        current = UsageManager(primary, daily)
        await current.async_initialize()
        assert current.as_dict() == asdict(
            UsageTotals(
                api_request_count=3,
                successful_request_count=2,
                failed_request_count=1,
                total_tokens=42,
                details={"input_audio": 4},
            )
        )
        assert sum(day["total_tokens"] for day in current.daily.values()) == 23
        assert daily.data == saved
        backup = await current.async_backup_data()
        assert backup["totals"]["details"] == {"input_audio": 4}

    older_backup = {**backup, "totals": deepcopy(primary.data)}
    totals, *_ = UsageManager.validate_backup_data(older_backup, "target")
    assert totals.details == {"input_audio": 4}
    await current.async_shutdown()
    assert daily.data["totals_revision"] != revision
    assert daily.data["totals"]["total_tokens"] == 42
    assert primary.data["totals_revision"] == daily.data["totals_revision"]


@pytest.mark.parametrize("with_provenance", [True, False])
async def test_corrupt_legacy_usage_mirror_cannot_replace_valid_daily_totals(with_provenance):
    primary, daily = FakeStorage(), FakeStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=23)
    )
    _write_legacy_totals(primary, successful_request_count=True, total_tokens=900)
    if not with_provenance:
        daily.data.pop("totals_revision")
    mirror, canonical = deepcopy(primary.data), deepcopy(daily.data)

    restarted = UsageManager(primary, daily)
    await restarted.async_initialize()
    assert restarted.lifetime_available and restarted.daily_available
    assert restarted.as_dict() == manager.as_dict()
    assert restarted.totals.total_tokens == 23
    assert primary.data == mirror and daily.data == canonical
    await restarted.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5)
    )
    assert daily.data["totals"]["total_tokens"] == 28
    assert primary.data == mirror
    assert restarted.persistence_status() == {
        "mode": "durable",
        "survives_restart": True,
        "mirror_checkpoint_unavailable": True,
    }
    await restarted.async_prepare_for_deletion()


@pytest.mark.parametrize(
    "field", ["envelope", "missing-counters", "over-attributed", "duplicate-counters"]
)
async def test_corrupt_run_attribution_disables_aggregate_writes_but_keeps_evidence(
    field,
):
    date = "2026-11-21"
    day = {"date": date, "run_count": 1, "total_tokens": 23}
    correct = {
        "run_total_tokens": 0,
        "run_request_count": 0,
        "unattributed_run_count": 1,
    }
    payload = {"totals": {"total_tokens": 23}, "days": {date: day}}
    if field == "envelope":
        payload[usage_module._DAILY_RUN_ATTRIBUTION] = []
    elif field == "missing-counters":
        day["run_total_tokens"] = 0
    elif field == "over-attributed":
        payload[usage_module._DAILY_RUN_ATTRIBUTION] = {
            date: {**correct, "unattributed_run_count": 2}
        }
    else:
        day.update(correct)
        payload[usage_module._DAILY_RUN_ATTRIBUTION] = {date: correct}
    primary, daily = FakeStorage(), FakeStorage(payload)
    manager = UsageManager(primary, daily)

    await manager.async_initialize()
    assert manager.totals.total_tokens == 23
    assert not manager.lifetime_available and not manager.daily_available
    assert manager.persistence_status()["storage_repair_required"]
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=9)
    )
    assert manager.totals.total_tokens == 23
    assert daily.data == payload
    assert not primary.save_calls and not daily.save_calls


async def test_ha_wrapped_detail_io_failure_does_not_disable_token_accounting(
    monkeypatch,
):
    totals, daily, details = FakeStorage(), FakeStorage(), FakeStorage()
    failure = HomeAssistantError("native detail store could not be loaded")
    failure.__cause__ = OSError("temporarily unavailable")
    monkeypatch.setattr(details, "async_load", AsyncMock(side_effect=failure))
    manager = UsageManager(totals, daily, details)
    await manager.async_initialize()
    assert "Usage details need storage repair" in manager.dashboard_storage_warning
    assert manager.lifetime_available and manager.daily_available

    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=15)
    )
    assert manager.totals.total_tokens == 15
    assert daily.data["totals"]["total_tokens"] == 15
    assert not details.save_calls


async def test_failed_mirror_after_decrease_keeps_restored_totals(monkeypatch):
    primary, daily = FakeStorage(), FakeStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=100)
    )

    async def fail_save(_data):
        raise OSError("legacy mirror write failed")

    monkeypatch.setattr(primary, "async_save", fail_save)
    await manager.async_replace_backup(UsageTotals(), {}, [], [])
    assert daily.data["totals_revision"] != primary.data["totals_revision"]
    _write_legacy_totals(primary, api_request_count=2, successful_request_count=2,
                        total_tokens=119)

    current = UsageManager(primary, daily)
    await current.async_initialize()
    assert current.totals == UsageTotals()
    assert current.persistence_status()["mode"] == "durable"


@pytest.mark.parametrize("written_store", ["daily", "mirror"])
async def test_partial_delayed_save_cannot_reconcile_against_wrong_revision(
    written_store,
):
    class DelayedStorage(FakeStorage):
        def async_delay_save(self, callback, _delay):
            self.callback = callback

    primary, daily = DelayedStorage(), DelayedStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5)
    )
    await primary.async_save(primary.callback())
    await daily.async_save(daily.callback())
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=12)
    )
    store = daily if written_store == "daily" else primary
    await store.async_save(store.callback())
    _write_legacy_totals(
        primary,
        api_request_count=primary.data["api_request_count"] + 1,
        successful_request_count=primary.data["successful_request_count"] + 1,
        total_tokens=primary.data["total_tokens"] + 19,
    )

    current = UsageManager(primary, daily)
    await current.async_initialize()
    assert current.totals.total_tokens == (17 if written_store == "daily" else 5)


@pytest.mark.parametrize(
    "changes",
    [
        {"conversation_count": 1},
        {"failed_request_count": 1},
        {"total_tokens": 4},
        {"details": {"input_audio": 1}},
    ],
)
async def test_legacy_totals_require_monotonic_standalone_delta(changes):
    primary, daily = FakeStorage(), FakeStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5, details={"input_audio": 2})
    )
    delta = {"api_request_count": 2, "successful_request_count": 2, "total_tokens": 9}
    delta.update(changes)
    if "details" in changes:
        delta["details"] = {**primary.data["details"], **changes["details"]}
    _write_legacy_totals(primary, **delta)
    current = UsageManager(primary, daily)
    await current.async_initialize()
    assert current.totals == manager.totals


@pytest.mark.parametrize(
    "error",
    [
        HomeAssistantError("Unsupported lifetime Store version"),
        KeyError("version"),
        OSError("Temporary read failure"),
        TypeError("Malformed lifetime Store version"),
    ],
)
async def test_unreadable_optional_mirror_preserves_authoritative_snapshot(
    monkeypatch, error
):
    primary, daily = FakeStorage(), FakeStorage()
    manager = UsageManager(primary, daily)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5)
    )
    async def fail_read():
        raise error

    monkeypatch.setattr(primary, "async_load", fail_read)
    current = UsageManager(primary, daily)
    await current.async_initialize()
    assert current.totals == manager.totals
    assert current.persistence_status()["mode"] == "durable"
    assert current.persistence_status()["mirror_checkpoint_unverified"]
    await current.async_prepare_for_deletion()


async def test_request_daily_accounting_is_durable_before_run_finalizes() -> None:
    """A completed provider request is persisted before its user run ends."""
    primary = FakeStorage()
    daily = FakeStorage()
    details = FakeStorage()
    manager = UsageManager(
        primary, daily, details, agent_subentry_id="agent-1"
    )
    await manager.async_initialize()

    async with manager.async_run():
        await manager.async_record_request(
            successful=True,
            usage=RequestUsage(input_tokens=7, output_tokens=2, total_tokens=9),
            provider="openai",
            model="gpt-test",
            api_mode="responses",
        )

        assert daily.data["totals"]["api_request_count"] == 1
        assert daily.data["totals"]["conversation_count"] == 0
        persisted_day = next(iter(daily.data["days"].values()))
        assert persisted_day["api_request_count"] == 1
        assert persisted_day["total_tokens"] == 9
        assert persisted_day["run_count"] == 0

        reloaded = UsageManager(primary, daily, details, agent_subentry_id="agent-1")
        await reloaded.async_initialize()
        reloaded_day = next(iter(reloaded.daily.values()))
        assert reloaded.totals.api_request_count == 1
        assert reloaded_day["api_request_count"] == 1
        assert reloaded_day["run_count"] == 0

    final_day = next(iter(manager.daily.values()))
    assert final_day["run_count"] == 1
    assert final_day["api_request_count"] == 1
    assert final_day["total_tokens"] == 9


async def test_request_day_uses_home_assistant_local_calendar_date(monkeypatch) -> None:
    """Daily request accounting crosses midnight using HA local time."""
    manager = UsageManager(FakeStorage(), FakeStorage())
    await manager.async_initialize()
    completed_at = datetime(2026, 6, 1, 23, 30, tzinfo=UTC)
    dublin = ZoneInfo("Europe/Dublin")

    monkeypatch.setattr(usage_module.dt_util, "utcnow", lambda: completed_at)
    monkeypatch.setattr(
        usage_module.dt_util,
        "as_local",
        lambda value: value.astimezone(dublin),
    )

    await manager.async_record_request(
        successful=True,
        usage=RequestUsage(total_tokens=4),
    )

    assert manager.summary_for_date("2026-06-01")["api_request_count"] == 0
    assert manager.summary_for_date("2026-06-02")["api_request_count"] == 1
    assert manager.summary_for_date("2026-06-02")["total_tokens"] == 4


async def test_one_run_with_multiple_provider_requests_counts_each_once() -> None:
    """User-turn and provider-request counters remain independent."""
    manager = UsageManager(FakeStorage(), FakeStorage(), FakeStorage())
    await manager.async_initialize()

    async with manager.async_run():
        await manager.async_record_request(
            successful=True,
            usage=RequestUsage(total_tokens=5),
            provider="openai",
            model="model-a",
            api_mode="responses",
        )
        await manager.async_record_request(
            successful=True,
            usage=RequestUsage(total_tokens=7),
            provider="other",
            model="model-b",
            api_mode="chat",
        )

    day = next(iter(manager.daily.values()))
    assert day["run_count"] == 1
    assert day["api_request_count"] == 2
    assert day["successful_request_count"] == 2
    assert day["total_tokens"] == 12
    assert day["provider_breakdown"] == {"openai": 5, "other": 7}
    assert day["model_breakdown"] == {"model-a": 5, "model-b": 7}


async def test_failed_request_and_failed_run_are_each_recorded_once() -> None:
    """Failure accounting does not duplicate provider or user-turn events."""
    manager = UsageManager(FakeStorage(), FakeStorage(), FakeStorage())
    await manager.async_initialize()

    try:
        async with manager.async_run():
            await manager.async_record_request(
                successful=False,
                provider="openai",
                error_type="APIError",
            )
            raise RuntimeError("turn failed")
    except RuntimeError:
        pass

    day = next(iter(manager.daily.values()))
    assert manager.totals.api_request_count == 1
    assert manager.totals.failed_request_count == 1
    assert manager.totals.conversation_count == 1
    assert day["api_request_count"] == 1
    assert day["failed_request_count"] == 1
    assert day["run_count"] == 1
    assert day["failed_run_count"] == 1


async def test_detail_rows_do_not_reconstruct_or_double_count_aggregates() -> None:
    """Bounded detail storage is never treated as the aggregate source of truth."""
    now = usage_module.dt_util.utcnow().isoformat()
    daily = FakeStorage(
        {
            "totals": asdict(
                UsageTotals(
                    api_request_count=1,
                    successful_request_count=1,
                    total_tokens=3,
                )
            ),
            "days": {},
        }
    )
    details = FakeStorage(
        {
            "requests": [
                _request(now, "request-1"),
                _request(now, "request-2"),
            ],
            "runs": [],
        }
    )
    manager = UsageManager(FakeStorage(), daily, details, agent_subentry_id="agent-1")

    await manager.async_initialize()

    assert len(manager.requests) == 2
    assert manager.totals.api_request_count == 1
    assert manager.totals.total_tokens == 3



async def test_concurrent_provider_requests_are_counted_once_in_one_run() -> None:
    """Concurrent provider completions remain one run with exact request totals."""
    manager = UsageManager(FakeStorage(), FakeStorage(), FakeStorage())
    await manager.async_initialize()

    async with manager.async_run() as run:
        await asyncio.gather(
            *(
                manager.async_record_request(
                    successful=True,
                    usage=RequestUsage(input_tokens=1, output_tokens=1, total_tokens=2),
                    provider="openai",
                    model="gpt-test",
                    api_mode="responses",
                )
                for _ in range(12)
            )
        )

    day = next(iter(manager.daily.values()))
    assert manager.totals.conversation_count == 1
    assert manager.totals.api_request_count == 12
    assert manager.totals.total_tokens == 24
    assert run.request_count == 12
    assert run.total_tokens == 24
    assert day["run_count"] == 1
    assert day["api_request_count"] == 12
    assert day["total_tokens"] == 24
    assert len(manager.requests) == 12
    assert len(manager.runs) == 1



async def test_failed_initialization_replaces_published_manager_with_shared_fallback(
    monkeypatch,
) -> None:
    """A failed published persistent manager cannot survive beside the fallback."""
    monkeypatch.setattr(usage_module, "async_track_time_interval", lambda *args: lambda: None)
    hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_get_entry=lambda _entry_id: None), bus=SimpleNamespace(async_listen_once=lambda *args: None))
    key = ("entry", "agent")
    published_manager = object()
    calls = 0

    async def failing_getter(_hass, entry_id: str, subentry_id: str):
        nonlocal calls
        calls += 1
        persistent_managers = hass.data.setdefault(usage_module._USAGE_MANAGERS, {})
        persistent_managers[(entry_id, subentry_id)] = published_manager
        raise OSError("usage store unavailable")

    monkeypatch.setattr(usage_module, "async_get_durable_usage", failing_getter)

    manager = await usage_module.async_get_usage(hass, *key)
    same_manager = await usage_module.async_get_usage(hass, *key)

    assert manager is same_manager
    assert calls == 1
    assert key not in hass.data[usage_module._USAGE_MANAGERS]
    assert hass.data[usage_module._VOLATILE_USAGE_MANAGERS][key] is manager
    assert key in hass.data[usage_module._USAGE_GETTER_LOCKS]


async def test_effective_getter_serializes_durable_selection(monkeypatch) -> None:
    """Concurrent callers cannot race persistent and fallback manager selection."""
    hass = SimpleNamespace(data={})
    entered = asyncio.Event()
    release = asyncio.Event()
    active = 0
    max_active = 0

    async def durable_getter(_hass, _entry_id: str, _subentry_id: str):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        entered.set()
        await release.wait()
        active -= 1
        return object()

    monkeypatch.setattr(usage_module, "async_get_durable_usage", durable_getter)

    first = asyncio.create_task(usage_module.async_get_usage(hass, "entry", "agent"))
    await entered.wait()
    second = asyncio.create_task(usage_module.async_get_usage(hass, "entry", "agent"))
    await asyncio.sleep(0)

    assert max_active == 1
    release.set()
    await asyncio.gather(first, second)
    assert max_active == 1



def _timestamp_request(request_id: str, timestamp: object) -> dict:
    return asdict(
        UsageRequest(
            request_id=request_id,
            run_id="run-1",
            timestamp=timestamp,  # type: ignore[arg-type]
            agent_subentry_id="agent",
            provider="openai",
            model="gpt-test",
            api_mode="responses",
            successful=True,
            duration_ms=10,
        )
    )


def _timestamp_run(run_id: str, started_at: object) -> dict:
    return asdict(
        UsageRun(
            run_id=run_id,
            started_at=started_at,  # type: ignore[arg-type]
            completed_at=started_at,  # type: ignore[arg-type]
            duration_ms=10,
            agent_subentry_id="agent",
            home_assistant_conversation_id=None,
            source_device_id=None,
        )
    )


@pytest.mark.asyncio
async def test_initialize_drops_malformed_detail_timestamps_without_losing_valid_rows() -> None:
    """Corrupt request/run timestamps must not abort Usage initialization."""
    now = dt_util.utcnow().isoformat()
    details = FakeStorage(
        {
            "requests": [
                _timestamp_request("valid-request", now),
                _timestamp_request("bad-string-request", "not-a-timestamp"),
                _timestamp_request("bad-type-request", None),
            ],
            "runs": [
                _timestamp_run("valid-run", now),
                _timestamp_run("bad-string-run", "not-a-timestamp"),
                _timestamp_run("bad-type-run", None),
            ],
        }
    )
    manager = UsageManager(
        FakeStorage(),
        FakeStorage(),
        details,
        agent_subentry_id="agent",
    )

    await manager.async_initialize()

    assert [request.request_id for request in manager.requests] == ["valid-request"]
    assert [run.run_id for run in manager.runs] == ["valid-run"]


@pytest.mark.parametrize("invalid", ["not-a-timestamp", "2026-99-99T99:99:99"])
def test_backup_validation_still_rejects_malformed_timestamps(invalid: str) -> None:
    """Recovery semantics must not turn malformed backup timestamps into valid data."""
    with pytest.raises(ValueError, match="usage request metadata is invalid"):
        _usage_request_from_backup(_timestamp_request("bad-request", invalid), "agent")

    with pytest.raises(ValueError, match="usage run metadata is invalid"):
        _usage_run_from_backup(_timestamp_run("bad-run", invalid), "agent")



async def test_runtime_usage_aggregate_stores_use_atomic_writes(
    hass: HomeAssistant,
) -> None:
    """The authoritative aggregate snapshot and legacy mirror are crash-safe."""
    hass.config_entries.async_get_entry.return_value = None
    manager = await async_get_usage(hass, "entry-a", "agent-a")

    totals_store = cast(Any, manager._storage)
    daily_store = cast(Any, manager._daily_storage)

    assert getattr(totals_store, "_io", totals_store)._atomic_writes is True
    assert getattr(daily_store, "_io", daily_store)._atomic_writes is True
