"""Backend-enforced Guest Mode state and capability policy."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime
import logging
from typing import Any, cast

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
    target as target_helpers,
)
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .agent_config import (
    DEFAULT_GUEST_WEB_SEARCH,
    GUEST_EXCLUSION_FIELDS,
    guest_policy_repair_fields,
    has_current_guest_policy,
    valid_guest_exclusion,
)
from .agent_maintenance import get_agent_maintenance_gate
from .const import (
    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_CONTROL_EXCLUDED_AREAS,
    CONF_GUEST_CONTROL_EXCLUDED_DOMAINS,
    CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
    CONF_GUEST_CONTROL_EXCLUDED_LABELS,
    CONF_GUEST_CONTROLLABLE_AREAS,
    CONF_GUEST_CONTROLLABLE_DOMAINS,
    CONF_GUEST_CONTROLLABLE_ENTITIES,
    CONF_GUEST_CONTROLLABLE_LABELS,
    CONF_GUEST_EXCLUDED_AREAS,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_EXCLUDED_ENTITIES,
    CONF_GUEST_EXCLUDED_LABELS,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_KNOWLEDGE_ENABLED,
    CONF_GUEST_KNOWLEDGE_POLICY,
    CONF_GUEST_KNOWLEDGE_SOURCE_IDS,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_READABLE_AREAS,
    CONF_GUEST_READABLE_DOMAINS,
    CONF_GUEST_READABLE_ENTITIES,
    CONF_GUEST_READABLE_LABELS,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_GUEST_SHARED_MEMORY_POLICY,
    CONF_GUEST_SHARED_MEMORY_READ,
    CONF_GUEST_SHARED_MEMORY_WRITE,
    CONF_GUEST_WEB_SEARCH,
    DOMAIN,
    GUEST_POLICY_VERSION,
)
from .function_tool_policy import runtime_function_tool_name
from .functions.security import FunctionSecurity, classify_tool
from .helpers import get_exposed_entities
from .mutation_outcomes import after_confirmed_mutation
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .record_timestamps import parse_datetime
from .storage_namespaces import GUEST_MODE_PREFIX as GUEST_MODE_STORAGE_PREFIX
from .strict_store import STORE_ENVELOPE_ERRORS, PropagatingWriteStore

_LOGGER = logging.getLogger(__name__)

GUEST_MODE_STORAGE_VERSION = 1

GUEST_MODE_UNAVAILABLE = "This capability is unavailable in Guest Mode."
EXECUTION_FAILED = "The requested action could not be completed."
GUEST_MODE_PROMPT = """
## Guest Mode
Guest Mode is active. You have access only to capabilities explicitly permitted
for guests. Do not infer or request hidden owner or private information. If a
requested capability is unavailable, say briefly that it is unavailable in Guest
Mode. Do not reveal what the owner normally has access to.
"""

_MANAGERS = f"{DOMAIN}.guest_mode_managers"
_CLOCK_RECONCILE_SECONDS = 300


class GuestModeDenied(HomeAssistantError):
    """Raised when Guest Mode policy denies an otherwise valid action."""


def guest_mode_denial_result() -> dict[str, str]:
    """Return the stable, model-visible Guest Mode denial result."""
    return {
        "status": "denied",
        "reason": "guest_mode",
        "error": GUEST_MODE_UNAVAILABLE,
    }


def execution_failure_result() -> dict[str, str]:
    """Return a generic result without leaking private exception details."""
    return {
        "status": "error",
        "reason": "execution_failed",
        "error": EXECUTION_FAILED,
    }


@dataclass(slots=True, frozen=True)
class GuestModeSchedule:
    """Persisted interval during which Guest Mode is active."""

    active_from: str
    active_until: str | None = None
    source: str = "home_assistant"
    updated_at: str | None = None


@dataclass(slots=True, frozen=True)
class GuestCapabilityPolicy:
    """Resolved capabilities held stable for one user request."""

    guest_active: bool
    readable_entity_ids: frozenset[str] | None = None
    controllable_entity_ids: frozenset[str] | None = None
    configured_tool_names: frozenset[str] | None = None
    knowledge_source_ids: frozenset[str] | None = None
    legacy_function_flags: bool = False
    personal_memory_read: bool = True
    personal_memory_write: bool = True
    shared_memory_read: bool = True
    shared_memory_write: bool = True
    archive_access: bool = True
    archive_retention: bool = True
    knowledge_access: bool = True
    temporary_memory: bool = True
    skills: bool = True
    web_search: bool = True
    private_capabilities: bool = True

    @classmethod
    def unrestricted(cls) -> GuestCapabilityPolicy:
        """Return the normal baseline policy."""
        return cls(False)

    def restricted_by(self, other: GuestCapabilityPolicy) -> GuestCapabilityPolicy:
        """Intersect authority without restoring permissions during a request."""
        updates: dict[str, Any] = {}
        for item in fields(self):
            before, current = getattr(self, item.name), getattr(other, item.name)
            if item.name in {"guest_active", "legacy_function_flags"}:
                updates[item.name] = before or current
            elif item.name.endswith("_ids") or item.name == "configured_tool_names":
                updates[item.name] = (
                    current
                    if before is None
                    else (before if current is None else before & current)
                )
            else:
                updates[item.name] = before and current
        return replace(self, **updates)

    def allows_entity_read(self, entity_id: str) -> bool:
        return self.readable_entity_ids is None or entity_id in self.readable_entity_ids

    def allows_entity_control(self, entity_id: str) -> bool:
        return (
            self.controllable_entity_ids is None
            or entity_id in self.controllable_entity_ids
        )

    def allows_configured_tool(self, name: str) -> bool:
        return self.configured_tool_names is None or name in self.configured_tool_names

    def as_diagnostics(self) -> dict[str, Any]:
        """Return counts and booleans without private identifiers."""
        return {
            "active": self.guest_active,
            "readable_entity_count": (
                None
                if self.readable_entity_ids is None
                else len(self.readable_entity_ids)
            ),
            "controllable_entity_count": (
                None
                if self.controllable_entity_ids is None
                else len(self.controllable_entity_ids)
            ),
            "configured_tool_count": (
                None
                if self.configured_tool_names is None
                else len(self.configured_tool_names)
            ),
            "memory": {
                "personal_read": self.personal_memory_read,
                "personal_write": self.personal_memory_write,
                "shared_read": self.shared_memory_read,
                "shared_write": self.shared_memory_write,
            },
            "archive_access": self.archive_access,
            "archive_retention": self.archive_retention,
            "knowledge_access": self.knowledge_access,
            "knowledge_source_count": (
                None
                if self.knowledge_source_ids is None
                else len(self.knowledge_source_ids)
            ),
            "temporary_memory": self.temporary_memory,
            "web_search": self.web_search,
        }


def can_reuse_request_policy(request_policy: Any, guest_mode: Any) -> bool:
    """Reuse a request policy only while a normal-owner request stays unrestricted."""
    return bool(
        request_policy is not None
        and not request_policy.guest_active
        and (guest_mode is None or not guest_mode.is_active())
    )


class _GuestModeStore(PropagatingWriteStore):
    """Distinguish a corrupt null payload from absent Guest Mode settings."""

    _allow_legacy_empty_envelope = True
    _null_payload_label = "Guest Mode"


class GuestModeManager:
    """Integration-owned, per-agent Guest Mode schedule."""

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str) -> None:
        self.hass = hass
        self._store = _GuestModeStore(
            hass,
            GUEST_MODE_STORAGE_VERSION,
            f"{GUEST_MODE_STORAGE_PREFIX}.{entry_id}.{subentry_id}",
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        ).bind_agent(entry_id, subentry_id)
        self._schedule: GuestModeSchedule | None = None
        self._continuity_epoch = object()
        self._last_observed_active = False
        self._listeners: set[Callable[[], None]] = set()
        self._cancel_transition: Callable[[], None] | None = None
        self._clock_check: asyncio.TimerHandle | None = None
        self._transition_token: object | None = None
        self._mutation_lock = asyncio.Lock()
        self._initialized = False
        self._persistence_unavailable = False

    async def async_initialize(self) -> None:
        """Publish validated state once, leaving Store failures retryable."""
        if self._initialized:
            return
        # Recovery and queued mutations publish the same schedule generation.
        # A separate initialization lock could install an older read after a
        # later write has committed and acknowledged its restriction.
        async with self._mutation_lock:
            if self._initialized:
                return
            # Storage I/O failures are not malformed state. Propagate them so a
            # later getter/setup can retry instead of silently disabling Guest Mode.
            try:
                data = await self._store.async_load()
            except Exception as err:
                self._persistence_unavailable = True
                self._cancel_transition_timer()
                if isinstance(err, STORE_ENVELOPE_ERRORS):
                    raise StorageRepairRequired("Guest Mode") from err
                raise
            recovering = self._persistence_unavailable
            try:
                schedule = self._decode_stored_schedule(data)
            except TypeError, ValueError:
                self._persistence_unavailable = True
                self._cancel_transition_timer()
                raise StorageRepairRequired("Guest Mode") from None
            self._schedule = schedule
            self._persistence_unavailable = False
            self._initialized = True
            if recovering:
                self._continuity_epoch = object()
            if recovering or self._listeners:
                try:
                    self._notify()
                except Exception:
                    _LOGGER.warning(
                        "Guest Mode storage recovered, but transition notifications "
                        "could not be scheduled",
                        exc_info=True,
                    )

    def _decode_stored_schedule(self, data: Any) -> GuestModeSchedule | None:
        """Read local legacy state consistently on startup and uncertain saves.

        Portable imports retain their strict, timezone-aware backup schema.
        Existing aware text stays unchanged; naive legacy times are converted
        using this installation's HA timezone before they can be exported.
        """
        if data is None or data == {}:
            return None
        if not isinstance(data, Mapping) or "schedule" not in data:
            raise ValueError("Guest Mode storage is invalid")
        raw = data["schedule"]
        if raw is None:
            return None
        if not isinstance(raw, Mapping):
            raise ValueError("Guest Mode schedule is invalid")
        schedule = GuestModeSchedule(**dict(raw))

        def decode_time(value: str, field: str) -> tuple[str, Any]:
            utc = _parse_timestamp(self.hass, value, field)
            original = parse_datetime(value)
            if original is None:
                raise ValueError(f"{field} must be an ISO 8601 timestamp")
            return (
                utc.isoformat() if original.tzinfo is None else value,
                utc,
            )

        start_text, start = decode_time(schedule.active_from, "active_from")
        end_text = None
        if schedule.active_until is not None:
            end_text, end = decode_time(schedule.active_until, "active_until")
            if end <= start:
                raise ValueError("Guest Mode interval is invalid")
        if not isinstance(schedule.source, str) or not schedule.source:
            raise ValueError("Guest Mode source is invalid")
        updated_text = None
        if schedule.updated_at is not None:
            updated_text, _ = decode_time(schedule.updated_at, "updated_at")
        return GuestModeSchedule(
            active_from=start_text,
            active_until=end_text,
            source=schedule.source,
            updated_at=updated_text,
        )

    @property
    def initialized(self) -> bool:
        """Expose invalidated required state to the live request reconciler."""
        return self._initialized

    @property
    def schedule(self) -> GuestModeSchedule | None:
        return self._schedule

    @property
    def authoritative_available(self) -> bool:
        """Read-only signal for presentation; never relax request admission."""
        return self._initialized and not self._persistence_unavailable

    def status(self, now: Any | None = None) -> dict[str, Any]:
        """Return the current non-sensitive state and schedule."""
        if self._persistence_unavailable:
            raise HomeAssistantError(
                "Guest Mode persistence is unavailable; retry after storage recovery"
            )
        current = _as_utc(now or dt_util.utcnow())
        schedule = self._schedule
        if schedule is None:
            state = "inactive"
            active = scheduled = indefinite = False
        else:
            start = _parse_timestamp(self.hass, schedule.active_from, "active_from")
            end = (
                _parse_timestamp(self.hass, schedule.active_until, "active_until")
                if schedule.active_until is not None
                else None
            )
            active = start <= current and (end is None or current < end)
            scheduled = current < start
            indefinite = end is None
            state = (
                "active_indefinitely"
                if active and indefinite
                else "active"
                if active
                else "scheduled"
                if scheduled
                else "inactive"
            )
        if now is None and self.authoritative_available:
            if active and not self._last_observed_active:
                self._continuity_epoch = object()
            self._last_observed_active = active
        return {
            "state": state,
            "active_from": schedule.active_from if schedule else None,
            "active_until": schedule.active_until if schedule else None,
            "indefinite": indefinite,
            "currently_active": active,
            "scheduled": scheduled,
            "source": schedule.source if schedule else None,
            "updated_at": schedule.updated_at if schedule else None,
        }

    @property
    def continuity_activation(self) -> object | None:
        """Identify this interval without exposing or persisting a session identifier."""
        if not self.authoritative_available or not self.is_active():
            return None
        return self._continuity_epoch

    @property
    def access_epoch(self) -> object:
        """Invalidate in-flight private reads across a Guest Mode transition."""
        self.is_active()
        return self._continuity_epoch

    def is_active(self, now: Any | None = None) -> bool:
        return bool(self.status(now)["currently_active"])

    async def async_restrict(
        self,
        *,
        active_from: str | None = None,
        active_until: str | None = None,
        make_indefinite: bool = False,
        start_now: bool = False,
        now: Any | None = None,
    ) -> dict[str, Any]:
        """Apply a monotonic LLM restriction that can only widen the interval."""
        if not isinstance(start_now, bool):
            raise ValueError("start_now must be a boolean")
        if not isinstance(make_indefinite, bool):
            raise ValueError("make_indefinite must be a boolean")
        if start_now and active_from is not None:
            raise ValueError("start_now and active_from cannot be supplied together")
        async with self._mutation_lock:
            current = _as_utc(now or dt_util.utcnow())
            requested_start = (
                _parse_model_timestamp(self.hass, active_from, "active_from")
                if active_from is not None
                else current
            )
            requested_end = (
                _parse_model_timestamp(self.hass, active_until, "active_until")
                if active_until is not None
                else None
            )
            if requested_end is not None and requested_end <= requested_start:
                raise ValueError("active_until must be later than active_from")
            if (
                not make_indefinite
                and requested_end is not None
                and requested_end <= current
            ):
                raise ValueError("active_until must be in the future")
            existing = self._live_or_future_schedule(current)
            if existing is None:
                start = requested_start
                end = None if make_indefinite or active_until is None else requested_end
            else:
                existing_start = _parse_timestamp(
                    self.hass, existing.active_from, "active_from"
                )
                existing_end = (
                    _parse_timestamp(self.hass, existing.active_until, "active_until")
                    if existing.active_until is not None
                    else None
                )
                # Omitting the start while extending an existing restriction
                # must not activate a future window ahead of schedule.
                start = (
                    min(existing_start, requested_start)
                    if active_from is not None or start_now
                    else existing_start
                )
                if existing_end is None or make_indefinite:
                    end = None
                elif requested_end is None:
                    end = existing_end
                else:
                    end = max(existing_end, requested_end)
            schedule = self._schedule_value(start, end, "llm")
            await self._async_commit_schedule(schedule)
            with after_confirmed_mutation(
                "Guest Mode was saved. Refresh to read the schedule."
            ):
                return self.status(current)

    async def async_update_trusted(
        self,
        *,
        active_from: str | None = None,
        active_until: str | None = None,
        indefinite: bool = False,
        now: Any | None = None,
    ) -> dict[str, Any]:
        """Replace the interval from an authenticated HA control surface."""
        current = _as_utc(now or dt_util.utcnow())
        start = (
            _parse_timestamp(self.hass, active_from, "active_from", authored=True)
            if active_from is not None
            else current
        )
        end = (
            None
            if indefinite
            else _parse_timestamp(
                self.hass, active_until, "active_until", authored=True
            )
            if active_until is not None
            else None
        )
        if end is not None and end <= start:
            raise ValueError("active_until must be later than active_from")
        schedule = self._schedule_value(start, end, "home_assistant")
        async with self._mutation_lock:
            await self._async_commit_schedule(schedule)
            with after_confirmed_mutation(
                "Guest Mode was saved. Refresh to read the schedule."
            ):
                return self.status(current)

    async def async_disable_trusted(self) -> dict[str, Any]:
        """End or cancel Guest Mode from a trusted HA control surface."""
        async with self._mutation_lock:
            await self._async_commit_schedule(None)
            with after_confirmed_mutation(
                "Guest Mode was saved. Refresh to read the schedule."
            ):
                return self.status()

    async def async_backup_data(self) -> dict[str, Any]:
        """Return JSON-compatible Guest Mode state for a private agent backup."""
        if self._persistence_unavailable:
            raise HomeAssistantError(
                "Guest Mode persistence is unavailable; retry after storage recovery"
            )
        return {"schedule": asdict(self._schedule) if self._schedule else None}

    @staticmethod
    def validate_backup_data(value: Any) -> GuestModeSchedule | None:
        """Validate schedule data without mutating runtime state."""
        if not isinstance(value, Mapping) or set(value) != {"schedule"}:
            raise ValueError("Guest Mode backup is invalid")
        raw = value["schedule"]
        if raw is None:
            return None
        if not isinstance(raw, Mapping) or set(raw) != {
            "active_from",
            "active_until",
            "source",
            "updated_at",
        }:
            raise ValueError("Guest Mode schedule backup is invalid")
        schedule = GuestModeSchedule(**dict(raw))
        start = _parse_timestamp(None, schedule.active_from, "Guest Mode active_from")
        end = (
            _parse_timestamp(None, schedule.active_until, "Guest Mode active_until")
            if schedule.active_until is not None
            else None
        )
        if schedule.updated_at is not None:
            _parse_timestamp(None, schedule.updated_at, "Guest Mode updated_at")
        if not isinstance(schedule.source, str) or not schedule.source:
            raise ValueError("Guest Mode source is invalid")
        if end is not None and end <= start:
            raise ValueError("Guest Mode interval is invalid")
        return schedule

    async def async_replace_backup(self, schedule: GuestModeSchedule | None) -> None:
        """Replace durable Guest Mode state during an atomic agent restore."""
        async with self._mutation_lock:
            await self._async_commit_schedule(schedule)

    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Observe schedule changes and own one shared boundary timer while needed."""
        first_listener = not self._listeners
        self._listeners.add(listener)
        if first_listener:
            try:
                self._reschedule_transition()
            except Exception:
                # The watchdog can retry a missing boundary timer. The listener
                # must still get its unsubscribe callback even if both failed.
                _LOGGER.warning(
                    "Could not register Guest Mode transition notifications",
                    exc_info=True,
                )

        def remove() -> None:
            self._listeners.discard(listener)
            if not self._listeners:
                self._cancel_transition_timer()

        return remove

    @callback
    def _cancel_transition_timer(self) -> None:
        """Retire queued callbacks as well as the registered HA timer."""
        self._transition_token = None
        cancel, self._cancel_transition = self._cancel_transition, None
        clock_check, self._clock_check = self._clock_check, None
        if clock_check is not None:
            clock_check.cancel()
        if cancel is not None:
            cancel()

    @callback
    def _reschedule_transition(self) -> None:
        """Track the next UTC boundary and reconcile wall-clock corrections."""
        self._cancel_transition_timer()
        if not self._listeners or not self.authoritative_available:
            return
        schedule = self._schedule
        if schedule is None:
            return
        now = dt_util.utcnow()
        boundaries = [_parse_timestamp(self.hass, schedule.active_from, "active_from")]
        if schedule.active_until is not None:
            boundaries.append(
                _parse_timestamp(self.hass, schedule.active_until, "active_until")
            )
        future = [boundary for boundary in boundaries if now < boundary]
        token = self._transition_token = object()

        @callback
        def check_clock() -> None:
            if self._transition_token is not token:
                return
            current = dt_util.utcnow()
            remaining = sum(current < boundary for boundary in boundaries)
            if remaining != len(future) or (
                remaining and self._cancel_transition is None
            ):
                try:
                    self._notify()
                except Exception:
                    _LOGGER.warning(
                        "Could not reschedule Guest Mode transition notifications",
                        exc_info=True,
                    )
            else:
                self._clock_check = self.hass.loop.call_later(
                    _CLOCK_RECONCILE_SECONDS, check_clock
                )

        # A monotonic watchdog survives backwards wall-clock jumps, including
        # after the final boundary. It exists only for observed schedules.
        self._clock_check = self.hass.loop.call_later(
            _CLOCK_RECONCILE_SECONDS, check_clock
        )
        if not future:
            return
        next_boundary = min(future)

        @callback
        def transition(_now: datetime) -> None:
            if self._transition_token is not token:
                return
            self._transition_token = None
            self._cancel_transition = None
            if not self._listeners or not self.authoritative_available:
                return
            if dt_util.utcnow() < next_boundary:
                # A clock adjustment must not announce a transition early.
                self._reschedule_transition()
                return
            self._notify()

        self._cancel_transition = async_track_point_in_utc_time(
            self.hass, transition, next_boundary
        )

    @staticmethod
    def _schedule_value(start: Any, end: Any | None, source: str) -> GuestModeSchedule:
        return GuestModeSchedule(
            active_from=_as_utc(start).isoformat(),
            active_until=_as_utc(end).isoformat() if end is not None else None,
            source=source,
            updated_at=dt_util.utcnow().isoformat(),
        )

    async def _async_commit_schedule(self, schedule: GuestModeSchedule | None) -> None:
        """Persist one schedule before publishing it to live Guest Mode readers."""
        payload = {"schedule": asdict(schedule) if schedule is not None else None}

        committed = False

        def publish() -> None:
            nonlocal committed
            self._schedule = schedule
            self._persistence_unavailable = False
            self._initialized = True
            committed = True

        async def reconcile() -> None:
            data = await self._store.async_load()
            durable = self._decode_stored_schedule(data)
            self._schedule = durable
            self._persistence_unavailable = False
            self._initialized = True

        def invalidate() -> None:
            self._persistence_unavailable = True
            self._initialized = False

        previous = self._schedule
        was_available = self.authoritative_available
        settled = False
        try:
            await _async_settle_transactional_save(
                self._store.async_save(payload),
                lambda: None,
                publish,
                reconcile,
                invalidate,
            )
            settled = True
        finally:
            if self.authoritative_available != was_available or (
                self._schedule != previous
                and not self._continuously_active(previous, self._schedule)
            ):
                self._continuity_epoch = object()
            # A failed write followed by a failed authoritative readback can
            # leave the old in-memory schedule unchanged but untrustworthy.
            # Notify once on that availability edge and retire obsolete timers.
            if (
                committed
                or self._schedule != previous
                or self.authoritative_available != was_available
            ):
                if settled:
                    with after_confirmed_mutation(
                        "Guest Mode was saved, but transition notifications could not "
                        "be scheduled. Reload the integration to restore notifications."
                    ):
                        self._notify()
                else:
                    # An observer failure must not replace failed-write evidence
                    # or consume the original cancellation.
                    try:
                        self._notify()
                    except Exception:
                        _LOGGER.warning(
                            "Could not notify Guest Mode listeners during save recovery"
                        )

    def _continuously_active(
        self,
        previous: GuestModeSchedule | None,
        current: GuestModeSchedule | None,
    ) -> bool:
        """Keep the activation identity when a write leaves Guest Mode active."""
        now = dt_util.utcnow()
        return all(
            schedule is not None
            and _parse_timestamp(self.hass, schedule.active_from, "active_from") <= now
            and (
                schedule.active_until is None
                or now
                < _parse_timestamp(self.hass, schedule.active_until, "active_until")
            )
            for schedule in (previous, current)
        )

    def _live_or_future_schedule(self, now: Any) -> GuestModeSchedule | None:
        if self._persistence_unavailable:
            raise HomeAssistantError(
                "Guest Mode persistence is unavailable; retry after storage recovery"
            )
        schedule = self._schedule
        if schedule is None or schedule.active_until is None:
            return schedule
        end = _parse_timestamp(self.hass, schedule.active_until, "active_until")
        return schedule if now < end else None

    def _notify(self) -> None:
        try:
            if self.authoritative_available:
                self.is_active()
            self._reschedule_transition()
        finally:
            for listener in tuple(self._listeners):
                try:
                    listener()
                except Exception as err:
                    _LOGGER.warning(
                        "Guest Mode listener failed (%s)", type(err).__name__
                    )


