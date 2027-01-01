"""Token-only provider request and conversation-run usage accounting."""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager
from contextvars import Context, ContextVar
from copy import deepcopy
from dataclasses import asdict, dataclass, field, fields
from datetime import date as calendar_date, datetime, timedelta
from functools import partial, wraps
from hashlib import sha256
from itertools import chain, islice
import json
import logging
from math import isfinite
import time
from typing import Any, Protocol, TypeGuard
from uuid import uuid4

from pydantic import BaseModel

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import get_internal_store_manager
from homeassistant.util import dt as dt_util

from .agent_maintenance import (
    _async_run_exclusive_operation,
    get_agent_maintenance_gate,
)
from .const import (
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
    DEFAULT_USAGE_RUN_RETENTION_DAYS,
    DOMAIN,
)
from .debug import record_current_run_failure
from .mutation_outcomes import MutationFailure, mark_mutation_failure
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure, log_recovery
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .restore_disk import require_supported_store_version
from .storage_namespaces import USAGE_PREFIX as STORAGE_KEY_PREFIX
from .strict_json import has_surrogate
from .strict_store import (
    STORE_ENVELOPE_ERRORS,
    PropagatingWriteStore,
    RecoveryGuardedStore,
    _async_settle_store_io,
    async_storage_lock,
)

STORAGE_VERSION = 2

_USAGE_MANAGERS = f"{DOMAIN}.usage_managers"
_VOLATILE_USAGE_MANAGERS = f"{DOMAIN}.volatile_usage_managers"
_USAGE_GETTER_LOCKS = f"{DOMAIN}.usage_getter_locks"
_USAGE_SAVE_DELAY_SECONDS = 5.0
_USAGE_CHECKPOINT_RETRY_SECONDS = 15.0
_USAGE_CHECKPOINT_MAX_RETRIES = 3
_USAGE_PRUNE_RETRY_SECONDS = 300.0
_USAGE_PRUNE_MAX_ATTEMPTS_PER_DAY = 2
_USAGE_RETENTION_WORKER_THRESHOLD = 1024
_RUN_ACCOUNTING_DATES = "run_accounting_dates"
_DAILY_RUN_ATTRIBUTION = "run_attribution"
_TOTALS_REVISION = "totals_revision"
_MIRROR_VERIFICATION = "mirror_verification"
_MIRROR_DETAIL_PREFIX = "__eoai_usage_mirror_revision_v1:"
_RUN_ATTRIBUTION_COUNTERS = frozenset(
    {"run_total_tokens", "run_request_count", "unattributed_run_count"}
)
MAX_RECENT_LIMIT = 200
MAX_PROVIDER_USAGE_DETAIL_FIELDS = 128
MAX_LIFETIME_PROVIDER_USAGE_DETAIL_FIELDS = 512
_MAX_PROVIDER_USAGE_DETAIL_KEY_CHARACTERS = 256
OMITTED_PROVIDER_USAGE_DETAILS = "__eoai_usage_omitted_details_v1"
STANDARD_PROVIDER_USAGE_DETAILS = {
    "input": ("cached_tokens", "audio_tokens"),
    "output": (
        "reasoning_tokens",
        "audio_tokens",
        "accepted_prediction_tokens",
        "rejected_prediction_tokens",
    ),
}
_STANDARD_PROVIDER_USAGE_KEYS = frozenset(
    f"{prefix}_{name}"
    for prefix, names in STANDARD_PROVIDER_USAGE_DETAILS.items()
    for name in names
)
# Home Assistant's JSON encoder supports unsigned 64-bit counters.
_MAX_USAGE_COUNT = (1 << 64) - 1
_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "reasoning_tokens",
)
_LOGGER = logging.getLogger(__name__)
_EXPLICIT_USAGE_SAVE: ContextVar[bool] = ContextVar(
    "explicit_usage_save", default=False
)
_CHECK_RETENTION_AT_SAVE: ContextVar[Callable[[], None] | None] = ContextVar(
    "check_usage_retention_at_save", default=None
)


class _StaleUsageRetention(Exception):
    """The committed policy changed before submission to the Store."""


def _settle_accounting[**P](
    operation: Callable[P, Coroutine[Any, Any, None]],
) -> Callable[P, Coroutine[Any, Any, None]]:
    """Finish accounting with its inherited run before propagating cancellation."""

    @wraps(operation)
    async def settled(*args: P.args, **kwargs: P.kwargs) -> None:
        await _async_settle_store_io(operation(*args, **kwargs))

    return settled


class _UsageStore(PropagatingWriteStore):
    """Surface explicit save failures while keeping delayed telemetry best effort."""

    _null_payload_label = "Usage"
    _checkpoint_deadline: float | None = None
    _checkpoint_writing = False
    checkpoint_failed = False
    checkpoint_report: Callable[[bool], None] | None = None

    @property
    def checkpoint_pending(self) -> bool:
        return self._checkpoint_deadline is not None or self._checkpoint_writing

    @property
    def checkpoint_writable(self) -> bool:
        return not (
            self._load_empty
            or self.rejected_payload
            or self._newer_version
            or (self._recovery_gate is not None and self._recovery_gate.deleted)
        )

    @callback
    def async_delay_save(
        self, data_func: Callable[[], dict[str, Any]], delay: float = 0
    ) -> None:
        """Replace pending data while holding its original checkpoint deadline."""
        if not self.checkpoint_writable:
            # Canonical daily aggregates can continue after a mirror rejection.
            return
        now = self.hass.loop.time()
        if self._checkpoint_deadline is None:
            self._checkpoint_deadline = now + delay
        super().async_delay_save(data_func, max(0, self._checkpoint_deadline - now))

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        # Store has consumed the pending data. A load may evaluate the data
        # callback too, so evaluating a snapshot cannot retire this deadline.
        self._checkpoint_deadline = None
        self._checkpoint_writing = True
        succeeded = None
        try:
            await super()._async_write_data(data)
        except OSError:
            if not _EXPLICIT_USAGE_SAVE.get():
                self.checkpoint_failed = True
            succeeded = False
            raise
        else:
            self.checkpoint_failed = False
            succeeded = True
        finally:
            self._checkpoint_writing = False
            if (
                succeeded is not None
                and self.checkpoint_report is not None
                and not _EXPLICIT_USAGE_SAVE.get()
            ):
                self.checkpoint_report(succeeded)

    async def async_save(self, data: dict[str, Any]) -> None:
        token = _EXPLICIT_USAGE_SAVE.set(True)
        try:
            await super().async_save(data)
            # HA normally defers saves during shutdown. An explicit mutation
            # must finish its write before acknowledging durable completion.
            if self.hass.state is CoreState.stopping:
                await self._async_handle_write_data()
        finally:
            _EXPLICIT_USAGE_SAVE.reset(token)

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        if check := _CHECK_RETENTION_AT_SAVE.get():
            check()
        await super()._async_save_owned(data)

    async def _async_handle_write_data(self, *args: dict[str, Any] | None) -> None:
        try:
            await super()._async_handle_write_data(*args)
        except OSError:
            if _EXPLICIT_USAGE_SAVE.get():
                raise
            _LOGGER.exception(
                "Unable to persist delayed usage telemetry; in-memory accounting remains current"
            )

    async def async_read_persisted_details(self) -> dict[str, Any] | None:
        """Discard pending checkpoints and read the settled disk generation."""
        async with self._write_lock:
            self._async_cleanup_delay_listener()
            self._async_cleanup_final_write_listener()
            self._checkpoint_deadline = None
            self._data = None
            if self._load_empty:
                raise StorageRepairRequired("Usage")
            get_internal_store_manager(self.hass).async_invalidate(self.key)
        return await self.async_load()


class UsageStorage(Protocol):
    async def async_load(self) -> dict[str, Any] | None: ...
    async def async_save(self, data: dict[str, Any]) -> None: ...


class _VolatileUsageStorage:
    """No-op storage used when persistent Usage telemetry cannot initialize."""

    async def async_load(self) -> dict[str, Any] | None:
        return None

    async def async_save(self, data: dict[str, Any]) -> None:
        del data


@dataclass(slots=True)
class RequestUsage:
    """Provider-reported tokens for one API request."""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    details: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in _TOKEN_FIELDS:
            setattr(self, name, _integer(getattr(self, name)))
        self.details = {
            name: count for name, count in self.details.items() if is_usage_count(count)
        }


@dataclass(slots=True)
class UsageTotals:
    """Indefinite lifetime counters (legacy names retained for compatibility)."""

    conversation_count: int = 0
    api_request_count: int = 0
    successful_request_count: int = 0
    failed_request_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    details: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class UsageRequest:
    """Bounded, content-free detail for one provider request."""

    request_id: str
    run_id: str | None
    timestamp: str
    agent_subentry_id: str
    provider: str
    model: str
    api_mode: str
    successful: bool
    duration_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    request_stage: str = "other"
    tool_calls_requested: int = 0
    web_search_used: bool = False
    error_type: str | None = None
    details: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class UsageRun:
    """One complete Home Assistant user turn, potentially with many requests."""

    run_id: str
    started_at: str
    completed_at: str | None
    duration_ms: int
    agent_subentry_id: str
    home_assistant_conversation_id: str | None
    source_device_id: str | None
    request_count: int = 0
    successful_request_count: int = 0
    failed_request_count: int = 0
    tool_call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    successful: bool = True
    models: list[str] = field(default_factory=list)
    providers: list[str] = field(default_factory=list)
    api_modes: list[str] = field(default_factory=list)
    web_search_used: bool = False
    error_type: str | None = None
    accounting_date: str | None = None


@dataclass(frozen=True, slots=True)
class _LocalRunCount:
    query: tuple[int, int | None, str, str]
    measured_at: datetime
    earliest_retained: datetime | None
    count: int | None


_REQUEST_SCALARS = tuple(
    item.name for item in fields(UsageRequest) if item.name != "details"
)
_RUN_SCALARS = tuple(
    item.name
    for item in fields(UsageRun)
    if item.name not in {"models", "providers", "api_modes"}
)


