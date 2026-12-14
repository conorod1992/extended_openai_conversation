"""Stable-CI coverage for Usage storage failure semantics."""

from __future__ import annotations

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import usage
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    usage_daily_page,
    usage_requests_page,
    usage_summary,
)
from homeassistant.core import CoreState
from homeassistant.exceptions import HomeAssistantError
from tests.test_usage_accounting_recovery import FakeStorage


@pytest.mark.parametrize(
    "stored",
    [False, ["old"], {"totals": []}, {"totals": "invalid"}],
)
def test_invalid_aggregate_usage_envelopes_need_repair(stored):
    assert usage._stored_totals_need_repair(stored)
    assert not usage._stored_totals_need_repair({"totals": {"input_tokens": 1}})


@pytest.mark.parametrize(
    ("store_index", "data"),
    [
        (0, {}),
        (0, {"old_unknown_field": 10}),
        (0, {"totals": {"total_tokens": 6}, "damaged": [1]}),
        (1, {}),
        (1, {"totals": {"total_tokens": 6}}),
        (1, {"days": {}, "old_unknown_field": [1]}),
        (1, {"days": {"2026-W01-1": {"total_tokens": 9}}}),
        (1, {"days": {"2026-01-01": {}}}),
        (2, {}),
        (2, {"requests": [], "misspelled_runs": ["valuable data"]}),
    ],
)
async def test_unrecognized_usage_payloads_are_never_overwritten(store_index, data):
    stores = [FakeStorage() for _ in range(3)]
    stores[store_index].data = data
    manager = usage.UsageManager(*stores)
    await manager.async_initialize()
    assert manager.persistence_status()["storage_repair_required"]
    await manager.async_record_request(successful=True, usage=usage.RequestUsage())
    await manager.async_shutdown()
    assert not stores[store_index].save_calls
    assert stores[store_index].data == data


async def test_legacy_partial_rows_keep_canonical_dates_and_management_sentinels():
    day = "0001-01-02"
    manager = usage.UsageManager(
        FakeStorage({"total_tokens": 7}),
        FakeStorage({"days": {day: {"total_tokens": 7}}}),
        FakeStorage({"requests": []}),
    )
    await manager.async_initialize()
    assert manager.daily_available
    assert manager.month_summary("0001-01")["total_tokens"] == 7
    page = await usage_daily_page(
        manager, start_date="0000-01-01", end_date="9999-12-31"
    )
    assert [row["date"] for row in page["days"]] == [day]
    with pytest.raises(HomeAssistantError, match="start date"):
        await usage_daily_page(manager, start_date="2026-W01-1", end_date="9999-12-31")
    with pytest.raises(HomeAssistantError, match="end date"):
        await usage_daily_page(manager, start_date="0000-01-01", end_date="2026-W01-1")


def test_usage_invariants_allow_saturation_legacy_gaps_and_independent_tokens():
    maximum = usage._MAX_USAGE_COUNT
    date = "2026-09-01"
    totals = asdict(
        usage.UsageTotals(
            api_request_count=maximum,
            successful_request_count=maximum,
            failed_request_count=3,
            cached_input_tokens=41,
            reasoning_tokens=17,
        )
    )
    day = usage._empty_day(date)
    day.update(api_request_count=8, successful_request_count=2, failed_request_count=3)
    backup = {"totals": totals, "daily": {date: day}, "requests": [], "runs": []}
    loaded, daily, _, _ = usage.UsageManager.validate_backup_data(backup, "target")
    assert loaded.total_tokens == 0 and loaded.cached_input_tokens == 41
    assert daily[date]["api_request_count"] == 8
    totals["api_request_count"] = maximum - 1
    assert usage._stored_totals_need_repair(totals)
    with pytest.raises(ValueError, match="outcomes exceed api_request_count"):
        usage.UsageManager.validate_backup_data(backup, "target")
    day.update(run_count=2, successful_run_count=2, failed_run_count=1)
    with pytest.raises(ValueError, match="outcomes exceed run_count"):
        usage._validate_usage_day(date, day)
    day.update(failed_run_count=0, web_search_run_count=3)
    with pytest.raises(ValueError, match="web search runs exceed"):
        usage._validate_usage_day(date, day)


