"""Durable scheduling for delayed configured Function Tools."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextvars import Context as TaskContext
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
from inspect import isawaitable
import json
import logging
import re
import time
from typing import Any, Final, Literal, TypeIs, cast
from uuid import uuid4

import voluptuous as vol

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import (
    DATA_EXPOSED_ENTITIES,
    async_should_expose,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, CoreState, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError
from homeassistant.helpers import config_validation as cv, entity_registry as er, llm
from homeassistant.util import dt as dt_util

from .action_timing import ActionTiming, ActionTimingError, check_exact_admission
from .agent_config import function_tool_enabled
from .agent_maintenance import AgentRestoreRecoveryRequired, get_agent_maintenance_gate
from .const import DOMAIN
from .delayed_authorization import bind_delayed_origin
from .exceptions import EffectOutcomeUnknown, EffectReplayBlocked
from .execution_outcomes import ExecutionAttempt, execution_attempt
from .function_tool_quarantine import (
    _runtime_configured_function_tools as configured_function_tools_from_data,
)
from .function_tool_resolution import (
    current_configuration_data,
    latest_function_tool_for_execution,
)
from .function_yaml import dump_authored_function_configuration
from .ha_actions import ActionTargetCheck
from .ha_permissions import (
    bind_active_ha_context,
    filter_entities_for_active_user,
    get_active_ha_context,
    require_active_ha_context,
    require_user_control_permission,
)
from .ha_tool_result_compat import tool_result_has_execution_error
from .helpers import get_exposed_entities
from .model_tool_results import local_function_results
from .mutation_outcomes import mark_mutation_failure, mutation_failure
from .native_action_plan import (
    NativeActionPlan,
    PreparedNativePlan,
    async_authorize_prepared_action,
    require_current_action,
)
from .operation_settlement import async_wait_owned_cleanup
from .operational_errors import (
    StorageSerializationFailure,
    failure_causes,
    log_handled_failure,
)
from .persistence_hardening import (
    _async_repair_private_store_mode,
    _async_settle_transactional_save,
)
from .read_only import READ_ONLY_DENIAL, read_only_enabled
from .record_timestamps import parse_datetime
from .request_origin import (
    bind_request_satellite,
    get_request_satellite,
    satellite_registry_identity,
)
from .scheduled_action_summary import (
    describe_native_action,
    describe_native_plan,
    present_entities,
)
from .strict_store import PropagatingWriteStore, _async_settle_store_io

_LOGGER = logging.getLogger(__name__)

DATA_DELAYED_TOOL_MANAGER = "delayed_tool_manager"
_DATA_DELAYED_STORE_LOCK = "delayed_tool_store_lock"
DELAYED_TOOL_STORAGE_VERSION = 2
DELAYED_TOOL_STORAGE_KEY = f"{DOMAIN}.delayed_tools"
MAX_DELAYED_CALLS = 256
MAX_DELAYED_CALLS_PER_AGENT = 32
MAX_DELAYED_ARGUMENT_BYTES = 16384
_AGENT_RETRY_SECONDS = 30
_CLOCK_RECHECK_SECONDS = 30
_DEFAULT_GRACE_SECONDS = 15 * 60
_MAX_AGENT_RETRIES = 10
_MAX_UNEXPECTED_DUE_FAILURES = 3
_STORAGE_RECOVERY_DELAYS = (1, 5, 30)
_STOP_SETTLEMENT_SECONDS = 5
_LONG_EXECUTION_SECONDS = 5 * 60
_PENDING: Final = "pending"
_EXECUTING: Final = "executing"
type _StoredStatus = Literal["pending", "executing"]
type _Unclaimed = Literal["retry", "finished"]
type _ClaimResult = Literal["claimed"] | _Unclaimed
_DELAYED_EXECUTION_MARKER = "_extended_openai_delayed_execution"
_ACTION_ID = re.compile(r"(?:[0-9a-f]{32}|legacy_[0-9a-f]{64})")
_TOOL_LABEL = re.compile(r"[A-Za-z0-9_-]{1,64}")
_DELAY_UNITS = {"days", "hours", "minutes", "seconds", "milliseconds"}

type QueueAuthorization = Callable[[], bool | Awaitable[bool]]


async def _async_queue_authorized(authorized: QueueAuthorization | None) -> bool:
    """Run the caller's lock-free policy check while the queue lock is held."""
    if authorized is None:
        return True
    result = authorized()
    return await result if isawaitable(result) else result


async def _async_origin_is_active(
    hass: HomeAssistant, user_id: str | None, control_targets: set[str] | None = None
) -> bool:
    if user_id is None:
        return True
    user = await hass.auth.async_get_user(user_id)
    if user is None or user.is_active is not True:
        return False
    if control_targets is not None:
        require_user_control_permission(user, control_targets)
    return True


@dataclass(frozen=True, slots=True)
class ScheduledActionOwner:
    """Trusted request identity for one assistant's queue."""

    entry_id: str
    subentry_id: str
    user_id: str | None = None
    device_id: str | None = None
    satellite_id: str | None = None
    administrator: bool = False
    satellite_identity: tuple[str, str] | None = None

    def allows(self, record: DelayedToolCall) -> bool:
        if (self.entry_id, self.subentry_id) != (record.entry_id, record.subentry_id):
            return False
        if self.administrator:
            return True
        if self.user_id or record.user_id is not None:
            return bool(self.user_id) and self.user_id == record.user_id
        if record.satellite_identity is not None:
            return self.satellite_identity == record.satellite_identity
        # Legacy jobs cannot prove a rename. Reject known device mismatches even
        # when HA currently assigns the same entity ID to the new device.
        if record.satellite_id and self.satellite_id:
            return record.satellite_id == self.satellite_id and (
                not record.device_id or record.device_id == self.device_id
            )
        return (
            not record.satellite_id
            and bool(self.device_id)
            and record.device_id == self.device_id
        )


def _public_action_id(call_id: str) -> str:
    if len(call_id) == 32 and _ACTION_ID.fullmatch(call_id):
        return call_id
    # Historical stores accepted arbitrary strings. Keep them manageable without
    # echoing stored text or rewriting the queue's identifiers.
    return (
        "legacy_" + hashlib.sha256(call_id.encode("utf-8", "surrogatepass")).hexdigest()
    )


def scheduled_action_reference(call_id: str) -> str:
    """Return a short reference safe to speak, display and log."""
    return _public_action_id(call_id).removeprefix("legacy_")[:12]


def scheduled_action_local_time(
    hass: HomeAssistant, value: str, *, time_zone: str | None = None
) -> str | None:
    """Project UTC into HA's timezone without losing the offset in a DST fold."""
    instant = _parse_scheduled_utc(value)
    zone = dt_util.get_time_zone(
        time_zone if time_zone is not None else hass.config.time_zone
    )
    if instant is None or zone is None:
        return None
    try:
        return instant.astimezone(zone).isoformat()
    except OverflowError:
        return None


def _execution_outcome(
    attempt: ExecutionAttempt | None, result: Any, error: BaseException | None
) -> Literal["successful", "partial", "rejected", "indeterminate"]:
    """Classify the detached invocation using owned receipts and failure markers."""
    if isinstance(error, (EffectOutcomeUnknown, asyncio.CancelledError)):
        return "indeterminate"
    receipts = attempt.receipts if attempt is not None else ()
    outcomes = {receipt.outcome for receipt in receipts}
    if "uncertain" in outcomes:
        return "indeterminate"
    marked_failure = (
        attempt is not None and attempt.producer_failed is True
    ) or tool_result_has_execution_error(result)
    if marked_failure or error is not None or "rejected" in outcomes:
        if "completed" in outcomes:
            return "partial"
        if (
            marked_failure
            or "rejected" in outcomes
            or isinstance(error, HomeAssistantError)
        ):
            return "rejected"
        return "indeterminate"
    return "successful"


def valid_scheduled_action_id(value: Any) -> bool:
    """Accept only a complete ID returned by the scheduler."""
    return (
        isinstance(value, str)
        and len(value) <= 71
        and _ACTION_ID.fullmatch(value) is not None
    )


def delayed_tool_manager(hass: HomeAssistant) -> DelayedToolManager | None:
    """Get the existing scheduler without initiating recovery or startup."""
    manager = hass.data.get(DOMAIN, {}).get(DATA_DELAYED_TOOL_MANAGER)
    return manager if isinstance(manager, DelayedToolManager) else None


