"""Per-agent quiescence barrier for multi-store maintenance operations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, cast
from weakref import ReferenceType, WeakSet, ref

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import CONF_READ_ONLY, DOMAIN
from .operation_settlement import (
    async_observe_owned_operation,
    async_settle_owned_operation,
)

if TYPE_CHECKING:
    from homeassistant.helpers.storage import Store

_AGENT_MAINTENANCE_GATES = f"{DOMAIN}.agent_maintenance_gates"

# Child tasks inherit the request context and can outlive it. Never keep a
# gate alive through a copied context or treat a released lease as ownership.
_READER_GATES: ContextVar[tuple[ReferenceType[AgentMaintenanceGate], ...]] = ContextVar(
    "extended_openai_reader_gates", default=()
)


def _live_reader_gates() -> tuple[ReferenceType[AgentMaintenanceGate], ...]:
    """Ignore expired ancestors inherited through copied task contexts."""
    if not (peers := _READER_GATES.get()):
        return ()
    return tuple(
        peer for peer in peers if (gate := peer()) is not None and gate._owns_reader()
    )


class AgentRestoreRecoveryRequired(HomeAssistantError):
    """An unsettled restore temporarily blocks normal agent work."""


class AgentMaintenanceGate:
    """Writer-preferring reader/writer gate for one conversation agent."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active_readers = 0
        self._reader_owner: ContextVar[object | None] = ContextVar(
            f"extended_openai_maintenance_reader_{id(self)}", default=None
        )
        self._reader_depth: dict[object, int] = {}
        self._reader_tasks: dict[asyncio.Task[Any], int] = {}
        self._retiring = False
        self._waiting_writers = 0
        self._writer_active = False
        self.recovery_required = False
        self.deleted = False
        self._exclusive_owner: ContextVar[object | None] = ContextVar(
            f"extended_openai_maintenance_writer_{id(self)}", default=None
        )
        self._active_owner: object | None = None
        self._recovery_owner: object | None = None
        self._stores: WeakSet[Store[Any]] = WeakSet()

    def register_store(self, store: Store[Any]) -> None:
        """Track one exact live handle without retaining unloaded resources."""
        self._stores.add(store)

    def unregister_store(self, store: Store[Any]) -> None:
        """Move a handle's cleanup ownership when its existing binding changes."""
        self._stores.discard(store)

    @property
    def storage_resources(self) -> tuple[Store[Any], ...]:
        """Hold live handles strongly for the duration of exclusive deletion."""
        return tuple(self._stores)

    def require_available(self) -> None:
        """Reject indeterminate generations except inside owned recovery work."""
        reader_owner = self._reader_owner.get()
        if self.deleted or (
            self._retiring
            and not self.owns_exclusive()
            and not self._reader_depth.get(reader_owner, 0)
        ):
            raise HomeAssistantError("This assistant has been deleted")
        if self.recovery_required and not (
            self._active_owner is not None
            and self._exclusive_owner.get() is self._active_owner
            and self._recovery_owner is self._active_owner
        ):
            raise AgentRestoreRecoveryRequired(
                "Assistant restore recovery is required; retry after recovery completes"
            )

    def require_idle(self) -> None:
        """Require a settled maintenance generation without waiting for a lease."""
        self.require_available()
        if self._writer_active:
            raise HomeAssistantError(
                "Assistant maintenance is in progress. Wait for it to finish and try again."
            )

    async def async_wait_idle(self) -> None:
        """Let platform reloads observe the settled maintenance outcome."""
        async with self._condition:
            await self._condition.wait_for(lambda: not self._writer_active)

    async def async_retire_readers(self) -> None:
        """Stop deleted-agent requests, settling their cancellation-owned work."""
        current = asyncio.current_task()
        async with self._condition:
            self._retiring = True
            tasks = [
                task
                for task in self._reader_tasks
                if task is not current and not task.done()
            ]
            for task in tasks:
                task.cancel()
        # Readers need the condition to release their leases. Native writes may
        # defer cancellation until their owned work is settled; deletion must wait.
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def owns_exclusive(self) -> bool:
        """Whether this logical task still owns the active maintenance lease."""
        return (
            self._active_owner is not None
            and self._exclusive_owner.get() is self._active_owner
        )

    def _owns_reader(self) -> bool:
        return self._reader_owner.get() in self._reader_depth

    @contextmanager
    def recovery_work(self) -> Iterator[None]:
        """Permit only the exclusive owner's recovery to access affected stores."""
        owner = self._exclusive_owner.get()
        if owner is None or owner is not self._active_owner:
            raise RuntimeError("Recovery requires exclusive maintenance ownership")
        previous = self._recovery_owner
        self._recovery_owner = owner
        try:
            yield
        finally:
            self._recovery_owner = previous

    @asynccontextmanager
    async def shared(
        self, *, maintenance: bool = False, wait_for_writer: bool = True
    ) -> AsyncIterator[None]:
        """Enter ordinary agent work, preserving a logical lease across child tasks."""
        self.require_available()
        if maintenance and self.owns_exclusive():
            yield
            return
        owner = self._reader_owner.get()
        tokens = None

        async with self._condition:
            depth = self._reader_depth.get(owner, 0) if owner is not None else 0
            if depth:
                # Context variables propagate into child tasks created by Home
                # Assistant Script. Treat those descendants as part of the same
                # logical request so a waiting writer cannot deadlock on its parent.
                self._reader_depth[owner] = depth + 1
            else:
                peers = _live_reader_gates()
                # Never queue a new reader behind a writer while holding a
                # peer's lease. Mutual delegation with two queued backups
                # would leave each backup waiting for the other's caller.
                if (self._writer_active or self._waiting_writers) and (
                    not wait_for_writer or peers
                ):
                    raise HomeAssistantError(
                        "Another assistant has pending maintenance. Wait for it to "
                        "finish and try again."
                    )
                await self._condition.wait_for(
                    lambda: not self._writer_active and self._waiting_writers == 0
                )
                self.require_available()
                owner = object()
                tokens = (
                    self._reader_owner.set(owner),
                    _READER_GATES.set((*peers, ref(self))),
                )
                self._reader_depth[owner] = 1
                self._active_readers += 1
            task = asyncio.current_task()
            if task is not None:
                self._reader_tasks[task] = self._reader_tasks.get(task, 0) + 1
        try:
            yield
        finally:
            if owner is None:  # pragma: no cover - every admitted reader owns a token
                raise RuntimeError("Agent maintenance reader lease was not established")
            async with self._condition:
                if task is not None:
                    task_depth = self._reader_tasks[task]
                    if task_depth > 1:
                        self._reader_tasks[task] = task_depth - 1
                    else:
                        del self._reader_tasks[task]
                depth = self._reader_depth[owner]
                if depth > 1:
                    self._reader_depth[owner] = depth - 1
                else:
                    del self._reader_depth[owner]
                    self._active_readers -= 1
                    if self._active_readers == 0:
                        self._condition.notify_all()
            if tokens is not None:
                owner_token, gates_token = tokens
                _READER_GATES.reset(gates_token)
                self._reader_owner.reset(owner_token)

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        """Drain readers and exclude new work for one maintenance operation."""
        acquired = False
        async with self._condition:
            if self._owns_reader():
                raise HomeAssistantError(
                    "This operation needs exclusive assistant access. Run it "
                    "outside the active conversation or Request Rule."
                )
            # A caller holding another assistant's reader cannot wait here:
            # the other reader may be attempting the reciprocal operation.
            # Check under the condition lock before registering as a writer.
            if (
                self._active_readers or self._writer_active or self._waiting_writers
            ) and _live_reader_gates():
                raise HomeAssistantError(
                    "The other assistant is busy. Run maintenance after its current work finishes."
                )
            self._waiting_writers += 1
            try:
                await self._condition.wait_for(
                    lambda: not self._writer_active and self._active_readers == 0
                )
                self._writer_active = True
                self._active_owner = object()
                acquired = True
            finally:
                self._waiting_writers -= 1
                if not acquired:
                    # A cancelled writer must not strand readers behind its waiter bit.
                    self._condition.notify_all()
        token = self._exclusive_owner.set(self._active_owner)
        try:
            yield
        finally:
            self._exclusive_owner.reset(token)
            async with self._condition:
                self._writer_active = False
                self._active_owner = None
                self._condition.notify_all()


