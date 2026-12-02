"""Tests for Usage detail retention and destructive lifecycle paths."""

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
import logging

import pytest

from custom_components.extended_openai_conversation_responses import (
    usage as usage_module,
)
from custom_components.extended_openai_conversation_responses.mutation_outcomes import mutation_failure
from custom_components.extended_openai_conversation_responses.usage import (
    RequestUsage,
    UsageManager,
    UsageRequest,
    UsageRun,
)
from homeassistant.util import dt as dt_util


class DetailStorage:
    """Small detail-store stand-in with observable writes and optional failure."""

    def __init__(self) -> None:
        self.data = None
        self.saves: list[dict] = []
        self.fail_save = False

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data) -> None:
        if self.fail_save:
            raise OSError("detail store unavailable")
        self.data = deepcopy(data)
        self.saves.append(deepcopy(data))


class TotalsStorage:
    async def async_load(self):
        return None

    async def async_save(self, _data) -> None:
        return None


@pytest.mark.parametrize("operation", ["clear", "prune"])
@pytest.mark.parametrize("failure", ["before", "after", "readback"])
async def test_uncertain_detail_mutation_cannot_resurrect_stale_records(operation, failure):
    class SettlementStorage(DetailStorage):
        fail_next = False
        read_failed = False

        async def async_load(self):
            if self.read_failed:
                raise OSError("readback unavailable")
            return await super().async_load()

        async def async_save(self, data):
            if self.fail_next:
                self.fail_next = False
                if failure != "before":
                    await super().async_save(data)
                self.read_failed = failure == "readback"
                raise OSError("write acknowledgement lost")
            await super().async_save(data)

    storage = SettlementStorage()
    old = _request("old", (dt_util.utcnow() - timedelta(days=10)).isoformat())
    storage.data = {"requests": [asdict(old)], "runs": []}
    manager = UsageManager(TotalsStorage(), detail_storage=storage)
    await manager.async_initialize()
    manager.request_retention_days = 1
    manager._last_prune_date = dt_util.utcnow().date().isoformat()
    storage.fail_next = True
    with pytest.raises(OSError) as raised:
        if operation == "clear":
            await manager.async_clear_details(confirm=True)
        else:
            await manager.async_prune_details()
    settlement = mutation_failure(raised.value)
    assert settlement.outcome == {
        "before": "rejected", "after": "committed", "readback": "uncertain"
    }[failure]
    assert settlement.recovery_pending is (failure == "readback")
    assert [item.request_id for item in manager.requests] == (["old"] if failure == "before" else [])
    await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=9))
    assert manager.totals.total_tokens == 9
    ids = {item["request_id"] for item in storage.data["requests"]}
    assert ("old" in ids) is (failure == "before")
    if failure == "readback":
        assert manager.dashboard_storage_warning is not None
        assert not storage.data["requests"]
    storage.read_failed = False
    fresh = UsageManager(TotalsStorage(), detail_storage=storage)
    await fresh.async_initialize()
    assert {item.request_id for item in fresh.requests} == ids


def _request(request_id: str, timestamp: str) -> UsageRequest:
    return UsageRequest(
        request_id=request_id,
        run_id=f"run-{request_id}",
        timestamp=timestamp,
        agent_subentry_id="agent",
        provider="openai",
        model="gpt-test",
        api_mode="responses",
        successful=True,
        duration_ms=1,
    )


def _run(run_id: str, started_at: str) -> UsageRun:
    return UsageRun(
        run_id=run_id,
        started_at=started_at,
        completed_at=started_at,
        duration_ms=1,
        agent_subentry_id="agent",
        home_assistant_conversation_id=None,
        source_device_id=None,
    )


def _manager(
    detail_storage: DetailStorage | None,
    *,
    request_retention_days: int = 30,
    run_retention_days: int = 30,
) -> UsageManager:
    return UsageManager(
        TotalsStorage(),
        detail_storage=detail_storage,
        agent_subentry_id="agent",
        request_retention_days=request_retention_days,
        run_retention_days=run_retention_days,
    )


