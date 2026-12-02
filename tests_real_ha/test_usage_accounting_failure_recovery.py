"""Real-HA usage accounting across failed turns and subsequent recovery."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from custom_components.extended_openai_conversation_responses import usage
from custom_components.extended_openai_conversation_responses.const import (
    CONF_CONVERSATION_CONTINUITY,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    CONVERSATION_CONTINUITY_DEVICE,
)
from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
    mutation_failure,
)
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.intent import IntentResponseErrorCode
from homeassistant.util import dt as dt_util
from tests_real_ha.test_cross_feature_acceptance import _agent, _provider, _say, _speech
from tests_real_ha.test_entry_point_contract_matrix import _management

_DEVICE_ID = "usage-accounting-failure-device"


@pytest.fixture
def real_store_io():
    """Select native Store files instead of the acceptance suite's storage double."""
    return True


@pytest.mark.parametrize("failure", ["before", "after", "cancelled"])
async def test_native_detail_checkpoint_settles_before_later_accounting(
    hass,
    real_store_io,
    monkeypatch,
    failure,
):
    agent = await _agent(hass)
    manager = agent._usage
    store = manager._detail_storage
    assert isinstance(store, usage._UsageStore)

    async def record(tokens):
        await manager.async_record_request(
            successful=True,
            usage=usage.RequestUsage(total_tokens=tokens),
        )
        return manager.requests[-1].request_id

    persisted = await record(3)
    await manager._async_save_details()
    pending = await record(5)
    assert store._checkpoint_deadline is not None
    observed_states = []
    manager.async_add_listener(
        lambda: observed_states.append([item.request_id for item in manager.requests])
    )
    native_write = store._async_write_data
    committed = asyncio.Event()
    finish = asyncio.Event()

    async def fail_clear(data):
        if failure == "before":
            raise OSError("before durable replacement")
        await native_write(data)
        if failure == "after":
            raise OSError("after durable replacement")
        committed.set()
        await finish.wait()

    with monkeypatch.context() as patch:
        patch.setattr(store, "_async_write_data", fail_clear)
        operation = manager.async_clear_details(confirm=True)
        if failure == "cancelled":
            task = asyncio.create_task(operation)
            await committed.wait()
            task.cancel()
            finish.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(OSError) as raised:
                await operation
            assert mutation_failure(raised.value).outcome == (
                "rejected" if failure == "before" else "committed"
            )

    assert observed_states == ([] if failure == "before" else [[]])
    survivor = await record(7)
    await manager._async_save_details()
    assert manager.totals.total_tokens == 15
    _, _, fresh_store = usage._durable_usage_stores(
        hass,
        agent.entry.entry_id,
        agent.subentry.subentry_id,
    )
    disk = await fresh_store.async_read_persisted_details()
    assert {item["request_id"] for item in disk["requests"]} == (
        {persisted, pending, survivor} if failure == "before" else {survivor}
    )


