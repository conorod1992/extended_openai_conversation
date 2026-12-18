"""Make critical HA Store write failures visible to EOAI transactions.

HA Store logs and swallows serialization and file-writer failures. EOAI's
transactions must receive those failures before publishing the mutation.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Never, Self

from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError, load_json

from .agent_maintenance import AgentMaintenanceGate, get_agent_maintenance_gate
from .operation_settlement import async_settle_owned_operation
from .operational_errors import StorageSerializationFailure, storage_failure_reason
from .persistence_hardening import StorageRepairRequired

_async_settle_store_io = async_settle_owned_operation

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
            return await super().async_load()
        async with self._recovery_gate.shared(maintenance=True):
            return await _async_settle_store_io(super().async_load())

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


class AcknowledgedWriteStore(RecoveryGuardedStore):
    """Use HA storage with explicit acknowledgement of immediate writes."""

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        await super()._async_save_owned(data)
        # Store.async_save otherwise only queues this generation while stopping.
        # A critical acknowledgement requires the writer to finish, including its
        # listener cleanup, before maintenance ownership and manager locks release.
        if self._data is not None:
            await self._async_handle_write_data()

    async def _async_write_data(self, data: dict[str, Any]) -> None:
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
