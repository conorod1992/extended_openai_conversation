"""Automatic, expiring temporary context for conversation agents."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
from typing import Any, cast
import unicodedata
from uuid import uuid4

from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .exceptions import DuplicateMemoryEdit
from .function_tool_policy import (
    runtime_function_tool_name,
    runtime_function_tool_names,
)
from .memory_tool_arguments import nullable_memory_tool_arguments
from .model_search_hardening import _require_nonblank_query
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .record_timestamps import parse_datetime, stored_timestamp_instant
from .retrieval_text import bounded_phrase, word_tokens
from .scope import SHARED_HOUSEHOLD_SCOPE_ID
from .storage_namespaces import TEMPORARY_MEMORY_PREFIX as STORAGE_KEY_PREFIX
from .strict_store import PropagatingWriteStore, async_storage_lock

_LOGGER = logging.getLogger(__name__)
_ACTIVE_OWNER_SCOPE_ID: ContextVar[str | None] = ContextVar(
    "extended_openai_temporary_memory_owner_scope_id", default=None
)

STORAGE_VERSION = 2

MAX_ACTIVE_RECORDS = 100
MAX_UNASSIGNED_LEGACY_RECORDS = 100  # Ceiling used by the pre-owner store.
MAX_CONTENT_LENGTH = 500
MAX_CATEGORY_LENGTH = 64
MAX_DELETE_RECORDS = 50
MAX_INJECT_RECORDS = 30
MAX_INJECT_CHARACTERS = 6_000
MAX_TEMPORARY_SEARCH_QUERY = 512
MAX_TEMPORARY_SEARCH_RESULTS = 10
_SEARCH_WORDS = re.compile(r"\w+[+#]*")
# These scripts also commonly omit word separators. CJK is handled by bounded_phrase.
_UNSEGMENTED_WORD = re.compile(r"[\u0e01-\u0eff\u1000-\u109f\u1780-\u17ff]+")

TEMPORARY_MEMORY_TOOL_NAMES = runtime_function_tool_names("temporary_memory")


@dataclass(slots=True, frozen=True)
class TemporaryMemoryRecord:
    """One concise fact that expires automatically."""

    memory_id: str
    scope_id: str
    content: str
    category: str
    source: str
    expires_at: str
    created_at: str
    updated_at: str
    owner_scope_id: str | None = None

    @property
    def is_unassigned_legacy(self) -> bool:
        """Legacy conversation and device IDs carry no retained owner."""
        namespace, _, identity = self.scope_id.partition(":")
        return (
            self.owner_scope_id is None
            and namespace in {"conversation", "device"}
            and bool(identity)
        )


def _edit_identity(record: TemporaryMemoryRecord) -> tuple[Any, ...]:
    return (
        record.owner_scope_id,
        record.scope_id,
        record.content,
        record.category,
        record.source,
        stored_timestamp_instant(record.expires_at),
    )


def temporary_memory_record_counts(
    records: Iterable[TemporaryMemoryRecord],
) -> tuple[int, int]:
    """Count unexpired owned and unassigned legacy records separately."""
    now = dt_util.utcnow()
    active = unassigned = 0
    for record in records:
        if _parse_expiry(record.expires_at) <= now:
            continue
        if record.is_unassigned_legacy:
            unassigned += 1
        elif _valid_owner_scope_id(record.owner_scope_id) is not None:
            active += 1
    return active, unassigned


class _InvalidStoredMetadata(ValueError):
    """Invalid metadata must not trigger lossy startup cleanup."""


class TemporaryMemoryStore(PropagatingWriteStore):
    """Versioned private Home Assistant storage."""

    _null_payload_label = "Temporary Memory"
    needs_format_upgrade = False
    _migration_payload: tuple[dict[str, Any]] | None = None

    async def _async_load_data(self) -> Any:
        self.needs_format_upgrade = False
        try:
            return await super()._async_load_data()
        finally:
            self._migration_payload = None

    async def _async_migrate_func(
        self,
        old_major_version: int,
        old_minor_version: int,
        old_data: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if old_data is None:
            self._raise_null_payload_repair()
        if old_major_version != 1:
            raise NotImplementedError
        # Inspect v1 in place. A manager validates and commits it as v2;
        # a read-only snapshot must leave the old file untouched.
        self.needs_format_upgrade = True
        self._migration_payload = (old_data,)
        return old_data

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        if self._migration_payload is not None and data is self._migration_payload[0]:
            return  # Skip Store's automatic save of the unvalidated v1 payload.
        await super()._async_save_owned(data)
        self.needs_format_upgrade = False


class TemporaryMemory:
    """Concurrency-safe short-lived context store."""

    def __init__(self, store: TemporaryMemoryStore) -> None:
        self._store = store
        self._records: dict[str, TemporaryMemoryRecord] = {}
        self._lock = asyncio.Lock()
        self._initialized = False
        self.expired_pruned = 0
        self.invalid_owners_pruned = 0
        self.overflow_pruned = 0
        self._normalization_pending = False
        self._prune_save_task: asyncio.Task[None] | None = None
        self._committed_state: tuple[dict[str, TemporaryMemoryRecord], int] | None = (
            None
        )

    async def async_prepare_for_deletion(self) -> None:
        """Drain pending prune persistence before the coordinator erases stores.

        Call only after request readers drain under exclusive maintenance.
        This does not flush records or change ordinary unload behavior.
        """
        task = self._prune_save_task
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def async_initialize(self) -> None:
        """Load retryably, then persist canonical ownership and the startup ceiling."""
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_normalize_loaded_records_locked()

    @property
    def initialized(self) -> bool:
        """Return whether the live generation is authoritative."""
        return self._initialized

    async def _async_initialize_locked(self) -> None:
        """Recover authoritative storage before reading or replacing a generation."""
        if self._initialized:
            return
        try:
            data = await self._store.async_load()
            now = dt_util.utcnow()
            had_records = False
            for raw, record, expiry in _decode_stored_records(data):
                had_records = True
                if asdict(record) != raw:
                    self._normalization_pending = True
                if expiry > now:
                    self._records[record.memory_id] = record
                else:
                    self.expired_pruned += 1
            if (
                had_records
                and isinstance(self._store, TemporaryMemoryStore)
                and self._store.needs_format_upgrade
            ):
                self._normalization_pending = True
            self._initialized = True
            if self.expired_pruned:
                await self._async_save_locked(
                    housekeeping=True, reconcile_failure=False
                )
        except BaseException:
            # An acknowledged expiry cleanup already installed its snapshot.
            # A failed initial write can have no snapshot, even on cancellation.
            if self._committed_state is None:
                self._records.clear()
                self.expired_pruned = 0
                self._initialized = False
                self._normalization_pending = False
            raise
        self._remember_committed_state()
        await self._async_normalize_loaded_records_locked()
        _, unassigned = temporary_memory_record_counts(self._records.values())
        if unassigned:
            _LOGGER.warning(
                "Retained %s legacy Temporary Memory record(s) without a verified "
                "owner until their original expiry. They are unavailable to assistants",
                unassigned,
            )

    async def async_expire(self) -> None:
        """Expire persisted records without enabling automatic Temporary Memory."""
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_prune_locked()

    async def async_active(
        self, scope_id: str, owner_scope_id: str | None = None
    ) -> list[TemporaryMemoryRecord]:
        """Return owner-only context; persist expiry pruning off the read path."""
        owner = _resolve_owner_scope_id(owner_scope_id)
        if owner is None:
            return []
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            expired = self._prune_expired_locked()
            result = self._active_snapshot_locked(scope_id, owner)
        if expired:
            self._schedule_pruned_state_save()
        return result

    async def async_active_snapshot(
        self, scope_id: str, owner_scope_id: str | None = None
    ) -> list[TemporaryMemoryRecord]:
        """Return owner-only context without pruning, saving, or changing counters."""
        owner = _resolve_owner_scope_id(owner_scope_id)
        if owner is None:
            return []
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            return self._active_snapshot_locked(scope_id, owner)

    def _active_snapshot_locked(
        self, scope_id: str, owner_scope_id: str | None = None
    ) -> list[TemporaryMemoryRecord]:
        """Select bounded, currently active records while the lock is held."""
        return self.select_active_snapshot(
            self._records.values(), scope_id, owner_scope_id
        )

    @staticmethod
    def select_active_snapshot(
        records: Iterable[TemporaryMemoryRecord],
        scope_id: str,
        owner_scope_id: str | None = None,
    ) -> list[TemporaryMemoryRecord]:
        """Select bounded active records for one scope and optional owner."""
        now = dt_util.utcnow()
        records = [
            record
            for record in records
            if _matches_owner(record, scope_id, owner_scope_id)
            and _parse_expiry(record.expires_at) > now
        ]
        records.sort(
            key=lambda item: (
                stored_timestamp_instant(item.updated_at),
                stored_timestamp_instant(item.expires_at),
            ),
            reverse=True,
        )
        selected: list[TemporaryMemoryRecord] = []
        characters = 0
        for record in records:
            if len(selected) >= MAX_INJECT_RECORDS:
                break
            size = len(record.content)
            if characters + size > MAX_INJECT_CHARACTERS:
                continue
            selected.append(record)
            characters += size
        return selected

    async def async_add(
        self,
        scope_id: str,
        content: str,
        expires_at: str,
        category: str = "general",
        *,
        owner_scope_id: str | None = None,
        source: str = "automatic",
    ) -> dict[str, Any]:
        """Add a fact, coalescing an exact owned active duplicate."""
        if source not in {"automatic", "manual"}:
            raise ValueError("source must be automatic or manual")
        _validate_record_scope_id(scope_id)
        owner_scope_id = _require_owner_scope_id(owner_scope_id)
        content = _clean(content, MAX_CONTENT_LENGTH, "content")
        category = _clean(category, MAX_CATEGORY_LENGTH, "category")
        expiry = _parse_future_expiry(expires_at)
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_prune_locked()
            now = dt_util.utcnow().isoformat()
            matches = [
                record
                for record in self._records.values()
                if _matches_owner(record, scope_id, owner_scope_id)
                and record.content == content
            ]
            exact = [
                record
                for record in matches
                if record.category == category
                and record.source == source
                and _parse_expiry(record.expires_at) == expiry
            ]
            if len(exact) == 1:
                return {
                    "status": "unchanged",
                    "memory": temporary_memory_as_dict(exact[0]),
                }
            if len(matches) > 1:
                raise ValueError(
                    "Multiple matching temporary memories exist; edit the intended record"
                )
            if matches:
                current = matches[0]
                # Explicitly created short-term memories are authoritative.
                # A later proactive model write may coalesce with them, but it
                # must not silently downgrade their provenance or replace the
                # user's chosen category/expiry.
                if current.source == "manual" and source == "automatic":
                    return {
                        "status": "unchanged",
                        "memory": temporary_memory_as_dict(current),
                    }
                updated = TemporaryMemoryRecord(
                    current.memory_id,
                    current.scope_id,
                    content,
                    category,
                    source,
                    expiry.isoformat(),
                    current.created_at,
                    now,
                    current.owner_scope_id,
                )
                self._records[current.memory_id] = updated
                await self._async_save_locked()
                return {
                    "status": "updated",
                    "memory": temporary_memory_as_dict(updated),
                }
            owned_count = sum(
                record.owner_scope_id is not None for record in self._records.values()
            )
            if owned_count >= MAX_ACTIVE_RECORDS:
                raise ValueError("temporary memory limit reached")
            record = TemporaryMemoryRecord(
                uuid4().hex,
                scope_id,
                content,
                category,
                source,
                expiry.isoformat(),
                now,
                now,
                owner_scope_id,
            )
            self._records[record.memory_id] = record
            await self._async_save_locked()
            return {"status": "created", "memory": temporary_memory_as_dict(record)}

    async def async_update(
        self,
        scope_id: str,
        memory_id: str,
        content: str | None,
        expires_at: str | None,
        category: str | None,
        *,
        owner_scope_id: str | None = None,
        source: str | None = None,
        expected_revision: str | None = None,
        confirm_duplicate: bool = True,
    ) -> TemporaryMemoryRecord:
        """Update/supersede a temporary fact owned by the current request."""
        if source is not None and source not in {"automatic", "manual"}:
            raise ValueError("source must be automatic or manual")
        owner_scope_id = _require_owner_scope_id(owner_scope_id)
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_prune_locked()
            current = self._owned(scope_id, memory_id, owner_scope_id)
            if (
                expected_revision is not None
                and current.updated_at != expected_revision
            ):
                raise ValueError(
                    "Temporary Memory changed since it was loaded; reopen it before saving"
                )
            new_content = (
                _clean(content, MAX_CONTENT_LENGTH, "content")
                if content is not None
                else current.content
            )
            effective_source = "manual" if source == "manual" else current.source
            new_category = (
                _clean(category, MAX_CATEGORY_LENGTH, "category")
                if category is not None
                else current.category
            )
            new_expiry = current.expires_at
            if expires_at is not None and expires_at != new_expiry:
                parsed_expiry = _parse_expiry(expires_at)
                if parsed_expiry != _parse_expiry(new_expiry):
                    _validate_future_expiry(parsed_expiry)
                    new_expiry = parsed_expiry.isoformat()
            if (
                new_content == current.content
                and new_category == current.category
                and new_expiry == current.expires_at
                and effective_source == current.source
            ):
                return current
            updated = TemporaryMemoryRecord(
                current.memory_id,
                current.scope_id,
                new_content,
                new_category,
                effective_source,
                new_expiry,
                current.created_at,
                dt_util.utcnow().isoformat(),
                current.owner_scope_id,
            )
            if not confirm_duplicate:
                identity = _edit_identity(updated)
                if _edit_identity(current) != identity and any(
                    other.memory_id != memory_id
                    and other.owner_scope_id == owner_scope_id
                    and _edit_identity(other) == identity
                    for other in self._records.values()
                ):
                    raise DuplicateMemoryEdit
            self._records[memory_id] = updated
            await self._async_save_locked()
            return updated

    async def async_delete(
        self,
        scope_id: str,
        memory_ids: list[str],
        *,
        owner_scope_id: str | None = None,
    ) -> int:
        """Delete selected records only from the current scope and optional owner."""
        owner_scope_id = _require_owner_scope_id(owner_scope_id)
        if not memory_ids or len(memory_ids) > MAX_DELETE_RECORDS:
            raise ValueError(f"memory_ids must contain 1 to {MAX_DELETE_RECORDS} IDs")
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            deleted = 0
            now = dt_util.utcnow()
            for memory_id in set(memory_ids):
                record = self._records.get(memory_id)
                if (
                    record is not None
                    and _matches_owner(record, scope_id, owner_scope_id)
                    and _parse_expiry(record.expires_at) > now
                ):
                    del self._records[memory_id]
                    deleted += 1
            if deleted:
                await self._async_save_locked()
            return deleted

    async def async_list(
        self,
        _scope_id: str | None = None,
        owner_scope_id: str | None = None,
    ) -> list[TemporaryMemoryRecord]:
        owner = _require_owner_scope_id(owner_scope_id)
        return await self.async_list_owned(owner)

    async def async_list_all(
        self,
        owner_scope_id: str | None = None,
    ) -> list[TemporaryMemoryRecord]:
        owner = _require_owner_scope_id(owner_scope_id)
        return await self.async_list_owned(owner)

    def stats(self) -> dict[str, int]:
        """Return non-sensitive diagnostics."""
        active, unassigned = temporary_memory_record_counts(self._records.values())
        return {
            "active_temporary_memory_count": active,
            "unassigned_legacy_temporary_memory_count": unassigned,
            "expired_temporary_memories_pruned": self.expired_pruned,
            "invalid_owner_records_pruned": self.invalid_owners_pruned,
            "startup_overflow_records_pruned": self.overflow_pruned,
        }

    def scope_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self._records.values():
            if not record.is_unassigned_legacy:
                counts[record.scope_id] = counts.get(record.scope_id, 0) + 1
        return counts

    async def async_backup_data(self) -> dict[str, Any]:
        """Return active records with their original absolute expiry."""
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_prune_locked()
            return {"records": [asdict(record) for record in self._records.values()]}

    @staticmethod
    def validate_backup_data(data: Any) -> list[TemporaryMemoryRecord]:
        """Validate and drop records that have expired since backup creation."""
        if not isinstance(data, Mapping) or set(data) != {"records"}:
            raise ValueError("temporary memories are incomplete or corrupted")
        raw_records = data["records"]
        if (
            not isinstance(raw_records, list)
            or len(raw_records) > MAX_ACTIVE_RECORDS + MAX_UNASSIGNED_LEGACY_RECORDS
        ):
            raise ValueError("temporary memory count is invalid")
        records: list[TemporaryMemoryRecord] = []
        seen: set[str] = set()
        now = dt_util.utcnow()
        for raw in raw_records:
            if not isinstance(raw, Mapping):
                raise ValueError("temporary memory record must be an object")
            try:
                record = _record_from_storage(raw)
            except TypeError as err:
                raise ValueError("temporary memory record is invalid") from err
            if record.owner_scope_id is not None and not isinstance(
                record.owner_scope_id, str
            ):
                raise ValueError("temporary memory owner must be a string")
            if record.memory_id in seen or (
                record.owner_scope_id is not None
                and (not record.owner_scope_id or len(record.owner_scope_id) > 128)
            ):
                raise ValueError("temporary memory metadata is invalid")
            _clean(record.content, MAX_CONTENT_LENGTH, "content")
            _clean(record.category, MAX_CATEGORY_LENGTH, "category")
            expiry = _parse_expiry(record.expires_at)
            seen.add(record.memory_id)
            if (
                expiry > now
                and (normalized := _normalize_record_owner(record)) is not None
            ):
                records.append(normalized)
        active = sum(not record.is_unassigned_legacy for record in records)
        if (
            active > MAX_ACTIVE_RECORDS
            or len(records) - active > MAX_UNASSIGNED_LEGACY_RECORDS
        ):
            raise ValueError("temporary memory count is invalid")
        return records

    async def async_replace_backup(self, records: list[TemporaryMemoryRecord]) -> None:
        """Replace active temporary memories without changing their expiry."""
        normalized = [
            migrated
            for record in records
            if (migrated := _normalize_record_owner(record)) is not None
        ]
        normalized = _bounded_records(normalized)
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            self._records = {record.memory_id: record for record in normalized}
            await self._async_save_locked()

    def _owned(
        self,
        scope_id: str,
        memory_id: str,
        owner_scope_id: str | None = None,
    ) -> TemporaryMemoryRecord:
        record = self._records.get(memory_id)
        if record is None or not _matches_owner(record, scope_id, owner_scope_id):
            raise ValueError("temporary memory not found")
        return record

    async def _async_prune_locked(self) -> None:
        if self._prune_expired_locked():
            await self._async_save_locked(housekeeping=True)

    async def _async_save_locked(
        self,
        *,
        housekeeping: bool = False,
        reconcile_failure: bool = True,
        on_commit: Callable[[], None] | None = None,
    ) -> None:
        """Settle writes and reload validated records after ambiguous failures."""

        def commit() -> None:
            self._remember_committed_state()
            if on_commit is not None:
                on_commit()

        await _async_settle_transactional_save(
            self._store.async_save(
                {"records": [asdict(record) for record in self._records.values()]}
            ),
            self._restore_committed_state,
            commit,
            self._async_reconcile_failed_save if reconcile_failure else None,
            self._invalidate_after_unreadable_store,
            record_execution=not housekeeping,
            record_failure=not housekeeping,
        )

    async def _async_reconcile_failed_save(self) -> None:
        """Rebuild validated records without starting a second cleanup write."""
        data = await self._store.async_load()
        records: list[TemporaryMemoryRecord] = []
        invalid_owners = 0
        normalized_owners = 0
        for raw, record, _expiry in _decode_stored_records(data):
            normalized = _normalize_record_owner(record)
            if normalized is None:
                invalid_owners += 1
                continue
            normalized_owners += normalized != record or asdict(record) != raw
            records.append(normalized)
        bounded = _bounded_records(records)
        overflow = len(records) - len(bounded)
        self._records = {record.memory_id: record for record in bounded}
        self.expired_pruned = 0
        self.invalid_owners_pruned = invalid_owners
        self.overflow_pruned = overflow
        self._normalization_pending = bool(
            invalid_owners
            or normalized_owners
            or overflow
            or (
                records
                and isinstance(self._store, TemporaryMemoryStore)
                and self._store.needs_format_upgrade
            )
        )
        self._initialized = True
        self._remember_committed_state()

    def _invalidate_after_unreadable_store(self) -> None:
        """Block context reads if persisted temporary memory cannot be validated."""
        self._records.clear()
        self._initialized = False
        self._committed_state = None
        self._normalization_pending = False

    async def _async_normalize_loaded_records_locked(self) -> None:
        """Persist safe owner migration while retaining the pre-save retry state."""
        original = self._records
        normalized: list[TemporaryMemoryRecord] = []
        invalid = 0
        for record in original.values():
            migrated = _normalize_record_owner(record)
            if migrated is None:
                invalid += 1
                continue
            normalized.append(migrated)

        bounded = _bounded_records(normalized)
        overflow = len(normalized) - len(bounded)
        replacement = {record.memory_id: record for record in bounded}
        if replacement == original and not self._normalization_pending:
            return

        def publish_normalization() -> None:
            self._normalization_pending = False
            # Readback has already removed any counted rows from _records.
            self.invalid_owners_pruned += invalid
            self.overflow_pruned += overflow
            if invalid:
                _LOGGER.warning(
                    "Removed %s Temporary Memory record(s) without a valid retained owner",
                    invalid,
                )
            if overflow:
                _LOGGER.warning(
                    "Temporary Memory exceeded its record ceilings at startup; "
                    "removed %s excess record(s)",
                    overflow,
                )

        self._records = replacement
        await self._async_save_locked(
            housekeeping=True, on_commit=publish_normalization
        )

    async def async_add_owned(
        self,
        owner_scope_id: str,
        content: str,
        expires_at: str,
        category: str = "general",
    ) -> dict[str, Any]:
        """Create an explicitly requested fact for a retained Personal/Shared owner."""
        owner = _require_owner_scope_id(owner_scope_id)
        await self.async_initialize()
        return await self.async_add(
            owner, content, expires_at, category, owner_scope_id=owner, source="manual"
        )

    async def async_owned_snapshot(
        self, owner_scope_id: str, memory_id: str
    ) -> TemporaryMemoryRecord | None:
        """Read one unexpired record without pruning or limiting to prompt results."""
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            record = self._records.get(memory_id)
            if record and self._records_for_owner(owner_scope_id, records=[record]):
                return record
            return None

    async def async_list_owned(
        self, owner_scope_id: str
    ) -> list[TemporaryMemoryRecord]:
        await self.async_initialize()
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            await self._async_prune_locked()
            return self._records_for_owner(owner_scope_id)

    async def async_search(
        self, query: object, *, limit: int = 5, owner_scope_id: str | None = None
    ) -> list[TemporaryMemoryRecord]:
        """Find active facts for the verified owner beyond the injection window."""
        owner = _require_owner_scope_id(owner_scope_id)
        validated_query = _require_nonblank_query(
            {"query": query}, max_length=MAX_TEMPORARY_SEARCH_QUERY
        )
        if type(limit) is not int or not 1 <= limit <= MAX_TEMPORARY_SEARCH_RESULTS:
            raise ValueError(f"limit must be 1 to {MAX_TEMPORARY_SEARCH_RESULTS}")
        phrase = " ".join(
            unicodedata.normalize("NFC", validated_query).casefold().split()
        )
        terms = set(word_tokens(phrase, _SEARCH_WORDS))
        if not terms:
            return []
        unsegmented = bool(_UNSEGMENTED_WORD.fullmatch(phrase))
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            records = self._records_for_owner(owner)
        matches = []
        for record in records:
            fields = tuple(
                unicodedata.normalize("NFC", value).casefold()
                for value in (record.content, record.category)
            )
            matched_terms = len(
                terms.intersection(
                    {
                        term
                        for field in fields
                        for term in word_tokens(field, _SEARCH_WORDS)
                    }
                )
            )
            phrase_match = any(
                phrase in field if unsegmented else bounded_phrase(phrase, field)
                for field in fields
            )
            if matched_terms or phrase_match:
                matches.append((phrase_match, matched_terms, record))
        matches.sort(key=lambda result: (result[0], result[1]), reverse=True)
        return [record for _, _, record in matches[:limit]]

    def management_memory_order(self, owner_scope_id: str) -> list[str]:
        """Return the active owner's IDs from the last settled generation."""
        if self._committed_state is None:
            raise RuntimeError("Temporary Memory has no committed state")
        return [
            record.memory_id
            for record in self._records_for_owner(
                owner_scope_id, records=self._committed_state[0].values()
            )
        ]

    async def async_update_owned(
        self,
        owner_scope_id: str,
        memory_id: str,
        content: str | None,
        expires_at: str | None,
        category: str | None,
        *,
        expected_revision: str | None = None,
        confirm_duplicate: bool = True,
    ) -> TemporaryMemoryRecord:
        owner = _require_owner_scope_id(owner_scope_id)
        return await self.async_update(
            owner,
            memory_id,
            content,
            expires_at,
            category,
            owner_scope_id=owner,
            source="manual",
            expected_revision=expected_revision,
            confirm_duplicate=confirm_duplicate,
        )

    async def async_delete_owned(
        self,
        owner_scope_id: str,
        memory_ids: list[str],
    ) -> int:
        owner = _require_owner_scope_id(owner_scope_id)
        return await self.async_delete(owner, memory_ids, owner_scope_id=owner)

    async def async_clear_owned(self, owner_scope_id: str) -> int:
        """Clear one owner's active records in a single storage write."""
        owner = _require_owner_scope_id(owner_scope_id)
        async with async_storage_lock(self, self._lock):
            await self._async_initialize_locked()
            pruned = self._prune_expired_locked()
            owned = [
                memory_id
                for memory_id, record in self._records.items()
                if record.owner_scope_id == owner
            ]
            for memory_id in owned:
                del self._records[memory_id]
            if owned or pruned:
                await self._async_save_locked(housekeeping=not owned)
            return len(owned)

    def owner_counts(self) -> dict[str, int]:
        now = dt_util.utcnow()
        counts: Counter[str] = Counter()
        for record in self._records.values():
            owner = _valid_owner_scope_id(record.owner_scope_id)
            expiry = parse_datetime(record.expires_at)
            if owner is not None and expiry is not None and expiry > now:
                counts[owner] += 1
        return dict(counts)

    def _records_for_owner(
        self,
        owner_scope_id: str,
        *,
        records: Iterable[TemporaryMemoryRecord] | None = None,
    ) -> list[TemporaryMemoryRecord]:
        """Return every active record belonging to an owner without injection limits."""
        owner = _require_owner_scope_id(owner_scope_id)
        now = dt_util.utcnow()
        if records is None:
            records = self._records.values()
        active = [
            record
            for record in records
            if record.owner_scope_id == owner
            and (parse_datetime(record.expires_at) or now) > now
        ]
        active.sort(
            key=lambda record: (
                stored_timestamp_instant(record.expires_at),
                record.memory_id,
            )
        )
        return active

    def _prune_expired_locked(self) -> bool:
        """Remove expired records in RAM; the caller chooses the save boundary."""
        now = dt_util.utcnow()
        expired = [
            memory_id
            for memory_id, record in self._records.items()
            if _parse_expiry(record.expires_at) <= now
        ]
        for memory_id in expired:
            del self._records[memory_id]
        if expired:
            self.expired_pruned += len(expired)
        return bool(expired)

    def _schedule_pruned_state_save(self) -> None:
        """Persist an expiry-only mutation later through the transactional save seam."""
        current = self._prune_save_task
        if current is not None and not current.done():
            return

        async def persist() -> None:
            try:
                async with async_storage_lock(self, self._lock):
                    await self._async_initialize_locked()
                    await self._async_save_locked(housekeeping=True)
            except Exception:
                # Expired records remain invisible by timestamp even if persistence fails;
                # the owner's transactional save restores the last committed state.
                _LOGGER.exception("Unable to persist pruned temporary memories")

        task = asyncio.create_task(
            persist(), name="extended_openai_temporary_memory_expiry_persistence"
        )
        self._prune_save_task = task

        def done(completed: asyncio.Task[None]) -> None:
            if self._prune_save_task is completed:
                self._prune_save_task = None

        task.add_done_callback(done)

    def _remember_committed_state(self) -> None:
        self._committed_state = (dict(self._records), self.expired_pruned)

    def _restore_committed_state(self) -> None:
        if self._committed_state is not None:
            records, expired_pruned = self._committed_state
            self._records = dict(records)
            self.expired_pruned = expired_pruned