def is_usage_count(value: object) -> TypeGuard[int]:
    """Accept integers that can round-trip through HA's JSON encoder."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= _MAX_USAGE_COUNT
    )


def is_usage_detail_key(value: object) -> TypeGuard[str]:
    """Accept provider detail names that can be persisted as JSON keys."""
    return isinstance(value, str) and not has_surrogate(value)


def add_usage_counts(current: int, increment: int) -> int:
    """Keep accumulated Usage counters serializable without resetting prior counts."""
    return min(_MAX_USAGE_COUNT, current + increment)


def _integer(value: Any) -> int:
    return value if is_usage_count(value) else 0


def _value(source: Any, key: str) -> Any:
    return source.get(key) if isinstance(source, dict) else getattr(source, key, None)


def _totals_from_storage(stored: dict[str, Any] | None) -> UsageTotals:
    """Salvage compatible persisted totals, neutralizing malformed counters."""
    if not isinstance(stored, dict):
        return UsageTotals()
    values_source = stored.get("totals", stored)
    if not isinstance(values_source, dict):
        return UsageTotals()
    allowed = {item.name for item in fields(UsageTotals)}
    values: dict[str, Any] = {
        key: _integer(values_source[key])
        for key in allowed - {"details"}
        if key in values_source
    }
    if isinstance(values_source.get("details"), dict):
        values["details"] = {
            str(key): amount
            for key, value in values_source["details"].items()
            if not str(key).startswith(_MIRROR_DETAIL_PREFIX)
            and (amount := _integer(value))
        }
    return UsageTotals(**values)


def _stored_totals_need_repair(stored: Any) -> bool:
    """Omitted legacy counters are defaults; malformed supplied data is evidence."""
    if stored is None:
        return False
    if not isinstance(stored, dict):
        return True
    if "totals" in stored and stored.keys() != {"totals"}:
        return True
    source = stored.get("totals", stored)
    if not isinstance(source, dict):
        return True
    try:
        keys = {item.name for item in fields(UsageTotals)}
        supplied = keys & source.keys()
        if not supplied or source.keys() - keys - {_TOTALS_REVISION}:
            return True
        if _TOTALS_REVISION in source and not isinstance(source[_TOTALS_REVISION], str):
            return True
        _validate_counter_mapping(source, supplied - {"details"})
        _validate_outcome_counts(source, "api_request_count", "request")
        if "details" in source:
            _validate_breakdown(source["details"], "usage details")
    except ValueError:
        return True
    return False


def _reconcile_legacy_usage_totals(
    totals: UsageTotals, revision: str, mirror: Any
) -> UsageTotals:
    """Accept standalone legacy accounting only from this exact snapshot."""
    stored = asdict(totals)
    if not isinstance(mirror, dict) or mirror.keys() != stored.keys():
        return totals
    if _stored_totals_need_repair(mirror):
        return totals
    # Modern writers also persist a top-level revision. The old writer preserves
    # the nested marker while rewriting only the flat UsageTotals fields.
    if not _has_mirror_revision(mirror, revision):
        return totals
    if mirror["conversation_count"] != totals.conversation_count:
        return totals
    changes = {key: mirror[key] - stored[key] for key in stored.keys() - {"details"}}
    if (
        any(amount < 0 for amount in changes.values())
        or changes["api_request_count"] <= 0
        or changes["api_request_count"]
        != changes["successful_request_count"] + changes["failed_request_count"]
        or any(
            mirror["details"].get(key, 0) < value
            for key, value in totals.details.items()
        )
    ):
        return totals
    return _totals_from_storage(mirror)


def _has_mirror_revision(mirror: dict[str, Any], revision: str) -> bool:
    return {
        key: value
        for key, value in mirror["details"].items()
        if key.startswith(_MIRROR_DETAIL_PREFIX)
    } == {f"{_MIRROR_DETAIL_PREFIX}{revision}": 1}


def _valid_mirror_verification(data: Any) -> bool:
    return (
        isinstance(data, dict)
        and data.keys() == {"revision", "totals"}
        and (data["revision"] is None or isinstance(data["revision"], str))
        and isinstance(data["totals"], dict)
        and data["totals"].keys() == {item.name for item in fields(UsageTotals)}
        and not _stored_totals_need_repair(data["totals"])
    )


def _verified_mirror_totals(
    baseline: UsageTotals, revision: str | None, mirror: Any
) -> UsageTotals | None:
    """Prove that a previously unreadable mirror can safely be replaced."""
    if mirror is None:
        return baseline
    if revision is None or _stored_totals_need_repair(mirror):
        return None
    if mirror.keys() - {_TOTALS_REVISION} != asdict(baseline).keys() or (
        not _has_mirror_revision(mirror, revision)
        or mirror.get(_TOTALS_REVISION, revision) != revision
    ):
        return None
    if _totals_from_storage(mirror) == baseline:
        return baseline
    recovered = _reconcile_legacy_usage_totals(baseline, revision, mirror)
    return recovered if recovered is not baseline else None


def provider_usage_detail_counts(
    details: Any,
    *,
    supplied_only: bool = False,
    standard: tuple[str, ...] = (),
    on_limit: Callable[[], None] | None = None,
) -> Iterator[tuple[str, int]]:
    """Read a bounded set of optional counts without dumping SDK structures."""
    supplied = getattr(details, "model_fields_set", None) if supplied_only else None
    entries: Iterator[tuple[Any, Any]]
    read: Callable[[str, Any], Any]
    if isinstance(details, BaseModel):
        declared, extras = vars(details), details.model_extra or {}
        entries = chain(declared.items(), extras.items())
        source_size = len(declared) + len(extras)
        read = partial(getattr, details)
    else:
        if hasattr(details, "model_dump"):
            try:
                details = details.model_dump(exclude_none=True)
            except Exception:
                return
        elif not isinstance(details, Mapping) and hasattr(details, "__dict__"):
            details = vars(details)
        if not isinstance(details, Mapping):
            return
        entries = iter(details.items())
        source_size = len(details)
        read = details.get
    if source_size > MAX_PROVIDER_USAGE_DETAIL_FIELDS and on_limit is not None:
        on_limit()
    for name in standard:
        if (not isinstance(supplied, set) or name in supplied) and is_usage_count(
            value := read(name, None)
        ):
            yield name, value
    for name, value in islice(entries, MAX_PROVIDER_USAGE_DETAIL_FIELDS):
        if (
            isinstance(name, str)
            and len(name) <= _MAX_PROVIDER_USAGE_DETAIL_KEY_CHARACTERS
            and name not in standard
            and (not isinstance(supplied, set) or name in supplied)
            and is_usage_detail_key(name)
            and is_usage_count(value)
        ):
            yield name, value


def set_optional_usage_detail(details: dict[str, int], name: str, amount: int) -> None:
    """Keep normal measurements even if custom fields have exhausted their budget."""
    if not amount:
        details.pop(name, None)
    elif (
        name in details
        or name in _STANDARD_PROVIDER_USAGE_KEYS
        or len(details)
        < 2 * MAX_PROVIDER_USAGE_DETAIL_FIELDS - len(_STANDARD_PROVIDER_USAGE_KEYS) - 1
    ):
        details[name] = amount
    else:
        details[OMITTED_PROVIDER_USAGE_DETAILS] = 1


def extract_usage(usage: Any) -> RequestUsage:
    """Normalize Chat Completions or Responses token metadata."""
    if usage is None:
        return RequestUsage()
    input_tokens = _integer(_value(usage, "input_tokens")) or _integer(
        _value(usage, "prompt_tokens")
    )
    output_tokens = _integer(_value(usage, "output_tokens")) or _integer(
        _value(usage, "completion_tokens")
    )
    total_tokens = (
        _integer(_value(usage, "total_tokens")) or input_tokens + output_tokens
    )
    input_details = _value(usage, "input_tokens_details") or _value(
        usage, "prompt_tokens_details"
    )
    output_details = _value(usage, "output_tokens_details") or _value(
        usage, "completion_tokens_details"
    )
    cached_input_tokens = _integer(_value(input_details, "cached_tokens"))
    reasoning_tokens = _integer(_value(output_details, "reasoning_tokens"))
    details: dict[str, int] = {}
    for prefix, detail_source in (("input", input_details), ("output", output_details)):
        for key, amount in provider_usage_detail_counts(
            detail_source,
            standard=STANDARD_PROVIDER_USAGE_DETAILS[prefix],
            on_limit=lambda: details.update({OMITTED_PROVIDER_USAGE_DETAILS: 1}),
        ):
            set_optional_usage_detail(details, f"{prefix}_{key}", amount)
    return RequestUsage(
        input_tokens,
        output_tokens,
        total_tokens,
        cached_input_tokens,
        reasoning_tokens,
        details,
    )


class UsageManager:
    """Persist compact totals/days separately from bounded request/run details."""

    def __init__(
        self,
        storage: UsageStorage,
        daily_storage: UsageStorage | None = None,
        detail_storage: UsageStorage | None = None,
        *,
        agent_subentry_id: str = "",
        request_retention_days: int | None = DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
        run_retention_days: int | None = DEFAULT_USAGE_RUN_RETENTION_DAYS,
        read_retention: Callable[[], tuple[int | None, int | None]] | None = None,
    ) -> None:
        self._storage = storage
        self._daily_storage = daily_storage
        self._detail_storage = detail_storage
        self._agent_subentry_id = agent_subentry_id
        self.request_retention_days = request_retention_days
        self.run_retention_days = run_retention_days
        self._read_retention = read_retention
        self.totals = UsageTotals()
        self._accounting_generation: str | None = None
        self.daily: dict[str, dict[str, Any]] = {}
        self.requests: list[UsageRequest] = []
        self._runs: list[UsageRun] = []
        self._local_run_count: _LocalRunCount | None = None
        self._listeners: set[Callable[[], None]] = set()
        self._lock = asyncio.Lock()
        self._initialize_lock = asyncio.Lock()
        self._initialized = False
        self._totals_need_repair = False
        self._daily_needs_repair = False
        self._details_need_repair = False
        self._detail_records_repairable = False
        self._detail_retention_dirty = False
        self._current_run: ContextVar[UsageRun | None] = ContextVar(
            f"usage_run_{id(self)}", default=None
        )
        self._run_started: dict[str, float] = {}
        self._active_runs: dict[str, asyncio.Task[Any]] = {}
        self._primary_request_models: dict[str, str] = {}
        self._stopping = False
        self._shutdown_lock = asyncio.Lock()
        self._shutdown_registered = False
        self._cancel_stop: Callable[[], None] | None = None
        self._cancel_retention: Callable[[], None] | None = None
        self._last_prune_date: str | None = None
        self._next_prune_retry = 0.0
        self._prune_attempt_date: str | None = None
        self._prune_attempt_count = 0
        self._prune_task: asyncio.Task[Any] | None = None
        self._prune_retry_handle: asyncio.TimerHandle | None = None
        self._checkpoint_retry_handle: asyncio.TimerHandle | None = None
        self._checkpoint_retry_task: asyncio.Task[None] | None = None
        self._checkpoint_recovering: str | None = None
        self._checkpoint_failures: dict[str, int] = {}
        self._mirror_candidate: dict[str, Any] | None = None
        self._mirror_needs_repair = False
        self._mirror_verification: dict[str, Any] | None = None
        self._scheduled_daily_snapshot: dict[str, Any] | None = None
        self._changed_daily_dates: set[str] = set()
        self._checkpoint_stores: dict[str, UsageStorage] = {}
        if daily_storage is None:
            self._checkpoint_stores["aggregate"] = storage
        else:
            self._checkpoint_stores.update(aggregate=daily_storage, mirror=storage)
        if detail_storage is not None:
            self._checkpoint_stores["detail"] = detail_storage
        for role, store in self._checkpoint_stores.items():
            if isinstance(store, _UsageStore):
                store.checkpoint_report = partial(self._report_routine_checkpoint, role)

    async def async_initialize(self) -> None:
        """Load persisted state transactionally and make retries idempotent."""
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return

            daily_needs_repair = False
            totals_data: dict[str, Any] | None
            daily_data: dict[str, Any] | None = None
            if self._daily_storage is not None:
                loaded_daily = await self._daily_storage.async_load()
                if isinstance(loaded_daily, dict):
                    daily_data = loaded_daily
                elif loaded_daily is not None:
                    daily_needs_repair = True

            canonical_totals = daily_data is not None and "totals" in daily_data
            if daily_data is not None and canonical_totals:
                totals_data = {"totals": daily_data["totals"]}
                staged_totals = _totals_from_storage(totals_data)
            else:
                totals_data = await self._storage.async_load()
                staged_totals = _totals_from_storage(totals_data)
            totals_need_repair = _stored_totals_need_repair(totals_data)
            mirror_needs_repair = False
            mirror_verification = None
            revision = (
                daily_data.get(_TOTALS_REVISION) if daily_data is not None else None
            )
            # Unmarked snapshots predate provenance. The flat mirror alone
            # cannot distinguish a legacy write from an incomplete modern write.
            if daily_data is not None and _MIRROR_VERIFICATION in daily_data:
                # Intervening canonical checkpoints can contain more usage than
                # the original baseline. Keep the two separate across restart.
                mirror_verification = daily_data[_MIRROR_VERIFICATION]
            elif canonical_totals and not totals_need_repair:
                try:
                    mirror = await self._storage.async_load()
                except (
                    *STORE_ENVELOPE_ERRORS,
                    HomeAssistantError,
                    NotImplementedError,
                    OSError,
                    StorageRepairRequired,
                    UnsupportedStorageVersionError,
                ) as error:
                    mirror_verification = {
                        "revision": revision if isinstance(revision, str) else None,
                        "totals": asdict(staged_totals),
                    }
                    log_handled_failure(
                        _LOGGER,
                        "Unable to check legacy Usage totals mirror",
                        error,
                        level=logging.DEBUG,
                    )
                else:
                    mirror_needs_repair = _stored_totals_need_repair(mirror)
                    if isinstance(revision, str) and not mirror_needs_repair:
                        staged_totals = _reconcile_legacy_usage_totals(
                            staged_totals, revision, mirror
                        )

            load_failed = False
            loaded_details = None
            if self._detail_storage is not None:
                try:
                    loaded_details = await self._detail_storage.async_load()
                except (
                    *STORE_ENVELOPE_ERRORS,
                    NotImplementedError,
                    OSError,
                    StorageRepairRequired,
                    UnsupportedStorageVersionError,
                ):
                    load_failed = True
                except HomeAssistantError as error:
                    # HA's JSON loader wraps file I/O failures. Maintenance
                    # and other Home Assistant errors still abort the load.
                    if not isinstance(error.__cause__, OSError):
                        raise
                    load_failed = True
            policy = self._initialization_retention()
            while True:
                (
                    staged_daily,
                    invalid_days,
                    staged_requests,
                    staged_runs,
                    details_need_repair,
                    detail_records_repairable,
                    detail_retention_dirty,
                ) = await asyncio.to_thread(
                    _prepare_usage_history, daily_data, loaded_details, *policy
                )
                current_policy = self._initialization_retention()
                if current_policy == policy:
                    break
                # Reapply the latest policy to the original, unfiltered payload.
                policy = current_policy
            daily_needs_repair |= invalid_days
            details_need_repair |= load_failed

            self.totals = staged_totals
            self.daily = staged_daily
            self.requests = staged_requests
            self.runs = staged_runs
            self.request_retention_days, self.run_retention_days = policy
            # The next normal detail write also normalizes older inline dates.
            self._detail_retention_dirty = detail_retention_dirty
            self._totals_need_repair = totals_need_repair
            self._daily_needs_repair = daily_needs_repair
            self._mirror_needs_repair = mirror_needs_repair
            self._mirror_verification = mirror_verification
            self._details_need_repair = details_need_repair
            self._detail_records_repairable = detail_records_repairable
            if self._aggregates_need_repair:
                _LOGGER.warning(
                    "Usage storage needs repair; original stores preserved and persistence disabled"
                )
            elif details_need_repair:
                _LOGGER.warning(
                    "Usage detail storage needs repair; aggregate persistence continues"
                )
            self._initialized = True
            if self._mirror_verification is not None:
                self._mark_checkpoint_failed("mirror")

    def _initialization_retention(self) -> tuple[int | None, int | None]:
        if self._read_retention is not None:
            return self._read_retention()
        return self.request_retention_days, self.run_retention_days

    async def async_record_conversation(self) -> None:
        """Compatibility API; new conversation code uses ``async_run``."""
        async with async_storage_lock(self._storage, self._lock):
            self._require_aggregates_writable()
            self.totals.conversation_count = add_usage_counts(
                self.totals.conversation_count, 1
            )
            self._accounting_generation = None
            try:
                await self._async_save_aggregates()
            except Exception:
                self._mark_checkpoint_failed("aggregate")
                raise
            finally:
                # Preserve this API's save errors and in-memory accounting;
                # observers must see the changed counter even if saving fails.
                self._notify()

    @asynccontextmanager
    async def async_run(
        self,
        *,
        home_assistant_conversation_id: str | None = None,
        source_device_id: str | None = None,
    ) -> AsyncIterator[UsageRun]:
        """Guarantee exactly one finalized run on success, error, or cancellation."""
        started = dt_util.utcnow().isoformat()
        run = UsageRun(
            run_id=uuid4().hex,
            started_at=started,
            completed_at=None,
            duration_ms=0,
            agent_subentry_id=self._agent_subentry_id,
            home_assistant_conversation_id=home_assistant_conversation_id,
            source_device_id=source_device_id,
        )
        self._run_started[run.run_id] = time.monotonic()
        task = asyncio.current_task()
        if task is not None:
            self._active_runs[run.run_id] = task
        token = self._current_run.set(run)
        try:
            yield run
        except BaseException as err:
            run.successful = False
            run.error_type = type(err).__name__
            raise
        finally:
            self._current_run.reset(token)
            try:
                await self._async_finalize_run(run)
            finally:
                self._active_runs.pop(run.run_id, None)
                self._primary_request_models.pop(run.run_id, None)

    async def async_prepare_for_deletion(self) -> None:
        """Drain pruning and release callbacks without flushing erased data.

        The coordinator must first drain request readers under its exclusive
        maintenance lease, and must remove the owned stores afterward.
        """
        self.dispose_maintenance()
        await self._async_cancel_maintenance_tasks()

    def dispose_maintenance(self) -> None:
        """Release callbacks without flushing data during permanent deletion."""
        self._stopping = True
        self._cancel_maintenance()

    def _cancel_maintenance(self) -> None:
        """Release timer and stop listeners without changing recovery state."""
        self._cancel_prune_retry()
        self._cancel_checkpoint_retry()
        self._discard_scheduled_daily_snapshot()
        if self._cancel_retention is not None:
            self._cancel_retention()
            self._cancel_retention = None
        if self._cancel_stop is not None:
            self._cancel_stop()
            self._cancel_stop = None

    async def _async_cancel_maintenance_tasks(self) -> None:
        tasks = [
            task
            for task in (self._prune_task, self._checkpoint_retry_task)
            if task is not None
            and not task.done()
            and task is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def async_shutdown(self, _event: Any = None) -> None:
        """Cancel active request owners and durably flush their normal finalizers."""
        gate = (
            self._storage._recovery_gate
            if isinstance(self._storage, RecoveryGuardedStore)
            else None
        )
        quarantined = gate is not None and (gate.deleted or gate.recovery_required)
        if not quarantined:
            self._stopping = True
        self._cancel_maintenance()
        await self._async_cancel_maintenance_tasks()
        if quarantined:
            return
        try:
            async with async_storage_lock(self._storage, self._shutdown_lock):
                tasks = set(self._active_runs.values()) - {asyncio.current_task()}
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if (
                    isinstance(self._storage, RecoveryGuardedStore)
                    and self._storage.recovery_pending
                ):
                    _LOGGER.info(
                        "Usage flush deferred while assistant restore recovery is pending"
                    )
                    return
                async with self._lock:
                    errors: list[Exception] = []
                    if not self._aggregates_need_repair:
                        try:
                            await self._async_save_aggregates()
                        except Exception as error:
                            self._mark_checkpoint_failed("aggregate")
                            errors.append(error)
                    if not self._repair_required:
                        try:
                            await self._async_retry_detail_checkpoint()
                        except Exception as error:
                            self._mark_checkpoint_failed("detail")
                            errors.append(error)
                    if len(errors) == 1:
                        raise errors[0]
                    if errors:
                        raise ExceptionGroup(
                            "Usage shutdown checkpoints failed", errors
                        )
        except HomeAssistantError:
            if gate is None or not gate.deleted:
                raise

    def current_run(self) -> UsageRun | None:
        run = self._current_run.get()
        return run if run is not None and run.completed_at is None else None

    def current_primary_request_model(self) -> str | None:
        """Return the latest model used for the active conversation or AI Task."""
        run = self.current_run()
        return self._primary_request_models.get(run.run_id) if run is not None else None

    def mark_current_run_failed(self, error_type: str) -> None:
        if run := self.current_run():
            run.successful = False
            run.error_type = error_type[:128]
            record_current_run_failure(run.error_type)

    @_settle_accounting
    async def async_record_request(
        self,
        *,
        successful: bool,
        usage: RequestUsage | None = None,
        provider: str = "unknown",
        model: str = "unknown",
        api_mode: str = "unknown",
        duration_ms: int = 0,
        request_stage: str = "other",
        tool_calls_requested: int = 0,
        web_search_used: bool = False,
        error_type: str | None = None,
        affects_run_success: bool = True,
    ) -> None:
        """Count one provider request, including failures a later round can recover."""
        usage = usage or RequestUsage()
        duration_ms = _integer(duration_ms)
        tool_calls_requested = _integer(tool_calls_requested)
        completed_at = dt_util.utcnow()
        async with async_storage_lock(self._storage, self._lock):
            if not self._aggregates_need_repair:
                self._accounting_generation = None
                self.totals.api_request_count = add_usage_counts(
                    self.totals.api_request_count, 1
                )
                self.totals.successful_request_count = add_usage_counts(
                    self.totals.successful_request_count, int(successful)
                )
                self.totals.failed_request_count = add_usage_counts(
                    self.totals.failed_request_count, int(not successful)
                )
                self._add_tokens(self.totals, usage)
                _add_request_to_day(
                    self._day_for_accounting(_local_day_key(completed_at)),
                    successful=successful,
                    usage=usage,
                    provider=provider,
                    model=model,
                    api_mode=api_mode,
                )

            run = self.current_run()
            if run is not None:
                if request_stage in {"initial", "after_tool"} and model:
                    self._primary_request_models[run.run_id] = model
                run.request_count = add_usage_counts(run.request_count, 1)
                run.successful_request_count = add_usage_counts(
                    run.successful_request_count, int(successful)
                )
                run.failed_request_count = add_usage_counts(
                    run.failed_request_count, int(not successful)
                )
                run.tool_call_count = add_usage_counts(
                    run.tool_call_count, tool_calls_requested
                )
                run.web_search_used = run.web_search_used or web_search_used
                self._add_tokens(run, usage)
                for collection, value in (
                    (run.models, model),
                    (run.providers, provider),
                    (run.api_modes, api_mode),
                ):
                    if value and value not in collection:
                        collection.append(value)
                if (
                    not successful
                    and affects_run_success
                    and request_stage
                    not in {
                        "embeddings",
                        "context_summary",
                    }
                ):
                    run.successful = False
                    run.error_type = error_type or run.error_type or "provider_error"
            retain_request = (
                self.request_retention_days or 0
            ) > 0 and not self._repair_required
            if retain_request:
                self.requests.append(
                    UsageRequest(
                        request_id=uuid4().hex,
                        run_id=run.run_id if run is not None else None,
                        timestamp=completed_at.isoformat(),
                        agent_subentry_id=self._agent_subentry_id,
                        provider=provider,
                        model=model,
                        api_mode=api_mode,
                        successful=successful,
                        duration_ms=duration_ms,
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        total_tokens=usage.total_tokens,
                        cached_input_tokens=usage.cached_input_tokens,
                        reasoning_tokens=usage.reasoning_tokens,
                        request_stage=request_stage,
                        tool_calls_requested=tool_calls_requested,
                        web_search_used=web_search_used,
                        error_type=error_type,
                        details=dict(usage.details),
                    )
                )
            await self._async_save_safely(
                "request aggregates", self._async_save_aggregates
            )
            if self._detail_storage is not None and retain_request:
                await self._async_save_safely(
                    "request details", self._async_save_details
                )
            self._notify()
        if run is None:
            await self._async_prune_usage_if_due()

    @_settle_accounting
    async def _async_finalize_run(self, run: UsageRun) -> None:
        async with async_storage_lock(self._storage, self._lock):
            if run.completed_at is None:
                completed_at = dt_util.utcnow()
                day_key = _local_day_key(completed_at)
                run.completed_at = completed_at.isoformat()
                run.accounting_date = day_key
                run.duration_ms = max(
                    0,
                    int(
                        (
                            time.monotonic()
                            - self._run_started.pop(run.run_id, time.monotonic())
                        )
                        * 1000
                    ),
                )
                if (self.run_retention_days or 0) > 0 and not self._repair_required:
                    self.runs.append(run)
                if not self._aggregates_need_repair:
                    self._accounting_generation = None
                    self.totals.conversation_count = add_usage_counts(
                        self.totals.conversation_count, 1
                    )
                    _add_run_to_day(self._day_for_accounting(day_key), run)
                await self._async_save_safely(
                    "run aggregates", self._async_save_aggregates
                )
                if self._detail_storage is not None:
                    await self._async_save_safely(
                        "run details", self._async_save_details
                    )
                self._notify()

        # Daily retention is deliberately scheduled after the user-turn accounting
        # lock is released so an O(N) detail scan never extends response completion.
        await self._async_prune_usage_if_due()

    def _day_for_accounting(self, date: str) -> dict[str, Any]:
        if self._scheduled_daily_snapshot is not None:
            self._changed_daily_dates.add(date)
        if date not in self.daily:
            self.daily[date] = _empty_day(date)
        return self.daily[date]

    def _pruned_detail_state(
        self,
        retention: tuple[int | None, int | None] | None = None,
    ) -> tuple[list[UsageRequest], list[UsageRun], dict[str, int]]:
        """Build the retained detail state without mutating live accounting."""
        request_days, run_days = retention or (
            self.request_retention_days,
            self.run_retention_days,
        )
        return retained_usage_details(
            self.requests,
            self.runs,
            request_days=request_days,
            run_days=run_days,
        )

    async def _async_persist_detail_state(
        self,
        requests: list[UsageRequest],
        runs: list[UsageRun],
        *,
        retention: tuple[int | None, int | None] | None = None,
    ) -> bool:
        """Persist one candidate detail state before publishing it in memory."""
        storage = self._detail_storage
        if storage is None:
            return True
        pending_checkpoint = (
            isinstance(storage, _UsageStore) and storage.checkpoint_pending
        )
        details = await asyncio.to_thread(_serialize_usage_detail_store, requests, runs)
        readback_outcome: MutationFailure | None = None
        published = False
        submitted = False

        async def submit() -> None:
            nonlocal submitted
            submitted = await self._async_submit_detail_snapshot(
                storage, details, retention
            )

        def remember() -> None:
            if submitted:
                publish()

        def publish() -> None:
            nonlocal published
            self.requests = requests
            self.runs = runs
            self._details_need_repair = False
            self._detail_records_repairable = False
            self._detail_retention_dirty = False
            self._clear_checkpoint_failure("detail")
            if isinstance(storage, _UsageStore):
                storage.checkpoint_failed = False
            published = True

        def invalidate() -> None:
            nonlocal published, readback_outcome
            self.requests = []
            self.runs = []
            self._details_need_repair = True
            self._detail_records_repairable = False
            self._detail_retention_dirty = False
            readback_outcome = MutationFailure("uncertain", recovery_pending=True)
            published = True

        async def reconcile() -> None:
            nonlocal published, readback_outcome
            raw = (
                await storage.async_read_persisted_details()
                if isinstance(storage, _UsageStore)
                else await storage.async_load()
            )
            restored, restored_runs, damaged, repairable, inline_dates = (
                _decode_usage_detail_store(raw)
            )
            if damaged and not repairable:
                raise StorageRepairRequired("Usage")
            if raw == details:
                publish()
                readback_outcome = MutationFailure("committed")
                return

            retained_requests, retained_runs, expired = retained_usage_details(
                restored,
                restored_runs,
                request_days=self.request_retention_days,
                run_days=self.run_retention_days,
            )
            live_requests = {record.request_id: record for record in self.requests}
            live_runs = {record.run_id: record for record in self.runs}
            # Keep records still waiting for a normal checkpoint when the
            # replacement did not commit and disk agrees with a subset of live.
            # Startup already filters expired disk records out of live history.
            if not (damaged or self._details_need_repair) and (
                raw is None
                or (
                    all(
                        live_requests.get(item.request_id) == item
                        for item in retained_requests
                    )
                    and all(
                        live_runs.get(item.run_id) == item for item in retained_runs
                    )
                )
            ):
                if pending_checkpoint:
                    self._mark_checkpoint_failed("detail")
                readback_outcome = MutationFailure("rejected")
                return
            self.requests, self.runs = retained_requests, retained_runs
            self._details_need_repair = damaged
            self._detail_records_repairable = repairable
            self._detail_retention_dirty = inline_dates or any(expired.values())
            published = True

        # Install the committed candidate inside settlement, including when a
        # caller is cancelled after the Store has acknowledged the write.
        try:
            await _async_settle_transactional_save(
                submit(),
                lambda: None,
                remember,
                reconcile,
                invalidate,
                record_execution=False,
            )
        except BaseException as err:
            if published:
                self._notify()
            if isinstance(err, Exception) and readback_outcome is not None:
                mark_mutation_failure(
                    err,
                    readback_outcome.outcome,
                    recovery_pending=readback_outcome.recovery_pending,
                )
            raise
        return submitted

    async def _async_submit_detail_snapshot(
        self,
        storage: UsageStorage,
        details: dict[str, Any],
        retention: tuple[int | None, int | None] | None,
    ) -> bool:
        if retention is None:
            await storage.async_save(details)
            return True

        def check() -> None:
            if retention != self._initialization_retention():
                raise _StaleUsageRetention

        token = _CHECK_RETENTION_AT_SAVE.set(check)
        try:
            check()
            await storage.async_save(details)
        except _StaleUsageRetention:
            return False
        finally:
            _CHECK_RETENTION_AT_SAVE.reset(token)
        return True

    async def async_prune_details(self, *, save: bool = True) -> dict[str, int]:
        """Apply retention transactionally, persisting survivors before publication."""
        return await self._async_prune_details(save=save)

    async def _async_prune_details(
        self,
        *,
        save: bool,
        restored_policy: tuple[int | None, int | None] | None = None,
    ) -> dict[str, int]:
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            result = await self._async_apply_detail_retention(
                save=save, restored_policy=restored_policy
            )
            self._last_prune_date = dt_util.utcnow().date().isoformat()
            self._next_prune_retry = 0.0
            self._cancel_prune_retry()
        self._notify()
        return result

    async def _async_apply_detail_retention(
        self,
        *,
        save: bool,
        checkpoint: bool = False,
        restored_policy: tuple[int | None, int | None] | None = None,
    ) -> dict[str, int]:
        """Rebuild survivors from the current records after a stale policy."""
        while True:
            policy = restored_policy or self._initialization_retention()
            self.request_retention_days, self.run_retention_days = policy
            requests, runs, result = (
                await asyncio.to_thread(self._pruned_detail_state, policy)
                if checkpoint
                or len(self.requests) + len(self.runs)
                >= _USAGE_RETENTION_WORKER_THRESHOLD
                else self._pruned_detail_state(policy)
            )
            if restored_policy is None and policy != self._initialization_retention():
                continue
            if save and (self._detail_retention_dirty or any(result.values())):
                if not await self._async_persist_detail_state(
                    requests,
                    runs,
                    retention=policy if restored_policy is None else None,
                ):
                    continue
                self._detail_retention_dirty = False
            elif checkpoint:
                saved = (
                    await self._async_save_details(retention=policy)
                    if self._read_retention is not None
                    else await self._async_save_details()
                )
                if saved is False:
                    continue
            self.requests, self.runs = requests, runs
            return result

    async def async_clear_details(self, *, confirm: bool) -> dict[str, int]:
        """Clear retained request/run detail only after the durable clear succeeds."""
        if not confirm:
            raise ValueError("Explicit confirmation is required")
        async with async_storage_lock(self._storage, self._lock):
            self._require_aggregates_writable()
            if self._details_need_repair and (
                not self._detail_records_repairable
                or self._detail_storage is None
                or getattr(self._detail_storage, "corruption_unavailable", False)
                is True
            ):
                raise StorageRepairRequired("Usage")
            result = {
                "deleted_requests": len(self.requests),
                "deleted_runs": len(self.runs),
            }
            await self._async_persist_detail_state([], [])
            self.requests = []
            self.runs = []
            self._details_need_repair = False
            self._detail_retention_dirty = False
        self._notify()
        return result

    async def _async_prune_usage_if_due(self) -> None:
        """Schedule bounded daily retention maintenance outside the response path."""
        self._schedule_usage_prune_if_due()

    def _schedule_usage_prune_if_due(self) -> None:
        if self._stopping or self._repair_required:
            return
        today = dt_util.utcnow().date().isoformat()
        if self._last_prune_date == today:
            return

        same_day_attempt = self._prune_attempt_date == today
        if same_day_attempt and time.monotonic() < self._next_prune_retry:
            return

        attempts = self._prune_attempt_count if same_day_attempt else 0
        if attempts >= _USAGE_PRUNE_MAX_ATTEMPTS_PER_DAY:
            return

        current = self._prune_task
        if isinstance(current, asyncio.Task) and not current.done():
            return

        self._cancel_prune_retry()
        self._prune_attempt_date = today
        self._prune_attempt_count = attempts + 1

        async def run() -> None:
            try:
                await self.async_prune_details(save=True)
            except Exception:
                self._next_prune_retry = time.monotonic() + _USAGE_PRUNE_RETRY_SECONDS
                if self._prune_attempt_count < _USAGE_PRUNE_MAX_ATTEMPTS_PER_DAY:
                    self._schedule_prune_retry()
                _LOGGER.exception("Background usage retention maintenance failed")

        task = asyncio.create_task(
            run(), name="extended_openai_usage_retention_maintenance", context=Context()
        )
        self._prune_task = task

        def done(completed: asyncio.Task[Any]) -> None:
            if self._prune_task is completed:
                self._prune_task = None

        task.add_done_callback(done)

    def _cancel_prune_retry(self) -> None:
        if self._prune_retry_handle is not None:
            self._prune_retry_handle.cancel()
            self._prune_retry_handle = None

    def _schedule_prune_retry(self) -> None:
        if (
            self._stopping
            or self._repair_required
            or self._prune_retry_handle is not None
        ):
            return

        def retry() -> None:
            self._prune_retry_handle = None
            self._next_prune_retry = 0.0
            self._schedule_usage_prune_if_due()

        self._prune_retry_handle = asyncio.get_running_loop().call_later(
            _USAGE_PRUNE_RETRY_SECONDS, retry, context=Context()
        )

    def summary_for_date(self, date: str) -> dict[str, Any]:
        return dict(self.daily.get(date, _empty_day(date)))

    def today_summary(self) -> dict[str, Any]:
        return self.summary_for_date(dt_util.now().date().isoformat())

    def month_summary(self, month: str | None = None) -> dict[str, Any]:
        month = month or dt_util.now().strftime("%Y-%m")
        result = _empty_day(month)
        result["date"] = month
        for date, day in self.daily.items():
            if date.startswith(month):
                _merge_day(result, day)
        _calculate_averages(result)
        return result

    def daily_series(
        self, start_date: str, end_date: str, limit: int = 366
    ) -> list[dict[str, Any]]:
        return [
            dict(self.daily[key])
            for key in sorted(self.daily)
            if start_date <= key <= end_date
        ][: max(1, min(limit, 366))]

    def detail_is_current(self, timestamp: str, *, request: bool = False) -> bool:
        """Do not expose expired details between periodic maintenance runs."""
        days = self.request_retention_days if request else self.run_retention_days
        return days is None or (
            days > 0
            and _parse_time(timestamp) >= _detail_cutoff(dt_util.utcnow(), days)
        )

    @property
    def runs(self) -> list[UsageRun]:
        return self._runs

    @runs.setter
    def runs(self, value: list[UsageRun]) -> None:
        self._runs = value
        self._local_run_count = None

    async def async_count_local_runs(
        self, start_date: str, end_date: str
    ) -> int | None:
        """Reuse the last period count until its run snapshot or retention changes."""
        runs = self.runs
        size = len(runs)
        days = self.run_retention_days
        if not size or (days is not None and days <= 0):
            return 0
        now = dt_util.utcnow()
        cutoff = _detail_cutoff(now, days) if days is not None else None
        query = (size, days, start_date, end_date)
        cached = self._local_run_count
        if (
            cached is not None
            and cached.query == query
            and cached.measured_at <= now
            and (
                cached.earliest_retained is None
                or cutoff is None
                or cached.earliest_retained >= cutoff
            )
        ):
            return cached.count

        # Completed runs keep their attribution fields. Writers append to the
        # list or replace it, so the existing prefix is safe to read off-loop.
        count, earliest = await asyncio.to_thread(
            _count_local_runs, runs, size, start_date, end_date, cutoff
        )
        if self.runs is runs and len(runs) == size and self.run_retention_days == days:
            self._local_run_count = _LocalRunCount(query, now, earliest, count)
        return count

    def recent_runs(
        self, *, limit: int = 50, offset: int = 0, successful: bool | None = None
    ) -> dict[str, Any]:
        items = [
            r
            for r in reversed(self.runs)
            if self.detail_is_current(r.started_at)
            and (successful is None or r.successful == successful)
        ]
        limit = max(1, min(limit, MAX_RECENT_LIMIT))
        page = items[max(0, offset) : max(0, offset) + limit]
        return {
            "runs": [asdict(r) for r in page],
            "offset": max(0, offset),
            "limit": limit,
            "has_more": len(items) > max(0, offset) + limit,
        }

    def requests_for_run(
        self, run_id: str, *, limit: int = 100, offset: int = 0
    ) -> dict[str, Any]:
        items = [
            r
            for r in self.requests
            if r.run_id == run_id and self.detail_is_current(r.timestamp, request=True)
        ]
        limit = max(1, min(limit, MAX_RECENT_LIMIT))
        page = items[max(0, offset) : max(0, offset) + limit]
        return {
            "requests": [asdict(r) for r in page],
            "offset": max(0, offset),
            "limit": limit,
            "has_more": len(items) > max(0, offset) + limit,
        }

    def breakdowns(
        self, start_date: str | None = None, end_date: str | None = None
    ) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {
            "providers": {},
            "models": {},
            "api_modes": {},
        }
        for date, day in self.daily.items():
            if (start_date and date < start_date) or (end_date and date > end_date):
                continue
            for output_key, day_key in (
                ("providers", "provider_breakdown"),
                ("models", "model_breakdown"),
                ("api_modes", "api_mode_breakdown"),
            ):
                for value, tokens in day.get(day_key, {}).items():
                    result[output_key][value] = add_usage_counts(
                        result[output_key].get(value, 0), tokens
                    )
        return result

    @property
    def latest_run(self) -> UsageRun | None:
        if self._repair_required:
            return None
        return next(
            (
                run
                for run in reversed(self.runs)
                if self.detail_is_current(run.started_at)
            ),
            None,
        )

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def as_dict(self) -> dict[str, Any]:
        result = asdict(self.totals)
        result["details"].pop(OMITTED_PROVIDER_USAGE_DETAILS, None)
        return result

    @property
    def accounting_generation(self) -> str | None:
        """Identify comparable live aggregate projections for management reads."""
        if not (self.lifetime_available and self.daily_available):
            return None
        if self._accounting_generation is None:
            self._accounting_generation = uuid4().hex
        return self._accounting_generation

    @property
    def provider_details_omitted(self) -> bool:
        return bool(self.totals.details.get(OMITTED_PROVIDER_USAGE_DETAILS))

    @property
    def is_volatile(self) -> bool:
        """Whether this manager accounts for requests only in memory."""
        return isinstance(self._storage, _VolatileUsageStorage)

    @property
    def lifetime_available(self) -> bool:
        """Whether lifetime counters can be published as numeric sensor states."""
        return not self.is_volatile and not self._aggregates_need_repair

    @property
    def daily_available(self) -> bool:
        """Whether the daily aggregates are reliable enough to display."""
        return not self.is_volatile and not self._aggregates_need_repair

    @property
    def _aggregates_need_repair(self) -> bool:
        return self._totals_need_repair or self._daily_needs_repair

    @property
    def _repair_required(self) -> bool:
        return self._aggregates_need_repair or self._details_need_repair

    def persistence_status(self) -> dict[str, Any]:
        """Expose only persistence state, without request or conversation details."""
        volatile = self.is_volatile
        status = {
            "mode": "volatile" if volatile else "durable",
            "survives_restart": not (volatile or self._repair_required),
            **({"storage_repair_required": True} if self._repair_required else {}),
        }
        for role, store in self._checkpoint_stores.items():
            native = store if isinstance(store, _UsageStore) else None
            pending = native is not None and native.checkpoint_pending
            failed = role in self._checkpoint_failures or (
                native is not None and native.checkpoint_failed
            )
            unavailable = (role == "mirror" and self._mirror_needs_repair) or (
                native is not None and not native.checkpoint_writable
            )
            if pending:
                status[f"{role}_checkpoint_pending"] = True
            if failed:
                status[f"{role}_checkpoint_failed"] = True
            if unavailable:
                status[f"{role}_checkpoint_unavailable"] = True
            if role == "mirror" and self._mirror_verification is not None:
                status["mirror_checkpoint_unverified"] = True
            if self._checkpoint_recovering == role:
                status[f"{role}_checkpoint_recovering"] = True
            if (self._checkpoint_retry_handle or self._checkpoint_retry_task) and (
                self._can_retry_checkpoint(role)
            ):
                status[f"{role}_checkpoint_retry_pending"] = True
            if role != "mirror" and (pending or failed or unavailable):
                status["survives_restart"] = False
        return status

    @property
    def dashboard_storage_warning(self) -> str | None:
        """Describe the reliability of the displayed counters and details."""
        if self.is_volatile:
            return "Usage storage is unavailable. Only usage recorded in memory is shown, and it will be lost on restart."
        if self._aggregates_need_repair:
            return "Usage totals need storage repair. The available figures can be incomplete, and new usage is not being recorded."
        if self._details_need_repair:
            return "Usage details need storage repair. Token totals are still recorded, but recent runs and requests can be incomplete."
        status = self.persistence_status()
        if status.get("aggregate_checkpoint_failed"):
            return "The latest Usage totals checkpoint failed. Recent accounting may be lost on restart."
        if status.get("detail_checkpoint_failed"):
            return "The latest Usage details checkpoint failed. Recent requests and runs may be lost on restart."
        if status.get("mirror_checkpoint_unverified"):
            return "The legacy Usage compatibility copy could not be verified. Its original data is being preserved."
        if status.get("mirror_checkpoint_failed") or status.get(
            "mirror_checkpoint_unavailable"
        ):
            return "The legacy Usage compatibility copy is out of date. Rolling back may show older totals."
        return None

    def _require_writable(self) -> None:
        if self._repair_required:
            raise StorageRepairRequired("Usage")

    def _require_aggregates_writable(self) -> None:
        if self._aggregates_need_repair:
            raise StorageRepairRequired("Usage")

    async def async_backup_data(self) -> dict[str, Any]:
        """Return accounting and unexpired details without in-flight run state."""
        data, _ = await self._async_backup_snapshot(capture_revision=False)
        return data

    async def async_restore_preview_data(self) -> tuple[dict[str, Any], str | None]:
        """Capture export data and a stable revision of the destination in one read."""
        return await self._async_backup_snapshot(capture_revision=True)

    async def _async_backup_snapshot(
        self, *, capture_revision: bool
    ) -> tuple[dict[str, Any], str | None]:
        if self.is_volatile:
            raise RuntimeError(
                "Usage storage is unavailable; volatile accounting cannot provide a complete backup"
            )
        async with async_storage_lock(self._storage, self._lock):
            if not self._initialized:
                raise RuntimeError("usage statistics have not been initialized")
            self._require_writable()
            # Export must enforce the same cutoff between scheduled prunes.
            requests, runs, _ = await asyncio.to_thread(self._pruned_detail_state)

            def snapshot() -> tuple[dict[str, Any], str | None]:
                aggregates = {
                    "totals": asdict(self.totals),
                    "daily": deepcopy(self.daily),
                }
                revision = None
                if capture_revision:
                    authoritative = {
                        **aggregates,
                        **_serialize_usage_details(self.requests, self.runs),
                    }
                    revision = sha256(
                        json.dumps(
                            authoritative, sort_keys=True, separators=(",", ":")
                        ).encode()
                    ).hexdigest()
                return {
                    **aggregates,
                    **_serialize_usage_details(requests, runs),
                }, revision

            return await asyncio.to_thread(snapshot)

    @staticmethod
    def validate_backup_data(
        data: Any, target_agent_id: str
    ) -> tuple[
        UsageTotals, dict[str, dict[str, Any]], list[UsageRequest], list[UsageRun]
    ]:
        """Validate exact replacement usage state without mutating counters."""
        if not isinstance(data, dict) or set(data) != {
            "totals",
            "daily",
            "requests",
            "runs",
        }:
            raise ValueError("usage data is incomplete or corrupted")
        totals_raw = data["totals"]
        allowed_totals = {item.name for item in fields(UsageTotals)}
        if not isinstance(totals_raw, dict) or set(totals_raw) != allowed_totals:
            raise ValueError("usage totals are invalid")
        _validate_counter_mapping(totals_raw, allowed_totals - {"details"})
        _validate_outcome_counts(totals_raw, "api_request_count", "request")
        details = {
            key: value
            for key, value in _validate_breakdown(
                totals_raw["details"], "usage total details"
            ).items()
            if not key.startswith(_MIRROR_DETAIL_PREFIX)
        }
        totals = UsageTotals(**{**totals_raw, "details": details})

        daily_raw = data["daily"]
        if not isinstance(daily_raw, dict):
            raise ValueError("daily usage data is invalid")
        daily: dict[str, dict[str, Any]] = {}
        for date, day in daily_raw.items():
            daily[date] = _validate_usage_day(date, day)

        if not isinstance(data["requests"], list) or not isinstance(data["runs"], list):
            raise ValueError("usage details must be lists")
        requests = [
            _usage_request_from_backup(raw, target_agent_id) for raw in data["requests"]
        ]
        runs = [_usage_run_from_backup(raw, target_agent_id) for raw in data["runs"]]
        if len({request.request_id for request in requests}) != len(requests):
            raise ValueError("usage request IDs must be unique")
        if len({run.run_id for run in runs}) != len(runs):
            raise ValueError("usage run IDs must be unique")
        return totals, daily, requests, runs

    async def async_replace_backup(
        self,
        totals: UsageTotals,
        daily: dict[str, dict[str, Any]],
        requests: list[UsageRequest],
        runs: list[UsageRun],
    ) -> None:
        """Replace usage accounting and reapply current retention policies."""
        async with async_storage_lock(self._storage, self._lock):
            # The full-agent journal applies its selected data and settings as
            # one generation. The old committed configuration is still visible
            # while the replacement data is written.
            restored_policy = self.request_retention_days, self.run_retention_days
            # A restore owns this generation and its own journal settlement.
            self._checkpoint_failures.clear()
            self._cancel_checkpoint_retry()
            self._mirror_candidate = None
            self._mirror_verification = None
            self._discard_scheduled_daily_snapshot()
            self.totals = totals
            self.daily = deepcopy(daily)
            self._accounting_generation = None
            self.requests = list(requests)
            self.runs = list(runs)
            await self._async_save_aggregates(replacing=True)
            if self._detail_storage is not None:
                await self._async_save_details(replacing=True)
            self._totals_need_repair = False
            self._daily_needs_repair = False
            self._details_need_repair = False
        await self._async_prune_details(save=True, restored_policy=restored_policy)

    @staticmethod
    def _add_tokens(target: Any, usage: RequestUsage) -> None:
        for name in _TOKEN_FIELDS:
            setattr(
                target,
                name,
                add_usage_counts(getattr(target, name), getattr(usage, name)),
            )
        if isinstance(target, UsageTotals):
            for key, value in usage.details.items():
                if key == OMITTED_PROVIDER_USAGE_DETAILS:
                    target.details[key] = 1
                elif (
                    key in target.details
                    or key in _STANDARD_PROVIDER_USAGE_KEYS
                    or len(target.details) < MAX_LIFETIME_PROVIDER_USAGE_DETAIL_FIELDS
                ):
                    target.details[key] = add_usage_counts(
                        target.details.get(key, 0), value
                    )
                else:
                    target.details[OMITTED_PROVIDER_USAGE_DETAILS] = 1

    async def _async_save_totals(self, *, replacing: bool = False) -> None:
        if not replacing:
            self._require_aggregates_writable()
        if not self._initialized:
            raise RuntimeError("usage statistics have not been initialized")
        await self._storage.async_save(asdict(self.totals))
        self._clear_checkpoint_failure("aggregate")

    async def _async_save_aggregates(self, *, replacing: bool = False) -> None:
        """Persist lifetime and daily aggregates in one authoritative snapshot."""
        if not replacing:
            self._require_aggregates_writable()
        if not self._initialized:
            raise RuntimeError("usage statistics have not been initialized")
        self._discard_scheduled_daily_snapshot()
        if self._daily_storage is None:
            await self._async_save_totals(replacing=replacing)
            return
        mirror, daily_payload = await asyncio.to_thread(
            _serialize_usage_aggregate_snapshots, asdict(self.totals), self.daily
        )
        if self._mirror_verification is not None:
            daily_payload[_MIRROR_VERIFICATION] = self._mirror_verification
        await self._daily_storage.async_save(daily_payload)
        self._clear_checkpoint_failure("aggregate")
        if (
            self._mirror_needs_repair or self._mirror_verification is not None
        ) and not replacing:
            return
        await self._async_update_legacy_mirror(mirror, replacing=replacing)

    async def _async_update_legacy_mirror(
        self, mirror: dict[str, Any], *, replacing: bool = False
    ) -> None:
        self._mirror_candidate = mirror
        try:
            await self._storage.async_save(mirror)
        except Exception:
            if not replacing:
                self._mark_checkpoint_failed("mirror")
            _LOGGER.exception(
                "Unable to update legacy usage totals mirror; aggregate snapshot "
                "remains current"
            )
        else:
            self._clear_checkpoint_failure("mirror")
            self._mirror_needs_repair = False

    async def _async_save_details(
        self,
        *,
        replacing: bool = False,
        retention: tuple[int | None, int | None] | None = None,
    ) -> bool:
        if not replacing:
            self._require_writable()
        if self._detail_storage is not None:
            details = await asyncio.to_thread(
                _serialize_usage_detail_store, list(self.requests), list(self.runs)
            )
            if not await self._async_submit_detail_snapshot(
                self._detail_storage, details, retention
            ):
                return False
            self._clear_checkpoint_failure("detail")
        return True

    def _usage_snapshot(self, category: str) -> dict[str, Any]:
        """Capture the current Usage state for one persistence category."""
        if category == "totals":
            return asdict(self.totals)
        if category == "details":
            return _serialize_usage_detail_store(self.requests, self.runs)
        raise ValueError(f"Unknown usage persistence category: {category}")

    @staticmethod
    def _schedule_store_snapshot(
        store: Any, data_func: Callable[[], dict[str, Any]]
    ) -> bool:
        """Schedule a coalesced Home Assistant Store write when supported."""
        delay_save = getattr(store, "async_delay_save", None)
        if not callable(delay_save):
            return False
        delay_save(data_func, _USAGE_SAVE_DELAY_SECONDS)
        return True

    async def _schedule_aggregate_snapshots(self) -> bool:
        """Coalesce authoritative aggregates and their compatibility mirror."""
        totals_snapshot = self._usage_snapshot("totals")
        if self._daily_storage is None:
            return self._schedule_store_snapshot(self._storage, lambda: totals_snapshot)

        totals_delay_save = getattr(self._storage, "async_delay_save", None)
        daily_delay_save = getattr(self._daily_storage, "async_delay_save", None)
        if not callable(totals_delay_save) or not callable(daily_delay_save):
            return False

        # The accounting lock stabilizes the live rows while the worker copies
        # them. Native scheduled checkpoints can share already packed days.
        reuse_days = (
            isinstance(self._daily_storage, _UsageStore)
            and self._daily_storage.checkpoint_writable
        )
        mirror, daily_snapshot = await asyncio.to_thread(
            _serialize_usage_aggregate_snapshots,
            totals_snapshot,
            self.daily,
            previous=self._scheduled_daily_snapshot if reuse_days else None,
            changed_dates=tuple(self._changed_daily_dates),
        )
        # Schedule the compatibility mirror first. If the authoritative daily
        # schedule then fails, immediate persistence below leaves daily state current.
        if self._mirror_verification is not None:
            daily_snapshot[_MIRROR_VERIFICATION] = self._mirror_verification
        elif not self._mirror_needs_repair:
            self._schedule_store_snapshot(self._storage, lambda: mirror)
        self._schedule_store_snapshot(self._daily_storage, lambda: daily_snapshot)
        self._mirror_candidate = mirror
        if reuse_days:
            self._scheduled_daily_snapshot = daily_snapshot
            self._changed_daily_dates.clear()
        return True

    def _discard_scheduled_daily_snapshot(self) -> None:
        self._scheduled_daily_snapshot = None
        self._changed_daily_dates.clear()

    async def _async_save_safely(self, label: str, save: Callable[[], Any]) -> None:
        """Coalesce routine telemetry writes without changing request outcomes."""
        aggregate = label in {"request aggregates", "run aggregates"}
        if self._aggregates_need_repair or (
            self._details_need_repair and not aggregate
        ):
            return
        try:
            if not self._stopping and aggregate:
                if await self._schedule_aggregate_snapshots():
                    return
            elif (
                not self._stopping
                and label in {"request details", "run details"}
                and self._detail_storage is not None
                and self._schedule_store_snapshot(
                    self._detail_storage, lambda: self._usage_snapshot("details")
                )
            ):
                # Serialize details when the delayed save is due, off the turn path.
                return
        except Exception:
            _LOGGER.exception(
                "Unable to schedule usage %s; falling back to immediate persistence",
                label,
            )

        try:
            await save()
        except Exception as err:
            self._mark_checkpoint_failed("aggregate" if aggregate else "detail")
            log_recovery(
                _LOGGER,
                f"Unable to persist usage {label}. In-memory accounting remains current",
                err,
                advice="Check Home Assistant storage before restarting.",
                level=logging.ERROR,
            )

    def _report_routine_checkpoint(self, role: str, succeeded: bool) -> None:
        if role == "aggregate":
            self._discard_scheduled_daily_snapshot()
        if succeeded:
            if self._clear_checkpoint_failure(role):
                self._notify()
            self._schedule_checkpoint_retry()
        else:
            already_failed = role in self._checkpoint_failures
            self._mark_checkpoint_failed(role)
            if not already_failed:
                self._notify()

    def _mark_checkpoint_failed(self, role: str) -> None:
        if self.is_volatile:
            return
        self._checkpoint_failures.setdefault(role, 0)
        self._schedule_checkpoint_retry()

    def _clear_checkpoint_failure(self, role: str) -> bool:
        if self._checkpoint_failures.pop(role, None) is None:
            return False
        if not self._checkpoint_failures:
            self._cancel_checkpoint_retry()
        return True

    def _can_retry_checkpoint(self, role: str) -> bool:
        attempts = self._checkpoint_failures.get(role)
        store = self._checkpoint_stores.get(role)
        if isinstance(self._storage, RecoveryGuardedStore):
            gate = self._storage._recovery_gate
            if gate is not None and (gate.deleted or gate.recovery_required):
                return False
        if role == "mirror" and self._mirror_needs_repair:
            return False
        if role == "mirror" and self._mirror_verification is None:
            aggregate = self._checkpoint_stores["aggregate"]
            if (
                self._mirror_candidate is None
                or "aggregate" in self._checkpoint_failures
                or (
                    isinstance(aggregate, _UsageStore)
                    and (
                        aggregate.checkpoint_pending
                        or aggregate.checkpoint_failed
                        or not aggregate.checkpoint_writable
                    )
                )
            ):
                return False
        return (
            self._initialized
            and not self._stopping
            and attempts is not None
            and attempts < _USAGE_CHECKPOINT_MAX_RETRIES
            and not self._aggregates_need_repair
            and (role != "detail" or not self._details_need_repair)
            and store is not None
            and (
                not isinstance(store, _UsageStore)
                or (
                    store.checkpoint_writable
                    and not store.recovery_pending
                    and not store.checkpoint_pending
                )
            )
        )

    def _cancel_checkpoint_retry(self) -> None:
        if self._checkpoint_retry_handle is not None:
            self._checkpoint_retry_handle.cancel()
            self._checkpoint_retry_handle = None

    def _schedule_checkpoint_retry(self) -> None:
        if (
            self._checkpoint_retry_handle is not None
            or self._checkpoint_retry_task is not None
            or not any(
                self._can_retry_checkpoint(role) for role in self._checkpoint_failures
            )
        ):
            return

        def start() -> None:
            self._checkpoint_retry_handle = None
            self._checkpoint_retry_task = asyncio.create_task(
                self._async_retry_checkpoints(),
                name="extended_openai_usage_checkpoints",
            )

        self._checkpoint_retry_handle = asyncio.get_running_loop().call_later(
            _USAGE_CHECKPOINT_RETRY_SECONDS, start, context=Context()
        )

    async def _async_retry_checkpoints(self) -> None:
        """Retry current routine state under the same ownership as an ordinary write."""
        attempted = False
        attempted_aggregate = False
        try:
            async with async_storage_lock(self._storage, self._lock):
                for role in ("aggregate", "mirror", "detail"):
                    if (
                        role == "mirror" and attempted_aggregate
                    ) or not self._can_retry_checkpoint(role):
                        continue
                    store = self._checkpoint_stores[role]
                    mirror = self._mirror_candidate
                    self._checkpoint_failures[role] += 1
                    attempted = True
                    self._checkpoint_recovering = role
                    try:
                        if role == "aggregate":
                            attempted_aggregate = True
                            await self._async_save_aggregates()
                        elif role == "mirror":
                            if self._mirror_verification is not None:
                                await self._async_verify_legacy_mirror()
                            elif mirror is not None:
                                await store.async_save(mirror)
                                self._clear_checkpoint_failure(role)
                        else:
                            await self._async_retry_detail_checkpoint()
                    except Exception:
                        _LOGGER.exception(
                            "Unable to recover the Usage %s checkpoint", role
                        )
                    finally:
                        self._checkpoint_recovering = None
        except HomeAssistantError as error:
            log_handled_failure(
                _LOGGER,
                "Usage checkpoint recovery deferred",
                error,
                level=logging.DEBUG,
            )
        finally:
            self._checkpoint_retry_task = None
            self._schedule_checkpoint_retry()
            if attempted:
                self._notify()

    async def _async_retry_detail_checkpoint(self) -> None:
        await self._async_apply_detail_retention(save=True, checkpoint=True)

    async def _async_verify_legacy_mirror(self) -> None:
        evidence = self._mirror_verification
        if evidence is None or self._daily_storage is None:
            return
        baseline = _totals_from_storage(evidence["totals"])
        verified = _verified_mirror_totals(
            baseline, evidence["revision"], await self._storage.async_load()
        )
        if verified is None:
            # Keep the original and the original baseline even after restart.
            self._mirror_needs_repair = True
            self._clear_checkpoint_failure("mirror")
            return

        updated = asdict(self.totals)
        for name, value in asdict(verified).items():
            if name == "details":
                for key, count in value.items():
                    delta = count - baseline.details.get(key, 0)
                    updated["details"][key] = add_usage_counts(
                        updated["details"].get(key, 0), delta
                    )
            else:
                updated[name] = add_usage_counts(
                    updated[name], value - evidence["totals"][name]
                )
        mirror, canonical = await asyncio.to_thread(
            _serialize_usage_aggregate_snapshots, updated, self.daily
        )
        try:
            await self._daily_storage.async_save(canonical)
        except Exception:
            self._mark_checkpoint_failed("aggregate")
            raise
        # Commit the reconciled lifetime counters before permission to replace
        # the mirror. An uncertain canonical write leaves the mirror protected.
        self._discard_scheduled_daily_snapshot()
        self._clear_checkpoint_failure("aggregate")
        self.totals = UsageTotals(**updated)
        self._accounting_generation = None
        self._mirror_verification = None
        await self._async_update_legacy_mirror(mirror)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception:
                _LOGGER.exception("Usage listener failed after accounting update")


def _validate_counter_mapping(data: dict[str, Any], keys: set[str]) -> None:
    for key in keys:
        if not is_usage_count(data.get(key)):
            raise ValueError(f"usage counter {key} is invalid")


def _validate_outcome_counts(
    data: dict[str, Any], total_key: str, outcome: str
) -> None:
    # Older snapshots can lack outcome counters and later be saved with those
    # counters defaulted to zero. Saturation can also make their raw sum exceed
    # the maximum persisted counter. Neither changes the guaranteed lower bound.
    classified = add_usage_counts(
        data.get(f"successful_{outcome}_count", 0),
        data.get(f"failed_{outcome}_count", 0),
    )
    if classified > data.get(total_key, 0):
        raise ValueError(f"usage {outcome} outcomes exceed {total_key}")


def _prepare_usage_history(
    daily: dict[str, Any] | None,
    details: Any,
    request_days: int | None,
    run_days: int | None,
) -> tuple[
    dict[str, dict[str, Any]],
    bool,
    list[UsageRequest],
    list[UsageRun],
    bool,
    bool,
    bool,
]:
    """Decode and prune history without publishing or modifying live state."""
    days, invalid_days = _load_stored_usage_days(daily)
    requests, runs, needs_repair, repairable, inline_dates = _decode_usage_detail_store(
        details
    )
    requests, runs, expired = retained_usage_details(
        requests,
        runs,
        request_days=request_days,
        run_days=run_days,
    )
    return (
        days,
        invalid_days,
        requests,
        runs,
        needs_repair,
        repairable,
        inline_dates or any(expired.values()),
    )


def _validate_breakdown(value: Any, label: str) -> dict[str, int]:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and is_usage_count(amount) for key, amount in value.items()
    ):
        raise ValueError(f"{label} is invalid")
    return dict(value)


def _load_stored_usage_days(
    data: dict[str, Any] | None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Read compatible snapshots and earlier generations of the daily Store."""
    if data is None:
        return {}, False
    raw_days = data.get("days")
    if not isinstance(raw_days, dict):
        return {}, True
    attribution = data.get(_DAILY_RUN_ATTRIBUTION, {})
    authoritative = "totals" in data
    invalid_attribution = not isinstance(attribution, dict) or (
        bool(attribution) and not authoritative
    )
    if invalid_attribution:
        attribution = {}
    repair_required = (
        invalid_attribution
        or bool(
            data.keys()
            - {
                "days",
                "totals",
                _DAILY_RUN_ATTRIBUTION,
                _TOTALS_REVISION,
                _MIRROR_VERIFICATION,
            }
        )
        or (
            _MIRROR_VERIFICATION in data
            and (
                not authoritative
                or not _valid_mirror_verification(data[_MIRROR_VERIFICATION])
            )
        )
        or (
            _TOTALS_REVISION in data
            and (not authoritative or not isinstance(data[_TOTALS_REVISION], str))
        )
    )
    repair_required |= not attribution.keys() <= raw_days.keys()

    days = {}
    for date, raw in raw_days.items():
        try:
            if date in attribution:
                counters = attribution[date]
                if (
                    not isinstance(raw, dict)
                    or not isinstance(counters, dict)
                    or counters.keys() != _RUN_ATTRIBUTION_COUNTERS
                    or not _RUN_ATTRIBUTION_COUNTERS.isdisjoint(raw)
                ):
                    raise ValueError("daily usage attribution is invalid")
                raw = {**raw, **counters}
            day = _validate_usage_day(date, raw, stored=True)
            if not authoritative and not _RUN_ATTRIBUTION_COUNTERS.isdisjoint(raw):
                # 6.8.3 rewrites a days-only snapshot and leaves any inline
                # counters from an earlier build stale when it adds runs.
                day.update(
                    run_total_tokens=0,
                    run_request_count=0,
                    unattributed_run_count=day["run_count"],
                )
                _calculate_averages(day)
            days[date] = day
        except TypeError, ValueError:
            repair_required = True
    return days, repair_required


