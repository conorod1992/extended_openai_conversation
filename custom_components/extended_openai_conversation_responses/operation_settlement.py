"""Wait for owned work before releasing its resource or reporting cancellation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import cast


@dataclass(slots=True, repr=False)
class _OwnedOutcome[T]:
    value: T | None = None
    failure: BaseException | None = None

    def result(self) -> T:
        if self.failure is not None:
            raise self.failure
        return cast(T, self.value)


async def async_observe_owned_operation[T](
    operation: Awaitable[T],
) -> tuple[_OwnedOutcome[T] | asyncio.Future[T], asyncio.CancelledError | None]:
    """Keep the operation's outcome and the caller's interruption available."""
    if isinstance(operation, asyncio.Future):
        return operation, await async_wait_owned_cleanup(operation)

    async def observe() -> _OwnedOutcome[T]:
        # Asyncio slow-task warnings render both task results and exceptions.
        # Keep either outcome out of the task's repr until its owner retrieves it.
        try:
            return _OwnedOutcome(value=await operation)
        except BaseException as err:
            return _OwnedOutcome(failure=err)

    task = asyncio.create_task(observe())
    cancellation = await async_wait_owned_cleanup(task)
    return task.result(), cancellation


async def async_settle_owned_operation[T](operation: Awaitable[T]) -> T:
    """Drain owned work, giving its failure priority over caller cancellation.

    The caller retains its existing lock/lease for this entire await. This does
    not acquire ownership, retry an action or establish an execution outcome.
    Transaction reconciliation and best-effort cleanup can need other policies.
    """
    outcome, cancellation = await async_observe_owned_operation(operation)
    result = outcome.result()
    if cancellation is not None:
        raise cancellation
    return result


async def async_wait_owned_cleanup[T](
    task: asyncio.Future[T],
) -> asyncio.CancelledError | None:
    """Drain an existing cleanup task without logging its private failure.

    Return the first caller cancellation; the owner must inspect task.result()
    and apply its own failure/cancellation policy. Unlike shield, wait does not
    install the runtime's failure logger on a cancelled outer await.
    """
    cancellation: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as err:
            if cancellation is None:
                cancellation = err
    return cancellation