def _decode_stored_records(
    data: Any,
) -> Iterator[tuple[Mapping[str, Any], TemporaryMemoryRecord, datetime]]:
    """Validate a saved generation before offering live or preview context."""
    if data is None:
        return
    if not isinstance(data, Mapping):
        raise ValueError("Temporary Memory store has invalid structure")
    if "records" not in data:
        raise StorageRepairRequired("Temporary Memory")
    raw_records = data["records"]
    if not isinstance(raw_records, list):
        raise ValueError("Temporary Memory records have invalid structure")
    seen_ids: set[str] = set()
    for raw in raw_records:
        if not isinstance(raw, Mapping):
            raise StorageRepairRequired("Temporary Memory")
        try:
            record = _record_from_storage(raw)
            if record.memory_id in seen_ids:
                raise _InvalidStoredMetadata("duplicate temporary memory ID")
            expiry = _parse_expiry(record.expires_at)
        except (TypeError, ValueError) as err:
            raise StorageRepairRequired("Temporary Memory") from err
        seen_ids.add(record.memory_id)
        yield raw, record, expiry


def _record_from_storage(raw: Mapping[str, Any]) -> TemporaryMemoryRecord:
    """Load a record while preserving safe compatibility with pre-owner storage."""
    values = dict(raw)
    if "owner_scope_id" not in values:
        scope_id = values.get("scope_id")
        values["owner_scope_id"] = (
            scope_id
            if isinstance(scope_id, str)
            and (scope_id.startswith("user:") or scope_id.startswith("shared:"))
            else None
        )
    record = TemporaryMemoryRecord(**values)
    _validate_record_scope_id(record.scope_id)
    if not all(
        isinstance(value, str)
        for value in (
            record.memory_id,
            record.scope_id,
            record.content,
            record.category,
            record.source,
            record.expires_at,
            record.created_at,
            record.updated_at,
        )
    ):
        raise _InvalidStoredMetadata("temporary memory fields must be strings")
    if (
        not record.memory_id
        or len(record.memory_id) > 128
        or record.source not in {"automatic", "manual"}
    ):
        raise _InvalidStoredMetadata("temporary memory metadata is invalid")
    _parse_expiry(record.expires_at)
    if (
        parse_datetime(record.created_at) is None
        or parse_datetime(record.updated_at) is None
    ):
        raise _InvalidStoredMetadata("temporary memory timestamp is invalid")
    return replace(
        record,
        content=_clean(record.content, MAX_CONTENT_LENGTH, "content"),
        category=_clean(record.category, MAX_CATEGORY_LENGTH, "category"),
    )