def _validate_usage_day(
    date: str, value: Any, *, stored: bool = False
) -> dict[str, Any]:
    if not is_usage_day_key(date):
        raise ValueError("daily usage date is invalid")
    expected = _empty_day(date)
    if not isinstance(value, dict) or not value:
        raise ValueError("daily usage record is invalid")
    if _RUN_ATTRIBUTION_COUNTERS.isdisjoint(value):
        # Legacy run details lack the local day assigned at completion.
        value = {
            **value,
            "run_total_tokens": 0,
            "run_request_count": 0,
            "unattributed_run_count": value.get("run_count", 0),
        }
    elif not _RUN_ATTRIBUTION_COUNTERS.issubset(value):
        raise ValueError("daily usage attribution is incomplete")
    if stored:
        value = {**expected, **value}
    if set(value) != set(expected):
        raise ValueError("daily usage record is invalid")
    if value.get("date") != date:
        raise ValueError("daily usage date does not match its key")
    counter_keys = {
        key
        for key, default in expected.items()
        if isinstance(default, int) and not isinstance(default, bool)
    }
    if (
        value.get("unattributed_run_count")
        and value["average_tokens_per_completed_run"] is None
    ):
        counter_keys.discard("average_tokens_per_completed_run")
    _validate_counter_mapping(value, counter_keys)
    _validate_outcome_counts(value, "api_request_count", "request")
    _validate_outcome_counts(value, "run_count", "run")
    if value["web_search_run_count"] > value["run_count"]:
        raise ValueError("daily usage web search runs exceed completed runs")
    if value["unattributed_run_count"] > value["run_count"]:
        raise ValueError("daily usage attribution exceeds completed runs")
    for key in (
        "average_requests_per_completed_run",
        "average_duration_ms_per_completed_run",
    ):
        amount = value[key]
        if (
            key == "average_requests_per_completed_run"
            and amount is None
            and value["unattributed_run_count"]
        ):
            continue
        if (
            not isinstance(amount, int | float)
            or isinstance(amount, bool)
            or amount < 0
            or (isinstance(amount, float) and not isfinite(amount))
            or (isinstance(amount, int) and not is_usage_count(amount))
        ):
            raise ValueError(f"daily usage value {key} is invalid")
    result = dict(value)
    _calculate_averages(result)
    for key in ("provider_breakdown", "model_breakdown", "api_mode_breakdown"):
        result[key] = _validate_breakdown(value[key], key)
    return result


