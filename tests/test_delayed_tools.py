"""Regression tests for durable delayed Function Tools."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
import errno
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import atomicwrites
import pytest

from custom_components.extended_openai_conversation_responses import delayed_tools
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.conversation import (
    _ACTIVE_FUNCTION_CONFIG,
    _ACTIVE_GUEST_POLICY,
    _ACTIVE_LLM_CONTEXT,
    _ACTIVE_REQUEST_CONFIG_DATA,
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    _AGENT_RETRY_SECONDS,
    _DELAYED_EXECUTION_MARKER,
    _EXECUTING,
    _MAX_AGENT_RETRIES,
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolCall,
    DelayedToolManager,
    ScheduledActionOwner,
    _delay_as_timedelta,
    async_setup_delayed_tools,
    tool_definition_fingerprint,
)
from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from homeassistant.components import conversation
from homeassistant.core import Context, CoreState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util


def _entity(hass):
    return SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )


def _record(*, status: str = "pending", retry_count: int = 0) -> DelayedToolCall:
    now = dt_util.utcnow()
    return DelayedToolCall(
        call_id="call-1",
        entry_id="entry",
        subentry_id="agent",
        tool_name="control_light",
        arguments={"delay": {"seconds": 5}, "value": 1},
        due_at=(now - timedelta(seconds=1)).isoformat(),
        created_at=(now - timedelta(seconds=6)).isoformat(),
        user_id="user-1",
        device_id="device-1",
        status=status,
        retry_count=retry_count,
        definition_fingerprint=tool_definition_fingerprint(_valid_tool()),
    )


def test_delay_normalization_accepts_ha_time_period_shapes() -> None:
    """Delay persistence uses the same shapes accepted by HA script delays."""
    assert _delay_as_timedelta({"minutes": 1, "seconds": 5}) == timedelta(seconds=65)
    assert _delay_as_timedelta("00:00:03") == timedelta(seconds=3)

    with pytest.raises(HomeAssistantError, match="Invalid Function Tool delay"):
        _delay_as_timedelta("not-a-duration")


@pytest.mark.parametrize(
    "value",
    [
        True,
        False,
        {"seconds": False},
        {"fortnights": 0},
        float("inf"),
        {"seconds": float("nan")},
        "00:00:0.0000001",
        {"milliseconds": 0.0001},
        "1e-999",
        {"minutes": 1, "seconds": -60},
    ],
)
def test_invalid_or_unrepresentable_duration_never_normalizes_to_zero(value):
    with pytest.raises(HomeAssistantError, match="Invalid Function Tool delay"):
        _delay_as_timedelta(value)


def test_retry_counter_rejects_boolean_but_preserves_missing_legacy_default():
    raw = _record().as_dict()
    raw.pop("retry_count")
    assert DelayedToolCall.from_dict(raw).retry_count == 0
    with pytest.raises(ValueError, match="retry_count"):
        DelayedToolCall.from_dict({**raw, "retry_count": True})


async def test_explicit_null_queue_is_quarantined_and_preserved(hass) -> None:
    from custom_components.extended_openai_conversation_responses import delayed_tools

    manager = DelayedToolManager(hass)
    path = Path(manager._store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    await manager._store.async_save(None)
    evidence = path.read_bytes()

    await manager.async_setup()

    assert manager._quarantined
    assert not manager._records
    assert not manager._tasks
    with pytest.raises(ValueError, match="Scheduled Actions storage needs repair"):
        await manager._store.async_save({"calls": []})
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    with pytest.raises(ValueError, match="Scheduled Actions storage needs repair"):
        await delayed_tools.async_prune_orphaned_delayed_calls(hass)
    assert manager._quarantined and not manager._tasks
    assert path.read_bytes() == evidence


@pytest.mark.parametrize(
    "envelope",
    [
        {"version": 3, "minor_version": 1, "data": {"calls": []}},
        {"version": 1, "minor_version": 1},
    ],
    ids=["future-format", "missing-data"],
)
async def test_unreadable_native_queue_envelope_is_preserved(hass, envelope):
    manager = DelayedToolManager(hass)
    path = Path(manager._store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = json.dumps({"key": manager._store.key, **envelope}).encode()
    path.write_bytes(evidence)

    await manager.async_setup()

    assert not manager.available
    assert not manager._records
    assert not manager._tasks
    with pytest.raises(HomeAssistantError, match="repair the saved data"):
        await manager.async_schedule(
            _entity(hass), "control_light", {"delay": {"seconds": 30}}, None
        )
    assert path.read_bytes() == evidence


@pytest.mark.parametrize("arguments", [{"value": float("nan")}, {"value": object()}])
async def test_non_json_scheduled_arguments_never_claim_queue_space(hass, arguments):
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())

    with pytest.raises(HomeAssistantError, match="bounded JSON"):
        await manager.async_schedule(
            _entity(hass), "control_light", arguments, None,
            execution_delay={"seconds": 30},
        )

    manager._store.async_save.assert_not_awaited()
    assert not manager._records and not manager._tasks


async def test_scheduler_rechecks_availability_after_waiting_for_queue_lock(hass):
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    async with manager._lock:
        scheduling = asyncio.create_task(
            manager.async_schedule(
                _entity(hass), "control_light", {"delay": {"seconds": 30}}, None
            )
        )
        await asyncio.sleep(0)
        assert not scheduling.done()
        manager._invalidate_after_unreadable_store()

    with pytest.raises(HomeAssistantError, match="scheduler is unavailable"):
        await scheduling
    assert not Path(manager._store.path).exists()
    assert not manager._tasks


@pytest.mark.parametrize("catch_up", [False, True])
@pytest.mark.parametrize(
    ("delay", "error"),
    [
        ({"days": 4_000_000}, "exceeds the supported scheduling range"),
        ({"seconds": 10**80}, "Invalid Function Tool delay"),
    ],
    ids=["due-at-overflow", "duration-overflow"],
)
async def test_schedule_rejects_overflow_before_save_or_waiter(
    hass, monkeypatch, delay, error, catch_up
) -> None:
    manager = DelayedToolManager(hass)
    manager._started = manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)

    with pytest.raises(HomeAssistantError, match=error):
        await manager.async_schedule(
            _entity(hass),
            "control_light",
            {"delay": delay},
            None,
            function_tool={**_valid_tool(), "delay_catch_up": catch_up},
        )

    manager._store.async_save.assert_not_awaited()
    arm.assert_not_called()
    assert manager._records == {}


def test_delay_normalization_wraps_core_conversion_overflow(monkeypatch) -> None:
    from homeassistant.helpers import config_validation as cv

    monkeypatch.setattr(cv, "time_period", MagicMock(side_effect=OverflowError))
    with pytest.raises(HomeAssistantError, match="Invalid Function Tool delay"):
        _delay_as_timedelta("9999999999999999:00:00")


@pytest.mark.parametrize("catch_up", [False, True])
async def test_schedule_expiry_overflow_depends_on_catch_up(
    hass, monkeypatch, catch_up
) -> None:
    now = datetime(9999, 12, 31, 23, 45, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    manager = DelayedToolManager(hass)
    manager._started = manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)
    arguments = (_entity(hass), "control_light", {"delay": {"seconds": 5}}, None)
    function_tool = {**_valid_tool(), "delay_catch_up": catch_up}
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.functions.native.NativeFunction.async_authorize_scheduled_services",
        AsyncMock(),
    )

    if catch_up:
        record = await manager.async_schedule(*arguments, function_tool=function_tool)
        assert record.due_at == "9999-12-31T23:45:05+00:00"
        assert record.expires_at is None
        manager._store.async_save.assert_awaited_once()
        arm.assert_called_once_with(record.call_id)
    else:
        with pytest.raises(
            HomeAssistantError, match="exceeds the supported scheduling range"
        ):
            await manager.async_schedule(*arguments, function_tool=function_tool)
        manager._store.async_save.assert_not_awaited()
        arm.assert_not_called()
        assert manager._records == {}


async def test_schedule_is_persisted_before_becoming_live(hass) -> None:
    """A failed Store write must not leave a volatile scheduled action behind."""
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    context = SimpleNamespace(context=Context(user_id="user-1"), device_id="device-1")

    record = await manager.async_schedule(
        _entity(hass),
        "control_light",
        {"delay": {"seconds": 30}, "value": 1},
        context,
    )

    manager._store.async_save.assert_awaited_once()
    assert manager._records[record.call_id] == record
    assert record.user_id == "user-1"
    assert record.device_id == "device-1"

    failing = DelayedToolManager(hass)
    failing._setup_complete = True
    failing._store = SimpleNamespace(
        async_save=AsyncMock(side_effect=OSError("storage unavailable"))
    )
    with pytest.raises(OSError, match="storage unavailable"):
        await failing.async_schedule(
            _entity(hass),
            "control_light",
            {"delay": {"seconds": 30}},
            context,
        )
    assert failing._records == {}


async def test_scheduled_waiter_drops_request_context_after_edit_and_revert(
    hass, monkeypatch
):
    """The real waiter executes A again after A/B/A, without request-owned state."""
    manager = DelayedToolManager(hass)
    manager._started = manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    original = {"prompt": "A", "function_groups": []}
    subentry = SimpleNamespace(subentry_type="conversation", data=original)
    hass.config_entries.async_get_entry.return_value = SimpleNamespace(
        disabled_by=None, subentries={"agent": subentry}
    )
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    tool = _valid_tool()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [tool],
    )
    sleeping, due = asyncio.Event(), asyncio.Event()
    clock = [dt_util.utcnow()]
    monkeypatch.setattr(dt_util, "utcnow", lambda: clock[0])

    async def wait_until_due(delay):
        sleeping.set()
        await due.wait()
        clock[0] += timedelta(seconds=delay)

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        wait_until_due,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.functions.native.NativeFunction.async_authorize_scheduled_services",
        AsyncMock(),
    )
    arbitrary_request_state = ContextVar("request_only_test_state", default=None)
    observed = []

    async def execute(*_args):
        ExtendedOpenAIAgentEntity._assert_no_aba_configuration(agent)
        observed.append(
            (
                _ACTIVE_REQUEST_CONFIG_DATA.get(),
                _ACTIVE_LLM_CONTEXT.get(),
                arbitrary_request_state.get(),
            )
        )

    agent = SimpleNamespace(subentry=subentry, _execute_function_tool=execute)
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: agent)
    config_token = _ACTIVE_REQUEST_CONFIG_DATA.set(original)
    llm_token = _ACTIVE_LLM_CONTEXT.set(object())
    arbitrary_token = arbitrary_request_state.set("must not survive")
    try:
        record = await manager.async_schedule(
            _entity(hass),
            "control_light",
            {"delay": {"seconds": 1}},
            SimpleNamespace(context=Context(user_id="user-1")),
            function_tool=tool,
        )
        waiter = manager._tasks[record.call_id]
        await sleeping.wait()
        subentry.data = {"prompt": "B"}
        subentry.data = dict(original)
        due.set()
        await asyncio.wait_for(waiter, timeout=1)
        assert _ACTIVE_REQUEST_CONFIG_DATA.get() is original
        assert arbitrary_request_state.get() == "must not survive"
    finally:
        arbitrary_request_state.reset(arbitrary_token)
        _ACTIVE_LLM_CONTEXT.reset(llm_token)
        _ACTIVE_REQUEST_CONFIG_DATA.reset(config_token)
    assert observed == [(None, None, None)]
    assert record.call_id not in manager._records


async def test_schedule_reconciles_after_lost_store_acknowledgement(hass) -> None:
    """A schedule is returned once a second write confirms durability."""
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    persisted: dict[str, Any] = {}

    async def save(payload: dict[str, Any]) -> None:
        first_write = not persisted
        persisted.clear()
        persisted.update(payload)
        if first_write:
            raise OSError("directory fsync acknowledgement failed")

    async def load() -> dict[str, Any]:
        return persisted

    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock(side_effect=save), async_load=load)
    context = SimpleNamespace(context=Context(user_id="user-1"), device_id="device-1")

    scheduled = await manager.async_schedule(
        _entity(hass),
        "control_light",
        {"delay": {"seconds": 30}, "value": 1},
        context,
    )

    assert manager._records == {scheduled.call_id: scheduled}
    assert persisted["calls"] == [scheduled.as_dict()]
    assert manager._store.async_save.await_count == 2


async def test_delayed_state_transitions_reconcile_after_lost_acknowledgement(
    hass,
) -> None:
    """Execution tombstones and removals adopt the Store's replaced generation."""
    pending = _record()
    persisted: dict[str, Any] = {"calls": [pending.as_dict()]}

    async def save_then_fail(payload: dict[str, Any]) -> None:
        persisted.clear()
        persisted.update(payload)
        raise OSError("directory fsync acknowledgement failed")

    async def load() -> dict[str, Any]:
        return persisted

    manager = DelayedToolManager(hass)
    manager._records = {pending.call_id: pending}
    manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=save_then_fail, async_load=load)

    with pytest.raises(OSError, match="directory fsync acknowledgement failed"):
        await manager._async_replace_record(replace(pending, status=_EXECUTING))
    # Startup semantics discard an executing tombstone rather than replay it.
    assert manager._records == {}
    assert persisted["calls"][0]["status"] == _EXECUTING

    persisted["calls"] = [pending.as_dict()]
    manager._records = {pending.call_id: pending}
    assert not await manager._async_discard(pending.call_id, "test cancellation")
    assert manager._records == {}
    assert persisted["calls"] == []
    assert pending.call_id in manager._cleanup

    manager._store.async_save = AsyncMock()
    assert await manager._async_discard(pending.call_id, "test cancellation")
    manager._store.async_save.assert_awaited_once_with({"calls": []})
    assert not manager._cleanup


