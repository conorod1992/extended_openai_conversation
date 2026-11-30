"""Fail-safe, installation-wide catalogue updates in Home Assistant storage."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
import logging
import math
from pathlib import Path
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError
from packaging.version import Version
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store, get_internal_store_manager

from .agent_maintenance import get_agent_maintenance_gate
from .const import (
    API_MODE_AUTO,
    CONF_API_MODE,
    CONF_CHAT_MODEL as CONF_CHAT_MODEL,
    CONF_REASONING_EFFORT,
    DEFAULT_API_MODE,
    DEFAULT_CHAT_MODEL as DEFAULT_CHAT_MODEL,
    DOMAIN,
)
from .ha_schema import websocket_command as ha_websocket_command
from .helpers import effective_api_provider
from .model_capabilities import frontend_capabilities
from .model_catalog import (
    BUNDLED_CATALOG,
    EOAI_VERSION,
    MAX_CATALOG_BYTES,
    SUPPORTED_SCHEMA_VERSIONS,
    IncompatibleCatalogError,
    activate_catalog,
    all_reasoning_efforts,
    catalog_activation_fingerprint,
    catalog_generation,
    catalog_model_metadata,
    catalog_picker_models,
    catalog_reasoning_efforts,
    model_metadata,
    parse_catalog,
    validate_catalog,
    validate_catalog_transition,
    validate_or_migrate_catalog,
)
from .model_lifecycle import sync_all_model_lifecycles, sync_fresh_model_default
from .model_routing import routed_model_override
from .mutation_outcomes import (
    mark_mutation_failure,
    mutation_error_code,
    mutation_failure,
)
from .operation_settlement import async_wait_owned_cleanup
from .operational_errors import log_handled_failure
from .provider_credentials import require_provider_restore_complete
from .request_rules import (
    _MANAGERS as _RULE_MANAGERS,
    RequestRules,
    async_get_request_rules,
    request_rule_repair,
)
from .restore_disk import write_verified_store
from .strict_json import check_document_unicode
from .strict_store import PropagatingWriteStore

if TYPE_CHECKING:
    from .request import ProviderRequestSnapshot

CATALOG_URL = (
    "https://raw.githubusercontent.com/conorod1992/extended_openai_conversation/"
    "develop/custom_components/extended_openai_conversation_responses/model_catalog.json"
)
UPDATE_INTERVAL = 24 * 60 * 60
DATA_MANAGER = f"{DOMAIN}.model_catalog"
_DATA_REFRESH = f"{DOMAIN}.model_catalog_refresh"
_DATA_SETUP_LOCK = f"{DOMAIN}.model_catalog_setup_lock"
_INVALID_CACHE = (
    AttributeError,
    KeyError,
    OverflowError,
    RecursionError,
    TypeError,
    ValueError,
)
_CHECK_MESSAGES = {
    "download": "Unable to reach the model data source. Try checking again later.",
    "validation": "The published model data was rejected. The current catalogue was kept.",
    "saved_requests": "The published model data conflicts with saved settings or Request Rules.",
    "persistence": "Unable to save the result of the model data check. Check Home Assistant storage and retry.",
}
_DATA_PUBLICATION = f"{DOMAIN}.model_catalog_publication"
_READBACK_UNAVAILABLE = object()
_PENDING_MESSAGE = "Model data write outcome is uncertain. Restore access to Home Assistant storage and retry."
_COMMITTED_MESSAGE = (
    "Model data was saved but could not be activated. Retry to finish publication."
)
_STORAGE_MESSAGE = "Unable to save model data. Check Home Assistant storage and retry."
WS_CATALOG = f"{DOMAIN}/model_catalog"
_LOGGER = logging.getLogger(__name__)


def require_catalogue_publication_complete(hass: HomeAssistant) -> None:
    """Reject model-dependent writes while the catalogue is being published."""
    if _DATA_PUBLICATION in hass.data:
        raise HomeAssistantError(
            "Model data is being updated. Wait for it to finish and retry."
        )


def require_current_configuration_catalogue(
    hass: HomeAssistant, generation: int
) -> None:
    """Check model-dependent validation before a synchronous configuration write."""
    require_catalogue_publication_complete(hass)
    if generation != catalog_generation():
        raise HomeAssistantError(
            "Model data changed during validation. Review the settings and retry saving."
        )


@dataclass(frozen=True, slots=True)
class _SavedRules:
    owner: RequestRules
    revision: str | None
    rules: tuple[Mapping[str, Any], ...]
    registered: bool


@dataclass(frozen=True, slots=True)
class _SavedAssistant:
    subentry: ConfigSubentry
    source: Mapping[str, Any]
    options: Mapping[str, Any]
    rules: _SavedRules | None = None


@dataclass(frozen=True, slots=True)
class _SavedConnection:
    entry: ConfigEntry
    source: Mapping[str, Any] | None
    entry_data: Mapping[str, Any]
    client: Any
    provider: str
    assistants: tuple[_SavedAssistant, ...]


type _SavedInventory = tuple[_SavedConnection, ...]


class _CatalogHTTPError(ValueError):
    """Safe HTTP status from the fixed public catalogue endpoint."""

    def __init__(self, status: int) -> None:
        self.status_code = status
        super().__init__("Catalogue HTTP check failed")


class _TransientCatalogUpdateError(_CatalogHTTPError):
    """Remote catalogue refresh failed for an ordinary transient reason."""


def _saved_wire_route_changed(
    previous: ProviderRequestSnapshot, updated: ProviderRequestSnapshot
) -> bool:
    """Compare the API and token field of two usable saved requests."""
    output_fields = {"max_output_tokens", "max_tokens", "max_completion_tokens"}
    return (
        previous.api_mode != updated.api_mode
        or previous.api_kwargs.keys() & output_fields
        != updated.api_kwargs.keys() & output_fields
    )


def _validated_etag(value: Any) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or len(value) > 256
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("Invalid catalogue ETag")
    check_document_unicode(value)
    return value


def _stored_refresh_metadata(
    saved: Mapping[str, Any],
) -> tuple[str | None, float, dict[str, Any] | None]:
    checked = saved.get("last_checked", 0)
    etag = _validated_etag(saved.get("etag"))
    incompatible = saved.get("incompatible_catalog")
    if incompatible is not None and (
        not isinstance(incompatible, dict)
        or type(incompatible.get("schema_version")) is not int
        or type(incompatible.get("catalog_version")) is not int
        or incompatible["schema_version"] < 1
        or incompatible["catalog_version"] < 1
        or (
            incompatible.get("minimum_eoai_version") is not None
            and not isinstance(incompatible["minimum_eoai_version"], str)
        )
    ):
        raise ValueError("Invalid incompatible catalogue status")
    if type(checked) not in (float, int) or not 0 <= checked < math.inf:
        raise ValueError("Invalid catalogue check time")
    if incompatible is not None:
        minimum = incompatible.get("minimum_eoai_version")
        if minimum is not None:
            if len(minimum) > 64:
                raise ValueError("Invalid minimum EOAI version")
            check_document_unicode(minimum)
            Version(minimum)
        incompatible = {
            "schema_version": incompatible["schema_version"],
            "catalog_version": incompatible["catalog_version"],
            "minimum_eoai_version": minimum,
        }
    # A wall-clock rollback marks the cache unchecked without losing catalogue data.
    return etag, checked if checked <= time.time() else 0.0, incompatible


class ModelCatalogManager:
    """Serialize catalogue checks/apply/reset and retain last good data."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.store: Store[dict[str, Any]] = PropagatingWriteStore(
            hass, 1, f"{DOMAIN}.model_catalog", atomic_writes=True
        )
        self.catalog: dict[str, Any] | None = None
        self.available_catalog: dict[str, Any] | None = None
        self.etag: str | None = None
        self.last_checked = 0.0
        self.last_error: str | None = None
        self.check_outcome = "unchecked"
        self._affected_route: tuple[str, str | None] | None = None
        self._last_check_route: tuple[str, str | None] | None = None
        self.incompatible_catalog: dict[str, Any] | None = None
        self._stored_payload: Mapping[str, Any] | None = None
        self._pending_payload: dict[str, Any] | None = None
        self._storage_error_code: str | None = None
        self._lock = asyncio.Lock()

    async def async_load(self) -> None:
        """Load/migrate stored data without making startup depend on the network."""
        self.catalog = self.available_catalog = self.incompatible_catalog = None
        self.etag = self.last_error = None
        self.check_outcome = "unchecked"
        self._affected_route = self._last_check_route = None
        self.last_checked = 0.0
        try:
            saved = await self.store.async_load()
            if saved is not None and not isinstance(saved, Mapping):
                raise ValueError("Invalid catalogue store")
        except Exception as err:
            self.last_error = (
                "Stored model data could not be loaded; using bundled data."
            )
            log_handled_failure(_LOGGER, self.last_error + " operation=load", err)
        else:
            self._stored_payload = saved
            if saved:
                await self._async_load_saved(saved)
        activate_catalog(self.catalog)
        sync_fresh_model_default(self.hass)

    async def _async_load_saved(self, saved: Mapping[str, Any]) -> None:
        migrated = stale = invalid_active = invalid_pending = False
        if (raw := saved.get("catalog")) is not None:
            try:
                candidate, migrated = validate_or_migrate_catalog(raw)
                version = candidate["catalog_version"]
                bundled_version = BUNDLED_CATALOG["catalog_version"]
                stale = version < bundled_version
                # v1 legitimately migrates to an exact copy of the bundled data.
                if version == bundled_version and candidate != BUNDLED_CATALOG:
                    raise ValueError(
                        "Stored and bundled catalogue contents conflict at the same version"
                    )
                if not stale:
                    # Validate the complete overlay even for an already activated
                    # generation. A changed inherited capability invalidates its stamp.
                    fingerprint = saved.get("active_catalog_fingerprint")
                    if (
                        fingerprint is None
                        or fingerprint != catalog_activation_fingerprint(candidate)
                    ):
                        try:
                            validate_catalog_transition(None, candidate)
                        except ValueError:
                            if (
                                fingerprint is not None
                                or not self._saved_default_requires_catalogue(candidate)
                            ):
                                raise
                            _LOGGER.info(
                                "Retaining previously active model data required by saved assistant settings"
                            )
                    self.catalog = candidate
            except _INVALID_CACHE as err:
                invalid_active = True
                self.last_error = (
                    "Stored model data could not be loaded; using bundled data."
                )
                log_handled_failure(_LOGGER, self.last_error + " operation=load", err)
        if (raw := saved.get("available_catalog")) is not None:
            try:
                available = validate_catalog(raw)
                active = self.catalog or BUNDLED_CATALOG
                if (
                    available["catalog_version"] == active["catalog_version"]
                    and available != active
                ):
                    raise ValueError(
                        "Staged and active catalogue contents conflict at the same version"
                    )
                if available["catalog_version"] > active["catalog_version"]:
                    validate_catalog_transition(self.catalog, available)
                    self.available_catalog = available
            except _INVALID_CACHE as err:
                invalid_pending = True
                message = "Stored model update could not be loaded; the active catalogue is still available."
                self.last_error = self.last_error or message
                log_handled_failure(_LOGGER, message + " operation=load", err)
        try:
            self.etag, self.last_checked, self.incompatible_catalog = (
                _stored_refresh_metadata(saved)
            )
        except _INVALID_CACHE as err:
            message = "Stored model catalogue refresh metadata was invalid."
            self.last_error = self.last_error or (
                message
                if self.catalog is not None or self.available_catalog is not None
                else "Stored model data could not be loaded; using bundled data."
            )
            log_handled_failure(_LOGGER, message + " operation=load", err)
        outcome = saved.get("check_outcome")
        if isinstance(outcome, str) and (
            outcome in _CHECK_MESSAGES or outcome in {"success", "incompatible"}
        ):
            self.check_outcome = outcome
        affected = saved.get("affected_route")
        if (
            isinstance(affected, list)
            and len(affected) == 2
            and isinstance(affected[0], str)
            and (affected[1] is None or isinstance(affected[1], str))
            and all(len(item or "") <= 128 for item in affected)
        ):
            try:
                check_document_unicode(affected)
            except ValueError:
                pass
            else:
                self._last_check_route = (affected[0], affected[1])
        if invalid_active or invalid_pending:
            self.last_checked = 0.0
        if (incompatible := self.incompatible_catalog) is not None:
            newest = self.available_catalog or self.catalog or BUNDLED_CATALOG
            minimum = incompatible["minimum_eoai_version"]
            if incompatible["catalog_version"] <= newest["catalog_version"] or (
                incompatible["schema_version"] in SUPPORTED_SCHEMA_VERSIONS
                and (minimum is None or Version(minimum) <= EOAI_VERSION)
            ):
                # An integration upgrade may newly support a previous response.
                self.incompatible_catalog = None
                self.etag = None
                self.last_checked = 0.0
                if self.check_outcome == "incompatible":
                    self.check_outcome = "unchecked"
        if (
            invalid_active
            or invalid_pending
            or (stale and self.available_catalog is None)
            or self.incompatible_catalog is not None
        ):
            self.etag = None
        if migrated and not (invalid_active or invalid_pending):
            try:
                await self._save(
                    self.catalog,
                    self.available_catalog,
                    self.etag,
                    self.last_checked,
                    self.incompatible_catalog,
                )
            except Exception as err:
                log_handled_failure(
                    _LOGGER, "Unable to persist migrated model catalogue", err
                )

    def status(self) -> dict[str, Any]:
        """Return active and remotely available catalogue state."""
        active = self.catalog or BUNDLED_CATALOG
        return {
            "source": "downloaded" if self.catalog is not None else "bundled",
            "catalog_version": active["catalog_version"],
            "catalog_generation": catalog_generation(),
            "schema_version": active["schema_version"],
            "update_available": self.available_catalog is not None,
            "available_catalog_version": (
                self.available_catalog["catalog_version"]
                if self.available_catalog is not None
                else None
            ),
            "last_checked": self.last_checked,
            "last_error": self.last_error,
            "check_outcome": self.check_outcome,
            "last_check_error": self._check_failure_message(),
            "incompatible_catalog": deepcopy(self.incompatible_catalog),
            **(
                {"storage_error_code": self._storage_error_code}
                if self._storage_error_code
                else {}
            ),
        }

    def _saved_default_requires_catalogue(self, candidate: dict[str, Any]) -> bool:
        """Identify a concrete dependency in a legacy active Store generation."""
        from .request import (
            build_provider_request_snapshot,
            capability_model_identity,
            conversation_tools_required,
        )

        for connection in self._capture_saved_connections(snapshot_options=False):
            for assistant in connection.assistants:
                options = assistant.options
                try:
                    model = capability_model_identity(options, connection.entry_data)
                    active = catalog_model_metadata(
                        candidate, model, provider=connection.provider
                    )
                    bundled = catalog_model_metadata(
                        None, model, provider=connection.provider
                    )
                    if active == bundled:
                        continue
                    conversation = assistant.subentry.subentry_type == "conversation"
                    tools = conversation and conversation_tools_required(options)
                    # Prove the stored catalogue supplies a working default before
                    # treating a bundled failure as a dependency.
                    previous = build_provider_request_snapshot(
                        options,
                        connection.entry_data,
                        tools_required=tools,
                        model_capabilities=active,
                        client=connection.client,
                    )
                    try:
                        if conversation:
                            updated = build_provider_request_snapshot(
                                options,
                                connection.entry_data,
                                tools_required=tools,
                                model_capabilities=bundled,
                                client=connection.client,
                            )
                            if _saved_wire_route_changed(previous, updated):
                                return True
                        elif not self._candidate_preserves_task_capabilities(
                            options,
                            connection,
                            active,
                            bundled,
                            restoring_bundled=True,
                        ):
                            return True
                    except HomeAssistantError:
                        return True
                except HomeAssistantError:
                    continue  # An already unusable configuration proves no dependency.
                except Exception as err:
                    log_handled_failure(
                        _LOGGER,
                        "Skipping invalid assistant settings during catalogue recovery",
                        err,
                        level=logging.DEBUG,
                    )
        return False

    def _check_failure_message(self) -> str | None:
        message = _CHECK_MESSAGES.get(self.check_outcome)
        if message is not None and self.check_outcome == "saved_requests":
            return message + self._route_description(self._last_check_route)
        return message

    @staticmethod
    def _route_description(route: tuple[str, str | None] | None) -> str:
        if route is None:
            return ""
        assistant, rule = route
        return f" Assistant ID {assistant}." + (
            f" Request Rule ID {rule}." if rule else ""
        )

    def _write_repaired_store(self, payload: dict[str, Any]) -> None:
        # A native read has already quarantined the unreadable generation.
        if Path(self.store.path).exists():
            raise OSError("Model catalogue storage changed before reset")
        write_verified_store(self.store, payload, max_bytes=4 * MAX_CATALOG_BYTES)

    async def _async_readback(self) -> Mapping[str, Any] | None:
        """Read the settled Store generation, ignoring HA's cached envelope."""
        if isinstance(self.store, Store):
            if self.store._data is not None or self.store._load_empty:
                raise OSError("Model catalogue storage has no authoritative readback")
            get_internal_store_manager(self.hass).async_invalidate(self.store.key)
        return await self.store.async_load()

    async def _async_reconcile_pending(self) -> bool:
        """Recover an acknowledged generation before another catalogue mutation."""
        payload = self._pending_payload
        if payload is None:
            return True
        actual: object
        if self._stored_payload is payload:
            actual = payload
        else:
            try:
                actual = await self._async_readback()
            except Exception as err:
                log_handled_failure(
                    _LOGGER, "Unable to reconcile the model catalogue", err
                )
                actual = _READBACK_UNAVAILABLE
        if actual == payload:
            active_changed = self.catalog != payload["catalog"]
            if active_changed:
                try:
                    activate_catalog(payload["catalog"])
                except Exception as err:
                    self.last_error = _COMMITTED_MESSAGE
                    self._storage_error_code = mutation_error_code(
                        mark_mutation_failure(err, "committed", recovery_pending=True)
                    )
                    log_handled_failure(_LOGGER, self.last_error, err)
                    return False
            self.catalog = payload["catalog"]
            self.available_catalog = payload["available_catalog"]
            self.incompatible_catalog = payload["incompatible_catalog"]
            self.etag = payload["etag"]
            self.last_checked = payload["last_checked"]
            self.check_outcome = payload["check_outcome"]
            route = payload["affected_route"]
            self._last_check_route = (route[0], route[1]) if route else None
            self._stored_payload = payload
            if active_changed:
                self._sync_model_lifecycles()
        elif actual != self._stored_payload:
            self.last_error = _PENDING_MESSAGE
            return False
        self._pending_payload = None
        self._storage_error_code = None
        self.last_error = None
        self.hass.data.pop(_DATA_PUBLICATION, None)
        return True

    def _sync_model_lifecycles(self) -> None:
        try:
            sync_all_model_lifecycles(self.hass)
        except Exception as err:
            log_handled_failure(
                _LOGGER,
                "Unable to refresh model lifecycle after catalogue publication",
                err,
            )

    async def _save(
        self,
        catalog: dict[str, Any] | None,
        available_catalog: dict[str, Any] | None,
        etag: str | None,
        checked: float,
        incompatible_catalog: dict[str, Any] | None = None,
        *,
        outcome: str | None = None,
        repair: bool = False,
    ) -> None:
        outcome = outcome or self.check_outcome
        payload = {
            "catalog": catalog,
            "available_catalog": available_catalog,
            "etag": etag,
            "last_checked": checked,
            "incompatible_catalog": incompatible_catalog,
            "check_outcome": outcome,
            "affected_route": list(self._last_check_route)
            if outcome == "saved_requests" and self._last_check_route
            else None,
        }
        if catalog is not None:
            payload["active_catalog_fingerprint"] = catalog_activation_fingerprint(
                catalog
            )

        async def write() -> None:
            try:
                if isinstance(self.store, Store) and (
                    self.store._read_only or self.store._load_empty
                ):
                    raise mark_mutation_failure(
                        OSError("Model catalogue storage is read-only"), "rejected"
                    )
                if (
                    repair
                    and isinstance(self.store, PropagatingWriteStore)
                    and self.store.corruption_unavailable
                ):
                    await self.hass.async_add_executor_job(
                        self._write_repaired_store, payload
                    )
                    await self._async_readback()
                else:
                    await self.store.async_save(payload)
            except Exception as err:
                failure = mutation_failure(err)
                if isinstance(err, UnsupportedStorageVersionError) or (
                    failure is not None and failure.outcome == "rejected"
                ):
                    if mutation_failure(err) is None:
                        mark_mutation_failure(err, "rejected")
                    self._storage_error_code = mutation_error_code(err)
                    raise
                actual: object
                try:
                    actual = await self._async_readback()
                except Exception:
                    actual = _READBACK_UNAVAILABLE
                if actual != payload:
                    if actual == self._stored_payload:
                        mark_mutation_failure(err, "rejected")
                    else:
                        self._pending_payload = payload
                        mark_mutation_failure(err, "uncertain", recovery_pending=True)
                    self._storage_error_code = mutation_error_code(err)
                    raise
            self._stored_payload = payload
            self._storage_error_code = None

        task = asyncio.create_task(write())
        cancellation = await async_wait_owned_cleanup(task)
        if cancellation is not None:
            if self._stored_payload is payload:
                # The caller did not reach its in-memory publication step.
                self._pending_payload = payload
            try:
                task.result()
            except Exception as err:
                log_handled_failure(
                    _LOGGER, "Unable to save model data during cancellation", err
                )
            raise cancellation
        task.result()

    async def _record_failed_check(
        self,
        checked: float,
        *,
        transient: bool,
        error: Exception,
        stage: str = "validation",
    ) -> None:
        """Retain active/pending data while remembering when a check failed."""
        self.last_checked = checked
        self.check_outcome = stage
        self._last_check_route = (
            self._affected_route if stage == "saved_requests" else None
        )
        self.last_error = "Model data check failed; the current catalogue was kept."
        active = "downloaded" if self.catalog is not None else "bundled"
        log_handled_failure(
            _LOGGER,
            f"{self.last_error} operation=refresh category={'transient' if transient else 'validation_or_internal'} stage={stage} active={active}"
            + (
                f" http_status={error.status_code}"
                if isinstance(error, _CatalogHTTPError)
                else ""
            ),
            error,
            level=logging.DEBUG if transient else logging.WARNING,
        )
        if stage == "persistence":
            self.last_checked = 0.0
            self.last_error = (
                _PENDING_MESSAGE
                if self._pending_payload is not None
                else _CHECK_MESSAGES[stage]
            )
            return
        try:
            await self._save(
                self.catalog,
                self.available_catalog,
                self.etag,
                checked,
                self.incompatible_catalog,
            )
        except Exception as err:
            self.last_checked = 0.0
            log_handled_failure(
                _LOGGER, "Unable to persist model catalogue check time", err
            )
            if self._pending_payload is not None:
                self.last_error = _PENDING_MESSAGE
            elif self._storage_error_code:
                self.last_error = _STORAGE_MESSAGE

    def _capture_saved_connections(
        self, *, snapshot_options: bool = True
    ) -> _SavedInventory:
        # Publication needs owned snapshots across awaits. Synchronous startup
        # only reads HA's mappings, including potentially damaged legacy options.
        connections = []
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            assistants = tuple(
                _SavedAssistant(
                    subentry,
                    subentry.data,
                    MappingProxyType(deepcopy(dict(subentry.data)))
                    if snapshot_options
                    else subentry.data,
                )
                for subentry in entry.subentries.values()
                if subentry.subentry_type in {"conversation", "ai_task_data"}
            )
            if assistants:
                source = getattr(entry, "data", None)
                entry_data = source or {}
                if snapshot_options:
                    entry_data = MappingProxyType(deepcopy(dict(entry_data)))
                connections.append(
                    _SavedConnection(
                        entry,
                        source,
                        entry_data,
                        getattr(entry, "runtime_data", None),
                        effective_api_provider(
                            entry_data.get("api_provider"), entry_data.get("base_url")
                        ),
                        assistants,
                    )
                )
        return tuple(connections)

    async def _capture_saved_rules(self, inventory: _SavedInventory) -> _SavedInventory:
        connections = []
        for connection in inventory:
            assistants = []
            for assistant in connection.assistants:
                if assistant.subentry.subentry_type == "conversation":
                    key = (connection.entry.entry_id, assistant.subentry.subentry_id)
                    try:
                        owner = await async_get_request_rules(self.hass, *key)
                    except Exception:
                        self._affected_route = (key[1], None)
                        raise
                    # A save can start as discovery gives up its maintenance lease.
                    # Use the Rule lock only to take a settled snapshot, with no
                    # lease or other manager lock acquired while holding it.
                    if isinstance(owner, RequestRules):
                        async with owner._lock:
                            if not owner.initialized:
                                raise ValueError(
                                    "Request Rules changed during discovery"
                                )
                            snapshot = owner.snapshot()
                    else:
                        snapshot = owner.snapshot()
                    assistant = replace(
                        assistant,
                        rules=_SavedRules(
                            owner,
                            snapshot.get("revision"),
                            tuple(
                                MappingProxyType(deepcopy(rule))
                                for rule in snapshot["rules"]
                            ),
                            self.hass.data.get(_RULE_MANAGERS, {}).get(key) is owner,
                        ),
                    )
                assistants.append(assistant)
            connections.append(replace(connection, assistants=tuple(assistants)))
        return tuple(connections)

    def _inventory_is_current(self, inventory: _SavedInventory) -> bool:
        entries = {
            (entry.entry_id, subentry.subentry_id): (entry, subentry)
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            for subentry in entry.subentries.values()
            if subentry.subentry_type in {"conversation", "ai_task_data"}
        }
        managers = self.hass.data.get(_RULE_MANAGERS, {})
        for connection in inventory:
            entry = connection.entry
            source = getattr(entry, "data", None)
            if (
                source is not connection.source
                or (source or {}) != connection.entry_data
                or getattr(entry, "runtime_data", None) is not connection.client
            ):
                return False
            for assistant in connection.assistants:
                subentry = assistant.subentry
                key = (entry.entry_id, subentry.subentry_id)
                current_entry, current_subentry = entries.pop(key, (None, None))
                if (
                    current_entry is not entry
                    or current_subentry is not subentry
                    or subentry.data is not assistant.source
                    or subentry.data != assistant.options
                ):
                    return False
                if (rules := assistant.rules) is not None:
                    current_owner = managers.get(key)
                    if (
                        rules.registered or current_owner is not None
                    ) and current_owner is not rules.owner:
                        return False
                    if rules.revision is not None:
                        if (
                            not rules.owner.initialized
                            or rules.owner._lock.locked()
                            or rules.owner.revision() != rules.revision
                        ):
                            return False
                    elif tuple(rules.owner.snapshot()["rules"]) != rules.rules:
                        return False
        return not entries

    def _validate_candidate_request(
        self,
        options: Mapping[str, Any],
        connection: _SavedConnection,
        metadata: Mapping[str, Any],
        *,
        previous_route_exists: bool = True,
        restoring_bundled: bool = False,
    ) -> None:
        from .request import capability_model_identity, validate_runtime_readiness

        current = (
            catalog_model_metadata(
                self.catalog,
                capability_model_identity(options, connection.entry_data),
                provider=connection.provider,
            )
            if previous_route_exists
            else None
        )
        compare_wire = current is not None and (
            restoring_bundled
            or (current["status"] == "unknown") != (metadata["status"] == "unknown")
        )
        pdf_routes = (
            (False, True)
            if current is not None
            and current != metadata
            and options.get(CONF_API_MODE, DEFAULT_API_MODE) == API_MODE_AUTO
            else (False,)
        )
        for pdf in pdf_routes:
            previous = None
            if current is not None and current != metadata and (pdf or compare_wire):
                # Recovery may repair a previously unusable request.
                with suppress(HomeAssistantError):
                    previous = validate_runtime_readiness(
                        options,
                        connection.entry_data,
                        model_capabilities=current,
                        client=connection.client,
                        responses_required=pdf,
                    )
            if pdf and previous is None:
                continue
            updated = validate_runtime_readiness(
                options,
                connection.entry_data,
                model_capabilities=metadata,
                client=connection.client,
                previous_model_capabilities=current,
                responses_required=pdf,
            )
            if (
                compare_wire
                and previous is not None
                and _saved_wire_route_changed(previous, updated)
            ):
                raise ValueError(
                    "Model data changes a previously usable API or output-token parameter"
                )

    def _candidate_preserves_saved_defaults(
        self, candidate: dict[str, Any], inventory: _SavedInventory
    ) -> bool:
        """Reject invalid base routes before any Request Rules storage reads."""
        from .request import capability_model_identity

        for connection in inventory:
            entry_data = connection.entry_data
            provider = connection.provider
            for assistant in connection.assistants:
                options = assistant.options
                model = capability_model_identity(options, entry_data)
                metadata = catalog_model_metadata(candidate, model, provider=provider)
                try:
                    if assistant.subentry.subentry_type == "conversation":
                        self._validate_candidate_request(
                            options,
                            connection,
                            metadata,
                            restoring_bundled=candidate is BUNDLED_CATALOG,
                        )
                    elif not self._candidate_preserves_task_capabilities(
                        options,
                        connection,
                        catalog_model_metadata(self.catalog, model, provider=provider),
                        metadata,
                        restoring_bundled=candidate is BUNDLED_CATALOG,
                    ):
                        self._affected_route = (assistant.subentry.subentry_id, None)
                        return False
                except Exception:
                    self._affected_route = (assistant.subentry.subentry_id, None)
                    return False
        return True

    @staticmethod
    def _candidate_preserves_task_capabilities(
        options: Mapping[str, Any],
        connection: _SavedConnection,
        active: Mapping[str, Any],
        candidate: Mapping[str, Any],
        *,
        restoring_bundled: bool = False,
    ) -> bool:
        """Protect caller-supplied tools and structures on configured task agents."""
        from .request import build_provider_request_snapshot

        compare_wire = restoring_bundled or (active["status"] == "unknown") != (
            candidate["status"] == "unknown"
        )

        def snapshot(metadata: Mapping[str, Any], tools: bool, pdf: bool):
            return build_provider_request_snapshot(
                options,
                connection.entry_data,
                tools_required=tools,
                model_capabilities=metadata,
                responses_required=pdf,
                client=connection.client,
            )

        # The default text route must work even when repairing an unusable
        # configuration. Keep every additional route that already works.
        text_request = snapshot(candidate, False, False)
        pdf_routes = (
            (False, True)
            if options.get(CONF_API_MODE, DEFAULT_API_MODE) == API_MODE_AUTO
            else (False,)
        )
        for pdf in pdf_routes:
            for tools in (False, True):
                try:
                    previous = snapshot(active, tools, pdf)
                except HomeAssistantError:
                    continue
                updated = (
                    snapshot(candidate, tools, pdf) if tools or pdf else text_request
                )
                if compare_wire and _saved_wire_route_changed(previous, updated):
                    return False
                if previous.structured_outputs and not updated.structured_outputs:
                    return False
                if (
                    tools
                    and updated.tool_limit is not None
                    and (
                        previous.tool_limit is None
                        or updated.tool_limit < previous.tool_limit
                    )
                ):
                    return False
        return True

    async def _candidate_inventory(
        self, candidate: dict[str, Any], *, reset: bool = False
    ) -> _SavedInventory | None:
        inventory = self._capture_saved_connections()
        if reset and self._bundled_reset_invalidates_saved_defaults(inventory):
            return None
        if not self._candidate_preserves_saved_defaults(candidate, inventory):
            return None
        return await self._capture_saved_rules(inventory)

    async def _candidate_preserves_saved_requests(
        self, candidate: dict[str, Any], inventory: _SavedInventory | None = None
    ) -> bool:
        """Check concrete saved agent and routing choices from one inventory."""
        from .request import capability_model_identity, validate_runtime_readiness

        if inventory is None:
            inventory = await self._candidate_inventory(candidate)
            if inventory is None:
                return False

        for connection in inventory:
            entry_data = connection.entry_data
            client = connection.client
            provider = connection.provider
            for assistant in connection.assistants:
                options = assistant.options
                if assistant.rules is None:
                    continue
                saved_rules = assistant.rules.rules
                inherited_efforts = set()
                effort_only_routes: set[str] = set()
                configured_effort = options.get(CONF_REASONING_EFFORT)
                if isinstance(configured_effort, str) and configured_effort:
                    inherited_efforts.add(configured_effort)
                for saved_rule in saved_rules:
                    saved_action = saved_rule.get("action", {})
                    saved_effort = saved_action.get("reasoning_effort")
                    if (
                        saved_rule.get("enabled", True)
                        and saved_rule.get("action_type") == "model_routing"
                        and not request_rule_repair(saved_rule)
                        and not saved_action.get("reset")
                        and isinstance(saved_effort, str)
                        and saved_effort
                    ):
                        if saved_action.get("scope", "conversation") == "conversation":
                            inherited_efforts.add(saved_effort)
                        if not (
                            saved_action.get("model") or saved_action.get("azure_model")
                        ):
                            effort_only_routes.add(saved_effort)
                for rule in saved_rules:
                    if (
                        not rule.get("enabled", True)
                        or rule.get("action_type") != "model_routing"
                        or request_rule_repair(rule)
                    ):
                        continue
                    action = rule.get("action", {})
                    if action.get("reset"):
                        continue
                    routed_model = action.get("model")
                    routed_effort = action.get("reasoning_effort")
                    routed_binding = action.get("azure_model")
                    fixed_route = bool(routed_model or routed_binding)
                    if not (fixed_route or routed_effort):
                        continue
                    try:
                        previous_route_exists = True
                        if routed_model and provider == "azure" and not routed_binding:
                            try:
                                routed_model_override(
                                    options,
                                    routed_model,
                                    None,
                                    entry_data,
                                    model_is_known=catalog_model_metadata(
                                        self.catalog, routed_model, provider=provider
                                    )["status"]
                                    != "unknown",
                                )
                            except HomeAssistantError:
                                # Recognition can repair a formerly unresolved Azure route.
                                previous_route_exists = False
                        effective = {
                            **options,
                            **routed_model_override(
                                options,
                                routed_model,
                                routed_binding,
                                entry_data,
                                model_is_known=(
                                    catalog_model_metadata(
                                        candidate, routed_model, provider=provider
                                    )["status"]
                                    != "unknown"
                                    if routed_model
                                    else None
                                ),
                            ),
                        }
                        if routed_effort:
                            effective[CONF_REASONING_EFFORT] = routed_effort
                        routed_metadata = catalog_model_metadata(
                            candidate,
                            capability_model_identity(effective, entry_data),
                            provider=provider,
                        )
                        possible_efforts = set()
                        if not routed_effort:
                            possible_efforts.update(inherited_efforts)
                        if fixed_route and action.get("scope") == "conversation":
                            # A saved conversation route can affect later turns.
                            possible_efforts.update(effort_only_routes)
                        if routed_effort and not fixed_route:
                            # Protect the default only if it could use this effort.
                            # Other fixed models are checked with their own identity.
                            possible_efforts.add(routed_effort)
                        if possible_efforts and previous_route_exists:
                            current_metadata = catalog_model_metadata(
                                self.catalog,
                                capability_model_identity(effective, entry_data),
                                provider=provider,
                            )
                            for inherited_effort in possible_efforts:
                                if (
                                    not current_metadata["reasoning"]["supported"]
                                    or inherited_effort
                                    not in current_metadata["reasoning"]["efforts"]
                                ):
                                    continue
                                inherited_options = {
                                    **effective,
                                    CONF_REASONING_EFFORT: inherited_effort,
                                }
                                try:
                                    validate_runtime_readiness(
                                        inherited_options,
                                        entry_data,
                                        model_capabilities=current_metadata,
                                        client=client,
                                    )
                                except HomeAssistantError:
                                    continue  # This combination was already unusable.
                                if (
                                    not routed_metadata["reasoning"]["supported"]
                                    or inherited_effort
                                    not in routed_metadata["reasoning"]["efforts"]
                                ):
                                    raise ValueError(
                                        "Saved routed reasoning effort is unsupported"
                                    )
                                self._validate_candidate_request(
                                    inherited_options,
                                    connection,
                                    routed_metadata,
                                    restoring_bundled=candidate is BUNDLED_CATALOG,
                                )
                            if not fixed_route:
                                continue
                        # Explicit Rule efforts are validated at execution; the
                        # request builder may omit stale agent-only preferences.
                        if routed_effort and (
                            not routed_metadata["reasoning"]["supported"]
                            or routed_effort
                            not in routed_metadata["reasoning"]["efforts"]
                        ):
                            raise ValueError(
                                "Saved routed reasoning effort is unsupported"
                            )
                        self._validate_candidate_request(
                            effective,
                            connection,
                            routed_metadata,
                            previous_route_exists=previous_route_exists,
                            restoring_bundled=candidate is BUNDLED_CATALOG,
                        )
                    except Exception:
                        self._affected_route = (
                            assistant.subentry.subentry_id,
                            rule.get("id"),
                        )
                        return False
        return True

    async def async_check(self, *, force: bool = False) -> dict[str, Any]:
        """Check trusted catalogue data without changing the active catalogue."""
        async with self._lock:
            if not await self._async_reconcile_pending():
                return self.status()
            now = time.time()
            if (
                not force
                and self.last_checked > 0
                and 0 <= now - self.last_checked < UPDATE_INTERVAL
            ):
                return self.status()
            stage = "download"
            active = self.catalog or BUNDLED_CATALOG
            newest = self.available_catalog or active
            self._storage_error_code = None
            self._affected_route = None
            try:
                headers = {"If-None-Match": self.etag} if self.etag else {}
                async with asyncio.timeout(15):
                    async with async_get_clientsession(self.hass).get(
                        CATALOG_URL,
                        headers=headers,
                        allow_redirects=False,
                    ) as response:
                        if response.status == 304:
                            if not self.etag:
                                raise ValueError("Unsolicited not-modified response")
                            stage = "persistence"
                            await self._save(
                                self.catalog,
                                self.available_catalog,
                                self.etag,
                                now,
                                self.incompatible_catalog,
                                outcome="success",
                            )
                            self.check_outcome = "success"
                            self._last_check_route = None
                            self.last_checked = now
                            self.last_error = None
                            return self.status()
                        if response.status == 429 or response.status >= 500:
                            raise _TransientCatalogUpdateError(response.status)
                        if response.status != 200:
                            raise _CatalogHTTPError(response.status)
                        raw = bytearray()
                        async for chunk in response.content.iter_chunked(16384):
                            raw.extend(chunk)
                            if len(raw) > MAX_CATALOG_BYTES:
                                stage = "validation"
                                raise ValueError("Catalogue download too large")
                        stage = "validation"
                        candidate = parse_catalog(bytes(raw))
                        etag = _validated_etag(response.headers.get("ETag"))

                if candidate["catalog_version"] < newest["catalog_version"]:
                    raise ValueError(
                        "Catalogue version is older than active or staged data"
                    )
                if (
                    candidate["catalog_version"] == newest["catalog_version"]
                    and candidate != newest
                ):
                    raise ValueError("Changed catalogue must increment catalog_version")
                available = None
                if candidate["catalog_version"] > active["catalog_version"]:
                    validate_catalog_transition(self.catalog, candidate)
                    stage = "saved_requests"
                    if not await self._candidate_preserves_saved_requests(candidate):
                        raise ValueError("Catalogue update invalidates saved requests")
                    available = candidate

                stage = "persistence"
                await self._save(self.catalog, available, etag, now, outcome="success")
                self.check_outcome = "success"
                self._last_check_route = None
                self.available_catalog = available
                self.etag = etag
                self.last_checked = now
                self.last_error = None
                self.incompatible_catalog = None
            except IncompatibleCatalogError as exc:
                if exc.catalog_version <= newest["catalog_version"]:
                    await self._record_failed_check(
                        now,
                        transient=False,
                        error=ValueError(
                            "Incompatible catalogue version is no newer than active or staged data"
                        ),
                    )
                    return self.status()
                _LOGGER.info(
                    "New model catalogue requires a newer integration version; the current catalogue remains active"
                )
                incompatible = {
                    "schema_version": exc.schema_version,
                    "catalog_version": exc.catalog_version,
                    "minimum_eoai_version": exc.minimum_eoai_version,
                }
                storage_error = None
                try:
                    await self._save(
                        self.catalog,
                        self.available_catalog,
                        None,
                        now,
                        incompatible,
                        outcome="incompatible",
                    )
                except Exception as err:
                    log_handled_failure(
                        _LOGGER, "Unable to persist incompatible catalogue status", err
                    )
                    storage_error = (
                        _PENDING_MESSAGE
                        if self._pending_payload is not None
                        else "Unable to save incompatible model data status."
                    )
                self.etag = None
                self.last_checked = now if storage_error is None else 0.0
                self.last_error = storage_error
                self.incompatible_catalog = incompatible
                self.check_outcome = "incompatible"
                self._last_check_route = None
            except (ClientError, TimeoutError, _TransientCatalogUpdateError) as err:
                await self._record_failed_check(
                    now, transient=True, error=err, stage=stage
                )
            except Exception as err:
                await self._record_failed_check(
                    now, transient=False, error=err, stage=stage
                )
            return self.status()

    async def async_update(self, *, force: bool = False) -> dict[str, Any]:
        """Compatibility alias for the former update action; now check-only."""
        return await self.async_check(force=force)

    async def _async_publish(
        self,
        catalog: dict[str, Any] | None,
        available: dict[str, Any] | None,
        etag: str | None,
        inventory: _SavedInventory | None,
        *,
        repair: bool = False,
    ) -> None:
        """Complete the durable save and live publication under the caller's lock."""

        async def publish() -> None:
            # Repairing an already active bundled generation changes storage only.
            # Otherwise task creation can yield between validation and admission.
            if inventory is not None and not self._inventory_is_current(inventory):
                raise ValueError(
                    "Saved configuration changed during catalogue validation"
                )
            for connection in inventory or ():
                require_provider_restore_complete(self.hass, connection.entry.entry_id)
                for assistant in connection.assistants:
                    get_agent_maintenance_gate(
                        self.hass,
                        connection.entry.entry_id,
                        assistant.subentry.subentry_id,
                    ).require_idle()
            self.hass.data[_DATA_PUBLICATION] = True
            try:
                await self._save(
                    catalog,
                    available,
                    etag,
                    self.last_checked,
                    self.incompatible_catalog,
                    repair=repair,
                )
                try:
                    activate_catalog(catalog)
                except Exception as err:
                    if isinstance(self._stored_payload, dict):
                        self._pending_payload = self._stored_payload
                    self._storage_error_code = mutation_error_code(
                        mark_mutation_failure(err, "committed", recovery_pending=True)
                    )
                    raise
                self.catalog = catalog
                self.available_catalog = available
                self.etag = etag
                self.last_error = None
            finally:
                if self._pending_payload is None:
                    self.hass.data.pop(_DATA_PUBLICATION, None)
            self._sync_model_lifecycles()

        task = asyncio.create_task(publish())
        cancellation = await async_wait_owned_cleanup(task)
        try:
            task.result()
        except Exception as err:
            if cancellation is None:
                raise
            log_handled_failure(
                _LOGGER, "Unable to publish model catalogue during cancellation", err
            )
        if cancellation is not None:
            raise cancellation

    async def async_apply_update(self) -> dict[str, Any]:
        """Activate the most recently checked newer catalogue."""
        async with self._lock:
            was_pending = self._pending_payload is not None
            if not await self._async_reconcile_pending():
                return self.status()
            self._storage_error_code = None
            self._affected_route = None
            candidate = self.available_catalog
            if candidate is None:
                if not was_pending:
                    self.last_error = "No model data update is available."
                return self.status()
            try:
                validate_catalog_transition(self.catalog, candidate)
                inventory = await self._candidate_inventory(candidate)
                if (
                    inventory is None
                    or not await self._candidate_preserves_saved_requests(
                        candidate, inventory
                    )
                ):
                    self.last_error = (
                        "Model data update conflicts with saved settings or Request Rules."
                        + self._route_description(self._affected_route)
                    )
                    return self.status()
                await self._async_publish(candidate, None, self.etag, inventory)
            except Exception as err:
                self.last_error = (
                    _COMMITTED_MESSAGE
                    if (failure := mutation_failure(err))
                    and failure.outcome == "committed"
                    else _PENDING_MESSAGE
                    if self._pending_payload is not None
                    else _STORAGE_MESSAGE
                    if self._storage_error_code
                    else "Model data update could not be applied; the current catalogue was kept."
                )
                log_handled_failure(_LOGGER, self.last_error + " operation=apply", err)
                return self.status()
            return self.status()

    def _bundled_reset_invalidates_saved_defaults(
        self, inventory: _SavedInventory
    ) -> bool:
        if self.catalog is None:
            return False
        from .request import capability_model_identity

        for connection in inventory:
            for assistant in connection.assistants:
                configured_model = capability_model_identity(
                    assistant.options, connection.entry_data
                )
                configured_effort = assistant.options.get(CONF_REASONING_EFFORT)
                metadata = catalog_model_metadata(
                    None, configured_model, provider=connection.provider
                )
                bundled_config_efforts = metadata["reasoning"]["efforts"]
                # A legacy value omitted by both request builders is inactive.
                # Still protect reasoning that the active catalogue actually uses.
                current_metadata = catalog_model_metadata(
                    self.catalog, configured_model, provider=connection.provider
                )
                if (
                    isinstance(configured_effort, str)
                    and configured_effort
                    and (
                        metadata["reasoning"]["supported"]
                        or current_metadata["reasoning"]["supported"]
                    )
                    and (
                        not metadata["reasoning"]["supported"]
                        or configured_effort not in bundled_config_efforts
                    )
                ):
                    self._affected_route = (assistant.subentry.subentry_id, None)
                    return True
        return False

    async def _bundled_reset_would_invalidate_saved_reasoning(
        self, inventory: _SavedInventory | None = None
    ) -> bool:
        """Check durable Rule choices before narrowing to bundled data."""
        if self.catalog is None:
            return False
        from .request import capability_model_identity

        if inventory is None:
            inventory = self._capture_saved_connections()
            if self._bundled_reset_invalidates_saved_defaults(inventory):
                return True
            inventory = await self._capture_saved_rules(inventory)
        bundled_efforts = set(catalog_reasoning_efforts(None))
        for connection in inventory:
            entry_data = connection.entry_data
            provider = connection.provider
            for assistant in connection.assistants:
                if assistant.rules is None:
                    continue
                options = assistant.options
                for rule in assistant.rules.rules:
                    if (
                        not rule.get("enabled", True)
                        or rule.get("action_type") != "model_routing"
                        or request_rule_repair(rule)
                    ):
                        continue
                    action = rule.get("action", {})
                    if action.get("reset"):
                        continue
                    effort = action.get("reasoning_effort")
                    if not isinstance(effort, str) or not effort:
                        continue
                    model = action.get("model")
                    binding = action.get("azure_model")
                    affected = (assistant.subentry.subentry_id, rule.get("id"))
                    if not (model or binding):
                        if effort not in bundled_efforts:
                            self._affected_route = affected
                            return True
                        continue
                    try:
                        effective = {
                            **options,
                            **routed_model_override(
                                options,
                                model,
                                binding,
                                entry_data,
                                model_is_known=(
                                    catalog_model_metadata(
                                        None, model, provider=provider
                                    )["status"]
                                    != "unknown"
                                    if model
                                    else None
                                ),
                            ),
                            CONF_REASONING_EFFORT: effort,
                        }
                    except HomeAssistantError:
                        self._affected_route = affected
                        return True
                    metadata = catalog_model_metadata(
                        None,
                        capability_model_identity(effective, entry_data),
                        provider=provider,
                    )
                    if (
                        not metadata["reasoning"]["supported"]
                        or effort not in metadata["reasoning"]["efforts"]
                    ):
                        self._affected_route = affected
                        return True
        return False

    async def async_reset(self) -> dict[str, Any]:
        """Return to bundled data until a checked update is explicitly applied."""
        async with self._lock:
            pending_reset = (
                self._pending_payload if _DATA_PUBLICATION in self.hass.data else None
            )
            if not await self._async_reconcile_pending():
                return self.status()
            if (
                pending_reset is not None
                and pending_reset is self._stored_payload
                and self.catalog is None
            ):
                return self.status()
            self._storage_error_code = None
            self._affected_route = None
            try:
                if (
                    self.catalog is None
                    and isinstance(self.store, PropagatingWriteStore)
                    and self.store.corruption_unavailable
                ):
                    await self._async_publish(
                        None,
                        self.available_catalog,
                        self.etag if self.available_catalog is not None else None,
                        None,
                        repair=True,
                    )
                    return self.status()
                inventory = await self._candidate_inventory(BUNDLED_CATALOG, reset=True)
                if (
                    inventory is None
                    or await self._bundled_reset_would_invalidate_saved_reasoning(
                        inventory
                    )
                    or not await self._candidate_preserves_saved_requests(
                        BUNDLED_CATALOG, inventory
                    )
                ):
                    self.last_error = (
                        "Model data reset was blocked because saved configuration or "
                        "Request Rules are incompatible with bundled data."
                        + self._route_description(self._affected_route)
                    )
                    return self.status()

                available = self.available_catalog
                if (
                    available is None
                    and self.catalog is not None
                    and self.catalog["catalog_version"]
                    > BUNDLED_CATALOG["catalog_version"]
                ):
                    available = self.catalog
                if (
                    available is not None
                    and available["catalog_version"]
                    <= BUNDLED_CATALOG["catalog_version"]
                ):
                    available = None
                etag = self.etag if available is not None else None
                await self._async_publish(None, available, etag, inventory)
            except Exception as err:
                self.last_error = (
                    _COMMITTED_MESSAGE
                    if (failure := mutation_failure(err))
                    and failure.outcome == "committed"
                    else _PENDING_MESSAGE
                    if self._pending_payload is not None
                    else _STORAGE_MESSAGE
                    if self._storage_error_code
                    else "Model data reset failed; the current catalogue was kept."
                )
                log_handled_failure(_LOGGER, self.last_error + " operation=reset", err)
                return self.status()
            return self.status()