def get_agent_maintenance_gate(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> AgentMaintenanceGate:
    """Return the process-local gate for one exact agent."""
    gates = cast(
        dict[tuple[str, str], AgentMaintenanceGate],
        hass.data.setdefault(_AGENT_MAINTENANCE_GATES, {}),
    )
    key = (entry_id, subentry_id)
    gate = gates.get(key)
    if gate is None:
        gate = gates.setdefault(key, AgentMaintenanceGate())
    return gate


async def _async_run_exclusive_operation[T](
    gate: AgentMaintenanceGate,
    operation: Callable[[], Awaitable[T]],
    *,
    after_release: Callable[[], Awaitable[None]] | None = None,
) -> T:
    """Finish admitted work and any required follow-up before caller cancellation."""
    # A queued request remains cancellable. Once admitted, distinguish the
    # operation's own failure from cancellation of the caller awaiting it.
    async with gate.exclusive():
        outcome, cancellation = await async_observe_owned_operation(operation())
        result = outcome.result()
    # Reload may itself need the maintenance gate. Only a successful operation
    # owns this step, and a second cancellation cannot abandon it either.
    if after_release is not None:
        await async_settle_owned_operation(after_release())
    if cancellation is not None:
        raise cancellation
    return result


@asynccontextmanager
async def conversation_request_lease(entity: Any) -> AsyncIterator[None]:
    """Hold one agent lease across preparation, processing and result capture."""
    # Retain support for focused tests of an unregistered/partial entity. Every
    # registered conversation entity supplies these three identity fields.
    entry = getattr(entity, "entry", None)
    subentry = getattr(entity, "subentry", None)
    hass = getattr(entity, "hass", None)
    entry_id = getattr(entry, "entry_id", None)
    subentry_id = getattr(subentry, "subentry_id", None)
    if (
        hass is None
        or not isinstance(entry_id, str)
        or not isinstance(subentry_id, str)
    ):
        yield
        return
    from .provider_credentials import require_provider_restore_complete

    require_provider_restore_complete(hass, entry_id)
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared():
        yield


def _management_operation_owns_its_gate(message: dict[str, Any]) -> bool:
    """Avoid nesting around paths that enter a guarded operation in another task."""
    section = message.get("section", "overview")
    action = message.get("action")
    return section == "backup" or (
        section == "quiet_hours"
        or (section == "scheduled_actions" and action in {"list", "cancel", "cleanup"})
        or (section == "request_rules" and action == "test")
        or (section == "diagnostics" and action == "test_agent")
    )


@asynccontextmanager
async def management_command_lease(
    hass: HomeAssistant,
    message: dict[str, Any],
) -> AsyncIterator[None]:
    """Hold the original Management lease across validation, dispatch and projection.

    Backup, provider diagnostics and live Request Rules tests own their gates
    inside the normal execution pipeline.
    """
    entry_id = message.get("entry_id")
    subentry_id = message.get("subentry_id")
    if (
        message.get("action") == "agents"
        or _management_operation_owns_its_gate(message)
        or not isinstance(entry_id, str)
        or not isinstance(subentry_id, str)
    ):
        yield
        return
    from .shortcut_policy import SHORTCUT_CONFIG_FIELDS

    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    action = message.get("action")
    config = message.get("config")
    section = message.get("section")
    saving_settings = (section == "configuration" and action in {"save", "update"}) or (
        section == "function_repair" and action == "configuration_save"
    )
    needs_exclusive = (
        (section == "configuration" and action == "import")
        or (section == "tools" and action == "upgrade_timing")
        or (
            saving_settings
            and isinstance(config, dict)
            and (
                CONF_READ_ONLY in config or bool(config.keys() & SHORTCUT_CONFIG_FIELDS)
            )
        )
    )
    async with gate.exclusive() if needs_exclusive else gate.shared():
        # Exclusive leases also serve recovery itself. A Management save is
        # ordinary work, even if it needs to keep readers out while it commits.
        if needs_exclusive:
            gate.require_available()
        yield