def _validate_record_scope_id(value: object) -> None:
    """Accept opaque runtime session identifiers unchanged at every boundary.

    Conversation/continuity identifiers are not bounded owner IDs. Historical
    writes accepted long scopes; imposing an owner-ID limit makes those records
    unrestorable. Backup transport retains its document size/count limits.
    """
    if not isinstance(value, str) or not value:
        raise ValueError(
            "temporary memory metadata is invalid: scope must be a nonempty string"
        )


def _matches_owner(
    record: TemporaryMemoryRecord, _scope_id: str, owner_scope_id: str | None
) -> bool:
    """Continuity is metadata, never authorization for retained data."""
    owner = _valid_owner_scope_id(owner_scope_id)
    return owner is not None and record.owner_scope_id == owner


def _parse_expiry(value: str) -> datetime:
    parsed = parse_datetime(value)
    if parsed is None:
        raise ValueError("expires_at must be an ISO date-time with a timezone")
    if parsed.tzinfo is None:
        raise ValueError("expires_at must include a timezone")
    try:
        return dt_util.as_utc(parsed)
    except OverflowError as err:
        raise ValueError("expires_at must be within the supported date range") from err


def _parse_future_expiry(value: str) -> datetime:
    parsed = _parse_expiry(value)
    _validate_future_expiry(parsed)
    return parsed