@pytest.mark.parametrize("lost_claim_ack", [False, True])
@pytest.mark.parametrize("renamed_satellite", [False, True])
async def test_due_call_uses_current_tool_and_current_exposure(
    hass, monkeypatch, lost_claim_ack, renamed_satellite
) -> None:
    """Execution re-resolves the tool, exposure, and saved satellite identity."""
    from custom_components.extended_openai_conversation_responses.delayed_tools import er
    from custom_components.extended_openai_conversation_responses.request_origin import get_request_satellite

    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    record = _record()
    if renamed_satellite:
        record = replace(
            record, device_id=None, satellite_id="assist_satellite.old",
            satellite_identity=("example", "speaker"),
        )
        lookup = MagicMock(return_value="assist_satellite.current")
        monkeypatch.setattr(er, "async_get", lambda _: SimpleNamespace(async_get_entity_id=lookup))
    manager._records = {record.call_id: record}
    persisted = {"calls": [record.as_dict()]}
    claim_writes = 0
    acknowledged_claim = False
    dispatch_acknowledgements = []

    async def save(payload):
        nonlocal claim_writes, acknowledged_claim
        persisted.update(payload)
        if payload["calls"] and payload["calls"][0]["status"] == _EXECUTING:
            claim_writes += 1
            if lost_claim_ack and claim_writes == 1:
                raise OSError("claim acknowledgement failed after replace")
            acknowledged_claim = True

    manager._store = SimpleNamespace(
        async_save=AsyncMock(side_effect=save),
        async_load=AsyncMock(return_value=persisted),
    )

    latest_subentry = SimpleNamespace(subentry_type="conversation", data={})
    latest_entry = SimpleNamespace(
        disabled_by=None, subentries={"agent": latest_subentry}
    )
    hass.config_entries.async_get_entry = MagicMock(return_value=latest_entry)
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))

    current_tool = {
        "enabled": True,
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [current_tool],
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.get_exposed_entities",
        lambda _hass: [{"entity_id": "light.current"}],
    )

    async def execute(*_args):
        dispatch_acknowledgements.append(acknowledged_claim)
        assert get_request_satellite() == ("assist_satellite.current" if renamed_satellite else None)
        return object()

    agent = SimpleNamespace(_execute_function_tool=AsyncMock(side_effect=execute))
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: agent)

    retry = await manager._async_execute_due(record.call_id)

    assert retry is False
    assert record.call_id not in manager._records
    assert persisted["calls"] == []
    assert await manager._async_execute_due(record.call_id) is False
    agent._execute_function_tool.assert_awaited_once()
    assert dispatch_acknowledgements == [True]
    called_tool, tool_input, context, exposed = (
        agent._execute_function_tool.await_args.args
    )
    assert called_tool is current_tool
    assert isinstance(tool_input, llm.ToolInput)
    assert tool_input.tool_args == record.arguments
    assert context.context.user_id == "user-1"
    assert context.device_id == (None if renamed_satellite else "device-1")
    if renamed_satellite:
        lookup.assert_called_once_with("assist_satellite", "example", "speaker")
    assert getattr(context, _DELAYED_EXECUTION_MARKER) is True
    assert exposed == [{"entity_id": "light.current"}]
    assert manager._store.async_save.await_count == 2 + int(lost_claim_ack)


@pytest.mark.parametrize(
    "fault",
    [
        "persistent-write-failure",
        "expired-before-confirmation",
        "expired-during-confirmation",
        "expired-during-first-write",
        "clock-reversed-before-confirmation",
    ],
)
async def test_visible_claim_with_failed_directory_sync_cannot_dispatch(
    hass, monkeypatch, fault
) -> None:
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    utcnow = dt_util.utcnow()
    record = replace(_record(), expires_at=(utcnow + timedelta(seconds=1)).isoformat())
    await manager._async_save_records_transactionally({record.call_id: record})
    path = Path(manager._store.path)
    original_pending = path.read_bytes()
    current_tool = {
        "enabled": True,
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    hass.config_entries.async_get_entry = MagicMock(
        return_value=SimpleNamespace(
            disabled_by=None,
            subentries={
                "agent": SimpleNamespace(subentry_type="conversation", data={})
            },
        )
    )
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [current_tool],
    )
    run = AsyncMock()
    monkeypatch.setattr(
        manager,
        "_resolve_agent",
        lambda *_args: SimpleNamespace(_execute_function_tool=run),
    )
    sync_directory = atomicwrites._sync_directory
    written_statuses = []

    def sync_with_fault(directory):
        nonlocal utcnow
        calls = json.loads(path.read_bytes())["data"]["calls"]
        written_statuses.append(calls[0]["status"] if calls else None)
        if len(written_statuses) == 1:
            if fault == "clock-reversed-before-confirmation":
                utcnow -= timedelta(seconds=10)
            if fault in {"expired-before-confirmation", "expired-during-first-write"}:
                utcnow += timedelta(seconds=2)
            if fault != "expired-during-first-write":
                raise OSError(errno.EIO, "directory sync failed after rename")
        elif fault == "persistent-write-failure":
            raise OSError(errno.EIO, "directory sync failed after rename")
        elif fault == "expired-during-confirmation" and len(written_statuses) == 2:
            utcnow += timedelta(seconds=2)
        sync_directory(directory)

    with monkeypatch.context() as patch:
        patch.setattr(dt_util, "utcnow", lambda: utcnow)
        patch.setattr(atomicwrites, "_sync_directory", sync_with_fault)
        retry = await manager._async_execute_due(record.call_id)
    run.assert_not_awaited()
    saved = (await manager._store.async_load())["calls"]
    restarted = DelayedToolManager(hass)
    await restarted.async_setup()
    if fault == "clock-reversed-before-confirmation":
        assert retry
        assert written_statuses == [_EXECUTING, "pending"]
        assert restarted._records[record.call_id] == record
        return
    assert record.call_id not in restarted._records
    if fault != "persistent-write-failure":
        assert not retry
        assert not saved
        expected_claims = 2 if fault == "expired-during-confirmation" else 1
        assert written_statuses == [_EXECUTING] * expected_claims + [None]
        return

    assert written_statuses == [_EXECUTING, _EXECUTING]
    assert saved[0]["status"] == _EXECUTING
    # If a host crash instead restored the last synced generation, it is safe
    # to try the pending action because the unconfirmed claim never dispatched.
    path.write_bytes(original_pending)
    recovered = DelayedToolManager(hass)
    await recovered.async_setup()
    monkeypatch.setattr(dt_util, "utcnow", lambda: utcnow)
    assert await recovered._async_claim_due(record.call_id) == "claimed"


