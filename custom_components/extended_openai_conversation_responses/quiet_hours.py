"""Public Quiet Hours runtime with a registered Home Assistant state entity."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, HomeAssistant, ServiceCall, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .global_runtime import (
    global_runtime_available,
    global_runtime_lock,
    require_global_runtime,
)
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure
from .quiet_hours_runtime import (
    DEFAULT_END,
    DEFAULT_MAX_VOLUME,
    DEFAULT_START,
    DEFAULT_WAKE_SOUND,
    QuietHoursConfig,
    QuietHoursManager as _RuntimeQuietHoursManager,
    QuietPeriod,
    SatelliteCapabilities,
    SatelliteOverride,
    _config_from_data,
    discover_satellite_capabilities,
    quiet_period_for,
)

_RUNTIME_KEY = "quiet_hours_manager"
_SUSPENDED_PUBLICATION = f"{DOMAIN}.quiet_hours_suspended_publication"
_RESTORATION_RETRY = f"{DOMAIN}.quiet_hours_restoration_retry"
_RESTORATION_RETRY_INTERVAL = timedelta(minutes=5)
_STATE_UNIQUE_ID = "quiet_hours"
_STATE_FALLBACK_ENTITY_ID = "binary_sensor.extended_openai_quiet_hours"
SERVICE_ENABLE_QUIET_HOURS = "enable_quiet_hours"
SERVICE_DISABLE_QUIET_HOURS = "disable_quiet_hours"


class QuietHoursManager(_RuntimeQuietHoursManager):
    """Quiet Hours manager that registers its automation-facing entity."""

    _retry_startup_io = True

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__(hass)
        self._registered_state_entity_id: str | None = None
        self._published_state: State | None = hass.data.pop(
            _SUSPENDED_PUBLICATION, None
        )
        self._registry_unsubscribe: Callable[[], None] | None = None
        self._setup_lock = asyncio.Lock()
        self._stop_unsubscribe: Callable[[], None] | None = None
        self._startup_restore_unsubscribe: Callable[[], None] | None = None
        self._startup_restoration_pending = False

    async def async_setup(self) -> None:
        async with self._setup_lock:
            if self._initialized:
                await self._async_setup_generation()
            else:
                await async_settle_owned_operation(self._async_setup_generation())

    async def _async_setup_generation(self) -> None:
        operational_failure = False
        try:
            await self._async_setup_and_listen()
        except Exception as err:
            operational_failure = not self.startup_unavailable
            reason = self._startup_unavailable_reason or (
                "Quiet Hours could not finish initialization. Saved restoration "
                "data is retained. Restart Home Assistant after resolving the failure."
            )
            self._startup_unavailable_reason = reason
            log_handled_failure(logging.getLogger(__name__), reason, err)
        if not self.startup_unavailable:
            return
        async with self._lock:
            self._cancel_scheduled_callbacks()
            self._detach_timezone_listener()
            self._detach_registry_listener()
            self._detach_stop_listener()
            try:
                self._remove_owned_publication()
            except Exception as cleanup_error:
                log_handled_failure(
                    logging.getLogger(__name__),
                    "Unable to remove the Quiet Hours state publication",
                    cleanup_error,
                )
            if (
                operational_failure
                and not self._stopping
                and self.hass.is_stopping is not True
            ):
                await self._async_restore_after_setup_failure()
            if (
                self._startup_restoration_pending
                and self._startup_restore_unsubscribe is None
                and self._owns_startup_restoration()
            ):
                self._startup_restore_unsubscribe = _track_restoration_retry(
                    self.hass, self._async_retry_startup_restoration
                )

    def _owns_startup_restoration(self) -> bool:
        return (
            not self._stopping
            and self.hass.is_stopping is not True
            and global_runtime_available(self.hass)
            and self.hass.data.get(DOMAIN, {}).get(_RUNTIME_KEY) is self
        )

    async def _async_restore_after_setup_failure(self) -> None:
        # Read a fresh authoritative generation. The failed schedule manager
        # stays fenced, and a rejected generation cannot authorize any writes.
        self._startup_restoration_pending = True
        try:
            manager = _RuntimeQuietHoursManager(self.hass)
            self._startup_restoration_pending = (
                await manager.async_restore_saved_controls()
            )
            if manager.startup_unavailable:
                self._startup_unavailable_reason = manager._startup_unavailable_reason
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Quiet Hours restoration after initialization failure deferred",
                err,
            )

    async def _async_retry_startup_restoration(self, _now: Any) -> None:
        async with self._lock:
            if self._startup_restore_unsubscribe is None:
                return
            if self._owns_startup_restoration():
                await self._async_restore_after_setup_failure()
                if self._startup_restoration_pending:
                    return
            self._cancel_startup_restoration_retry()

    def _cancel_startup_restoration_retry(self) -> None:
        if unsubscribe := getattr(self, "_startup_restore_unsubscribe", None):
            self._startup_restore_unsubscribe = None
            self._unsubscribe_callback(unsubscribe)

    async def _async_setup_and_listen(self) -> None:
        if self._stopping:
            async with self._lock:
                return
        if self.startup_unavailable or self.hass.is_stopping is True:
            return
        if self._stop_unsubscribe is None:
            self._stop_unsubscribe = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_home_assistant_stop
            )
        if self._registry_unsubscribe is None:
            self._registry_unsubscribe = self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_registry_updated
            )
        await super().async_setup()

    async def _async_registry_updated(self, event: Any) -> None:
        """Republish renamed/disabled state even when the schedule is disabled."""
        if (
            self._registry_unsubscribe is None
            or self.hass.data.get(f"{DOMAIN}.removed") is True
        ):
            return
        entity_id = event.data.get("entity_id")
        current = er.async_get(self.hass).async_get_entity_id(
            "binary_sensor", DOMAIN, _STATE_UNIQUE_ID
        )
        changes = event.data.get("changes", {})
        old_id = changes.get("entity_id") if isinstance(changes, dict) else None
        selected = self._selected_entity_ids()
        if (
            entity_id in {self._registered_state_entity_id, current}
            or entity_id in selected
            or old_id in selected
            or (
                isinstance(entity_id, str)
                and self._entity_registry_identity(entity_id)
                in self._selection_identities.values()
            )
        ):
            try:
                await self.async_reconcile()
            except (OSError, ValueError, HomeAssistantError) as err:
                # Persisted selection/ownership recovery remains pending. A
                # registry notification must not create an unobserved task error.
                log_handled_failure(
                    logging.getLogger(__name__),
                    "Quiet Hours registry reconciliation deferred",
                    err,
                )

    def _state_entity_id(self) -> str:
        registry = er.async_get(self.hass)
        try:
            lookup = getattr(registry, "async_get_entity_id", None)
            if callable(lookup):
                current = lookup("binary_sensor", DOMAIN, _STATE_UNIQUE_ID)
                if isinstance(current, str):
                    self._registered_state_entity_id = current
                    return current
            create = getattr(registry, "async_get_or_create", None)
            if not callable(create):
                self._registered_state_entity_id = _STATE_FALLBACK_ENTITY_ID
                return self._registered_state_entity_id
            entry = create(
                domain="binary_sensor",
                platform=DOMAIN,
                unique_id=_STATE_UNIQUE_ID,
                suggested_object_id="extended_openai_quiet_hours",
                original_name="Quiet Hours",
            )
        except AttributeError as err:
            # Integrations can be set up before the registry collection is loaded.
            if err.name != "entities":
                raise
            self._registered_state_entity_id = _STATE_FALLBACK_ENTITY_ID
            return self._registered_state_entity_id
        entity_id = getattr(entry, "entity_id", None)
        if not isinstance(entity_id, str):
            self._registered_state_entity_id = _STATE_FALLBACK_ENTITY_ID
            return self._registered_state_entity_id
        self._registered_state_entity_id = entity_id
        return entity_id

    def _remove_previous_publication(self, entity_id: str) -> None:
        previous = self._published_state
        if (
            previous is not None
            and previous.entity_id != entity_id
            and self.hass.states.get(previous.entity_id) is previous
        ):
            self.hass.states.async_remove(previous.entity_id)

    def _publish_state(self, period: QuietPeriod | None) -> None:
        entity_id = self._state_entity_id()
        self._remove_previous_publication(entity_id)
        registry = er.async_get(self.hass)
        lookup = getattr(registry, "async_get", None)
        try:
            entry = lookup(entity_id) if callable(lookup) else None
        except AttributeError as err:
            # Registry storage may not be loaded during early integration setup.
            # Defer publication until we can honor the saved disablement state.
            if err.name not in {"entities", "_entities_data"}:
                raise
            return
        if entry is not None and entry.disabled_by is not None:
            if self._published_state is not None and (
                self.hass.states.get(entity_id) is self._published_state
            ):
                self.hass.states.async_remove(entity_id)
            self._published_state = None
            return
        registry_name = getattr(entry, "name", None)
        friendly_name = (
            registry_name
            if isinstance(registry_name, str) and registry_name.strip()
            else "Quiet Hours"
        )
        if getattr(self, "_config_recovery_pending", False):
            self.hass.states.async_set(
                entity_id, "unavailable", {"friendly_name": friendly_name}
            )
            self._published_state = self.hass.states.get(entity_id)
            return
        self.hass.states.async_set(
            entity_id,
            "on" if period is not None else "off",
            {
                "friendly_name": friendly_name,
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

        self._published_state = self.hass.states.get(entity_id)

    def _discover_capabilities(self) -> list[SatelliteCapabilities]:
        return self._filter_selected_capabilities(
            discover_satellite_capabilities(self.hass, self._config)
        )

    def snapshot(self) -> dict[str, Any]:
        result = super().snapshot()
        if result.get("available") is not False:
            entity_id = result["state_entity_id"] = self._state_entity_id()
            try:
                entry = er.async_get(self.hass).async_get(entity_id)
            except AttributeError as err:
                if err.name not in {"entities", "_entities_data"}:
                    raise
            else:
                result["state_entity_enabled"] = (
                    entry is None or entry.disabled_by is None
                )
        return result

    def _detach_registry_listener(self) -> None:
        unsubscribe = self._registry_unsubscribe
        self._registry_unsubscribe = None
        if unsubscribe is not None:
            self._unsubscribe_callback(unsubscribe)

    async def _async_home_assistant_stop(self, _event: Any) -> None:
        self._stop_unsubscribe = None
        try:
            await self.async_suspend()
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__), "Quiet Hours suspension deferred", err
            )

    def _detach_stop_listener(self) -> None:
        if unsubscribe := getattr(self, "_stop_unsubscribe", None):
            self._stop_unsubscribe = None
            self._unsubscribe_callback(unsubscribe)

    async def async_suspend(self) -> None:
        self._stopping = True
        self._cancel_startup_restoration_retry()
        self._detach_stop_listener()
        self._detach_registry_listener()
        try:
            await super().async_suspend()
        finally:
            published = self._published_state
            if (
                published is not None
                and self.hass.states.get(published.entity_id) is published
            ):
                self.hass.data[_SUSPENDED_PUBLICATION] = published
            self._published_state = None

    async def async_shutdown(self) -> None:
        self._stopping = True
        self._cancel_startup_restoration_retry()
        self._detach_stop_listener()
        self._detach_registry_listener()
        await super().async_shutdown()

    async def _async_finish_shutdown(self, *, restore: bool) -> None:
        await super()._async_finish_shutdown(restore=restore)
        if restore and getattr(self, "_startup_restoration_pending", False):
            async with self._lock:
                if (
                    self._startup_restoration_pending
                    and self.hass.is_stopping is not True
                ):
                    await self._async_restore_after_setup_failure()

    def _remove_owned_publication(self) -> None:
        published = self._published_state
        self._published_state = None
        if (
            published is not None
            and self.hass.states.get(published.entity_id) is published
        ):
            self.hass.states.async_remove(published.entity_id)

    def _unpublish_state(self) -> None:
        self._remove_owned_publication()


def _remove_suspended_publication(hass: HomeAssistant) -> None:
    published: State | None = hass.data.get(_SUSPENDED_PUBLICATION)
    if published is None:
        return
    entity_id = published.entity_id
    if hass.states.get(entity_id) is published:
        try:
            hass.states.async_remove(entity_id)
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Unable to remove the suspended Quiet Hours state publication",
                err,
            )
            return
    hass.data.pop(_SUSPENDED_PUBLICATION, None)


def async_remove_quiet_hours_entity(hass: HomeAssistant) -> None:
    """Delete only EOAI's registry identity after final provider removal."""
    _remove_suspended_publication(hass)
    registry = er.async_get(hass)
    try:
        entity_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, _STATE_UNIQUE_ID
        )
    except AttributeError as err:
        # Partial bootstrap has no loaded registry collection to remove from.
        if err.name != "entities":
            raise
        return
    if entity_id is not None:
        registry.async_remove(entity_id)