def _validate_future_expiry(parsed: datetime) -> None:
    now = dt_util.utcnow()
    if parsed <= now:
        raise ValueError("expires_at must be in the future")
    if parsed > now + timedelta(days=366):
        raise ValueError("temporary memory cannot last longer than one year")


def _clean(value: str, limit: int, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    value = " ".join(value.split()).strip()
    if not value or len(value) > limit:
        raise ValueError(f"{field} must contain 1 to {limit} characters")
    return value


def temporary_memory_as_dict(
    record: TemporaryMemoryRecord, *, include_scope: bool = False
) -> dict[str, str]:
    result = {
        "memory_id": record.memory_id,
        "content": record.content,
        "category": record.category,
        "source": record.source,
        "expires_at": record.expires_at,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
    }
    if include_scope:
        result["scope_id"] = record.scope_id
    return result


TEMPORARY_MEMORY_OPTIONAL_ARGUMENTS = {
    "add": frozenset({"category"}),
    "search": frozenset({"limit"}),
    "update": frozenset({"content", "expires_at", "category", "expected_revision"}),
}


def temporary_memory_tools() -> list[dict[str, Any]]:
    """Return the small model-facing maintenance surface."""
    common = {"type": "temporary_memory"}
    tools = [
        {
            "spec": {
                "name": runtime_function_tool_name("temporary_memory", "search"),
                "description": "Search the current owner's active short-term facts by keywords.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "maxLength": MAX_TEMPORARY_SEARCH_QUERY,
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_TEMPORARY_SEARCH_RESULTS,
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            "function": {**common, "operation": "search"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("temporary_memory", "add"),
                "description": "Silently store a short-lived fact.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "expires_at": {
                            "type": "string",
                            "description": "ISO 8601 with timezone.",
                        },
                        "category": {"type": "string"},
                    },
                    "required": ["content", "expires_at"],
                    "additionalProperties": False,
                },
            },
            "function": {**common, "operation": "add"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("temporary_memory", "update"),
                "description": "Silently update an active temporary memory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "string"},
                        "expected_revision": {
                            "type": "string",
                            "description": "Use the updated_at value from temporary_memory_search when available.",
                        },
                        "content": {"type": "string"},
                        "expires_at": {"type": "string"},
                        "category": {"type": "string"},
                    },
                    "required": ["memory_id"],
                    "additionalProperties": False,
                },
            },
            "function": {**common, "operation": "update"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("temporary_memory", "delete"),
                "description": "Silently delete active temporary memories.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "memory_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                            "maxItems": MAX_DELETE_RECORDS,
                        },
                    },
                    "required": ["memory_ids"],
                    "additionalProperties": False,
                },
            },
            "function": {**common, "operation": "delete"},
        },
    ]
    return nullable_memory_tool_arguments(tools, TEMPORARY_MEMORY_OPTIONAL_ARGUMENTS)


