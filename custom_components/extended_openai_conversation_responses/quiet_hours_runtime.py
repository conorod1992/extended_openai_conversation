"""Global Quiet Hours policy for Assist satellites.

Quiet Hours intentionally owns only two common satellite controls: an output
volume ceiling and, where available, the wake acknowledgement sound.  Other
satellite-specific controls belong in normal Home Assistant automations, which
can use the integration-global Quiet Hours binary-sensor state as their trigger.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, tzinfo
from functools import partial
from hashlib import sha256
from itertools import chain
import json
import logging
import math
from typing import Any, Literal, TypedDict, TypeGuard, TypeIs, cast

from homeassistant.components.media_player.const import MediaPlayerEntityFeature
from homeassistant.const import (
    ATTR_SUPPORTED_FEATURES,
    EVENT_CORE_CONFIG_UPDATE,
    EntityCategory,
)
from homeassistant.core import Context, Event, HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .global_runtime import global_runtime_available, require_global_runtime
from .local_time import resolve_wall_time as _resolve_quiet_wall_time
from .mutation_outcomes import mark_mutation_failure
from .operation_settlement import async_wait_owned_cleanup
from .operational_errors import log_handled_failure
from .persistence_hardening import _async_settle_transactional_save
from .record_timestamps import parse_datetime
from .strict_store import PropagatingWriteStore, _async_settle_store_io

_STORAGE_VERSION = 3
_STORAGE_KEY = f"{DOMAIN}.quiet_hours"
_RUNTIME_KEY = "quiet_hours_manager"
_PENDING_DISPATCHES = f"{DOMAIN}.quiet_hours_dispatches"
_RESTORATION_CURSOR = f"{DOMAIN}.quiet_hours_restoration_cursor"
_STATE_ENTITY_ID = "binary_sensor.extended_openai_quiet_hours"
_VOLUME_TOLERANCE = 0.005
_DISCOVERY_INTERVAL = timedelta(minutes=5)
_CONTROL_SERVICE_TIMEOUT = 10
_RESTORATION_SERVICE_BUDGET = 20
_CONTROL_FEEDBACK_GRACE = timedelta(seconds=30)
_RETARGET_RECEIPT_LIFETIME = 3 * _DISCOVERY_INTERVAL
_MAX_PRIOR_RETARGET_RECEIPTS = 8

DEFAULT_START = "22:00"
DEFAULT_END = "07:00"
DEFAULT_MAX_VOLUME = 0.2
DEFAULT_WAKE_SOUND = "off"
_WAKE_SOUND_VALUES = {"off", "on", "unchanged"}
_CONTROL_DOMAINS = {"media_player", "switch"}


@dataclass(frozen=True, slots=True)
class SatelliteOverride:
    """Manual entity overrides for one Assist satellite."""

    satellite_entity_id: str
    media_player_entity_id: str | None = None
    wake_sound_entity_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "media_player_entity_id": self.media_player_entity_id,
            "wake_sound_entity_id": self.wake_sound_entity_id,
        }


@dataclass(frozen=True, slots=True)
class QuietHoursConfig:
    """Integration-global Quiet Hours configuration."""

    enabled: bool = False
    start: str = DEFAULT_START
    end: str = DEFAULT_END
    max_volume: float = DEFAULT_MAX_VOLUME
    wake_sound: str = DEFAULT_WAKE_SOUND
    overrides: tuple[SatelliteOverride, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "start": self.start,
            "end": self.end,
            "max_volume": self.max_volume,
            "wake_sound": self.wake_sound,
            "overrides": {
                override.satellite_entity_id: override.as_dict()
                for override in self.overrides
            },
        }


@dataclass(frozen=True, slots=True)
class QuietPeriod:
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True, eq=False)
class _CallbackSchedule:
    """Own one set of timer registrations in its original HA timezone."""

    time_zone: str


type _RetargetState = Literal["prepared", "dispatching"]


class _PendingRetargetReceipt(TypedDict):
    """Fields saved together before a retarget can reach a device."""

    pending_quiet_value: float | bool
    pending_application_context_id: str
    pending_retarget_state: _RetargetState


def _is_retarget_state(value: object) -> TypeIs[_RetargetState]:
    return value in ("prepared", "dispatching")


class _ObsoleteQuietHoursCallback(Exception):
    """A scheduled reconciliation lost ownership before dispatching an effect."""


class _ControlDispatchRejected(HomeAssistantError):
    """A quiet control command was rejected before calling the HA service."""


@dataclass(frozen=True, slots=True)
class SatelliteCapabilities:
    """Controls discovered for one Assist satellite."""

    satellite_entity_id: str
    name: str
    device_id: str | None
    media_player_entity_id: str | None
    wake_sound_entity_id: str | None
    media_player_source: str | None
    wake_sound_source: str | None
    media_player_candidates: tuple[str, ...] = ()
    wake_sound_candidates: tuple[str, ...] = ()
    wake_sound_ambiguous: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "satellite_entity_id": self.satellite_entity_id,
            "name": self.name,
            "device_id": self.device_id,
            "media_player_entity_id": self.media_player_entity_id,
            "wake_sound_entity_id": self.wake_sound_entity_id,
            "media_player_source": self.media_player_source,
            "wake_sound_source": self.wake_sound_source,
            "media_player_candidates": list(self.media_player_candidates),
            "wake_sound_candidates": list(self.wake_sound_candidates),
            "wake_sound_ambiguous": self.wake_sound_ambiguous,
        }


@dataclass(frozen=True, slots=True)
class _DesiredControl:
    kind: str
    value: float | bool
    satellites: set[str]

    def satellite_for(self, control: Mapping[str, Any]) -> str:
        """Keep a valid association without making it the control's owner."""
        recorded = control.get("satellite_entity_id")
        if isinstance(recorded, str) and recorded in self.satellites:
            return recorded
        return min(self.satellites)


def _parse_clock(value: str) -> time:
    if not isinstance(value, str):
        raise ValueError("time must be an HH:MM string")
    try:
        parsed = time.fromisoformat(value)
    except ValueError as err:
        raise ValueError("time must use HH:MM") from err
    if parsed.second or parsed.microsecond or parsed.tzinfo is not None:
        raise ValueError("time must use HH:MM")
    return parsed.replace(second=0, microsecond=0)


def _normalize_clock(value: str) -> str:
    return _parse_clock(value).strftime("%H:%M")


def _next_discontinuous_transition(
    now: datetime, clock: time, zone: tzinfo, *, ending: bool
) -> datetime | None:
    """Find the next skipped/repeated daily deadline (UTC), including late annual shifts."""
    local_day = now.astimezone(zone).date()
    for days in range(400):
        day = local_day + timedelta(days=days)
        wall = datetime.combine(day, clock)
        # No extra timer is needed on ordinary dates: HA's daily local-time
        # tracker already owns them. A different fold offset marks a transition.
        if (
            wall.replace(tzinfo=zone, fold=0).utcoffset()
            == wall.replace(tzinfo=zone, fold=1).utcoffset()
        ):
            continue
        instant = _resolve_quiet_wall_time(day, clock, zone, ending=ending).astimezone(
            UTC
        )
        if instant > now:
            return instant
    return None


def quiet_period_for(
    now: datetime, start_value: str, end_value: str
) -> QuietPeriod | None:
    """Return the active schedule occurrence containing ``now``."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    start_time = _parse_clock(start_value)
    end_time = _parse_clock(end_value)
    if start_time == end_time:
        raise ValueError("Quiet Hours start and end times must differ")

    instant = now.astimezone(UTC)
    for day in (now.date(), now.date() - timedelta(days=1)):
        start = _resolve_quiet_wall_time(day, start_time, now.tzinfo)
        end = _resolve_quiet_wall_time(
            day + timedelta(days=int(start_time > end_time)),
            end_time,
            now.tzinfo,
            ending=True,
        )
        # A forward gap can collapse both boundaries to the same instant.
        # Such a period does not exist; never apply or restore on its behalf.
        if start.astimezone(UTC) < end.astimezone(UTC) and (
            start.astimezone(UTC) <= instant < end.astimezone(UTC)
        ):
            return QuietPeriod(start, end)
    return None


def _optional_entity(value: Any, domain: str, label: str) -> str | None:
    if value in (None, ""):
        return None
    if not _entity_in_domain(value, domain):
        raise ValueError(f"{label} must be a {domain} entity")
    return value.strip()


def _entity_in_domain(value: Any, domain: str) -> TypeGuard[str]:
    return (
        isinstance(value, str)
        and value.startswith(f"{domain}.")
        and valid_entity_id(value.strip())
    )


def _config_from_data(value: Any) -> QuietHoursConfig:
    """Validate current config and migrate the earlier branch representation."""
    if value is None:
        return QuietHoursConfig()
    if not isinstance(value, Mapping):
        raise ValueError("Quiet Hours config must be an object")

    enabled = value.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    start = _normalize_clock(value.get("start", DEFAULT_START))
    end = _normalize_clock(value.get("end", DEFAULT_END))
    if start == end:
        raise ValueError("Quiet Hours start and end times must differ")

    # Earlier experimental builds called this volume_level.  Accept it so a
    # stored prototype config does not become invalid after the rename.
    volume = value.get("max_volume", value.get("volume_level", DEFAULT_MAX_VOLUME))
    if isinstance(volume, bool) or not isinstance(volume, (int, float)):
        raise ValueError("max_volume must be a number")
    if not 0.0 <= volume <= 1.0:
        raise ValueError("max_volume must be between 0 and 1")
    volume = float(volume)

    wake_sound = value.get("wake_sound")
    if wake_sound is None and "wake_sound_enabled" in value:
        legacy = value.get("wake_sound_enabled")
        if not isinstance(legacy, bool):
            raise ValueError("wake_sound_enabled must be a boolean")
        wake_sound = "on" if legacy else "off"
    if wake_sound is None:
        wake_sound = DEFAULT_WAKE_SOUND
    if not isinstance(wake_sound, str) or wake_sound not in _WAKE_SOUND_VALUES:
        raise ValueError("wake_sound must be on, off, or unchanged")

    raw_overrides = value.get("overrides", {})
    if isinstance(raw_overrides, list):
        raw_overrides = {
            item.get("satellite_entity_id"): item
            for item in raw_overrides
            if isinstance(item, Mapping) and item.get("satellite_entity_id")
        }
    if not isinstance(raw_overrides, Mapping):
        raise ValueError("overrides must be an object")
    if len(raw_overrides) > 100:
        raise ValueError("Select no more than 100 satellite overrides")

    overrides: list[SatelliteOverride] = []
    for satellite_entity_id, raw in raw_overrides.items():
        if (
            not _entity_in_domain(satellite_entity_id, "assist_satellite")
            or satellite_entity_id != satellite_entity_id.strip()
        ):
            raise ValueError("Override keys must be assist_satellite entities")
        if not isinstance(raw, Mapping):
            raise ValueError(f"Override for {satellite_entity_id} must be an object")
        overrides.append(
            SatelliteOverride(
                satellite_entity_id=satellite_entity_id,
                media_player_entity_id=_optional_entity(
                    raw.get("media_player_entity_id"), "media_player", "Volume override"
                ),
                wake_sound_entity_id=_optional_entity(
                    raw.get("wake_sound_entity_id"), "switch", "Wake sound override"
                ),
            )
        )

    return QuietHoursConfig(
        enabled=enabled,
        start=start,
        end=end,
        max_volume=volume,
        wake_sound=wake_sound,
        overrides=tuple(overrides),
    )


def _safe_iso(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    parsed = parse_datetime(value)
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _current_volume(hass: HomeAssistant, entity_id: str) -> float | None:
    state = hass.states.get(entity_id)
    if state is None or getattr(state, "state", None) in {"unknown", "unavailable"}:
        return None
    value = state.attributes.get("volume_level")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0.0 <= value <= 1.0 else None


def _supports_volume_set(hass: HomeAssistant, entity_id: str) -> bool:
    state = hass.states.get(entity_id)
    if state is None or ATTR_SUPPORTED_FEATURES not in state.attributes:
        # Older and custom players can expose an absolute level without a
        # feature mask. Preserve their existing behavior.
        return True
    features = state.attributes[ATTR_SUPPORTED_FEATURES]
    return (
        isinstance(features, int)
        and features >= 0
        and bool(features & MediaPlayerEntityFeature.VOLUME_SET)
    )


def _current_switch(hass: HomeAssistant, entity_id: str) -> bool | None:
    state = hass.states.get(entity_id)
    if state is None:
        return None
    if state.state == "on":
        return True
    if state.state == "off":
        return False
    return None


def _override_map(config: QuietHoursConfig) -> dict[str, SatelliteOverride]:
    return {item.satellite_entity_id: item for item in config.overrides}


def _detached_control_key(identity: list[str]) -> str:
    """Key pending restoration by physical identity, independently of its last ID."""
    return json.dumps(identity, separators=(",", ":"))


def _pick_media_player(entries: list[er.RegistryEntry]) -> str | None:
    """Select only a unique registered, enabled player, irrespective of state."""
    candidates = [
        entry
        for entry in entries
        if entry.domain == "media_player" and entry.disabled_by is None
    ]
    return candidates[0].entity_id if len(candidates) == 1 else None


def _wake_sound_controls(
    entries: list[er.RegistryEntry],
    manufacturer: str | None = None,
    model: str | None = None,
) -> list[er.RegistryEntry]:
    """Recognise the stock Voice PE firmware convention, not user-facing names.

    Its ESPHome project sets Nabu Casa / Home Assistant Voice PE device metadata
    and exposes the configuration switch with original_name="Wake sound".
    Custom firmware and other devices require an explicit selection.
    """
    if (manufacturer, model) != (
        "Nabu Casa",
        "Home Assistant Voice PE",
    ):
        return []
    return [
        entry
        for entry in entries
        if entry.domain == "switch"
        and entry.disabled_by is None
        and entry.platform == "esphome"
        and entry.original_name == "Wake sound"
        and entry.entity_category == EntityCategory.CONFIG
    ]


def _pick_wake_sound(
    entries: list[er.RegistryEntry],
    manufacturer: str | None = None,
    model: str | None = None,
) -> str | None:
    candidates = _wake_sound_controls(entries, manufacturer, model)
    return candidates[0].entity_id if len(candidates) == 1 else None


def discover_satellite_capabilities(
    hass: HomeAssistant,
    config: QuietHoursConfig,
    *,
    retained_satellites: set[str] | None = None,
) -> list[SatelliteCapabilities]:
    """Resolve controls using the public registry APIs (HA 2026.7 or later).

    Count all enabled entries on the device, including those without live state.
    A partial live-state inventory cannot establish an unambiguous association.
    """
    registry = er.async_get(hass)
    overrides = _override_map(config)
    states = {
        state.entity_id: state
        for state in hass.states.async_all()
        if state.entity_id.startswith("assist_satellite.")
    }
    satellites = (
        states.keys()
        if retained_satellites is None
        else retained_satellites - states.keys()
    )

    result: list[SatelliteCapabilities] = []
    for entity_id in sorted(satellites):
        state = states.get(entity_id)
        satellite = registry.async_get(entity_id)
        if state is None and satellite is None:
            continue
        if satellite is not None and satellite.disabled_by is not None:
            continue
        device_id = satellite.device_id if satellite is not None else None
        try:
            same_device = (
                [
                    entry
                    for entry in er.async_entries_for_device(registry, device_id)
                    if entry.disabled_by is None
                ]
                if device_id is not None
                else []
            )
        except AttributeError as err:
            # Early setup can precede registry loading. Never infer uniqueness
            # from the subset of controls that happens to have live state.
            if retained_satellites is not None or err.name not in {
                "entities",
                "_entities_data",
            }:
                raise
            same_device = []
        device = dr.async_get(hass).async_get(device_id) if device_id else None
        # Newer HA also has child entries without manufacturer/model. Missing
        # metadata cannot establish this firmware convention; do not infer it
        # from a parent device or prevent independent speaker discovery.
        manufacturer = getattr(device, "manufacturer", None)
        model = getattr(device, "model", None)
        override = overrides.get(entity_id)
        auto_media = _pick_media_player(same_device)
        auto_wake = _pick_wake_sound(same_device, manufacturer, model)
        media = (
            override.media_player_entity_id
            if override and override.media_player_entity_id
            else auto_media
        )
        wake = (
            override.wake_sound_entity_id
            if override and override.wake_sound_entity_id
            else auto_wake
        )
        if override:
            if override.media_player_entity_id and (
                (entry := registry.async_get(override.media_player_entity_id))
                is not None
                and entry.disabled_by is not None
            ):
                media = None
            if override.wake_sound_entity_id and (
                (entry := registry.async_get(override.wake_sound_entity_id)) is not None
                and entry.disabled_by is not None
            ):
                wake = None
        name = (
            (state.attributes.get("friendly_name") if state is not None else None)
            or (satellite.name if satellite is not None else None)
            or (satellite.original_name if satellite is not None else None)
            or entity_id
        )
        result.append(
            SatelliteCapabilities(
                satellite_entity_id=entity_id,
                name=str(name),
                device_id=device_id,
                media_player_entity_id=media,
                wake_sound_entity_id=wake,
                media_player_source=(
                    "manual"
                    if override and override.media_player_entity_id
                    else "auto"
                    if auto_media
                    else None
                ),
                wake_sound_source=(
                    "manual"
                    if override and override.wake_sound_entity_id
                    else "auto"
                    if auto_wake
                    else None
                ),
                media_player_candidates=tuple(
                    sorted(
                        entry.entity_id
                        for entry in same_device
                        if entry.entity_id.startswith("media_player.")
                    )
                ),
                wake_sound_candidates=tuple(
                    sorted(
                        entry.entity_id
                        for entry in same_device
                        if entry.entity_id.startswith("switch.")
                    )
                ),
                wake_sound_ambiguous=len(
                    _wake_sound_controls(same_device, manufacturer, model)
                )
                > 1,
            )
        )
    return result


class _QuietHoursStore(PropagatingWriteStore):
    """Check historical ownership before HA's load-time migration can write."""

    _null_payload_label = "Quiet Hours"

    def __init__(
        self, hass: HomeAssistant, validate_generation: Callable[[Any], Any]
    ) -> None:
        super().__init__(hass, _STORAGE_VERSION, _STORAGE_KEY)
        self._validate_generation = validate_generation

    async def async_save(self, data: dict[str, Any]) -> None:
        self._validate_generation(data)
        await super().async_save(data)

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> Any:
        if old_data is None:
            self._raise_null_payload_repair()
        self._validate_generation(old_data)
        if old_major_version == 2:
            # Version 3 adds detached restoration records. Older readers would
            # discard them; use a major version to protect them on downgrade.
            return old_data
        return await super()._async_migrate_func(
            old_major_version, old_minor_version, old_data
        )