def _usage_request_from_backup(raw: Any, target_agent_id: str) -> UsageRequest:
    return _usage_request_from_record(
        {**raw, "agent_subentry_id": target_agent_id} if isinstance(raw, dict) else raw
    )


def _decode_usage_detail_store(
    loaded_details: Any,
) -> tuple[list[UsageRequest], list[UsageRun], bool, bool, bool]:
    """Validate disk details identically during initialization and recovery."""
    details_need_repair = False
    staged_requests: list[UsageRequest] = []
    staged_runs: list[UsageRun] = []
    request_ids: set[str] = set()
    run_ids: set[str] = set()
    discarded_run_ids: set[str] = set()
    inline_run_dates = False
    detail_data = loaded_details if loaded_details is not None else {}
    if not isinstance(detail_data, dict):
        details_need_repair = True
        detail_data = {}
    requests = detail_data.get("requests")
    recognized = bool(
        detail_data.keys() & {"requests", "runs"}
    ) and detail_data.keys() <= {"requests", "runs", _RUN_ACCOUNTING_DATES}
    details_need_repair |= loaded_details is not None and not recognized
    details_need_repair |= "requests" in detail_data and not isinstance(requests, list)
    for raw in requests if isinstance(requests, list) else []:
        try:
            record = _usage_request_from_record(raw)
            if record.request_id not in request_ids:
                staged_requests.append(record)
                request_ids.add(record.request_id)
            else:
                details_need_repair = True
        except TypeError, ValueError:
            details_need_repair = True
            continue
    runs = detail_data.get("runs")
    details_need_repair |= "runs" in detail_data and not isinstance(runs, list)
    for raw in runs if isinstance(runs, list) else []:
        try:
            record_run = _usage_run_from_record(raw)
            if record_run.run_id not in run_ids:
                staged_runs.append(record_run)
                run_ids.add(record_run.run_id)
                inline_run_dates |= "accounting_date" in raw
            else:
                details_need_repair = True
        except TypeError, ValueError:
            details_need_repair = True
            if (
                isinstance(raw, dict)
                and isinstance(raw_id := raw.get("run_id"), str)
                and raw_id
            ):
                discarded_run_ids.add(raw_id)
    valid_run_dates = _restore_stored_run_dates(
        staged_runs,
        run_ids,
        detail_data.get(_RUN_ACCOUNTING_DATES, {}),
        discarded_run_ids=discarded_run_ids,
    )
    details_need_repair |= not valid_run_dates
    detail_records_repairable = (
        recognized
        and ("requests" not in detail_data or isinstance(requests, list))
        and ("runs" not in detail_data or isinstance(runs, list))
        and valid_run_dates
    )

    return (
        staged_requests,
        staged_runs,
        details_need_repair,
        detail_records_repairable,
        inline_run_dates,
    )