async def test_backup_filters_expired_details_before_daily_prune() -> None:
    details = DetailStorage()
    source = _manager(details, request_retention_days=7, run_retention_days=7)
    await source.async_initialize()
    now = dt_util.utcnow()
    recent = (now - timedelta(days=1)).isoformat()
    expired = (now - timedelta(days=7, hours=1)).isoformat()
    source.requests = [_request("recent", recent), _request("expired", expired)]
    source.runs = [_run("run-recent", recent), _run("run-expired", expired)]
    source.totals.conversation_count = 2

    exported = await source.async_backup_data()
    destination = _manager(DetailStorage(), request_retention_days=30, run_retention_days=30)
    await destination.async_initialize()
    await destination.async_replace_backup(*UsageManager.validate_backup_data(exported, "agent"))

    assert [item.request_id for item in destination.requests] == ["recent"]
    assert [item.run_id for item in destination.runs] == ["run-recent"]
    assert destination.totals.conversation_count == 2
    assert len(source.requests) == len(source.runs) == 2
    assert not details.saves


async def test_restore_usage_revision_is_stable_across_export_cutoffs(monkeypatch):
    from custom_components.extended_openai_conversation_responses import backup_transfer, transfer
    from tests.test_restore_recovery import _states

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    manager = _manager(DetailStorage(), request_retention_days=7, run_retention_days=14)
    await manager.async_initialize()
    manager.requests = [_request("request", (now - timedelta(days=7) + timedelta(seconds=1)).isoformat())]
    manager.runs = [_run("run", (now - timedelta(days=14) + timedelta(seconds=1)).isoformat())]
    state = _states()[0]

    async def revision():
        exported, stable = await manager.async_restore_preview_data()
        totals, daily, requests, runs = manager.validate_backup_data(exported, "agent")
        snapshot = replace(state, usage_totals=totals, usage_daily=daily, usage_requests=requests,
                           usage_runs=runs, usage_revision=stable)
        return backup_transfer._snapshot_revision(snapshot, (transfer.SECTION_USAGE,)), exported

    before, exported = await revision()
    assert len(exported["requests"]) == len(exported["runs"]) == 1
    now += timedelta(seconds=2)
    after, exported = await revision()
    assert exported["requests"] == exported["runs"] == []
    assert before == after
    await manager.async_record_conversation()
    assert (await revision())[0] != after
    before = (await revision())[0]
    await manager.async_clear_details(confirm=True)
    assert (await revision())[0] != before


async def test_confirmed_clear_repairs_loaded_details_and_reloads_cleanly():
    from custom_components.extended_openai_conversation_responses.persistence_hardening import StorageRepairRequired

    now = dt_util.utcnow().isoformat()
    detail = DetailStorage()
    request = asdict(_request("request", now))
    run = asdict(_run("run", now))
    detail.data = {"requests": [request, request, {"broken": True}], "runs": [run, run]}
    manager = _manager(detail)
    await manager.async_initialize()
    assert manager._details_need_repair
    manager.totals.total_tokens = 21
    before = manager.as_dict(), deepcopy(manager.daily)
    with pytest.raises(StorageRepairRequired):
        await manager.async_backup_data()
    with pytest.raises(ValueError, match="confirmation"):
        await manager.async_clear_details(confirm=False)
    detail.fail_save = True
    with pytest.raises(OSError, match="detail store"):
        await manager.async_clear_details(confirm=True)
    assert manager._details_need_repair and not detail.saves
    detail.fail_save = False
    assert await manager.async_clear_details(confirm=True) == {"deleted_requests": 1, "deleted_runs": 1}
    assert (manager.as_dict(), manager.daily) == before
    assert detail.data == {"requests": [], "runs": []}
    reloaded = _manager(detail)
    await reloaded.async_initialize()
    assert not reloaded._details_need_repair
    assert (await reloaded.async_backup_data())["requests"] == []
    async with reloaded.async_run(home_assistant_conversation_id="conversation"):
        await reloaded.async_record_request(successful=True, usage=RequestUsage(total_tokens=6),
            provider="openai", model="gpt-test", api_mode="responses")
    assert len((await reloaded.async_backup_data())["requests"]) == 1
    assert len((await reloaded.async_backup_data())["runs"]) == 1


