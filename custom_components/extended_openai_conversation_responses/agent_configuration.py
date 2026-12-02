"""Explicit helpers for agent configuration reconciliation and provider state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import logging
from time import monotonic
from typing import Any, TypeGuard
from weakref import ReferenceType, ref

from homeassistant.const import CONF_API_KEY

from .const import (
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_BASE_URL,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_EMBEDDING_MODEL,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_TEMPORARY_MEMORY,
    DEFAULT_API_PROVIDER,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    DEFAULT_CONF_BASE_URL,
    DEFAULT_KNOWLEDGE_ENABLED,
    DEFAULT_MEMORY_EMBEDDING_MODEL,
    DEFAULT_MEMORY_RETRIEVAL_MODE,
    DEFAULT_TEMPORARY_MEMORY,
    MEMORY_RETRIEVAL_HYBRID,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_OFF,
)
from .helpers import effective_api_provider
from .memory import EmbeddingResult, PersistentMemory, memory_enabled
from .operation_settlement import async_wait_owned_cleanup
from .operational_errors import failure_diagnostic, log_handled_failure
from .persistence_hardening import StorageRepairRequired
from .speech import has_custom_speech_replacements
from .usage import usage_retention_policy

_LOGGER = logging.getLogger(__name__)
_RUNTIME_CONFIG_DATA = "_extended_openai_runtime_config_data"
_RUNTIME_CONFIG_CLIENT = "_extended_openai_runtime_config_client"
_RUNTIME_CONFIG_RETRY = "_extended_openai_runtime_config_retry"
_RUNTIME_CONFIG_LOCK = "_extended_openai_runtime_config_lock"
_OPTIONAL_LOAD_TIMEOUT = 2.0
_KNOWLEDGE_FAILURE_RETRY_SECONDS = 5.0


@dataclass(slots=True)
class AgentRegistration:
    """State owned by one Home Assistant registration of an entity."""

    ready: asyncio.Event | None = None
    failed: bool = False
    retired: bool = False
    optional_loads: dict[str, asyncio.Task[Any]] = field(default_factory=dict)
    knowledge_retry_after: float = 0.0

    def retire(self) -> None:
        self.retired = True


class AgentRegistrationRetired(asyncio.CancelledError):
    """The work still belongs to a registration Home Assistant removed."""


_ACTIVE_REGISTRATION: ContextVar[
    tuple[ReferenceType[Any], AgentRegistration | None] | None
] = ContextVar("eoai_agent_registration", default=None)


def current_agent_registration(entity: Any) -> AgentRegistration | None:
    registration = getattr(entity, "_agent_registration", None)
    return registration if isinstance(registration, AgentRegistration) else None


def owns_agent_registration(
    entity: Any, registration: AgentRegistration | None
) -> bool:
    current = current_agent_registration(entity)
    if registration is None:
        return current is None or (current.ready is None and not current.retired)
    return current is registration and not registration.retired


@contextmanager
def agent_registration_scope(
    entity: Any, registration: AgentRegistration | None
) -> Iterator[None]:
    # HA callbacks can carry a copy of the request context beyond this scope.
    # Keep registration identity without keeping a retired entity alive.
    token = _ACTIVE_REGISTRATION.set((ref(entity), registration))
    try:
        yield
    finally:
        _ACTIVE_REGISTRATION.reset(token)


def require_current_registration(entity: Any) -> AgentRegistration | None:
    active = _ACTIVE_REGISTRATION.get()
    registration = (
        active[1]
        if active is not None and active[0]() is entity
        else current_agent_registration(entity)
    )
    if not owns_agent_registration(entity, registration):
        raise AgentRegistrationRetired
    return registration


@dataclass(frozen=True)
class MemoryEmbeddingProvider:
    """Bind a model to its agent callback, with stable configuration equality."""

    create: Callable[..., Awaitable[EmbeddingResult]]
    model: str

    async def __call__(self, inputs: list[str]) -> EmbeddingResult:
        return await self.create(inputs, model=self.model)


def sync_memory_embedding_provider(entity: Any) -> bool:
    """Bind Hybrid Memory, keeping lexical retrieval available on failure."""
    memory = getattr(entity, "_memory", None)
    setter = getattr(memory, "set_embedding_provider", None)
    if not callable(setter):
        # Some callers/tests use a minimal search-only memory implementation. Provider
        # synchronization applies only to the real PersistentMemory capability.
        return True
    model = DEFAULT_MEMORY_EMBEDDING_MODEL
    try:
        options = entity.subentry.data
        model = str(options.get(CONF_MEMORY_EMBEDDING_MODEL, model)).strip() or model
        if (
            options.get(CONF_MEMORY_RETRIEVAL_MODE, DEFAULT_MEMORY_RETRIEVAL_MODE)
            != MEMORY_RETRIEVAL_HYBRID
        ):
            # A manager can outlive the entity that supplied its previous provider.
            setter(None, model)
            return True

        create = entity._async_create_embeddings
        if not callable(create):
            raise TypeError("Hybrid Memory embedding callback is unavailable")
        entry_data = getattr(entity.entry, "data", {})
        client = getattr(entity.entry, "runtime_data", None)
        base_url = getattr(client, "base_url", None)
        endpoint = (
            str(base_url)
            if isinstance(base_url, str)
            or isinstance(getattr(base_url, "host", None), str)
            else entry_data.get(CONF_BASE_URL, DEFAULT_CONF_BASE_URL)
        )
        query = getattr(client, "default_query", None)
        # Persist only an opaque identity, never credentials or endpoint text.
        space_id = hashlib.sha256(
            json.dumps(
                {
                    "provider": effective_api_provider(
                        entry_data.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER),
                        entry_data.get(CONF_BASE_URL),
                    ),
                    "endpoint": endpoint,
                    "query": query if isinstance(query, dict) else {},
                    "api_version": entry_data.get(CONF_API_VERSION),
                    "model": model,
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        setter(
            MemoryEmbeddingProvider(create, model),
            model,
            space_id=space_id,
            owner=entity,
            # A transient, nonsecret identity: wrapper recreation is irrelevant,
            # but replacing credentials or the runtime client permits retry.
            retry_identity=(
                space_id,
                id(client),
                hashlib.sha256(str(entry_data.get(CONF_API_KEY, "")).encode()).digest(),
            ),
        )
    except Exception as err:
        if not isinstance(memory, PersistentMemory) or (
            memory.mark_embedding_binding_unavailable(model, type(err).__name__)
        ):
            log_handled_failure(
                _LOGGER,
                "Hybrid Memory could not bind its embedding provider. "
                "Using lexical retrieval until the provider can be bound.",
                err,
            )
        return False
    return True


def _set_subsystem_status(
    entity: Any,
    subsystem: str,
    configured: bool,
    error: Exception | None = None,
    *,
    healthy: bool = False,
) -> None:
    if getattr(entity, "hass", None) is None:
        return
    setter = getattr(entity, "_set_subsystem_status", None)
    if callable(setter):
        setter(subsystem, configured, error, healthy=healthy)


def optional_manager_ready[T](manager: T | None) -> TypeGuard[T]:
    """Check that a runtime manager can serve its capability."""
    return manager is not None and getattr(manager, "initialized", True) is not False


def _manager_needs_recovery(entity: Any, attribute: str) -> bool:
    """Separate a retained manager reference from its initialization state."""
    manager = getattr(entity, attribute, None)
    return manager is not None and not optional_manager_ready(manager)


def _runtime_needs_recovery(entity: Any) -> bool:
    return any(
        _manager_needs_recovery(entity, attribute)
        for attribute in (
            "_guest_mode",
            "_memory",
            "_temporary_memory",
            "_knowledge",
            "_archive",
        )
    )


async def async_load_optional(
    entity: Any, key: str, load: Callable[[], Awaitable[Any]]
) -> Any:
    """Give a slow optional load its own task and reuse it across requests."""
    registration = require_current_registration(entity)
    if registration is None:
        # Direct callers can use the loader before a real HA registration.
        registration = current_agent_registration(entity)
        if registration is None:
            registration = entity._agent_registration = AgentRegistration()
    loads = registration.optional_loads
    existing: asyncio.Task[Any] | None = loads.get(key)
    task: asyncio.Task[Any]
    if existing is None:

        async def run() -> Any:
            if not owns_agent_registration(entity, registration):
                raise AgentRegistrationRetired
            return await load()

        task = asyncio.create_task(run())
        loads[key] = task

        def observe_failure(result: asyncio.Task[Any]) -> None:
            if not result.cancelled():
                result.exception()

        task.add_done_callback(observe_failure)
        try:
            await asyncio.wait({task}, timeout=_OPTIONAL_LOAD_TIMEOUT)
        except asyncio.CancelledError:
            if not task.done() and not task.cancelling():
                task.cancel()
            await async_wait_owned_cleanup(asyncio.gather(task, return_exceptions=True))
            if loads.get(key) is task:
                loads.pop(key)
            raise
    else:
        task = existing
    if not owns_agent_registration(entity, registration):
        raise AgentRegistrationRetired
    if not task.done():
        raise TimeoutError(f"Optional assistant subsystem {key} is still loading")
    if loads.get(key) is task:
        loads.pop(key)
    return task.result()


async def async_ensure_optional_manager(
    entity: Any,
    *,
    attribute: str,
    subsystem: str,
    loader: Any,
    failure_message: str,
    force_load: bool = False,
) -> bool:
    """Ensure one shared optional manager and publish its runtime status.

    Returns false only when initialization raised, allowing live reconciliation to
    retain its retry-on-next-request behavior. Cancellation is intentionally not
    swallowed.
    """
    diagnostics = getattr(entity, "_eoai_optional_failure_logs", None)
    if (
        force_load
        or getattr(entity, attribute, None) is None
        or _manager_needs_recovery(entity, attribute)
    ):
        try:
            manager = await async_load_optional(
                entity,
                attribute,
                lambda: loader(
                    entity.hass, entity.entry.entry_id, entity.subentry.subentry_id
                ),
            )
        except Exception as err:
            _set_subsystem_status(entity, subsystem, True, err)
            if diagnostics is None:
                diagnostics = entity._eoai_optional_failure_logs = {}
            diagnostic = failure_diagnostic(err)
            now = monotonic()
            previous = diagnostics.get(subsystem)
            if (
                previous is None
                or previous[0] != diagnostic
                or now >= previous[1] + 300
            ):
                diagnostics[subsystem] = (diagnostic, now)
                log_handled_failure(
                    _LOGGER,
                    f"{failure_message} entry={entity.entry.entry_id} assistant={entity.subentry.subentry_id}",
                    err,
                )
            return False
        setattr(entity, attribute, manager)
    if diagnostics is not None and diagnostics.pop(subsystem, None) is not None:
        _LOGGER.info(
            "%s recovered; entry=%s assistant=%s",
            subsystem,
            entity.entry.entry_id,
            entity.subentry.subentry_id,
        )
    _set_subsystem_status(entity, subsystem, True, healthy=True)
    return True


async def async_ensure_knowledge_manager(
    entity: Any, loader: Any, *, force_load: bool = False
) -> bool:
    """Throttle completed load failures while giving new invalidations an immediate retry."""
    registration = require_current_registration(entity)
    has_owned_load = (
        registration is not None and "_knowledge" in registration.optional_loads
    )
    if (
        registration is not None
        and registration.knowledge_retry_after > monotonic()
        and not has_owned_load
        and not force_load
        and not optional_manager_ready(getattr(entity, "_knowledge", None))
    ):
        from .knowledge import get_loaded_knowledge

        # Management and recovery can open the same library during cooldown.
        library = get_loaded_knowledge(
            entity.hass, entity.entry.entry_id, entity.subentry.subentry_id
        )
        if not optional_manager_ready(library):
            return False
        entity._knowledge = library

    ready = await async_ensure_optional_manager(
        entity,
        attribute="_knowledge",
        subsystem="knowledge",
        loader=loader,
        failure_message="Unable to initialize Knowledge Library",
        # A retained manager may already look ready after the owned background
        # load finished. Collect that result before a future invalidation.
        force_load=force_load or has_owned_load,
    )
    registration = require_current_registration(entity)
    if registration is not None:
        if ready:
            registration.knowledge_retry_after = 0.0
        elif "_knowledge" not in registration.optional_loads:
            registration.knowledge_retry_after = (
                monotonic() + _KNOWLEDGE_FAILURE_RETRY_SECONDS
            )
    return ready


def _archive_runtime_required(options: Any) -> bool:
    return bool(
        options.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        or options.get(
            CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
            DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
        )
    )


def _gate_disabled_subsystems(entity: Any, options: Any) -> None:
    """Stop exposing disabled capabilities before any lazy initialization awaits."""
    if not memory_enabled(options):
        memory = getattr(entity, "_memory", None)
        setter = getattr(memory, "set_embedding_provider", None)
        if callable(setter):
            model = str(
                options.get(CONF_MEMORY_EMBEDDING_MODEL, DEFAULT_MEMORY_EMBEDDING_MODEL)
            )
            setter(None, model)
        entity._memory = None
        _set_subsystem_status(entity, "persistent_memory", False)

    temporary_enabled = (
        options.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
        != TEMPORARY_MEMORY_OFF
    )
    if not temporary_enabled:
        entity._temporary_memory = None
        _set_subsystem_status(entity, "temporary_memory", False)

    if not _archive_runtime_required(options):
        entity._archive = None
        _set_subsystem_status(entity, "archive", False)


def _refresh_non_manager_state(entity: Any, options: Any) -> None:
    """Refresh cheap live values kept on long-lived runtime objects."""
    entity._attr_supports_streaming = not has_custom_speech_replacements(options)
    usage = getattr(entity, "_usage", None)
    if usage is not None:
        retention = usage_retention_policy(options)
        usage.request_retention_days = retention["request_retention_days"]
        usage.run_retention_days = retention["run_retention_days"]


async def async_reconcile_runtime_configuration(
    entity: Any, *, force: bool = False
) -> None:
    """Make one long-lived agent match its current subentry configuration.

    Home Assistant replaces ``subentry.data`` when saved, so unchanged requests take
    the identity fast path. Invalidated managers retry on the next request without
    an entity reload. Required Guest state retains its own fail-closed boundary.
    """
    registration = require_current_registration(entity)
    options = entity.subentry.data
    entry = getattr(entity, "entry", None)
    if (
        not force
        and getattr(entity, _RUNTIME_CONFIG_DATA, None) is options
        and getattr(entity, _RUNTIME_CONFIG_CLIENT, None)
        is getattr(entry, "runtime_data", None)
        and not getattr(entity, _RUNTIME_CONFIG_RETRY, False)
        and not _runtime_needs_recovery(entity)
    ):
        return

    # A few direct unit/service seams deliberately exercise the core request logic
    # on a partially constructed entity. Runtime manager reconciliation only makes
    # sense once Home Assistant has supplied the real entry identity.
    if (
        getattr(entity, "hass", None) is None
        or entry is None
        or getattr(entity.subentry, "subentry_id", None) is None
    ):
        return

    lock = getattr(entity, _RUNTIME_CONFIG_LOCK, None)
    if lock is None:
        lock = asyncio.Lock()
        setattr(entity, _RUNTIME_CONFIG_LOCK, lock)

    async with lock:
        if not owns_agent_registration(entity, registration):
            raise AgentRegistrationRetired
        options = entity.subentry.data
        _gate_disabled_subsystems(entity, options)
        _refresh_non_manager_state(entity, options)
        if (
            not force
            and getattr(entity, _RUNTIME_CONFIG_DATA, None) is options
            and getattr(entity, _RUNTIME_CONFIG_CLIENT, None)
            is getattr(entry, "runtime_data", None)
            and not getattr(entity, _RUNTIME_CONFIG_RETRY, False)
            and not _runtime_needs_recovery(entity)
        ):
            return

        if _manager_needs_recovery(entity, "_guest_mode"):
            from .guest_mode import async_get_guest_mode

            try:
                manager = await async_get_guest_mode(
                    entity.hass, entity.entry.entry_id, entity.subentry.subentry_id
                )
            except Exception as err:
                # Keep the unavailable manager: the normal Guest policy boundary
                # reports failure before processing, just as before recovery.
                _LOGGER.warning(
                    "Guest Mode recovery remains unavailable (%s)", type(err).__name__
                )
                return
            if not owns_agent_registration(entity, registration):
                raise AgentRegistrationRetired
            entity._guest_mode = manager

        from .conversation_archive import async_get_archive
        from .knowledge import async_get_knowledge
        from .memory import async_get_memory
        from .temporary_memory import async_get_temporary_memory

        retry = False
        entry_id = entity.entry.entry_id
        subentry_id = entity.subentry.subentry_id

        persistent_enabled = memory_enabled(options)
        if persistent_enabled:
            initialized = await async_ensure_optional_manager(
                entity,
                attribute="_memory",
                subsystem="persistent_memory",
                loader=async_get_memory,
                failure_message=(
                    "Unable to initialize persistent memory after live "
                    "configuration change"
                ),
            )
            retry = retry or not initialized

        temporary_enabled = (
            options.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
            != TEMPORARY_MEMORY_OFF
        )
        if temporary_enabled:
            initialized = await async_ensure_optional_manager(
                entity,
                attribute="_temporary_memory",
                subsystem="temporary_memory",
                loader=async_get_temporary_memory,
                failure_message=(
                    "Unable to initialize temporary memory after live "
                    "configuration change"
                ),
            )
            retry = retry or not initialized

        archive_enabled = bool(
            options.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        )
        archive_required = _archive_runtime_required(options)
        if archive_required and (
            getattr(entity, "_archive", None) is None
            or _manager_needs_recovery(entity, "_archive")
        ):
            initializer = getattr(entity, "_async_initialize_archive", None)
            if callable(initializer):
                await initializer(archive_enabled)
                if not owns_agent_registration(entity, registration):
                    raise AgentRegistrationRetired
            else:
                try:
                    entity._archive = await async_load_optional(
                        entity,
                        "_archive",
                        lambda: async_get_archive(entity.hass, entry_id, subentry_id),
                    )
                except Exception as err:
                    _set_subsystem_status(entity, "archive", archive_enabled, err)
                    _LOGGER.exception(
                        "Unable to initialize conversation archive after live "
                        "configuration change"
                    )
            if getattr(entity, "_archive", None) is None or _manager_needs_recovery(
                entity, "_archive"
            ):
                retry = True
        if (
            archive_required
            and getattr(entity, "_archive", None) is not None
            and not _manager_needs_recovery(entity, "_archive")
        ):
            statuses = getattr(entity.hass, "data", {}).get(SUBSYSTEM_STATUS_KEY, {})
            archive_status = statuses.get((entry_id, subentry_id), {}).get(
                "archive", {}
            )
            # A live settings change does not prove that Archive writes recovered.
            if getattr(entity._archive, "needs_storage_repair", False) is True:
                _set_subsystem_status(
                    entity,
                    "archive",
                    archive_required,
                    StorageRepairRequired("Conversation Archive"),
                )
            elif archive_status.get("status") != "failed" or (
                archive_status.get("error_type") == "StorageRepairRequired"
                and getattr(entity._archive, "read_available", False) is True
            ):
                _set_subsystem_status(entity, "archive", archive_required, healthy=True)

        knowledge_enabled = bool(
            options.get(CONF_KNOWLEDGE_ENABLED, DEFAULT_KNOWLEDGE_ENABLED)
        )
        if knowledge_enabled:
            initialized = await async_ensure_knowledge_manager(
                entity, async_get_knowledge
            )
            retry = retry or not initialized
        else:
            _set_subsystem_status(entity, "knowledge", False)

        if sync_memory_embedding_provider(entity) is False:
            retry = True
        setattr(entity, _RUNTIME_CONFIG_DATA, options)
        setattr(entity, _RUNTIME_CONFIG_CLIENT, getattr(entry, "runtime_data", None))
        setattr(entity, _RUNTIME_CONFIG_RETRY, retry)