_MANAGERS = f"{DOMAIN}.temporary_memory_managers"


def _temporary_memory_store(
    hass: Any, entry_id: str, subentry_id: str
) -> TemporaryMemoryStore:
    """Build the versioned store adapter without loading or changing manager state."""
    return TemporaryMemoryStore(
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}",
        private=True,
        atomic_writes=True,
        serialize_in_event_loop=False,
    ).bind_agent(entry_id, subentry_id)


def get_loaded_temporary_memory(
    hass: Any, entry_id: str, subentry_id: str
) -> TemporaryMemory | None:
    """Return an already initialized manager without creating runtime state."""
    return cast(
        TemporaryMemory | None,
        hass.data.get(_MANAGERS, {}).get((entry_id, subentry_id)),
    )


async def async_read_temporary_memory_snapshot(
    hass: Any,
    entry_id: str,
    subentry_id: str,
    scope_id: str,
    owner_scope_id: str | None = None,
) -> list[TemporaryMemoryRecord]:
    """Read active stored context without creating, pruning, or saving a manager."""
    owner_scope_id = _resolve_owner_scope_id(owner_scope_id)
    if owner_scope_id is None:
        return []
    data = await _temporary_memory_store(hass, entry_id, subentry_id).async_load()
    now = dt_util.utcnow()
    active = [
        normalized
        for _, record, expiry in _decode_stored_records(data)
        if expiry > now and (normalized := _normalize_record_owner(record)) is not None
    ]
    return TemporaryMemory.select_active_snapshot(
        _bounded_records(active),
        scope_id,
        owner_scope_id,
    )


