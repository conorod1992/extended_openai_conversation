"""Strict HA Store failure propagation and sanitization."""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path

import pytest

from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from custom_components.extended_openai_conversation_responses.strict_store import (
    PropagatingWriteStore,
)
from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError


class _TestPrivateStore(PropagatingWriteStore):
    _null_payload_label = "Test"


@pytest.mark.parametrize(
    "evidence",
    [b"{}", b"null", b'{"version":1}', b'{"version":1,"data":null}'],
)
async def test_private_store_keeps_invalid_envelopes_for_repair(hass, evidence):
    store = _TestPrivateStore(hass, 1, "test_private_store")
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(evidence)
    with pytest.raises(StorageRepairRequired):
        await store.async_load()
    with pytest.raises(StorageRepairRequired):
        await store.async_save({"valid": True})
    assert path.read_bytes() == evidence


async def test_private_store_does_not_overwrite_file_hidden_by_absence_cache(
    hass, monkeypatch
):
    store = _TestPrivateStore(hass, 1, "test_private_store")
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = b'{"version":1,"data":{"generation":1}}'
    path.write_bytes(evidence)

    async def cached_absence(_store):
        return None

    with monkeypatch.context() as patch:
        patch.setattr(Store, "_async_load_data", cached_absence)
        with pytest.raises(StorageRepairRequired):
            await store.async_load()
        with pytest.raises(StorageRepairRequired):
            await store.async_save({"generation": 2})
    assert path.read_bytes() == evidence
    assert await store.async_load() == {"generation": 1}


async def test_private_store_preserves_unsupported_generation(hass):
    store = PropagatingWriteStore(hass, 1, "test_future_store")
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = b'{"version":2,"data":{}}'
    path.write_bytes(evidence)
    with pytest.raises(UnsupportedStorageVersionError):
        await store.async_load()
    with pytest.raises(UnsupportedStorageVersionError):
        await store.async_save({})
    assert path.read_bytes() == evidence


@pytest.mark.asyncio
async def test_strict_store_surfaces_errno_without_private_path_or_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_write(_self, _data):
        try:
            raise OSError(errno.ENOSPC, "disk full at /config/.storage/private")
        except OSError as cause:
            raise WriteError("writer leaked /config/.storage/private") from cause

    monkeypatch.setattr(Store, "_async_write_data", fail_write)
    store = object.__new__(PropagatingWriteStore)
    private = {"secret": "PRIVATE-CONTENT-MARKER"}

    with pytest.raises(OSError) as raised:
        await store._async_write_data(private)

    assert raised.value.errno == errno.ENOSPC
    rendered = str(raised.value)
    assert "Private storage write failed" in rendered
    assert "/config/.storage/private" not in rendered
    assert "PRIVATE-CONTENT-MARKER" not in rendered
    assert raised.value.__cause__ is None


@pytest.mark.asyncio
async def test_strict_store_handles_writer_error_without_oserror_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_write(_self, _data):
        raise WriteError("writer failed")

    monkeypatch.setattr(Store, "_async_write_data", fail_write)
    store = object.__new__(PropagatingWriteStore)

    with pytest.raises(OSError) as raised:
        await store._async_write_data({})

    assert raised.value.errno is None
    assert "Private storage write failed" in str(raised.value)


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("operation", ["async_load", "_async_write_data"])
async def test_cancelled_scoped_io_keeps_restore_excluded_until_settlement(
    monkeypatch, failure, operation
):
    """Repeated cancellation cannot release the reader around surviving I/O."""
    from custom_components.extended_openai_conversation_responses.agent_maintenance import (
        AgentMaintenanceGate,
    )
    from custom_components.extended_openai_conversation_responses.strict_store import (
        RecoveryGuardedStore,
    )

    gate = AgentMaintenanceGate()
    entered, release, writer_queued, restore_entered = (
        asyncio.Event() for _ in range(4)
    )
    store = object.__new__(RecoveryGuardedStore)
    store._recovery_gate = gate

    async def held_native(_self, *_args):
        entered.set()
        await release.wait()
        if failure:
            raise OSError("settled native I/O failed")

    wait_for = gate._condition.wait_for

    async def observed_wait(predicate):
        if gate._waiting_writers:
            writer_queued.set()
        return await wait_for(predicate)

    monkeypatch.setattr(Store, operation, held_native)
    monkeypatch.setattr(gate._condition, "wait_for", observed_wait)
    io = (
        store.async_load()
        if operation == "async_load"
        else store._async_write_data({"data": {}})
    )
    task = asyncio.create_task(io)
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and gate._active_readers == 1

    async def restore():
        async with gate.exclusive():
            restore_entered.set()

    maintenance = asyncio.create_task(restore())
    await writer_queued.wait()
    assert not restore_entered.is_set() and not maintenance.done()
    release.set()
    with pytest.raises(OSError if failure else asyncio.CancelledError):
        await task
    await maintenance
    assert restore_entered.is_set() and gate._active_readers == 0


