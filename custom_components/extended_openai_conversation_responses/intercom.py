"""Targeted Assist Satellite announcements with non-interrupting delivery."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from hmac import compare_digest, digest
import json
import logging
import math
import re
from secrets import token_bytes
import time
from typing import Any, TypedDict, cast
from uuid import uuid4

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.const import (
    ATTR_FRIENDLY_NAME,
    ATTR_SUPPORTED_FEATURES,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Context, Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
    label_registry as lr,
)
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .broadcast_input import (
    DEFAULT_TTL_SECONDS,
    MAX_BROADCAST_MESSAGE_CHARACTERS as MAX_BROADCAST_MESSAGE_CHARACTERS,
    MAX_BROADCAST_TARGETS,
    BroadcastSelectors,
    validate_broadcast_input,
)
from .entity_context_cache import resolve_entity_aliases
from .global_runtime import global_runtime_available, require_global_runtime
from .ha_permissions import require_active_ha_context
from .intercom_permissions import (
    NO_BROADCAST_TARGETS,
    async_broadcast_user,
    require_broadcast_targets,
)
from .operation_settlement import async_settle_owned_operation
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .request_origin import registered_satellite
from .strict_store import STORE_ENVELOPE_ERRORS, PropagatingWriteStore

DOMAIN = "extended_openai_conversation_responses"
DATA_KEY = f"{DOMAIN}.intercom"
STORAGE_KEY = f"{DOMAIN}.broadcast"
STORAGE_VERSION = 1
HISTORY_LIMIT = 50
MAX_BROADCAST_MESSAGES = 100
MAX_BROADCAST_DELIVERIES = 256
MAX_BROADCAST_QUEUE_PER_TARGET = 16
IDLE_STABILITY_SECONDS = 0.5
ANNOUNCE_TIMEOUT_SECONDS = 120
MAX_ANNOUNCE_TIMEOUT_SECONDS = 900
RETRY_WINDOW_SECONDS = 600
MAX_RETRY_ADMISSIONS = 512
# Matches Home Assistant's AssistSatelliteEntityFeature.ANNOUNCE without importing
# the Assist Satellite entity module (which eagerly imports the TTS/media stack).
ANNOUNCE_FEATURE = 1
_LOGGER = logging.getLogger(__name__)
_WHOLE_HOME_ALIASES = {
    "everyone",
    "everywhere",
    "whole home",
    "the whole house",
    "all devices",
    "all speakers",
}
_TERMINAL = frozenset({"delivered", "failed", "expired", "uncertain"})


def _announcement_timeout_seconds(message: str) -> float:
    """Allow synthesis overhead plus slow playback, independently of queue TTL."""
    return min(
        MAX_ANNOUNCE_TIMEOUT_SECONDS, ANNOUNCE_TIMEOUT_SECONDS + len(message) / 8
    )


class BroadcastAdmission(TypedDict):
    """Queue-admission evidence; delivery is reported separately."""

    id: str
    targets: list[str]


class BroadcastRetryError(HomeAssistantError):
    """A retry cannot safely be admitted as a new announcement."""

    code = "broadcast_retry_uncertain"


class BroadcastRetryExpired(BroadcastRetryError):
    """The original admission may have happened in a retired retry window."""

    code = "broadcast_retry_expired"


class BroadcastRetryCapacity(BroadcastRetryError):
    """This new admission was rejected without retiring any live retry receipt."""

    code = "broadcast_retry_capacity"


@dataclass(slots=True)
class _RetryAdmission:
    deadline: int
    payload_digest: bytes
    admission: BroadcastAdmission | None = None
    started: bool = False


class DeliverySnapshot(TypedDict):
    status: str
    detail: str | None
    updated_at: str


class BroadcastMessageSnapshot(BroadcastAdmission):
    message: str
    created_at: str
    expires_at: str
    source: str
    origin_entity_id: str | None
    origin_device_id: str | None
    deliveries: dict[str, DeliverySnapshot]


def _recipient_binding(
    hass: HomeAssistant, entity_id: str
) -> tuple[str, str | None] | None:
    """Track a registry row and its device across entity renames."""
    entry = registered_satellite(hass, entity_id)
    if entry is None:
        return None
    return entry.id, entry.device_id


@dataclass(slots=True)
class Delivery:
    entity_id: str
    status: str = "pending"
    detail: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    binding: tuple[str, str | None] | None = field(default=None, repr=False)

    def set(self, status: str, detail: str | None = None) -> None:
        if self.status in _TERMINAL:
            return
        self.status = status
        self.detail = detail
        self.updated_at = datetime.now(UTC).isoformat()


@dataclass(slots=True)
class BroadcastMessage:
    id: str
    message: str
    created_at: str
    expires_at: datetime
    source: str
    origin_entity_id: str | None
    origin_device_id: str | None
    targets: list[str]
    deliveries: dict[str, Delivery]
    deadline: float = field(repr=False, compare=False)
    context: Context | None = field(default=None, repr=False, compare=False)
    activity: int = field(default=0, repr=False, compare=False)

    def as_dict(self) -> BroadcastMessageSnapshot:
        return {
            "id": self.id,
            "message": self.message,
            "created_at": self.created_at,
            "expires_at": self.expires_at.isoformat(),
            "source": self.source,
            "origin_entity_id": self.origin_entity_id,
            "origin_device_id": self.origin_device_id,
            "targets": list(self.targets),
            "deliveries": {
                entity_id: {
                    "status": delivery.status,
                    "detail": delivery.detail,
                    "updated_at": delivery.updated_at,
                }
                for entity_id, delivery in self.deliveries.items()
            },
        }


def _aliases(value: Any) -> list[str]:
    """Return normalized Home Assistant aliases from registry entries."""
    return _sorted_aliases(getattr(value, "aliases", ()) or ())


def _sorted_aliases(aliases: Any) -> list[str]:
    return sorted(
        {
            alias.strip()
            for alias in aliases
            if isinstance(alias, str) and alias.strip()
        },
        key=str.casefold,
    )


def _target_device_ids(
    devices: dr.DeviceRegistry, device_id: str | None
) -> tuple[str, ...]:
    """The device and its parent are both selectors for a child device."""
    if not device_id:
        return ()
    device = devices.async_get(device_id)
    # Older Core versions lack child devices. A via-device link is independent.
    parent_id = getattr(device, "parent_device_id", None)
    return (device_id, parent_id) if isinstance(parent_id, str) else (device_id,)


class _BroadcastStore(PropagatingWriteStore):
    """Preserve malformed native Broadcast envelopes for repair."""

    _null_payload_label = "Broadcast"


class IntercomManager:
    """Resolve destinations and serialize announcements per Assist satellite."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._history: deque[BroadcastMessage] = deque(maxlen=HISTORY_LIMIT)
        self._active: dict[str, BroadcastMessage] = {}
        self._activity = 0
        self._queues: dict[str, deque[BroadcastMessage]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._state_generations: dict[str, int] = {}
        self._tracked_entities: set[str] = set()
        self._unsub_state: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = _BroadcastStore(
            hass, STORAGE_VERSION, STORAGE_KEY, atomic_writes=True
        )
        self._enabled = False
        self._builtin_voice_command = True
        self._settings: dict[str, Any] = {}
        self._closed = False
        self._expiry_by_message: dict[str, Callable[[], None]] = {}
        self._loaded = False
        self._settings_recovery_pending = False
        self._state_lock = asyncio.Lock()
        self._retry_epoch = uuid4().hex
        self._retry_digest_key = token_bytes(32)
        self._retry_lock = asyncio.Lock()
        self._retry_admissions: dict[tuple[str, str], _RetryAdmission] = {}
        self._warned_reserved_alias = False
        self._refresh_state_listener()
        self._unsub_stop: Callable[[], None] | None = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_on_stop
        )

    def _require_open(self) -> None:
        if self._closed or self.hass.is_stopping is True:
            raise HomeAssistantError("Broadcast is unavailable")

    async def async_initialize(self) -> None:
        """Load persisted broadcast settings once."""
        async with self._state_lock:
            self._require_open()
            if self._loaded:
                return
            await self._async_reload_settings()

    async def _async_reload_settings(self) -> None:
        try:
            stored = await self._store.async_load()
        except (*STORE_ENVELOPE_ERRORS, StorageRepairRequired) as err:
            raise HomeAssistantError(
                "Broadcast settings storage requires repair"
            ) from err
        if stored is None:
            stored = {}
        if not isinstance(stored, dict) or any(
            key in stored and not isinstance(stored[key], bool)
            for key in ("enabled", "builtin_voice_command")
        ):
            raise HomeAssistantError("Broadcast settings storage requires repair")
        self._publish_settings(stored.copy())

    def _invalidate_settings(self) -> None:
        self._loaded = False
        self._settings_recovery_pending = True
        self._enabled = False

    @property
    def enabled(self) -> bool:
        """Return whether Extended OpenAI Broadcast is enabled."""
        return self._enabled

    @property
    def builtin_voice_command(self) -> bool:
        """Return the independently saved built-in shortcut preference."""
        return self._builtin_voice_command

    async def async_set_builtin_voice_command(self, enabled: bool) -> None:
        """Commit both preferences without abandoning a write on cancellation."""
        if not isinstance(enabled, bool):
            raise HomeAssistantError("enabled must be true or false")
        async with self._state_lock:
            self._require_open()
            if self._settings_recovery_pending:
                await self._async_reload_settings()
            settings = {
                **self._settings,
                "enabled": self._enabled,
                "builtin_voice_command": enabled,
            }
            await self._async_commit_settings(settings)

    async def async_set_enabled(self, enabled: bool) -> None:
        """Persist the master switch and stop pending deliveries when off."""
        if not isinstance(enabled, bool):
            raise HomeAssistantError("enabled must be true or false")
        async with self._state_lock:
            self._require_open()
            if self._settings_recovery_pending:
                await self._async_reload_settings()
            settings = {
                **self._settings,
                "enabled": enabled,
                "builtin_voice_command": self._builtin_voice_command,
            }
            await self._async_commit_settings(settings)

    async def _async_commit_settings(self, settings: dict[str, Any]) -> None:
        """Publish only after save; the caller holds the state lock until settled."""
        try:
            await _async_settle_transactional_save(
                self._store.async_save(settings),
                lambda: None,
                lambda: self._publish_settings(settings),
                self._async_reload_settings,
                self._invalidate_settings,
                record_execution=False,
            )
        except asyncio.CancelledError as err:
            if isinstance(err.__cause__, Exception):
                raise err.__cause__ from None
            raise

    def _publish_settings(self, settings: dict[str, Any]) -> None:
        self._settings = settings
        self._enabled = not self._closed and settings.get("enabled", False)
        self._builtin_voice_command = settings.get("builtin_voice_command", True)
        self._loaded = True
        self._settings_recovery_pending = False
        if not self._enabled:
            for entity_id, queue in list(self._queues.items()):
                for item in tuple(queue):
                    if (
                        delivery := item.deliveries.get(entity_id)
                    ) is None or delivery.status != "delivering":
                        self._finish_delivery(
                            item, entity_id, "expired", "broadcast_disabled"
                        )
        else:
            for entity_id in tuple(self._queues):
                self._schedule_drain(entity_id)

    async def _async_on_stop(self, _event: Event[Any]) -> None:
        self._unsub_stop = None
        await self.async_shutdown()

    async def async_shutdown(self) -> None:
        """Stop listeners, timers and every queued delivery without changing settings."""
        current = asyncio.current_task()
        tasks = tuple(task for task in self._workers.values() if task is not current)
        if not self._closed:
            self._closed = True
            self._enabled = False
            if self._unsub_stop is not None:
                self._unsub_stop()
                self._unsub_stop = None
            if self._unsub_state is not None:
                self._unsub_state()
                self._unsub_state = None
            self._tracked_entities.clear()
            self._state_generations.clear()
            self._retry_admissions.clear()
            for entity_id, queue in list(self._queues.items()):
                for item in tuple(queue):
                    delivery = item.deliveries.get(entity_id)
                    if delivery is not None and delivery.status == "delivering":
                        self._finish_delivery(
                            item, entity_id, "uncertain", "delivery_interrupted"
                        )
                    else:
                        self._finish_delivery(
                            item, entity_id, "expired", "integration_removed"
                        )
            for message_id in tuple(self._expiry_by_message):
                self._cancel_expiry(message_id)
            for task in tasks:
                task.cancel()
        await async_settle_owned_operation(self._async_wait_for_shutdown(tasks))

    async def _async_wait_for_shutdown(
        self, tasks: tuple[asyncio.Task[None], ...]
    ) -> None:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Unload must settle an already-owned settings write before a replacement
        # manager can load the same store.
        async with self._state_lock:
            pass

    def _satellite_entity_ids(self) -> list[str]:
        return [
            state.entity_id for state in self.hass.states.async_all("assist_satellite")
        ]

    @callback
    def _refresh_state_listener(self) -> None:
        if self._closed:
            return
        entity_ids = set(self._satellite_entity_ids()) | self._queues.keys()
        if entity_ids == self._tracked_entities:
            return
        previous = self._unsub_state
        self._unsub_state = (
            async_track_state_change_event(
                self.hass, sorted(entity_ids), self._async_state_changed
            )
            if entity_ids
            else None
        )
        self._tracked_entities = entity_ids
        if previous is not None:
            previous()

    def _state_announce_capable(self, state: State | None) -> bool:
        if state is None:
            return False
        features = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
        return (
            isinstance(features, int)
            and not isinstance(features, bool)
            and features >= 0
            and bool(features & ANNOUNCE_FEATURE)
        )

    def _entity_area_id(self, entity_id: str) -> str | None:
        entity = er.async_get(self.hass).async_get(entity_id)
        if entity is None:
            return None
        if entity.area_id:
            return entity.area_id
        if entity.device_id:
            device = dr.async_get(self.hass).async_get(entity.device_id)
            if device is not None:
                # Child-device inheritance was added after our minimum HA.
                if resolver := getattr(dr, "async_get_effective_area_id", None):
                    return cast(str | None, resolver(self.hass, device))
                return device.area_id
        return None

    def _target_matches(
        self,
        entity_id: str,
        *,
        entity_ids: set[str],
        device_ids: set[str],
        area_ids: set[str],
        floor_ids: set[str],
        label_ids: set[str],
    ) -> bool:
        entity = er.async_get(self.hass).async_get(entity_id)
        if entity_id in entity_ids:
            return True
        if entity is None:
            return False
        if entity.device_id:
            devices = dr.async_get(self.hass)
            member_devices = _target_device_ids(devices, entity.device_id)
            if device_ids.intersection(member_devices):
                return True
        area_id = self._entity_area_id(entity_id)
        if area_id and area_id in area_ids:
            return True
        area = ar.async_get(self.hass).async_get_area(area_id) if area_id else None
        if area and area.floor_id and area.floor_id in floor_ids:
            return True
        labels = set(entity.labels)
        if area:
            labels.update(area.labels)
        if entity.device_id:
            for device_id in member_devices:
                if device := devices.async_get(device_id):
                    labels.update(device.labels)
        return bool(labels & label_ids)

    def resolve_targets(
        self,
        *,
        whole_home: bool = False,
        entity_ids: list[str] | None = None,
        device_ids: list[str] | None = None,
        area_ids: list[str] | None = None,
        floor_ids: list[str] | None = None,
        label_ids: list[str] | None = None,
        origin_entity_id: str | None = None,
        origin_device_id: str | None = None,
        strict_entity_ids: bool = True,
    ) -> list[str]:
        if whole_home and any((entity_ids, device_ids, area_ids, floor_ids, label_ids)):
            raise HomeAssistantError(
                "Choose either whole_home or specific Broadcast destinations"
            )
        self._refresh_state_listener()
        entities = set(entity_ids or [])
        devices = set(device_ids or [])
        if (
            devices
            and (
                expand := getattr(
                    dr.async_get(self.hass),
                    "async_get_devices_for_composite_device_id",
                    None,
                )
            )
            is not None
        ):
            resolved_devices: set[str] = set()
            for device_id in devices:
                split = expand(device_id)
                if split:
                    resolved_devices.update(device.id for device in split)
                else:
                    resolved_devices.add(device_id)
            devices = resolved_devices
        areas = set(area_ids or [])
        floors = set(floor_ids or [])
        labels = set(label_ids or [])
        registry = er.async_get(self.hass)
        # An explicitly selected origin is deliberately excluded, even if it
        # currently has no state or has lost its announce capability.
        explicit = {
            entity_id
            for entity_id in entities
            if entity_id != origin_entity_id
            and not (
                origin_device_id
                and (entry := registry.async_get(entity_id)) is not None
                and entry.device_id == origin_device_id
            )
        }
        result = []
        for state in self.hass.states.async_all("assist_satellite"):
            if state.entity_id == origin_entity_id:
                continue
            registry_entry = registry.async_get(state.entity_id)
            if (
                origin_device_id
                and registry_entry is not None
                and registry_entry.device_id == origin_device_id
            ):
                continue
            if not self._state_announce_capable(state):
                continue
            if whole_home or self._target_matches(
                state.entity_id,
                entity_ids=entities,
                device_ids=devices,
                area_ids=areas,
                floor_ids=floors,
                label_ids=labels,
            ):
                result.append(state.entity_id)
        if strict_entity_ids and not explicit.issubset(result):
            raise HomeAssistantError(NO_BROADCAST_TARGETS)
        return sorted(set(result))

    def retry_token(self) -> str:
        """Issue server-clock freshness; browser clocks never authorize retries."""
        now = time.monotonic()
        self._prune_retry_admissions(now)
        return f"{self._retry_epoch}:{int(now) + RETRY_WINDOW_SECONDS}"

    def _prune_retry_admissions(self, now: float) -> None:
        self._retry_admissions = {
            key: record
            for key, record in self._retry_admissions.items()
            if record.deadline > now
        }

    async def async_send_once(
        self,
        message: str,
        *,
        operation_id: str,
        whole_home: bool,
        entity_ids: list[str],
        context: Context,
    ) -> BroadcastAdmission:
        """Deduplicate one authenticated UI admission within its original window.

        The full operation identity includes server epoch, deadline and client UUID.
        Never evict a live receipt to make room: that would make retry unsafe.
        """
        require_global_runtime(self.hass)
        self._require_open()
        match = re.fullmatch(
            r"([0-9a-f]{32}):([0-9]{1,12}):([0-9a-f]{32})", operation_id
        )
        now = time.monotonic()
        if match is None:
            raise HomeAssistantError("Invalid Broadcast operation identifier")
        deadline = int(match[2])
        if match[1] != self._retry_epoch:
            raise BroadcastRetryExpired(
                "Broadcast restarted and its recent history is no longer available. "
                "This retry was not queued, but the earlier announcement may already "
                "have played. Confirm before sending as new."
            )
        if deadline <= now:
            raise BroadcastRetryExpired(
                "The Broadcast retry window ended. Check delivery history before intentionally sending again."
            )
        if deadline > now + RETRY_WINDOW_SECONDS:
            raise HomeAssistantError("Invalid Broadcast retry window")
        if not context.user_id:
            raise HomeAssistantError("Broadcast retry requires an authenticated user")
        request = validate_broadcast_input(
            message, whole_home=whole_home, entity_ids=entity_ids
        )
        payload = json.dumps(
            (
                request.message,
                request.whole_home,
                sorted(request.selectors.get("entity_ids", ())),
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        payload_digest = digest(self._retry_digest_key, payload, "sha256")
        key = (context.user_id, operation_id)
        async with self._retry_lock:
            now = time.monotonic()
            if deadline <= now or self._closed or self.hass.is_stopping is True:
                raise BroadcastRetryExpired(
                    "The Broadcast retry window is no longer available"
                )
            self._prune_retry_admissions(now)
            record = self._retry_admissions.get(key)
            if record is not None:
                if not compare_digest(record.payload_digest, payload_digest):
                    raise HomeAssistantError(
                        "Broadcast operation identifier was reused with different content or destinations"
                    )
                if record.admission is None:
                    raise BroadcastRetryError(
                        "The earlier Broadcast outcome is uncertain. Check delivery history before intentionally sending again."
                    )
                require_broadcast_targets(
                    await async_broadcast_user(self.hass, context),
                    record.admission["targets"],
                )
                require_global_runtime(self.hass)
                if (
                    self._closed
                    or self.hass.is_stopping is True
                    or deadline <= time.monotonic()
                ):
                    raise BroadcastRetryExpired(
                        "The Broadcast retry window is no longer available"
                    )
                return {
                    "id": record.admission["id"],
                    "targets": list(record.admission["targets"]),
                }
            if len(self._retry_admissions) >= MAX_RETRY_ADMISSIONS:
                wait = max(
                    1,
                    math.ceil(
                        min(item.deadline for item in self._retry_admissions.values())
                        - now
                    ),
                )
                raise BroadcastRetryCapacity(
                    "Broadcast retry capacity reached. This send was not queued. "
                    f"Retry in {wait} second{'s' if wait != 1 else ''}; "
                    "earlier attempts remain protected."
                )
            record = _RetryAdmission(deadline, payload_digest)
            self._retry_admissions[key] = record

            def started() -> None:
                if deadline <= time.monotonic():
                    raise BroadcastRetryExpired(
                        "The Broadcast retry window ended before admission"
                    )
                record.started = True

            try:
                result = await self.async_send(
                    request.message,
                    whole_home=request.whole_home,
                    **request.selectors,
                    context=context,
                    source="frontend",
                    _admission_started=started,
                )
            except BaseException as err:
                if not record.started:
                    self._retry_admissions.pop(key, None)
                    raise
                if isinstance(err, asyncio.CancelledError):
                    raise
                raise BroadcastRetryError(
                    "Broadcast admission could not be confirmed. Check delivery history before intentionally sending again."
                ) from err
            record.admission = {"id": result["id"], "targets": list(result["targets"])}
            return {"id": result["id"], "targets": list(result["targets"])}

    async def async_send(
        self,
        message: str,
        *,
        whole_home: bool = False,
        destination: str | None = None,
        entity_ids: list[str] | None = None,
        device_ids: list[str] | None = None,
        area_ids: list[str] | None = None,
        floor_ids: list[str] | None = None,
        label_ids: list[str] | None = None,
        origin_entity_id: str | None = None,
        origin_device_id: str | None = None,
        source: str = "manual",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        context: Context | None = None,
        _admission_started: Callable[[], None] | None = None,
    ) -> BroadcastMessageSnapshot:
        require_global_runtime(self.hass)
        self._require_open()
        if not self._enabled:
            raise HomeAssistantError(
                "Broadcast is disabled. Enable it from the Extended OpenAI Overview."
            )
        request = validate_broadcast_input(
            message,
            whole_home=whole_home,
            **({"destination": destination} if destination is not None else {}),
            entity_ids=entity_ids,
            device_ids=device_ids,
            area_ids=area_ids,
            floor_ids=floor_ids,
            label_ids=label_ids,
            ttl_seconds=ttl_seconds,
        )
        context = context if context is not None else require_active_ha_context()
        selection = request.selectors
        resolved_whole_home = request.whole_home
        if request.destination is None:
            authorized = self.resolve_targets(
                whole_home=resolved_whole_home,
                **selection,
                origin_entity_id=origin_entity_id,
                origin_device_id=origin_device_id,
            )
            bindings = {key: _recipient_binding(self.hass, key) for key in authorized}
            user = await async_broadcast_user(self.hass, context)
        else:
            user = await async_broadcast_user(self.hass, context)
            readable = (
                None
                if user is None
                else {
                    entity_id
                    for entity_id in self._satellite_entity_ids()
                    if user.permissions.check_entity(entity_id, POLICY_READ)
                }
            )
            named = self.resolve_named_target(
                request.destination,
                catalog=self.catalog(entity_ids=readable),
                check_full_membership=readable is not None,
            )
            if named is None:
                raise HomeAssistantError("Unknown Broadcast destination")
            resolved_whole_home = named.pop("whole_home", False)
            named.pop("name", None)
            selection = cast(BroadcastSelectors, named)
            authorized = self.resolve_targets(
                whole_home=resolved_whole_home,
                **selection,
                origin_entity_id=origin_entity_id,
                origin_device_id=origin_device_id,
            )
            bindings = {key: _recipient_binding(self.hass, key) for key in authorized}
        if not authorized:
            raise HomeAssistantError(NO_BROADCAST_TARGETS)
        require_broadcast_targets(user, authorized)
        # Permission lookup may yield. Never expand selectors after authorization.
        # Current eligibility/origin changes may only remove authorized identities.
        require_global_runtime(self.hass)
        self._require_open()
        if not self._enabled:
            raise HomeAssistantError(
                "Broadcast is disabled. Enable it from the Extended OpenAI Overview."
            )
        targets = self.resolve_targets(
            entity_ids=authorized,
            origin_entity_id=origin_entity_id,
            origin_device_id=origin_device_id,
            strict_entity_ids=bool(selection.get("entity_ids")),
        )
        if not targets or any(
            key not in bindings or _recipient_binding(self.hass, key) != bindings[key]
            for key in targets
        ):
            raise HomeAssistantError(NO_BROADCAST_TARGETS)
        # No awaits between admission and insertion: a multi-target send is atomic.
        if len(targets) > MAX_BROADCAST_TARGETS:
            raise HomeAssistantError("Broadcast target limit reached")
        if len(self._active) >= MAX_BROADCAST_MESSAGES:
            raise HomeAssistantError("Broadcast message capacity reached")
        if (
            sum(map(len, self._queues.values())) + len(targets)
            > MAX_BROADCAST_DELIVERIES
        ):
            raise HomeAssistantError("Broadcast delivery capacity reached")
        if any(
            len(self._queues.get(target, ())) >= MAX_BROADCAST_QUEUE_PER_TARGET
            for target in targets
        ):
            raise HomeAssistantError("Broadcast satellite queue capacity reached")
        now = datetime.now(UTC)
        bounded_ttl = request.ttl_seconds
        item = BroadcastMessage(
            id=uuid4().hex,
            message=request.message,
            created_at=now.isoformat(),
            expires_at=now + timedelta(seconds=bounded_ttl),
            source=source,
            origin_entity_id=origin_entity_id,
            origin_device_id=origin_device_id,
            targets=targets,
            deliveries={key: Delivery(key, binding=bindings[key]) for key in targets},
            deadline=time.monotonic() + bounded_ttl,
            context=context,
        )
        for entity_id in targets:
            state = self.hass.states.get(entity_id)
            item.deliveries[entity_id].set(
                "queued_idle"
                if state is not None and state.state == "idle"
                else "queued_busy"
            )
        snapshot = item.as_dict()

        @callback
        def expire_message(_now: datetime) -> None:
            self._expiry_by_message.pop(item.id, None)
            self._expire(item.id)

        from .execution_outcomes import (
            execution_completed,
            execution_rejected,
            execution_started,
        )

        unsubscribe = async_call_later(self.hass, bounded_ttl, expire_message)
        receipt = None
        try:
            # Replay protection describes admission of these resolved recipients.
            receipt = execution_started(
                kind="broadcast",
                prepared={
                    "message": item.message,
                    "targets": targets,
                    "ttl_seconds": bounded_ttl,
                },
            )
            if _admission_started is not None:
                _admission_started()
        except BaseException:
            if unsubscribe is not None:
                unsubscribe()
            execution_rejected(receipt)
            raise

        # Commit synchronously before any worker can run, including eager tasks.
        self._expiry_by_message[item.id] = unsubscribe
        self._update_activity(item)
        self._active[item.id] = item
        for entity_id in targets:
            self._queues.setdefault(entity_id, deque()).append(item)
        try:
            execution_completed(receipt)
        finally:
            interrupted = None
            for entity_id in targets:
                try:
                    self._schedule_drain(entity_id)
                except asyncio.CancelledError as err:
                    interrupted = err
                except Exception:
                    _LOGGER.warning("Could not activate a Broadcast delivery worker")
            if interrupted is not None:
                raise interrupted
        return snapshot

    @callback
    def _schedule_drain(self, entity_id: str) -> None:
        if (
            self._closed
            or self.hass.is_stopping is True
            or not self._enabled
            or not global_runtime_available(self.hass)
            or entity_id in self._workers
        ):
            return
        while queue := self._queues.get(entity_id):
            first = queue[0]
            work = self._async_drain(entity_id)
            try:
                # Publish ownership before the coroutine can observe the queue.
                task = self.hass.async_create_task(work, eager_start=False)
            except (Exception, asyncio.CancelledError) as err:
                work.close()
                self._finish_delivery(first, entity_id, "failed", "worker_unavailable")
                _LOGGER.warning("Could not start a Broadcast delivery worker")
                if isinstance(err, asyncio.CancelledError):
                    raise
            else:
                self._workers[entity_id] = task
                task.add_done_callback(partial(self._worker_done, entity_id, first))
                return

    @callback
    def _worker_done(
        self, entity_id: str, first: BroadcastMessage, task: asyncio.Task[None]
    ) -> None:
        if self._workers.get(entity_id) is not task:
            return
        del self._workers[entity_id]
        self._state_generations.pop(entity_id, None)
        if not task.cancelled() and task.exception() is not None:
            delivery = first.deliveries[entity_id]
            self._finish_delivery(
                first,
                entity_id,
                "uncertain" if delivery.status == "delivering" else "failed",
                "delivery_interrupted"
                if delivery.status == "delivering"
                else "worker_failed",
            )
            _LOGGER.warning("A Broadcast delivery worker stopped unexpectedly")
        if not self._closed and self._enabled and entity_id in self._queues:
            try:
                state = self.hass.states.get(entity_id)
            except Exception:
                # Let the worker classify a failure if state lookup remains broken.
                self._schedule_drain(entity_id)
            else:
                if state is not None and state.state == "idle":
                    self._schedule_drain(entity_id)

    def _idle_state(self, item: BroadcastMessage, entity_id: str) -> State | None:
        """Check runtime ownership, queue deadline and the current idle state."""
        if self._settings_recovery_pending:
            return None
        if self._closed or self.hass.is_stopping is True:
            self._finish_delivery(item, entity_id, "expired", "integration_removed")
            return None
        if not self._enabled or not global_runtime_available(self.hass):
            self._finish_delivery(item, entity_id, "expired", "broadcast_disabled")
            return None
        if time.monotonic() >= item.deadline:
            self._finish_delivery(item, entity_id, "expired", "queue_expired")
            return None
        state = self.hass.states.get(entity_id)
        if state is None or state.state != "idle":
            item.deliveries[entity_id].set("queued_busy")
            return None
        return state

    async def _async_drain(self, entity_id: str) -> None:
        while queue := self._queues.get(entity_id):
            item = queue[0]
            delivery = item.deliveries[entity_id]
            try:
                if delivery.status in _TERMINAL:
                    self._finish_delivery(item, entity_id, delivery.status)
                    continue
                if delivery.status == "delivering":
                    self._finish_delivery(
                        item, entity_id, "uncertain", "delivery_interrupted"
                    )
                    continue
                if self._idle_state(item, entity_id) is None:
                    if delivery.status in _TERMINAL:
                        continue
                    return
                delivery.set("waiting_idle")
                generation = self._state_generations.get(entity_id, 0)
                await asyncio.sleep(IDLE_STABILITY_SECONDS)
                if (
                    self._queues.get(entity_id) is not queue
                    or not queue
                    or queue[0] is not item
                ):
                    continue
                if delivery.status in _TERMINAL:
                    self._finish_delivery(item, entity_id, delivery.status)
                    continue
                authorized = True
                if item.context is not None and item.context.user_id:
                    try:
                        user = await async_broadcast_user(self.hass, item.context)
                        require_broadcast_targets(user, (entity_id,))
                    except HomeAssistantError:
                        authorized = False
                    if (
                        self._queues.get(entity_id) is not queue
                        or not queue
                        or queue[0] is not item
                        or delivery.status in _TERMINAL
                    ):
                        continue
                state = self._idle_state(item, entity_id)
                if delivery.status in _TERMINAL:
                    continue
                if not authorized:
                    self._finish_delivery(
                        item, entity_id, "failed", "authorization_refused"
                    )
                    continue
                if state is None:
                    return
                # Keep the continuous idle wait across permission lookup.
                if self._state_generations.get(entity_id, 0) != generation:
                    continue
                if not self._state_announce_capable(state):
                    self._finish_delivery(
                        item, entity_id, "failed", "satellite_unavailable"
                    )
                    continue
                # The last permission lookup can yield. Do not follow a reused
                # entity ID to a new recipient, even when it is also authorized.
                if _recipient_binding(self.hass, entity_id) != delivery.binding:
                    self._finish_delivery(
                        item, entity_id, "failed", "satellite_changed"
                    )
                    continue
                await self._async_announce(item, delivery)
            except asyncio.CancelledError:
                # Before dispatch the next worker can safely restart the idle wait.
                if delivery.status == "delivering":
                    self._finish_delivery(
                        item, entity_id, "uncertain", "delivery_interrupted"
                    )
                raise
            except Exception:
                self._finish_delivery(
                    item,
                    entity_id,
                    "uncertain" if delivery.status == "delivering" else "failed",
                    "delivery_interrupted"
                    if delivery.status == "delivering"
                    else "worker_failed",
                )
                _LOGGER.warning(
                    "A Broadcast delivery worker could not finish an announcement"
                )

    async def _async_announce(self, item: BroadcastMessage, delivery: Delivery) -> None:
        entity_id = delivery.entity_id
        delivery.set("delivering")
        try:
            async with asyncio.timeout(_announcement_timeout_seconds(item.message)):
                await self.hass.services.async_call(
                    "assist_satellite",
                    "announce",
                    {"message": item.message},
                    target={"entity_id": entity_id},
                    blocking=True,
                    context=item.context,
                )
        except ServiceNotFound:
            self._finish_delivery(
                item, entity_id, "failed", "announce_service_unavailable"
            )
        except TimeoutError:
            self._finish_delivery(item, entity_id, "uncertain", "announce_timeout")
        except Exception:
            self._finish_delivery(item, entity_id, "failed", "announce_failed")
        else:
            # A blocking HA call only acknowledges the service dispatch. It can
            # return without a matching platform entity or physical playback.
            state = self.hass.states.get(entity_id)
            if (
                state is None
                or state.state == "unavailable"
                or not self._state_announce_capable(state)
            ):
                self._finish_delivery(item, entity_id, "uncertain", "satellite_lost")
            else:
                self._finish_delivery(item, entity_id, "delivered", "service_completed")

    @callback
    def _async_state_changed(self, event: Event[Any]) -> None:
        entity_id = event.data.get("entity_id")
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if entity_id in self._workers and (
            getattr(old_state, "state", None) != getattr(new_state, "state", None)
        ):
            self._state_generations[entity_id] = (
                self._state_generations.get(entity_id, 0) + 1
            )
        if (
            entity_id in self._queues
            and new_state is not None
            and new_state.state == "idle"
        ):
            self._schedule_drain(entity_id)

    def _update_activity(self, item: BroadcastMessage) -> None:
        self._activity += 1
        item.activity = self._activity

    def _finish_delivery(
        self,
        item: BroadcastMessage,
        entity_id: str,
        status: str,
        detail: str | None = None,
    ) -> None:
        if (delivery := item.deliveries.get(entity_id)) is not None:
            delivery.set(status, detail)
        if (queue := self._queues.get(entity_id)) is not None:
            if queue and queue[0] is item:
                queue.popleft()
            else:
                with suppress(ValueError):
                    queue.remove(item)
            if not queue:
                del self._queues[entity_id]
        if self._active.get(item.id) is item and all(
            current.status in _TERMINAL for current in item.deliveries.values()
        ):
            del self._active[item.id]
            self._update_activity(item)
            self._history.appendleft(item)
            self._cancel_expiry(item.id)

    def _cancel_expiry(self, message_id: str) -> None:
        if (unsubscribe := self._expiry_by_message.pop(message_id, None)) is not None:
            try:
                unsubscribe()
            except Exception:
                _LOGGER.warning("Could not detach a Broadcast expiry timer")

    @callback
    def _expire(self, message_id: str) -> None:
        self._cancel_expiry(message_id)
        if (item := self._active.get(message_id)) is not None:
            for entity_id, delivery in item.deliveries.items():
                if delivery.status not in _TERMINAL and delivery.status != "delivering":
                    self._finish_delivery(item, entity_id, "expired", "queue_expired")

    def history(self) -> list[BroadcastMessageSnapshot]:
        """Return a bounded recent view, including recently admitted work."""
        recent = sorted(
            (*self._active.values(), *self._history),
            key=lambda item: item.activity,
            reverse=True,
        )
        return [item.as_dict() for item in recent[:HISTORY_LIMIT]]

    def terminal_history(self) -> list[BroadcastMessageSnapshot]:
        """Return recent terminal outcomes independently of pending admissions."""
        return [item.as_dict() for item in self._history]

    def pending(self) -> list[BroadcastMessageSnapshot]:
        """Return all active messages independently of recent history."""
        return [item.as_dict() for item in self._active.values()]

    def catalog(self, *, entity_ids: set[str] | None = None) -> dict[str, Any]:
        areas = ar.async_get(self.hass)
        floors = fr.async_get(self.hass)
        labels = lr.async_get(self.hass)
        devices = dr.async_get(self.hass)
        entity_registry = er.async_get(self.hass)
        satellites = []
        relevant_area_ids: set[str] = set()
        relevant_device_ids: set[str] = set()
        relevant_label_ids: set[str] = set()
        relevant_floor_ids: set[str] = set()
        for state in self.hass.states.async_all("assist_satellite"):
            if entity_ids is not None and state.entity_id not in entity_ids:
                continue
            if not self._state_announce_capable(state):
                continue
            entity = entity_registry.async_get(state.entity_id)
            area_id = self._entity_area_id(state.entity_id)
            device_id = entity.device_id if entity else None
            area = areas.async_get_area(area_id) if area_id else None
            if area_id:
                relevant_area_ids.add(area_id)
            if area and area.floor_id:
                relevant_floor_ids.add(area.floor_id)
            if entity:
                relevant_label_ids.update(entity.labels)
            if area:
                relevant_label_ids.update(area.labels)
            for member_id in _target_device_ids(devices, device_id):
                relevant_device_ids.add(member_id)
                if device := devices.async_get(member_id):
                    relevant_label_ids.update(device.labels)
            satellites.append(
                {
                    "id": state.entity_id,
                    "name": state.attributes.get(ATTR_FRIENDLY_NAME, state.entity_id),
                    "aliases": _sorted_aliases(
                        resolve_entity_aliases(self.hass, entity)
                    ),
                    "state": state.state,
                    "area_id": area_id,
                    "device_id": device_id,
                }
            )
        return {
            "satellites": sorted(
                satellites, key=lambda item: str(item["name"]).casefold()
            ),
            "areas": sorted(
                [
                    {"id": item.id, "name": item.name, "aliases": _aliases(item)}
                    for item in areas.async_list_areas()
                    if item.id in relevant_area_ids
                ],
                key=lambda item: item["name"].casefold(),
            ),
            "floors": sorted(
                [
                    {
                        "id": item.floor_id,
                        "name": item.name,
                        "aliases": _aliases(item),
                    }
                    for item in floors.async_list_floors()
                    if item.floor_id in relevant_floor_ids
                ],
                key=lambda item: item["name"].casefold(),
            ),
            "labels": sorted(
                [
                    {
                        "id": item.label_id,
                        "name": item.name,
                        "aliases": _aliases(item),
                    }
                    for item in labels.async_list_labels()
                    if item.label_id in relevant_label_ids
                ],
                key=lambda item: item["name"].casefold(),
            ),
            "devices": sorted(
                [
                    {
                        "id": item.id,
                        "name": item.name_by_user or item.name,
                        "aliases": _aliases(item),
                    }
                    for item in (
                        devices.async_get(device_id)
                        for device_id in relevant_device_ids
                    )
                    if item is not None
                ],
                key=lambda item: str(item["name"]).casefold(),
            ),
        }

    def resolve_named_target(
        self,
        name: str,
        *,
        catalog: dict[str, Any] | None = None,
        check_full_membership: bool = False,
    ) -> dict[str, Any] | None:
        wanted = re.sub(r"\s+", " ", name.strip().casefold())
        catalog = self.catalog() if catalog is None else catalog
        singular = {
            "satellites": "entity_ids",
            "devices": "device_ids",
            "areas": "area_ids",
            "floors": "floor_ids",
            "labels": "label_ids",
        }
        matches: list[tuple[str, dict[str, Any]]] = []
        for group, target_field in singular.items():
            for item in catalog[group]:
                names = [str(item["name"]), *(item.get("aliases") or [])]
                normalized_names = {
                    re.sub(r"\s+", " ", candidate.strip().casefold())
                    for candidate in names
                    if candidate.strip()
                }
                accepted = normalized_names | {
                    f"the {candidate}" for candidate in normalized_names
                }
                if wanted in accepted:
                    matches.append((target_field, item))
        if wanted in _WHOLE_HOME_ALIASES:
            if matches and not self._warned_reserved_alias:
                self._warned_reserved_alias = True
                _LOGGER.warning(
                    "A Broadcast destination name or alias conflicts with a reserved whole-home phrase"
                )
            return {"whole_home": True, "name": name.strip()}
        if not matches:
            # New whole-home phrases must not steal an existing destination's
            # name or alias. Keep the historical aliases' precedence above.
            if wanted in {"whole house", "the whole home", "everybody"}:
                return {"whole_home": True, "name": name.strip()}
            return None
        if len(matches) > 1:
            # Build memberships once, rather than resolving every alias against
            # every satellite. Compare destinations before excluding the origin.
            destinations: dict[tuple[str, str], set[str]] = {}
            entities = er.async_get(self.hass)
            devices = dr.async_get(self.hass)
            areas = ar.async_get(self.hass)
            # Resolve names only in the readable catalog. Two visible aliases
            # are equivalent only if their full delivery scopes are equal.
            satellites = (
                self.catalog()["satellites"]
                if check_full_membership
                else catalog["satellites"]
            )
            for satellite in satellites:
                entity_id = satellite["id"]
                memberships = [("entity_ids", entity_id)]
                area_id = satellite.get("area_id")
                device_id = satellite.get("device_id")
                entity = entities.async_get(entity_id)
                area = areas.async_get_area(area_id) if area_id else None
                labels = set(entity.labels) if entity else set()
                for member_id in _target_device_ids(devices, device_id):
                    memberships.append(("device_ids", member_id))
                    if device := devices.async_get(member_id):
                        labels.update(device.labels)
                if area_id:
                    memberships.append(("area_ids", area_id))
                if area:
                    labels.update(area.labels)
                    if area.floor_id:
                        memberships.append(("floor_ids", area.floor_id))
                memberships.extend(("label_ids", label_id) for label_id in labels)
                for membership in memberships:
                    destinations.setdefault(membership, set()).add(entity_id)
            effective = {
                frozenset(destinations.get((field, item["id"]), ()))
                for field, item in matches
            }
            if len(effective) != 1 or not next(iter(effective)):
                raise HomeAssistantError(
                    "Ambiguous Broadcast destination. Choose a more specific name or alias."
                )
        target_field, item = matches[0]
        return {target_field: [item["id"]], "name": item["name"]}


async def async_get_intercom(hass: HomeAssistant) -> IntercomManager:
    if hass.is_stopping is True:
        raise HomeAssistantError("Broadcast is unavailable")
    if hass.data.get(f"{DOMAIN}.removed") is True:
        raise HomeAssistantError("Extended OpenAI has been removed")
    require_global_runtime(hass)
    manager = hass.data.get(DATA_KEY)
    if manager is None:
        manager = IntercomManager(hass)
        hass.data[DATA_KEY] = manager
    await manager.async_initialize()
    require_global_runtime(hass)
    manager._require_open()
    return manager