async def async_get_temporary_memory(
    hass: Any, entry_id: str, subentry_id: str
) -> TemporaryMemory:
    managers = hass.data.setdefault(_MANAGERS, {})
    key = (entry_id, subentry_id)
    if key not in managers:
        managers[key] = TemporaryMemory(
            _temporary_memory_store(hass, entry_id, subentry_id)
        )
    manager = managers[key]
    await manager.async_initialize()
    return cast(TemporaryMemory, manager)


async def async_expire_existing_temporary_memory(
    hass: Any, entry_id: str, subentry_id: str
) -> None:
    """Run startup expiry for an existing store without creating one."""
    manager = get_loaded_temporary_memory(hass, entry_id, subentry_id)
    if manager is None:
        path = hass.config.path(
            ".storage", f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}"
        )
        if not await hass.async_add_executor_job(Path(path).is_file):
            return
        manager = await async_get_temporary_memory(hass, entry_id, subentry_id)
    await manager.async_expire()


def _valid_owner_scope_id(value: object) -> str | None:
    """Return one canonical retained owner, or None when it is not valid."""
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate == SHARED_HOUSEHOLD_SCOPE_ID:
        return candidate
    if candidate.startswith("user:"):
        user_id = candidate[5:]
        if user_id and len(candidate) <= 128:
            return candidate
    return None