@pytest.mark.parametrize(
    ("inherited_policy", "live_policy"),
    [
        (
            GuestCapabilityPolicy(
                True, configured_tool_names=frozenset({"control_light"})
            ),
            GuestCapabilityPolicy(True, configured_tool_names=frozenset()),
        ),
        (
            GuestCapabilityPolicy(
                True, configured_tool_names=frozenset({"control_light"})
            ),
            GuestCapabilityPolicy.unrestricted(),
        ),
        (
            None,
            GuestCapabilityPolicy(True, configured_tool_names=frozenset()),
        ),
    ],
)
async def test_due_call_uses_live_guest_policy_not_inherited_request_policy(
    hass,
    monkeypatch,
    inherited_policy: GuestCapabilityPolicy | None,
    live_policy: GuestCapabilityPolicy,
) -> None:
    """In-process and recovered delayed calls authorize from the same live policy."""
    manager = DelayedToolManager(hass)
    record = _record()
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.config_entries.async_get_entry = MagicMock(
        return_value=SimpleNamespace(
            disabled_by=None,
            subentries={
                "agent": SimpleNamespace(subentry_type="conversation", data={})
            },
        )
    )
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))

    current_tool = {
        "enabled": True,
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [current_tool],
    )

    observed: list[GuestCapabilityPolicy] = []
    observed_function_configs: list[Any] = []

    class GuestAwareAgent:
        def _resolve_live_guest_policy(self) -> GuestCapabilityPolicy:
            return live_policy

        def _effective_guest_policy(self) -> GuestCapabilityPolicy:
            return ExtendedOpenAIAgentEntity._effective_guest_policy(self)  # type: ignore[arg-type]

        async def _execute_function_tool(self, *_args) -> object:
            observed.append(self._effective_guest_policy())
            observed_function_configs.append(_ACTIVE_FUNCTION_CONFIG.get())
            return object()

    agent = GuestAwareAgent()
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: agent)

    token = _ACTIVE_GUEST_POLICY.set(inherited_policy)
    function_config = ([{"spec": {"name": "control_light"}}], [{"id": "old-group"}])
    function_token = _ACTIVE_FUNCTION_CONFIG.set(function_config)
    try:
        assert await manager._async_execute_due(record.call_id) is False
        assert _ACTIVE_GUEST_POLICY.get() is inherited_policy
        assert _ACTIVE_FUNCTION_CONFIG.get() is function_config
    finally:
        _ACTIVE_FUNCTION_CONFIG.reset(function_token)
        _ACTIVE_GUEST_POLICY.reset(token)

    assert observed == [live_policy]
    assert observed_function_configs == [None]


async def test_due_call_is_cancelled_when_tool_is_disabled(hass, monkeypatch) -> None:
    """Disabling a Function Tool after scheduling prevents later execution."""
    manager = DelayedToolManager(hass)
    record = _record()
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.config_entries.async_get_entry = MagicMock(
        return_value=SimpleNamespace(
            disabled_by=None,
            subentries={
                "agent": SimpleNamespace(subentry_type="conversation", data={})
            },
        )
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [
            {
                "enabled": False,
                "spec": {"name": "control_light"},
                "function": {"type": "native", "name": "execute_service_single"},
            }
        ],
    )
    resolve_agent = MagicMock()
    monkeypatch.setattr(manager, "_resolve_agent", resolve_agent)

    assert await manager._async_execute_due(record.call_id) is False
    assert record.call_id not in manager._records
    resolve_agent.assert_not_called()


async def test_execution_boundary_failure_never_runs_tool(hass, monkeypatch) -> None:
    """No action runs unless the executing tombstone is durably persisted first."""
    manager = DelayedToolManager(hass)
    record = _record()
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(
        async_save=AsyncMock(side_effect=OSError("storage unavailable")),
        async_load=AsyncMock(side_effect=OSError("readback unavailable")),
    )
    hass.config_entries.async_get_entry = MagicMock(
        return_value=SimpleNamespace(
            disabled_by=None,
            subentries={
                "agent": SimpleNamespace(subentry_type="conversation", data={})
            },
        )
    )
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [
            {
                "enabled": True,
                "spec": {"name": "control_light"},
                "function": {"type": "native", "name": "execute_service_single"},
            }
        ],
    )
    agent = SimpleNamespace(_execute_function_tool=AsyncMock())
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: agent)

    assert await manager._async_execute_due(record.call_id) is False
    agent._execute_function_tool.assert_not_awaited()
    assert record.call_id not in manager._records
    assert not manager._setup_complete


async def test_interrupted_executing_calls_are_not_replayed(hass) -> None:
    """Startup discards an indeterminate executing record to avoid duplicate effects."""
    executing = _record(status=_EXECUTING)
    pending = DelayedToolCall(
        **{
            **_record().as_dict(),
            "call_id": "call-2",
            "status": "pending",
        }
    )
    manager = DelayedToolManager(hass)
    manager._store = SimpleNamespace(
        async_load=AsyncMock(
            return_value={"calls": [executing.as_dict(), pending.as_dict()]}
        ),
        async_save=AsyncMock(),
    )

    await manager.async_setup()

    assert executing.call_id not in manager._records
    assert manager._records[pending.call_id] == pending
    manager._store.async_save.assert_awaited_once()


def _coverage_record(
    *,
    call_id: str = "call-1",
    status: str = "pending",
    retry_count: int = 0,
    user_id: str | None = "user-1",
    due_at: str | None = None,
) -> DelayedToolCall:
    now = dt_util.utcnow()
    return DelayedToolCall(
        call_id=call_id,
        entry_id="entry",
        subentry_id="agent",
        tool_name="control_light",
        arguments={"delay": {"seconds": 5}, "value": 1},
        due_at=due_at or (now - timedelta(seconds=1)).isoformat(),
        created_at=(now - timedelta(seconds=6)).isoformat(),
        user_id=user_id,
        device_id="device-1",
        status=status,
        retry_count=retry_count,
        definition_fingerprint=tool_definition_fingerprint(_valid_tool()),
    )


async def test_admin_queue_health_after_deferred_storage_recovery(hass):
    manager = DelayedToolManager(hass)
    owner = ScheduledActionOwner("entry", "agent", administrator=True)
    assert await manager.async_list_scheduled_actions(owner) == {
        "status": "unavailable",
        "health": {"state": "unavailable"},
    }
    recovery = asyncio.get_running_loop().create_future()
    manager._recovery_task = recovery
    try:
        assert await manager.async_list_scheduled_actions(owner) == {
            "status": "unavailable",
            "health": {"state": "recovering"},
        }
        recovery.set_result(None)
        assert (await manager.async_list_scheduled_actions(owner))["health"] == {
            "state": "unavailable"
        }
        manager._quarantined = True
        assert (await manager.async_list_scheduled_actions(owner))["health"] == {
            "state": "quarantined"
        }
    finally:
        recovery.cancel()
    assert await manager.async_list_scheduled_actions(
        ScheduledActionOwner("entry", "agent", user_id="user-1")
    ) == {"status": "unavailable"}