@pytest.mark.parametrize("role", ["aggregate", "mirror", "detail"])
async def test_native_failed_routine_checkpoint_recovers_while_idle(
    hass, real_store_io, monkeypatch, role
):
    agent = await _agent(hass)
    manager = agent._usage
    failing = manager._checkpoint_stores[role]
    original_write = usage.PropagatingWriteStore._async_write_data
    attempts = {store: 0 for store in manager._checkpoint_stores.values()}
    monkeypatch.setattr(usage, "_USAGE_SAVE_DELAY_SECONDS", 60)
    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.06)

    async def write(store, data):
        attempts[store] += 1
        if store is failing and attempts[store] == 1:
            raise OSError("native checkpoint fault")
        await original_write(store, data)

    monkeypatch.setattr(usage.PropagatingWriteStore, "_async_write_data", write)
    await manager.async_record_request(
        successful=True, usage=usage.RequestUsage(total_tokens=23)
    )
    pending = manager.persistence_status()
    assert pending[f"{role}_checkpoint_pending"]
    assert not pending["survives_restart"]
    for store in manager._checkpoint_stores.values():
        if store is not failing:
            await store._async_handle_write_data()
    await failing._async_handle_write_data()
    failed = manager.persistence_status()
    assert failed[f"{role}_checkpoint_failed"]
    assert failed[f"{role}_checkpoint_retry_pending"]
    assert failed["survives_restart"] is (role == "mirror")
    async with asyncio.timeout(5):
        while manager.persistence_status().get(f"{role}_checkpoint_failed"):
            await asyncio.sleep(0.01)
    assert manager.persistence_status()["survives_restart"]
    assert attempts[failing] >= 2
    if role == "mirror":
        assert attempts[manager._daily_storage] == 1
    mirror, daily, detail = usage._durable_usage_stores(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    fresh = usage.UsageManager(mirror, daily, detail)
    await fresh.async_initialize()
    assert fresh.totals.total_tokens == fresh.requests[0].total_tokens == 23


async def test_native_pending_checkpoint_cannot_resurrect_a_completed_clear(
    hass, real_store_io, monkeypatch
):
    agent = await _agent(hass)
    manager = agent._usage
    detail = manager._detail_storage
    original_write = usage.PropagatingWriteStore._async_write_data
    attempted_detail_writes = 0
    monkeypatch.setattr(usage, "_USAGE_SAVE_DELAY_SECONDS", 60)
    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.06)

    async def write(store, data):
        nonlocal attempted_detail_writes
        if store is detail:
            attempted_detail_writes += 1
            if attempted_detail_writes == 1:
                raise OSError("native detail checkpoint fault")
        await original_write(store, data)

    monkeypatch.setattr(usage.PropagatingWriteStore, "_async_write_data", write)
    await manager.async_record_request(successful=True)
    await detail._async_handle_write_data()
    assert manager.persistence_status()["detail_checkpoint_retry_pending"]
    assert (await manager.async_clear_details(confirm=True))["deleted_requests"] == 1
    await asyncio.sleep(0.15)
    assert not manager.requests
    assert (await detail.async_read_persisted_details())["requests"] == []
    assert attempted_detail_writes == 2  # Failed checkpoint and committed clear.
    assert "detail_checkpoint_failed" not in manager.persistence_status()


@pytest.mark.parametrize("barrier", ["retention", "quarantine"])
async def test_native_detail_recovery_obeys_current_policy_and_restore_gate(
    hass, real_store_io, monkeypatch, barrier
):
    agent = await _agent(hass)
    manager = agent._usage
    detail = manager._detail_storage
    gate = detail._recovery_gate
    original_write = usage.PropagatingWriteStore._async_write_data
    attempts = 0
    monkeypatch.setattr(usage, "_USAGE_SAVE_DELAY_SECONDS", 60)
    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.06)

    async def write(store, data):
        nonlocal attempts
        if store is detail:
            attempts += 1
            if attempts == 1:
                raise OSError("native detail checkpoint fault")
        await original_write(store, data)

    monkeypatch.setattr(usage.PropagatingWriteStore, "_async_write_data", write)
    await manager.async_record_request(successful=True)
    await detail._async_handle_write_data()
    assert manager.persistence_status()["detail_checkpoint_retry_pending"]
    if barrier == "retention":
        monkeypatch.setattr(manager, "_read_retention", lambda: (0, 0))
    else:
        gate.recovery_required = True
    try:
        async with asyncio.timeout(5):
            while manager._checkpoint_retry_handle or manager._checkpoint_retry_task:
                await asyncio.sleep(0.01)
        if barrier == "retention":
            assert attempts == 2
            assert not manager.requests
            assert (await detail.async_read_persisted_details())["requests"] == []
        else:
            assert attempts == 1
            assert manager.persistence_status()["detail_checkpoint_failed"]
    finally:
        gate.recovery_required = False