def _require_owner_scope_id(value: object = None) -> str:
    """Resolve and validate the retained owner for one operation."""
    valid = _resolve_owner_scope_id(value)
    if valid is None:
        raise ValueError(
            "Temporary Memory requires a resolved Personal or Shared owner"
        )
    return valid


def _owner_from_resolved_scope(scope: object) -> str | None:
    """Translate only the established data-scope contract into a retained owner."""
    if scope is None:
        return None
    scope_type = getattr(scope, "scope_type", None)
    if scope_type == "user":
        user_id = getattr(scope, "user_id", None)
        return _valid_owner_scope_id(f"user:{user_id}") if user_id else None
    if scope_type == "shared":
        return SHARED_HOUSEHOLD_SCOPE_ID
    return None


def _normalize_record_owner(
    record: TemporaryMemoryRecord,
) -> TemporaryMemoryRecord | None:
    """Preserve proven ownership and conservatively migrate canonical legacy data."""
    if record.owner_scope_id is not None:
        owner = _valid_owner_scope_id(record.owner_scope_id)
        if owner is None:
            return None
        return (
            record
            if owner == record.owner_scope_id
            else replace(record, owner_scope_id=owner)
        )

    # A previous release used conversation and device keys without a retained
    # owner. Keep those records isolated for their remaining lifetime.
    if record.is_unassigned_legacy:
        return record

    # A canonical retained scope can establish ownership for other legacy data.
    inferred = _valid_owner_scope_id(record.scope_id)
    if inferred is None:
        return None
    return replace(record, owner_scope_id=inferred)