@pytest.mark.parametrize("barrier", ["native", "aggregate"])
async def test_confirmed_details_reset_respects_other_corruption_barriers(barrier):
    from custom_components.extended_openai_conversation_responses.persistence_hardening import StorageRepairRequired

    details = DetailStorage()
    manager = _manager(details)
    if barrier == "native":
        async def unreadable():
            raise StorageRepairRequired("Usage")
        details.async_load = unreadable
    else:
        details.data = {"requests": ["broken"]}
    await manager.async_initialize()
    if barrier == "aggregate":
        manager._daily_needs_repair = True
    with pytest.raises(StorageRepairRequired):
        await manager.async_clear_details(confirm=True)
    assert not details.saves


@pytest.mark.parametrize("date_entry", ["intact", "invalid", "orphaned"])
async def test_clear_damaged_run_with_separate_accounting_date(date_entry):
    from custom_components.extended_openai_conversation_responses.persistence_hardening import (
        StorageRepairRequired,
    )

    details = DetailStorage()
    manager = _manager(details)
    await manager.async_initialize()
    async with manager.async_run(home_assistant_conversation_id="conversation"):
        await manager.async_record_request(
            successful=True, usage=RequestUsage(total_tokens=6),
            provider="openai", model="gpt-test", api_mode="responses",
        )
    before = deepcopy(details.data)
    run = details.data["runs"][0]
    run["duration_ms"] = "invalid"
    dates = details.data["run_accounting_dates"]
    assert run["run_id"] in dates
    if date_entry == "invalid":
        dates[run["run_id"]] = "invalid"
    elif date_entry == "orphaned":
        dates["unknown-run"] = dates.pop(run["run_id"])

    reloaded = _manager(details)
    await reloaded.async_initialize()
    assert reloaded._details_need_repair
    aggregates = reloaded.as_dict(), deepcopy(reloaded.daily)
    if date_entry == "intact":
        await reloaded.async_clear_details(confirm=True)
        assert (reloaded.as_dict(), reloaded.daily) == aggregates
        assert details.data == {"requests": [], "runs": []}
        assert (await reloaded.async_backup_data())["runs"] == []
    else:
        with pytest.raises(StorageRepairRequired):
            await reloaded.async_clear_details(confirm=True)
        assert details.data["requests"] == before["requests"]
        assert details.data["runs"][0]["duration_ms"] == "invalid"


async def test_prune_applies_independent_retention_windows_and_persists_survivors() -> None:
    """Request and run detail retention are evaluated independently."""
    details = DetailStorage()
    manager = _manager(
        details,
        request_retention_days=10,
        run_retention_days=30,
    )
    now = dt_util.utcnow()
    manager.requests = [
        _request("recent", (now - timedelta(days=2)).isoformat()),
        _request("expired", (now - timedelta(days=20)).isoformat()),
    ]
    manager.runs = [
        _run("recent-run", (now - timedelta(days=20)).isoformat()),
        _run("expired-run", (now - timedelta(days=40)).isoformat()),
    ]

    result = await manager.async_prune_details()

    assert result == {"deleted_requests": 1, "deleted_runs": 1}
    assert [request.request_id for request in manager.requests] == ["recent"]
    assert [run.run_id for run in manager.runs] == ["recent-run"]
    assert details.data is not None
    assert [item["request_id"] for item in details.data["requests"]] == ["recent"]
    assert [item["run_id"] for item in details.data["runs"]] == ["recent-run"]