def _usage_request_from_record(raw: Any) -> UsageRequest:
    if not isinstance(raw, dict):
        raise ValueError("usage request must be an object")
    try:
        request = UsageRequest(**raw)
    except TypeError as err:
        raise ValueError("usage request is invalid") from err
    string_values = (
        request.request_id,
        request.timestamp,
        request.agent_subentry_id,
        request.provider,
        request.model,
        request.api_mode,
        request.request_stage,
    )
    counter_keys = {
        "duration_ms",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
        "tool_calls_requested",
    }
    if (
        not all(isinstance(value, str) for value in string_values)
        or not request.request_id
        or (
            request.run_id is not None
            and (not isinstance(request.run_id, str) or not request.run_id)
        )
        or not isinstance(request.successful, bool)
        or not isinstance(request.web_search_used, bool)
        or (request.error_type is not None and not isinstance(request.error_type, str))
        or _parse_time(request.timestamp) == datetime.min.replace(tzinfo=dt_util.UTC)
    ):
        raise ValueError("usage request metadata is invalid")
    _validate_counter_mapping(
        {key: getattr(request, key) for key in counter_keys}, counter_keys
    )
    request.details = _validate_breakdown(request.details, "usage request details")
    return request


def _usage_run_from_backup(raw: Any, target_agent_id: str) -> UsageRun:
    return _usage_run_from_record(
        {**raw, "agent_subentry_id": target_agent_id} if isinstance(raw, dict) else raw
    )