def _bounded_records(
    records: list[TemporaryMemoryRecord],
) -> list[TemporaryMemoryRecord]:
    """Keep legacy isolation separate from the normal active-memory ceiling."""
    owned = [record for record in records if not record.is_unassigned_legacy]
    unassigned = [record for record in records if record.is_unassigned_legacy]
    discarded: set[str] = set()
    for group, limit in (
        (owned, MAX_ACTIVE_RECORDS),
        (unassigned, MAX_UNASSIGNED_LEGACY_RECORDS),
    ):
        if len(group) > limit:
            oldest = sorted(group, key=_owner_record_sort_key, reverse=True)[limit:]
            discarded.update(record.memory_id for record in oldest)
    return [record for record in records if record.memory_id not in discarded]


def _owner_record_sort_key(
    record: TemporaryMemoryRecord,
) -> tuple[datetime, datetime, datetime, str]:
    """Keep the newest bounded records deterministically during startup recovery."""

    return (
        stored_timestamp_instant(record.updated_at),
        stored_timestamp_instant(record.expires_at),
        stored_timestamp_instant(record.created_at),
        record.memory_id,
    )


def _resolve_owner_scope_id(value: object = None) -> str | None:
    """Resolve an explicit owner or the request-bound owner, failing closed."""
    return _valid_owner_scope_id(
        value if value is not None else _ACTIVE_OWNER_SCOPE_ID.get()
    )