@pytest.mark.parametrize("owned_payload", [False, True])
async def test_delayed_callback_waits_before_entering_ha_store_writer(
    monkeypatch, owned_payload
):
    """Writes wait before taking HA's writer lock and keep their admitted data."""
    from contextvars import Context

    from custom_components.extended_openai_conversation_responses.agent_maintenance import (
        AgentMaintenanceGate,
    )
    from custom_components.extended_openai_conversation_responses.strict_store import (
        RecoveryGuardedStore,
    )

    gate = AgentMaintenanceGate()
    store = object.__new__(RecoveryGuardedStore)
    store._recovery_gate = gate
    attempted, base_entered = asyncio.Event(), asyncio.Event()
    wait_for = gate._condition.wait_for
    payload = {"data": {"generation": 1}}
    args = (payload,) if owned_payload else ()

    async def observed_wait(predicate):
        if gate._writer_active:
            attempted.set()
        return await wait_for(predicate)

    async def base_writer(_self, *forwarded):
        assert len(forwarded) == len(args)
        if owned_payload:
            assert forwarded[0] is payload
        base_entered.set()

    monkeypatch.setattr(gate._condition, "wait_for", observed_wait)
    monkeypatch.setattr(Store, "_async_handle_write_data", base_writer)
    async with gate.exclusive():
        callback = asyncio.create_task(
            store._async_handle_write_data(*args), context=Context()
        )
        queued = asyncio.create_task(attempted.wait())
        await asyncio.wait({callback, queued}, return_when=asyncio.FIRST_COMPLETED)
        assert attempted.is_set() and not callback.done() and not base_entered.is_set()
        await queued
    await callback
    assert base_entered.is_set()


@pytest.mark.parametrize("stage", ["type", "cancel", "ignored"])
async def test_failed_pending_save_cannot_escape_through_shutdown(
    hass, monkeypatch, stage
):
    """The failed callback owns the pending slot and both of its listeners."""
    store = _TestPrivateStore(hass, 1, "test_pending_store")
    await store.async_save({"generation": 1})
    store.async_delay_save(lambda: {"generation": 0}, 3600)

    async def fail(*args, **kwargs):
        if stage == "cancel":
            raise asyncio.CancelledError
        if stage == "type":
            raise TypeError("private contents")
        # A future Store that only queues and never consumes this save.

    expected = asyncio.CancelledError if stage == "cancel" else OSError
    with monkeypatch.context() as fault:
        fault.setattr(Store, "_async_handle_write_data", fail)
        with pytest.raises(expected) as caught:
            await store.async_save({"generation": 2})
    assert "private contents" not in str(caught.value)
    assert store._data is None
    assert store._delay_handle is None
    assert store._unsub_final_write_listener is None
    await store._async_handle_write_data()
    assert await store.async_load() == {"generation": 1}
    await store.async_save({"generation": 3})
    assert await _TestPrivateStore(hass, 1, store.key).async_load() == {"generation": 3}


async def test_readback_cannot_adopt_another_pending_checkpoint(hass, monkeypatch):
    store = _TestPrivateStore(hass, 1, "test_newer_write")
    await store.async_save({"generation": 1})
    data = {"generation": 2}

    async def fail(self, *args, **kwargs):
        self.async_delay_save(lambda: data, 3600)
        # Native loads may evaluate a delayed factory into the same object.
        assert await self.async_load() == data
        assert self._data["data"] is data
        raise OSError("old write failed")

    with monkeypatch.context() as fault:
        fault.setattr(Store, "_async_handle_write_data", fail)
        with pytest.raises(OSError, match="old write"):
            await store.async_save(data)
    with pytest.raises(OSError, match="cannot yet be verified"):
        await store.async_load()
    assert store._delay_handle is not None
    assert store._unsub_final_write_listener is not None
    assert await _TestPrivateStore(hass, 1, store.key).async_load() == {"generation": 1}
    await store._async_handle_write_data()
    assert await store.async_load() == data
    assert await _TestPrivateStore(hass, 1, store.key).async_load() == data


async def test_readback_rejects_unsettled_views_and_interleaved_generations(
    hass, monkeypatch
):
    store = _TestPrivateStore(hass, 1, "test_readback")
    await store.async_save({"generation": 1})
    store._verify_readback = True
    for attr, value in (
        ("_load_empty", True),
        ("_load_future", hass.loop.create_future()),
    ):
        with monkeypatch.context() as fault:
            fault.setattr(store, attr, value)
            with pytest.raises(OSError, match="cannot yet be verified"):
                await store.async_load()
    load = Store._async_load_data

    async def overlapping(self):
        prior = await load(self)
        self.async_delay_save(lambda: {"generation": 3}, 3600)
        return prior

    with monkeypatch.context() as fault:
        fault.setattr(Store, "_async_load_data", overlapping)
        with pytest.raises(OSError, match="changed while verifying"):
            await store.async_load()
    await store._async_handle_write_data()
    assert await store.async_load() == {"generation": 3}


