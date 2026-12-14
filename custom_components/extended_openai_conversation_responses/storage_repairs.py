"""Publish Repairs for confirmed retained-data and restore barriers."""

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
import logging
from typing import Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .operational_errors import log_handled_failure

_LOGGER = logging.getLogger(__name__)
type RepairStore = Literal["archive", "knowledge", "memory", "restore"]
_STORES: dict[RepairStore, str] = {
    "archive": "Conversation Archive",
    "knowledge": "Knowledge Library",
    "memory": "Persistent Memory",
    "restore": "Backup & Restore",
}


def set_storage_repair(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    store: RepairStore,
    required: bool,
) -> None:
    """Reflect a confirmed result for an existing assistant."""
    get_entry = getattr(getattr(hass, "config_entries", None), "async_get_entry", None)
    if not callable(get_entry):
        return
    entry = get_entry(entry_id)
    if (
        not isinstance(entry, ConfigEntry)
        or (subentry := entry.subentries.get(subentry_id)) is None
    ):
        return
    issue_id = f"storage_repair_{store}_{entry_id}_{subentry_id}"
    exists = ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    if exists == required:
        return
    if required:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="assistant_storage_repair",
            translation_placeholders={
                "assistant": subentry.title,
                "store": _STORES[store],
            },
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue_id)


@dataclass(slots=True, repr=False)
class StorageRepairReporter:
    """Keep the latest confirmed result across notification failures."""

    hass: HomeAssistant
    entry_id: str
    subentry_id: str
    kind: RepairStore
    store: Store[dict[str, object]] | None = None
    _pending: bool | None = field(default=None, init=False)

    def report(self, required: bool | None = None) -> None:
        """Retry on reopen. A read-only emergency load cannot prove repair."""
        if required is None:
            required = self._pending
        if required is None or (
            not required and self.store is not None and self.store._load_empty
        ):
            return
        try:
            set_storage_repair(
                self.hass, self.entry_id, self.subentry_id, self.kind, required
            )
        except Exception as err:
            pending = self._pending
            self._pending = required
            if pending is not required:
                # A logging failure must not change the underlying storage outcome.
                with suppress(Exception):
                    log_handled_failure(
                        _LOGGER,
                        f"Unable to update {self.kind.title()} Repairs issue",
                        err,
                    )
        else:
            self._pending = None


def report_storage_repair(storage: object, required: bool | None = None) -> None:
    """Only HA-backed implementations of the storage protocols own issues."""
    reporter = getattr(storage, "repairs", None)
    if isinstance(reporter, StorageRepairReporter):
        reporter.report(required)


def remove_orphaned_assistant_repairs(
    hass: HomeAssistant, known_agents: Mapping[str, set[str]]
) -> None:
    """Finish interrupted issue removal even after the last private file is gone."""
    # The Repairs registry persists independently from EOAI. Compare complete
    # identities without splitting HA identifiers or excluding disabled entries.
    owners = {
        f"{entry.entry_id}_{subentry_id}"
        for entry in hass.config_entries.async_entries(DOMAIN)
        for subentry_id in entry.subentries
    }
    # A deferred deletion still owns its files. In particular, an unreadable
    # journal can block the provider used by the remaining assistants.
    owners.update(
        f"{entry_id}_{subentry_id}"
        for entry_id, identities in known_agents.items()
        for subentry_id in identities
    )
    prefixes = {
        **{f"storage_repair_{kind}_": "assistant_storage_repair" for kind in _STORES},
        "retired_model_": "retired_model",
    }
    for (domain, issue_id), issue in tuple(ir.async_get(hass).issues.items()):
        if domain != DOMAIN or not issue.is_persistent:
            continue
        for prefix, translation_key in prefixes.items():
            if issue.translation_key == translation_key and issue_id.startswith(prefix):
                if issue_id[len(prefix) :] not in owners:
                    ir.async_delete_issue(hass, DOMAIN, issue_id)
                break


def remove_storage_repairs(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Remove all repair entries owned by a deleted assistant."""
    for store in _STORES:
        ir.async_delete_issue(
            hass, DOMAIN, f"storage_repair_{store}_{entry_id}_{subentry_id}"
        )