async def test_queue_health_counts_each_owned_lifecycle_state(hass, monkeypatch):
    manager = DelayedToolManager(hass)
    manager._setup_complete = manager._started = True
    now = datetime(2026, 11, 12, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    live = ("pending", "no-waiter", "finished-waiter")
    manager._records = {call_id: _coverage_record(call_id=call_id) for call_id in live}
    manager._records["expired"] = replace(
        _coverage_record(call_id="expired"), expires_at=now.isoformat()
    )
    manager._records["other"] = replace(
        _coverage_record(call_id="other"), subentry_id="different-agent"
    )
    for call_id in ("long", "short", "unobserved"):
        manager._records[call_id] = _coverage_record(call_id=call_id, status=_EXECUTING)
    clock = delayed_tools.time.monotonic()
    manager._active_executions = {
        "long": clock - delayed_tools._LONG_EXECUTION_SECONDS - 60,
        "short": clock,
    }
    manager._mark_terminal(_coverage_record(call_id="terminal"), "already discarded")
    waiting = asyncio.get_running_loop().create_future()
    finished = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    manager._tasks = {"pending": waiting, "finished-waiter": finished}
    owner = ScheduledActionOwner("entry", "agent", administrator=True)
    try:
        response = await manager.async_list_scheduled_actions(owner)
        assert response["status"] == "ok"
        assert len(response["actions"]) == 3
        assert response["health"] == {
            "state": "available",
            "pending": 3,
            "expired": 1,
            "cleanup": 1,
            "executing": 3,
            "long_running": 1,
            "without_waiter": 2,
        }
        manager._stopping = True
        assert (await manager.async_list_scheduled_actions(owner))["health"][
            "state"
        ] == "stopping"
    finally:
        waiting.cancel()


async def test_admin_cleanup_reports_unconfirmed_write_then_releases_waiter(hass):
    manager = DelayedToolManager(hass)
    admin = ScheduledActionOwner("entry", "agent", administrator=True)
    caller = ScheduledActionOwner("entry", "agent", user_id="user-1")
    assert await manager.async_cleanup_scheduled_actions(caller) == {"status": "denied"}
    assert await manager.async_cleanup_scheduled_actions(admin) == {
        "status": "unavailable"
    }
    manager._setup_complete = True
    record = _record()
    record = replace(record, expires_at=record.due_at)
    manager._records = {record.call_id: record}
    manager._store.async_save = AsyncMock(side_effect=OSError("write failed"))
    manager._store.async_load = AsyncMock(return_value={"calls": [record.as_dict()]})
    waiting = asyncio.get_running_loop().create_future()
    manager._tasks[record.call_id] = waiting
    try:
        assert await manager.async_cleanup_scheduled_actions(admin) == {
            "status": "unconfirmed"
        }
        assert not waiting.done()
        assert record.call_id in manager._cleanup
        manager._store.async_save.side_effect = None
        assert await manager.async_cleanup_scheduled_actions(admin) == {
            "status": "cleaned",
            "count": 1,
        }
        assert waiting.cancelled()
        assert not manager._records and not manager._cleanup
        assert await manager.async_cleanup_scheduled_actions(admin) == {
            "status": "cleaned",
            "count": 0,
        }
    finally:
        waiting.cancel()


@pytest.mark.parametrize(
    "reason", ["missing", "retry_budget", "invalid_time", "future"]
)
async def test_due_preflight_never_dispatches_ineligible_work(hass, reason):
    manager = DelayedToolManager(hass)
    record = _record()
    if reason == "retry_budget":
        record = replace(record, retry_count=_MAX_AGENT_RETRIES)
    elif reason == "invalid_time":
        record = replace(record, due_at="invalid")
    elif reason == "future":
        record = replace(
            record, due_at=(dt_util.utcnow() + timedelta(days=1)).isoformat()
        )
    if reason != "missing":
        manager._records[record.call_id] = record
    manager._async_discard = AsyncMock(return_value=True)
    assert await manager._async_execute_due_detached(record.call_id) is (
        reason == "future"
    )
    if reason in {"retry_budget", "invalid_time"}:
        message = {
            "retry_budget": "conversation agent did not become available",
            "invalid_time": "invalid due timestamp",
        }[reason]
        manager._async_discard.assert_awaited_once_with(record.call_id, message)
    else:
        manager._async_discard.assert_not_awaited()
    hass.config_entries.async_get_entry.assert_not_called()


@pytest.mark.parametrize(
    "operation", ["stopping", "recovers", "setup_raises", "exhausted"]
)
async def test_storage_recovery_respects_lifecycle_and_retry_limit(
    hass, monkeypatch, caplog, operation
):
    manager = DelayedToolManager(hass)
    monkeypatch.setattr(delayed_tools, "_STORAGE_RECOVERY_DELAYS", (0, 0))
    manager._stopping = operation == "stopping"

    async def setup():
        if operation == "setup_raises":
            raise RuntimeError("private setup error")
        if operation == "recovers":
            manager._setup_complete = True

    manager.async_setup = AsyncMock(side_effect=setup)
    await manager._async_recover_storage()
    assert (
        manager.async_setup.await_count
        == {"stopping": 0, "recovers": 1, "setup_raises": 1, "exhausted": 2}[operation]
    )
    assert manager.available is (operation == "recovers")
    assert ("unavailable after automatic recovery" in caplog.text) is (
        operation in {"setup_raises", "exhausted"}
    )


async def test_internal_preflight_retry_transitions_to_cleanup_without_dispatch(
    hass, monkeypatch
):
    manager = DelayedToolManager(hass)
    manager._setup_complete = manager._started = True
    record = _record()
    manager._records[record.call_id] = record
    monkeypatch.setattr(delayed_tools, "_MAX_UNEXPECTED_DUE_FAILURES", 1)
    monkeypatch.setattr(delayed_tools, "_AGENT_RETRY_SECONDS", 0)
    manager._async_execute_due = AsyncMock(
        side_effect=OSError("temporary preflight error")
    )
    manager._async_discard = AsyncMock(side_effect=[False, True])
    await manager._async_wait_and_execute(record.call_id)
    manager._async_execute_due.assert_awaited_once_with(record.call_id)
    assert [item.args for item in manager._async_discard.await_args_list] == [
        (record.call_id, "pre-execution checks repeatedly failed"),
    ] * 2
    hass.services.async_call.assert_not_awaited()


@pytest.mark.parametrize("write_fails", [False, True])
async def test_retry_budget_and_persisted_retry_state_are_monotonic(hass, write_fails):
    manager = DelayedToolManager(hass)
    record = _record(retry_count=_MAX_AGENT_RETRIES - 1)
    manager._records[record.call_id] = record
    save = AsyncMock(
        side_effect=OSError("retry write unavailable") if write_fails else None
    )
    manager._async_save_records_transactionally = save
    assert await manager._async_retry_agent(record)
    budget = manager._records[record.call_id]
    assert budget.retry_count == _MAX_AGENT_RETRIES
    assert await manager._async_retry_agent(budget)
    save.assert_awaited_once_with({record.call_id: budget})


def test_scheduled_time_projection_rejects_unknown_zone_and_malformed_timestamp(hass):
    timestamp = "2026-10-25T01:15:00+00:00"
    hass.config.time_zone = "Europe/Dublin"
    assert (
        delayed_tools.scheduled_action_local_time(hass, timestamp)
        == "2026-10-25T01:15:00+00:00"
    )
    assert delayed_tools.scheduled_action_local_time(hass, "invalid timestamp") is None
    hass.config.time_zone = "Invalid/Zone"
    assert delayed_tools.scheduled_action_local_time(hass, timestamp) is None


def _valid_tool(*, function_type: str = "native") -> dict[str, Any]:
    return {
        "enabled": True,
        "spec": {"name": "control_light"},
        "function": {"type": function_type, "name": "execute_service_single"},
    }


@pytest.mark.parametrize("lateness", [0, 299, 300, 301, 86400])
@pytest.mark.parametrize("restarted", [False, True])
async def test_lateness_warns_once_only_when_execution_starts(
    hass, monkeypatch, caplog, lateness, restarted
):
    from custom_components.extended_openai_conversation_responses import delayed_tools

    now = dt_util.utcnow()
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    record = replace(
        _coverage_record(user_id=None),
        call_id="private stored identifier\nnot for logs",
        due_at=(now - timedelta(seconds=lateness))
        .astimezone(timezone(timedelta(hours=2)))
        .isoformat(),
        arguments={"private argument": "do not disclose"},
    )
    manager = DelayedToolManager(hass)
    manager._store = SimpleNamespace(
        async_save=AsyncMock(),
        async_load=AsyncMock(return_value={"calls": [record.as_dict()]}),
    )
    if restarted:
        hass.state = CoreState.not_running
        await manager.async_setup()
    else:
        manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry.return_value = _live_entry()
    monkeypatch.setattr(
        delayed_tools, "configured_function_tools_from_data", lambda _: [_valid_tool()]
    )
    monkeypatch.setattr(delayed_tools, "get_exposed_entities", lambda _: [])
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: None)
    # Reload retries must not warn before the job reaches its execution boundary.
    for _ in range(2):
        assert await manager._async_execute_due(record.call_id) is True
    assert "is starting" not in caplog.text
    agent = SimpleNamespace(_execute_function_tool=AsyncMock())
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: agent)
    assert await manager._async_execute_due(record.call_id) is False
    assert await manager._async_execute_due(record.call_id) is False
    agent._execute_function_tool.assert_awaited_once()
    warnings = [
        r.getMessage() for r in caplog.records if "is starting" in r.getMessage()
    ]
    assert len(warnings) == (1 if lateness > 300 else 0)
    if warnings:
        assert f"{lateness:.1f} seconds late" in warnings[0]
        assert (now - timedelta(seconds=lateness)).isoformat() in warnings[0]
        assert "private" not in warnings[0] and "do not disclose" not in warnings[0]
        assert "downtime" not in warnings[0]


@pytest.mark.parametrize("rejection", ["disabled", "executing", "persistence"])
async def test_late_jobs_rejected_before_start_do_not_warn(
    hass, monkeypatch, caplog, rejection
):
    from custom_components.extended_openai_conversation_responses import delayed_tools

    record = _coverage_record(
        user_id=None, due_at=(dt_util.utcnow() - timedelta(hours=1)).isoformat()
    )
    if rejection == "executing":
        record = replace(record, status="executing")
    manager = DelayedToolManager(hass)
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.config_entries.async_get_entry.return_value = _live_entry()
    tool = _valid_tool()
    if rejection == "disabled":
        tool["enabled"] = False
    monkeypatch.setattr(
        delayed_tools, "configured_function_tools_from_data", lambda _: [tool]
    )
    agent = SimpleNamespace(_execute_function_tool=AsyncMock())
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: agent)
    if rejection == "persistence":
        monkeypatch.setattr(
            manager,
            "_async_claim_due",
            AsyncMock(side_effect=OSError("unavailable")),
        )
    await manager._async_execute_due(record.call_id)
    agent._execute_function_tool.assert_not_awaited()
    assert "is starting" not in caplog.text


@pytest.mark.parametrize("legacy", [False, True])
async def test_changed_or_unknown_scheduled_definition_never_executes(
    hass, monkeypatch, legacy
) -> None:
    manager = DelayedToolManager(hass)
    record = _coverage_record(user_id=None)
    if legacy:
        record = replace(record, definition_fingerprint=None)
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.config_entries.async_get_entry.return_value = _live_entry()
    changed = _valid_tool()
    changed["function"]["name"] = "different_implementation"
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [changed],
    )
    agent = SimpleNamespace(_execute_function_tool=AsyncMock())
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: agent)
    await manager._async_execute_due(record.call_id)
    agent._execute_function_tool.assert_not_awaited()
    assert record.call_id not in manager._records