async def test_zero_retention_prunes_every_detail_without_saving_when_disabled() -> None:
    """Zero retention means keep no details, while save=False remains purely in-memory."""
    details = DetailStorage()
    manager = _manager(details, request_retention_days=0, run_retention_days=0)
    now = dt_util.utcnow().isoformat()
    manager.requests = [_request("request", now)]
    manager.runs = [_run("run", now)]

    result = await manager.async_prune_details(save=False)

    assert result == {"deleted_requests": 1, "deleted_runs": 1}
    assert manager.requests == []
    assert manager.runs == []
    assert details.saves == []
    assert details.data is None


async def test_clear_without_confirmation_is_non_destructive() -> None:
    """The destructive detail clear cannot proceed without explicit confirmation."""
    details = DetailStorage()
    manager = _manager(details)
    now = dt_util.utcnow().isoformat()
    request = _request("request", now)
    run = _run("run", now)
    manager.requests = [request]
    manager.runs = [run]

    with pytest.raises(ValueError, match="Explicit confirmation is required"):
        await manager.async_clear_details(confirm=False)

    assert manager.requests == [request]
    assert manager.runs == [run]
    assert details.saves == []


async def test_clear_without_detail_store_still_reports_and_clears_live_state() -> None:
    """Managers without detail persistence still support an explicit live clear."""
    manager = _manager(None)
    now = dt_util.utcnow().isoformat()
    manager.requests = [_request("first", now), _request("second", now)]
    manager.runs = [_run("run", now)]

    result = await manager.async_clear_details(confirm=True)
    await manager._async_save_details()

    assert result == {"deleted_requests": 2, "deleted_runs": 1}
    assert manager.requests == []
    assert manager.runs == []


async def test_clear_save_failure_preserves_live_state_and_can_converge() -> None:
    """A failed durable clear stays unpublished, and a later retry can converge."""
    details = DetailStorage()
    manager = _manager(details)
    now = dt_util.utcnow().isoformat()
    request = _request("request", now)
    run = _run("run", now)
    manager.requests = [request]
    manager.runs = [run]
    details.fail_save = True

    with pytest.raises(OSError, match="detail store unavailable"):
        await manager.async_clear_details(confirm=True)

    # Durable-state hardening persists the candidate clear before publishing it.
    assert manager.requests == [request]
    assert manager.runs == [run]
    assert details.data is None

    details.fail_save = False
    result = await manager.async_clear_details(confirm=True)

    assert result == {"deleted_requests": 1, "deleted_runs": 1}
    assert manager.requests == []
    assert manager.runs == []
    assert details.data == {"requests": [], "runs": []}



class DelayedStorage:
    """Store stand-in exposing Home Assistant coalesced-save behavior."""

    def __init__(self) -> None:
        self.data = None
        self.immediate_saves = 0
        self.delayed: list[tuple[object, float]] = []

    async def async_load(self):
        return deepcopy(self.data)

    async def async_save(self, data) -> None:
        self.immediate_saves += 1
        self.data = deepcopy(data)

    def async_delay_save(self, data_func, delay: float = 0) -> None:
        self.delayed.append((data_func, delay))