@pytest.mark.parametrize("stop", [True, False])
async def test_two_direct_saves_each_own_their_write(hass, monkeypatch, stop):
    from homeassistant.core import CoreState

    store = _TestPrivateStore(hass, 1, "test_immediate_saves")
    native = store._async_write_data
    entered, resume, second_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def block(data):
        calls.append(data["data"]["generation"])
        if len(calls) == 1:
            entered.set()
            await resume.wait()
            raise OSError("first only")
        await native(data)

    async def second():
        second_started.set()
        await store.async_save({"generation": 2})

    with monkeypatch.context() as fault:
        if stop:
            fault.setattr(hass, "state", CoreState.stopping)
        fault.setattr(store, "_async_write_data", block)
        first = asyncio.create_task(store.async_save({"generation": 1}))
        await asyncio.wait_for(entered.wait(), 5)
        later = asyncio.create_task(second())
        try:
            await asyncio.wait_for(second_started.wait(), 5)
            assert not later.done()
            assert store._data is None
        finally:
            resume.set()
        with pytest.raises(OSError, match="first only"):
            await first
        await later
    assert calls == [1, 2]
    assert store._data is None
    assert await _TestPrivateStore(hass, 1, store.key).async_load() == {"generation": 2}


def test_save_guidance_keeps_the_storage_remedy_and_hides_private_values():
    from custom_components.extended_openai_conversation_responses.mutation_outcomes import (
        mutation_error_message,
    )

    failure = OSError(errno.ENOSPC, "private data", "/private/settings")
    message = mutation_error_message(failure)
    assert "free disk space" in message
    assert "Reload" in message
    assert "private" not in message
    assert (
        mutation_error_message(ValueError("Choose a valid date"))
        == "Choose a valid date"
    )


@pytest.mark.parametrize("barrier", ["set_load_empty", "make_read_only"])
async def test_emergency_store_cannot_acknowledge_or_publish_an_edit(hass, barrier):
    store = _TestPrivateStore(hass, 1, "read_only_edit")
    await store.async_save({"generation": 1})
    path = Path(store.path)
    before = path.read_bytes()
    getattr(store, barrier)()
    with pytest.raises(OSError) as exc:
        await store.async_save({"generation": 2})
    assert exc.value.errno == errno.EROFS
    assert path.read_bytes() == before
    assert store._data is None
    assert await store.async_load() == (
        None if barrier == "set_load_empty" else {"generation": 1}
    )


async def test_read_only_request_rule_migration_is_still_a_read(hass):
    """HA asks to save after migration, including when loading a sibling."""
    from custom_components.extended_openai_conversation_responses.request_rules import (
        _request_rule_store,
    )

    probe = _request_rule_store(hass, "provider", "other", read_only=True)
    await Store(hass, 1, probe.key).async_save({"rules": []})
    path = Path(probe.path)
    before = path.read_bytes()
    loaded = await probe.async_load()
    assert "wording_groups" in loaded
    assert loaded["rules"] == []
    assert path.read_bytes() == before
    with pytest.raises(OSError) as exc:
        await probe.async_save({"rules": []})
    assert exc.value.errno == errno.EROFS
    assert path.read_bytes() == before


async def test_read_only_probe_cannot_authorize_a_child_task_write(hass, monkeypatch):
    store = _TestPrivateStore(hass, 1, "read_only_child").bind_agent(
        "provider", "agent"
    )
    await store.async_save({"generation": 1})
    store.make_read_only()
    native_load = Store._async_load_data

    async def read(current):
        child = asyncio.create_task(store.async_save({"generation": 2}))
        with pytest.raises(OSError) as exc:
            await child
        assert exc.value.errno == errno.EROFS
        return await native_load(current)

    monkeypatch.setattr(Store, "_async_load_data", read)
    assert await store.async_load() == {"generation": 1}


async def test_an_equal_checkpoint_cannot_acknowledge_a_skipped_explicit_save(
    hass, monkeypatch
):
    """Only the admitted payload can earn its receipt, even on a silent return."""
    store = _TestPrivateStore(hass, 1, "test_skipped_save")
    await store.async_save({"generation": 1})
    edit = {"generation": 2}
    native = Store._async_handle_write_data

    async def coalesce(self, *args):
        self.async_delay_save(edit.copy, 3600)
        await native(self)

    with monkeypatch.context() as fault:
        fault.setattr(Store, "_async_handle_write_data", coalesce)
        with pytest.raises(OSError, match="could not confirm"):
            await store.async_save(edit)
    assert store._receipt is None
    # The manager may now reconcile against the independently committed file.
    assert await store.async_load() == edit
    assert await _TestPrivateStore(hass, 1, store.key).async_load() == edit