@pytest.mark.parametrize("change", ["key-type", "key-order", "legacy-v1"])
async def test_delayed_definition_changes_fail_closed_after_storage_roundtrip(
    hass, monkeypatch, change
) -> None:
    from custom_components.extended_openai_conversation_responses import delayed_tools

    tool = _valid_tool(function_type="script")
    tool["function"] = {
        "type": "script",
        "variables": {"z_source": "ready", "a_dependent": "{{ z_source }}"},
        "sequence": [{"stop": "Done"}],
    }
    current = {**tool, "function": {**tool["function"]}}
    if change == "key-type":
        tool["function"]["variables"] = {"lookup": {7: "value"}}
        current["function"]["variables"] = {"lookup": {"7": "value"}}
    elif change == "key-order":
        current["function"]["variables"] = dict(
            reversed(list(tool["function"]["variables"].items()))
        )

    authored = {key: tool[key] for key in ("spec", "function")}
    legacy = hashlib.sha256(
        json.dumps(authored, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert (
        legacy
        == hashlib.sha256(
            json.dumps(
                {key: current[key] for key in ("spec", "function")},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    )
    record = replace(
        _coverage_record(user_id=None),
        definition_fingerprint=legacy
        if change == "legacy-v1"
        else tool_definition_fingerprint(tool),
    )
    stored = record.as_dict()
    assert DelayedToolCall.from_dict(stored) == record

    manager = DelayedToolManager(hass)
    manager._store = SimpleNamespace(
        async_load=AsyncMock(return_value={"calls": [stored]}),
        async_save=AsyncMock(),
    )
    hass.config_entries.async_get_entry.return_value = _live_entry()
    monkeypatch.setattr(
        delayed_tools, "configured_function_tools_from_data", lambda _: [current]
    )
    agent = SimpleNamespace(_execute_function_tool=AsyncMock())
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_: agent)
    await manager.async_setup()
    assert manager._records[record.call_id] == record

    await manager._async_execute_due(record.call_id)

    agent._execute_function_tool.assert_not_awaited()
    assert record.call_id not in manager._records
    manager._store.async_save.assert_awaited_once_with({"calls": []})


def _live_entry() -> SimpleNamespace:
    return SimpleNamespace(
        disabled_by=None,
        subentries={"agent": SimpleNamespace(subentry_type="conversation", data={})},
    )


def _stored_call() -> dict[str, Any]:
    return _coverage_record().as_dict()


@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        (lambda raw: "not-an-object", "not an object"),
        (lambda raw: {**raw, "call_id": ""}, "invalid call_id"),
        (lambda raw: {**raw, "arguments": []}, "invalid arguments"),
        (lambda raw: {**raw, "status": "done"}, "invalid status"),
        (lambda raw: {**raw, "retry_count": -1}, "invalid retry_count"),
        (lambda raw: {**raw, "due_at": "not-a-date"}, "invalid due_at timestamp"),
        (
            lambda raw: {**raw, "created_at": "not-a-date"},
            "invalid created_at timestamp",
        ),
        (lambda raw: {**raw, "user_id": 123}, "invalid user_id"),
        (lambda raw: {**raw, "device_id": 123}, "invalid device_id"),
        (lambda raw: {**raw, "satellite_identity": ["assist_satellite", ""]}, "invalid satellite identity"),
    ],
)
def test_persisted_call_validation_rejects_corrupt_shapes(mutate, match: str) -> None:
    """Every persisted field used for later authorization must be validated."""
    with pytest.raises(ValueError, match=match):
        DelayedToolCall.from_dict(mutate(_stored_call()))


def test_negative_delay_is_rejected() -> None:
    """A delayed tool can never be scheduled backwards in time."""
    with pytest.raises(HomeAssistantError, match="cannot be negative"):
        _delay_as_timedelta({"seconds": -1})


async def test_setup_cleans_invalid_persisted_records_and_is_idempotent(hass, monkeypatch) -> None:
    """Corrupt records are removed durably and a second setup is a no-op."""
    valid = _coverage_record(call_id="valid")
    invalid = _coverage_record(call_id="invalid").as_dict()
    for bad_record in ({"bad": True}, {**invalid, "status": []}, {**invalid, "status": {}}):
        manager = DelayedToolManager(hass)
        manager._store = SimpleNamespace(
            async_load=AsyncMock(return_value={"calls": [valid.as_dict(), bad_record]}),
            async_save=AsyncMock(),
        )
        arm = MagicMock()
        monkeypatch.setattr(manager, "_arm", arm)

        await manager.async_setup()
        await manager.async_setup()

        assert manager._records == {"valid": valid}
        manager._store.async_load.assert_awaited_once()
        manager._store.async_save.assert_awaited_once_with({"calls": [valid.as_dict()]})
        manager._handle_started()
        arm.assert_called_once_with(valid.call_id)
        entity = SimpleNamespace(
            entry=SimpleNamespace(entry_id="entry"),
            subentry=SimpleNamespace(subentry_id="agent"),
        )
        new = await manager.async_schedule(entity, "control_light", {"delay": {"seconds": 1}}, None)
        assert set(manager._records) == {valid.call_id, new.call_id}


async def test_schedule_requires_setup_and_arms_when_already_started(
    hass, monkeypatch
) -> None:
    """Scheduling is unavailable before recovery and arms immediately after start."""
    manager = DelayedToolManager(hass)
    entity = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )

    with pytest.raises(HomeAssistantError, match="scheduler is unavailable"):
        await manager.async_schedule(
            entity,
            "control_light",
            {"delay": {"seconds": 1}},
            None,
        )

    manager._setup_complete = True
    manager._started = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)

    record = await manager.async_schedule(
        entity,
        "control_light",
        {"delay": {"seconds": 1}},
        None,
    )

    arm.assert_called_once_with(record.call_id)
    assert record.user_id is None
    assert record.device_id is None


def test_start_stop_lifecycle_arms_once_and_preserves_executing_task(
    hass, monkeypatch
) -> None:
    """Startup arms records once; shutdown cancels only replay-safe pending work."""
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    manager._records = {
        "pending": _coverage_record(call_id="pending"),
        "executing": _coverage_record(call_id="executing", status=_EXECUTING),
    }
    arm = MagicMock()
    monkeypatch.setattr(manager, "_arm", arm)

    manager._handle_started()
    manager._handle_started()

    assert manager._started is True
    assert [item.args[0] for item in arm.call_args_list] == ["pending", "executing"]

    pending_task = MagicMock()
    executing_task = MagicMock()
    orphan_task = MagicMock()
    manager._tasks = {
        "pending": pending_task,
        "executing": executing_task,
        "missing": orphan_task,
    }

    manager._handle_stop()

    assert manager._started is False
    pending_task.cancel.assert_called_once_with()
    orphan_task.cancel.assert_called_once_with()
    executing_task.cancel.assert_not_called()


def test_arm_ignores_live_waiter_missing_record_and_nonpending_record(hass) -> None:
    """Arming cannot duplicate waiters or resurrect absent/completed records."""
    manager = DelayedToolManager(hass)
    live_task = MagicMock()
    live_task.done.return_value = False
    manager._tasks["call-1"] = live_task
    manager._records["call-1"] = _coverage_record()

    manager._arm("call-1")
    assert manager._tasks["call-1"] is live_task

    manager._tasks.clear()
    manager._arm("missing")
    assert manager._tasks == {}

    manager._records["executing"] = _coverage_record(
        call_id="executing", status=_EXECUTING
    )
    manager._arm("executing")
    assert manager._tasks == {}


async def test_waiter_discards_invalid_due_timestamp_and_cleans_task(
    hass, monkeypatch
) -> None:
    """A corrupt in-memory due timestamp is discarded and cannot strand a waiter."""
    manager = DelayedToolManager(hass)
    manager._started = True
    record = _coverage_record(due_at="not-a-date")
    manager._records = {record.call_id: record}
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    manager._arm(record.call_id)
    await manager._tasks[record.call_id]

    discard.assert_awaited_once_with(record.call_id, "invalid due timestamp")
    assert record.call_id not in manager._tasks


async def test_waiter_uses_maintenance_gate_and_stops_after_execution(
    hass, monkeypatch
) -> None:
    """Due execution is serialized through the ordinary-agent maintenance gate."""
    manager = DelayedToolManager(hass)
    manager._started = True
    record = _coverage_record()
    manager._records = {record.call_id: record}

    class Gate:
        def shared(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    gate = Gate()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.get_agent_maintenance_gate",
        lambda *_args: gate,
    )
    sleep = AsyncMock()
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        sleep,
    )
    execute_due = AsyncMock(return_value=False)
    monkeypatch.setattr(manager, "_async_execute_due_detached", execute_due)

    manager._arm(record.call_id)
    await manager._tasks[record.call_id]

    execute_due.assert_awaited_once_with(record.call_id)
    assert record.call_id not in manager._tasks


@pytest.mark.parametrize("expired", [False, True])
async def test_delayed_call_keeps_waiter_alive_during_restore_recovery(
    hass, monkeypatch, expired
):
    manager = DelayedToolManager(hass)
    manager._started = True
    record = replace(
        _record(),
        expires_at=(
            dt_util.utcnow() + timedelta(seconds=-1 if expired else 60)
        ).isoformat(),
    )
    manager._records = {record.call_id: record}
    gate = get_agent_maintenance_gate(hass, record.entry_id, record.subentry_id)
    gate.recovery_required = True
    execute = AsyncMock(return_value=False)
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_execute_due_detached", execute)
    monkeypatch.setattr(manager, "_async_discard", discard)

    async def recover_after_delay(seconds):
        if seconds == _AGENT_RETRY_SECONDS:
            gate.recovery_required = False

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        recover_after_delay,
    )
    manager._arm(record.call_id)
    await manager._tasks[record.call_id]
    assert record.call_id not in manager._tasks
    if expired:
        execute.assert_not_awaited()
        discard.assert_awaited_once_with(
            record.call_id, "execution grace period expired"
        )
    else:
        execute.assert_awaited_once_with(record.call_id)
        discard.assert_not_awaited()


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (None, "config entry is unavailable"),
        (
            SimpleNamespace(disabled_by="user", subentries={}),
            "config entry is unavailable",
        ),
        (
            SimpleNamespace(disabled_by=None, subentries={}),
            "conversation agent is unavailable",
        ),
        (
            SimpleNamespace(
                disabled_by=None,
                subentries={"agent": SimpleNamespace(subentry_type="other", data={})},
            ),
            "conversation agent is unavailable",
        ),
    ],
)
async def test_due_call_discards_when_live_agent_configuration_disappears(
    hass, monkeypatch, entry, reason: str
) -> None:
    """Persisted work is re-authorized against the live config-entry topology."""
    manager = DelayedToolManager(hass)
    record = _coverage_record()
    manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    assert await manager._async_execute_due(record.call_id) is False
    discard.assert_awaited_once_with(record.call_id, reason)


async def test_due_call_discards_invalid_live_tool_configuration(
    hass, monkeypatch
) -> None:
    """A now-invalid Function Tool config cannot execute stale persisted arguments."""
    manager = DelayedToolManager(hass)
    record = _coverage_record()
    manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry = MagicMock(return_value=_live_entry())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        MagicMock(side_effect=ValueError("bad config")),
    )
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    assert await manager._async_execute_due(record.call_id) is False
    discard.assert_awaited_once_with(
        record.call_id, "live Function Tool configuration is invalid"
    )


async def test_due_call_discards_tool_that_is_no_longer_delay_eligible(
    hass, monkeypatch
) -> None:
    """A delayed call cannot become an HA-owned LLM tool after scheduling."""
    manager = DelayedToolManager(hass)
    record = _coverage_record()
    manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry = MagicMock(return_value=_live_entry())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [_valid_tool(function_type="ha_llm")],
    )
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    assert await manager._async_execute_due(record.call_id) is False
    discard.assert_awaited_once_with(
        record.call_id, "Function Tool was removed or disabled"
    )