@pytest.mark.parametrize("expired", [False, True])
async def test_failed_startup_retention_cleanup_preserves_pending_checkpoint(expired, monkeypatch):
    monkeypatch.setattr(usage_module, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.03)

    class FailingPruneStore(usage_module._UsageStore):
        def __init__(self, data):
            self.data = data
            self.pending = None
            self._load_empty = False
            self.fail = True

        async def async_load(self):
            return deepcopy(self.data)

        def async_delay_save(self, callback, delay):
            self.pending = callback
            self._checkpoint_deadline = asyncio.get_running_loop().time() + delay

        async def async_save(self, data):
            self.pending = None
            self._checkpoint_deadline = None
            if self.fail:
                raise OSError("prune write failed")
            self.data = deepcopy(data)

        async def async_read_persisted_details(self):
            self.pending = None
            self._checkpoint_deadline = None
            return await self.async_load()

    timestamp = dt_util.utcnow() - timedelta(days=10 if expired else 0)
    persisted_run = _run("persisted", timestamp.isoformat())
    persisted_run.accounting_date = timestamp.date().isoformat()
    details = FailingPruneStore({
        "requests": [asdict(_request("persisted", timestamp.isoformat()))],
        "runs": [asdict(persisted_run)],
    })
    manager = UsageManager(
        TotalsStorage(), detail_storage=details, request_retention_days=1, run_retention_days=1
    )
    await manager.async_initialize()
    persisted_count = 0 if expired else 1
    assert len(manager.requests) == len(manager.runs) == persisted_count
    manager._last_prune_date = dt_util.utcnow().date().isoformat()
    async with manager.async_run(home_assistant_conversation_id="conversation"):
        await manager.async_record_request(successful=True, usage=RequestUsage(total_tokens=9))
    before = details.pending()
    assert len(before["requests"]) == len(before["runs"]) == persisted_count + 1

    with pytest.raises(OSError, match="prune write failed") as error:
        await manager.async_prune_details()

    assert mutation_failure(error.value).outcome == "rejected"
    assert manager.persistence_status()["detail_checkpoint_retry_pending"]
    assert len(manager.requests) == len(manager.runs) == persisted_count + 1
    assert manager.totals.total_tokens == 9
    details.fail = False
    async with asyncio.timeout(5):
        while details.data != before:
            await asyncio.sleep(0.01)
    await manager.async_prepare_for_deletion()


async def test_routine_usage_persistence_is_owned_and_coalesced_by_manager() -> None:
    """Routine accounting remains off-path without lifecycle patch installation."""
    totals = DelayedStorage()
    daily = DelayedStorage()
    details = DelayedStorage()
    manager = UsageManager(totals, daily, details, agent_subentry_id="agent")
    await manager.async_initialize()

    async with manager.async_run(home_assistant_conversation_id="conversation"):
        await manager.async_record_request(
            successful=True,
            usage=RequestUsage(input_tokens=4, output_tokens=2, total_tokens=6),
            provider="openai",
            model="gpt-test",
            api_mode="responses",
        )

    assert totals.immediate_saves == 0
    assert daily.immediate_saves == 0
    assert details.immediate_saves == 0
    assert totals.delayed and daily.delayed and details.delayed

    # Aggregate callbacks retain the point-in-time snapshot they were scheduled for.
    assert totals.delayed[-1][0]()["total_tokens"] == 6
    assert totals.delayed[-1][0]()["totals_revision"] == daily.delayed[-1][0]()[
        "totals_revision"
    ]

    # Detail serialization remains lazy: the delayed callback reads the latest
    # coherent retained state rather than serializing history on the request path.
    manager.requests.clear()
    detail_payload = details.delayed[-1][0]()
    assert detail_payload["requests"] == []
    (stored_run,) = detail_payload["runs"]
    assert "accounting_date" not in stored_run
    assert detail_payload["run_accounting_dates"] == {
        stored_run["run_id"]: manager.runs[0].accounting_date,
    }