def require_empty_queue_for_read_only(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Protect existing commitments. The save holds the assistant's exclusive lease."""
    manager = delayed_tool_manager(hass)
    if manager is None or not manager.available:
        raise HomeAssistantError(
            "Cannot check Scheduled Actions. Wait until the queue is available "
            "before turning on Read-only assistant."
        )
    manager.require_no_pending_actions(entry_id, subentry_id)


class _DelayedQueueLimitError(HomeAssistantError):
    """A saved queue cannot safely be admitted to the scheduler."""


def _parse_scheduled_utc(value: str) -> datetime | None:
    """Validate an instant with the same time zone rules used for execution."""
    try:
        parsed = parse_datetime(value)
        return dt_util.as_utc(parsed) if parsed is not None else None
    except ValueError, OverflowError:
        return None


def _execution_grace_expired(expires_at: str | None, now: datetime) -> bool:
    if expires_at is None:
        return False
    expiry = _parse_scheduled_utc(expires_at)
    return expiry is None or now >= expiry


def _scheduled_access_check(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    agent: Any,
    *,
    executing_tool: dict[str, Any] | None = None,
) -> Callable[[], None]:
    """Keep authority current through queue admission, claim and backend waits."""
    from .agent_configuration import current_agent_registration, owns_agent_registration
    from .guest_mode import can_reuse_request_policy

    registration = current_agent_registration(agent)
    configuration = current_configuration_data(agent)
    policy = getattr(agent, "_effective_guest_policy", None)
    admitted = policy() if callable(policy) else None
    guest_revoked = False

    def require_current_access() -> None:
        nonlocal guest_revoked
        if registration is not None or executing_tool is not None:
            entry = hass.config_entries.async_get_entry(entry_id)
            subentry = entry.subentries.get(subentry_id) if entry is not None else None
            if (
                entry is None
                or entry.disabled_by is not None
                or subentry is None
                or subentry.subentry_type != "conversation"
                or not owns_agent_registration(agent, registration)
                or (
                    registration is not None
                    and (
                        entry is not agent.entry
                        or not agent.ready_for_scheduled_actions
                    )
                )
            ):
                raise HomeAssistantError(
                    "Scheduled Action assistant is no longer available"
                )
            current = subentry.data
        else:
            current = current_configuration_data(agent)

        if read_only_enabled(current) or read_only_enabled(configuration):
            raise HomeAssistantError(READ_ONLY_DENIAL)

        # Admission requires the same snapshot. During a running workflow,
        # allow unrelated edits but revalidate the exact Function and its group.
        if current is not configuration and executing_tool is not None:
            latest_function_tool_for_execution(agent, executing_tool)
        # Avoid rebuilding every tool for each Script step in normal mode.
        # A later trusted disable must not expand an already refused workflow.
        if (
            callable(policy)
            and not guest_revoked
            and (
                registration is None
                or not can_reuse_request_policy(admitted, agent._guest_mode)
            )
        ):
            guest_revoked = policy() != admitted
        if guest_revoked or (current is not configuration and executing_tool is None):
            raise HomeAssistantError(
                "Function Tool configuration or access changed before the Scheduled Action "
                + ("was saved" if executing_tool is None else "finished")
            )

    return require_current_access


@dataclass(frozen=True, slots=True)
class DelayedExecutionContext:
    """The originating HA context and clock bounds of a claimed job."""

    _extended_openai_delayed_execution = True

    context: Context
    device_id: str | None
    function_type: str
    due_at: datetime
    expires_at: str | None
    native_plan: NativeActionPlan | None = None
    legacy_composite: bool = False
    require_current_access: Callable[[], None] = field(
        kw_only=True, repr=False, compare=False
    )

    def require_due(self) -> None:
        """Reject untimely work at a boundary after the claim was accepted."""
        now = dt_util.utcnow()
        if self.due_at > now or _execution_grace_expired(self.expires_at, now):
            raise HomeAssistantError("Scheduled Action is outside its execution window")

    async def async_require_active_origin(
        self, hass: HomeAssistant, control_targets: set[str] | None = None
    ) -> None:
        """Recheck the account and clock after asynchronous preparation."""
        await self.async_require_active_user(hass, control_targets)
        self.require_due()

    async def async_require_active_user(
        self, hass: HomeAssistant, control_targets: set[str] | None = None
    ) -> None:
        """Check authority without reinterpreting when a workflow starts."""
        if not await _async_origin_is_active(
            hass, self.context.user_id, control_targets
        ):
            raise HomeAssistantError(
                "Scheduled Action originating user is no longer active"
            )
        self.require_current_access()


type FunctionExecutionContext = llm.LLMContext | DelayedExecutionContext


def require_live_tool_context(
    context: FunctionExecutionContext | None,
) -> llm.LLMContext | None:
    """Never turn a claimed job into an anonymous or new conversation request."""
    if isinstance(context, DelayedExecutionContext):
        raise HomeAssistantError(
            "Scheduled Actions cannot initiate a live tool request"
        )
    return context


def _validate_argument_budget(arguments: dict[str, Any]) -> None:
    size = 0
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False).iterencode(
            arguments
        ):
            size += len(chunk.encode("utf-8"))
            if size > MAX_DELAYED_ARGUMENT_BYTES:
                raise _DelayedQueueLimitError(
                    f"Delayed Function Tool arguments exceed {MAX_DELAYED_ARGUMENT_BYTES} bytes"
                )
    except (ValueError, TypeError, RecursionError) as err:
        raise HomeAssistantError(
            "Delayed Function Tool arguments must be bounded JSON"
        ) from err


def _validate_call_capacity(
    records: dict[str, DelayedToolCall],
    entry_id: str | None = None,
    subentry_id: str | None = None,
) -> None:
    counts: dict[tuple[str, str], int] = {}
    for record in records.values():
        key = (record.entry_id, record.subentry_id)
        counts[key] = counts.get(key, 0) + 1
    if entry_id is not None:
        assert subentry_id is not None
        key = (entry_id, subentry_id)
        counts[key] = counts.get(key, 0) + 1
    if len(records) + (entry_id is not None) > MAX_DELAYED_CALLS or any(
        count > MAX_DELAYED_CALLS_PER_AGENT for count in counts.values()
    ):
        raise _DelayedQueueLimitError("Delayed Function Tool queue capacity reached")


def tool_definition_fingerprint(tool: dict[str, Any]) -> str:
    """Hash the persisted schema and implementation, excluding presentation/state."""
    source = deepcopy(tool)
    payload = {key: source[key] for key in ("spec", "function") if key in source}
    encoded = dump_authored_function_configuration(payload)
    # V1 omitted information about authored key types and order. Treat it as
    # unverifiable while keeping the queue's stored hash format readable.
    return hashlib.sha256(b"eoai-authored-tool-v2\0" + encoded.encode()).hexdigest()


def _is_stored_status(value: object) -> TypeIs[_StoredStatus]:
    return isinstance(value, str) and value in (_PENDING, _EXECUTING)


@dataclass(slots=True, frozen=True)
class DelayedToolCall:
    """Persisted delayed Function Tool invocation."""

    call_id: str
    entry_id: str
    subentry_id: str
    tool_name: str
    arguments: dict[str, Any]
    due_at: str
    created_at: str
    user_id: str | None = None
    device_id: str | None = None
    status: _StoredStatus = _PENDING
    retry_count: int = 0
    definition_fingerprint: str | None = None
    satellite_id: str | None = None
    satellite_identity: tuple[str, str] | None = None
    # Missing/null means eventual execution, including all pre-expiry jobs.
    expires_at: str | None = None
    native_plan: NativeActionPlan | None = None
    # Preserve absent legacy metadata on read/write, while newly scheduled
    # catch-up jobs explicitly persist null. This flag is never stored.
    _expiry_metadata_present: bool = field(default=True, repr=False, compare=False)

    def as_dict(self) -> dict[str, Any]:
        """Serialize the call for Home Assistant storage."""
        payload = asdict(self)
        payload.pop("_expiry_metadata_present")
        if self.native_plan is None:
            payload.pop("native_plan")
        else:
            payload["native_plan"] = self.native_plan.as_dict()
        if self.satellite_id is None:
            # Preserve legacy queue shape when there is no physical origin.
            payload.pop("satellite_id")
        if self.satellite_identity is None:
            payload.pop("satellite_identity")
        else:
            payload["satellite_identity"] = list(self.satellite_identity)
        if self.expires_at is None and not self._expiry_metadata_present:
            payload.pop("expires_at")
        return payload

    @classmethod
    def from_dict(cls, raw: Any) -> DelayedToolCall:
        """Validate and deserialize one stored call."""
        if not isinstance(raw, dict):
            raise ValueError("stored delayed call is not an object")
        required_strings = (
            "call_id",
            "entry_id",
            "subentry_id",
            "tool_name",
            "due_at",
            "created_at",
        )
        for key in required_strings:
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise ValueError(f"stored delayed call has invalid {key}")
        if not isinstance(raw.get("arguments"), dict):
            raise ValueError("stored delayed call has invalid arguments")
        _validate_argument_budget(raw["arguments"])
        if "native_plan" in raw:
            _validate_argument_budget(raw["native_plan"])
        status = raw.get("status", _PENDING)
        if not _is_stored_status(status):
            raise ValueError("stored delayed call has invalid status")
        retry_count = raw.get("retry_count", 0)
        if type(retry_count) is not int or retry_count < 0:
            raise ValueError("stored delayed call has invalid retry_count")
        due = _parse_scheduled_utc(raw["due_at"])
        if due is None:
            raise ValueError("stored delayed call has invalid due_at timestamp")
        if _parse_scheduled_utc(raw["created_at"]) is None:
            raise ValueError("stored delayed call has invalid created_at timestamp")
        user_id = raw.get("user_id")
        device_id = raw.get("device_id")
        satellite_id = raw.get("satellite_id")
        satellite_identity = raw.get("satellite_identity")
        expires_at = raw.get("expires_at")
        if expires_at is not None:
            if not isinstance(expires_at, str):
                raise ValueError("stored delayed call has invalid expires_at")
            expiry = _parse_scheduled_utc(expires_at)
            if expiry is None or expiry < due:
                raise ValueError("stored delayed call has invalid expires_at timestamp")
        fingerprint = raw.get("definition_fingerprint")
        if fingerprint is not None and (
            not isinstance(fingerprint, str)
            or len(fingerprint) != 64
            or any(char not in "0123456789abcdef" for char in fingerprint)
        ):
            raise ValueError("stored delayed call has invalid definition_fingerprint")
        if user_id is not None and not isinstance(user_id, str):
            raise ValueError("stored delayed call has invalid user_id")
        if device_id is not None and not isinstance(device_id, str):
            raise ValueError("stored delayed call has invalid device_id")
        if satellite_id is not None and not isinstance(satellite_id, str):
            raise ValueError("stored delayed call has invalid satellite_id")
        if satellite_identity is not None and (
            not isinstance(satellite_identity, (list, tuple))
            or len(satellite_identity) != 2
            or not all(isinstance(part, str) and part for part in satellite_identity)
        ):
            raise ValueError("stored delayed call has invalid satellite identity")
        return cls(
            call_id=raw["call_id"],
            entry_id=raw["entry_id"],
            subentry_id=raw["subentry_id"],
            tool_name=raw["tool_name"],
            arguments=deepcopy(raw["arguments"]),
            due_at=raw["due_at"],
            created_at=raw["created_at"],
            user_id=user_id,
            device_id=device_id,
            status=status,
            retry_count=retry_count,
            definition_fingerprint=fingerprint,
            satellite_id=satellite_id,
            satellite_identity=(
                (satellite_identity[0], satellite_identity[1])
                if satellite_identity is not None
                else None
            ),
            expires_at=expires_at,
            native_plan=NativeActionPlan.from_storage(raw["native_plan"], raw["due_at"])
            if "native_plan" in raw
            else None,
            _expiry_metadata_present="expires_at" in raw,
        )