def _usage_run_from_record(raw: Any) -> UsageRun:
    if not isinstance(raw, dict):
        raise ValueError("usage run must be an object")
    try:
        run = UsageRun(**raw)
    except TypeError as err:
        raise ValueError("usage run is invalid") from err
    counter_keys = {
        "duration_ms",
        "request_count",
        "successful_request_count",
        "failed_request_count",
        "tool_call_count",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
    }
    if (
        not isinstance(run.run_id, str)
        or not run.run_id
        or not isinstance(run.started_at, str)
        or (run.completed_at is not None and not isinstance(run.completed_at, str))
        or not isinstance(run.agent_subentry_id, str)
        or (
            run.home_assistant_conversation_id is not None
            and not isinstance(run.home_assistant_conversation_id, str)
        )
        or (
            run.source_device_id is not None
            and not isinstance(run.source_device_id, str)
        )
        or not isinstance(run.successful, bool)
        or not isinstance(run.web_search_used, bool)
        or (run.error_type is not None and not isinstance(run.error_type, str))
        or not all(
            isinstance(item, str)
            for collection in (run.models, run.providers, run.api_modes)
            if isinstance(collection, list)
            for item in collection
        )
        or not all(
            isinstance(collection, list)
            for collection in (run.models, run.providers, run.api_modes)
        )
        or _parse_time(run.started_at) == datetime.min.replace(tzinfo=dt_util.UTC)
        or (
            run.completed_at is not None
            and _parse_time(run.completed_at)
            == datetime.min.replace(tzinfo=dt_util.UTC)
        )
    ):
        raise ValueError("usage run metadata is invalid")
    if run.accounting_date is not None:
        _validate_run_accounting_date(run.accounting_date, run.completed_at)
    if run.completed_at is None:
        raise ValueError("historical usage run requires a completed timestamp")
    counts = {key: getattr(run, key) for key in counter_keys}
    _validate_counter_mapping(counts, counter_keys)
    _validate_outcome_counts(counts, "request_count", "request")
    return run


