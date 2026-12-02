"""Usage preserves independently durable checkpoints and legacy evidence."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import usage
from custom_components.extended_openai_conversation_responses.usage import (
    RequestUsage,
    UsageManager,
)
from tests.test_usage_accounting_recovery import (
    FailingCheckpointStorage,
    FakeStorage,
    _wait_for_checkpoint,
)


@pytest.mark.parametrize("fail_aggregate", [False, True])
async def test_usage_shutdown_reports_every_failed_store(fail_aggregate):
    mirror = FakeStorage()
    daily = FailingCheckpointStorage()
    details = FailingCheckpointStorage()
    manager = UsageManager(mirror, daily, details)
    await manager.async_initialize()
    await manager.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=7)
    )
    old_details = deepcopy(details.data)
    daily.remaining_failures = int(fail_aggregate)
    details.remaining_failures = 1

    if fail_aggregate:
        with pytest.raises(ExceptionGroup, match="Usage shutdown checkpoints") as error:
            await manager.async_shutdown()
        assert len(error.value.exceptions) == 2
        assert all(isinstance(item, OSError) for item in error.value.exceptions)
    else:
        with pytest.raises(OSError, match="checkpoint unavailable"):
            await manager.async_shutdown()

    status = manager.persistence_status()
    assert status["detail_checkpoint_failed"]
    assert bool(status.get("aggregate_checkpoint_failed")) is fail_aggregate
    assert not status["survives_restart"]
    assert daily.data["totals"]["total_tokens"] == 7
    assert details.data == old_details


@pytest.mark.parametrize(
    ("readback", "fail_first_write"),
    [("missing", False), ("same", False), ("corrupted", False), ("same", True)],
)
async def test_usage_rechecks_previously_unreadable_mirror(
    monkeypatch, readback, fail_first_write
):
    mirror, daily = FakeStorage(), FailingCheckpointStorage()
    initial = UsageManager(mirror, daily)
    await initial.async_initialize()
    await initial.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=5)
    )
    if readback == "missing":
        mirror.data = None
    elif readback == "corrupted":
        mirror.data["totals_revision"] = 42
    original = deepcopy(mirror.data)
    load = mirror.async_load

    async def unreadable():
        raise OSError("temporarily unavailable")

    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.02)
    monkeypatch.setattr(mirror, "async_load", unreadable)
    current = UsageManager(mirror, daily)
    await current.async_initialize()
    try:
        assert "could not be verified" in current.dashboard_storage_warning
        await current.async_record_request(
            successful=True, usage=RequestUsage(total_tokens=3)
        )
        assert daily.data["totals"]["total_tokens"] == 8
        assert mirror.data == original

        prior_writes = daily.attempted_writes
        daily.remaining_failures = int(fail_first_write)
        monkeypatch.setattr(mirror, "async_load", load)
        if readback == "corrupted":
            await _wait_for_checkpoint(
                lambda: (
                    current.persistence_status().get("mirror_checkpoint_unavailable")
                    and not current.persistence_status().get(
                        "mirror_checkpoint_retry_pending"
                    )
                )
            )
            assert mirror.data == original
        else:
            await _wait_for_checkpoint(
                lambda: mirror.data is not None and mirror.data["total_tokens"] == 8
            )
            assert daily.attempted_writes - prior_writes >= (
                3 if fail_first_write else 1
            )
            assert current.dashboard_storage_warning is None
            assert mirror.data["totals_revision"] == daily.data["totals_revision"]
        assert current.totals.total_tokens == 8
    finally:
        await current.async_prepare_for_deletion()


async def test_damaged_compatibility_copy_warns_without_losing_daily_usage():
    mirror = FakeStorage({"total_tokens": "not a count"})
    daily = FakeStorage()
    initial = UsageManager(FakeStorage(), daily)
    await initial.async_initialize()
    await initial.async_record_request(
        successful=True, usage=RequestUsage(total_tokens=13)
    )

    restarted = UsageManager(mirror, daily)
    await restarted.async_initialize()
    assert "Rolling back may show older totals" in restarted.dashboard_storage_warning
    assert restarted.persistence_status()["survives_restart"]
    assert restarted.totals.total_tokens == 13
    await restarted.async_shutdown()
    assert mirror.data == {"total_tokens": "not a count"}