@pytest.mark.parametrize(("before", "after"), [(7, 30), (30, 7)])
@pytest.mark.parametrize("phase", ["scan", "serialize"])
async def test_native_detail_retry_rechecks_committed_policy_before_submission(
    hass, real_store_io, monkeypatch, before, after, phase
):
    agent = await _agent(hass, **{
        CONF_USAGE_REQUEST_RETENTION_DAYS: before,
        CONF_USAGE_RUN_RETENTION_DAYS: before,
    })
    manager = agent._usage
    detail = manager._detail_storage
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), Event()
    monkeypatch.setattr(usage, "_USAGE_SAVE_DELAY_SECONDS", 60)
    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 0.02)
    manager._last_prune_date = dt_util.utcnow().date().isoformat()
    await manager.async_record_request(successful=True)
    row = manager.requests[0]
    row.timestamp = (dt_util.utcnow() - timedelta(days=10)).isoformat()
    await manager._async_save_details()

    native_write = usage.PropagatingWriteStore._async_write_data
    attempts = 0
    submitted = []

    async def write(store, data):
        nonlocal attempts
        if store is detail:
            attempts += 1
            if attempts == 1:
                raise OSError("native checkpoint fault")
            submitted.append([record["request_id"] for record in data["data"]["requests"]])
        await native_write(store, data)

    owner = manager if phase == "scan" else usage
    method = "_pruned_detail_state" if phase == "scan" else "_serialize_usage_detail_store"
    original = getattr(owner, method)
    paused = False

    def pause_candidate(*args):
        nonlocal paused
        result = original(*args)
        if not paused:
            paused = True
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return result

    monkeypatch.setattr(usage.PropagatingWriteStore, "_async_write_data", write)
    monkeypatch.setattr(owner, method, pause_candidate)
    manager._schedule_store_snapshot(detail, lambda: manager._usage_snapshot("details"))
    await detail._async_handle_write_data()
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task = manager._checkpoint_retry_task
        subentry = agent.entry.subentries[agent.subentry.subentry_id]
        hass.config_entries.async_update_subentry(agent.entry, subentry, data={
            **subentry.data,
            CONF_USAGE_REQUEST_RETENTION_DAYS: after,
            CONF_USAGE_RUN_RETENTION_DAYS: after,
        })
        assert manager._initialization_retention() == (after, after)
    finally:
        release.set()
    await asyncio.wait_for(task, 5)
    expected = [row.request_id] if after == 30 else []
    assert submitted == [expected]
    assert [record.request_id for record in manager.requests] == expected
    disk = await detail.async_read_persisted_details()
    assert [record["request_id"] for record in disk["requests"]] == expected