async def async_stage_guest_mode_journal_recovery(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    schedule: GuestModeSchedule | None,
) -> None:
    """Bootstrap a rejected schedule from validated full-agent recovery state."""
    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    if not gate.owns_exclusive() or not gate.recovery_required:
        raise RuntimeError(
            "Guest Mode recovery requires exclusive quarantined maintenance"
        )
    gate.require_available()
    payload = {"schedule": asdict(schedule) if schedule is not None else None}
    GuestModeManager.validate_backup_data(payload)
    await GuestModeManager(hass, entry_id, subentry_id)._store.async_save(payload)


async def async_get_guest_mode(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> GuestModeManager:
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared(
        maintenance=True
    ):
        managers: dict[tuple[str, str], GuestModeManager] = hass.data.setdefault(
            _MANAGERS, {}
        )
        key = (entry_id, subentry_id)
        if key not in managers:
            managers[key] = GuestModeManager(hass, entry_id, subentry_id)
        manager = managers[key]
        await manager.async_initialize()
        return manager


def get_loaded_guest_mode(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> GuestModeManager | None:
    return cast(
        GuestModeManager | None,
        hass.data.get(_MANAGERS, {}).get((entry_id, subentry_id)),
    )


def resolve_guest_policy(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    manager: GuestModeManager | None,
    configured_tools: Sequence[Mapping[str, Any]] = (),
    *,
    exposed_entities: Sequence[Mapping[str, Any]] | None = None,
) -> GuestCapabilityPolicy:
    """Resolve one restrictive policy from the current Guest state and config."""
    if manager is None or not manager.is_active():
        return GuestCapabilityPolicy.unrestricted()
    return resolve_saved_guest_policy(
        hass, options, configured_tools, exposed_entities=exposed_entities
    )


def resolve_saved_guest_policy(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    configured_tools: Sequence[Mapping[str, Any]] = (),
    *,
    exposed_entities: Sequence[Mapping[str, Any]] | None = None,
) -> GuestCapabilityPolicy:
    """Resolve the policy as enforced during an active interval."""
    if CONF_GUEST_POLICY_VERSION not in options:
        if exposed_entities is None:
            return _resolve_legacy_policy(hass, options, configured_tools)
        return _resolve_legacy_policy(
            hass, options, configured_tools, exposed_entities=exposed_entities
        )
    if has_current_guest_policy(options) and not guest_policy_repair_fields(options):
        if exposed_entities is None:
            return _resolve_exclusion_policy(hass, options, configured_tools)
        return _resolve_exclusion_policy(
            hass,
            options,
            configured_tools,
            exposed_entities=exposed_entities,
        )
    return GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset(),
        controllable_entity_ids=frozenset(),
        configured_tool_names=frozenset(),
        personal_memory_read=False,
        personal_memory_write=False,
        shared_memory_read=False,
        shared_memory_write=False,
        archive_access=False,
        archive_retention=False,
        knowledge_access=False,
        temporary_memory=False,
        skills=False,
        web_search=False,
        private_capabilities=False,
    )


def _resolve_legacy_policy(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    configured_tools: Sequence[Mapping[str, Any]],
    *,
    exposed_entities: Sequence[Mapping[str, Any]] | None = None,
) -> GuestCapabilityPolicy:
    """Preserve the pre-v2 allow-list policy without broadening access."""
    baseline = _guest_exposure_ids(hass, exposed_entities)
    readable = _resolve_legacy_entity_ids(
        hass, options, control=False, entity_ids=baseline
    )
    controllable = (
        _resolve_legacy_entity_ids(hass, options, control=True, entity_ids=baseline)
        & readable
    )
    from .function_groups import (
        effective_configured_function_names,
        safe_function_groups,
    )

    tools = [dict(tool) for tool in configured_tools]
    groups = safe_function_groups(options, tools)
    effective_names = effective_configured_function_names(options, tools, groups)
    membership = {name: group for group in groups for name in group["functions"]}
    guest_tools = frozenset(
        str(tool.get("spec", {}).get("name"))
        for tool in configured_tools
        if tool.get("guest_allowed", False) is True
        and isinstance(tool.get("spec"), Mapping)
        and isinstance(tool.get("spec", {}).get("name"), str)
        and (
            tool.get("spec", {}).get("name") not in membership
            or membership[str(tool.get("spec", {}).get("name"))].get("guest_allowed")
            is True
        )
        and tool["spec"]["name"] in effective_names
        and classify_tool(tool) <= FunctionSecurity.CONTROL
    )
    return GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset(readable),
        controllable_entity_ids=frozenset(controllable),
        configured_tool_names=guest_tools,
        legacy_function_flags=True,
        personal_memory_read=False,
        personal_memory_write=False,
        shared_memory_read=options.get(CONF_GUEST_SHARED_MEMORY_READ) is True,
        shared_memory_write=options.get(CONF_GUEST_SHARED_MEMORY_WRITE) is True,
        archive_access=False,
        archive_retention=False,
        knowledge_access=options.get(CONF_GUEST_KNOWLEDGE_ENABLED) is True,
        temporary_memory=False,
        skills=False,
        web_search=False,
        private_capabilities=False,
    )