def _register_quiet_hours_actions(hass: HomeAssistant) -> None:
    """Register global schedule enable/disable actions exactly once."""

    async def set_enabled(enabled: bool, _call: ServiceCall) -> None:
        manager = await async_get_quiet_hours(hass)
        try:
            await manager.async_set_enabled(enabled)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    for service, enabled in (
        (SERVICE_ENABLE_QUIET_HOURS, True),
        (SERVICE_DISABLE_QUIET_HOURS, False),
    ):
        if not hass.services.has_service(DOMAIN, service):
            async_register_admin_service(
                hass, DOMAIN, service, partial(set_enabled, enabled)
            )


def async_cancel_quiet_hours_restoration_retry(hass: HomeAssistant) -> None:
    if unsubscribe := hass.data.pop(_RESTORATION_RETRY, None):
        _RuntimeQuietHoursManager._unsubscribe_callback(unsubscribe)


def _schedule_restoration_retry(hass: HomeAssistant) -> None:
    if _RESTORATION_RETRY in hass.data:
        return

    async def retry(_now: Any) -> None:
        await async_restore_saved_quiet_hours(hass)

    if unsubscribe := _track_restoration_retry(hass, retry):
        hass.data[_RESTORATION_RETRY] = unsubscribe


def _track_restoration_retry(
    hass: HomeAssistant, retry: Callable[[Any], Any]
) -> Callable[[], None] | None:
    try:
        return async_track_time_interval(hass, retry, _RESTORATION_RETRY_INTERVAL)
    except Exception as err:
        log_handled_failure(
            logging.getLogger(__name__),
            "Unable to schedule Quiet Hours restoration retry",
            err,
        )
        return None