async def test_due_call_discards_inactive_originating_user(hass, monkeypatch) -> None:
    """A revoked user identity invalidates a delayed action before agent resolution."""
    manager = DelayedToolManager(hass)
    record = _coverage_record()
    manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry = MagicMock(return_value=_live_entry())
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=False))
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [_valid_tool()],
    )
    resolve_agent = MagicMock()
    monkeypatch.setattr(manager, "_resolve_agent", resolve_agent)
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    assert await manager._async_execute_due(record.call_id) is False
    discard.assert_awaited_once_with(
        record.call_id, "originating user is no longer active"
    )
    resolve_agent.assert_not_called()


async def test_due_call_retries_when_agent_is_temporarily_missing(
    hass, monkeypatch
) -> None:
    """A transient entity reload persists a retry count instead of losing the call."""
    manager = DelayedToolManager(hass)
    record = _coverage_record(user_id=None)
    manager._records = {record.call_id: record}
    manager._store = SimpleNamespace(async_save=AsyncMock())
    hass.config_entries.async_get_entry = MagicMock(return_value=_live_entry())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [_valid_tool()],
    )
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: None)

    assert await manager._async_execute_due(record.call_id) is True
    assert manager._records[record.call_id].retry_count == 1
    manager._store.async_save.assert_awaited_once()


async def test_retry_exhaustion_survives_reconciliation_and_only_retries_removal(
    hass, monkeypatch
) -> None:
    """A failed write cannot reset any unchanged pending job's retry budget."""
    manager = DelayedToolManager(hass)
    job = _coverage_record(retry_count=_MAX_AGENT_RETRIES - 1)
    sibling = _coverage_record(call_id="sibling", retry_count=2)
    manager._records = {record.call_id: record for record in (job, sibling)}
    disk = {"calls": [job.as_dict(), {**sibling.as_dict(), "retry_count": 1}]}
    manager._store = SimpleNamespace(
        async_load=AsyncMock(return_value=disk),
        async_save=AsyncMock(side_effect=OSError("storage unavailable")),
    )
    resolve_agent = MagicMock(return_value=object())
    monkeypatch.setattr(manager, "_resolve_agent", resolve_agent)
    assert await manager._async_retry_agent(job) is True
    assert manager._records[job.call_id].retry_count == _MAX_AGENT_RETRIES
    assert manager._records[sibling.call_id].retry_count == 2
    assert await manager._async_execute_due_detached(job.call_id) is True
    assert manager._records[job.call_id].retry_count == _MAX_AGENT_RETRIES
    manager._store.async_save.side_effect = None
    assert await manager._async_execute_due_detached(job.call_id) is False
    assert job.call_id not in manager._records
    resolve_agent.assert_not_called()


async def test_due_call_discards_when_live_tool_resolution_fails(
    hass, monkeypatch
) -> None:
    """Runtime tool-resolution errors cancel stale work instead of executing it."""
    manager = DelayedToolManager(hass)
    record = _coverage_record(user_id=None)
    manager._records = {record.call_id: record}
    hass.config_entries.async_get_entry = MagicMock(return_value=_live_entry())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.configured_function_tools_from_data",
        lambda _data: [_valid_tool()],
    )
    monkeypatch.setattr(manager, "_resolve_agent", lambda *_args: object())
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.latest_function_tool_for_execution",
        MagicMock(side_effect=HomeAssistantError("gone")),
    )
    discard = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_async_discard", discard)

    assert await manager._async_execute_due(record.call_id) is False
    discard.assert_awaited_once_with(
        record.call_id, "Function Tool is no longer available for execution"
    )


def test_resolve_agent_filters_registry_and_returns_live_agent(
    hass, monkeypatch
) -> None:
    """Agent lookup ignores unrelated registry entries and returns only the live match."""
    manager = DelayedToolManager(hass)
    unrelated = SimpleNamespace(
        platform="other",
        domain=conversation.DOMAIN,
        config_entry_id="entry",
        config_subentry_id="agent",
        entity_id="conversation.other",
    )
    matching = SimpleNamespace(
        platform=DOMAIN,
        domain=conversation.DOMAIN,
        config_entry_id="entry",
        config_subentry_id="agent",
        entity_id="conversation.agent",
    )
    registry = SimpleNamespace(entities={"one": unrelated, "two": matching})
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.er.async_get",
        lambda _hass: registry,
    )
    agent = SimpleNamespace(ready_for_scheduled_actions=True)
    get_agent = MagicMock(return_value=agent)
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.conversation.async_get_agent",
        get_agent,
    )

    assert manager._resolve_agent("entry", "agent") is agent
    get_agent.assert_called_once_with(hass, "conversation.agent")

    agent.ready_for_scheduled_actions = False
    assert manager._resolve_agent("entry", "agent") is None

    get_agent.return_value = None
    assert manager._resolve_agent("entry", "agent") is None


async def test_record_storage_helpers_preserve_durability_on_failures(hass) -> None:
    """Replace/discard/finalize handle absent records and failed persistence safely."""
    manager = DelayedToolManager(hass)
    manager._store = SimpleNamespace(
        async_save=AsyncMock(),
        async_load=AsyncMock(side_effect=OSError("readback unavailable")),
    )

    await manager._async_replace_record(_coverage_record(call_id="missing"))
    manager._store.async_save.assert_not_awaited()
    assert await manager._async_discard("missing", "gone") is True
    await manager._async_finalize("missing")

    record = _coverage_record()
    manager._records = {record.call_id: record}
    manager._store.async_save.side_effect = OSError("storage unavailable")

    assert await manager._async_discard(record.call_id, "cancel") is False
    assert record.call_id not in manager._records
    assert not manager._setup_complete

    executing = DelayedToolCall.from_dict({**record.as_dict(), "status": _EXECUTING})
    manager._records = {record.call_id: executing}
    await manager._async_finalize(record.call_id)
    assert record.call_id not in manager._records


async def test_shared_setup_reuses_manager_without_replacing_executor(
    hass, monkeypatch
) -> None:
    """Integration setup owns one manager and preserves the source-owned executor."""
    setup = AsyncMock()
    monkeypatch.setattr(DelayedToolManager, "async_setup", setup)
    original_method = ExtendedOpenAIBaseLLMEntity._execute_function_tool
    hass.data.setdefault(DOMAIN, {}).pop(DATA_DELAYED_TOOL_MANAGER, None)
    created = await async_setup_delayed_tools(hass)
    assert hass.data[DOMAIN][DATA_DELAYED_TOOL_MANAGER] is created
    setup.assert_awaited_once_with()
    assert ExtendedOpenAIBaseLLMEntity._execute_function_tool is original_method

    setup.reset_mock()
    reused = await async_setup_delayed_tools(hass)
    assert reused is created
    setup.assert_awaited_once_with()
    assert ExtendedOpenAIBaseLLMEntity._execute_function_tool is original_method


async def test_owned_executor_blocks_ha_llm_replay_and_delegates_live_ha_llm(
    hass, monkeypatch
) -> None:
    """HA-owned tools delegate normally but are forbidden inside delayed replay."""
    executor = ExtendedOpenAIBaseLLMEntity._execute_function_tool
    assert ExtendedOpenAIBaseLLMEntity._execute_function_tool is executor

    entity = SimpleNamespace(hass=hass)
    function_tool = {"function": {"type": "ha_llm"}, "spec": {"name": "ha"}}
    tool_input = llm.ToolInput(id="call", tool_name="ha", tool_args={}, external=True)

    delayed_context = SimpleNamespace(**{_DELAYED_EXECUTION_MARKER: True})
    with pytest.raises(
        HomeAssistantError, match="cannot execute in the delayed scheduler"
    ):
        await executor(entity, function_tool, tool_input, delayed_context, [])


async def test_owned_executor_executes_native_replay_directly(
    hass, monkeypatch
) -> None:
    """A replay-marked native call executes once without scheduling itself again."""
    validate = AsyncMock(return_value={"delay": {"seconds": 10}, "value": 7})
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.async_execution_arguments",
        validate,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.split_legacy_execution_delay",
        lambda _spec, _args: ({"value": 7}, timedelta(seconds=10)),
    )
    function = SimpleNamespace(execute=AsyncMock(return_value="done"))
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.get_function",
        lambda _type: function,
    )
    executor = ExtendedOpenAIBaseLLMEntity._execute_function_tool
    entity = SimpleNamespace(hass=hass, entity_id="conversation.agent")
    tool = {
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    tool_input = llm.ToolInput(
        id="call", tool_name="control_light", tool_args={"value": 7}, external=True
    )
    context = SimpleNamespace(**{_DELAYED_EXECUTION_MARKER: True})

    result = await executor(entity, tool, tool_input, context, [])

    function.execute.assert_awaited_once_with(
        hass,
        tool["function"],
        {"value": 7},
        context,
        [],
    )
    assert tool_result_data(result) == {"result": "done"}


async def test_owned_executor_requires_scheduler_for_background_call(
    hass, monkeypatch
) -> None:
    """A background-eligible call fails closed if the durable manager is absent."""
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.async_execution_arguments",
        AsyncMock(return_value={"delay": {"seconds": 10}}),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.split_legacy_execution_delay",
        lambda _spec, _args: ({}, timedelta(seconds=10)),
    )
    executor = ExtendedOpenAIBaseLLMEntity._execute_function_tool
    hass.data.setdefault(DOMAIN, {}).pop(DATA_DELAYED_TOOL_MANAGER, None)
    entity = SimpleNamespace(
        hass=hass,
        entity_id="conversation.agent",
        should_run_in_background=lambda _delay: True,
    )
    tool = {
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    tool_input = llm.ToolInput(
        id="call", tool_name="control_light", tool_args={}, external=True
    )

    with pytest.raises(HomeAssistantError, match="scheduler is unavailable"):
        await executor(entity, tool, tool_input, None, [])


async def test_owned_executor_schedules_background_call_and_returns_receipt(
    hass, monkeypatch
) -> None:
    """Background routing persists the validated call and returns a scheduled receipt."""
    arguments = {"delay": {"seconds": 10}, "value": 7}
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.async_execution_arguments",
        AsyncMock(return_value=arguments),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.entity.split_legacy_execution_delay",
        lambda _spec, _args: ({"value": 7}, timedelta(seconds=10)),
    )
    executor = ExtendedOpenAIBaseLLMEntity._execute_function_tool
    manager = DelayedToolManager(hass)
    manager.async_schedule = AsyncMock(return_value=_coverage_record())
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    entity = SimpleNamespace(
        hass=hass,
        entity_id="conversation.agent",
        should_run_in_background=lambda _delay: True,
    )
    tool = {
        "spec": {"name": "control_light"},
        "function": {"type": "native", "name": "execute_service_single"},
    }
    tool_input = llm.ToolInput(
        id="call", tool_name="control_light", tool_args={"value": 7}, external=True
    )
    context = SimpleNamespace(context=Context(user_id="user-1"), device_id="device-1")

    result = await executor(entity, tool, tool_input, context, [])

    manager.async_schedule.assert_awaited_once_with(
        entity,
        "control_light",
        arguments,
        context,
        function_tool=tool,
        execution_delay=timedelta(seconds=10),
        exposed_entities=[],
    )
    assert tool_result_data(result) == {
        "result": "Scheduled",
        "action_id": manager.async_schedule.return_value.call_id,
        "scheduled_at": manager.async_schedule.return_value.due_at,
        "scheduled_at_local": manager.async_schedule.return_value.due_at,
    }