@ha_websocket_command(
    {
        vol.Required("type"): WS_CATALOG,
        vol.Optional("action", default="lookup"): vol.In(
            ("status", "lookup", "check", "update", "apply", "reset")
        ),
        vol.Optional("model", default=""): vol.All(str, vol.Length(max=128)),
        vol.Optional("provider"): vol.In(["openai", "azure"]),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_catalog(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Expose the same capability data used by request validation."""
    manager: ModelCatalogManager = hass.data[DATA_MANAGER]
    if msg["action"] == "status":
        connection.send_result(msg["id"], manager.status())
        return
    if msg["action"] in {"check", "update"}:
        status = await manager.async_check(force=True)
        if status["last_error"]:
            connection.send_error(
                msg["id"],
                status.get("storage_error_code", "model_catalog_check_failed"),
                status["last_error"]
                if status.get("storage_error_code")
                else status.get("last_check_error") or status["last_error"],
            )
            return
    elif msg["action"] == "apply":
        status = await manager.async_apply_update()
        if status["last_error"]:
            connection.send_error(
                msg["id"],
                status.get("storage_error_code", "model_catalog_apply_failed"),
                status["last_error"],
            )
            return
    elif msg["action"] == "reset":
        status = await manager.async_reset()
        if status["last_error"]:
            connection.send_error(
                msg["id"],
                status.get("storage_error_code", "model_catalog_reset_failed"),
                status["last_error"],
            )
            return

    metadata = model_metadata(msg["model"], provider=msg.get("provider"))
    capabilities = frontend_capabilities(msg["model"], metadata=metadata)
    connection.send_result(
        msg["id"],
        {
            **manager.status(),
            "model_capabilities": capabilities,
            "model_metadata": metadata,
            "catalog_models": catalog_picker_models(manager.catalog, msg["model"]),
            "reasoning_effort_options": metadata["reasoning"]["efforts"]
            if msg["model"]
            else all_reasoning_efforts(),
        },
    )


async def async_setup_model_catalog(hass: HomeAssistant) -> None:
    """One manager and timer per HA installation, shared by all agent entries."""
    if DATA_MANAGER in hass.data:
        return
    async with hass.data.setdefault(_DATA_SETUP_LOCK, asyncio.Lock()):
        if DATA_MANAGER in hass.data:
            return
        manager = ModelCatalogManager(hass)

        @callback
        def stop(_event: Any) -> None:
            async_stop_model_catalog_refresh(hass)
            activate_catalog(None)

        cancel_stop = None
        try:
            await manager.async_load()
            cancel_stop = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)
            hass.data[DATA_MANAGER] = manager
            async_start_model_catalog_refresh(hass)
            websocket_api.async_register_command(hass, websocket_catalog)
        except BaseException:
            hass.data.pop(DATA_MANAGER, None)
            async_stop_model_catalog_refresh(hass)
            if cancel_stop is not None:
                cancel_stop()
            activate_catalog(None)
            raise


@callback
def async_start_model_catalog_refresh(hass: HomeAssistant) -> None:
    """Resume the existing catalogue's hourly refresh after provider re-addition."""
    manager = hass.data.get(DATA_MANAGER)
    if manager is None or _DATA_REFRESH in hass.data:
        return
    token = object()

    async def check(_now: Any) -> None:
        owner = hass.data.get(_DATA_REFRESH)
        if owner is not None and owner[0] is token:
            manager._sync_model_lifecycles()
            await manager.async_check()

    cancel = async_track_time_interval(hass, check, timedelta(hours=1))
    hass.data[_DATA_REFRESH] = (token, cancel)


@callback
def async_stop_model_catalog_refresh(hass: HomeAssistant) -> None:
    """Stop periodic refresh while keeping the manager available for the UI."""
    if (owner := hass.data.pop(_DATA_REFRESH, None)) is not None:
        owner[1]()