def _record_definition_fingerprint(record: DelayedToolCall, definition: str) -> str:
    if record.native_plan is None:
        return definition
    # A missing or changed plan must not degrade to a legacy dispatch. Bind its
    # portable records to the saved execution identity as well as the live tool.
    identity = (
        definition,
        record.call_id,
        record.entry_id,
        record.subentry_id,
        record.user_id,
        record.device_id,
        record.satellite_id,
        record.satellite_identity,
        record.created_at,
        record.expires_at,
        record.arguments,
        record.native_plan.as_dict(),
    )
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _delay_as_timedelta(value: Any) -> timedelta:
    """Normalize the same time-period shapes accepted by Home Assistant scripts."""
    try:
        if isinstance(value, timedelta):
            explicit_zero = not value
        else:
            parts: Iterable[Any]
            if isinstance(value, dict):
                if not value or value.keys() - _DELAY_UNITS:
                    raise ValueError("unsupported time period units")
                parts = value.values()
            elif isinstance(value, str) and ":" in value:
                # HA validates the structure and interprets the leading sign.
                parts = value.lstrip("+-").split(":")
            else:
                parts = (value,)
            if any(
                not isinstance(part, (int, float, str)) or isinstance(part, bool)
                for part in parts
            ):
                raise ValueError("time period values must be numeric")
            numbers = [Decimal(str(part)) for part in parts]
            if not all(number.is_finite() for number in numbers):
                raise ValueError("time period values must be finite")
            explicit_zero = not any(numbers)
        delay = cast(timedelta, cv.time_period(value))
    except OverflowError as err:
        raise HomeAssistantError(
            "Invalid Function Tool delay: duration is too large"
        ) from err
    except TypeError, ValueError, InvalidOperation, vol.Invalid:
        raise HomeAssistantError(
            "Invalid Function Tool delay: expected a supported duration"
        ) from None
    if delay < timedelta(0):
        raise HomeAssistantError("Function Tool delay cannot be negative")
    if not delay and not explicit_zero:
        raise HomeAssistantError("Invalid Function Tool delay: duration rounds to zero")
    return delay