def _guest_exposure_ids(
    hass: HomeAssistant, exposed_entities: Sequence[Mapping[str, Any]] | None
) -> set[str]:
    exposed = (
        exposed_entities if exposed_entities is not None else get_exposed_entities(hass)
    )
    return {
        item["entity_id"]
        for item in exposed
        if isinstance(item, Mapping) and isinstance(item.get("entity_id"), str)
    }


def _resolve_exclusion_policy(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    configured_tools: Sequence[Mapping[str, Any]],
    *,
    exposed_entities: Sequence[Mapping[str, Any]] | None = None,
) -> GuestCapabilityPolicy:
    """Resolve v2 against HA's normal assistant exposure, then subtract denies."""
    baseline = _guest_exposure_ids(hass, exposed_entities)
    readable = baseline - resolve_guest_selector_entity_ids(
        hass,
        baseline,
        entities=options.get(CONF_GUEST_EXCLUDED_ENTITIES, ()),
        domains=options.get(CONF_GUEST_EXCLUDED_DOMAINS, ()),
        areas=options.get(CONF_GUEST_EXCLUDED_AREAS, ()),
        labels=options.get(CONF_GUEST_EXCLUDED_LABELS, ()),
    )
    controllable = set(readable)
    if options.get(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS) is True:
        controllable -= resolve_guest_selector_entity_ids(
            hass,
            baseline,
            entities=options.get(CONF_GUEST_CONTROL_EXCLUDED_ENTITIES, ()),
            domains=options.get(CONF_GUEST_CONTROL_EXCLUDED_DOMAINS, ()),
            areas=options.get(CONF_GUEST_CONTROL_EXCLUDED_AREAS, ()),
            labels=options.get(CONF_GUEST_CONTROL_EXCLUDED_LABELS, ()),
        )

    configured_by_name = {
        str(tool["spec"]["name"]): tool
        for tool in configured_tools
        if isinstance(tool.get("spec"), Mapping)
        and isinstance(tool["spec"].get("name"), str)
    }
    from .function_groups import (
        effective_configured_function_names,
        safe_function_groups,
    )

    tools = [dict(tool) for tool in configured_by_name.values()]
    groups = safe_function_groups(options, tools)
    effective_names = effective_configured_function_names(options, tools, groups)
    function_policy = options.get(CONF_GUEST_FUNCTION_POLICY, "off")
    if function_policy == "on":
        guest_tools = effective_names
    elif function_policy == "custom":
        guest_tools = _string_set(options.get(CONF_GUEST_ALLOWED_FUNCTION_NAMES, ()))
        selected_groups = _string_set(options.get(CONF_GUEST_ALLOWED_GROUP_IDS, ()))
        guest_tools.update(
            name
            for group in groups
            if group["id"] in selected_groups
            for name in group["functions"]
        )
        guest_tools &= effective_names
    else:
        guest_tools = set()
    guest_tools = {
        name
        for name in guest_tools
        if classify_tool(configured_by_name[name]) <= FunctionSecurity.CONTROL
    }

    knowledge_policy = options.get(CONF_GUEST_KNOWLEDGE_POLICY, "off")
    knowledge_sources = (
        frozenset(_string_set(options.get(CONF_GUEST_KNOWLEDGE_SOURCE_IDS, ())))
        if knowledge_policy == "custom"
        else None
    )
    memory_policy = options.get(CONF_GUEST_SHARED_MEMORY_POLICY, "off")
    return GuestCapabilityPolicy(
        True,
        readable_entity_ids=frozenset(readable),
        controllable_entity_ids=frozenset(controllable),
        configured_tool_names=frozenset(guest_tools),
        knowledge_source_ids=knowledge_sources,
        personal_memory_read=False,
        personal_memory_write=False,
        shared_memory_read=memory_policy in ("read_only", "read_write"),
        shared_memory_write=memory_policy == "read_write",
        archive_access=False,
        archive_retention=False,
        knowledge_access=knowledge_policy == "on" or bool(knowledge_sources),
        temporary_memory=False,
        skills=False,
        web_search=options.get(CONF_GUEST_WEB_SEARCH, DEFAULT_GUEST_WEB_SEARCH) is True,
        private_capabilities=False,
    )