def _validate_run_accounting_date(day: str, completed_at: str | None) -> None:
    if completed_at is None:
        raise ValueError("usage run accounting date requires a completed timestamp")
    try:
        recorded_day = calendar_date.fromisoformat(day)
        utc_day = dt_util.as_utc(_parse_time(completed_at)).date()
    except (OverflowError, TypeError, ValueError) as err:
        raise ValueError("usage run accounting date is invalid") from err
    if recorded_day.isoformat() != day or abs((recorded_day - utc_day).days) > 1:
        raise ValueError("usage run accounting date is invalid")


def _restore_stored_run_dates(
    runs: list[UsageRun],
    run_ids: set[str],
    stored_dates: Any,
    *,
    discarded_run_ids: set[str],
) -> bool:
    """Apply valid metadata while keeping readable runs when metadata needs repair."""
    if not isinstance(stored_dates, dict):
        return False
    if not stored_dates:
        return True
    valid = True
    for run_id in stored_dates.keys() - run_ids:
        # An identifiable damaged row owns its date entry. It cannot be
        # restored, but a well-formed date can be cleared with the row.
        day = stored_dates[run_id]
        if run_id not in discarded_run_ids:
            valid = False
            continue
        try:
            valid &= calendar_date.fromisoformat(day).isoformat() == day
        except TypeError, ValueError:
            valid = False
    for run in runs:
        if run.run_id not in stored_dates:
            continue
        day = stored_dates[run.run_id]
        if run.accounting_date not in (None, day):
            valid = False
            continue
        try:
            _validate_run_accounting_date(day, run.completed_at)
        except ValueError:
            valid = False
            continue
        run.accounting_date = day
    return valid


def _empty_day(date: str) -> dict[str, Any]:
    return {
        "date": date,
        "run_count": 0,
        "successful_run_count": 0,
        "failed_run_count": 0,
        "api_request_count": 0,
        "successful_request_count": 0,
        "failed_request_count": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_input_tokens": 0,
        "reasoning_tokens": 0,
        "tool_call_count": 0,
        "web_search_run_count": 0,
        "total_run_duration_ms": 0,
        "run_total_tokens": 0,
        "run_request_count": 0,
        "unattributed_run_count": 0,
        "average_tokens_per_completed_run": 0,
        "average_requests_per_completed_run": 0.0,
        "average_duration_ms_per_completed_run": 0.0,
        "provider_breakdown": {},
        "model_breakdown": {},
        "api_mode_breakdown": {},
    }


def _add_request_to_day(
    day: dict[str, Any],
    *,
    successful: bool,
    usage: RequestUsage,
    provider: str,
    model: str,
    api_mode: str,
) -> None:
    day["api_request_count"] = add_usage_counts(day["api_request_count"], 1)
    day["successful_request_count"] = add_usage_counts(
        day["successful_request_count"], int(successful)
    )
    day["failed_request_count"] = add_usage_counts(
        day["failed_request_count"], int(not successful)
    )
    for key in _TOKEN_FIELDS:
        day[key] = add_usage_counts(day[key], getattr(usage, key))
    for key, value in (
        ("provider_breakdown", provider),
        ("model_breakdown", model),
        ("api_mode_breakdown", api_mode),
    ):
        if value:
            day[key][value] = add_usage_counts(
                day[key].get(value, 0), usage.total_tokens
            )


def _add_run_to_day(day: dict[str, Any], run: UsageRun) -> None:
    for key, increment in (
        ("run_total_tokens", run.total_tokens),
        ("run_request_count", run.request_count),
        ("run_count", 1),
        ("successful_run_count", int(run.successful)),
        ("failed_run_count", int(not run.successful)),
        ("tool_call_count", run.tool_call_count),
        ("web_search_run_count", int(run.web_search_used)),
        ("total_run_duration_ms", run.duration_ms),
    ):
        day[key] = add_usage_counts(day[key], increment)
    _calculate_averages(day)


def _merge_day(target: dict[str, Any], source: dict[str, Any]) -> None:
    for key, value in source.items():
        if isinstance(value, dict):
            bucket = target.setdefault(key, {})
            for name, amount in value.items():
                bucket[name] = add_usage_counts(bucket.get(name, 0), amount)
        elif key not in {
            "date",
            "average_tokens_per_completed_run",
            "average_requests_per_completed_run",
            "average_duration_ms_per_completed_run",
        } and isinstance(value, int):
            target[key] = add_usage_counts(target[key], value)


def _rounded_token_average(total: int, count: int) -> int:
    # Round ties to even without a float that can round MAX up to 2**64.
    quotient, remainder = divmod(total, count)
    return quotient + int(
        2 * remainder > count or (2 * remainder == count and quotient % 2)
    )


def _calculate_averages(day: dict[str, Any]) -> None:
    count = day["run_count"]
    if count:
        if day["unattributed_run_count"]:
            day["average_tokens_per_completed_run"] = None
            day["average_requests_per_completed_run"] = None
        else:
            day["average_tokens_per_completed_run"] = _rounded_token_average(
                day["run_total_tokens"], count
            )
            day["average_requests_per_completed_run"] = round(
                day["run_request_count"] / count, 2
            )
        day["average_duration_ms_per_completed_run"] = round(
            day["total_run_duration_ms"] / count, 2
        )
    else:
        day["average_tokens_per_completed_run"] = 0
        day["average_requests_per_completed_run"] = 0.0
        day["average_duration_ms_per_completed_run"] = 0.0


def _local_day_key(timestamp: datetime) -> str:
    """Return the Home Assistant local calendar date for an event timestamp."""
    return dt_util.as_local(timestamp).date().isoformat()