async def async_remove_stored_agent_calls(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Erase unloaded-agent arguments without arming any scheduled execution."""
    async with _delayed_store_lock(hass):
        # Setup may have published a manager while this deletion waited. Its
        # in-memory generation must participate in the same store transaction.
        manager = hass.data.get(DOMAIN, {}).get(DATA_DELAYED_TOOL_MANAGER)
        if isinstance(manager, DelayedToolManager):
            await manager._async_remove_agent_locked(entry_id, subentry_id)
        else:
            await _async_remove_stored_agent_calls_locked(
                hass, lambda parent, child: (parent, child) == (entry_id, subentry_id)
            )


async def async_prune_orphaned_delayed_calls(hass: HomeAssistant) -> None:
    """Remove records whose saved owner no longer exists, including disk-only jobs."""

    def deleted(entry_id: str, subentry_id: str) -> bool:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            return True
        if entry.domain != DOMAIN:
            return False
        return subentry_id not in entry.subentries

    async with _delayed_store_lock(hass):
        manager = delayed_tool_manager(hass)
        if manager is not None and manager._setup_complete and not manager._quarantined:
            await manager._async_remove_calls_locked(deleted)
        else:
            # A repaired disk generation may be cleaned without rearming its jobs.
            await _async_remove_stored_agent_calls_locked(hass, deleted)


def _delayed_store_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Serialize every owner of the shared delayed-call storage generation."""
    lock: asyncio.Lock = hass.data.setdefault(DOMAIN, {}).setdefault(
        _DATA_DELAYED_STORE_LOCK, asyncio.Lock()
    )
    return lock


async def _async_load_delayed_queue_store(
    store: PropagatingWriteStore,
) -> dict[str, Any] | None:
    try:
        return await _async_settle_store_io(store.async_load())
    except (KeyError, NotImplementedError) as err:
        # HA's Store can reject an invalid outer version or data envelope
        # before the queue has a chance to validate its own payload.
        raise ValueError("Persisted delayed Function Tool Store is malformed") from err


def _is_recoverable_storage_failure(error: BaseException) -> bool:
    """Recognize filesystem failures, including HA's native JSON read wrapper."""
    filesystem_error = error.__cause__ if type(error) is HomeAssistantError else error
    # A filesystem error can itself arise during corruption handling, e.g.
    # when HA cannot move an invalid JSON file out of the way.
    return isinstance(filesystem_error, OSError) and not any(
        isinstance(
            cause,
            (ValueError, UnsupportedStorageVersionError, StorageSerializationFailure),
        )
        for cause in failure_causes(error)
    )


class _ScheduledActionStore(PropagatingWriteStore):
    """Preserve malformed native queue envelopes for repair."""

    _null_payload_label = "Scheduled Actions"

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> Any:
        if old_major_version == 1 and old_data is not None:
            # V2 preserves all V1 records. V1 readers reject the newer envelope
            # rather than interpreting planned jobs with legacy authorization.
            if old_data != {}:
                if not isinstance(old_data, dict) or not isinstance(
                    calls := old_data.get("calls"), list
                ):
                    raise ValueError(
                        "Persisted delayed Function Tool queue is malformed"
                    )
                _require_unique_saved_call_ids(calls)
                if any(
                    isinstance(record, dict) and "native_plan" in record
                    for record in calls
                ):
                    raise ValueError(
                        "A native plan requires V2 Scheduled Action storage"
                    )
            return old_data
        return await super()._async_migrate_func(
            old_major_version, old_minor_version, old_data
        )


def _require_unique_saved_call_ids(raw_calls: list[Any]) -> None:
    """Reject an ambiguous generation before dropping any invalid records."""
    seen: set[str] = set()
    for raw in raw_calls:
        call_id = raw.get("call_id") if isinstance(raw, dict) else None
        if isinstance(call_id, str) and call_id:
            if call_id in seen:
                raise ValueError("Persisted Scheduled Action IDs are not unique")
            seen.add(call_id)


async def _async_remove_stored_agent_calls_locked(
    hass: HomeAssistant, remove: Callable[[str, str], bool]
) -> None:
    """Read and replace stored calls while retaining shared-store ownership."""
    store = _ScheduledActionStore(
        hass,
        DELAYED_TOOL_STORAGE_VERSION,
        DELAYED_TOOL_STORAGE_KEY,
        private=True,
        atomic_writes=True,
    )
    data = await _async_load_delayed_queue_store(store)
    if data is None or data == {}:
        return
    if not isinstance(data, dict) or not isinstance(data.get("calls"), list):
        raise ValueError("persisted delayed Function Tools are malformed")
    _require_unique_saved_call_ids(data["calls"])
    survivors = [
        raw
        for raw in data["calls"]
        if not (
            isinstance(raw, dict)
            and isinstance(parent := raw.get("entry_id"), str)
            and isinstance(child := raw.get("subentry_id"), str)
            and parent
            and child
            and remove(parent, child)
        )
    ]
    if len(survivors) != len(data["calls"]):
        await _async_settle_store_io(store.async_save({**data, "calls": survivors}))


class DelayedToolManager:
    """Persist, recover, and execute delayed configured Function Tools."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the scheduler."""
        self.hass = hass
        self._store = _ScheduledActionStore(
            hass,
            DELAYED_TOOL_STORAGE_VERSION,
            DELAYED_TOOL_STORAGE_KEY,
            private=True,
            atomic_writes=True,
        )
        self._records: dict[str, DelayedToolCall] = {}
        # Terminal decisions survive failed readbacks, clock changes and in-process
        # recovery. Only an acknowledged full-queue write releases this fence.
        self._cleanup: dict[str, DelayedToolCall] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._active_executions: dict[str, float] = {}
        self._rearmed_waiters: set[str] = set()
        self._invalidated_tasks: set[asyncio.Task[None]] = set()
        self._lock = _delayed_store_lock(hass)
        self._setup_lock = asyncio.Lock()
        self._remove_start: Callable[[], None] | None = None
        self._remove_stop: Callable[[], None] | None = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._runtime_invalidated = False
        self._started = False
        self._stopping = False
        self._setup_complete = False
        self._quarantined = False
        self._quarantine_reason: str | None = None

    def _needs_setup(self) -> bool:
        """Check current lifecycle flags each time a setup or recovery wait ends."""
        return not self._setup_complete and not self._stopping

    async def async_setup(self) -> None:
        """Load persisted calls and arm recovery once Home Assistant is running."""
        if not self._needs_setup():
            return
        async with self._setup_lock:
            if not self._needs_setup():
                return
            self._register_lifecycle()

            await self._async_wait_for_invalidated_workers()

            async with self._lock:
                if self._stopping:
                    return
                try:
                    await _async_repair_private_store_mode(self._store)
                    await self._async_load_locked()
                except _DelayedQueueLimitError as err:
                    # Valid but oversized queues retain the existing repair policy.
                    self._quarantine("saved queue exceeds its limits")
                    log_handled_failure(
                        _LOGGER,
                        "Scheduled Action queue exceeds its limits. Saved jobs are preserved. "
                        "Remove affected agents in Management or "
                        "reduce the saved queue while Home Assistant is stopped, "
                        "then restart Home Assistant to retry recovery",
                        err,
                        level=logging.ERROR,
                    )
                except (HomeAssistantError, OSError, ValueError, TypeError) as err:
                    if self._runtime_invalidated and _is_recoverable_storage_failure(
                        err
                    ):
                        log_handled_failure(
                            _LOGGER,
                            "Scheduled Action storage recovery could not be confirmed",
                            err,
                        )
                        return
                    # Do not interpret unreadable jobs as an empty queue or arm any
                    # previously saved work. A later setup call must not retry.
                    self._quarantine("saved storage is unreadable or malformed")
                    log_handled_failure(
                        _LOGGER,
                        "Scheduled Action storage needs repair. Repair the storage "
                        "while Home Assistant is stopped, then restart to retry",
                        err,
                        level=logging.ERROR,
                    )

    async def _async_wait_for_invalidated_workers(self) -> None:
        """Wait for the old generation without forwarding caller cancellation."""
        settling = tuple(self._invalidated_tasks)
        try:
            if settling:
                await asyncio.shield(asyncio.gather(*settling, return_exceptions=True))
        finally:
            self._invalidated_tasks.difference_update(
                task for task in settling if task.done()
            )

    def _quarantine(self, reason: str) -> None:
        self._records.clear()
        self._runtime_invalidated = False
        self._quarantined = True
        self._quarantine_reason = reason
        self._setup_complete = True

    async def _async_load_locked(self) -> None:
        """Publish startup recovery without overlapping another store owner."""
        raw_data = await _async_load_delayed_queue_store(self._store)
        if raw_data is None or raw_data == {}:
            raw_calls = []
        elif not isinstance(raw_data, dict) or not isinstance(
            raw_data.get("calls"), list
        ):
            raise ValueError("Persisted delayed Function Tool queue is malformed")
        else:
            raw_calls = raw_data["calls"]
        dirty = False
        _require_unique_saved_call_ids(raw_calls)
        recovered: dict[str, DelayedToolCall] = {}
        verify = self._runtime_invalidated
        if verify and len(raw_calls) > MAX_DELAYED_CALLS:
            raise _DelayedQueueLimitError(
                "Delayed Function Tool queue capacity reached"
            )
        for raw in raw_calls:
            try:
                record = DelayedToolCall.from_dict(raw)
            except ValueError as err:
                if verify:
                    raise
                dirty = True
                log_handled_failure(
                    _LOGGER, "Ignoring invalid persisted Scheduled Action", err
                )
                continue
            if record.call_id in self._cleanup:
                dirty = True
            elif record.status == _EXECUTING:
                # A previous process persisted the execution boundary before
                # invoking the tool. Replaying it could duplicate a side effect.
                dirty = True
                _LOGGER.warning(
                    "Scheduled Action %s outcome=indeterminate; interrupted before cleanup",
                    scheduled_action_reference(record.call_id),
                )
            if verify or (
                record.call_id not in self._cleanup and record.status != _EXECUTING
            ):
                recovered[record.call_id] = record
                _validate_call_capacity(recovered)

        # Never truncate durable work to fit the new limits or arm an oversized store.
        _validate_call_capacity(recovered)
        if verify:
            recovered = {
                call_id: record
                for call_id, record in recovered.items()
                if call_id not in self._cleanup and record.status == _PENDING
            }
        if dirty or self._cleanup or verify:
            # A readable generation can still reflect an unacknowledged rename.
            # Verify its durability before making any pending record executable.
            await _async_settle_store_io(
                self._store.async_save(self._storage_payload(recovered))
            )
            self._cleanup.clear()
        self._records = recovered
        self._rearmed_waiters.intersection_update(recovered)
        self._runtime_invalidated = False
        self._setup_complete = True
        if self.hass.state == CoreState.running:
            self._handle_started()

    async def async_schedule(
        self,
        entity: Any,
        tool_name: str,
        arguments: dict[str, Any],
        llm_context: llm.LLMContext | None,
        *,
        function_tool: dict[str, Any] | None = None,
        execution_delay: dict[str, Any] | timedelta | None = None,
        exposed_entities: list[dict[str, Any]] | None = None,
        action_timing: ActionTiming | None = None,
        native_plan: PreparedNativePlan | None = None,
    ) -> DelayedToolCall:
        """Persist a delayed call before exposing it as scheduled."""
        if read_only_enabled(current_configuration_data(entity)):
            raise HomeAssistantError(READ_ONLY_DENIAL)
        if self._quarantined:
            raise HomeAssistantError(
                "Delayed Function Tool scheduler is disabled because the "
                f"{self._quarantine_reason or 'saved queue is unavailable'}; "
                "repair the saved data and restart Home Assistant"
            )
        if not self._setup_complete or self._stopping:
            raise HomeAssistantError("Delayed Function Tool scheduler is unavailable")
        from .composite_scheduling import (
            PREPARED,
            composite_scheduling_mode,
            scheduled_native_implementation,
        )

        configured_tool = function_tool or {}
        contract = composite_scheduling_mode(configured_tool.get("function", {}))
        if contract == PREPARED and native_plan is None:
            raise HomeAssistantError("Prepared Composite has no validated native plan")
        exact_due_at = action_timing.due_at if action_timing is not None else None
        planned_due = (
            _parse_scheduled_utc(native_plan.plan.due_at)
            if native_plan is not None and native_plan.plan.due_at is not None
            else None
        )
        if native_plan is not None and planned_due is None:
            raise HomeAssistantError("A scheduled native plan must have a due time")

        def recheck_admission() -> None:
            if not self.available or self._stopping:
                raise HomeAssistantError(
                    "Delayed Function Tool scheduler is unavailable"
                )
            if action_timing is not None and action_timing.due_at is not None:
                check_exact_admission(
                    self.hass, action_timing.due_at, action_timing.time_zone
                )
            if native_plan is not None:
                assert planned_due is not None
                if planned_due <= dt_util.utcnow():
                    raise ActionTimingError(
                        "Scheduled Action due time passed before saving"
                    )
                for action in native_plan.actions:
                    require_current_action(self.hass, action)
            require_current_access()

        delay = (
            _delay_as_timedelta(
                execution_delay
                if execution_delay is not None
                else arguments.get("delay")
            )
            if exact_due_at is None
            else None
        )
        implementation = (function_tool or {}).get("function", {})
        native_name = (
            implementation.get("name")
            if implementation.get("type") == "native"
            else None
        )
        if native_name == "send_broadcast":
            from .broadcast_input import validate_native_broadcast

            validate_native_broadcast(arguments)
        now = dt_util.utcnow()
        catch_up = (function_tool or {}).get("delay_catch_up", False)
        if not isinstance(catch_up, bool):
            raise HomeAssistantError("Function Tool delay_catch_up must be a boolean")
        from .execution_outcomes import execution_operation

        require_current_access = _scheduled_access_check(
            self.hass, entity.entry.entry_id, entity.subentry.subentry_id, entity
        )
        async with self._lock:
            recheck_admission()
            # Unacknowledged writes can hide cleanup records from readback.
            # Bound that debt separately from the active execution queue.
            if (
                self._cleanup
                and len(self._cleanup) >= MAX_DELAYED_CALLS
                and not await self._async_cleanup_locked(next(iter(self._cleanup)))
            ):
                raise HomeAssistantError(
                    "Scheduled Action storage cleanup could not be confirmed"
                )
            available_records = {
                call_id: record
                for call_id, record in self._records.items()
                if call_id not in self._cleanup
                and (record.status != _EXECUTING or call_id in self._tasks)
            }
            _validate_call_capacity(
                available_records, entity.entry.entry_id, entity.subentry.subentry_id
            )
            _validate_argument_budget(arguments)
            timing_identity: dict[str, str | float]
            try:
                if delay is None:
                    assert exact_due_at is not None
                    due_at = planned_due or exact_due_at
                    timing_identity = {"due_at": due_at.isoformat()}
                else:
                    due_at = planned_due or now + delay
                    timing_identity = {"delay_seconds": delay.total_seconds()}
                expires_at = (
                    None
                    if catch_up
                    else due_at + timedelta(seconds=_DEFAULT_GRACE_SECONDS)
                )
            except OverflowError as err:
                if exact_due_at is not None:
                    raise ActionTimingError(
                        "local_time is outside the supported scheduling range"
                    ) from err
                raise HomeAssistantError(
                    "Function Tool delay exceeds the supported scheduling range"
                ) from err
            context = getattr(llm_context, "context", None) or get_active_ha_context()
            if native_name == "send_broadcast":
                context = (
                    get_active_ha_context() or context or require_active_ha_context()
                )
            admission_checks: list[ActionTargetCheck] = []
            if native_plan is not None:
                if (
                    function_tool is None
                    or scheduled_native_implementation(function_tool)
                    != native_plan.plan.implementation
                ):
                    raise HomeAssistantError("Scheduled native implementation changed")
                if getattr(context, "user_id", None) != native_plan.user_id:
                    raise HomeAssistantError(
                        "Scheduled Action caller changed after preparation"
                    )
                _validate_argument_budget(native_plan.plan.as_dict())
                exposed = (
                    get_exposed_entities(self.hass)
                    if exposed_entities is None
                    else exposed_entities
                )
                for action in native_plan.actions:
                    await async_authorize_prepared_action(
                        self.hass,
                        action,
                        context,
                        exposed,
                        admission_checks=admission_checks,
                    )
            elif native_name in (
                "execute_service",
                "execute_service_single",
            ):
                from .functions.native import NativeFunction

                await NativeFunction().async_authorize_scheduled_services(
                    self.hass,
                    arguments,
                    context,
                    exposed_entities,
                    admission_checks=admission_checks,
                    single=native_name == "execute_service_single",
                )
            satellite_id = get_request_satellite()
            record = DelayedToolCall(
                call_id=uuid4().hex,
                entry_id=entity.entry.entry_id,
                subentry_id=entity.subentry.subentry_id,
                tool_name=tool_name,
                arguments=deepcopy(arguments),
                due_at=due_at.isoformat(),
                expires_at=expires_at.isoformat() if expires_at is not None else None,
                created_at=now.isoformat(),
                user_id=getattr(context, "user_id", None),
                device_id=getattr(llm_context, "device_id", None),
                satellite_id=satellite_id,
                satellite_identity=satellite_registry_identity(self.hass, satellite_id),
                native_plan=native_plan.plan if native_plan is not None else None,
            )
            if function_tool is not None:
                definition = tool_definition_fingerprint(function_tool)
                record = replace(
                    record,
                    definition_fingerprint=_record_definition_fingerprint(
                        record, definition
                    ),
                )
            else:
                definition = None
            updated = {**available_records, record.call_id: record}

            owner = asyncio.current_task()

            async def async_admit_save() -> None:
                # The queue lock and even starting the owned writer can yield.
                # Refuse stale work before opening a persistence receipt.
                # Native scheduling requires concrete targets for every action.
                # Reuse one live caller lookup for the complete batch.
                targets = (
                    {key for ids, _ in admission_checks for key in ids}
                    if admission_checks
                    else None
                )
                if not await _async_origin_is_active(
                    self.hass, record.user_id, targets
                ):
                    raise HomeAssistantError(
                        "Scheduled Action caller is no longer active"
                    )
                # The writer settles independently once submitted. Cancellation
                # during authorization must not submit a new action, though.
                if owner is not None and owner.cancelling():
                    raise asyncio.CancelledError
                for _, recheck in admission_checks:
                    recheck()
                if contract is not None and due_at <= dt_util.utcnow():
                    raise ActionTimingError(
                        "Scheduled Action due time passed before saving"
                    )
                recheck_admission()

            with execution_operation(
                "delayed_job",
                {
                    "operation": "schedule",
                    "entry_id": record.entry_id,
                    "subentry_id": record.subentry_id,
                    "tool_name": tool_name,
                    "arguments": arguments,
                    **timing_identity,
                    "definition": definition,
                    "user_id": record.user_id,
                    "device_id": record.device_id,
                    "satellite_id": record.satellite_id,
                },
            ) as operation:
                try:
                    await self._async_save_durable_transition(
                        updated,
                        record.call_id,
                        admission_check=async_admit_save,
                    )
                except Exception as err:
                    outcome = mutation_failure(err)
                    if (
                        outcome is not None
                        and outcome.outcome == "uncertain"
                        and (
                            operation.receipt is not None
                            or self._records.get(record.call_id) == record
                        )
                    ):
                        raise EffectOutcomeUnknown() from None
                    if outcome is not None and outcome.outcome == "rejected":
                        raise mark_mutation_failure(
                            HomeAssistantError("Scheduled Action could not be saved"),
                            "rejected",
                        ) from err
                    raise
                finally:
                    # Visible pending state stays live even after an uncertain
                    # submission. Its due claim still needs a durable write.
                    if self._started and self._records.get(record.call_id) == record:
                        self._arm(record.call_id)
        return record

    @property
    def available(self) -> bool:
        """Whether management can inspect an authoritative queue generation."""
        return self._setup_complete and not self._quarantined

    def require_no_pending_actions(self, entry_id: str, subentry_id: str) -> None:
        """Check all callers' jobs without reading or disclosing their arguments."""
        owner = ScheduledActionOwner(entry_id, subentry_id, administrator=True)
        if any(
            record.status == _PENDING
            and owner.allows(record)
            and record.call_id not in self._cleanup
            for record in self._records.values()
        ):
            raise HomeAssistantError(
                "This assistant has pending actions. Review Scheduled Actions, "
                "then wait for them to finish or cancel them before turning on "
                "Read-only assistant."
            )

    async def async_list_scheduled_actions(
        self,
        owner: ScheduledActionOwner,
        *,
        authorized: QueueAuthorization | None = None,
    ) -> dict[str, Any]:
        """Return a bounded, safe view of this owner's pending actions."""
        async with self._lock:
            if not await _async_queue_authorized(authorized):
                return {"status": "denied"}
            now = dt_util.utcnow()
            health = (
                {"health": self._queue_health(owner, now)}
                if owner.administrator
                else {}
            )
            if not self.available:
                return {"status": "unavailable", **health}
            pending = [
                (due, record)
                for record in self._records.values()
                if record.status == _PENDING
                and record.call_id not in self._cleanup
                and owner.allows(record)
                and not _execution_grace_expired(record.expires_at, now)
                and (due := _parse_scheduled_utc(record.due_at)) is not None
            ]
        # The records are immutable snapshots. The per-assistant admission limit
        # also bounds projection work and the size of this reply.
        native_tools = self._summary_tools(owner) if pending else {}
        fingerprints: dict[str, str | None] = {}
        return {
            "status": "ok",
            **health,
            "actions": [
                {
                    "action_id": _public_action_id(record.call_id),
                    "reference": scheduled_action_reference(record.call_id),
                    "scheduled_at": due.isoformat(),
                    "scheduled_at_local": scheduled_action_local_time(
                        self.hass, record.due_at
                    ),
                    "created_at": created.isoformat()
                    if (created := _parse_scheduled_utc(record.created_at))
                    else None,
                    "created_at_local": scheduled_action_local_time(
                        self.hass, record.created_at
                    ),
                    "description": self._action_description(
                        record, native_tools.get(record.tool_name), owner, fingerprints
                    ),
                }
                for due, record in sorted(
                    pending, key=lambda item: (item[0], item[1].call_id)
                )
            ],
        }

    def _queue_health(
        self, owner: ScheduledActionOwner, now: datetime
    ) -> dict[str, Any]:
        if self._quarantined:
            return {"state": "quarantined"}
        if not self.available:
            recovering = (
                self._recovery_task is not None and not self._recovery_task.done()
            )
            return {"state": "recovering" if recovering else "unavailable"}
        pending = expired = cleanup = executing = long_running = without_waiter = 0
        monotonic_now = time.monotonic()
        for call_id, record in (self._records | self._cleanup).items():
            if not owner.allows(record):
                continue
            if record.status == _PENDING and _execution_grace_expired(
                record.expires_at, now
            ):
                expired += 1
            elif call_id in self._cleanup:
                cleanup += 1
            elif record.status == _EXECUTING:
                executing += 1
                started = self._active_executions.get(call_id)
                if (
                    started is not None
                    and monotonic_now - started >= _LONG_EXECUTION_SECONDS
                ):
                    long_running += 1
            else:
                pending += 1
                task = self._tasks.get(call_id)
                if self._started and (task is None or task.done()):
                    without_waiter += 1
        return {
            "state": "stopping" if self._stopping else "available",
            "pending": pending,
            "expired": expired,
            "cleanup": cleanup,
            "executing": executing,
            "long_running": long_running,
            "without_waiter": without_waiter,
        }

    async def async_cleanup_scheduled_actions(
        self,
        owner: ScheduledActionOwner,
        *,
        authorized: QueueAuthorization | None = None,
    ) -> dict[str, Any]:
        """Confirm removal of only non-executable work for an administrator."""
        if not owner.administrator:
            return {"status": "denied"}
        async with self._lock:
            if not await _async_queue_authorized(authorized):
                return {"status": "denied"}
            if not self.available or self._stopping:
                return {"status": "unavailable"}
            now = dt_util.utcnow()
            cleanup = [
                call_id
                for call_id, record in self._cleanup.items()
                if owner.allows(record)
            ]
            for record in self._records.values():
                if (
                    record.status == _PENDING
                    and record.call_id not in self._cleanup
                    and owner.allows(record)
                    and _execution_grace_expired(record.expires_at, now)
                ):
                    self._mark_terminal(record, "execution grace period expired")
                    cleanup.append(record.call_id)
            if cleanup and not await self._async_cleanup_locked(cleanup[0]):
                return {"status": "unconfirmed"}
            for call_id in cleanup:
                if (task := self._tasks.pop(call_id, None)) is not None:
                    task.cancel()
            return {"status": "cleaned", "count": len(cleanup)}

    def _summary_tools(self, owner: ScheduledActionOwner) -> dict[str, dict[str, Any]]:
        """Read tool definitions for display, independently of the live tool scope."""
        try:
            entry = self.hass.config_entries.async_get_entry(owner.entry_id)
            subentry = (
                entry.subentries.get(owner.subentry_id) if entry is not None else None
            )
            if subentry is not None:
                tools = configured_function_tools_from_data(subentry.data)
                return {
                    tool["spec"]["name"]: tool
                    for tool in tools
                    if tool["function"].get("type") == "native"
                    and tool["function"].get("name")
                    in {"execute_service", "execute_service_single"}
                }
        except Exception as err:
            log_handled_failure(
                _LOGGER, "Could not read Scheduled Action summary tools", err
            )
        return {}

    def _action_description(
        self,
        record: DelayedToolCall,
        tool: dict[str, Any] | None,
        owner: ScheduledActionOwner,
        fingerprints: dict[str, str | None],
    ) -> str:
        name = record.tool_name
        fallback = (
            f"Function Tool: {name}" if _TOOL_LABEL.fullmatch(name) else "Function Tool"
        )

        def visible(entities: list[str]) -> list[str]:
            return self._visible_summary_entities(entities, owner)

        try:
            if record.native_plan is not None:
                return (
                    describe_native_plan(self.hass, record.native_plan, visible)
                    or fallback
                )
            if tool is None or record.definition_fingerprint is None:
                return fallback
            if name not in fingerprints:
                # Remember an unavailable fingerprint for this listing only.
                fingerprints[name] = None
                fingerprints[name] = tool_definition_fingerprint(tool)
            definition = fingerprints[name]
            if (
                definition is not None
                and _record_definition_fingerprint(record, definition)
                == record.definition_fingerprint
            ):
                return (
                    describe_native_action(
                        self.hass,
                        tool["function"]["name"],
                        record.arguments,
                        visible,
                    )
                    or fallback
                )
        except Exception as err:
            log_handled_failure(_LOGGER, "Could not describe a Scheduled Action", err)
        return fallback

    def _visible_summary_entities(
        self, entities: list[str], owner: ScheduledActionOwner
    ) -> list[str]:
        entities = present_entities(self.hass, entities)
        if owner.administrator:
            return entities
        if not entities or DATA_EXPOSED_ENTITIES not in self.hass.data:
            return []
        exposed = [
            {"entity_id": entity_id}
            for entity_id in entities
            if async_should_expose(self.hass, "conversation", entity_id)
        ]
        with bind_active_ha_context(Context(user_id=owner.user_id)):
            return [
                item["entity_id"]
                for item in filter_entities_for_active_user(self.hass, exposed)
            ]

    async def async_cancel_scheduled_action(
        self,
        owner: ScheduledActionOwner,
        action_id: str,
        *,
        authorized: QueueAuthorization | None = None,
    ) -> dict[str, str]:
        """Durably cancel one authorized pending action under the claim lock."""
        if not valid_scheduled_action_id(action_id):
            raise HomeAssistantError("A complete scheduled action ID is required")
        from .execution_outcomes import execution_operation

        async with self._lock:
            if not await _async_queue_authorized(authorized):
                return {"status": "denied"}
            if not self.available:
                return {"status": "unavailable"}
            record = self._records.get(action_id)
            if action_id.startswith("legacy_"):
                record = next(
                    (
                        item
                        for item in self._records.values()
                        if _public_action_id(item.call_id) == action_id
                    ),
                    None,
                )
            if (
                record is None
                or not owner.allows(record)
                or record.status != _PENDING
                or record.call_id in self._cleanup
                or _execution_grace_expired(record.expires_at, dt_util.utcnow())
            ):
                return {"status": "not_pending"}
            call_id = record.call_id
            updated = dict(self._records)
            del updated[call_id]
            with execution_operation(
                "delayed_job",
                {
                    "operation": "cancel",
                    "entry_id": owner.entry_id,
                    "subentry_id": owner.subentry_id,
                    "action_id": action_id,
                },
            ) as operation:
                try:
                    await self._async_save_durable_transition(updated, call_id)
                except EffectReplayBlocked:
                    raise
                except Exception as err:
                    outcome = mutation_failure(err)
                    if outcome is not None and outcome.outcome == "rejected":
                        raise mark_mutation_failure(
                            HomeAssistantError(
                                "The scheduled action could not be cancelled"
                            ),
                            "rejected",
                        ) from None
                    if operation.receipt is not None:
                        raise EffectOutcomeUnknown() from None
                    raise mark_mutation_failure(
                        HomeAssistantError(
                            "Cancellation could not be confirmed. Refresh before trying again."
                        ),
                        "uncertain",
                    ) from None
                finally:
                    # Request cancellation only. Awaiting this task under
                    # the store lock or a maintenance lease can deadlock.
                    if (
                        self.available
                        and call_id not in self._records
                        and (task := self._tasks.pop(call_id, None)) is not None
                    ):
                        task.cancel()
        return {"status": "cancelled", "action_id": action_id}

    async def async_remove_agent(self, entry_id: str, subentry_id: str) -> None:
        """Erase scheduled arguments belonging to a deleted assistant."""
        async with self._lock:
            await self._async_remove_agent_locked(entry_id, subentry_id)

    async def _async_remove_agent_locked(self, entry_id: str, subentry_id: str) -> None:
        """Erase one agent from the current authoritative storage generation."""

        def matching_owner(parent: str, child: str) -> bool:
            return (parent, child) == (entry_id, subentry_id)

        if not self._setup_complete or self._quarantined:
            # Setup or quarantine can leave runtime records empty while storage
            # still contains jobs. Delete from the authoritative generation.
            await _async_remove_stored_agent_calls_locked(self.hass, matching_owner)
            return
        await self._async_remove_calls_locked(matching_owner)

    async def _async_remove_calls_locked(
        self, remove: Callable[[str, str], bool]
    ) -> None:
        removed = {
            call_id
            for call_id, record in (self._records | self._cleanup).items()
            if remove(record.entry_id, record.subentry_id)
        }
        if not removed:
            return
        try:
            await self._async_save_records_transactionally(
                {
                    call_id: record
                    for call_id, record in self._records.items()
                    if call_id not in removed
                }
            )
        finally:
            # Readback or a cancelled acknowledgement can also publish deletion.
            # Request cancellation without draining waiters under the store lock.
            for call_id in removed - self._records.keys():
                if (task := self._tasks.pop(call_id, None)) is not None:
                    task.cancel()

    async def _async_reconcile_failed_save(
        self, claim: DelayedToolCall | None = None
    ) -> None:
        """Reload validated calls after a failed write acknowledgement."""
        raw_data = await _async_load_delayed_queue_store(self._store)
        if raw_data is None or raw_data == {}:
            raw_calls = []
        elif not isinstance(raw_data, dict) or not isinstance(
            raw_data.get("calls"), list
        ):
            raise ValueError("persisted delayed Function Tools are malformed")
        else:
            raw_calls = raw_data["calls"]
        _require_unique_saved_call_ids(raw_calls)
        records: dict[str, DelayedToolCall] = {}
        for raw in raw_calls:
            record = DelayedToolCall.from_dict(raw)
            previous = self._records.get(record.call_id)
            if (
                previous is not None
                and record.status == _PENDING
                and previous.retry_count > record.retry_count
                and replace(record, retry_count=previous.retry_count) == previous
            ):
                record = previous
            task = self._tasks.get(record.call_id)
            # An already executing live worker still consumes admission capacity.
            # The claim caller has not dispatched yet. It can adopt the exact
            # durable claim when the save committed but its acknowledgement failed.
            live_execution = (
                previous is not None
                and previous.status == _EXECUTING
                and task is not None
                and not task.done()
            )
            if (
                record.status != _EXECUTING
                or live_execution
                or record == claim
                or record.call_id in self._cleanup
            ):
                records[record.call_id] = record
                _validate_call_capacity(records)
        _validate_call_capacity(records)
        self._records = records

    def _invalidate_after_unreadable_store(
        self, *, permanent_error: BaseException | None = None
    ) -> None:
        """Stop the scheduler rather than execute from unverified in-memory data."""
        self._setup_complete = False
        self._started = False
        # A recovered generation must never rearm execution that this process
        # had already claimed, even if a subsequent read shows an older record.
        for call_id, record in self._records.items():
            if record.status == _EXECUTING:
                self._cleanup.setdefault(call_id, record)
        for call_id, task in self._tasks.items():
            self._invalidated_tasks.add(task)
            current = self._records.get(call_id)
            if current is None or current.status != _EXECUTING:
                task.cancel()
        self._records.clear()
        self._tasks.clear()
        if permanent_error is not None:
            self._quarantine(
                "saved storage is unreadable, malformed or exceeds its limits"
            )
            log_handled_failure(
                _LOGGER,
                "Scheduled Action storage needs repair before restart",
                permanent_error,
            )
            return
        self._runtime_invalidated = True
        if self.hass.state == CoreState.running:
            self._request_storage_recovery()

    def _request_storage_recovery(self) -> None:
        if (
            self._stopping
            or self._remove_stop is None
            or (self._recovery_task is not None and not self._recovery_task.done())
        ):
            return
        self._recovery_task = asyncio.create_task(
            self._async_recover_storage(),
            name=f"{DOMAIN}-delayed-storage-recovery",
            context=TaskContext(),
        )

    async def _async_recover_storage(self) -> None:
        """Bound automatic attempts and never overlap an old generation."""
        await self._async_wait_for_invalidated_workers()
        for delay in _STORAGE_RECOVERY_DELAYS:
            await asyncio.sleep(delay)
            if not self._needs_setup():
                return
            try:
                await self.async_setup()
            except Exception as err:
                # Compatibility/programming errors do not merit automatic reloads.
                log_handled_failure(
                    _LOGGER, "Scheduled Action storage recovery stopped", err
                )
                break
            if self._setup_complete:
                return
        _LOGGER.warning(
            "Scheduled Action storage is unavailable after automatic recovery; "
            "check storage and restart Home Assistant to resume scheduling"
        )

    async def _async_save_records_transactionally(
        self,
        records: dict[str, DelayedToolCall],
        *,
        claim: DelayedToolCall | None = None,
        record_execution: bool = True,
    ) -> None:
        """Save a complete generation and reconcile any failed acknowledgement."""
        removing = set(self._cleanup)
        if removing:
            records = {
                call_id: record
                for call_id, record in records.items()
                if call_id not in removing
            }

        def remember() -> None:
            self._records = records
            self._rearmed_waiters.intersection_update(records)
            for call_id in removing:
                self._cleanup.pop(call_id, None)

        permanent_error: BaseException | None = None

        async def reconcile() -> None:
            nonlocal permanent_error
            try:
                await self._async_reconcile_failed_save(claim)
            except BaseException as err:
                # The transaction re-raises this while handling the failed
                # write, which can replace the read error's implicit context.
                if not _is_recoverable_storage_failure(err):
                    permanent_error = err
                raise

        await _async_settle_transactional_save(
            self._store.async_save(self._storage_payload(records)),
            lambda: None,
            remember,
            reconcile,
            lambda: self._invalidate_after_unreadable_store(
                permanent_error=permanent_error
            ),
            record_execution=record_execution,
        )

    async def _async_save_durable_transition(
        self,
        records: dict[str, DelayedToolCall],
        call_id: str,
        *,
        claim: DelayedToolCall | None = None,
        before_confirmation: Callable[[], Awaitable[_Unclaimed | None]] | None = None,
        record_execution: bool = True,
        admission_check: Callable[[], Awaitable[None]] | None = None,
    ) -> _Unclaimed | None:
        """Settle one logical queue change under the caller's storage lock."""
        from .execution_outcomes import (
            execution_completed,
            execution_rejected,
            execution_started,
        )

        previous = self._records.get(call_id)
        intended = records.get(call_id)
        # Keep the receipt identity used by existing delayed-job replay guards.
        receipt = (
            execution_started(kind="persistence")
            if record_execution and admission_check is None
            else None
        )

        async def save() -> _Unclaimed | None:
            nonlocal receipt
            if admission_check is not None:
                await admission_check()
                if record_execution:
                    receipt = execution_started(kind="persistence")
            try:
                await self._async_save_records_transactionally(
                    records, claim=claim, record_execution=False
                )
            except Exception as err:
                visible = self._records.get(call_id)
                if not self.available or visible != intended:
                    if self.available and visible == previous:
                        execution_rejected(receipt)
                        mark_mutation_failure(err, "rejected")
                    raise
                # Rename visibility can precede directory sync. Confirm the
                # reconciled generation without resubmitting the logical effect.
                if before_confirmation is not None:
                    outcome = await before_confirmation()
                    if outcome is not None:
                        return outcome
                await self._async_save_records_transactionally(
                    dict(self._records), claim=claim, record_execution=False
                )
            execution_completed(receipt)
            return None

        task = asyncio.create_task(save())
        cancellation = await async_wait_owned_cleanup(task)
        try:
            result = task.result()
        except Exception as err:
            if cancellation is not None:
                raise cancellation from err
            raise
        if cancellation is not None:
            raise cancellation
        return result

    def _register_lifecycle(self) -> None:
        if self._remove_stop is None:
            self._remove_stop = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_stop
            )
            if self.hass.state != CoreState.running:
                self._remove_start = self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._handle_started
                )

    @callback
    def _handle_started(self, event: Any = None) -> None:
        """Arm all pending calls after startup or an in-process setup."""
        if event is None and self._remove_start is not None:
            self._remove_start()
        self._remove_start = None
        if self._started or self._quarantined or self._stopping:
            return
        if self._runtime_invalidated:
            self._request_storage_recovery()
            return
        if not self._setup_complete:
            return
        self._started = True
        for call_id in tuple(self._records):
            self._arm(call_id)

    @callback
    def _handle_stop(self, _event: Any = None) -> None:
        """Cancel only calls that have not crossed the persisted execution boundary."""
        if self._stopping:
            return
        self._stopping = True
        self._started = False
        if self._remove_start is not None:
            self._remove_start()
            self._remove_start = None
        if self._remove_stop is not None:
            self._remove_stop()
            self._remove_stop = None
        if self._recovery_task is not None:
            self._recovery_task.cancel()
        for call_id, task in tuple(self._tasks.items()):
            record = self._records.get(call_id)
            if record is None or record.status == _PENDING or call_id in self._cleanup:
                task.cancel()

    async def _async_stop(self, _event: Any) -> None:
        """Give claimed work and owned writes a bounded HA shutdown window."""
        self._remove_stop = None  # The event bus already unsubscribed this listener.
        self._handle_stop()
        tasks = set(self._tasks.values()) | self._invalidated_tasks
        if self._recovery_task is not None:
            tasks.add(self._recovery_task)
        if tasks:
            await asyncio.wait(tasks, timeout=_STOP_SETTLEMENT_SECONDS)

    def _arm(self, call_id: str) -> None:
        """Create one waiter for a pending persisted call."""
        if self._quarantined or self._stopping:
            return
        existing = self._tasks.get(call_id)
        if existing is not None and not existing.done():
            return
        record = self._records.get(call_id)
        if record is None or record.status != _PENDING or call_id in self._cleanup:
            return
        task = self._tasks[call_id] = asyncio.create_task(
            self._async_wait_and_execute(call_id),
            name=f"{DOMAIN}-delayed-{scheduled_action_reference(call_id)}",
            context=TaskContext(),
        )
        task.add_done_callback(
            lambda finished: self._handle_waiter_done(call_id, finished),
            context=TaskContext(),
        )

    def _handle_waiter_done(self, call_id: str, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            log_handled_failure(
                _LOGGER, "Scheduled Action waiter stopped unexpectedly", error
            )
        if self._tasks.get(call_id) is not task:
            return
        del self._tasks[call_id]
        if not task.cancelled() or not self._started or not self.available:
            return
        record = self._records.get(call_id)
        if (
            record is None
            or record.status != _PENDING
            or call_id in self._cleanup
            or get_agent_maintenance_gate(
                self.hass, record.entry_id, record.subentry_id
            ).deleted
        ):
            return
        if call_id in self._rearmed_waiters:
            _LOGGER.warning(
                "Scheduled Action waiter was cancelled repeatedly; "
                "cancel the action or restart Home Assistant to resume it"
            )
            return
        self._rearmed_waiters.add(call_id)
        self._arm(call_id)

    async def _async_wait_and_execute(self, call_id: str) -> None:
        """Wait until due, retry transient state failures, then execute once."""
        unexpected_failures = 0
        while self._started and not self._quarantined:
            record = self._records.get(call_id)
            if call_id in self._cleanup:
                async with self._lock:
                    if await self._async_cleanup_locked(call_id) or not self.available:
                        return
                await asyncio.sleep(_AGENT_RETRY_SECONDS)
                continue
            if record is None or record.status != _PENDING:
                return
            if unexpected_failures >= _MAX_UNEXPECTED_DUE_FAILURES:
                # If cancellation cannot be persisted yet, retain ownership
                # of cleanup without making another execution attempt.
                if await self._async_discard(
                    call_id, "pre-execution checks repeatedly failed"
                ):
                    return
                await asyncio.sleep(_AGENT_RETRY_SECONDS)
                continue
            due_at = _parse_scheduled_utc(record.due_at)
            if due_at is None:
                if await self._async_discard(call_id, "invalid due timestamp"):
                    return
                await asyncio.sleep(_AGENT_RETRY_SECONDS)
                continue
            remaining = (due_at - dt_util.utcnow()).total_seconds()
            if remaining > 0:
                # asyncio sleeps against a monotonic clock. Bound the wait
                # and resample wall time for both forward and backward jumps.
                await asyncio.sleep(min(remaining, _CLOCK_RECHECK_SECONDS))
                continue
            await asyncio.sleep(0)
            record = self._records.get(call_id)
            if record is None or record.status != _PENDING:
                return
            try:
                retry = await self._async_execute_due(call_id)
            except Exception as err:
                log_handled_failure(
                    _LOGGER,
                    "Unexpected failure while processing a Scheduled Action",
                    err,
                )
                pending = self._records.get(call_id)
                # A successful claim or uncertain write can never enter
                # the pre-execution retry path.
                if not self.available or (
                    call_id not in self._cleanup
                    and (pending is None or pending.status != _PENDING)
                ):
                    return
                unexpected_failures += 1
            else:
                if not retry:
                    return
            await asyncio.sleep(_AGENT_RETRY_SECONDS)

    async def _async_execute_due(self, call_id: str) -> bool:
        """Run due work in a fresh context, including its maintenance lease."""
        return await asyncio.create_task(
            self._async_execute_due_isolated(call_id), context=TaskContext()
        )

    async def _async_execute_due_isolated(self, call_id: str) -> bool:
        from .execution_outcomes import detached_execution

        if call_id in self._cleanup:
            async with self._lock:
                return not await self._async_cleanup_locked(call_id)
        record = self._records.get(call_id)
        if record is None or record.status != _PENDING:
            return False
        gate = get_agent_maintenance_gate(
            self.hass, record.entry_id, record.subentry_id
        )
        # Establish the lease inside the new context so nested tool execution can
        # reenter it safely even when a restore is waiting for exclusive access.
        with detached_execution():
            try:
                async with gate.shared():
                    return await self._async_execute_due_detached(call_id)
            except AgentRestoreRecoveryRequired:
                current = self._records.get(call_id)
                if current is None or current.status != _PENDING:
                    return False
                if _execution_grace_expired(current.expires_at, dt_util.utcnow()):
                    return not await self._async_discard(
                        call_id, "execution grace period expired"
                    )
                return True

    async def _async_execute_due_detached(self, call_id: str) -> bool:
        """Re-authorize a due call against live configuration and execute it once."""
        record = self._records.get(call_id)
        if record is None or record.status != _PENDING:
            return False
        if record.retry_count >= _MAX_AGENT_RETRIES:
            return not await self._async_discard(
                call_id, "conversation agent did not become available"
            )

        due_at = _parse_scheduled_utc(record.due_at)
        if due_at is None:
            return not await self._async_discard(call_id, "invalid due timestamp")
        now = dt_util.utcnow()
        if due_at > now:
            return True
        if _execution_grace_expired(record.expires_at, now):
            return not await self._async_discard(
                call_id, "execution grace period expired"
            )

        with bind_active_ha_context(Context(user_id=record.user_id)):
            entry = self.hass.config_entries.async_get_entry(record.entry_id)
            if entry is None or entry.disabled_by is not None:
                return not await self._async_discard(
                    call_id, "config entry is unavailable"
                )
            subentry = entry.subentries.get(record.subentry_id)
            if subentry is None or subentry.subentry_type != "conversation":
                return not await self._async_discard(
                    call_id, "conversation agent is unavailable"
                )
            if read_only_enabled(subentry.data):
                return not await self._async_discard(call_id, "assistant is read-only")

            try:
                current_tools = configured_function_tools_from_data(subentry.data)
            except Exception as err:
                log_handled_failure(
                    _LOGGER,
                    "Unable to validate live Function Tools for a Scheduled Action",
                    err,
                )
                return not await self._async_discard(
                    call_id, "live Function Tool configuration is invalid"
                )
            current_tool = next(
                (
                    tool
                    for tool in current_tools
                    if tool.get("spec", {}).get("name") == record.tool_name
                ),
                None,
            )
            if (
                current_tool is None
                or not function_tool_enabled(current_tool)
                or current_tool.get("function", {}).get("type") == "ha_llm"
            ):
                return not await self._async_discard(
                    call_id, "Function Tool was removed or disabled"
                )

            if not await _async_origin_is_active(self.hass, record.user_id):
                return not await self._async_discard(
                    call_id, "originating user is no longer active"
                )

            from .composite_scheduling import (
                PREPARED,
                SCHEDULING,
                composite_scheduling_mode,
            )

            function = current_tool["function"]
            mode = composite_scheduling_mode(function)
            matches = (
                _record_definition_fingerprint(
                    record, tool_definition_fingerprint(current_tool)
                )
                == record.definition_fingerprint
            )
            legacy_composite = False
            if not matches and mode is not None and record.native_plan is None:
                # Opting in by adding only the contract preserves older jobs.
                # Their original workflow runs without applying the new contract.
                previous = {
                    key: value for key, value in function.items() if key != SCHEDULING
                }
                legacy_composite = (
                    record.definition_fingerprint
                    == tool_definition_fingerprint(
                        {**current_tool, "function": previous}
                    )
                )
            if not legacy_composite and (
                not matches or (mode == PREPARED and record.native_plan is None)
            ):
                return not await self._async_discard(
                    call_id,
                    "Function Tool definition changed or the scheduled definition is unknown",
                )

            agent = self._resolve_agent(record.entry_id, record.subentry_id)
            if agent is None:
                return await self._async_retry_agent(record)

            try:
                current_tool = latest_function_tool_for_execution(agent, current_tool)
            except HomeAssistantError:
                return not await self._async_discard(
                    call_id, "Function Tool is no longer available for execution"
                )

            require_current_access = _scheduled_access_check(
                self.hass,
                record.entry_id,
                record.subentry_id,
                agent,
                executing_tool=current_tool,
            )
            try:
                claim = await self._async_claim_due(call_id)
            except OSError as err:
                log_handled_failure(
                    _LOGGER,
                    "Unable to persist the Scheduled Action execution boundary",
                    err,
                )
                current = self._records.get(call_id)
                return self.available and (
                    call_id in self._cleanup
                    or (current is not None and current.status == _PENDING)
                )
            if claim != "claimed":
                return claim == "retry"

            started = self._active_executions[call_id] = time.monotonic()
            attempt = error = tool_result = None
            try:
                require_current_access()
                execution_context = Context(user_id=record.user_id)
                delayed_context = DelayedExecutionContext(
                    context=execution_context,
                    device_id=record.device_id,
                    function_type=current_tool["function"]["type"],
                    due_at=due_at,
                    expires_at=record.expires_at,
                    native_plan=record.native_plan,
                    legacy_composite=legacy_composite,
                    require_current_access=require_current_access,
                )
                satellite_id = (
                    er.async_get(self.hass).async_get_entity_id(
                        "assist_satellite", *record.satellite_identity
                    )
                    if record.satellite_identity is not None
                    else record.satellite_id
                )
                recheck_origin = (
                    delayed_context.async_require_active_user
                    if delayed_context.function_type in {"composite", "script"}
                    else delayed_context.async_require_active_origin
                )
                with (
                    bind_active_ha_context(execution_context),
                    bind_request_satellite(satellite_id),
                    bind_delayed_origin(recheck_origin),
                    local_function_results(),
                ):
                    exposed_entities = get_exposed_entities(self.hass)
                    scheduled_utc = _parse_scheduled_utc(record.due_at)
                    if scheduled_utc is not None:
                        lateness = (dt_util.utcnow() - scheduled_utc).total_seconds()
                        if lateness > 300:
                            _LOGGER.warning(
                                "Delayed job %s is starting %.1f seconds late (scheduled UTC: %s)",
                                scheduled_action_reference(call_id),
                                lateness,
                                scheduled_utc.isoformat(),
                            )
                    tool_input = llm.ToolInput(
                        id=record.call_id,
                        tool_name=record.tool_name,
                        tool_args=deepcopy(record.arguments),
                        external=True,
                    )
                    with execution_attempt(
                        agent, tool_input, current_tool, observe_producer_failures=True
                    ) as attempt:
                        tool_result = await agent._execute_function_tool(
                            current_tool, tool_input, delayed_context, exposed_entities
                        )
            except BaseException as err:
                error = err
                if not isinstance(err, Exception):
                    raise
                log_handled_failure(
                    _LOGGER, "Scheduled Action execution reported an error", err
                )
            finally:
                self._active_executions.pop(call_id, None)
                try:
                    outcome = _execution_outcome(attempt, tool_result, error)
                    elapsed = time.monotonic() - started
                    _LOGGER.log(
                        logging.INFO
                        if outcome == "successful" and elapsed < _LONG_EXECUTION_SECONDS
                        else logging.WARNING,
                        "Scheduled Action %s outcome=%s duration_seconds=%.1f",
                        scheduled_action_reference(call_id),
                        outcome,
                        elapsed,
                    )
                finally:
                    await self._async_finalize(call_id)
            return self.available and call_id in self._cleanup

    async def _async_claim_due(self, call_id: str) -> _ClaimResult:
        """Check time and cancellation under the storage lock before claiming work.

        Authorization and maintenance/storage gate waits can cross either clock
        boundary. An expired pending call is only removed transactionally; a
        failed removal propagates to the waiter's retry path, never execution.
        """
        async with self._lock:
            record = self._records.get(call_id)
            # Admission is a snapshot. Re-read the flag after the durable claim.
            stopping_at_admission = self._stopping
            if (
                stopping_at_admission
                or record is None
                or record.status != _PENDING
                or record.retry_count >= _MAX_AGENT_RETRIES
                or call_id in self._cleanup
            ):
                return "finished"
            due = _parse_scheduled_utc(record.due_at)
            if due is None:
                raise ValueError("invalid due timestamp")
            outcome = await self._async_recheck_claim_time_locked(record, due)
            if outcome is not None:
                return outcome
            claim = replace(record, status=_EXECUTING)
            updated = {**self._records, call_id: claim}
            try:
                outcome = await self._async_save_durable_transition(
                    updated,
                    call_id,
                    claim=claim,
                    before_confirmation=lambda: self._async_recheck_claim_time_locked(
                        record, due, claimed=True
                    ),
                )
                if outcome is not None:
                    return outcome
                if not await _async_origin_is_active(self.hass, record.user_id):
                    self._mark_terminal(claim, "originating user is no longer active")
                    return (
                        "finished"
                        if await self._async_cleanup_locked(call_id)
                        else "retry"
                    )
                outcome = await self._async_recheck_claim_time_locked(
                    record, due, claimed=True
                )
            except BaseException:
                # Claim settlement may have published an executing record even
                # when this waiter cannot dispatch (including cancellation).
                # Leave it cleanup-only in this process and across a restart.
                if self._records.get(call_id) == claim:
                    self._cleanup.setdefault(call_id, claim)
                raise
            if outcome is not None:
                return outcome
            if self._stopping:
                # Shutdown may have begun while a visible executing record was
                # awaiting durability confirmation. Dispatch has not started.
                self._cleanup.setdefault(call_id, claim)
                await self._async_cleanup_locked(call_id)
                return "finished"
            return "claimed"

    async def _async_recheck_claim_time_locked(
        self, record: DelayedToolCall, due: datetime, *, claimed: bool = False
    ) -> _Unclaimed | None:
        """Return the waiter outcome for untimely work, or None while due."""
        now = dt_util.utcnow()
        if due > now:
            if claimed:
                # This waiter holds the claim lock and has yet to dispatch.
                # A backward clock correction can safely restore pending work.
                await self._async_save_records_transactionally(
                    {**self._records, record.call_id: record}
                )
            return "retry"
        if _execution_grace_expired(record.expires_at, now):
            self._mark_terminal(record, "execution grace period expired")
            return (
                "finished"
                if await self._async_cleanup_locked(record.call_id)
                else "retry"
            )
        return None

    async def _async_retry_agent(self, record: DelayedToolCall) -> bool:
        """Retry a transient agent reload without losing the persisted call."""
        async with self._lock:
            if (
                self._records.get(record.call_id) != record
                or record.call_id in self._cleanup
            ):
                return False
            if record.retry_count >= _MAX_AGENT_RETRIES:
                return True
            # Remember the failed resolution while holding the store lock so
            # reconciliation for this or any other write sees the same budget.
            self._records[record.call_id] = replace(
                record, retry_count=record.retry_count + 1
            )
            try:
                await self._async_save_records_transactionally(dict(self._records))
            except Exception as err:
                log_handled_failure(
                    _LOGGER, "Unable to persist Scheduled Action retry state", err
                )
            return record.call_id in self._records

    def _resolve_agent(self, entry_id: str, subentry_id: str) -> Any | None:
        """Resolve the live conversation entity without retaining stale objects."""
        registry = er.async_get(self.hass)
        for registry_entry in registry.entities.values():
            if (
                registry_entry.platform == DOMAIN
                and registry_entry.domain == conversation.DOMAIN
                and registry_entry.config_entry_id == entry_id
                and registry_entry.config_subentry_id == subentry_id
            ):
                agent = conversation.async_get_agent(
                    self.hass, registry_entry.entity_id
                )
                if getattr(agent, "ready_for_scheduled_actions", False):
                    return agent
        return None

    async def _async_replace_record(self, record: DelayedToolCall) -> None:
        """Persist one state transition before updating live state."""
        async with self._lock:
            if record.call_id not in self._records:
                return
            updated = dict(self._records)
            updated[record.call_id] = record
            await self._async_save_records_transactionally(updated)

    async def _async_discard(self, call_id: str, reason: str) -> bool:
        """Fence a terminal rejection before awaiting any persistence."""
        record = self._records.get(call_id)
        if record is not None and record.status == _PENDING:
            self._mark_terminal(record, reason)
        async with self._lock:
            return await self._async_cleanup_locked(call_id)

    def _mark_terminal(self, record: DelayedToolCall, reason: str) -> None:
        if record.call_id not in self._cleanup:
            self._cleanup[record.call_id] = record
            self._log_abandoned(record, reason)

    async def _async_cleanup_locked(self, call_id: str) -> bool:
        """Remove cleanup-only work and confirm even already visible removal."""
        if call_id not in self._cleanup:
            return True
        if not self.available and call_id not in self._records:
            return False
        updated = dict(self._records)
        updated.pop(call_id, None)
        try:
            await self._async_save_durable_transition(
                updated, call_id, record_execution=False
            )
        except Exception as err:
            log_handled_failure(
                _LOGGER, "Unable to confirm Scheduled Action cleanup", err
            )
            return False
        return True

    @staticmethod
    def _log_abandoned(record: DelayedToolCall, reason: str) -> None:
        _LOGGER.warning(
            "Scheduled Action %s outcome=rejected; %s",
            scheduled_action_reference(record.call_id),
            reason,
        )

    async def _async_finalize(self, call_id: str) -> None:
        """Remove an executed call without ever making it eligible for replay again."""
        record = self._records.get(call_id)
        if record is None:
            return
        self._cleanup.setdefault(call_id, record)
        async with self._lock:
            await self._async_cleanup_locked(call_id)

    @staticmethod
    def _storage_payload(
        records: dict[str, DelayedToolCall],
    ) -> dict[str, list[dict[str, Any]]]:
        return {"calls": [record.as_dict() for record in records.values()]}


async def async_setup_delayed_tools(hass: HomeAssistant) -> DelayedToolManager:
    """Set up the shared durable scheduler used by the base tool executor."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    existing = domain_data.get(DATA_DELAYED_TOOL_MANAGER)
    if isinstance(existing, DelayedToolManager):
        manager = existing
    else:
        manager = DelayedToolManager(hass)
        domain_data[DATA_DELAYED_TOOL_MANAGER] = manager
    await manager.async_setup()
    return manager