class QuietHoursManager:
    """Apply a small global Quiet Hours policy without becoming an automation engine."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._pending_service_calls: dict[tuple[str, ...], asyncio.Task[Any]] = (
            hass.data.setdefault(_PENDING_DISPATCHES, {})
        )
        self._store: Store[dict[str, Any]] = _QuietHoursStore(
            hass, self._decode_generation
        )
        self._config = QuietHoursConfig()
        self._selection_identities: dict[str, list[str]] = {}
        self._deferred_selection_renames: dict[str, str] = {}
        self._active: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self._initialized = False
        self._stopping = False
        self._config_recovery_pending = False
        # Cold-start corruption is distinct from an uncertain in-process save.
        # Do not attempt autonomous readback or device reconciliation in this state.
        self._startup_unavailable_reason: str | None = None
        self._unsubscribers: list[Callable[[], None]] = []
        self._timezone_unsubscribe: Callable[[], None] | None = None
        self._callback_schedule: _CallbackSchedule | None = None
        self._reconciling_schedule: _CallbackSchedule | None = None
        self._control_failures: dict[tuple[str, str], tuple[type[Exception], str]] = {}

    _restoration_deadline: float | None = None
    _retry_startup_io = False
    _reconciling = False

    @property
    def startup_unavailable(self) -> bool:
        return getattr(self, "_startup_unavailable_reason", None) is not None

    def _require_startup_available(self) -> None:
        if reason := getattr(self, "_startup_unavailable_reason", None):
            raise HomeAssistantError(reason)

    def _check_saved_ownership(self, value: Any) -> bool:
        """Quarantine unverified obligations before normalization can discard them.

        A current registry entry cannot identify the original physical owner of
        an old baseline. Preserve the entire stored generation for administrator
        recovery, including verified controls in a mixed store. Observations
        alone have no restoration/application obligation and need no quarantine.
        """
        if not isinstance(value, Mapping):
            return True
        unverified = bool(value.get("targets"))
        for key in ("controls", "pending_controls"):
            controls = value.get(key)
            if not isinstance(controls, Mapping):
                continue
            for entity_id, control in controls.items():
                if not isinstance(control, Mapping):
                    continue
                identity = control.get("registry_identity")
                if not (
                    isinstance(entity_id, str)
                    and isinstance(identity, list)
                    and len(identity) == 3
                    and all(isinstance(part, str) and part for part in identity)
                    and identity[0] == entity_id.partition(".")[0]
                ):
                    unverified = True
        if not unverified:
            return True
        self._startup_unavailable_reason = (
            "Quiet Hours is paused because saved control records lack "
            "verified registry identities. All saved settings and restoration "
            "values are preserved. Administrator review is required: stop Home "
            "Assistant, back up the Quiet Hours store, and follow the legacy "
            "ownership recovery steps in the Quiet Hours documentation."
        )
        self._cancel_scheduled_callbacks()
        if self._initialized or self._config_recovery_pending:
            self._unpublish_state()
        logging.getLogger(__name__).error(self._startup_unavailable_reason)
        return False

    @property
    def config(self) -> QuietHoursConfig:
        return self._config

    @property
    def active(self) -> dict[str, Any] | None:
        if self._active is None:
            return None
        active = deepcopy(self._active)
        active["controls"] = {
            key: value
            for key, value in active.get("controls", {}).items()
            if isinstance(value, Mapping)
        }
        return active

    async def async_setup(self) -> None:
        async with self._lock:
            if (
                getattr(self, "_stopping", False)
                or self.startup_unavailable
                or not global_runtime_available(self.hass)
            ):
                return
            if getattr(self, "_config_recovery_pending", False):
                # A public getter may revisit an invalidated live manager. Its
                # retained ownership must go through authoritative recovery,
                # never the permissive cold-start migration below.
                if not await self._async_recover_configuration_locked():
                    return
            elif self._initialized:
                return
            else:
                if not await self._async_load_initial_state_locked(
                    retry_io=self._retry_startup_io
                ):
                    return
                self._reschedule()
                self._timezone_unsubscribe = self.hass.bus.async_listen(
                    EVENT_CORE_CONFIG_UPDATE, self._handle_core_config_update
                )
        try:
            await self.async_reconcile()
        except Exception as err:
            # The generation is already loaded. Leave its retry and shutdown
            # hooks in place if initial reconciliation encounters a write error.
            log_handled_failure(
                logging.getLogger(__name__),
                "Quiet Hours initial reconciliation deferred",
                err,
            )

    async def _async_load_initial_state_locked(self, *, retry_io: bool = False) -> bool:
        # Parse a complete generation before installing any of it. Missing
        # storage is a legitimate fresh install; a malformed saved payload
        # must never become default configuration with lost restore baselines.
        try:
            stored = await _async_settle_store_io(self._store.async_load())
            config, identities, active = self._decode_generation(stored)
        except (
            HomeAssistantError,
            OSError,
            NotImplementedError,
            ValueError,
            TypeError,
            AttributeError,
        ) as err:
            if retry_io and isinstance(err, OSError):
                raise
            if self.startup_unavailable:
                # The Store's migration guard already recorded the
                # specific recovery reason without rewriting its file.
                return False
            # The feature remains unavailable for this process. In particular,
            # neither an empty state nor speculative controls may be persisted.
            self._startup_unavailable_reason = (
                "Quiet Hours saved storage is unreadable or malformed. "
                "Its data is preserved; repair it while Home Assistant is "
                "stopped, then restart Home Assistant."
            )
            logging.getLogger(__name__).error(
                "Quiet Hours disabled: saved storage needs repair (%s)",
                type(err).__name__,
            )
            return False
        self._config = config
        self._selection_identities = identities
        self._active = active
        self._persisted_active = deepcopy((stored or {}).get("active"))
        self._config_recovery_pending = False
        self._initialized = True
        return True

    async def async_restore_saved_controls(self) -> bool:
        """Settle prior ownership once, without starting or publishing a policy.

        Use a fresh, uncached manager. Stopping fences any readback/recovery path
        that might otherwise reschedule automation while saved state is loaded.
        """
        if self._initialized:
            raise RuntimeError(
                "Startup restoration requires a fresh Quiet Hours manager"
            )
        self._stopping = True

        async def restore() -> bool:
            async with self._lock:
                if not await self._async_load_initial_state_locked(retry_io=True):
                    return False
                if self._active is not None:
                    self._restoration_deadline = (
                        asyncio.get_running_loop().time() + _RESTORATION_SERVICE_BUDGET
                    )
                    await self._async_restore_locked(preserve_released=True)
                active = self._active or {}
                return (
                    self._config_recovery_pending
                    or bool(active.get("detached_controls"))
                    or any(
                        control.get("application_state") != "prepared"
                        or control.get("restoration_pending")
                        for control in active.get("controls", {}).values()
                    )
                )

        return await _async_settle_store_io(restore())

    async def async_suspend(self) -> None:
        """Retire this generation while retaining its durable effects and receipts."""
        await self._async_retire(restore=False)

    async def async_shutdown(self) -> None:
        """Permanently retire this generation and attempt verified restoration."""
        await self._async_retire(restore=True)

    async def _async_retire(self, *, restore: bool) -> None:
        # Unsubscribing cannot retract callbacks already queued on this lock.
        self._stopping = True
        self._detach_timezone_listener()
        # Removal discards this manager after the await. Retain ownership through
        # lock acquisition, restoration and cleanup before forwarding cancellation.
        await _async_settle_store_io(self._async_finish_shutdown(restore=restore))

    def _detach_timezone_listener(self) -> None:
        unsubscribe = self._timezone_unsubscribe
        self._timezone_unsubscribe = None
        if unsubscribe is not None:
            self._unsubscribe_callback(unsubscribe)

    async def _async_finish_shutdown(self, *, restore: bool) -> None:
        async with self._lock:
            self._cancel_scheduled_callbacks()
            try:
                if restore and not self.startup_unavailable:
                    self._restoration_deadline = (
                        asyncio.get_running_loop().time() + _RESTORATION_SERVICE_BUDGET
                    )
                    await self._async_restore_locked(preserve_released=True)
            finally:
                # Recovery can rearm an authoritative generation while stopping.
                self._cancel_scheduled_callbacks()
                if restore:
                    self._unpublish_state()

    def _selected_entity_ids(self, config: QuietHoursConfig | None = None) -> set[str]:
        return {
            entity_id
            for override in (config or self._config).overrides
            for entity_id in (
                override.satellite_entity_id,
                override.media_player_entity_id,
                override.wake_sound_entity_id,
            )
            if entity_id
        }

    @staticmethod
    def _normalize_selection_identities(
        value: Any, config: QuietHoursConfig
    ) -> dict[str, list[str]]:
        if value is None:
            return {}
        if not isinstance(value, Mapping):
            raise ValueError("Quiet Hours selection identities are invalid")
        selected = {
            entity_id
            for override in config.overrides
            for entity_id in (
                override.satellite_entity_id,
                override.media_player_entity_id,
                override.wake_sound_entity_id,
            )
            if entity_id
        }
        result = {}
        for entity_id in selected:
            identity = value.get(entity_id)
            if identity is None:
                continue
            if (
                not isinstance(identity, list)
                or len(identity) != 3
                or not all(isinstance(part, str) and part for part in identity)
                or identity[0] != entity_id.split(".")[0]
            ):
                raise ValueError("Quiet Hours selection identity is invalid")
            result[entity_id] = list(identity)
        return result

    def _discover_capabilities(self) -> list[SatelliteCapabilities]:
        return self._filter_selected_capabilities(
            discover_satellite_capabilities(self.hass, self._config)
        )

    def _filter_selected_capabilities(
        self, discovered: list[SatelliteCapabilities]
    ) -> list[SatelliteCapabilities]:
        """Do not redirect a removed manual selection to an ID's new owner."""
        identities = getattr(self, "_selection_identities", {})
        deferred = getattr(self, "_deferred_selection_renames", {})
        conflicts = set(deferred) | set(deferred.values())
        if not identities and not conflicts:
            return discovered
        registry = er.async_get(self.hass)

        def matches(entity_id: str | None, *, manual: bool = True) -> bool:
            if entity_id in conflicts:
                return False
            identity = identities.get(entity_id) if manual else None
            return (
                identity is None or registry.async_get_entity_id(*identity) == entity_id
            )

        capabilities = []
        for item in discovered:
            if not matches(item.satellite_entity_id):
                continue
            capabilities.append(
                replace(
                    item,
                    media_player_entity_id=item.media_player_entity_id
                    if matches(
                        item.media_player_entity_id,
                        manual=item.media_player_source == "manual",
                    )
                    else None,
                    wake_sound_entity_id=item.wake_sound_entity_id
                    if matches(
                        item.wake_sound_entity_id,
                        manual=item.wake_sound_source == "manual",
                    )
                    else None,
                )
            )
        return capabilities

    def discovery_snapshot(self) -> list[dict[str, Any]]:
        return [item.as_dict() for item in self._discover_capabilities()]

    def _selection_issue(self, entity_id: str) -> dict[str, str] | None:
        """Explain why one saved selection cannot currently be used."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        state = self.hass.states.get(entity_id)
        identities = getattr(self, "_selection_identities", {})
        identity = identities.get(entity_id)
        deferred = getattr(self, "_deferred_selection_renames", {})
        if entity_id in deferred or entity_id in deferred.values():
            return {"status": "rename_conflict"}
        if entry is None:
            return {
                "status": "missing"
                if identity is not None or state is None
                else "invalid"
            }
        current = [
            getattr(entry, key, None) for key in ("domain", "platform", "unique_id")
        ]
        if getattr(entry, "disabled_by", None) is not None or not all(
            isinstance(part, str) and part for part in current
        ):
            return {"status": "invalid"}
        if identity is not None and current != identity:
            if current in identities.values():
                return {"status": "rename_conflict"}
            return {
                "status": "replaced",
                "review_token": sha256(json.dumps(current).encode()).hexdigest(),
            }
        if state is None or state.state in {"unavailable", "unknown"}:
            return {"status": "unavailable"}
        return None

    def revision(self) -> str:
        """Identify the saved policy and its selected physical controls."""
        return sha256(
            json.dumps(
                [self._config.as_dict(), getattr(self, "_selection_identities", {})],
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()

    def snapshot(self) -> dict[str, Any]:
        if reason := getattr(self, "_startup_unavailable_reason", None):
            return {"available": False, "error": reason}
        if getattr(self, "_config_recovery_pending", False):
            return {
                "available": False,
                "recovery_pending": True,
                "error": "Quiet Hours is waiting to recover its saved policy.",
            }
        now = dt_util.now()
        period = (
            quiet_period_for(now, self._config.start, self._config.end)
            if self._config.enabled
            else None
        )
        satellites = self._discover_capabilities()
        return {
            "config": self._config.as_dict(),
            "revision": self.revision(),
            "active": period is not None,
            "period_started_at": period.start.isoformat() if period else None,
            "period_ends_at": period.end.isoformat() if period else None,
            "owned_controls": sorted((self._active or {}).get("controls", {})),
            "state_entity_id": _STATE_ENTITY_ID,
            "satellites": [item.as_dict() for item in satellites],
            "control_status": self._control_status(period, satellites),
            "detached_restore_count": len(
                (self._active or {}).get("detached_controls", {})
            ),
            "selection_issues": {
                entity_id: issue
                for entity_id in sorted(self._selected_entity_ids())
                if (issue := self._selection_issue(entity_id)) is not None
            },
        }

    def _control_status(
        self, period: QuietPeriod | None, satellites: list[SatelliteCapabilities]
    ) -> list[dict[str, Any]]:
        """Project saved ownership and current reports without changing either."""
        active = self._active or {}
        controls = active.get("controls", {})
        pending = active.get("pending_controls", {})
        selected = self._desired_controls(satellites) if period is not None else {}
        observed = (
            set(active.get("observed_controls", ()))
            if period and self._active_period_overlaps(period)
            else set()
        )
        result = []
        for entity_id in sorted(controls.keys() | pending.keys() | selected.keys()):
            control = controls.get(entity_id)
            volume = entity_id.startswith("media_player.")
            current = (
                _current_volume(self.hass, entity_id)
                if volume
                else _current_switch(self.hass, entity_id)
            )
            supported = not volume or _supports_volume_set(self.hass, entity_id)
            if control and (
                period is None
                or control.get("restoration_pending")
                or control.get("restoration_awaiting_feedback")
            ):
                status = "pending_restoration"
            elif current is None:
                status = "unavailable"
            elif not supported:
                status = "unsupported"
            elif control:
                if (
                    control.get("application_state") == "awaiting_feedback"
                    or control.get("retarget_awaiting_feedback")
                    or (
                        "pending_quiet_value" in control
                        and control.get("pending_retarget_state") != "prepared"
                    )
                ):
                    status = "awaiting_feedback"
                elif control.get("application_state") == "prepared":
                    status = "pending_application"
                elif self._control_values_equal(
                    control["kind"], current, self._attained_quiet_value(control)
                ):
                    policy_value = (
                        min(self._config.max_volume, control["original_value"])
                        if volume
                        else self._config.wake_sound == "on"
                    )
                    status = (
                        "pending_retarget"
                        if control.get("retarget_reapply")
                        or "pending_quiet_value" in control
                        or (
                            (volume or self._config.wake_sound != "unchanged")
                            and policy_value != control["quiet_value"]
                        )
                        else "applied"
                    )
                else:
                    status = "report_changed"
            elif entity_id in pending:
                status = "pending_application"
            elif entity_id in observed:
                unchanged = self._unchanged_observation(entity_id)
                target = selected[entity_id]
                if unchanged is None or not self._control_values_equal(
                    target.kind, current, unchanged[1]
                ):
                    status = "unowned"
                elif (
                    current > target.value + _VOLUME_TOLERANCE
                    if volume
                    else current != target.value
                ):
                    # The policy can be durable before its first device write.
                    status = "pending_application"
                else:
                    status = "already_quiet"
            else:
                continue
            result.append(
                {
                    "entity_id": entity_id,
                    "status": status,
                    "available": current is not None,
                }
            )
        return result

    async def async_set_enabled(self, enabled: bool) -> dict[str, Any]:
        """Enable or disable the daily schedule without changing its policy."""
        self._require_startup_available()
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        async with self._lock:
            self._require_startup_available()
            if self._stopping:
                raise HomeAssistantError("Quiet Hours is shutting down")
            if not await self._async_recover_configuration_locked():
                raise ValueError(
                    "Quiet Hours configuration recovery is pending; retry later"
                )
            if (
                self._selected_entity_ids()
                and not await self._async_resolve_control_identities_locked()
            ):
                raise ValueError("Quiet Hours selections are changing; retry later")
            config = self.config.as_dict()
            revision = self.revision()
        config["enabled"] = enabled
        # A toggle owns only enabled, never a stale copy of a renamed selection
        # or a concurrent administrator's policy edit.
        return await self.async_update_config(config, expected_revision=revision)

    async def async_rebind_selection(
        self, entity_id: str, *, expected_revision: str, review_token: str
    ) -> dict[str, Any]:
        """Explicitly bind a saved selection to the reviewed replacement."""
        return await self.async_update_config(
            self.config.as_dict(),
            expected_revision=expected_revision,
            replacement=(entity_id, review_token),
        )

    async def async_update_config(
        self,
        value: Any,
        *,
        expected_revision: str | None = None,
        replacement: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        self._require_startup_available()
        candidate = _config_from_data(value)
        failure: BaseException | None = None
        schedule_failure: Exception | None = None
        async with self._lock:
            self._require_startup_available()
            if getattr(self, "_stopping", False):
                raise HomeAssistantError("Quiet Hours is shutting down")
            if not await self._async_recover_configuration_locked():
                raise ValueError(
                    "Quiet Hours configuration recovery is pending; retry later"
                )
            # Resolve renames before comparing the editor's saved baseline.
            if (
                self._selected_entity_ids() or self._selected_entity_ids(candidate)
            ) and not await self._async_resolve_control_identities_locked():
                raise ValueError(
                    "Quiet Hours selections are changing; reload and try again"
                )
            if expected_revision is not None and expected_revision != self.revision():
                raise ValueError(
                    "Quiet Hours configuration changed; reload before saving"
                )
            # Legacy callers have no revision. Do not let an obsolete, newly
            # introduced ID silently remove a currently bound manual selection.
            if getattr(self, "_selection_identities", {}):
                for entity_id in (
                    self._selected_entity_ids(candidate) - self._selected_entity_ids()
                ):
                    if (
                        er.async_get(self.hass).async_get(entity_id) is None
                        and self.hass.states.get(entity_id) is None
                    ):
                        raise ValueError(
                            "A Quiet Hours selection no longer exists; reload before saving"
                        )
            previous = self._config
            previous_identities = getattr(self, "_selection_identities", {})
            previous_renames = getattr(self, "_deferred_selection_renames", {})
            previous_active = deepcopy(self._active)
            if replacement is not None:
                entity_id, review_token = replacement
                issue = (
                    self._selection_issue(entity_id)
                    if entity_id in self._selected_entity_ids()
                    else None
                )
                if issue != {"status": "replaced", "review_token": review_token}:
                    raise ValueError(
                        "The reviewed replacement changed or is unavailable; reload Quiet Hours"
                    )
                entry = er.async_get(self.hass).async_get(entity_id)
                assert entry is not None
                self._selection_identities = {
                    **previous_identities,
                    entity_id: [entry.domain, entry.platform, entry.unique_id],
                }
            self._config = candidate
            new_selections = self._selected_entity_ids(
                candidate
            ) - self._selected_entity_ids(previous)
            persistence_started = False
            try:
                # An explicit selection edit uses the existing departure/restore
                # contract, even when clearing it leaves automatic discovery
                # ambiguous. Persist that intent atomically with the new policy.
                departures = self._selected_entity_ids(
                    previous
                ) - self._selected_entity_ids(candidate)
                detached_departures = {
                    _detached_control_key(identity)
                    for entity_id in departures
                    if (identity := previous_identities.get(entity_id)) is not None
                }
                active = self._active or {}
                for control_key, control in chain(
                    active.get("controls", {}).items(),
                    active.get("detached_controls", {}).items(),
                ):
                    satellite_id = control["satellite_entity_id"]
                    if control_key in departures or control_key in detached_departures:
                        control["restoration_pending"] = True
                    if replacement is not None and satellite_id == replacement[0]:
                        control["restoration_pending"] = True
                        control["restore_before_apply"] = True
                self._migrate_selected_entity_ids(new_selections=new_selections)
                candidate = self._config
                now = dt_util.now()
                old_period = (
                    quiet_period_for(now, previous.start, previous.end)
                    if previous.enabled
                    else None
                )
                new_period = (
                    quiet_period_for(now, candidate.start, candidate.end)
                    if candidate.enabled
                    else None
                )
                if (
                    self._active is not None
                    and old_period is not None
                    and self._active_period_overlaps(old_period)
                    and new_period is not None
                ):
                    self._active.update(
                        period_started_at=new_period.start.isoformat(),
                        period_ends_at=new_period.end.isoformat(),
                    )
                    # A policy save is not permission to reclaim a released
                    # device. Keep observations, including detached ones, until
                    # reconciliation can verify any untouched baseline.
                    self._active["observed_controls"] = list(
                        dict.fromkeys(
                            [
                                *self._active.get("observed_controls", []),
                                *self._active.get("controls", {}),
                                *self._active.get("pending_controls", {}),
                            ]
                        )
                    )
                persistence_started = True
                await self._async_save_locked()
            except BaseException as err:
                failure = err
                if not persistence_started or self._config_recovery_pending:
                    # Before persistence, or when readback cannot settle the
                    # write, the speculative policy cannot own device effects.
                    self._config = previous
                    self._selection_identities = previous_identities
                    self._deferred_selection_renames = previous_renames
                    self._active = previous_active
            needs_reconcile = failure is None or self._config != previous
            needs_reconcile |= self._selection_identities != previous_identities
            if needs_reconcile and not self._config_recovery_pending:
                # A queued callback may acquire the lock immediately after
                # this update. Give the authoritative policy its own timers
                # before exposing it, including after committed cancellation.
                try:
                    self._reschedule()
                except Exception as err:
                    schedule_failure = err
                    log_handled_failure(
                        logging.getLogger(__name__),
                        "Quiet Hours could not schedule policy callbacks; reload the integration",
                        err,
                    )
        if needs_reconcile and not self._config_recovery_pending:
            # Release the policy lock first. Device reconciliation takes it
            # again and leaves durable ownership for a scheduled retry on failure.
            task = asyncio.create_task(self.async_reconcile())
            cancellation = await async_wait_owned_cleanup(task)
            try:
                task.result()
            except BaseException as recovery_error:
                if failure is not None:
                    raise failure from recovery_error
                if cancellation is not None:
                    raise cancellation from recovery_error
                if isinstance(recovery_error, Exception):
                    mark_mutation_failure(recovery_error, "committed")
                raise
            if failure is None and cancellation is not None:
                raise cancellation
        if failure is not None:
            raise failure
        if schedule_failure is not None:
            raise mark_mutation_failure(
                HomeAssistantError(
                    "Quiet Hours policy was saved. Reload the integration to restore scheduled transitions."
                ),
                "committed",
            ) from schedule_failure
        return self.snapshot()

    async def _async_recover_configuration_locked(self) -> bool:
        """Suspend device changes until an ambiguous config write is read back."""
        if self.startup_unavailable:
            return False
        if not getattr(self, "_config_recovery_pending", False):
            self._config_recovery_pending = False
            return True
        try:
            await _async_settle_store_io(self._async_reload_generation_locked())
        except Exception:
            return False
        return True

    async def _async_reload_generation_locked(self) -> None:
        """Validate both halves before installing an authoritative generation."""
        recovering = (
            getattr(self, "_config_recovery_pending", False) or not self._initialized
        )
        stored = await self._store.async_load()
        if stored is not None and not isinstance(stored, Mapping):
            raise ValueError("Quiet Hours configuration storage is invalid")
        if self._active is not None and (
            stored is None or "config" not in stored or "active" not in stored
        ):
            raise ValueError("Quiet Hours saved ownership is unavailable")
        raw = stored or {}
        config, identities, active = self._decode_generation(stored)
        self._config = config
        self._selection_identities = identities
        self._active = active
        self._persisted_active = deepcopy(raw.get("active"))
        self._mark_generation_available()
        # Installing a readback generation must also secure its callbacks before
        # deferred caller cancellation can leave the recovery operation.
        if recovering:
            self._reschedule()

    def _decode_generation(
        self, stored: Any
    ) -> tuple[QuietHoursConfig, dict[str, list[str]], dict[str, Any] | None]:
        if stored is not None and not isinstance(stored, Mapping):
            raise ValueError("Quiet Hours storage must be an object")
        raw = stored if stored is not None else {}
        if not self._check_saved_ownership(raw.get("active")):
            self._require_startup_available()
        if "config" in raw and not isinstance(raw["config"], Mapping):
            raise ValueError("Quiet Hours saved config is invalid")
        config = _config_from_data(raw.get("config"))
        if "selection_identities" in raw and (
            not isinstance(raw["selection_identities"], Mapping)
            or any(
                not self._identity_matches(identity, entity_id)
                for entity_id, identity in raw["selection_identities"].items()
            )
        ):
            raise ValueError("Quiet Hours saved selection identities are invalid")
        identities = self._normalize_selection_identities(
            raw.get("selection_identities"), config
        )
        active = self._normalize_active(raw_active := raw.get("active"))
        if raw_active is not None:
            if active is None:
                raise ValueError("Quiet Hours saved ownership is invalid")
            self._validate_persisted_active(raw_active, active)
        return config, identities, active

    @staticmethod
    def _identity_matches(identity: Any, entity_id: Any) -> bool:
        return (
            isinstance(entity_id, str)
            and valid_entity_id(entity_id)
            and isinstance(identity, list)
            and len(identity) == 3
            and all(isinstance(part, str) and part for part in identity)
            and identity[0] == entity_id.partition(".")[0]
        )

    def _validate_persisted_active(
        self, raw: Mapping[str, Any], active: dict[str, Any]
    ) -> None:
        """Reject a generation if normalizing it would lose ownership evidence."""
        if raw.get("applied_at") is not None and _safe_iso(raw["applied_at"]) is None:
            raise ValueError("Quiet Hours saved application timestamp is invalid")
        observed = raw.get("observed_controls", [])
        if not isinstance(observed, list) or any(
            not isinstance(entity_id, str)
            or not valid_entity_id(entity_id)
            or entity_id.partition(".")[0] not in _CONTROL_DOMAINS
            for entity_id in observed
        ):
            raise ValueError("Quiet Hours saved observations are invalid")
        observed_identities = raw.get("observed_identities", {})
        if not isinstance(observed_identities, Mapping) or any(
            entity_id not in active["observed_controls"]
            or not self._identity_matches(identity, entity_id)
            for entity_id, identity in observed_identities.items()
        ):
            raise ValueError("Quiet Hours saved observation identities are invalid")

        physical_controls: set[tuple[str, ...]] = set()
        for group in ("controls", "pending_controls", "detached_controls"):
            records = raw.get(group, {})
            if (
                not isinstance(records, Mapping)
                or records.keys() != active.get(group, {}).keys()
            ):
                raise ValueError(
                    "Quiet Hours has invalid or overlapping saved controls"
                )
            for entity_id, record in records.items():
                normalized = active[group][entity_id]
                domain = "media_player" if normalized["kind"] == "volume" else "switch"
                identity = normalized["registry_identity"]
                if (
                    (
                        group != "detached_controls"
                        and (
                            not valid_entity_id(entity_id)
                            or entity_id.partition(".")[0] != domain
                        )
                    )
                    or identity[0] != domain
                    or tuple(identity) in physical_controls
                ):
                    raise ValueError(
                        "Quiet Hours saved physical control identity is invalid"
                    )
                physical_controls.add(tuple(identity))
                self._validate_persisted_control(record, normalized)

    def _validate_persisted_control(
        self, raw: Mapping[str, Any], normalized: Mapping[str, Any]
    ) -> None:
        satellite = raw.get("satellite_entity_id", "")
        if satellite != "" and (
            not isinstance(satellite, str)
            or not valid_entity_id(satellite)
            or not satellite.startswith("assist_satellite.")
        ):
            raise ValueError("Quiet Hours saved satellite entity is invalid")
        if "satellite_registry_identity" in raw and not self._identity_matches(
            raw["satellite_registry_identity"], satellite
        ):
            raise ValueError("Quiet Hours saved satellite identity is invalid")
        for field in (
            "application_state",
            "application_context_id",
            "attained_context_id",
            "attained_value",
            "initial_dispatch_period",
            "pending_application_context_id",
            "pending_quiet_value",
            "restoration_context_id",
            "restoration_feedback_until",
            "retarget_feedback_until",
        ):
            if field in raw and field not in normalized:
                raise ValueError(f"Quiet Hours saved {field} is invalid")
        for field in (
            "restoration_pending",
            "restore_before_apply",
            "restoration_awaiting_feedback",
            "retarget_awaiting_feedback",
            "retarget_reapply",
        ):
            if field in raw and (
                not isinstance(raw[field], bool)
                or (raw[field] and field not in normalized)
            ):
                raise ValueError(f"Quiet Hours saved {field} is invalid")
        if (
            normalized.get("application_state") in ("prepared", "awaiting_feedback")
            and "application_context_id" not in normalized
        ) or (
            "pending_application_context_id" in normalized
            and "pending_quiet_value" not in normalized
        ):
            raise ValueError("Quiet Hours saved application receipt is incomplete")
        receipts = raw.get("prior_retarget_receipts", {})
        if (
            not isinstance(receipts, Mapping)
            or receipts.keys() != normalized.get("prior_retarget_receipts", {}).keys()
        ):
            raise ValueError("Quiet Hours saved prior retarget receipts are invalid")

    def _mark_generation_available(self) -> None:
        self._config_recovery_pending = False
        self._initialized = True

    def _invalidate_generation(self) -> None:
        # Keep unresolved ownership for diagnostics and retry; forbid actions
        # until authoritative readback succeeds, including while disabled.
        self._config_recovery_pending = True
        self._initialized = False
        try:
            try:
                self._reschedule()
            finally:
                if not getattr(self, "_stopping", False):
                    self._publish_state(None)
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Quiet Hours could not publish recovery or schedule a retry; reload the integration",
                err,
            )

    def _active_period_overlaps(self, period: QuietPeriod) -> bool:
        """Preserve ownership across a continuously quiet schedule change."""
        if self._active is None:
            return False
        start = _safe_iso(self._active.get("period_started_at"))
        end = _safe_iso(self._active.get("period_ends_at"))
        return (
            start is not None
            and end is not None
            and start < period.end
            and period.start < end
        )

    @asynccontextmanager
    async def _own_reconciliation(
        self, schedule: _CallbackSchedule | None
    ) -> AsyncIterator[bool]:
        async with self._lock:
            if schedule is not None and not self._owns_callback_schedule(schedule):
                yield False
                return
            self._reconciling_schedule = schedule
            self._reconciling = True
            try:
                yield True
            except _ObsoleteQuietHoursCallback:
                pass
            finally:
                self._reconciling = False
                self._reconciling_schedule = None

    def _configured_time_zone(self) -> str:
        return getattr(getattr(self.hass, "config", None), "time_zone", "UTC")

    def _owns_callback_schedule(self, schedule: _CallbackSchedule) -> bool:
        return (
            schedule is getattr(self, "_callback_schedule", None)
            and schedule.time_zone == self._configured_time_zone()
            and not getattr(self, "_stopping", False)
            and not self.startup_unavailable
            and global_runtime_available(self.hass)
        )

    def _require_current_callback_schedule(self) -> None:
        schedule = getattr(self, "_reconciling_schedule", None)
        if self._reconciling and (
            self._stopping or not global_runtime_available(self.hass)
        ):
            raise _ObsoleteQuietHoursCallback
        if schedule is not None and not self._owns_callback_schedule(schedule):
            raise _ObsoleteQuietHoursCallback

    async def async_reconcile(
        self,
        *,
        now: datetime | None = None,
        _schedule: _CallbackSchedule | None = None,
    ) -> None:
        """Reconcile the scheduled policy using cross-version-safe discovery."""
        async with self._own_reconciliation(_schedule) as admitted:
            if (
                not admitted
                or getattr(self, "_stopping", False)
                or self.startup_unavailable
                or not global_runtime_available(self.hass)
            ):
                return
            recovering = getattr(self, "_config_recovery_pending", False)
            if not self._initialized and not recovering:
                return
            if not await self._async_recover_configuration_locked():
                return
            if recovering and _schedule is not None:
                # A current recovery tick can finish under the authoritative
                # schedule it just rearmed, provided its timezone is still valid.
                recovered_schedule = self._callback_schedule
                if (
                    recovered_schedule is None
                    or recovered_schedule.time_zone != _schedule.time_zone
                ):
                    return
                self._reconciling_schedule = recovered_schedule
            self._require_current_callback_schedule()
            now = dt_util.now() if now is None else dt_util.as_local(now)
            period = (
                quiet_period_for(now, self._config.start, self._config.end)
                if self._config.enabled
                else None
            )
            self._publish_state(period)
            if not await self._async_resolve_control_identities_locked():
                return
            self._require_current_callback_schedule()
            if period is None:
                await self._async_restore_locked(period_ended=True)
                if (
                    not self._config.enabled
                    and self._active is None
                    and self._unsubscribers
                ):
                    self._reschedule()
                return

            period_id = period.start.isoformat()
            if (
                self._active is not None
                and self._active.get("period_started_at") != period_id
            ):
                if not self._active_period_overlaps(period):
                    # Expire observations, not the still-required quiet effect.
                    # Discovery below decides which controls can carry forward
                    # and which must restore before a fresh application.
                    controls = self._active.get("controls", {})
                    for control in chain(
                        controls.values(),
                        self._active.get("detached_controls", {}).values(),
                    ):
                        if control.get("application_state") == "awaiting_feedback":
                            control.setdefault(
                                "initial_dispatch_period",
                                self._active["period_started_at"],
                            )
                        control.update(
                            restoration_pending=True, restore_before_apply=True
                        )
                    self._active["observed_controls"] = sorted(controls)
                    self._active.pop("detached_observations", None)
                    self._active.pop("unchanged_values", None)
                    self._active["pending_controls"] = {}
                    self._active["observed_identities"] = {
                        key: identity
                        for key, identity in self._active.get(
                            "observed_identities", {}
                        ).items()
                        if key in controls
                    }
                if self._active is not None:
                    self._active.update(
                        {
                            "period_started_at": period_id,
                            "period_ends_at": period.end.isoformat(),
                            "applied_at": now.isoformat(),
                        }
                    )
                    await self._async_save_locked()
            self._require_current_callback_schedule()
            capabilities = self._discover_capabilities()
            # A newly recognisable automatic candidate must not displace a
            # verified current-period owner either. Blank only the application
            # snapshot; the editor still shows fresh discovery for future periods.
            for index, item in enumerate(capabilities):
                for entity_id, control in (
                    (self._active or {}).get("controls", {}).items()
                ):
                    if self._ambiguous_control_satellite(entity_id, control, [item]):
                        item = (
                            replace(item, media_player_entity_id=None)
                            if control["kind"] == "volume"
                            else replace(item, wake_sound_entity_id=None)
                        )
                capabilities[index] = item
            desired = self._desired_controls(capabilities)
            retained = self._temporarily_absent_controls(capabilities, desired)
            await self._async_reconcile_controls_locked(
                capabilities, desired, temporarily_absent=retained
            )
            await self._async_retry_pending_restores_locked(exclude=retained)
            self._require_current_callback_schedule()

            if self._active is None:
                self._active = {
                    "period_started_at": period_id,
                    "period_ends_at": period.end.isoformat(),
                    "applied_at": now.isoformat(),
                    "controls": {},
                    "observed_controls": [],
                }
                await self._async_save_locked()

            controls = self._active.setdefault("controls", {})
            pending = self._active.get("pending_controls", {})
            for entity_id, target in desired.items():
                self._require_current_callback_schedule()
                control = controls.get(entity_id) or pending.get(entity_id) or {}
                if (
                    self._control_dispatch_key(entity_id, control)
                    in self._pending_service_calls
                ):
                    continue
                satellite = target.satellite_for(control)
                if len(target.satellites) > 1 and self._satellite_selection_replaced(
                    control, satellite
                ):
                    satellite = min(target.satellites - {satellite})
                if target.kind == "volume":
                    await self._async_apply_volume_locked(
                        satellite,
                        entity_id,
                        controls,
                        desired=float(target.value),
                    )
                else:
                    await self._async_apply_switch_locked(
                        satellite,
                        entity_id,
                        bool(target.value),
                        controls,
                    )

    async def _async_resolve_control_identities_locked(
        self, *, settle_pending: bool = True
    ) -> bool:
        # A registry event can arrive while the prior migration is being saved.
        # Settle the complete selection/ownership mapping before discovery can
        # mistake a renamed satellite for a new one with automatic controls.
        follow_bindings = bool(self._selected_entity_ids()) or (
            settle_pending
            and any(
                isinstance(control, Mapping)
                and control.get("satellite_registry_identity")
                for control in (self._active or {}).get("pending_controls", {}).values()
            )
        )
        for _ in range(8 if follow_bindings else 1):
            changed = self._migrate_selected_entity_ids()
            if self._migrate_control_entity_ids():
                changed = True
            if not changed:
                return True
            await self._async_save_control_state_locked()
        # Continuous registry churn must not cause unbounded writes or actions
        # against a stale discovery snapshot. The next reconciliation retries.
        return not follow_bindings

    def _migrate_selected_entity_ids(
        self, *, new_selections: Collection[str] = ()
    ) -> bool:
        """Follow manual selections before deciding which owned controls departed."""
        previous = getattr(self, "_selection_identities", {})
        selected = self._selected_entity_ids()
        if not selected:
            self._selection_identities = {}
            self._deferred_selection_renames = {}
            return bool(previous)
        registry = er.async_get(self.hass)
        bound: dict[str, list[str]] = {}
        destinations: dict[str, str] = {}
        sources_by_destination: dict[str, list[str]] = defaultdict(list)
        controls = (self._active or {}).get("controls", {})
        # Upgrade old selections from verified ownership before looking up a
        # current ID. The lookup may already belong to another saved selection.
        verified = {
            entity_id: (
                self._entity_registry_identity(entity_id)
                if entity_id in new_selections
                else previous.get(entity_id)
                or controls.get(entity_id, {}).get("registry_identity")
            )
            for entity_id in selected
        }
        claimed_identities = {
            tuple(identity) for identity in verified.values() if identity
        }
        for entity_id in selected:
            identity = verified[entity_id]
            if identity is None:
                entry = registry.async_get(entity_id)
                parts = [
                    getattr(entry, field, None)
                    for field in ("domain", "platform", "unique_id")
                ]
                identity = (
                    parts
                    if all(isinstance(part, str) and part for part in parts)
                    and tuple(parts) not in claimed_identities
                    else None
                )
            current = registry.async_get_entity_id(*identity) if identity else entity_id
            destination = current if isinstance(current, str) else entity_id
            destinations[entity_id] = destination
            sources_by_destination[destination].append(entity_id)
            if identity:
                bound[entity_id] = list(cast(list[str], identity))

        # Keep colliding selections at their saved IDs. A move into any
        # retained ID must defer as well, so a rename chain cannot overwrite it.
        blocked = {
            entity_id
            for sources in sources_by_destination.values()
            if len(sources) > 1
            for entity_id in sources
        }
        unresolved = deque(blocked)
        while unresolved:
            entity_id = unresolved.popleft()
            for source in sources_by_destination.get(entity_id, ()):
                if source not in blocked:
                    blocked.add(source)
                    unresolved.append(source)
        self._deferred_selection_renames = {
            entity_id: destinations[entity_id]
            for entity_id in blocked
            if destinations[entity_id] != entity_id
        }
        for entity_id in blocked:
            destinations[entity_id] = entity_id
        identities = {
            destinations[entity_id]: identity for entity_id, identity in bound.items()
        }

        def selected_id(entity_id: str | None) -> str | None:
            return destinations.get(entity_id, entity_id) if entity_id else None

        overrides = tuple(
            replace(
                override,
                satellite_entity_id=destinations.get(
                    override.satellite_entity_id, override.satellite_entity_id
                ),
                media_player_entity_id=selected_id(override.media_player_entity_id),
                wake_sound_entity_id=selected_id(override.wake_sound_entity_id),
            )
            for override in self._config.overrides
        )
        associations_changed = False
        if self._active is not None:
            for key in ("controls", "pending_controls"):
                for control in self._active.get(key, {}).values():
                    old_satellite = control.get("satellite_entity_id")
                    satellite = destinations.get(old_satellite, old_satellite)
                    if satellite != old_satellite:
                        # The selected satellite's stable identity followed a
                        # rename; this is not a change of device association.
                        control["satellite_entity_id"] = satellite
                        associations_changed = True
        changed = (
            associations_changed
            or overrides != self._config.overrides
            or identities != previous
        )
        if changed:
            self._config = replace(self._config, overrides=overrides)
            self._selection_identities = identities
        return changed

    def _migrate_control_entity_ids(self) -> bool:
        """Follow registry identities when owned speakers or switches are renamed."""
        if self._active is None:
            return False
        destinations: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        moves: dict[str, str | None] = {}
        detached = self._active.get("detached_controls", {})
        retained: dict[str, dict[str, Any]] = {}
        returned: set[str] = set()
        associations_changed = False
        for key in ("controls", "pending_controls", "detached_controls"):
            controls = self._active.get(key, {})
            if not isinstance(controls, Mapping):
                continue
            for old_id, control in controls.items():
                if not isinstance(old_id, str) or not isinstance(control, dict):
                    continue
                if identity := control.get("satellite_registry_identity"):
                    satellite = er.async_get(self.hass).async_get_entity_id(*identity)
                    if (
                        isinstance(satellite, str)
                        and satellite != control["satellite_entity_id"]
                    ):
                        control["satellite_entity_id"] = satellite
                        associations_changed = True
                identity = control.get("registry_identity")
                new_id = (
                    er.async_get(self.hass).async_get_entity_id(*identity)
                    if isinstance(identity, list) and len(identity) == 3
                    else old_id
                )
                if key != "detached_controls":
                    moves[old_id] = new_id if isinstance(new_id, str) else None
                if not isinstance(new_id, str):
                    if key != "pending_controls" and identity:
                        retained[_detached_control_key(identity)] = control
                    continue
                if key == "detached_controls":
                    # A live record already anchored here takes precedence over
                    # a duplicate detached record for the same physical control.
                    destinations.setdefault(new_id, []).append(
                        ("controls", "", control)
                    )
                    returned.add(new_id)
                else:
                    destinations.setdefault(new_id, []).append((key, old_id, control))
        rebuilt: dict[str, dict[str, Any]] = {"controls": {}, "pending_controls": {}}
        ambiguous = []
        for destination, records in destinations.items():
            # Resolve the entire mapping before moving anything: swaps and rename
            # chains must carry each identity's baseline to its current ID.
            # A legacy ID alone cannot establish ownership against a record
            # whose stable registry identity resolves to this current device.
            verified = [
                record
                for record in records
                if isinstance(record[2].get("registry_identity"), list)
                and len(record[2]["registry_identity"]) == 3
            ]
            candidates = verified or records
            # Among those candidates, pending intents cannot displace
            # an applied (or possibly applied prepared) control's restoration
            # obligation merely because their old key matches the destination.
            owned = [record for record in candidates if record[0] == "controls"]
            candidates = owned or candidates
            anchored = [record for record in candidates if record[1] == destination]
            selected = (
                anchored[:1] if anchored else candidates if len(candidates) == 1 else []
            )
            if not selected:
                ambiguous.append(destination)
            for key, _old_id, control in selected:
                rebuilt[key][destination] = control
            # A collision without a canonical destination owner is ambiguous.
            # Release its claims, retaining observation to avoid reclaiming it.
        observed = []
        identities = {}
        previous_identities = self._active.get("observed_identities", {})
        previous_detached_observations = self._active.get("detached_observations", {})
        detached_observations = {}
        for key, identity in previous_detached_observations.items():
            returned_id = er.async_get(self.hass).async_get_entity_id(*identity)
            if isinstance(returned_id, str):
                observed.append(returned_id)
                identities[returned_id] = identity
            else:
                detached_observations[key] = identity
        for old_id in self._active.get("observed_controls", []):
            identity = previous_identities.get(old_id)
            if identity is None:
                for key in ("controls", "pending_controls"):
                    identity = (
                        self._active.get(key, {})
                        .get(old_id, {})
                        .get("registry_identity")
                    )
                    if identity is not None:
                        break
            has_identity = isinstance(identity, list) and len(identity) == 3
            observed_destination = (
                er.async_get(self.hass).async_get_entity_id(*identity)
                if has_identity
                else moves.get(old_id, old_id)
            )
            if not isinstance(observed_destination, str):
                if has_identity and old_id not in moves:
                    # A released observation still belongs to this physical
                    # control, even while it has no registered entity ID.
                    detached_observations[_detached_control_key(identity)] = identity
                continue
            observed.append(observed_destination)
            if has_identity:
                # Applied ownership wins a metadata collision too. Observation
                # must never change which baseline owns the current device.
                owner = rebuilt["controls"].get(observed_destination, {})
                identities[observed_destination] = owner.get(
                    "registry_identity", identity
                )
        for entity_id in sorted(returned & rebuilt["controls"].keys()):
            observed.append(entity_id)
            identities[entity_id] = rebuilt["controls"][entity_id]["registry_identity"]
        observed = list(dict.fromkeys(observed + ambiguous))
        changed = (
            associations_changed
            or any(self._active.get(key, {}) != value for key, value in rebuilt.items())
            or retained != detached
            or self._active.get("observed_controls", []) != observed
            or previous_identities != identities
            or previous_detached_observations != detached_observations
        )
        if changed:
            self._active.update(rebuilt, observed_controls=observed)
            if detached_observations:
                self._active["detached_observations"] = detached_observations
            else:
                self._active.pop("detached_observations", None)
            if retained:
                self._active["detached_controls"] = retained
            else:
                self._active.pop("detached_controls", None)
            if identities or "observed_identities" in self._active:
                self._active["observed_identities"] = identities
        return changed

    def _ambiguous_control_satellite(
        self,
        entity_id: str,
        control: dict[str, Any],
        capabilities: list[SatelliteCapabilities],
    ) -> str | None:
        """Find a supporting satellite for an already-owned ambiguous control.

        These records already survive restart and expire at period end. Do not
        resurrect departing or released controls, or carry an old association
        into a subsequent occurrence (restore_before_apply).
        """
        if control.get("restoration_pending") or control.get("restore_before_apply"):
            return None
        identity = control.get("registry_identity")
        satellite_identity = control.get("satellite_registry_identity")
        satellite_id = cast(str, control["satellite_entity_id"])
        if (
            not identity
            or identity != self._entity_registry_identity(entity_id)
            or (
                satellite_identity is not None
                and satellite_identity != self._entity_registry_identity(satellite_id)
            )
        ):
            return None
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        if entry is None or entry.disabled_by is not None:
            return None
        previous = registry.async_get(satellite_id) if satellite_identity else None
        aliases = []
        for item in capabilities:
            if not item.device_id or item.device_id != entry.device_id:
                continue
            if control["kind"] == "volume":
                ambiguous = (
                    item.media_player_entity_id != entity_id
                    and item.media_player_source != "manual"
                )
                candidates = item.media_player_candidates
            else:
                ambiguous = (
                    self._config.wake_sound != "unchanged"
                    and item.wake_sound_entity_id != entity_id
                    and item.wake_sound_source != "manual"
                )
                candidates = item.wake_sound_candidates
            if not ambiguous:
                continue
            if item.satellite_entity_id == satellite_id:
                return satellite_id
            if (
                getattr(previous, "device_id", None) == item.device_id
                and entity_id in candidates
            ):
                # A registered alias on the same device can carry a verified
                # effect when the original satellite has no live state.
                aliases.append(item.satellite_entity_id)
        return min(aliases, default=None)

    def _desired_controls(
        self, capabilities: list[SatelliteCapabilities]
    ) -> dict[str, _DesiredControl]:
        """Select each physical control once, retaining all current associations."""
        desired: dict[str, _DesiredControl] = {}
        for item in capabilities:
            if item.media_player_entity_id:
                target = desired.setdefault(
                    item.media_player_entity_id,
                    _DesiredControl("volume", self._config.max_volume, set()),
                )
                target.satellites.add(item.satellite_entity_id)
            if item.wake_sound_entity_id and self._config.wake_sound != "unchanged":
                target = desired.setdefault(
                    item.wake_sound_entity_id,
                    _DesiredControl("switch", self._config.wake_sound == "on", set()),
                )
                target.satellites.add(item.satellite_entity_id)
        return desired

    def _temporarily_absent_controls(
        self,
        live: list[SatelliteCapabilities],
        desired: Mapping[str, _DesiredControl],
    ) -> set[str]:
        """Keep verified existing associations through gaps in satellite state."""
        candidates = {
            entity_id: control
            for entity_id, control in (self._active or {}).get("controls", {}).items()
            if entity_id not in desired
            and control.get("satellite_registry_identity")
            and not (
                control.get("restoration_pending")
                and control.get("restoration_context_id")
            )
            and self._entity_registry_identity(control["satellite_entity_id"])
            == control["satellite_registry_identity"]
            and self._ambiguous_control_satellite(entity_id, control, live) is None
        }
        if not candidates:
            return set()
        registered_capabilities = self._filter_selected_capabilities(
            discover_satellite_capabilities(
                self.hass,
                self._config,
                retained_satellites={
                    control["satellite_entity_id"] for control in candidates.values()
                },
            )
        )
        retained = self._desired_controls(registered_capabilities)
        return {
            entity_id
            for entity_id, control in candidates.items()
            if (
                (target := retained.get(entity_id)) is not None
                and target.kind == control["kind"]
                and control["satellite_entity_id"] in target.satellites
            )
            or self._ambiguous_control_satellite(
                entity_id, control, registered_capabilities
            )
            == control["satellite_entity_id"]
        }

    def _update_control_satellite(
        self, control: dict[str, Any], satellite_id: str
    ) -> bool:
        """Refresh supporting discovery metadata without replacing ownership."""
        if satellite_id == control.get("satellite_entity_id"):
            return False
        control["satellite_entity_id"] = satellite_id
        control.pop("satellite_registry_identity", None)
        if identity := self._entity_registry_identity(satellite_id):
            control["satellite_registry_identity"] = identity
        return True

    def _satellite_selection_replaced(
        self, control: Mapping[str, Any], satellite_id: str
    ) -> bool:
        """Fence a saved initial application against a reused satellite ID."""
        identity = control.get("satellite_registry_identity")
        return (
            satellite_id == control.get("satellite_entity_id")
            and identity is not None
            and identity != self._entity_registry_identity(satellite_id)
        )

    async def _async_reconcile_controls_locked(
        self,
        capabilities: list[SatelliteCapabilities],
        desired: Mapping[str, _DesiredControl],
        *,
        temporarily_absent: Collection[str] = (),
    ) -> None:
        """Retarget retained ownership directly and restore only departing controls."""
        if self._active is None:
            return
        controls = self._active.get("controls", {})
        for entity_id, control in list(controls.items()):
            self._require_current_callback_schedule()
            if (
                self._control_dispatch_key(entity_id, control)
                in self._pending_service_calls
            ):
                continue
            if self._restoration_attained(entity_id, control):
                self._settle_control_restoration(entity_id, control, restored=True)
                await self._async_save_control_state_locked()
                continue
            observe_only = entity_id in temporarily_absent
            if self._observe_prior_retarget(
                entity_id, control
            ) or self._observe_owned_control(
                entity_id,
                control,
                allow_application_context="pending_quiet_value" not in control,
            ):
                await self._async_save_control_state_locked()
            if (
                not observe_only
                and control.get("restore_before_apply")
                and control.get("application_state") != "awaiting_feedback"
            ):
                # A changed return value belongs to neither our old effect nor
                # a current-period observation. Let the pending restore settle
                # it before adopting a new baseline. An attained old effect can
                # carry forward directly, without briefly restoring loud audio.
                current = (
                    _current_volume(self.hass, entity_id)
                    if control["kind"] == "volume"
                    else _current_switch(self.hass, entity_id)
                )
                if not self._control_values_equal(
                    control["kind"], current, self._attained_quiet_value(control)
                ):
                    continue
            target = desired.get(entity_id)
            if (
                target is None
                and not observe_only
                and (
                    satellite := self._ambiguous_control_satellite(
                        entity_id, control, capabilities
                    )
                )
                is not None
            ):
                # Reuse reconciliation to observe independent changes and lost
                # acknowledgements. Discovery and the fresh-application path
                # still return no selection, so no new ownership is acquired.
                target = _DesiredControl(
                    control["kind"],
                    self._config.max_volume
                    if control["kind"] == "volume"
                    else self._config.wake_sound == "on",
                    {satellite},
                )
            if not observe_only and (target is None or target.kind != control["kind"]):
                control["restoration_pending"] = True
                continue
            kind = control["kind"]
            original = control["original_value"]
            value = target.value if target is not None else control["quiet_value"]
            if kind == "volume":
                value = min(value, original)
            if control.get("restoration_awaiting_feedback"):
                state = self.hass.states.get(entity_id)
                context = getattr(state, "context", None)
                if getattr(context, "user_id", None):
                    if observe_only:
                        control.pop("restore_before_apply", None)
                        self._settle_control_restoration(
                            entity_id, control, restored=False
                        )
                        await self._async_save_control_state_locked()
                    else:
                        control["restoration_pending"] = True
                    continue
                if control.get("restoration_pending"):
                    still_required = (
                        original > value + _VOLUME_TOLERANCE
                        if kind == "volume"
                        else original is not value
                    )
                    if (
                        not control.get("restore_before_apply")
                        or not still_required
                        or await self._async_control_feedback_pending(
                            control, "restoration"
                        )
                    ):
                        continue
                    # The new quiet period still owns this effect. Keep the old
                    # receipt so a delayed restoration can be recognized.
                    control.pop("restoration_pending")
                    control.pop("restore_before_apply")
                    await self._async_save_control_state_locked()
            # Observe ownership before any persistence yields to another actor.
            state = self.hass.states.get(entity_id)
            observed_context = getattr(getattr(state, "context", None), "id", None)
            changed = target is not None and self._update_control_satellite(
                control, target.satellite_for(control)
            )
            if (
                not observe_only
                and control.get("restoration_pending")
                and not control.get("restore_before_apply")
                and not control.get("restoration_context_id")
            ):
                current = (
                    _current_volume(self.hass, entity_id)
                    if kind == "volume"
                    else _current_switch(self.hass, entity_id)
                )
                if current is not None:
                    # The selected effect can continue. Keep an unresolved
                    # offline or already-dispatched restoration receipt intact.
                    control.pop("restoration_pending")
                    changed = True
            if changed:
                await self._async_save_control_state_locked()
            if control.get("application_state") == "awaiting_feedback":
                if self._observe_initial_application(entity_id, control):
                    await self._async_save_control_state_locked()
                else:
                    if not self._initial_application_pending(entity_id, control):
                        self._settle_control_restoration(
                            entity_id, control, restored=False
                        )
                        await self._async_save_control_state_locked()
                    elif (
                        not observe_only
                        and target is not None
                        and control.get("restore_before_apply")
                        and control.get("initial_dispatch_period")
                        != self._active["period_started_at"]
                        and self._initial_control_observation(entity_id, control)[0]
                        is not None
                        and self._baseline_context_matches(
                            entity_id, control, legacy=True
                        )
                    ):
                        requested = target.value
                        baseline = control["original_value"]
                        if (
                            kind == "volume"
                            and baseline > requested + _VOLUME_TOLERANCE
                        ) or (kind == "switch" and baseline is not requested):
                            # Retry today's policy without losing a prior receipt.
                            if requested != control["quiet_value"]:
                                if not self._remember_prior_retarget(
                                    control, control.get("application_context_id")
                                ):
                                    continue
                                control["application_context_id"] = Context().id
                                control["quiet_value"] = requested
                            await self._async_dispatch_initial_control_locked(
                                entity_id, controls, control
                            )
                    continue
            if control.get("application_state") == "prepared":
                state = self.hass.states.get(entity_id)
                context_id = control.get("application_context_id")
                attained = (
                    _current_volume(self.hass, entity_id)
                    if kind == "volume"
                    else _current_switch(self.hass, entity_id)
                )
                at_quiet_value = (
                    attained is not None
                    and math.isclose(
                        attained,
                        self._attained_quiet_value(control),
                        abs_tol=_VOLUME_TOLERANCE,
                    )
                    if kind == "volume"
                    else attained is control["quiet_value"]
                )
                if not (
                    at_quiet_value
                    and context_id
                    and state
                    and state.context.id == context_id
                ):
                    if (
                        observe_only
                        and attained is not None
                        and (
                            not self._control_values_equal(kind, attained, original)
                            or not self._baseline_context_matches(
                                entity_id, control, legacy=True
                            )
                        )
                    ):
                        self._settle_control_restoration(
                            entity_id, control, restored=False
                        )
                        await self._async_save_control_state_locked()
                    # The public apply path revalidates an unapplied baseline and intent.
                    continue
                control["application_state"] = "applied"
                await self._async_save_control_state_locked()
            if self._pending_quiet_attained(entity_id, control):
                self._commit_pending_quiet(entity_id, control)
                await self._async_save_control_state_locked()
            # Reconcile ownership even if the configured target is unchanged.
            current = (
                _current_volume(self.hass, entity_id)
                if kind == "volume"
                else _current_switch(self.hass, entity_id)
            )
            if current is None:
                continue
            same = self._control_values_equal(
                kind, current, self._attained_quiet_value(control)
            )
            if not same:
                if self._restoration_attained(entity_id, control):
                    # The carried receipt can report while persistence yields.
                    self._settle_control_restoration(entity_id, control, restored=True)
                elif observe_only:
                    # An older period's effect can release without making the
                    # returned value an observation for the new occurrence.
                    self._settle_control_restoration(entity_id, control, restored=False)
                else:
                    # An independent adjustment ends ownership.
                    controls.pop(entity_id)
                await self._async_save_control_state_locked()
                continue
            if observe_only:
                if control.get("restore_before_apply") and not control.get(
                    "restoration_context_id"
                ):
                    # The existing effect is still attained in this occurrence.
                    # A later independent adjustment must retain the observation.
                    control.pop("restore_before_apply")
                    control.pop("restoration_pending", None)
                    await self._async_save_control_state_locked()
                continue
            if kind == "volume" and not _supports_volume_set(self.hass, entity_id):
                continue
            if control.get("retarget_awaiting_feedback"):
                if (
                    value == control["quiet_value"]
                    and not control.get("retarget_reapply")
                ) or await self._async_control_feedback_pending(control, "retarget"):
                    continue
                if not self._remember_prior_retarget(
                    control, control.get("application_context_id")
                ):
                    continue
                control.pop("retarget_awaiting_feedback")
                control.pop("retarget_feedback_until", None)
            if (
                value == control["quiet_value"]
                and "pending_quiet_value" not in control
                and not control.get("retarget_reapply")
            ):
                restoration_pending = control.pop("restoration_pending", False)
                if control.pop("restore_before_apply", False) or restoration_pending:
                    await self._async_save_control_state_locked()
                continue
            if control.get("pending_quiet_value") != value or not control.get(
                "pending_application_context_id"
            ):
                # Keep the receipt for a retry of the same target. Persist any
                # superseded uncertain receipt before dispatching a new command.
                if control.get(
                    "pending_retarget_state"
                ) != "prepared" and not self._remember_prior_retarget(
                    control, control.get("pending_application_context_id")
                ):
                    continue
                receipt: _PendingRetargetReceipt = {
                    "pending_quiet_value": value,
                    "pending_application_context_id": Context().id,
                    "pending_retarget_state": "prepared",
                }
                control.update(receipt)
            control.pop("restoration_pending", None)
            control.pop("restore_before_apply", None)
            await self._async_save_control_state_locked()
            if not await self._async_revalidate_retarget_locked(
                entity_id, control, observed_context
            ):
                continue
            retarget_state: _RetargetState | None = control.get(
                "pending_retarget_state"
            )
            first_dispatch = retarget_state == "prepared"
            if first_dispatch:
                retarget_state = "dispatching"
                control["pending_retarget_state"] = retarget_state
                await self._async_save_control_state_locked()
                if not await self._async_revalidate_retarget_locked(
                    entity_id, control, observed_context
                ):
                    if controls.get(entity_id) is control:
                        retarget_state = "prepared"
                        control["pending_retarget_state"] = retarget_state
                        await self._async_save_control_state_locked()
                    continue
            try:
                if kind == "volume":
                    await self._async_set_volume(entity_id, value)
                else:
                    await self._async_set_switch(entity_id, bool(value))
            except (_ObsoleteQuietHoursCallback, _ControlDispatchRejected) as err:
                if first_dispatch:
                    # This intent has no outstanding command. Any superseded
                    # uncertain receipt was already saved separately.
                    control.pop("pending_retarget_state")
                    control.pop("pending_application_context_id")
                    control.pop("pending_quiet_value")
                    await self._async_save_control_state_locked()
                if isinstance(err, _ObsoleteQuietHoursCallback):
                    raise
                self._log_control_failure(
                    "retarget", entity_id, kind, err, ownership="retained"
                )
                continue
            except Exception as err:
                self._log_control_failure(
                    "retarget", entity_id, kind, err, ownership="retained"
                )
                continue
            self._commit_pending_quiet(entity_id, control, acknowledged=True)
            await self._async_save_control_state_locked()

    async def _async_revalidate_retarget_locked(
        self, entity_id: str, control: dict[str, Any], observed_context: str | None
    ) -> bool:
        kind = control["kind"]
        current = (
            _current_volume(self.hass, entity_id)
            if kind == "volume"
            else _current_switch(self.hass, entity_id)
        )
        if current is None:
            return False
        if (
            self._control_values_equal(
                kind, current, self._attained_quiet_value(control)
            )
            and self._control_context_id(entity_id) == observed_context
        ):
            return True
        if self._restoration_attained(entity_id, control):
            self._settle_control_restoration(entity_id, control, restored=True)
        else:
            assert self._active is not None
            self._active["controls"].pop(entity_id)
        await self._async_save_control_state_locked()
        return False

    @staticmethod
    def _attained_quiet_value(control: dict[str, Any]) -> Any:
        return control.get("attained_value", control["quiet_value"])

    async def _async_control_feedback_pending(
        self, control: dict[str, Any], operation: str
    ) -> bool:
        field = f"{operation}_feedback_until"
        now = dt_util.utcnow()
        if (deadline := _safe_iso(control.get(field))) is None:
            # Give legacy in-flight commands a grace window on first use.
            control[field] = (now + _CONTROL_FEEDBACK_GRACE).isoformat()
            await self._async_save_control_state_locked()
            return True
        return now < deadline

    @staticmethod
    def _remember_prior_retarget(
        control: dict[str, Any], context_id: str | None
    ) -> bool:
        if not context_id:
            return True
        now = dt_util.utcnow()
        prior: Mapping[str, str] = control.get("prior_retarget_receipts", {})
        receipts = {
            receipt: deadline
            for receipt, deadline in prior.items()
            if (expiry := _safe_iso(deadline)) is not None and expiry > now
        }
        if context_id not in receipts and len(receipts) >= _MAX_PRIOR_RETARGET_RECEIPTS:
            return False
        receipts[context_id] = (now + _RETARGET_RECEIPT_LIFETIME).isoformat()
        control["prior_retarget_receipts"] = receipts
        return True

    def _observe_prior_retarget(self, entity_id: str, control: dict[str, Any]) -> bool:
        context = self._control_context_id(entity_id)
        prior: Mapping[str, str] = control.get("prior_retarget_receipts", {})
        if context not in prior:
            return False
        kind = control["kind"]
        current = (
            _current_volume(self.hass, entity_id)
            if kind == "volume"
            else _current_switch(self.hass, entity_id)
        )
        if current is None or self._control_values_equal(
            kind, current, self._attained_quiet_value(control)
        ):
            return False
        control["attained_value"] = current
        control["retarget_reapply"] = True
        if kind == "volume":
            control["attained_context_id"] = context
        return True

    def _observe_owned_control(
        self,
        entity_id: str,
        control: dict[str, Any],
        *,
        allow_application_context: bool = True,
    ) -> bool:
        """Accept attributed volume rounding or an acknowledged retarget."""
        kind = control["kind"]
        waiting = control.get("retarget_awaiting_feedback")
        if kind == "switch" and not waiting:
            return False
        context_id = control.get("application_context_id")
        attributed = (
            allow_application_context
            and context_id
            and self._control_context_id(entity_id) == context_id
        )
        if not attributed and not waiting:
            return False
        if not attributed:
            state = self.hass.states.get(entity_id)
            if getattr(getattr(state, "context", None), "user_id", None):
                return False
        current = (
            _current_volume(self.hass, entity_id)
            if kind == "volume"
            else _current_switch(self.hass, entity_id)
        )
        if current is None or not (
            (attributed and kind == "volume")
            or (
                waiting
                and self._control_values_equal(kind, current, control["quiet_value"])
            )
        ):
            return False
        previous_context = control.get("attained_context_id")
        changed = bool(control.pop("retarget_awaiting_feedback", False))
        control.pop("retarget_feedback_until", None)
        changed |= current != control.get("attained_value")
        control["attained_value"] = current
        if attributed and kind == "volume":
            control["attained_context_id"] = context_id
        else:
            control.pop("attained_context_id", None)
        return changed or previous_context != control.get("attained_context_id")

    def _commit_pending_quiet(
        self, entity_id: str, control: dict[str, Any], *, acknowledged: bool = False
    ) -> None:
        if acknowledged:
            # The new target can arrive without context after the service returns.
            # Until it arrives, an unchanged previous physical step stays owned.
            control.setdefault("attained_value", control["quiet_value"])
            control["retarget_awaiting_feedback"] = True
            control["retarget_feedback_until"] = (
                dt_util.utcnow() + _CONTROL_FEEDBACK_GRACE
            ).isoformat()
        else:
            control.pop("retarget_awaiting_feedback", None)
            if control["kind"] == "switch":
                control.pop("attained_value", None)
            else:
                control["attained_value"] = _current_volume(self.hass, entity_id)
        control["quiet_value"] = control.pop("pending_quiet_value")
        control.pop("pending_retarget_state", None)
        control.pop("retarget_reapply", None)
        if context_id := control.pop("pending_application_context_id", None):
            control["application_context_id"] = context_id
        self._observe_owned_control(entity_id, control)

    def _pending_quiet_attained(self, entity_id: str, control: dict[str, Any]) -> bool:
        if (
            "pending_quiet_value" not in control
            or control.get("pending_retarget_state") == "prepared"
        ):
            return False
        current = (
            _current_volume(self.hass, entity_id)
            if control["kind"] == "volume"
            else _current_switch(self.hass, entity_id)
        )
        desired = control["pending_quiet_value"]
        same = current is not None and (
            math.isclose(current, desired, abs_tol=_VOLUME_TOLERANCE)
            if control["kind"] == "volume"
            else current is desired
        )
        context_id = control.get(
            "pending_application_context_id", control.get("application_context_id")
        )
        state = self.hass.states.get(entity_id)
        context = getattr(state, "context", None)
        attributed = context_id and getattr(context, "id", None) == context_id
        if (
            control["kind"] == "volume"
            and current is not None
            and control.get("pending_application_context_id")
            and attributed
            and not self._control_values_equal(
                "volume", current, self._attained_quiet_value(control)
            )
        ):
            return True
        return same and (
            attributed or not context_id or not getattr(context, "user_id", None)
        )

    def _unchanged_observation(self, entity_id: str) -> tuple[str, float | bool] | None:
        """Only an untouched, identified device can follow a changed target.

        A released control and legacy observations without a known starting
        value stay protected. Key by the same physical identity as a detached
        observation so renames do not transfer the exception to another device.
        """
        active = self._active or {}
        identity = active.get("observed_identities", {}).get(entity_id)
        if not identity:
            return None
        key = _detached_control_key(identity)
        value = active.get("unchanged_values", {}).get(key)
        return (key, value) if value is not None else None

    def _control_application_suppressed(
        self, entity_id: str, controls: Mapping[str, Any]
    ) -> bool:
        """Share application admission for volume and wake-sound controls.

        Existing ownership is reconciled elsewhere. An observed, unowned choice
        stays released for this occurrence; prepared or pending work may resume.
        Period rollover owns observation expiry, not this admission decision.
        """
        observed = (self._active or {}).get("observed_controls", [])
        pending = (self._active or {}).get("pending_controls", {})
        return (
            entity_id in controls
            and controls[entity_id].get("application_state") != "prepared"
        ) or (
            entity_id in observed
            and entity_id not in pending
            and entity_id not in controls
            and self._unchanged_observation(entity_id) is None
        )

    async def _async_apply_volume_locked(
        self,
        satellite_entity_id: str,
        entity_id: str,
        controls: dict[str, Any],
        *,
        desired: float | None = None,
    ) -> None:
        if self._control_application_suppressed(
            entity_id, controls
        ) or not _supports_volume_set(self.hass, entity_id):
            return
        original = _current_volume(self.hass, entity_id)
        if original is None:
            return
        if desired is None:
            desired = self._config.max_volume
        control = await self._async_prepare_control_locked(
            satellite_entity_id,
            entity_id,
            controls,
            "volume",
            original,
            desired,
            original > desired + _VOLUME_TOLERANCE,
        )
        if control is None:
            return
        await self._async_dispatch_initial_control_locked(entity_id, controls, control)

    async def _async_apply_switch_locked(
        self,
        satellite_entity_id: str,
        entity_id: str,
        desired: bool,
        controls: dict[str, Any],
    ) -> None:
        if self._control_application_suppressed(entity_id, controls):
            return
        original = _current_switch(self.hass, entity_id)
        if original is None:
            return
        control = await self._async_prepare_control_locked(
            satellite_entity_id,
            entity_id,
            controls,
            "switch",
            original,
            desired,
            original != desired,
        )
        if control is None:
            return
        await self._async_dispatch_initial_control_locked(entity_id, controls, control)

    async def _async_dispatch_initial_control_locked(
        self, entity_id: str, controls: dict[str, Any], control: dict[str, Any]
    ) -> None:
        """Persist the uncertain interval before issuing an initial command."""
        self._require_current_callback_schedule()
        retrying = control.get("application_state") == "awaiting_feedback"
        control["application_state"] = "awaiting_feedback"
        if period := (self._active or {}).get("period_started_at"):
            control["initial_dispatch_period"] = period
        await self._async_save_control_state_locked()
        if retrying and self._observe_initial_application(entity_id, control):
            control.pop("restore_before_apply", None)
            control.pop("restoration_pending", None)
            await self._async_save_control_state_locked()
            return
        if not await self._async_revalidate_control_locked(
            entity_id, controls, control
        ):
            return
        try:
            if control["kind"] == "volume":
                await self._async_set_volume(entity_id, control["quiet_value"])
            else:
                await self._async_set_switch(entity_id, control["quiet_value"])
        except (_ObsoleteQuietHoursCallback, _ControlDispatchRejected) as err:
            # Both stop dispatch before HA can observe an effect. A pre-existing
            # uncertain receipt still belongs to its earlier service attempt.
            if not retrying:
                control["application_state"] = "prepared"
                control.pop("initial_dispatch_period", None)
                await self._async_save_control_state_locked()
            if isinstance(err, _ObsoleteQuietHoursCallback):
                raise
            self._log_control_failure(
                "apply", entity_id, control["kind"], err, ownership="prepared"
            )
            return
        except Exception as err:
            self._log_control_failure(
                "apply", entity_id, control["kind"], err, ownership="retained"
            )
        if controls.get(entity_id) is control and self._observe_initial_application(
            entity_id, control
        ):
            if retrying:
                control.pop("restore_before_apply", None)
                control.pop("restoration_pending", None)
            await self._async_save_control_state_locked()

    def _initial_control_observation(
        self, entity_id: str, control: dict[str, Any]
    ) -> tuple[float | bool | None, bool, bool]:
        states = getattr(self.hass, "states", None)
        state = states.get(entity_id) if states is not None else None
        context = getattr(state, "context", None)
        state_context = getattr(context, "id", None)
        attributed = state_context is not None and (
            state_context == control.get("application_context_id")
            or state_context in control.get("prior_retarget_receipts", {})
        )
        manual = (
            not attributed
            and bool(getattr(context, "user_id", None))
            and state_context != control.get("baseline_context_id")
        )
        current = (
            _current_volume(self.hass, entity_id)
            if control["kind"] == "volume"
            else _current_switch(self.hass, entity_id)
        )
        return current, attributed, manual

    def _observe_initial_application(
        self, entity_id: str, control: dict[str, Any]
    ) -> bool:
        current, attributed, manual = self._initial_control_observation(
            entity_id, control
        )
        kind = control["kind"]
        if (
            current is None
            or manual
            or (
                not (attributed and kind == "volume")
                and self._control_values_equal(kind, current, control["original_value"])
            )
        ):
            return False
        if not (attributed and kind == "volume") and not self._control_values_equal(
            kind, current, control["quiet_value"]
        ):
            return False
        control["application_state"] = "applied"
        control.pop("initial_dispatch_period", None)
        if kind == "volume":
            control["attained_value"] = current
            if attributed:
                context_id = self._control_context_id(entity_id)
                control["attained_context_id"] = context_id
                if context_id != control["application_context_id"]:
                    control["retarget_reapply"] = True
        return True

    def _initial_application_pending(
        self, entity_id: str, control: dict[str, Any]
    ) -> bool:
        current, _attributed, manual = self._initial_control_observation(
            entity_id, control
        )
        return not manual and (
            current is None
            or self._control_values_equal(
                control["kind"], current, control["original_value"]
            )
        )

    def _entity_registry_identity(self, entity_id: str) -> list[str] | None:
        try:
            entry = er.async_get(self.hass).async_get(entity_id)
        except TypeError:
            return None
        except AttributeError as err:
            if err.name not in {"entities", "_entities_data"}:
                raise
            return None
        parts = [
            getattr(entry, field, None) for field in ("domain", "platform", "unique_id")
        ]
        return (
            cast(list[str], parts)
            if all(isinstance(part, str) and part for part in parts)
            else None
        )

    async def _async_prepare_control_locked(
        self,
        satellite_entity_id: str,
        entity_id: str,
        controls: dict[str, Any],
        kind: str,
        original: float | bool,
        desired: float | bool,
        needs_action: bool,
    ) -> dict[str, Any] | None:
        """Persist observation and ownership without losing a retryable baseline."""
        assert self._active is not None
        observed = self._active.setdefault("observed_controls", [])
        pending = self._active.setdefault("pending_controls", {})
        existing = controls.get(entity_id)
        if existing is not None:
            if existing.get("application_state") != "prepared":
                return None
            same_control = existing["kind"] == kind
            self._observe_owned_control(entity_id, existing)
            at_quiet_value = self._control_values_equal(
                kind, original, self._attained_quiet_value(existing)
            )
            state = self.hass.states.get(entity_id)
            context_id = existing.get("application_context_id")
            own_effect = bool(context_id and state and state.context.id == context_id)
            if same_control and at_quiet_value and own_effect:
                # The action may have completed before acknowledgement was lost.
                # Reconcile attainment without replaying the device operation.
                existing["application_state"] = "applied"
                self._update_control_satellite(existing, satellite_entity_id)
                await self._async_save_control_state_locked()
                return None
            if (
                at_quiet_value
                or not same_control
                or self._satellite_selection_replaced(existing, satellite_entity_id)
                or not self._control_values_equal(
                    kind, original, existing["original_value"]
                )
                or not self._baseline_context_matches(entity_id, existing)
            ):
                controls.pop(entity_id)
                await self._async_save_control_state_locked()
                return None
            if not needs_action:
                controls.pop(entity_id)
                await self._async_save_control_state_locked()
                return None
            association_changed = self._update_control_satellite(
                existing, satellite_entity_id
            )
            if existing["quiet_value"] != desired or association_changed:
                existing["quiet_value"] = desired
                await self._async_save_control_state_locked()
            return cast(dict[str, Any], existing)
        if entity_id in observed and entity_id not in pending:
            observation = self._unchanged_observation(entity_id)
            if observation is None:
                return None
            key, baseline = observation
            identity = self._entity_registry_identity(entity_id)
            if identity is None or _detached_control_key(identity) != key:
                return None
            if not self._control_values_equal(kind, original, baseline):
                # This initially quiet device also changed independently.
                # Remember that even if it later returns to its first value.
                self._active["unchanged_values"].pop(key)
                await self._async_save_control_state_locked()
                return None
            if not needs_action:
                return None
            self._active["unchanged_values"].pop(key)
        intent = pending.get(entity_id)
        if intent is not None:
            same_baseline = (
                abs(original - intent["original_value"]) <= _VOLUME_TOLERANCE
                if kind == "volume"
                else original == intent["original_value"]
            )
            if (
                intent["kind"] != kind
                or self._satellite_selection_replaced(intent, satellite_entity_id)
                or not same_baseline
                or not self._baseline_context_matches(entity_id, intent, legacy=True)
            ):
                # A changed baseline ends the attempt. Keep the observation so
                # current policy will not overwrite that independent choice.
                pending.pop(entity_id)
                await self._async_save_control_state_locked()
                return None
            self._update_control_satellite(intent, satellite_entity_id)
        else:
            identity = self._entity_registry_identity(entity_id)
            if needs_action and identity is None:
                # A new effect needs the same durable identity that startup
                # requires before restoring it. Do not observe a skipped effect:
                # registering this retained selection must leave it retryable.
                logging.getLogger(__name__).warning(
                    "Quiet Hours skipped %s control %s: no durable entity registry "
                    "identity; the device is unchanged and its selection is retained "
                    "for retry when registered",
                    kind,
                    entity_id,
                )
                return None
            intent = {
                "kind": kind,
                "satellite_entity_id": satellite_entity_id,
                **(
                    {"satellite_registry_identity": satellite_identity}
                    if (
                        satellite_identity := self._entity_registry_identity(
                            satellite_entity_id
                        )
                    )
                    else {}
                ),
                "original_value": original,
                "quiet_value": desired,
                "baseline_context_id": self._control_context_id(entity_id),
                **({"registry_identity": identity} if identity else {}),
            }
            if entity_id not in observed:
                observed.append(entity_id)
        if identity := intent.get("registry_identity"):
            self._active.setdefault("observed_identities", {})[entity_id] = list(
                identity
            )
            if not needs_action:
                self._active.setdefault("unchanged_values", {})[
                    _detached_control_key(identity)
                ] = original
        if needs_action:
            pending[entity_id] = {**intent, "quiet_value": desired}
        else:
            pending.pop(entity_id, None)
        await self._async_save_control_state_locked()
        if not needs_action:
            return None
        controls[entity_id] = {
            **pending.pop(entity_id),
            "application_state": "prepared",
            "application_context_id": Context().id,
        }
        await self._async_save_control_state_locked()
        return cast(dict[str, Any], controls[entity_id])

    async def _async_revalidate_control_locked(
        self, entity_id: str, controls: dict[str, Any], control: dict[str, Any]
    ) -> bool:
        """Release prepared ownership if persistence outlived its observation."""
        current = (
            _current_volume(self.hass, entity_id)
            if control["kind"] == "volume"
            else _current_switch(self.hass, entity_id)
        )
        if self._control_values_equal(
            control["kind"], current, control["original_value"]
        ) and self._baseline_context_matches(entity_id, control, legacy=True):
            return True
        controls.pop(entity_id, None)
        # Preserve observation so subsequent reconciliation cannot reclaim a
        # newer independent value during the same quiet period.
        await self._async_save_control_state_locked()
        return False

    def _control_context_id(self, entity_id: str) -> str | None:
        states = getattr(self.hass, "states", None)
        state = states.get(entity_id) if states is not None else None
        return getattr(getattr(state, "context", None), "id", None)

    def _baseline_context_matches(
        self, entity_id: str, control: dict[str, Any], *, legacy: bool = False
    ) -> bool:
        baseline = control.get("baseline_context_id")
        if baseline is None:
            return legacy
        return bool(self._control_context_id(entity_id) == baseline)

    @staticmethod
    def _control_values_equal(kind: str, left: Any, right: Any) -> bool:
        if kind == "volume":
            return left is not None and abs(left - right) <= _VOLUME_TOLERANCE
        return left is right

    def _restoration_attained(self, entity_id: str, control: dict[str, Any]) -> bool:
        context_id = control.get("restoration_context_id")
        if not context_id and not (
            control.get("restoration_pending")
            and control.get("application_state") == "applied"
        ):
            return False
        state_context = self._control_context_id(entity_id)
        kind = control["kind"]
        if not context_id and kind == "volume" and "attained_value" not in control:
            return False
        current = (
            _current_volume(self.hass, entity_id)
            if kind == "volume"
            else _current_switch(self.hass, entity_id)
        )
        if current is None:
            return False
        at_baseline = self._control_values_equal(
            kind, current, control["original_value"]
        )
        away_from_quiet = not self._control_values_equal(
            kind, current, self._attained_quiet_value(control)
        )
        if context_id:
            # A device may round even the saved baseline. The restore receipt
            # attributes a changed step while an unchanged quiet step can retry.
            if state_context == context_id:
                return at_baseline or away_from_quiet
            state = self.hass.states.get(entity_id)
            return (
                bool(control.get("restoration_awaiting_feedback"))
                and at_baseline
                and away_from_quiet
                and not getattr(getattr(state, "context", None), "user_id", None)
            )
        # Older pending restores reused the application receipt. Recognize
        # only an exact baseline distinct from the prior attained quiet value.
        old_context = control.get(
            "pending_application_context_id", control.get("application_context_id")
        )
        return bool(
            old_context
            and state_context == old_context
            and at_baseline
            and away_from_quiet
        )

    def _settle_control_restoration(
        self, entity_id: str, control: dict[str, Any], *, restored: bool
    ) -> None:
        assert self._active is not None
        self._active["controls"].pop(entity_id)
        if restored or control.get("restore_before_apply"):
            # A restored baseline, or a value from a later occurrence, can
            # become eligible on the next application pass.
            observed = self._active.get("observed_controls", [])
            if entity_id in observed:
                observed.remove(entity_id)
            self._active.get("observed_identities", {}).pop(entity_id, None)

    def _bounded_restore_order(
        self, controls: dict[str, dict[str, Any]]
    ) -> list[tuple[str, dict[str, Any]]]:
        # Each recovery pass loads a fresh manager. Resume after the last
        # visited physical identity even when that control has left or renamed.
        cursor = self.hass.data.get(_RESTORATION_CURSOR, ())
        ordered = sorted(
            (self._control_dispatch_key(entity_id, control), entity_id, control)
            for entity_id, control in controls.items()
        )
        start = next((i for i, (key, _, _) in enumerate(ordered) if key > cursor), 0)
        return [
            (entity_id, control)
            for _, entity_id, control in ordered[start:] + ordered[:start]
        ]

    async def _async_restore_locked(
        self,
        *,
        pending_only: bool = False,
        preserve_released: bool = False,
        period_ended: bool = False,
        exclude: Collection[str] = (),
    ) -> None:
        if not await self._async_recover_configuration_locked():
            return
        # Pending retries must not change when an existing restoration is
        # deferred by a registry change during persistence.
        if not await self._async_resolve_control_identities_locked(
            settle_pending=False
        ):
            return
        if self._active is None:
            return
        self._require_current_callback_schedule()
        controls = self._active.get("controls", {})
        if not isinstance(controls, dict):
            controls = {}
        deadline = self._restoration_deadline
        ordered = (
            list(controls.items())
            if deadline is None
            else self._bounded_restore_order(controls)
        )
        for entity_id, control in ordered:
            self._require_current_callback_schedule()
            if not isinstance(entity_id, str) or not isinstance(control, dict):
                controls.pop(entity_id)
                continue
            if pending_only and not control.get("restoration_pending"):
                continue
            if entity_id in exclude:
                continue
            if deadline is not None:
                if asyncio.get_running_loop().time() >= deadline:
                    break
                self.hass.data[_RESTORATION_CURSOR] = self._control_dispatch_key(
                    entity_id, control
                )
            if (
                self._control_dispatch_key(entity_id, control)
                in self._pending_service_calls
            ):
                control["restoration_pending"] = True
                if period_ended:
                    control["restore_before_apply"] = True
                continue
            kind = control.get("kind")
            if kind not in ("volume", "switch"):
                self._settle_control_restoration(entity_id, control, restored=True)
                continue
            if control.get(
                "application_state"
            ) == "awaiting_feedback" and not self._observe_initial_application(
                entity_id, control
            ):
                current, _attributed, manual = self._initial_control_observation(
                    entity_id, control
                )
                returned_to_baseline = (
                    (
                        kind == "switch"
                        or (pending_only and control.get("restore_before_apply"))
                    )
                    and self._control_values_equal(
                        kind, current, control["original_value"]
                    )
                    and (state_context := self._control_context_id(entity_id))
                    is not None
                    and state_context != control.get("baseline_context_id")
                )
                if returned_to_baseline:
                    self._settle_control_restoration(
                        entity_id,
                        control,
                        restored=(period_ended or (kind == "volume" and pending_only))
                        and not manual,
                    )
                elif self._initial_application_pending(entity_id, control):
                    control["restoration_pending"] = True
                    if period_ended:
                        control["restore_before_apply"] = True
                else:
                    self._settle_control_restoration(entity_id, control, restored=False)
                continue
            if self._restoration_attained(entity_id, control):
                self._settle_control_restoration(entity_id, control, restored=True)
                continue
            if self._pending_quiet_attained(entity_id, control):
                self._commit_pending_quiet(entity_id, control)
            elif not self._observe_prior_retarget(entity_id, control):
                self._observe_owned_control(entity_id, control)
            original = control["original_value"]
            quiet = self._attained_quiet_value(control)
            current = (
                _current_volume(self.hass, entity_id)
                if kind == "volume"
                else _current_switch(self.hass, entity_id)
            )
            control["restoration_pending"] = True
            if period_ended:
                control["restore_before_apply"] = True
            if current is None:
                continue
            if control.get("restoration_awaiting_feedback"):
                state = self.hass.states.get(entity_id)
                context = getattr(state, "context", None)
                if getattr(context, "user_id", None) or not self._control_values_equal(
                    kind, current, quiet
                ):
                    # A manual or otherwise unattributed change releases ownership.
                    # Do not treat it as permission to apply again in this period.
                    control.pop("restore_before_apply", None)
                    self._settle_control_restoration(entity_id, control, restored=False)
                    continue
                if await self._async_control_feedback_pending(control, "restoration"):
                    continue
            if (
                kind == "switch"
                and control.get("retarget_awaiting_feedback")
                and self._control_values_equal(kind, current, quiet)
                and await self._async_control_feedback_pending(control, "retarget")
            ):
                continue
            state_context = self._control_context_id(entity_id)
            at_baseline = self._control_values_equal(kind, current, original)
            if control.get("application_state") == "prepared" and not (
                state_context and state_context == control.get("application_context_id")
            ):
                unchanged = at_baseline and self._baseline_context_matches(
                    entity_id, control
                )
                if (
                    preserve_released
                    and unchanged
                    and not control.get("restore_before_apply")
                ):
                    # Preserve the prepared receipt, including its effect context,
                    # so setup can revalidate the baseline or see a delayed effect.
                    control.pop("restoration_pending", None)
                    continue
                self._settle_control_restoration(entity_id, control, restored=unchanged)
                continue
            if not self._control_values_equal(kind, current, quiet):
                self._settle_control_restoration(entity_id, control, restored=False)
                continue
            if at_baseline:
                self._settle_control_restoration(entity_id, control, restored=True)
                continue
            context_id = control.get("restoration_context_id")
            if not context_id:
                context_id = control["restoration_context_id"] = Context().id
                await self._async_save_control_state_locked()
            # Persisting the receipt can yield to a newer independent choice.
            latest = (
                _current_volume(self.hass, entity_id)
                if kind == "volume"
                else _current_switch(self.hass, entity_id)
            )
            if (
                not self._control_values_equal(kind, latest, current)
                or self._control_context_id(entity_id) != state_context
            ):
                continue
            try:
                if kind == "volume":
                    await self._async_set_volume(
                        entity_id, original, context_id=context_id
                    )
                else:
                    await self._async_set_switch(
                        entity_id, original, context_id=context_id
                    )
            except _ObsoleteQuietHoursCallback:
                raise
            except Exception as err:
                self._log_control_failure(
                    "restore", entity_id, kind, err, ownership="retained"
                )
                if not isinstance(err, TimeoutError):
                    continue
            control["restoration_awaiting_feedback"] = True
            control["restoration_feedback_until"] = (
                dt_util.utcnow() + _CONTROL_FEEDBACK_GRACE
            ).isoformat()
            if self._restoration_attained(entity_id, control):
                self._settle_control_restoration(entity_id, control, restored=True)
            else:
                await self._async_save_control_state_locked()
        if not pending_only:
            retained_observations = set(controls)
            if preserve_released:
                retained_observations.update(self._active.get("observed_controls", []))
                retained_observations.update(self._active.get("pending_controls", {}))
            else:
                self._active["pending_controls"] = {}
            detached = self._active.get("detached_controls", {})
            for control in detached.values():
                control["restoration_pending"] = True
                if period_ended:
                    control["restore_before_apply"] = True
            if not preserve_released:
                self._active.pop("detached_observations", None)
                self._active.pop("unchanged_values", None)
            if (
                retained_observations
                or detached
                or self._active.get("detached_observations")
            ):
                self._active["observed_controls"] = sorted(retained_observations)
                if "observed_identities" in self._active:
                    self._active["observed_identities"] = {
                        entity_id: identity
                        for entity_id, identity in self._active[
                            "observed_identities"
                        ].items()
                        if entity_id in retained_observations
                    }
            else:
                self._active = None
        if (
            not hasattr(self, "_persisted_active")
            or self._active != self._persisted_active
        ):
            await self._async_save_locked()

    async def _async_retry_pending_restores_locked(
        self, *, exclude: Collection[str] = ()
    ) -> None:
        if any(
            control.get("restoration_pending")
            for control in (self._active or {}).get("controls", {}).values()
        ):
            await self._async_restore_locked(pending_only=True, exclude=exclude)

    async def _async_set_volume(
        self, entity_id: str, volume_level: float, *, context_id: str | None = None
    ) -> None:
        await self._async_call_control_service(
            "media_player",
            "volume_set",
            entity_id,
            {"volume_level": volume_level},
            context_id=context_id,
        )

    async def _async_set_switch(
        self, entity_id: str, enabled: bool, *, context_id: str | None = None
    ) -> None:
        await self._async_call_control_service(
            "switch",
            "turn_on" if enabled else "turn_off",
            entity_id,
            {},
            context_id=context_id,
        )

    async def _async_call_control_service(
        self,
        domain: str,
        service: str,
        entity_id: str,
        data: dict[str, Any],
        *,
        context_id: str | None = None,
    ) -> None:
        """Associate an observable HA effect with its persisted prepared intent."""
        self._require_current_callback_schedule()
        self._require_startup_available()
        # Discovery can yield to storage after choosing a target. Never perform
        # a restoration or application from that snapshot if a manual selection
        # moved while it was being persisted.
        for selected, binding in getattr(self, "_selection_identities", {}).items():
            current = er.async_get(self.hass).async_get_entity_id(*binding)
            if (
                isinstance(current, str)
                and current != selected
                and current
                != getattr(self, "_deferred_selection_renames", {}).get(selected)
            ):
                raise _ControlDispatchRejected(
                    "Quiet Hours selection changed; retry reconciliation"
                )
        control = (self._active or {}).get("controls", {}).get(entity_id, {})
        identity = control.get("registry_identity")
        if (
            isinstance(identity, list)
            and len(identity) == 3
            and er.async_get(self.hass).async_get_entity_id(*identity) != entity_id
        ):
            # Migration persistence awaits storage. A rename or ID reuse during
            # that await must not redirect the subsequent action to another owner.
            raise _ControlDispatchRejected(
                "Quiet Hours control identity changed; retry reconciliation"
            )
        has_service = getattr(self.hass.services, "has_service", None)
        if callable(has_service) and has_service(domain, service) is False:
            raise _ControlDispatchRejected(
                f"Quiet Hours service unavailable: {domain}.{service}"
            )
        if domain == "media_player" and not _supports_volume_set(self.hass, entity_id):
            raise _ControlDispatchRejected(
                "Speaker does not advertise absolute volume control"
            )
        context_id = context_id or control.get(
            "pending_application_context_id", control.get("application_context_id")
        )
        key = self._control_dispatch_key(entity_id, control)
        if key in self._pending_service_calls:
            raise _ControlDispatchRejected(
                f"An earlier Quiet Hours service is still running for {entity_id}"
            )
        timeout: float = _CONTROL_SERVICE_TIMEOUT
        if self._restoration_deadline is not None:
            remaining = self._restoration_deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise _ControlDispatchRejected("Quiet Hours restoration pass ended")
            timeout = min(timeout, remaining)
        dispatch = asyncio.create_task(
            self.hass.services.async_call(
                domain,
                service,
                {"entity_id": entity_id, **data},
                blocking=True,
                context=Context(id=context_id) if context_id else None,
            ),
            eager_start=True,
        )
        self._pending_service_calls[key] = dispatch
        dispatch.add_done_callback(partial(self._finish_control_call, key))
        try:
            done, _ = await asyncio.wait({dispatch}, timeout=timeout)
            if not done:
                raise TimeoutError(f"Quiet Hours service timed out: {domain}.{service}")
            dispatch.result()
            for operation in ("apply", "retarget", "restore"):
                self._control_failures.pop((operation, entity_id), None)
        finally:
            # Cancel without waiting for a service that ignores cancellation.
            # The persisted receipt still owns any late effect.
            if not dispatch.done():
                dispatch.cancel()
            else:
                self._finish_control_call(key, dispatch)

    def _control_dispatch_key(
        self, entity_id: str, control: Mapping[str, Any]
    ) -> tuple[str, ...]:
        identity = control.get("registry_identity") or self._entity_registry_identity(
            entity_id
        )
        return tuple(identity) if identity else (entity_id,)

    def _finish_control_call(
        self, key: tuple[str, ...], dispatch: asyncio.Task[Any]
    ) -> None:
        if self._pending_service_calls.get(key) is dispatch:
            del self._pending_service_calls[key]
        with suppress(asyncio.CancelledError):
            dispatch.exception()

    async def _async_save_control_state_locked(self) -> None:
        await self._async_save_locked()

    async def _async_save_locked(self) -> None:
        self._require_startup_available()
        saved_active = deepcopy(self._active)

        def committed() -> None:
            self._persisted_active = saved_active
            self._mark_generation_available()

        await _async_settle_transactional_save(
            self._store.async_save(
                {
                    "config": self._config.as_dict(),
                    "active": saved_active,
                    **(
                        {"selection_identities": self._selection_identities}
                        if getattr(self, "_selection_identities", {})
                        else {}
                    ),
                }
            ),
            self._invalidate_generation,
            committed,
            self._async_reload_generation_locked,
            self._invalidate_generation,
            record_execution=False,
        )

    def _normalize_active(self, value: Any) -> dict[str, Any] | None:
        normalized = self._normalize_active_values(value)
        if normalized is None:
            return None
        raw_controls = value.get("controls", {})
        if normalized["controls"].keys() != raw_controls.keys():
            raise ValueError("Quiet Hours saved controls are invalid")
        for entity_id, control in normalized["controls"].items():
            self._normalize_owned_control_context(
                control, raw_controls.get(entity_id, {})
            )
        raw_detached = value.get("detached_controls", {})
        if not isinstance(raw_detached, Mapping):
            raise ValueError("Quiet Hours detached controls are invalid")
        if raw_detached:
            detached_state = self._normalize_active_values(
                {**value, "controls": raw_detached}
            )
            assert detached_state is not None
            detached = detached_state["controls"]
            if detached.keys() != raw_detached.keys():
                raise ValueError("Quiet Hours detached controls are invalid")
            for identity_key, control in detached.items():
                identity = control.get("registry_identity")
                domain = "media_player" if control["kind"] == "volume" else "switch"
                if (
                    not identity
                    or identity[0] != domain
                    or not all(identity)
                    or _detached_control_key(identity) != identity_key
                ):
                    raise ValueError("Quiet Hours detached control identity is invalid")
                self._normalize_owned_control_context(
                    control, raw_detached[identity_key]
                )
            normalized["detached_controls"] = detached
        raw_detached_observations = value.get("detached_observations", {})
        if not isinstance(raw_detached_observations, Mapping):
            raise ValueError("Quiet Hours detached observations are invalid")
        if raw_detached_observations:
            detached_observations = {}
            for key, identity in raw_detached_observations.items():
                if (
                    not isinstance(identity, list)
                    or len(identity) != 3
                    or not all(isinstance(part, str) and part for part in identity)
                    or identity[0] not in {"media_player", "switch"}
                    or key != _detached_control_key(identity)
                ):
                    raise ValueError(
                        "Quiet Hours detached observation identity is invalid"
                    )
                detached_observations[key] = list(identity)
            normalized["detached_observations"] = detached_observations
        raw_observed = (
            value.get("observed_controls") if isinstance(value, Mapping) else None
        )
        observed = {item for item in raw_observed or [] if isinstance(item, str)}
        observed.update(normalized.get("controls", {}))
        raw_pending = value.get("pending_controls")
        if raw_pending is None:
            raw_pending = {}
        pending_state = self._normalize_active_values(
            {**value, "controls": raw_pending}
        )
        if (
            pending_state is None
            or pending_state["controls"].keys() != raw_pending.keys()
        ):
            raise ValueError("Quiet Hours pending controls are invalid")
        pending = {
            entity_id: control
            for entity_id, control in pending_state["controls"].items()
            if entity_id not in normalized["controls"]
        }
        for entity_id, control in pending.items():
            self._normalize_baseline_context(control, raw_pending[entity_id])
        observed.update(pending)
        normalized["observed_controls"] = sorted(observed)
        normalized["pending_controls"] = pending
        identities = (
            {
                entity_id: list(identity)
                for entity_id, identity in value.get("observed_identities", {}).items()
                if entity_id in observed
                and isinstance(identity, list)
                and len(identity) == 3
                and all(isinstance(item, str) and item for item in identity)
            }
            if isinstance(value.get("observed_identities"), Mapping)
            else {}
        )
        for entity_id, control in {**pending, **normalized["controls"]}.items():
            if identity := control.get("registry_identity"):
                identities[entity_id] = list(identity)
        if identities:
            normalized["observed_identities"] = identities
        unchanged = value.get("unchanged_values", {})
        if not isinstance(unchanged, Mapping):
            raise ValueError("Quiet Hours saved starting values are invalid")
        if unchanged:
            eligible = {
                _detached_control_key(identity): identity[0]
                for entity_id, identity in identities.items()
                if entity_id not in pending and entity_id not in normalized["controls"]
            }
            eligible.update(
                (key, identity[0])
                for key, identity in normalized.get("detached_observations", {}).items()
                if key not in normalized.get("detached_controls", {})
            )
            for key, baseline in unchanged.items():
                control_domain = eligible.get(key)
                if not (
                    (control_domain == "switch" and isinstance(baseline, bool))
                    or (
                        control_domain == "media_player"
                        and type(baseline) in (float, int)
                        and 0 <= baseline <= 1
                    )
                ):
                    raise ValueError("Quiet Hours saved starting value is invalid")
            normalized["unchanged_values"] = dict(unchanged)
        return normalized

    def _normalize_owned_control_context(
        self, control: dict[str, Any], raw: Mapping[str, Any]
    ) -> None:
        self._normalize_baseline_context(control, raw)
        if "pending_retarget_state" in raw:
            retarget_state: object = raw["pending_retarget_state"]
            if (
                not _is_retarget_state(retarget_state)
                or "pending_quiet_value" not in control
                or not raw.get("pending_application_context_id")
            ):
                raise ValueError("Quiet Hours pending retarget state is invalid")
            control["pending_retarget_state"] = retarget_state
        phase = raw.get("application_state")
        if phase is not None:
            if phase not in {"prepared", "awaiting_feedback", "applied"}:
                raise ValueError("Quiet Hours control application state is invalid")
            control["application_state"] = phase
            for field, label in (
                ("application_context_id", "application context"),
                ("pending_application_context_id", "pending application context"),
            ):
                context_id = raw.get(field)
                if context_id is not None:
                    if not isinstance(context_id, str) or not context_id:
                        raise ValueError(f"Quiet Hours {label} is invalid")
                    control[field] = context_id
        attained_context = raw.get("attained_context_id")
        if control["kind"] == "volume" and attained_context is not None:
            if not isinstance(attained_context, str) or not attained_context:
                raise ValueError("Quiet Hours attained context is invalid")
            control["attained_context_id"] = attained_context
        for field in (
            "initial_dispatch_period",
            "retarget_feedback_until",
            "restoration_feedback_until",
        ):
            if (timestamp := _safe_iso(raw.get(field))) is not None:
                control[field] = timestamp.isoformat()
        if raw.get("retarget_reapply") is True:
            control["retarget_reapply"] = True
        if isinstance(receipts := raw.get("prior_retarget_receipts"), dict):
            normalized = {
                receipt: timestamp.isoformat()
                for receipt, deadline in list(receipts.items())[
                    :_MAX_PRIOR_RETARGET_RECEIPTS
                ]
                if isinstance(receipt, str)
                and receipt
                and (timestamp := _safe_iso(deadline)) is not None
            }
            if normalized:
                control["prior_retarget_receipts"] = normalized
        if raw.get("retarget_awaiting_feedback") is True:
            control["retarget_awaiting_feedback"] = True
        restoration_context = raw.get("restoration_context_id")
        if restoration_context is not None:
            if not isinstance(restoration_context, str) or not restoration_context:
                raise ValueError("Quiet Hours restoration context is invalid")
            control["restoration_context_id"] = restoration_context
            if raw.get("restoration_awaiting_feedback") is True:
                control["restoration_awaiting_feedback"] = True

    def _normalize_active_values(self, value: Any) -> dict[str, Any] | None:
        if not isinstance(value, Mapping):
            return None
        started = _safe_iso(value.get("period_started_at"))
        ended = _safe_iso(value.get("period_ends_at"))
        if started is None or ended is None or ended <= started:
            return None
        raw_controls = value.get("controls")
        # Migrate the original volume-only prototype representation.
        if raw_controls is None and isinstance(value.get("targets"), Mapping):
            raw_controls = {
                entity_id: {
                    "kind": "volume",
                    "satellite_entity_id": "",
                    "original_value": raw.get("original_volume"),
                    "quiet_value": raw.get("quiet_volume"),
                }
                for entity_id, raw in value["targets"].items()
                if isinstance(raw, Mapping)
            }
        if not isinstance(raw_controls, Mapping):
            return None
        controls: dict[str, dict[str, Any]] = {}
        for entity_id, raw in raw_controls.items():
            if not isinstance(entity_id, str) or not isinstance(raw, Mapping):
                continue
            kind = raw.get("kind")
            original = raw.get("original_value")
            quiet = raw.get("quiet_value")
            if (
                kind == "volume"
                and isinstance(original, (int, float))
                and not isinstance(original, bool)
                and isinstance(quiet, (int, float))
                and not isinstance(quiet, bool)
                and 0.0 <= original <= 1.0
                and 0.0 <= quiet <= 1.0
            ):
                controls[entity_id] = {
                    "kind": "volume",
                    "satellite_entity_id": str(raw.get("satellite_entity_id") or ""),
                    "original_value": float(original),
                    "quiet_value": float(quiet),
                }
            elif (
                kind == "switch"
                and isinstance(original, bool)
                and isinstance(quiet, bool)
            ):
                controls[entity_id] = {
                    "kind": "switch",
                    "satellite_entity_id": str(raw.get("satellite_entity_id") or ""),
                    "original_value": original,
                    "quiet_value": quiet,
                }
            if entity_id in controls and raw.get("restoration_pending") is True:
                controls[entity_id]["restoration_pending"] = True
                if raw.get("restore_before_apply") is True:
                    controls[entity_id]["restore_before_apply"] = True
            attained = raw.get("attained_value")
            if (
                entity_id in controls
                and kind == "volume"
                and isinstance(attained, (int, float))
                and not isinstance(attained, bool)
                and 0 <= attained <= 1
            ):
                controls[entity_id]["attained_value"] = float(attained)
            if (
                entity_id in controls
                and kind == "switch"
                and isinstance(attained, bool)
            ):
                controls[entity_id]["attained_value"] = attained
            pending_value = raw.get("pending_quiet_value")
            if entity_id in controls and (
                (
                    kind == "volume"
                    and isinstance(pending_value, (int, float))
                    and not isinstance(pending_value, bool)
                    and 0 <= pending_value <= 1
                )
                or (kind == "switch" and isinstance(pending_value, bool))
            ):
                controls[entity_id]["pending_quiet_value"] = pending_value
            for identity_key in ("registry_identity", "satellite_registry_identity"):
                identity = raw.get(identity_key)
                if (
                    entity_id in controls
                    and isinstance(identity, list)
                    and len(identity) == 3
                    and all(isinstance(item, str) and item for item in identity)
                ):
                    controls[entity_id][identity_key] = list(identity)
        return {
            "period_started_at": started.isoformat(),
            "period_ends_at": ended.isoformat(),
            "applied_at": value.get("applied_at"),
            "controls": controls,
        }

    @staticmethod
    def _normalize_baseline_context(
        control: dict[str, Any], raw: Mapping[str, Any]
    ) -> None:
        context_id = raw.get("baseline_context_id")
        if context_id is not None:
            if not isinstance(context_id, str) or not context_id:
                raise ValueError("Quiet Hours baseline context is invalid")
            control["baseline_context_id"] = context_id

    def _log_control_failure(
        self,
        operation: str,
        entity_id: str,
        kind: str,
        error: Exception,
        *,
        ownership: str = "released",
    ) -> None:
        key = (operation, entity_id)
        failure = (type(error), ownership)
        if self._control_failures.get(key) == failure:
            return
        self._control_failures[key] = failure
        recovery = {
            "retained": "Saved control ownership remains unresolved; Quiet Hours can retry reconciliation.",
            "prepared": "No command was dispatched; Quiet Hours can retry reconciliation.",
            "released": "Quiet Hours released this control. The failed operation was not confirmed.",
        }[ownership]
        log_handled_failure(
            logging.getLogger(__name__),
            f"Quiet Hours operation={operation} control={kind} entity={entity_id}; outcome=failed ownership={ownership}. {recovery}",
            error,
        )

    def _publish_state(self, period: QuietPeriod | None) -> None:
        if getattr(self, "_config_recovery_pending", False):
            self.hass.states.async_set(_STATE_ENTITY_ID, "unavailable")
            return
        self.hass.states.async_set(
            _STATE_ENTITY_ID,
            "on" if period is not None else "off",
            {
                "friendly_name": "Quiet Hours",
                "icon": "mdi:weather-night",
                "enabled": self._config.enabled,
                "start": self._config.start,
                "end": self._config.end,
                "max_volume": self._config.max_volume,
                "wake_sound": self._config.wake_sound,
                "period_started_at": period.start.isoformat() if period else None,
                "period_ends_at": period.end.isoformat() if period else None,
            },
        )

    def _unpublish_state(self) -> None:
        self.hass.states.async_remove(_STATE_ENTITY_ID)

    def _cancel_scheduled_callbacks(self) -> None:
        self._callback_schedule = None
        unsubscribers, self._unsubscribers = self._unsubscribers, []
        for unsubscribe in unsubscribers:
            self._unsubscribe_callback(unsubscribe)

    @staticmethod
    def _unsubscribe_callback(unsubscribe: Callable[[], None]) -> None:
        try:
            unsubscribe()
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Unable to detach Quiet Hours callback",
                err,
            )

    def _reschedule(self) -> None:
        self._cancel_scheduled_callbacks()
        if (
            getattr(self, "_stopping", False)
            or self.startup_unavailable
            or not global_runtime_available(self.hass)
        ):
            return
        schedule = _CallbackSchedule(self._configured_time_zone())
        self._callback_schedule = schedule
        discovery = partial(self._handle_discovery_tick, _schedule=schedule)
        recovering = getattr(self, "_config_recovery_pending", False)
        # Even when disabled we publish the entity immediately; only scheduled
        # callbacks are unnecessary.
        if not recovering and not self._config.enabled:
            self._publish_state(None)
            if not any(
                (self._active or {}).get(key)
                for key in ("controls", "detached_controls")
            ):
                return
        self._register_timer(
            partial(
                async_track_time_interval, self.hass, discovery, _DISCOVERY_INTERVAL
            ),
            "periodic reconciliation",
        )
        if not recovering and self._config.enabled:
            self._schedule_exact_transitions(schedule)
        if not self._unsubscribers:
            raise HomeAssistantError(
                "Quiet Hours could not register any reconciliation timers"
            )

    def _register_timer(
        self, register: Callable[[], Callable[[], None]], purpose: str
    ) -> None:
        try:
            self._unsubscribers.append(register())
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                f"Unable to schedule Quiet Hours {purpose}",
                err,
            )

    def _schedule_exact_transitions(self, schedule: _CallbackSchedule) -> None:
        for value in (self._config.start, self._config.end):
            clock = _parse_clock(value)
            self._register_timer(
                partial(
                    async_track_time_change,
                    self.hass,
                    partial(self._handle_time_transition, _schedule=schedule),
                    hour=clock.hour,
                    minute=clock.minute,
                    second=0,
                ),
                "daily transition",
            )
        if self._config.enabled:
            # HA's recurring wall-time listener may skip nonexistent times or
            # move them to a later wall minute. Supplement it only on anomalous
            # dates with cancellable UTC timers using quiet_period_for's exact
            # gap/fold resolution, without changing ordinary daily scheduling.
            zone = dt_util.get_time_zone(schedule.time_zone)
            if zone is not None:
                now_utc = dt_util.utcnow()
                deadlines = {
                    instant
                    for clock, ending in (
                        (_parse_clock(self._config.start), False),
                        (_parse_clock(self._config.end), True),
                    )
                    if (
                        instant := _next_discontinuous_transition(
                            now_utc, clock, zone, ending=ending
                        )
                    )
                    is not None
                }
                for instant in sorted(deadlines):
                    self._register_timer(
                        partial(
                            async_track_point_in_utc_time,
                            self.hass,
                            partial(self._handle_dst_transition, _schedule=schedule),
                            instant,
                        ),
                        "DST transition",
                    )

    async def _handle_time_transition(
        self, now: datetime, *, _schedule: _CallbackSchedule | None = None
    ) -> None:
        if _schedule is None:
            await self.async_reconcile(now=now)
        else:
            await self.async_reconcile(_schedule=_schedule)

    async def _handle_dst_transition(
        self, now: datetime, *, _schedule: _CallbackSchedule | None = None
    ) -> None:
        """Reconcile a due anomaly and rearm only while its schedule is current."""
        try:
            await self._handle_time_transition(now, _schedule=_schedule)
        finally:
            async with self._lock:
                if not self._stopping and (
                    _schedule is None or self._owns_callback_schedule(_schedule)
                ):
                    self._reschedule()

    async def _handle_core_config_update(self, event: Event) -> None:
        """Rebind daily wall times and reconcile a runtime HA timezone change."""
        if "time_zone" not in event.data:
            return
        async with self._lock:
            if self._stopping:
                return
            self._reschedule()
        try:
            await self.async_reconcile()
        except (OSError, ValueError, HomeAssistantError) as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Quiet Hours timezone reconciliation deferred",
                err,
            )

    async def _handle_discovery_tick(
        self, now: datetime, *, _schedule: _CallbackSchedule | None = None
    ) -> None:
        await self._handle_time_transition(now, _schedule=_schedule)


async def async_get_quiet_hours(hass: HomeAssistant) -> QuietHoursManager:
    """Return the initialized integration-global manager."""
    require_global_runtime(hass)
    domain_data = hass.data.setdefault(DOMAIN, {})
    manager = domain_data.get(_RUNTIME_KEY)
    if not isinstance(manager, QuietHoursManager):
        manager = QuietHoursManager(hass)
        domain_data[_RUNTIME_KEY] = manager
    await manager.async_setup()
    require_global_runtime(hass)
    current: object = domain_data.get(_RUNTIME_KEY)
    if current is not manager:
        raise HomeAssistantError("Quiet Hours is shutting down")
    return manager


__all__ = [
    "DEFAULT_END",
    "DEFAULT_MAX_VOLUME",
    "DEFAULT_START",
    "DEFAULT_WAKE_SOUND",
    "QuietHoursConfig",
    "QuietHoursManager",
    "QuietPeriod",
    "SatelliteCapabilities",
    "SatelliteOverride",
    "_config_from_data",
    "async_get_quiet_hours",
    "discover_satellite_capabilities",
    "quiet_period_for",
]
