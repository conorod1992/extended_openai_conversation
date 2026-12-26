"""Make critical HA Store write failures visible to EOAI transactions.

HA Store logs and swallows serialization and file-writer failures. EOAI's
transactions must receive those failures before publishing the mutation.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import errno
from functools import cached_property
from pathlib import Path
from typing import Any, Never, Self

from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store, get_internal_store_manager
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError, load_json

from .agent_maintenance import AgentMaintenanceGate, get_agent_maintenance_gate
from .operation_settlement import async_settle_owned_operation
from .operational_errors import StorageSerializationFailure, storage_failure_reason
from .persistence_hardening import StorageRepairRequired

_async_settle_store_io = async_settle_owned_operation
_READ_ONLY_LOAD: ContextVar[tuple[object, asyncio.Task[Any] | None] | None] = (
    ContextVar("eoai_read_only_store_load", default=None)
)

STORE_ENVELOPE_ERRORS = (
    KeyError,
    TypeError,
)


def _empty_store_evidence(
    path: str, allow_legacy_empty_envelope: bool
) -> tuple[bool, bool]:
    """Report an existing file or preserved corruption when HA returns None."""
    file = Path(path)
    try:
        file.lstat()
    except FileNotFoundError:
        try:
            corrupt = any(
                item.name.startswith(file.name + ".corrupt.")
                for item in file.parent.iterdir()
            )
        except FileNotFoundError:
            corrupt = False
        return False, corrupt
    if allow_legacy_empty_envelope and load_json(file, default=None) == {}:
        return False, False
    return True, False


class RecoveryGuardedStore(Store[dict[str, Any]]):
    """Preserve Store failure semantics while excluding pending restore generations."""

    _recovery_gate: AgentMaintenanceGate | None = None

    def bind_agent(self, entry_id: str, subentry_id: str) -> Self:
        gate = get_agent_maintenance_gate(self.hass, entry_id, subentry_id)
        if self._recovery_gate is not None and self._recovery_gate is not gate:
            self._recovery_gate.unregister_store(self)
        self._recovery_gate = gate
        gate.register_store(self)
        return self

    @property
    def recovery_pending(self) -> bool:
        return self._recovery_gate is not None and self._recovery_gate.recovery_required

    def require_available(self) -> None:
        if self._recovery_gate is not None:
            self._recovery_gate.require_available()

    async def async_load(self) -> dict[str, Any] | None:
        if self._recovery_gate is None:
            return await self._async_load_owned()
        async with self._recovery_gate.shared(maintenance=True):
            return await _async_settle_store_io(self._async_load_owned())

    async def _async_load_owned(self) -> dict[str, Any] | None:
        return await super().async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        if self._recovery_gate is None:
            await self._async_save_owned(data)
            return
        async with self._recovery_gate.shared(maintenance=True):
            await _async_settle_store_io(self._async_save_owned(data))

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        """Save inside the same maintenance admission as any required flush."""
        await super().async_save(data)

    async def _async_handle_write_data(self, *args: dict[str, Any] | None) -> None:
        # Delayed Store callbacks enter here before HA takes its native writer
        # lock. Waiting for maintenance while holding that lock would deadlock
        # recovery's own save to this same Store.
        # Newer HA passes the admitted payload to immediate writes. Preserve
        # that object so the native writer can settle the correct generation.
        write: Callable[..., Awaitable[None]] = super()._async_handle_write_data
        if self._recovery_gate is None:
            await write(*args)
            return
        async with self._recovery_gate.shared(maintenance=True):
            await _async_settle_store_io(write(*args))

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        if self._recovery_gate is None:
            await super()._async_write_data(data)
            return
        async with self._recovery_gate.shared(maintenance=True):
            await _async_settle_store_io(super()._async_write_data(data))

    async def async_remove(self) -> None:
        if self._recovery_gate is None:
            await super().async_remove()
            return
        async with self._recovery_gate.shared(maintenance=True):
            await _async_settle_store_io(super().async_remove())


@dataclass(slots=True)
class _WriteReceipt:
    """Track a direct save even if an earlier HA callback takes its envelope."""

    payload: dict[str, Any]
    confirmed: bool = False


class AcknowledgedWriteStore(RecoveryGuardedStore):
    """Use HA storage with explicit acknowledgement of immediate writes."""

    _generation = 0
    _verify_readback = False
    _receipt: _WriteReceipt | None = None

    @cached_property
    def _immediate_writes(self) -> asyncio.Lock:
        # Older HA releases share one pending slot across all direct saves.
        # Acquire before HA installs the envelope, outside its writer lock.
        return asyncio.Lock()

    def async_delay_save(
        self, data_func: Callable[[], dict[str, Any]], delay: float = 0
    ) -> None:
        self._generation += 1
        super().async_delay_save(data_func, delay)

    async def _async_load_owned(self) -> dict[str, Any] | None:
        """Only reconcile a lost acknowledgement against a settled generation."""
        if self._read_only:
            # HA calls async_save internally to migrate even read-only siblings.
            # Distinguish that read from edits arriving in another task.
            token = _READ_ONLY_LOAD.set((self, asyncio.current_task()))
            try:
                return await self._async_read_settled()
            finally:
                _READ_ONLY_LOAD.reset(token)
        return await self._async_read_settled()

    async def _async_read_settled(self) -> dict[str, Any] | None:
        if not self._verify_readback:
            return await super()._async_load_owned()
        async with self._write_lock:
            # Never mistake an overlapping load, a delayed checkpoint, or HA's
            # read-only emergency view for proof of what reached the file.
            if (
                self._data is not None
                or self._load_empty
                or self._load_future is not None
            ):
                raise OSError("Stored changes cannot yet be verified")
            get_internal_store_manager(self.hass).async_invalidate(self.key)
            generation = self._generation
        # HA may migrate while loading. Holding its writer lock would deadlock.
        value = await super()._async_load_owned()
        if self._generation != generation:
            raise OSError("Storage changed while verifying a save")
        self._verify_readback = False
        return value

    def _require_writable(self) -> None:
        if self._load_empty or self._read_only:
            raise OSError(errno.EROFS, "Home Assistant storage is read-only")

    async def async_save(self, data: dict[str, Any]) -> None:
        # Check before agent maintenance wraps the operation in a separate
        # task. A child inheriting a reader's context is not that reader.
        if self._read_only and _READ_ONLY_LOAD.get() == (self, asyncio.current_task()):
            return
        await super().async_save(data)

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        async with self._immediate_writes:
            self._require_writable()
            self._generation += 1
            generation = self._generation

            def owns_pending() -> bool:
                # Identity matters. A later checkpoint may even contain an
                # equal value, or evaluate its factory to the same object.
                return (
                    self._generation == generation
                    and self._data is not None
                    and self._data.get("data") is data
                )

            self._receipt = receipt = _WriteReceipt(data)
            try:
                await super()._async_save_owned(data)
                if owns_pending():
                    # During shutdown HA only queues the save. Finish it before
                    # acknowledging the user or releasing maintenance ownership.
                    await self._async_handle_write_data()
                    if owns_pending():
                        raise OSError("Home Assistant did not settle the save")
                # HA consumes a pending write without error if the store turned
                # read-only while it waited for the native writer lock.
                self._require_writable()
                if not receipt.confirmed:
                    # The pending slot can also be empty after a different
                    # callback failed or HA coalesced a later checkpoint.
                    raise OSError("Home Assistant could not confirm the save")
            except BaseException as err:
                self._verify_readback = True
                if owns_pending():
                    # Retire only our unconsumed envelope, synchronously before
                    # any timer or shutdown listener can commit it. The writer
                    # clears this slot itself before handing work to the executor.
                    self._data = None
                    self._async_cleanup_delay_listener()
                    self._async_cleanup_final_write_listener()
                if isinstance(err, TypeError):
                    raise OSError("Home Assistant could not confirm the save") from None
                raise
            finally:
                self._receipt = None
            self._verify_readback = False

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        receipt = self._receipt
        try:
            await super()._async_write_data(data)
        except SerializationError:
            # HA's outer handler would log the offending private value and return
            # normally. Use a different exception type so transactions reconcile
            # instead of publishing an unpersisted candidate as committed.
            raise StorageSerializationFailure(
                "Private storage serialization failed; "
                "the EOAI state change could not be persisted"
            ) from None
        except WriteError as error:
            cause = error.__cause__
            number = cause.errno if isinstance(cause, OSError) else None
            # Do not expose the HA storage path or a private payload upstream.
            raise OSError(
                number,
                f"Private storage write failed: {storage_failure_reason(number)}; "
                "the EOAI state change could not be persisted",
            ) from None
        if receipt is not None and data.get("data") is receipt.payload:
            receipt.confirmed = True


class PropagatingWriteStore(AcknowledgedWriteStore):
    """Require successful writes and guard authoritative data against corruption."""

    _corruption_unavailable = False
    _allow_legacy_empty_envelope = False
    _null_payload_label: str | None = None
    _null_payload_unavailable = False
    _envelope_unavailable = False
    _newer_version: tuple[int, int] | None = None

    @property
    def corruption_unavailable(self) -> bool:
        """Report a native read rejection without permitting its barrier to be reset."""
        return self._corruption_unavailable

    @property
    def rejected_payload(self) -> bool:
        """Report corrupted data that an authorized journal can replace."""
        return (
            self._corruption_unavailable
            or self._null_payload_unavailable
            or self._envelope_unavailable
        )

    def _require_supported_version(self) -> None:
        if self._newer_version is not None:
            raise UnsupportedStorageVersionError(self.key, *self._newer_version)

    def _raise_null_payload_repair(self) -> Never:
        self._null_payload_unavailable = True
        raise StorageRepairRequired(self._null_payload_label or "EOAI")

    async def _async_load_data(self) -> Any:
        """Retain HA's raw payload contract; managers validate record shapes."""
        try:
            load: Callable[[], Awaitable[object]] = super()._async_load_data
            result = await load()
        except UnsupportedStorageVersionError as err:
            self._newer_version = (err.found_version, err.max_supported_version)
            raise
        except STORE_ENVELOPE_ERRORS as err:
            self._envelope_unavailable = True
            raise StorageRepairRequired(self._null_payload_label or "EOAI") from err
        if self._load_empty:
            return result  # Preserve HA's explicit read-only emergency mode.
        if result is not None:
            self._corruption_unavailable = False
        else:
            exists, corrupt = await self.hass.async_add_executor_job(
                _empty_store_evidence, self.path, self._allow_legacy_empty_envelope
            )
            if corrupt:
                self._corruption_unavailable = True
            elif exists and self._null_payload_label is not None:
                # HA returns None for {} and null payloads. An unexpected file
                # appearing after its read is also unsafe to treat as absence.
                self._raise_null_payload_repair()
        if self._corruption_unavailable:
            raise StorageRepairRequired("EOAI")
        self._null_payload_unavailable = self._envelope_unavailable = False
        self._newer_version = None
        return result

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> Any:
        if old_data is None and self._null_payload_label is not None:
            self._raise_null_payload_repair()
        migrate: Callable[[int, int, object], Awaitable[object]] = (
            super()._async_migrate_func
        )
        return await migrate(old_major_version, old_minor_version, old_data)

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        self._require_supported_version()
        if self.rejected_payload:
            raise StorageRepairRequired(self._null_payload_label or "EOAI")
        await super()._async_save_owned(data)


async def async_remove_agent_stores(gate: AgentMaintenanceGate) -> None:
    """Retire actual Store callbacks before erasure under exclusive ownership.

    Disk orphan discovery remains separate: weak ownership covers live callbacks,
    not files whose handles have already gone away. All manager workers must have
    settled before the caller enters this deletion phase.
    """
    if not gate.owns_exclusive():
        raise RuntimeError("Store deletion requires exclusive agent maintenance")
    for store in gate.storage_resources:
        store._async_cleanup_delay_listener()
        store._async_cleanup_final_write_listener()
        await store.async_remove()


@asynccontextmanager
async def async_storage_lock(storage: Any, lock: asyncio.Lock) -> AsyncIterator[None]:
    """Own manager settlement before taking its lock, including reconciliation."""
    store = (
        storage
        if isinstance(storage, RecoveryGuardedStore)
        else getattr(storage, "_store", None)
    )
    if isinstance(store, RecoveryGuardedStore) and store._recovery_gate is not None:
        async with store._recovery_gate.shared(maintenance=True), lock:
            yield
    else:
        async with lock:
            yield