def _race_record(*, due_at: str | None = None) -> DelayedToolCall:
    now = dt_util.utcnow()
    return DelayedToolCall(
        call_id="call-1",
        entry_id="entry",
        subentry_id="agent",
        tool_name="control_light",
        arguments={"delay": {"seconds": 5}, "value": 1},
        due_at=due_at or (now - timedelta(seconds=1)).isoformat(),
        created_at=(now - timedelta(seconds=6)).isoformat(),
        user_id="user-1",
        device_id="device-1",
    )


async def test_concurrent_setup_loads_and_registers_once(hass) -> None:
    """A second setup waiter must observe completion instead of loading twice."""
    manager = DelayedToolManager(hass)
    load_started = asyncio.Event()
    release_load = asyncio.Event()
    load_count = 0

    async def async_load():
        nonlocal load_count
        load_count += 1
        load_started.set()
        await release_load.wait()
        return {"calls": []}

    manager._store = SimpleNamespace(
        async_load=async_load,
        async_save=AsyncMock(),
    )

    first = asyncio.create_task(manager.async_setup())
    await load_started.wait()
    second = asyncio.create_task(manager.async_setup())
    await asyncio.sleep(0)

    release_load.set()
    await asyncio.gather(first, second)

    assert load_count == 1
    assert manager._setup_complete is True


@pytest.mark.parametrize("status", ["pending", "executing"])
async def test_same_manager_recovery_rearms_only_verified_pending_calls(
    hass, monkeypatch, status
):
    manager = DelayedToolManager(hass)
    record = _record(status=status)
    manager._started = manager._setup_complete = True
    manager._records = {record.call_id: record}
    manager._invalidate_after_unreadable_store()
    assert not manager._started
    manager._store = SimpleNamespace(
        async_load=AsyncMock(return_value={"calls": [record.as_dict()]}),
        async_save=AsyncMock(),
    )
    hass.state = CoreState.running
    armed = MagicMock()
    monkeypatch.setattr(manager, "_arm", armed)
    await manager.async_setup()
    assert manager._setup_complete and manager._started
    if status == "pending":
        armed.assert_called_once_with(record.call_id)
    else:
        armed.assert_not_called()
        assert not manager._records
        manager._store.async_save.assert_awaited_once_with({"calls": []})


@pytest.mark.parametrize("cancel_recovery", [False, True])
async def test_recovery_waits_for_cancelled_worker_before_publishing(
    hass, monkeypatch, cancel_recovery
):
    manager = DelayedToolManager(hass)
    entered, settling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            settling.set()
            await release.wait()

    old = asyncio.create_task(worker())
    manager._tasks["old"] = old
    await entered.wait()
    manager._invalidate_after_unreadable_store()
    await settling.wait()
    load = AsyncMock(return_value={"calls": []})
    manager._store = SimpleNamespace(async_load=load, async_save=AsyncMock())
    recovery = asyncio.create_task(manager.async_setup())
    await asyncio.sleep(0)
    assert not recovery.done()
    load.assert_not_awaited()
    if cancel_recovery:
        recovery.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recovery
        assert not old.done()
        assert not manager._setup_complete
        recovery = asyncio.create_task(manager.async_setup())
    release.set()
    await recovery
    assert not manager._invalidated_tasks
    assert old.done()


async def test_old_waiter_cleanup_preserves_replacement_task(hass, monkeypatch):
    manager = DelayedToolManager(hass)
    replacement = asyncio.create_task(asyncio.sleep(60))
    manager._tasks["same"] = replacement
    await manager._async_wait_and_execute("same")
    assert manager._tasks["same"] is replacement
    replacement.cancel()
    await asyncio.gather(replacement, return_exceptions=True)
    manager._tasks.clear()


async def test_arm_does_not_duplicate_an_active_waiter(hass, monkeypatch) -> None:
    """Repeated arming of one call must not create duplicate execution waiters."""
    manager = DelayedToolManager(hass)
    record = _race_record()
    manager._records = {record.call_id: record}
    started = asyncio.Event()
    release = asyncio.Event()
    invocations = 0

    async def waiter(call_id: str) -> None:
        nonlocal invocations
        assert call_id == record.call_id
        invocations += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(manager, "_async_wait_and_execute", waiter)

    manager._arm(record.call_id)
    first_task = manager._tasks[record.call_id]
    await started.wait()

    manager._arm(record.call_id)

    assert manager._tasks[record.call_id] is first_task
    assert invocations == 1

    release.set()
    await first_task
    manager._tasks.pop(record.call_id, None)


async def test_waiter_does_not_execute_record_removed_while_waiting(
    hass, monkeypatch
) -> None:
    """A call removed during its due-time wait must never execute afterward."""
    manager = DelayedToolManager(hass)
    record = _race_record()
    manager._records = {record.call_id: record}
    manager._started = True
    execute_due = AsyncMock()
    monkeypatch.setattr(manager, "_async_execute_due", execute_due)

    async def remove_during_sleep(_delay: float) -> None:
        manager._records.pop(record.call_id, None)

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        remove_during_sleep,
    )

    await manager._async_wait_and_execute(record.call_id)

    execute_due.assert_not_awaited()
    assert record.call_id not in manager._tasks


async def test_invalid_due_timestamp_retries_when_discard_cannot_persist(
    hass, monkeypatch
) -> None:
    """A failed discard is retried rather than executing a malformed persisted call."""
    manager = DelayedToolManager(hass)
    record = _race_record(due_at="not-a-timestamp")
    manager._records = {record.call_id: record}
    manager._started = True
    discard = AsyncMock(side_effect=[False, True])
    execute_due = AsyncMock()
    monkeypatch.setattr(manager, "_async_discard", discard)
    monkeypatch.setattr(manager, "_async_execute_due", execute_due)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        fake_sleep,
    )

    await manager._async_wait_and_execute(record.call_id)

    assert discard.await_count == 2
    assert sleeps == [_AGENT_RETRY_SECONDS]
    execute_due.assert_not_awaited()


async def test_transient_execution_failure_retries_same_pending_call(
    hass, monkeypatch
) -> None:
    """A retryable due-call failure must loop instead of abandoning the call."""
    manager = DelayedToolManager(hass)
    record = _race_record()
    manager._records = {record.call_id: record}
    manager._started = True
    execute_due = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(manager, "_async_execute_due", execute_due)
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    class Gate:
        def shared(self):
            return self

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            return None

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        fake_sleep,
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.get_agent_maintenance_gate",
        lambda *_args: Gate(),
    )

    await manager._async_wait_and_execute(record.call_id)

    assert execute_due.await_count == 2
    assert _AGENT_RETRY_SECONDS in sleeps


@pytest.mark.parametrize(
    "fault", ["transient", "persistent", "rejected-cleanup", "after-claim"]
)
async def test_waiter_recovers_only_durably_pending_actions(hass, monkeypatch, fault):
    hass.auth.async_get_user.return_value = SimpleNamespace(is_active=True)
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    record = _race_record()
    manager._started = True
    await manager._async_save_records_transactionally({record.call_id: record})
    attempts = 0
    cleanup_attempts = 0
    save = manager._store.async_save

    async def save_after_cleanup_fault(payload):
        nonlocal cleanup_attempts
        if not payload["calls"]:
            cleanup_attempts += 1
            if cleanup_attempts == 1:
                raise OSError("cleanup did not reach storage")
        await save(payload)

    if fault == "rejected-cleanup":
        monkeypatch.setattr(manager._store, "async_save", save_after_cleanup_fault)

    async def execute(call_id):
        nonlocal attempts
        attempts += 1
        if fault == "after-claim":
            assert await manager._async_claim_due(call_id) == "claimed"
            raise RuntimeError("interrupted after durable claim")
        if fault in {"persistent", "rejected-cleanup"} or attempts == 1:
            raise RuntimeError("user lookup failed")
        assert await manager._async_claim_due(call_id) == "claimed"
        await manager._async_finalize(call_id)
        return False

    monkeypatch.setattr(manager, "_async_execute_due", execute)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    manager._arm(record.call_id)
    await manager._tasks[record.call_id]
    assert record.call_id not in manager._tasks
    saved = (await manager._store.async_load())["calls"]
    if fault == "after-claim":
        assert attempts == 1
        assert [item["status"] for item in saved] == ["executing"]
        manager._arm(record.call_id)
        assert record.call_id not in manager._tasks
    else:
        assert attempts == (2 if fault == "transient" else 3)
        assert saved == []
    if fault == "rejected-cleanup":
        assert cleanup_attempts == 2


async def test_waiter_cancellation_propagates_and_removes_task(
    hass, monkeypatch
) -> None:
    """Stopping a pending waiter must not leave a stale task registration behind."""
    manager = DelayedToolManager(hass)
    record = _race_record()
    manager._records = {record.call_id: record}
    manager._started = True
    sleeping = asyncio.Event()
    never_release = asyncio.Event()

    async def blocking_sleep(_delay: float) -> None:
        sleeping.set()
        await never_release.wait()

    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.delayed_tools.asyncio.sleep",
        blocking_sleep,
    )

    manager._arm(record.call_id)
    task = manager._tasks[record.call_id]
    await sleeping.wait()

    manager._handle_stop()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert record.call_id not in manager._tasks