def is_usage_day_key(value: object) -> TypeGuard[str]:
    """Recognize the canonical calendar date shared by storage and management."""
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return calendar_date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _parse_time(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except TypeError, ValueError:
        return datetime.min.replace(tzinfo=dt_util.UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt_util.UTC)


def _detail_cutoff(now: datetime, days: int) -> datetime:
    earliest = datetime.min.replace(tzinfo=now.tzinfo)
    return (
        earliest if days > (now - earliest).days else now - timedelta(days=max(0, days))
    )


def _legacy_run_in_period(run: UsageRun, start_date: str, end_date: str) -> bool | None:
    """Determine membership only if every possible original local day agrees."""
    if run.completed_at is None:
        return None
    try:
        utc_day = dt_util.as_utc(_parse_time(run.completed_at)).date()
        earliest = (utc_day - timedelta(days=1)).isoformat()
        latest = (utc_day + timedelta(days=1)).isoformat()
    except OverflowError:
        return None
    if end_date < earliest or start_date > latest:
        return False
    return True if start_date <= earliest and latest <= end_date else None


def _count_local_runs(
    runs: list[UsageRun],
    size: int,
    start_date: str,
    end_date: str,
    cutoff: datetime | None,
) -> tuple[int | None, datetime | None]:
    count = 0
    earliest = None
    for run in islice(runs, size):
        if run.request_count != 0:
            continue
        if cutoff is not None:
            started = _parse_time(run.started_at)
            if started < cutoff:
                continue
            if earliest is None or started < earliest:
                earliest = started
        if run.accounting_date is not None:
            count += start_date <= run.accounting_date <= end_date
        else:
            in_period = _legacy_run_in_period(run, start_date, end_date)
            if in_period is None:
                return None, earliest
            count += in_period
    return count, earliest


def retained_usage_details(
    requests: list[UsageRequest],
    runs: list[UsageRun],
    *,
    request_days: int | None,
    run_days: int | None,
    now: datetime | None = None,
) -> tuple[list[UsageRequest], list[UsageRun], dict[str, int]]:
    """Project the same retained details for restore review and storage."""
    now = dt_util.utcnow() if now is None else now
    request_cutoff = _detail_cutoff(now, request_days or 0)
    run_cutoff = _detail_cutoff(now, run_days or 0)
    retained_requests = [
        item
        for item in requests
        if request_days is None
        or (request_days > 0 and _parse_time(item.timestamp) >= request_cutoff)
    ]
    retained_runs = [
        item
        for item in runs
        if run_days is None
        or (run_days > 0 and _parse_time(item.started_at) >= run_cutoff)
    ]
    return (
        retained_requests,
        retained_runs,
        {
            "deleted_requests": len(requests) - len(retained_requests),
            "deleted_runs": len(runs) - len(retained_runs),
        },
    )


def _register_usage_maintenance(hass: HomeAssistant, manager: UsageManager) -> None:
    """Keep detail expiry independent from run completion."""
    if manager._shutdown_registered:
        return

    async def prune(_now: datetime) -> None:
        await manager._async_prune_usage_if_due()

    async def stop(event: Any) -> None:
        # HA removes a one-shot listener before invoking its coroutine. Release
        # our handle so shutdown only cancels callbacks that are still owned.
        manager._cancel_stop = None
        await manager.async_shutdown(event)

    manager._cancel_retention = async_track_time_interval(
        hass, prune, timedelta(days=1)
    )
    manager._cancel_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
    manager._shutdown_registered = True


def _saved_retention(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> dict[str, int | None]:
    """Resolve authoritative policy before any caller loads durable detail."""
    entry = hass.config_entries.async_get_entry(entry_id)
    subentry = entry.subentries.get(subentry_id) if entry is not None else None
    return usage_retention_policy(subentry.data if subentry is not None else {})


def usage_retention_policy(options: Mapping[str, Any]) -> dict[str, int | None]:
    """Read retention consistently for durable, volatile and platform consumers."""
    from .agent_config import effective_usage_retention

    retention = effective_usage_retention(options)
    return {
        "request_retention_days": retention[CONF_USAGE_REQUEST_RETENTION_DAYS],
        "run_retention_days": retention[CONF_USAGE_RUN_RETENTION_DAYS],
    }


def _durable_usage_stores(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> tuple[_UsageStore, _UsageStore, _UsageStore]:
    """Construct the same correctly bound native stores for load and recovery."""
    prefix = f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}"
    return (
        _UsageStore(hass, 1, prefix, atomic_writes=True).bind_agent(
            entry_id, subentry_id
        ),
        _UsageStore(
            hass, STORAGE_VERSION, f"{prefix}.daily", atomic_writes=True
        ).bind_agent(entry_id, subentry_id),
        _UsageStore(
            hass,
            STORAGE_VERSION,
            f"{prefix}.details",
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        ).bind_agent(entry_id, subentry_id),
    )


async def async_verify_rejected_usage_stores(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Recheck only native handles already rejected during this process's recovery."""
    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    if not gate.owns_exclusive() or not gate.recovery_required:
        raise RuntimeError("Usage recovery requires exclusive quarantined maintenance")
    gate.require_available()
    manager = hass.data.get(_USAGE_MANAGERS, {}).get((entry_id, subentry_id))
    if manager is not None:
        for store in (
            manager._storage,
            manager._daily_storage,
            manager._detail_storage,
        ):
            if isinstance(store, _UsageStore):
                store._require_supported_version()
                if store.rejected_payload:
                    await store.async_load()


async def async_stage_usage_journal_recovery(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    totals: UsageTotals,
    daily: dict[str, dict[str, Any]],
    requests: list[UsageRequest],
    runs: list[UsageRun],
) -> None:
    """Bootstrap native Usage stores only from a validated full-agent journal."""
    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    if not gate.owns_exclusive() or not gate.recovery_required:
        raise RuntimeError("Usage recovery requires exclusive quarantined maintenance")
    gate.require_available()

    def prepare() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        valid_totals, valid_daily, valid_requests, valid_runs = (
            UsageManager.validate_backup_data(
                {
                    "totals": asdict(totals),
                    "daily": daily,
                    **_serialize_usage_details(requests, runs),
                },
                subentry_id,
            )
        )
        mirror, aggregate = _serialize_usage_aggregate_snapshots(
            asdict(valid_totals), valid_daily
        )
        return (
            mirror,
            aggregate,
            _serialize_usage_detail_store(valid_requests, valid_runs),
        )

    mirror, aggregate, details = await asyncio.to_thread(prepare)
    totals_store, daily_store, detail_store = _durable_usage_stores(
        hass, entry_id, subentry_id
    )

    def check_versions() -> None:
        for store in (totals_store, daily_store, detail_store):
            require_supported_store_version(store)

    await asyncio.to_thread(check_versions)
    # The full-agent journal retains authority until every native write and the
    # ordinary reload succeed. Unlike the legacy mirror path, none may be ignored.
    await daily_store.async_save(aggregate)
    await totals_store.async_save(mirror)
    await detail_store.async_save(details)
    # Canonical daily aggregates can bypass a previously rejected legacy mirror
    # during normal initialization. Heal that handle only through a real read.
    await async_verify_rejected_usage_stores(hass, entry_id, subentry_id)


async def async_get_durable_usage(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> UsageManager:
    """Return the persistent Usage manager, propagating storage failures."""
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared(
        maintenance=True
    ):
        managers: dict[tuple[str, str], UsageManager] = hass.data.setdefault(
            _USAGE_MANAGERS, {}
        )
        key = (entry_id, subentry_id)
        manager = managers.get(key)
        if manager is None:
            totals_store, daily_store, detail_store = _durable_usage_stores(
                hass, entry_id, subentry_id
            )

            def read_retention() -> tuple[int | None, int | None]:
                policy = _saved_retention(hass, entry_id, subentry_id)
                return policy["request_retention_days"], policy["run_retention_days"]

            manager = UsageManager(
                totals_store,
                daily_store,
                detail_store,
                agent_subentry_id=subentry_id,
                read_retention=read_retention,
            )
            # Publish before the first await so every concurrent caller initializes and
            # retains the same authoritative manager instance.
            managers[key] = manager
        await manager.async_initialize()
        _register_usage_maintenance(hass, manager)
        return manager


async def async_apply_volatile_usage_retention(
    hass: HomeAssistant, entry_id: str, subentry_id: str, policy: dict[str, int | None]
) -> None:
    """Apply committed policy to any existing in-memory fallback."""
    fallback = hass.data.get(_VOLATILE_USAGE_MANAGERS, {}).get((entry_id, subentry_id))
    if fallback is not None:
        fallback.request_retention_days = policy["request_retention_days"]
        fallback.run_retention_days = policy["run_retention_days"]
        # Its storage deliberately has no persistence; prune existing memory even
        # when durable initialization or pruning still needs an explicit retry.
        await fallback.async_prune_details(save=False)


async def async_apply_usage_retention(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Apply committed policy to both accounting lifetimes, including fallback."""
    policy = _saved_retention(hass, entry_id, subentry_id)
    await async_apply_volatile_usage_retention(hass, entry_id, subentry_id, policy)
    durable = await async_get_durable_usage(hass, entry_id, subentry_id)
    policy = _saved_retention(hass, entry_id, subentry_id)
    durable.request_retention_days = policy["request_retention_days"]
    durable.run_retention_days = policy["run_retention_days"]
    try:
        await durable.async_prune_details()
    except Exception:
        # The configuration is already committed. Apply its current policy again
        # after cooldown even if the assistant remains idle.
        durable._last_prune_date = None
        durable._next_prune_retry = time.monotonic() + _USAGE_PRUNE_RETRY_SECONDS
        durable._schedule_prune_retry()
        raise


async def async_finish_usage_retention_write(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    *,
    updated_fields: Collection[str] | None,
) -> None:
    """Apply the committed policy after a patch or full configuration import.

    The writer supplies its destination and authored fields, even on a retry
    with no value changes. A full replacement uses None for updated_fields.
    Restore recovery enforces its own retention inside the transaction.
    """
    if updated_fields is not None and not (
        CONF_USAGE_REQUEST_RETENTION_DAYS in updated_fields
        or CONF_USAGE_RUN_RETENTION_DAYS in updated_fields
    ):
        return
    try:
        await async_settle_owned_operation(
            async_apply_usage_retention(hass, entry_id, subentry_id)
        )
    except Exception as err:
        raise mark_mutation_failure(
            HomeAssistantError(
                "Configuration saved, but Usage retention could not be applied; retry saving retention to finish deletion."
            ),
            "committed",
        ) from err


async def async_retry_unused_volatile_usage(hass: HomeAssistant, entry_id: str) -> None:
    """Retry storage on reload when switching managers cannot lose accounting."""
    fallbacks = hass.data.get(_VOLATILE_USAGE_MANAGERS, {})

    async def retry(key: tuple[str, str]) -> None:
        fallback = fallbacks.get(key)
        if (
            fallback is None
            or fallback.totals != UsageTotals()
            or fallback._active_runs
        ):
            return
        durable = await async_get_durable_usage(hass, *key)
        if durable.lifetime_available and durable.daily_available:
            fallbacks.pop(key)
            fallback.dispose_maintenance()

    for key in tuple(fallbacks):
        if key[0] != entry_id:
            continue
        gate = get_agent_maintenance_gate(hass, *key)
        try:
            await _async_run_exclusive_operation(gate, partial(retry, key))
        except Exception as err:
            log_handled_failure(
                _LOGGER,
                "Usage storage retry during entry setup did not replace the fallback",
                err,
                level=logging.DEBUG,
            )


async def async_get_usage(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> UsageManager:
    """Return the effective Usage manager without making telemetry startup fatal."""
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared(
        maintenance=True
    ):
        key = (entry_id, subentry_id)
        locks: dict[tuple[str, str], asyncio.Lock] = hass.data.setdefault(
            _USAGE_GETTER_LOCKS, {}
        )
        lock = locks.setdefault(key, asyncio.Lock())

        async with lock:
            fallbacks: dict[tuple[str, str], UsageManager] = hass.data.setdefault(
                _VOLATILE_USAGE_MANAGERS, {}
            )
            if fallback := fallbacks.get(key):
                return fallback

            try:
                return await async_get_durable_usage(hass, entry_id, subentry_id)
            except Exception as err:
                # The durable getter publishes before initialization so concurrent callers
                # converge on one manager. Discard a failed published instance before
                # installing the shared volatile fallback for this Home Assistant runtime.
                persistent_managers = hass.data.get(_USAGE_MANAGERS)
                if isinstance(persistent_managers, dict):
                    persistent_managers.pop(key, None)

                log_handled_failure(
                    _LOGGER,
                    f"Unable to initialize Usage storage entry={entry_id} assistant={subentry_id}; "
                    "continuing with volatile accounting in memory. Usage totals/history recorded "
                    "in this mode will be lost on Home Assistant restart; conversation remains available",
                    err,
                )
                retention = _saved_retention(hass, entry_id, subentry_id)
                manager = UsageManager(
                    _VolatileUsageStorage(),
                    _VolatileUsageStorage(),
                    _VolatileUsageStorage(),
                    agent_subentry_id=subentry_id,
                    request_retention_days=retention["request_retention_days"],
                    run_retention_days=retention["run_retention_days"],
                )
                await manager.async_initialize()
                fallbacks[key] = manager
                _register_usage_maintenance(hass, manager)
                return manager


def _serialize_usage_aggregate_snapshots(
    totals: dict[str, Any],
    daily: dict[str, dict[str, Any]],
    *,
    previous: dict[str, Any] | None = None,
    changed_dates: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Keep compatible rows and identify the shared baseline of both stores."""
    revision = uuid4().hex
    # 6.8.3 preserves positive token-detail counters on read and write. Its
    # diagnostics may show this marker inside details; current readers remove it.
    mirror = {
        **totals,
        _TOTALS_REVISION: revision,
        "details": {**totals["details"], f"{_MIRROR_DETAIL_PREFIX}{revision}": 1},
    }
    if previous is None:
        days: dict[str, Any] = {}
        attribution: dict[str, Any] = {}
        rows: Iterable[tuple[str, dict[str, Any]]] = daily.items()
    else:
        days = previous["days"].copy()
        attribution = previous.get(_DAILY_RUN_ATTRIBUTION, {}).copy()
        rows = ((date, daily[date]) for date in changed_dates)
    for date, daily_record in rows:
        day = dict(daily_record)
        for key in ("provider_breakdown", "model_breakdown", "api_mode_breakdown"):
            day[key] = dict(daily_record[key])
        counters = {key: day.pop(key) for key in _RUN_ATTRIBUTION_COUNTERS}
        if day["run_count"] or any(counters.values()):
            attribution[date] = counters
        elif previous is not None:
            attribution.pop(date, None)
        # 6.8.3 expects numeric daily averages and uses these broader totals.
        if day["average_tokens_per_completed_run"] is None:
            count = day["run_count"]
            day["average_tokens_per_completed_run"] = _rounded_token_average(
                day["total_tokens"], count
            )
            day["average_requests_per_completed_run"] = round(
                day["api_request_count"] / count, 2
            )
        days[date] = day
    payload = {"totals": totals, "days": days, _TOTALS_REVISION: revision}
    if attribution:
        payload[_DAILY_RUN_ATTRIBUTION] = attribution
    return mirror, payload


def _serialize_usage_details(
    requests: list[UsageRequest], runs: list[UsageRun]
) -> dict[str, Any]:
    """Convert stable completed records without occupying the HA event loop."""
    return {
        "requests": [
            {
                **usage_request_fields(request),
                "details": dict(request.details),
            }
            for request in requests
        ],
        "runs": [usage_run_fields(run) for run in runs],
    }


def usage_request_fields(request: UsageRequest) -> dict[str, Any]:
    """Project the request fields shared by storage and bounded management reads."""
    return {key: getattr(request, key) for key in _REQUEST_SCALARS}


def usage_run_fields(run: UsageRun) -> dict[str, Any]:
    """Project a completed run with independent copies of its value lists."""
    return {
        **{key: getattr(run, key) for key in _RUN_SCALARS},
        "models": list(run.models),
        "providers": list(run.providers),
        "api_modes": list(run.api_modes),
    }


def _serialize_usage_detail_store(
    requests: list[UsageRequest], runs: list[UsageRun]
) -> dict[str, Any]:
    """Keep on-disk run rows readable by releases that reject extra run fields."""
    details = _serialize_usage_details(requests, runs)
    dates = {}
    for row in details["runs"]:
        day = row.pop("accounting_date")
        if day is not None:
            dates[row["run_id"]] = day
    if dates:
        details[_RUN_ACCOUNTING_DATES] = dates
    return details