async def async_restore_saved_quiet_hours(
    hass: HomeAssistant, *, final: bool = False
) -> None:
    """Attempt restoration when no config entry owns Quiet Hours.

    This manager is never cached or exposed to public actions. Failed/unavailable
    controls remain in the existing private store for a later recovery attempt.
    """
    async with global_runtime_lock(hass):
        if (
            global_runtime_available(hass)
            or hass.is_stopping is True
            or hass.state is CoreState.stopped
        ):
            return
        if final:
            async_cancel_quiet_hours_restoration_retry(hass)
        elif hass.data.get(f"{DOMAIN}.removed") is True:
            return
        elif any(
            getattr(entry, "state", None) is ConfigEntryState.SETUP_IN_PROGRESS
            for entry in hass.config_entries.async_entries(
                DOMAIN, include_ignore=False, include_disabled=False
            )
        ):
            _schedule_restoration_retry(hass)
            return
        _remove_suspended_publication(hass)
        try:
            manager = _RuntimeQuietHoursManager(hass)
            pending = await manager.async_restore_saved_controls()
        except Exception as err:
            log_handled_failure(
                logging.getLogger(__name__),
                "Quiet Hours restoration deferred",
                err,
            )
            pending = True
        if final or not pending:
            async_cancel_quiet_hours_restoration_retry(hass)
        else:
            _schedule_restoration_retry(hass)


async def async_get_quiet_hours(hass: HomeAssistant) -> QuietHoursManager:
    """Return the initialized integration-global Quiet Hours manager."""
    if hass.data.get(f"{DOMAIN}.removed") is True:
        raise HomeAssistantError("Extended OpenAI has been removed")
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
    try:
        _register_quiet_hours_actions(hass)
    except Exception as err:
        log_handled_failure(
            logging.getLogger(__name__), "Unable to register Quiet Hours actions", err
        )
    return manager


__all__ = [
    "DEFAULT_END",
    "DEFAULT_MAX_VOLUME",
    "DEFAULT_START",
    "DEFAULT_WAKE_SOUND",
    "SERVICE_DISABLE_QUIET_HOURS",
    "SERVICE_ENABLE_QUIET_HOURS",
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