@pytest.mark.parametrize("matching", [True, False])
async def test_native_mirror_read_fault_protects_rollback_accounting(
    hass, real_store_io, monkeypatch, matching
):
    agent = await _agent(hass)
    entry_id, subentry_id = agent.entry.entry_id, agent.subentry.subentry_id
    producer = agent._usage
    await producer.async_record_request(successful=True, usage=usage.RequestUsage(total_tokens=5))
    await producer.async_shutdown()

    def stores():
        return usage._durable_usage_stores(hass, entry_id, subentry_id)

    mirror, daily, _ = stores()
    canonical = await daily.async_load()
    revision = canonical["totals_revision"] if matching else "unrelated-generation"
    await mirror.async_save({
        **canonical["totals"],
        "api_request_count": 2,
        "successful_request_count": 2,
        "total_tokens": 14,
        "details": {f"{usage._MIRROR_DETAIL_PREFIX}{revision}": 1, "input_audio_tokens": 2},
    })
    path = Path(mirror.path)
    rollback_bytes = await asyncio.to_thread(path.read_bytes)
    original_load = usage._UsageStore.async_load
    unreadable = True
    failed_reads = 0
    monkeypatch.setattr(usage, "_USAGE_SAVE_DELAY_SECONDS", 60)
    monkeypatch.setattr(usage, "_USAGE_CHECKPOINT_RETRY_SECONDS", 60)

    async def read(store):
        nonlocal failed_reads
        if unreadable and store.key == mirror.key:
            failed_reads += 1
            raise OSError("transient mirror read fault")
        return await original_load(store)

    monkeypatch.setattr(usage._UsageStore, "async_load", read)
    manager = usage.UsageManager(*stores())
    await manager.async_initialize()
    assert failed_reads == 1
    assert manager.persistence_status()["mirror_checkpoint_unverified"]
    await manager.async_record_request(successful=True, usage=usage.RequestUsage(total_tokens=6))
    assert not manager._storage.checkpoint_pending
    await manager._async_save_aggregates()
    assert await asyncio.to_thread(path.read_bytes) == rollback_bytes
    assert manager.persistence_status()["survives_restart"] is False  # Detail write pending.
    await manager.async_shutdown()
    assert manager.persistence_status()["survives_restart"]

    # The canonical checkpoint may advance while the mirror is unreadable.
    # Recover the rollback contribution against the persisted original baseline.
    current = usage.UsageManager(*stores())
    await current.async_initialize()
    assert current.totals.total_tokens == 11
    assert current.persistence_status()["mirror_checkpoint_unverified"]
    unreadable = False
    current._cancel_checkpoint_retry()
    await current._async_retry_checkpoints()
    assert current.totals.total_tokens == (20 if matching else 11)
    assert current.totals.api_request_count == (3 if matching else 2)
    assert sum(day["total_tokens"] for day in current.daily.values()) == 11
    assert current.persistence_status().get("mirror_checkpoint_unverified", False) is not matching
    if matching:
        assert current.totals.details["input_audio_tokens"] == 2
        refreshed = await mirror.async_read_persisted_details()
        assert refreshed["total_tokens"] == 20
    else:
        assert await asyncio.to_thread(path.read_bytes) == rollback_bytes
    await current.async_shutdown()
    restored = usage.UsageManager(*stores())
    await restored.async_initialize()
    assert restored.totals.total_tokens == (20 if matching else 11)
    await restored.async_prepare_for_deletion()


def _assert_recovered_totals(
    usage: Any,
    *,
    successful_requests: int,
    failed_requests: int,
) -> None:
    """Assert exact aggregate counts after one failed and one recovered turn."""
    assert usage.totals.conversation_count == 2
    assert usage.totals.api_request_count == 2
    assert usage.totals.successful_request_count == successful_requests
    assert usage.totals.failed_request_count == failed_requests
    assert len(usage.requests) == 2
    assert len(usage.runs) == 2