async def test_usage_schedule_failure_falls_back_to_immediate_save(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A broken delayed-save boundary falls back to the supplied save coroutine."""

    class FailingDelayedStorage(DetailStorage):
        def async_delay_save(self, _data_func, _delay: float = 0) -> None:
            raise RuntimeError("scheduler unavailable")

    details = FailingDelayedStorage()
    manager = UsageManager(TotalsStorage(), detail_storage=details)
    calls = 0

    async def save() -> None:
        nonlocal calls
        calls += 1

    with caplog.at_level(logging.ERROR):
        await manager._async_save_safely("request details", save)

    assert calls == 1
    assert "falling back to immediate persistence" in caplog.text


def test_usage_snapshot_rejects_unknown_category() -> None:
    manager = _manager(None)
    with pytest.raises(ValueError, match="Unknown usage persistence category"):
        manager._usage_snapshot("unknown")


async def test_usage_retention_scheduler_is_off_path_and_deduplicated() -> None:
    """Daily retention starts one named background task and avoids duplicate work."""
    manager = _manager(None)
    calls: list[bool] = []
    release = asyncio.Event()

    async def prune(*, save: bool = True):
        calls.append(save)
        await release.wait()
        manager._last_prune_date = dt_util.utcnow().date().isoformat()

    manager.async_prune_details = prune  # type: ignore[method-assign]

    await manager._async_prune_usage_if_due()
    task = manager._prune_task
    assert isinstance(task, asyncio.Task)
    assert task.get_name() == "extended_openai_usage_retention_maintenance"

    await manager._async_prune_usage_if_due()
    assert manager._prune_task is task
    assert calls == []

    await asyncio.sleep(0)
    assert calls == [True]
    release.set()
    await task
    await asyncio.sleep(0)
    assert manager._prune_task is None

    await manager._async_prune_usage_if_due()
    assert manager._prune_task is None
    assert calls == [True]


async def test_usage_retention_scheduler_bounds_same_day_retry(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed background prune retries only after cooldown and at most twice."""
    manager = _manager(None)
    now = 200.0
    monkeypatch.setattr(usage_module.time, "monotonic", lambda: now)
    monkeypatch.setattr(usage_module, "_USAGE_PRUNE_RETRY_SECONDS", 30.0)
    attempts = 0

    async def fail(*, save: bool = True):
        nonlocal attempts
        assert save is True
        attempts += 1
        raise OSError("detail storage unavailable")

    manager.async_prune_details = fail  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR):
        await manager._async_prune_usage_if_due()
        first = manager._prune_task
        assert first is not None
        await first
        await asyncio.sleep(0)

    assert attempts == 1
    assert manager._next_prune_retry == 230.0
    assert "Background usage retention maintenance failed" in caplog.text

    await manager._async_prune_usage_if_due()
    assert attempts == 1

    now = 231.0
    await manager._async_prune_usage_if_due()
    second = manager._prune_task
    assert second is not None
    await second
    await asyncio.sleep(0)
    assert attempts == 2

    now = 1000.0
    await manager._async_prune_usage_if_due()
    assert manager._prune_task is None
    assert attempts == 2


async def test_live_run_zero_retention_deduplicates_metadata_and_preserves_failure() -> None:
    """Zero retention must not change aggregate/run accounting semantics."""
    manager = _manager(
        detail_storage=DetailStorage(),
        request_retention_days=0,
        run_retention_days=0,
    )

    async with manager.async_run() as run:
        await manager.async_record_request(
            successful=True,
            usage=RequestUsage(input_tokens=3, output_tokens=2, total_tokens=5),
            provider="openai",
            model="gpt-test",
            api_mode="responses",
            tool_calls_requested=-4,
        )
        await manager.async_record_request(
            successful=False,
            usage=RequestUsage(total_tokens=2),
            provider="openai",
            model="gpt-test",
            api_mode="responses",
            error_type=None,
            web_search_used=True,
        )

        assert run.request_count == 2
        assert run.successful_request_count == 1
        assert run.failed_request_count == 1
        assert run.tool_call_count == 0
        assert run.models == ["gpt-test"]
        assert run.providers == ["openai"]
        assert run.api_modes == ["responses"]
        assert run.web_search_used is True
        assert run.successful is False
        assert run.error_type == "provider_error"
        assert manager.requests == []

    assert manager.runs == []
    assert manager.totals.conversation_count == 1
    assert manager.totals.api_request_count == 2
    assert manager.totals.failed_request_count == 1