async def test_incomplete_or_contradictory_runs_never_publish_as_last_response():
    base = asdict(
        usage.UsageRun(
            run_id="last",
            started_at="2026-09-01T10:00:00+00:00",
            completed_at="2026-09-01T10:00:01+00:00",
            duration_ms=1000,
            agent_subentry_id="agent",
            home_assistant_conversation_id=None,
            source_device_id=None,
        )
    )
    for candidate, error in [
        ({**base, "completed_at": None}, "completed timestamp"),
        ({**base, "failed_request_count": 1}, "outcomes exceed request_count"),
    ]:
        detail = FakeStorage({"runs": [candidate]})
        manager = usage.UsageManager(
            FakeStorage(), detail_storage=detail, run_retention_days=None
        )
        await manager.async_initialize()
        assert manager.latest_run is None
        assert not manager.runs
        with pytest.raises(ValueError, match=error):
            usage.UsageManager.validate_backup_data(
                {
                    "totals": asdict(usage.UsageTotals()),
                    "daily": {},
                    "requests": [],
                    "runs": [candidate],
                },
                "target",
            )
        await manager.async_clear_details(confirm=True)
        assert manager.dashboard_storage_warning is None


def test_usage_optional_count_capture_does_not_invoke_unbounded_fallback():
    def broken_dump(**_kwargs):
        raise ValueError("provider metadata unavailable")

    details = SimpleNamespace(model_dump=broken_dump, accepted_prediction_tokens=4)
    assert list(usage.provider_usage_detail_counts(details)) == []


@pytest.mark.parametrize("legacy_growth", [-1, 4])
async def test_provider_detail_budget_preserves_history_and_standard_measurements(
    legacy_growth,
):
    maximum = usage.MAX_LIFETIME_PROVIDER_USAGE_DETAIL_FIELDS
    stored = {f"input_provider_{index}": 1 for index in range(maximum + legacy_growth)}
    mirror, days, details = (
        FakeStorage({"details": stored}),
        FakeStorage(),
        FakeStorage(),
    )
    manager = usage.UsageManager(mirror, days, details)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True,
        usage=usage.RequestUsage(details={"input_provider_0": 3, "input_new": 5}),
    )
    raw = {
        "cached_tokens": 9,
        **{f"vendor_{index}": 2 for index in range(512)},
        "audio_tokens": 17,
    }
    await manager.async_record_request(
        successful=True, usage=usage.extract_usage({"input_tokens_details": raw})
    )
    counts = manager.as_dict()["details"]
    assert stored.keys() <= counts.keys()
    assert counts["input_provider_0"] == 4
    assert counts["input_cached_tokens"] == 9
    assert counts["input_audio_tokens"] == 17
    assert len(counts) == max(maximum, len(stored)) + 2
    assert manager.provider_details_omitted
    assert usage.OMITTED_PROVIDER_USAGE_DETAILS not in counts
    assert usage_summary(manager)["lifetime"]["details_meta"]["collection_omitted"]
    request = usage_requests_page(manager, None)["requests"][0]
    assert request["details"]["input_audio_tokens"] == 17
    assert (
        request["details_meta"]["has_more"]
        and request["details_meta"]["collection_omitted"]
    )
    assert usage.OMITTED_PROVIDER_USAGE_DETAILS not in request["details"]
    exported = await manager.async_backup_data()
    restored_totals, *_ = usage.UsageManager.validate_backup_data(exported, "updated")
    assert restored_totals.details[usage.OMITTED_PROVIDER_USAGE_DETAILS] == 1
    fresh = usage.UsageManager(mirror, days, details)
    await fresh.async_initialize()
    assert fresh.as_dict()["details"] == counts and fresh.provider_details_omitted
    await manager.async_prepare_for_deletion()


async def test_usage_readback_refuses_a_quarantined_native_store(hass, monkeypatch):
    store = usage._UsageStore(hass, 1, "quarantined.usage")
    store._load_empty = True
    store._checkpoint_deadline = 42
    native = AsyncMock()
    monkeypatch.setattr(usage.PropagatingWriteStore, "async_load", native)
    with pytest.raises(usage.StorageRepairRequired, match="original data"):
        await store.async_read_persisted_details()
    assert store._checkpoint_deadline is None
    native.assert_not_awaited()


async def test_usage_storage_verification_requires_a_recovery_lease(hass):
    with pytest.raises(RuntimeError, match="exclusive quarantined maintenance"):
        await usage.async_verify_rejected_usage_stores(hass, "entry", "agent")


