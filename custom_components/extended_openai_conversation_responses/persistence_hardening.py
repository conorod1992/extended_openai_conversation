"""Private Store permission repair and durable generation settlement."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import os
import stat
from typing import Any, Literal

from homeassistant.helpers.storage import Store

from .mutation_outcomes import mark_mutation_failure
from .operation_settlement import async_observe_owned_operation

_PRIVATE_STORE_MODE = 0o600


class StorageRepairRequired(ValueError):
    """Lossy persistence is blocked while the original store is repair evidence."""

    def __init__(self, category: str, *, detail: str | None = None) -> None:
        message = (
            f"{category} storage needs repair; its original data has been preserved. "
            "Ask an administrator to repair the store while Home Assistant is stopped, "
            "or recover a validated backup into a clean assistant."
        )
        super().__init__(f"{message} {detail}" if detail else message)
        mark_mutation_failure(self, "rejected")


def _repair_private_store_mode(path: str) -> None:
    """Tighten one existing Store file without rewriting unchanged JSON."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        return
    if mode != _PRIVATE_STORE_MODE:
        os.chmod(path, _PRIVATE_STORE_MODE)


async def _async_repair_private_store_mode(store: Any) -> None:
    """Tighten permissions on a historical Home Assistant Store before loading."""
    if not isinstance(store, Store):
        return
    await store.hass.async_add_executor_job(_repair_private_store_mode, store.path)


async def _async_settle_transactional_save(
    save: Awaitable[None],
    restore_committed_state: Callable[[], None],
    remember_committed_state: Callable[[], None],
    reconcile_failed_state: Callable[[], Awaitable[None]] | None,
    invalidate_state: Callable[[], None],
    *,
    record_execution: bool = True,
    record_failure: bool = True,
    reconcile_committed_state: Callable[[], Awaitable[object]] | None = None,
    failed_save_outcome: Callable[[], Literal["committed", "rejected", "uncertain"]]
    | None = None,
) -> None:
    """Settle a write, its readback, and any required committed follow-up.

    Managers install their entire validated generation in reconcile_failed_state.
    Committed follow-up runs after publication and receipt settlement.
    Set record_execution=False when an enclosing operation owns the receipt;
    internal persistence must not start or settle that enclosing operation.
    Set record_failure=False for housekeeping unrelated to the requested write.
    """
    from .execution_outcomes import (
        execution_completed,
        execution_rejected,
        execution_started,
    )

    try:
        receipt = execution_started(kind="persistence") if record_execution else None
    except BaseException:
        # Managers install candidate RAM state before entering this helper. A
        # recovery guard rejects before the coroutine starts: restore RAM and
        # dispose of that unstarted coroutine instead of leaking it.
        if inspect.iscoroutine(save):
            save.close()
        restore_committed_state()
        raise
    cancellation: asyncio.CancelledError | None = None

    async def settle(operation: Awaitable[object]) -> None:
        nonlocal cancellation
        # The lock owner must observe both surviving writes and readbacks. A
        # second cancellation cannot abandon recovery or release the lock early.
        outcome, interrupted = await async_observe_owned_operation(operation)
        if cancellation is None:
            cancellation = interrupted
        outcome.result()

    try:
        await settle(save)
    except BaseException as err:
        if reconcile_failed_state is None:
            # Initialization repairs do not yet have a usable validator for
            # reloading. Preserve their established rollback/retry behavior.
            restore_committed_state()
        else:
            try:
                await settle(reconcile_failed_state())
            except BaseException:
                # A failed read cannot establish which generation reached disk.
                invalidate_state()
        outcome = (
            failed_save_outcome() if failed_save_outcome is not None else "uncertain"
        )
        if outcome == "committed":
            execution_completed(receipt)
        elif outcome == "rejected":
            execution_rejected(receipt)
        if cancellation is not None:
            raise cancellation from err
        if record_failure and isinstance(err, Exception):
            mark_mutation_failure(err, outcome)
        raise

    remember_committed_state()
    if record_execution:
        execution_completed(receipt)
    if reconcile_committed_state is not None:
        try:
            await settle(reconcile_committed_state())
        except BaseException as err:
            if cancellation is not None:
                raise cancellation from err
            if record_failure and isinstance(err, Exception):
                mark_mutation_failure(err, "committed")
            raise
    if cancellation is not None:
        raise cancellation