async def test_provider_transport_failure_accounts_once_then_next_turn_recovers(
    hass: HomeAssistant,
    monkeypatch: Any,
) -> None:
    """A transport failure must finalize one failed request/run without poisoning the next turn."""
    agent = await _agent(
        hass,
        **{CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_DEVICE},
    )
    usage = agent._usage
    assert usage is not None
    assert usage.totals.conversation_count == 0
    assert usage.totals.api_request_count == 0
    assert usage.requests == []
    assert usage.runs == []

    failed_provider_calls: list[dict[str, Any]] = []

    async def fail_create(**kwargs: Any) -> Any:
        failed_provider_calls.append(deepcopy(kwargs))
        raise ConnectionError("acceptance transport failure")

    monkeypatch.setattr(agent._client.chat.completions, "create", fail_create)

    failed = await _say(
        hass,
        agent,
        "This provider request should fail once.",
        device_id=_DEVICE_ID,
    )
    assert failed.response.error_code is IntentResponseErrorCode.UNKNOWN
    assert len(failed_provider_calls) == 1

    # The provider-request boundary records the raw ConnectionError exactly once.
    # The enclosing conversation boundary deliberately normalizes it to the
    # OpenAI-compatible ProviderTransportError before marking the run failed.
    assert usage.totals.conversation_count == 1
    assert usage.totals.api_request_count == 1
    assert usage.totals.successful_request_count == 0
    assert usage.totals.failed_request_count == 1
    assert len(usage.requests) == 1
    assert len(usage.runs) == 1

    failed_request = usage.requests[0]
    failed_run = usage.runs[0]
    assert failed_request.run_id == failed_run.run_id
    assert failed_request.successful is False
    assert failed_request.error_type == "ConnectionError"
    assert failed_request.request_stage == "initial"
    assert failed_request.tool_calls_requested == 0
    assert failed_run.successful is False
    assert failed_run.error_type == "ProviderTransportError"
    assert failed_run.request_count == 1
    assert failed_run.successful_request_count == 0
    assert failed_run.failed_request_count == 1
    assert failed_run.tool_call_count == 0
    assert failed_run.completed_at is not None

    sent = _provider(monkeypatch, agent, ["Usage accounting recovered cleanly."])
    recovered = await _say(
        hass,
        agent,
        "Retry after the provider failure.",
        conversation_id=failed.conversation_id,
        device_id=_DEVICE_ID,
    )
    assert _speech(recovered) == "Usage accounting recovered cleanly."
    assert len(sent) == 1

    _assert_recovered_totals(
        usage,
        successful_requests=1,
        failed_requests=1,
    )
    recovered_request = usage.requests[1]
    recovered_run = usage.runs[1]
    assert recovered_run.run_id != failed_run.run_id
    assert recovered_request.run_id == recovered_run.run_id
    assert recovered_request.successful is True
    assert recovered_request.error_type is None
    assert recovered_request.request_stage == "initial"
    assert recovered_run.successful is True
    assert recovered_run.error_type is None
    assert recovered_run.request_count == 1
    assert recovered_run.successful_request_count == 1
    assert recovered_run.failed_request_count == 0
    assert recovered_run.tool_call_count == 0
    assert recovered_run.completed_at is not None
    assert usage.latest_run is recovered_run

    # The successful retry must not rewrite the already-finalized failure record.
    assert usage.requests[0] is failed_request
    assert usage.runs[0] is failed_run
    assert failed_request.error_type == "ConnectionError"
    assert failed_run.error_type == "ProviderTransportError"