@pytest.mark.parametrize("status", ["pending", _EXECUTING])
async def test_duplicate_ids_quarantine_full_queue_before_filtering(hass, status):
    manager = DelayedToolManager(hass)
    payload = {"calls": [_record(status=status).as_dict(), _record().as_dict()]}
    await manager._store.async_save(payload)
    original = Path(manager._store.path).read_bytes()
    await manager.async_setup()
    assert not manager.available
    assert manager._quarantined
    assert not manager._tasks
    assert Path(manager._store.path).read_bytes() == original


async def test_scheduling_reclaims_abandoned_claim_at_capacity(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses import delayed_tools

    manager = DelayedToolManager(hass)
    manager._started = manager._setup_complete = True
    manager._store = SimpleNamespace(async_save=AsyncMock())
    manager._records["call-1"] = _record(status=_EXECUTING)
    monkeypatch.setattr(delayed_tools, "MAX_DELAYED_CALLS", 1)
    monkeypatch.setattr(manager, "_arm", MagicMock())
    await manager.async_schedule(
        _entity(hass), "control_light", {"delay": 5}, None
    )
    assert "call-1" not in manager._records
    assert {record.status for record in manager._records.values()} == {"pending"}


async def test_failed_write_readback_rejects_conflicting_claim_and_pending(hass):
    manager = DelayedToolManager(hass)
    pending = _record()
    claim = replace(pending, status=_EXECUTING)
    await manager._store.async_save({"calls": [claim.as_dict(), pending.as_dict()]})
    async with manager._lock:
        with pytest.raises(ValueError, match="IDs are not unique"):
            await manager._async_reconcile_failed_save(claim)
    assert manager._records == {}


async def test_queue_cleanup_rechecks_admin_authorization_under_lock(hass):
    manager = DelayedToolManager(hass)
    manager._setup_complete = True
    admin = ScheduledActionOwner("entry", "agent", administrator=True)
    record = _record()
    manager._records[record.call_id] = record
    waiter = asyncio.get_running_loop().create_future()
    manager._tasks[record.call_id] = waiter
    manager._store.async_save = AsyncMock()

    async def revoked():
        assert manager._lock.locked()
        return False

    try:
        assert await manager.async_cleanup_scheduled_actions(
            admin, authorized=revoked
        ) == {"status": "denied"}
        assert not waiter.done()
        assert manager._records == {record.call_id: record}
        manager._store.async_save.assert_not_awaited()
    finally:
        waiter.cancel()


@pytest.mark.parametrize("removed", [True, False])
async def test_due_worker_cannot_resubmit_a_missing_or_already_claimed_call(
    hass, removed
):
    manager = DelayedToolManager(hass)
    record = _record()
    if not removed:
        manager._records[record.call_id] = replace(record, status="executing")
    manager._store.async_save = AsyncMock()
    assert not await manager._async_execute_due_isolated(record.call_id)
    manager._store.async_save.assert_not_awaited()


@pytest.mark.parametrize("changed", ["implementation", "guest_policy"])
async def test_due_executor_rechecks_saved_plan_and_guest_authority(
    hass, monkeypatch, changed
):
    from custom_components.extended_openai_conversation_responses import entity
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeActionPlan,
    )

    policy = GuestCapabilityPolicy(guest_active=False)
    agent = SimpleNamespace(
        hass=hass,
        entity_id="conversation.agent",
        _effective_guest_policy=lambda: policy,
    )
    saved = NativeActionPlan("execute_service_single", None, ())
    context = delayed_tools.DelayedExecutionContext(
        Context(user_id="owner"), None, "native", dt_util.utcnow(), None, saved,
        require_current_access=lambda: None,
    )

    async def prepare(*args, **kwargs):
        nonlocal policy
        assert kwargs["saved"] is saved
        policy = GuestCapabilityPolicy(guest_active=True)

    monkeypatch.setattr(entity, "async_prepare_native_plan", prepare)
    hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True))
    tool = _valid_tool()
    expected = "Guest Mode permissions changed"
    if changed == "implementation":
        tool["function"] = {"type": "service", "service": "light.turn_on"}
        expected = "native implementation changed"
    call = llm.ToolInput(
        id="due", tool_name=tool["spec"]["name"], tool_args={}, external=True
    )
    with pytest.raises(HomeAssistantError, match=expected):
        await ExtendedOpenAIBaseLLMEntity._execute_function_tool(
            agent, tool, call, context, []
        )
    hass.services.async_call.assert_not_called()


async def test_claimed_job_cannot_be_used_as_a_live_memory_request(hass):
    """A dispatch mismatch must not silently fall back to another memory owner."""
    context = Context(user_id="owner")
    live = llm.LLMContext(
        platform="conversation",
        context=context,
        language="en",
        assistant="conversation",
        device_id="device-1",
    )
    claimed = delayed_tools.DelayedExecutionContext(
        context,
        "device-1",
        "native",
        dt_util.utcnow(),
        None,
        require_current_access=lambda: None,
    )
    agent = SimpleNamespace(
        hass=hass,
        _effective_guest_policy=lambda: GuestCapabilityPolicy(guest_active=False),
        _async_execute_memory_tool=AsyncMock(return_value={"status": "ok"}),
        _tool_result=lambda _call, result: result,
    )
    tool = {"function": {"type": "memory", "operation": "add"}}
    call = llm.ToolInput(
        id="memory", tool_name="remember", tool_args={"content": "test"}, external=True
    )
    dispatch = ExtendedOpenAIAgentEntity._async_dispatch_function_tool
    with pytest.raises(HomeAssistantError, match="live tool request"):
        await dispatch(agent, tool, call, claimed, [])
    agent._async_execute_memory_tool.assert_not_awaited()

    assert await dispatch(agent, tool, call, live, []) == {"status": "ok"}
    agent._async_execute_memory_tool.assert_awaited_once_with(
        "add", call.tool_args, live
    )


async def test_stopped_setup_waiter_cannot_register_new_lifecycle_listeners(
    hass, monkeypatch
):
    """Check shutdown again when a competing setup releases the lock."""
    from tests.lock_probe import LockProbe

    manager = DelayedToolManager(hass)
    probe = LockProbe(asyncio.Lock())
    monkeypatch.setattr(manager, "_setup_lock", probe)
    load = AsyncMock(wraps=manager._store.async_load)
    monkeypatch.setattr(manager._store, "async_load", load)
    async with probe.lock:
        pending = asyncio.create_task(manager.async_setup())
        assert await probe.next_attempt() is pending
        manager._handle_stop()
    await pending
    hass.bus.async_listen_once.assert_not_called()
    load.assert_not_awaited()
    assert not manager.available
    assert not manager._tasks


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_shutdown_during_claim_authorization_never_rearms_work(
    hass, monkeypatch, cleanup_fails
):
    """A claim visible on disk at shutdown may only be cleaned up on restart."""
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    record = _record()
    await manager._async_save_records_transactionally({record.call_id: record})
    path = Path(manager._store.path)

    async def lookup(user_id):
        assert user_id == record.user_id
        [saved] = json.loads(path.read_bytes())["data"]["calls"]
        assert saved["status"] == "executing"
        manager._handle_stop()
        return SimpleNamespace(is_active=True)

    hass.auth.async_get_user = AsyncMock(side_effect=lookup)
    if cleanup_fails:
        save = manager._store.async_save

        async def fail_removal(data):
            if not data["calls"]:
                raise OSError("cleanup write failed")
            await save(data)

        monkeypatch.setattr(manager._store, "async_save", fail_removal)

    assert await manager._async_claim_due(record.call_id) == "finished"
    hass.auth.async_get_user.assert_awaited_once()
    calls = json.loads(path.read_bytes())["data"]["calls"]
    assert [c["status"] for c in calls] == (["executing"] if cleanup_fails else [])

    restarted = DelayedToolManager(hass)
    await restarted.async_setup()
    assert restarted.available and not restarted._records
    assert not (await restarted._store.async_load())["calls"]
    assert not restarted._tasks


@pytest.mark.parametrize("composite", [False, True])
async def test_incomplete_preparation_is_rejected_before_scheduling(hass, composite):
    """Do not enqueue an unplanned prepared workflow or a plan missing its deadline."""
    from custom_components.extended_openai_conversation_responses.native_action_plan import (
        NativeActionPlan,
        PreparedNativePlan,
    )

    manager = DelayedToolManager(hass)
    await manager.async_setup()
    tool = _valid_tool()
    plan = None
    if composite:
        tool["function"] = {"type": "composite", "scheduling": {"mode": "prepared"}}
        reason = "no validated native plan"
    else:
        plan = PreparedNativePlan(
            NativeActionPlan("execute_service_single", None, ()), (), None, None
        )
        reason = "must have a due time"
    with pytest.raises(HomeAssistantError, match=reason):
        await manager.async_schedule(
            _entity(hass),
            tool["spec"]["name"],
            {},
            None,
            execution_delay=timedelta(minutes=1),
            function_tool=tool,
            native_plan=plan,
        )
    assert not manager._records and not manager._tasks
    assert not (await manager._store.async_load() or {}).get("calls")


@pytest.mark.parametrize("data", [None, {"calls": []}], ids=["null", "empty-queue"])
async def test_v1_migration_distinguishes_null_from_an_empty_queue(hass, data):
    """The V1 upgrade must not replace an unreadable payload with a new queue."""
    manager = DelayedToolManager(hass)
    path = Path(manager._store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    envelope = {
        "key": manager._store.key,
        "version": 1,
        "minor_version": 1,
        "data": data,
    }
    original = json.dumps(envelope).encode()
    path.write_bytes(original)

    await manager.async_setup()

    assert not manager._tasks
    if data is None:
        assert not manager.available
        with pytest.raises(HomeAssistantError, match="scheduler is disabled"):
            await manager.async_schedule(
                _entity(hass),
                "control_light",
                {},
                None,
                execution_delay=timedelta(minutes=1),
                function_tool=_valid_tool(),
            )
        assert path.read_bytes() == original
    else:
        assert manager.available and not manager._records
        assert await manager._store.async_load() == data