GUEST_MODE_RESTRICT_TOOL_NAME = runtime_function_tool_name("guest_mode", "restrict")


def validate_guest_activation_arguments(arguments: object) -> None:
    """Validate opt-in Guest activation before generic tool coercion."""
    properties = guest_mode_restrict_tool()["spec"]["parameters"]["properties"]
    if not isinstance(arguments, Mapping):
        raise ValueError("Guest Mode activation arguments must be an object")
    if arguments.keys() - properties.keys():
        raise ValueError("Unknown Guest Mode activation arguments")
    for field, value in arguments.items():
        expected = properties[field]["type"]
        if not isinstance(value, str if expected == "string" else bool):
            raise ValueError(f"{field} must be a {expected}")


def guest_mode_restrict_tool() -> dict[str, Any]:
    """Return the structurally one-way model tool."""
    return {
        "spec": {
            "name": GUEST_MODE_RESTRICT_TOOL_NAME,
            "description": (
                "Enable, start sooner, or extend Guest Mode; never weaken it. "
                "For immediate activation use start_now=true, including over a future schedule. "
                "Without a start argument, preserve an existing active/future start; "
                "otherwise start now. Existing expiry is retained unless extended or made indefinite."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "active_from": {
                        "type": "string",
                        "description": "ISO 8601 start; may only move an existing start earlier. Do not combine with start_now=true.",
                    },
                    "active_until": {
                        "type": "string",
                        "description": "ISO 8601 expiry; extensions only.",
                    },
                    "start_now": {
                        "type": "boolean",
                        "description": "Use true to activate immediately using backend time. Do not supply active_from with true.",
                    },
                    "make_indefinite": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
        },
        "function": {"type": "guest_mode", "operation": "restrict"},
    }


def guest_policy_editor_snapshot(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    configured_tools: Sequence[Mapping[str, Any]],
    *,
    exposed_entities: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return a v2 editor draft, conservatively translating legacy settings."""
    activation_enabled = options.get(CONF_GUEST_MODE_ENABLED) is True
    if has_current_guest_policy(options):
        separate_control = options.get(CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS, False)
        return {
            CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
            CONF_GUEST_MODE_ENABLED: activation_enabled,
            CONF_GUEST_WEB_SEARCH: (
                options.get(CONF_GUEST_WEB_SEARCH, DEFAULT_GUEST_WEB_SEARCH) is True
            ),
            **{
                key: _guest_exclusion_editor_values(key, options.get(key, []))
                for key in GUEST_EXCLUSION_FIELDS
            },
            **{
                key: sorted(_string_set(options.get(key, ())))
                for key in (
                    CONF_GUEST_KNOWLEDGE_SOURCE_IDS,
                    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
                    CONF_GUEST_ALLOWED_GROUP_IDS,
                )
            },
            CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS: separate_control is not False,
            CONF_GUEST_KNOWLEDGE_POLICY: options.get(
                CONF_GUEST_KNOWLEDGE_POLICY, "off"
            ),
            CONF_GUEST_FUNCTION_POLICY: options.get(CONF_GUEST_FUNCTION_POLICY, "off"),
            CONF_GUEST_SHARED_MEMORY_POLICY: options.get(
                CONF_GUEST_SHARED_MEMORY_POLICY, "off"
            ),
        }

    baseline = _guest_exposure_ids(hass, exposed_entities)
    baseline.update(getattr(er.async_get(hass), "entities", {}))
    # An unrecognized stored version is blocked by the runtime. Starting with
    # no legacy grants keeps its conversion draft conservative as well.
    if CONF_GUEST_POLICY_VERSION in options:
        options = {}
    readable = _resolve_legacy_entity_ids(
        hass, options, control=False, entity_ids=baseline
    )
    controllable = (
        _resolve_legacy_entity_ids(hass, options, control=True, entity_ids=baseline)
        & readable
    )
    legacy_tools = _resolve_legacy_policy(hass, options, configured_tools)
    shared_read = options.get(CONF_GUEST_SHARED_MEMORY_READ) is True
    shared_write = options.get(CONF_GUEST_SHARED_MEMORY_WRITE) is True
    return {
        CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        CONF_GUEST_MODE_ENABLED: activation_enabled,
        CONF_GUEST_WEB_SEARCH: False,
        CONF_GUEST_EXCLUDED_ENTITIES: sorted(baseline - readable),
        CONF_GUEST_EXCLUDED_DOMAINS: [],
        CONF_GUEST_EXCLUDED_AREAS: [],
        CONF_GUEST_EXCLUDED_LABELS: [],
        CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS: readable != controllable,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES: sorted(readable - controllable),
        CONF_GUEST_CONTROL_EXCLUDED_DOMAINS: [],
        CONF_GUEST_CONTROL_EXCLUDED_AREAS: [],
        CONF_GUEST_CONTROL_EXCLUDED_LABELS: [],
        CONF_GUEST_KNOWLEDGE_POLICY: (
            "on" if options.get(CONF_GUEST_KNOWLEDGE_ENABLED) is True else "off"
        ),
        CONF_GUEST_KNOWLEDGE_SOURCE_IDS: [],
        CONF_GUEST_FUNCTION_POLICY: (
            "custom" if legacy_tools.configured_tool_names else "off"
        ),
        CONF_GUEST_ALLOWED_FUNCTION_NAMES: sorted(
            legacy_tools.configured_tool_names or ()
        ),
        CONF_GUEST_ALLOWED_GROUP_IDS: [],
        # A legacy write-only combination has no v2 equivalent and maps to Off,
        # avoiding a silent grant of read access.
        CONF_GUEST_SHARED_MEMORY_POLICY: (
            "read_write"
            if shared_read and shared_write
            else "read_only"
            if shared_read
            else "off"
        ),
    }


def unresolved_guest_exclusions(
    hass: HomeAssistant, options: Mapping[str, Any]
) -> list[str]:
    """Return saved IDs absent from their authoritative registry."""
    if not has_current_guest_policy(options):
        return []
    entities = hass.data.get(er.DATA_REGISTRY)
    areas = hass.data.get(ar.DATA_REGISTRY)
    labels = hass.data.get(lr.DATA_REGISTRY)
    unresolved: set[str] = set()
    for field in GUEST_EXCLUSION_FIELDS:
        for value in _string_set(options.get(field)):
            if not valid_guest_exclusion(field, value):
                continue
            if field.endswith("_entities"):
                if (
                    entities is not None
                    and entities.async_get(value) is None
                    and hass.states.get(value) is None
                ):
                    unresolved.add(value)
            elif field.endswith("_areas"):
                if areas is not None and areas.async_get_area(value) is None:
                    unresolved.add(value)
            elif (
                field.endswith("_labels")
                and labels is not None
                and labels.async_get_label(value) is None
            ):
                unresolved.add(value)
    return sorted(unresolved)


def _effective_guest_entity_area(
    hass: HomeAssistant, entity: Any, device: Any
) -> str | None:
    """Respect entity overrides and HA child-device area inheritance."""
    if area_id := getattr(entity, "area_id", None):
        return cast(str, area_id)
    if device is None:
        return None
    # Child-device inheritance is unavailable on our oldest supported HA.
    if resolver := getattr(dr, "async_get_effective_area_id", None):
        return cast(str | None, resolver(hass, device))
    return cast(str | None, getattr(device, "area_id", None))


def _resolve_legacy_entity_ids(
    hass: HomeAssistant,
    options: Mapping[str, Any],
    *,
    control: bool,
    entity_ids: set[str] | None = None,
) -> set[str]:
    prefix = "controllable" if control else "readable"
    entity_key = (
        CONF_GUEST_CONTROLLABLE_ENTITIES if control else CONF_GUEST_READABLE_ENTITIES
    )
    domain_key = (
        CONF_GUEST_CONTROLLABLE_DOMAINS if control else CONF_GUEST_READABLE_DOMAINS
    )
    area_key = CONF_GUEST_CONTROLLABLE_AREAS if control else CONF_GUEST_READABLE_AREAS
    label_key = (
        CONF_GUEST_CONTROLLABLE_LABELS if control else CONF_GUEST_READABLE_LABELS
    )
    explicit = _string_set(options.get(entity_key, ()))
    domains = _string_set(options.get(domain_key, ()))
    areas = _string_set(options.get(area_key, ()))
    labels = _string_set(options.get(label_key, ()))
    if not (explicit or domains or areas or labels):
        return set()
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    allowed: set[str] = set()
    candidates = (
        (state.entity_id for state in hass.states.async_all())
        if entity_ids is None
        else entity_ids
    )
    for entity_id in candidates:
        registry_entry = entity_registry.async_get(entity_id)
        device = (
            device_registry.async_get(registry_entry.device_id)
            if registry_entry is not None and registry_entry.device_id
            else None
        )
        effective_area = _effective_guest_entity_area(hass, registry_entry, device)
        entity_areas = {effective_area} if effective_area else set()
        entity_labels = set(getattr(registry_entry, "labels", ()) or ()) | set(
            getattr(device, "labels", ()) or ()
        )
        area = area_registry.async_get_area(effective_area) if effective_area else None
        entity_labels.update(getattr(area, "labels", ()) or ())
        if (
            entity_id in explicit
            or entity_id.partition(".")[0] in domains
            or bool(entity_areas & areas)
            or bool(entity_labels & labels)
        ):
            allowed.add(entity_id)
    _LOGGER.debug("Resolved %d Guest %s entities", len(allowed), prefix)
    return allowed


_PENDING_GUEST_ROLLBACKS = f"{DOMAIN}.pending_guest_rollbacks"


@contextmanager
def follow_guest_renames_for_rollback(
    hass: HomeAssistant, rollback: dict[str, Any]
) -> Iterator[None]:
    """Track renames even if a pending configuration removed the old selectors."""
    pending: dict[int, dict[str, Any]] = hass.data.setdefault(
        _PENDING_GUEST_ROLLBACKS, {}
    )
    pending[id(rollback)] = rollback
    try:
        yield
    finally:
        del pending[id(rollback)]


def _rename_guest_selectors(candidate: dict[str, Any], old: str, new: str) -> bool:
    changed = False
    for key in (
        CONF_GUEST_EXCLUDED_ENTITIES,
        CONF_GUEST_CONTROL_EXCLUDED_ENTITIES,
        CONF_GUEST_READABLE_ENTITIES,
        CONF_GUEST_CONTROLLABLE_ENTITIES,
    ):
        selectors = candidate.get(key)
        if isinstance(selectors, (list, tuple)) and old in selectors:
            candidate[key] = [
                new if selector == old else selector for selector in selectors
            ]
            changed = True
    return changed


def async_setup_guest_entity_renames(hass: HomeAssistant) -> None:
    """Follow Home Assistant entity renames for saved individual exclusions."""
    from .live_subentry_updates import update_live_subentry

    listener_key = f"{DOMAIN}.guest_entity_renames"
    if listener_key in hass.data:
        return

    @callback
    def renamed(event: Event[Any]) -> None:
        changes = event.data.get("changes", {})
        old = changes.get("entity_id") if isinstance(changes, Mapping) else None
        new = event.data.get("entity_id")
        if (
            event.data.get("action") != "update"
            or not isinstance(old, str)
            or not isinstance(new, str)
            or old == new
        ):
            return
        for rollback in hass.data.get(_PENDING_GUEST_ROLLBACKS, {}).values():
            _rename_guest_selectors(rollback, old, new)
        for entry in hass.config_entries.async_entries(DOMAIN):
            for subentry in tuple(entry.subentries.values()):
                candidate = dict(subentry.data)
                if _rename_guest_selectors(candidate, old, new):
                    update_live_subentry(hass, entry, subentry, data=candidate)

    hass.data[listener_key] = hass.bus.async_listen(
        er.EVENT_ENTITY_REGISTRY_UPDATED, renamed
    )


def resolve_guest_selector_entity_ids(
    hass: HomeAssistant,
    candidates: set[str],
    *,
    entities: Any = (),
    domains: Any = (),
    areas: Any = (),
    labels: Any = (),
    devices: Any = (),
) -> set[str]:
    """Resolve a union of selector matches, limited to candidate entities."""
    explicit = _string_set(entities)
    selected_domains = _string_set(domains)
    selected_areas = _string_set(areas)
    selected_labels = _string_set(labels)
    selected_devices = _string_set(devices)
    if not candidates or not (
        explicit
        or selected_domains
        or selected_areas
        or selected_labels
        or selected_devices
    ):
        return set()
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    area_registry = ar.async_get(hass)
    matched: set[str] = set()
    for entity_id in candidates:
        registry_entry = entity_registry.async_get(entity_id)
        device = (
            device_registry.async_get(registry_entry.device_id)
            if registry_entry is not None and registry_entry.device_id
            else None
        )
        effective_area = _effective_guest_entity_area(hass, registry_entry, device)
        entity_areas = {effective_area} if effective_area else set()
        entity_labels = set(getattr(registry_entry, "labels", ()) or ()) | set(
            getattr(device, "labels", ()) or ()
        )
        # Only exclusions inherit parent labels. A routing hub (via_device_id)
        # is not a parent, and legacy allow-lists must never grant new access.
        if selected_labels and (parent_id := getattr(device, "parent_device_id", None)):
            parent = device_registry.async_get(parent_id)
            entity_labels.update(getattr(parent, "labels", ()) or ())
        area = area_registry.async_get_area(effective_area) if effective_area else None
        entity_labels.update(getattr(area, "labels", ()) or ())
        if (
            entity_id in explicit
            or entity_id.partition(".")[0] in selected_domains
            or bool(entity_areas & selected_areas)
            or bool(entity_labels & selected_labels)
            or bool(
                registry_entry is not None
                and registry_entry.device_id in selected_devices
            )
        ):
            matched.add(entity_id)
    return matched


def guest_arguments_allowed_runtime(
    hass: HomeAssistant,
    value: Any,
    policy: GuestCapabilityPolicy,
    *,
    control: bool,
    require_entity_selector: bool = False,
) -> bool:
    """Resolve HA selectors and require every selected entity to be guest-safe."""
    if not policy.guest_active:
        return True

    if control:
        from .ha_actions import _TARGET_KEYS, resolve_action_entity_ids

        def normalized(item: Any) -> Any:
            if isinstance(item, Mapping):
                result = {key: normalized(child) for key, child in item.items()}
                domain, service = (
                    item.get("domain"),
                    item.get("service", item.get("action")),
                )
                if isinstance(service, str) and "." in service:
                    domain, _, service = service.partition(".")
                if isinstance(domain, str) and isinstance(service, str):
                    data = item.get("data", item.get("service_data", item))
                    if isinstance(data, Mapping):
                        data = {**item, **data}
                    target = item.get("target")
                    entities = resolve_action_entity_ids(
                        hass, domain, service, data, target
                    )
                    if entities:
                        for key in _TARGET_KEYS:
                            result.pop(key, None)
                        for key in ("data", "service_data", "target"):
                            if isinstance(result.get(key), Mapping):
                                result[key] = {
                                    name: child
                                    for name, child in result[key].items()
                                    if name not in _TARGET_KEYS
                                }
                        result["entity_id"] = sorted(entities)
                return result
            if isinstance(item, list):
                return [normalized(child) for child in item]
            return item

        value = normalized(value)

    selected: dict[str, set[str]] = {
        "areas": set(),
        "devices": set(),
        "floors": set(),
        "labels": set(),
    }
    explicit_entity_selector = False

    def string_values(item: Any) -> set[str]:
        values = item if isinstance(item, list) else [item]
        return {
            part.strip()
            for entry in values
            if isinstance(entry, str)
            for part in entry.split(",")
            if part.strip()
        }

    def collect(item: Any) -> None:
        nonlocal explicit_entity_selector
        if isinstance(item, Mapping):
            for key, child in item.items():
                normalized = str(key).lower()
                if normalized in {
                    "entity_id",
                    "entity_ids",
                    "statistic_id",
                    "statistic_ids",
                } and string_values(child):
                    explicit_entity_selector = True
                bucket = (
                    "areas"
                    if normalized in {"area_id", "area_ids"}
                    else "devices"
                    if normalized in {"device_id", "device_ids"}
                    else "floors"
                    if normalized in {"floor_id", "floor_ids"}
                    else "labels"
                    if normalized in {"label_id", "label_ids"}
                    else None
                )
                if bucket is not None:
                    selected[bucket].update(string_values(child))
                else:
                    collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)

    collect(value)
    if (
        require_entity_selector
        and not explicit_entity_selector
        and not any(selected.values())
    ):
        return False
    allows = policy.allows_entity_control if control else policy.allows_entity_read
    if any(selected.values()):
        # Resolve with HA's service-target rules. Assist exposure is intentionally
        # not a candidate filter: an area, device, floor, or label can also target
        # unexposed entities, which must fail the Guest policy check below.
        target_selection = target_helpers.TargetSelection(
            {
                "area_id": list(selected["areas"]),
                "device_id": list(selected["devices"]),
                "floor_id": list(selected["floors"]),
                "label_id": list(selected["labels"]),
            }
        )
        referenced = target_helpers.async_extract_referenced_entity_ids(
            hass,
            target_selection,
        )
        matched = referenced.referenced | referenced.indirectly_referenced
        if not matched or not all(allows(entity_id) for entity_id in matched):
            return False

    broad_keys = {
        "area_id",
        "area_ids",
        "device_id",
        "device_ids",
        "floor_id",
        "floor_ids",
        "label_id",
        "label_ids",
    }

    def inspect(item: Any, key: str | None = None) -> bool:
        if isinstance(item, Mapping):
            if control:
                domain, service = item.get("domain"), item.get("service")
                action_name = item.get("action", service)
                if isinstance(action_name, str) and "." in action_name:
                    domain, _, service = action_name.partition(".")
                if isinstance(domain, str) and isinstance(service, str):
                    domain, service = domain.lower(), service.lower()
                    from .ha_actions import _service_participants

                    generic = domain == "homeassistant" and service in {
                        "turn_on",
                        "turn_off",
                        "toggle",
                        "update_entity",
                    }
                    internal = domain == DOMAIN and service == "call_function"
                    if (
                        not generic
                        and not internal
                        and _service_participants(hass, domain, service, set()) is None
                    ):
                        return False
            return all(
                inspect(child, str(child_key).lower())
                for child_key, child in item.items()
                if str(child_key).lower() not in broad_keys
            )
        if isinstance(item, list):
            return all(inspect(child, key) for child in item)
        if key in {"entity_id", "entity_ids", "statistic_id", "statistic_ids"}:
            values = string_values(item)
            return bool(values) and all(allows(entity_id) for entity_id in values)
        return True

    return inspect(value)


def _guest_exclusion_editor_values(field: str, values: Any) -> list[str]:
    """Keep recognizable selectors in the explicit repair draft."""
    candidates = [values] if isinstance(values, str) else values
    return sorted(
        {
            value.strip()
            for value in _string_set(candidates)
            if valid_guest_exclusion(field, value.strip())
        }
    )


def _string_set(value: Any) -> set[str]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        return set()
    return {item for item in value if isinstance(item, str) and item}


def _parse_model_timestamp(hass: HomeAssistant, value: str, field: str) -> datetime:
    """Require a time of day in addition to the ISO date."""
    if not isinstance(value, str) or not any(marker in value for marker in "Tt "):
        raise ValueError(f"{field} must be an ISO 8601 timestamp with a time of day")
    return _parse_timestamp(hass, value, field, authored=True)


def _parse_timestamp(
    hass: HomeAssistant | None, value: str, field: str, *, authored: bool = False
) -> datetime:
    parsed = parse_datetime(value) if isinstance(value, str) else None
    if parsed is None:
        if hass is None:
            raise ValueError(f"{field} is invalid")
        raise ValueError(f"{field} must be an ISO 8601 timestamp")
    if parsed.tzinfo is None:
        if hass is None:
            raise ValueError(f"{field} is invalid")
        zone = dt_util.get_time_zone(hass.config.time_zone)
        if zone is None:
            raise ValueError("Home Assistant timezone is unavailable")
        if authored:
            from .local_time import wall_time_instants

            try:
                candidates = wall_time_instants(parsed, zone)
            except (OverflowError, ValueError) as err:
                raise ValueError(f"{field} is outside the supported range") from err
            if not candidates:
                raise ValueError(f"{field} does not exist in Home Assistant's timezone")
            if len(candidates) != 1:
                raise ValueError(
                    f"{field} occurs twice in Home Assistant's timezone; specify a UTC offset"
                )
            return candidates.pop()
        parsed = parsed.replace(tzinfo=zone)
    return _as_utc(parsed, field=field)


def _as_utc(value: datetime, *, field: str = "timestamp") -> datetime:
    if value.tzinfo is None:
        raise ValueError(f"{field} must include timezone information")
    try:
        return dt_util.as_utc(value)
    except OverflowError as err:
        raise ValueError(
            f"{field} is outside the supported UTC timestamp range"
        ) from err