def test_accounting_metadata_cannot_move_a_run_off_its_existing_day():
    run = SimpleNamespace(
        run_id="run",
        accounting_date="2026-10-25",
        completed_at="2026-10-25T01:03:00+00:00",
    )
    assert not usage._restore_stored_run_dates(
        [run], {"run"}, {"run": "2026-10-24"}, discarded_run_ids=set()
    )
    assert run.accounting_date == "2026-10-25"


@pytest.mark.parametrize("storage_role", ["aggregate", "detail"])
async def test_delayed_checkpoint_failure_warns_until_successful_retry(
    hass, monkeypatch, storage_role
):
    checkpoint = usage._UsageStore(hass, 1, "checkpoint.failure")
    other = FakeStorage()
    args = (
        (checkpoint, None, other)
        if storage_role == "aggregate"
        else (other, None, checkpoint)
    )
    manager = usage.UsageManager(*args)
    persisted = {"total_tokens": 13}
    native_write = AsyncMock(side_effect=[OSError("media offline"), None])
    monkeypatch.setattr(usage.PropagatingWriteStore, "_async_write_data", native_write)
    checkpoint._checkpoint_deadline = 10
    with pytest.raises(OSError, match="media offline"):
        await checkpoint._async_write_data(persisted)
    assert checkpoint._checkpoint_deadline is None
    assert manager.persistence_status() == {
        "mode": "durable",
        "survives_restart": False,
        f"{storage_role}_checkpoint_failed": True,
    }
    displayed = "totals" if storage_role == "aggregate" else "details"
    assert f"Usage {displayed} checkpoint failed" in manager.dashboard_storage_warning
    await checkpoint._async_write_data(persisted)
    assert manager.persistence_status() == {"mode": "durable", "survives_restart": True}
    assert manager.dashboard_storage_warning is None


@pytest.mark.asyncio
async def test_usage_store_flushes_explicit_save_during_shutdown(
    hass, monkeypatch
) -> None:
    parent_save = AsyncMock()
    parent_write = AsyncMock()
    monkeypatch.setattr(usage.PropagatingWriteStore, "async_save", parent_save)
    monkeypatch.setattr(
        usage.PropagatingWriteStore,
        "_async_handle_write_data",
        parent_write,
    )
    hass.state = CoreState.stopping
    store = usage._UsageStore(hass, 1, "coverage.usage")

    await store.async_save({"value": 1})

    parent_save.assert_awaited_once_with({"value": 1})
    parent_write.assert_awaited_once()
    assert usage._EXPLICIT_USAGE_SAVE.get() is False


@pytest.mark.asyncio
async def test_usage_store_does_not_force_flush_while_running(
    hass, monkeypatch
) -> None:
    parent_save = AsyncMock()
    parent_write = AsyncMock()
    monkeypatch.setattr(usage.PropagatingWriteStore, "async_save", parent_save)
    monkeypatch.setattr(
        usage.PropagatingWriteStore,
        "_async_handle_write_data",
        parent_write,
    )
    hass.state = CoreState.running
    store = usage._UsageStore(hass, 1, "coverage.usage")

    await store.async_save({"value": 1})

    parent_save.assert_awaited_once()
    parent_write.assert_not_awaited()
    assert usage._EXPLICIT_USAGE_SAVE.get() is False


@pytest.mark.asyncio
async def test_usage_store_explicit_write_failure_propagates_and_resets_context(
    hass, monkeypatch
) -> None:
    monkeypatch.setattr(
        usage.PropagatingWriteStore,
        "async_save",
        AsyncMock(side_effect=OSError("disk full")),
    )
    hass.state = CoreState.running
    store = usage._UsageStore(hass, 1, "coverage.usage")

    with pytest.raises(OSError, match="disk full"):
        await store.async_save({"value": 1})

    assert usage._EXPLICIT_USAGE_SAVE.get() is False