async def test_post_provider_tool_failure_keeps_request_success_separate_from_run_failure(
    hass: HomeAssistant,
    monkeypatch: Any,
) -> None:
    """A successful API request followed by tool resolution failure must not become a failed API request."""
    agent = await _agent(
        hass,
        **{CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_DEVICE},
    )
    usage = agent._usage
    assert usage is not None

    invented_call = {
        "index": 0,
        "id": "call-usage-invented-tool",
        "type": "function",
        "function": {
            "name": "provider_invented_unadvertised_tool",
            "arguments": "{}",
        },
    }
    failed_wire = _provider(monkeypatch, agent, [invented_call])
    failed = await _say(
        hass,
        agent,
        "Return a tool call that cannot be resolved.",
        device_id=_DEVICE_ID,
    )
    assert failed.response.error_code is IntentResponseErrorCode.UNKNOWN
    assert len(failed_wire) == 1

    # The provider request itself completed successfully and asked for one tool.
    # The overall turn then failed at the local Function Tool resolution boundary.
    assert usage.totals.conversation_count == 1
    assert usage.totals.api_request_count == 1
    assert usage.totals.successful_request_count == 1
    assert usage.totals.failed_request_count == 0
    assert len(usage.requests) == 1
    assert len(usage.runs) == 1

    provider_request = usage.requests[0]
    failed_run = usage.runs[0]
    assert provider_request.run_id == failed_run.run_id
    assert provider_request.successful is True
    assert provider_request.error_type is None
    assert provider_request.request_stage == "initial"
    assert provider_request.tool_calls_requested == 1
    assert failed_run.successful is False
    assert failed_run.error_type == "FunctionNotFound"
    assert failed_run.request_count == 1
    assert failed_run.successful_request_count == 1
    assert failed_run.failed_request_count == 0
    assert failed_run.tool_call_count == 1
    assert failed_run.completed_at is not None

    recovered_wire = _provider(
        monkeypatch,
        agent,
        ["Tool-failure accounting recovered cleanly."],
    )
    recovered = await _say(
        hass,
        agent,
        "Try another ordinary turn after the tool failure.",
        conversation_id=failed.conversation_id,
        device_id=_DEVICE_ID,
    )
    assert _speech(recovered) == "Tool-failure accounting recovered cleanly."
    assert len(recovered_wire) == 1

    _assert_recovered_totals(
        usage,
        successful_requests=2,
        failed_requests=0,
    )
    recovered_request = usage.requests[1]
    recovered_run = usage.runs[1]
    assert recovered_run.run_id != failed_run.run_id
    assert recovered_request.run_id == recovered_run.run_id
    assert recovered_request.successful is True
    assert recovered_request.error_type is None
    assert recovered_request.tool_calls_requested == 0
    assert recovered_run.successful is True
    assert recovered_run.error_type is None
    assert recovered_run.request_count == 1
    assert recovered_run.successful_request_count == 1
    assert recovered_run.failed_request_count == 0
    assert recovered_run.tool_call_count == 0
    assert recovered_run.completed_at is not None
    assert usage.latest_run is recovered_run

    # Recovery must not retroactively classify the first API request as failed.
    assert usage.requests[0] is provider_request
    assert usage.runs[0] is failed_run
    assert provider_request.successful is True
    assert provider_request.error_type is None
    assert failed_run.successful is False
    assert failed_run.error_type == "FunctionNotFound"


@pytest.mark.parametrize("days", [0, 30])
async def test_recovered_storage_policy_updates_live_volatile_manager(
    hass, monkeypatch, days
):
    native_load = usage._UsageStore.async_load

    async def fail_load(_store):
        raise OSError("transient Usage load failure")

    monkeypatch.setattr(usage._UsageStore, "async_load", fail_load)
    agent = await _agent(
        hass,
        usage_request_retention_days=30 if days == 0 else 0,
        usage_run_retention_days=30 if days == 0 else 0,
    )
    fallback = agent._usage
    assert (
        fallback
        is hass.data[usage._VOLATILE_USAGE_MANAGERS][
            (agent.entry.entry_id, agent.subentry.subentry_id)
        ]
    )
    monkeypatch.setattr(usage._UsageStore, "async_load", native_load)
    _provider(monkeypatch, agent, ["First reply"])
    first = await _say(hass, agent, "First turn")
    assert _speech(first) == "First reply"
    if fallback._prune_task:
        await fallback._prune_task
    command = await _management(hass, agent)
    configuration = await command("get")
    await command(
        "save",
        config={
            **configuration["config"],
            "usage_request_retention_days": days,
            "usage_run_retention_days": days,
        },
        revision=configuration["revision"],
    )
    assert fallback.request_retention_days == fallback.run_retention_days == days
    assert fallback.requests == [] and fallback.runs == []
    durable = await usage.async_get_durable_usage(
        hass, agent.entry.entry_id, agent.subentry.subentry_id
    )
    assert durable is not fallback
    await hass.async_block_till_done(wait_background_tasks=True)
    agent = conversation.async_get_agent(hass, agent.entry.entry_id)
    _provider(monkeypatch, agent, ["Second reply"])
    second = await _say(hass, agent, "Next turn", first.conversation_id)
    assert _speech(second) == "Second reply"
    assert agent._usage is fallback
    assert len(fallback.requests) == len(fallback.runs) == (0 if days == 0 else 1)
    assert fallback.totals.api_request_count == 2
    assert await hass.config_entries.async_unload(agent.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