@pytest.mark.asyncio
async def test_usage_store_delayed_write_failure_is_best_effort(
    hass, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(
        usage.PropagatingWriteStore,
        "_async_handle_write_data",
        AsyncMock(side_effect=OSError("disk full")),
    )
    store = usage._UsageStore(hass, 1, "coverage.usage")

    await store._async_handle_write_data()

    assert "Unable to persist delayed usage telemetry" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_payload", [False, True])
async def test_usage_store_explicit_write_handler_failure_is_not_swallowed(
    hass, monkeypatch, owned_payload
) -> None:
    parent_write = AsyncMock(side_effect=OSError("disk full"))
    monkeypatch.setattr(
        usage.PropagatingWriteStore,
        "_async_handle_write_data",
        parent_write,
    )
    store = usage._UsageStore(hass, 1, "coverage.usage")
    token = usage._EXPLICIT_USAGE_SAVE.set(True)
    payload = {"data": {"generation": 1}}
    args = (payload,) if owned_payload else ()
    try:
        with pytest.raises(OSError, match="disk full"):
            await store._async_handle_write_data(*args)
    finally:
        usage._EXPLICIT_USAGE_SAVE.reset(token)
    parent_write.assert_awaited_once_with(*args)
    if owned_payload:
        assert parent_write.await_args.args[0] is payload


@pytest.mark.asyncio
async def test_volatile_usage_storage_is_noop() -> None:
    store = usage._VolatileUsageStorage()

    assert await store.async_load() is None
    assert await store.async_save({"ignored": True}) is None


async def test_damaged_mirror_never_replaces_daily_accounting_or_schedules_retry():
    from unittest.mock import Mock

    legacy = FakeStorage()
    daily = FakeStorage()
    manager = usage.UsageManager(legacy, daily)
    await manager.async_initialize()
    legacy.async_delay_save = Mock()
    daily.async_delay_save = Mock()
    manager._mirror_needs_repair = True
    assert await manager._schedule_aggregate_snapshots()
    daily.async_delay_save.assert_called_once()
    legacy.async_delay_save.assert_not_called()
    manager._mark_checkpoint_failed("mirror")
    assert not manager._can_retry_checkpoint("mirror")
    assert manager._checkpoint_retry_handle is None
    await manager._async_verify_legacy_mirror()
    assert not legacy.save_calls


async def test_checkpoint_notifications_only_on_status_transitions(monkeypatch):
    from unittest.mock import Mock

    manager = usage.UsageManager(FakeStorage())
    await manager.async_initialize()
    notify = Mock()
    monkeypatch.setattr(manager, "_notify", notify)
    try:
        manager._report_routine_checkpoint("aggregate", False)
        manager._report_routine_checkpoint("aggregate", False)
        notify.assert_called_once()
        manager._report_routine_checkpoint("aggregate", True)
        assert notify.call_count == 2
        assert not manager._checkpoint_failures
    finally:
        manager._cancel_checkpoint_retry()


@pytest.mark.parametrize("volatile", [True, False])
async def test_checkpoint_error_is_retryable_only_for_durable_storage(volatile):
    manager = usage.UsageManager(
        usage._VolatileUsageStorage() if volatile else FakeStorage()
    )
    await manager.async_initialize()
    save = AsyncMock(side_effect=OSError("unavailable"))
    try:
        await manager._async_save_safely("request aggregates", save)
        save.assert_awaited_once()
        assert ("aggregate" in manager._checkpoint_failures) is not volatile
    finally:
        manager._cancel_checkpoint_retry()


async def test_prune_retry_cannot_duplicate_or_restart_during_shutdown():
    manager = usage.UsageManager(FakeStorage())
    await manager.async_initialize()
    try:
        manager._schedule_prune_retry()
        first = manager._prune_retry_handle
        assert first is not None
        manager._schedule_prune_retry()
        assert manager._prune_retry_handle is first
    finally:
        manager._cancel_prune_retry()
    await manager.async_shutdown()
    manager._schedule_prune_retry()
    assert manager._prune_retry_handle is None


async def test_local_run_count_does_not_cache_a_replaced_snapshot(monkeypatch):
    manager = usage.UsageManager(FakeStorage(), run_retention_days=None)
    await manager.async_initialize()
    local = SimpleNamespace(request_count=0, accounting_date="2026-01-03")
    manager.runs = [local]
    count = usage._count_local_runs

    def replace_before_return(*args):
        manager.runs = [SimpleNamespace(request_count=1)]
        return count(*args)

    with monkeypatch.context() as patch:
        patch.setattr(usage, "_count_local_runs", replace_before_return)
        assert await manager.async_count_local_runs("2026-01-01", "2026-01-31") == 1
    assert await manager.async_count_local_runs("2026-01-01", "2026-01-31") == 0
