"""On-demand local Knowledge Library for conversation agents."""

from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right
from collections.abc import Mapping, Sequence
from contextvars import copy_context
from dataclasses import asdict, dataclass, replace
from functools import partial
from hashlib import sha256
import json
import logging
import re
from typing import Any, Protocol, cast
import unicodedata
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .function_tool_policy import (
    runtime_function_tool_name,
    runtime_function_tool_names,
)
from .operation_settlement import async_settle_owned_operation
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .record_timestamps import parse_datetime, stored_timestamp_instant
from .retrieval_text import (
    _CJK_RUN,
    _LEXICAL_TOKEN,
    _SEA_RUN,
    bounded_phrase,
    cjk_terms,
    has_unspaced_script,
    word_character_projection,
    word_tokens,
)
from .runtime_hardening import MAX_MODEL_TOOL_RESULT_CHARACTERS
from .storage_namespaces import KNOWLEDGE_PREFIX as STORAGE_KEY_PREFIX
from .storage_repairs import StorageRepairReporter, report_storage_repair
from .strict_json import has_surrogate
from .strict_store import PropagatingWriteStore, async_storage_lock

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 2

MAX_SOURCES_PER_AGENT = 500
MAX_SOURCE_ID_LENGTH = 128
MAX_KNOWLEDGE_QUERY_CHARACTERS = 2_048
_MAX_DELETED_CREATION_RECEIPTS = 1_000
MAX_TITLE_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 500
MAX_CONTENT_LENGTH = 100_000
MAX_SEARCH_LIMIT = 10
MAX_CATALOG_LIMIT = 50
DEFAULT_CATALOG_LIMIT = 20
MAX_GET_CHARACTERS = 20_000
DEFAULT_GET_CHARACTERS = 6_000
CHUNK_SIZE = 2_000
CHUNK_OVERLAP = 300
MAX_EXCERPT_CHARACTERS = 2_000

KNOWLEDGE_TOOL_NAMES = runtime_function_tool_names("knowledge")

_SPACE_PATTERN = re.compile(r"\s+")
_PHRASE_TOKEN_PATTERN = re.compile(r"[\w'-]+[+#]*")

# English question scaffolding has little retrieval value in a mixed query.
# Keep negation, control words (on/off), identifiers and all CJK tokens salient.
_SEARCH_FILLER_TERMS = frozenset(
    {
        "a",
        "about",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "been",
        "by",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "or",
        "our",
        "please",
        "that",
        "the",
        "their",
        "there",
        "these",
        "this",
        "those",
        "to",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "you",
        "your",
    }
)
_SEARCH_FILLER_WEIGHT = 0.05


@dataclass(slots=True, frozen=True)
class KnowledgeSource:
    """One deliberately maintained reference source."""

    source_id: str
    title: str
    description: str
    content: str
    created_at: str
    updated_at: str
    enabled: bool = True
    creation_fingerprint: str | None = None


class DuplicateKnowledgeSource(ValueError):
    """A proposed source would duplicate existing Knowledge content."""


@dataclass(slots=True, frozen=True)
class DeletedKnowledgeCreation:
    """A durable acknowledgement of a past create whose source was deleted."""

    source_id: str
    created_at: str


@dataclass(slots=True, frozen=True)
class SearchResult:
    """A bounded relevant excerpt from one source."""

    source_id: str
    title: str
    description: str
    excerpt: str
    score: float
    updated_at: str
    start_character: int = 0


@dataclass(slots=True, frozen=True)
class _Chunk:
    source_id: str
    chunk_id: int
    start: int
    text: str
    normalized_text: str
    tokens: frozenset[str]


@dataclass(slots=True, frozen=True)
class _SourceFeatures:
    title_tokens: frozenset[str]
    description_tokens: frozenset[str]
    metadata_tokens: frozenset[str]
    normalized_title: str
    normalized_description: str
    normalized_metadata: str


# All terms unique to a chunk share its immutable one-element posting.
# Allocate a mutable set only when a second chunk uses the same term.
type _ChunkKey = tuple[str, int]
type _Postings = tuple[_ChunkKey] | set[_ChunkKey]


@dataclass(slots=True)
class _KnowledgeIndex:
    """A privately built index, published on the event loop as one generation."""

    chunks: dict[tuple[str, int], _Chunk]
    source_features: dict[str, _SourceFeatures]
    token_index: dict[str, _Postings]


# One candidate posting per affected chunk, including its metadata. This
# marker never participates in overlap scores or crosses source filters.
_UNSPACED_POSTING = "script:unspaced"


def _indexed_tokens(value: str, exact: set[str] | None = None) -> frozenset[str]:
    tokens = _search_tokens(value, exact)
    if has_unspaced_script(value):
        tokens.add(_UNSPACED_POSTING)
    return frozenset(tokens)


def _index_source(source: KnowledgeSource, index: _KnowledgeIndex) -> None:
    if not source.enabled:
        return
    title_tokens = _indexed_tokens(source.title)
    description_tokens = _indexed_tokens(source.description)
    metadata_tokens = title_tokens | description_tokens
    normalized_title = _normalize(source.title)
    normalized_description = _normalize(source.description)
    index.source_features[source.source_id] = _SourceFeatures(
        title_tokens=title_tokens,
        description_tokens=description_tokens,
        metadata_tokens=metadata_tokens,
        normalized_title=normalized_title,
        normalized_description=normalized_description,
        normalized_metadata=_normalize_catalog(f"{source.title} {source.description}"),
    )
    for chunk_id, (start, text, searchable, phrase_text) in enumerate(
        _searchable_chunks(source.content)
    ):
        tokens = _tokens(searchable)
        if searchable != text:
            # Continuous CJK already indexes real substrings of the source.
            tokens.update(cjk_terms(text))
        chunk = _Chunk(
            source_id=source.source_id,
            chunk_id=chunk_id,
            start=start,
            text=text,
            normalized_text=_normalize(phrase_text),
            tokens=_indexed_tokens(searchable, tokens),
        )
        key = (source.source_id, chunk_id)
        index.chunks[key] = chunk
        single = (key,)
        for token in chunk.tokens | metadata_tokens:
            postings = index.token_index.get(token)
            if postings is None:
                index.token_index[token] = single
            elif isinstance(postings, tuple):
                index.token_index[token] = {postings[0], key}
            else:
                postings.add(key)


def _build_index(sources: tuple[KnowledgeSource, ...]) -> _KnowledgeIndex:
    """Build only worker-owned dictionaries from immutable sources."""
    index = _KnowledgeIndex({}, {}, {})
    for source in sources:
        _index_source(source, index)
    return index


def _load_index(
    raw_sources: list[Any],
) -> tuple[dict[str, KnowledgeSource], _KnowledgeIndex]:
    """Validate persisted sources and build their index outside the event loop."""
    # Check availability before record validation or the capacity cutoff.
    # Guest allowlists use the source ID, so a disabled duplicate must not
    # silently expose an enabled version. Same-availability copies retain the
    # existing first-valid recovery policy for the agent-owned library.
    availability: dict[str, bool | None] = {}
    ambiguous: set[str] = set()
    for raw in raw_sources:
        if not (
            isinstance(raw, Mapping)
            and isinstance(source_id := raw.get("source_id"), str)
            and 0 < len(source_id) <= MAX_SOURCE_ID_LENGTH
        ):
            continue
        raw_enabled = raw.get("enabled", True)
        enabled = raw_enabled if isinstance(raw_enabled, bool) else None
        if source_id in availability and (
            enabled is None or availability[source_id] is not enabled
        ):
            ambiguous.add(source_id)
        availability.setdefault(source_id, enabled)
    if ambiguous:
        _LOGGER.warning("Quarantining ambiguous Knowledge Library source IDs")
    sources: dict[str, KnowledgeSource] = {}
    malformed = 0
    for raw in raw_sources:
        if len(sources) >= MAX_SOURCES_PER_AGENT:
            _LOGGER.warning(
                "Ignoring Knowledge Library records beyond the per-agent limit"
            )
            break
        try:
            source = _source_from_stored(raw)
        except KeyError, TypeError, ValueError:
            malformed += 1
            continue
        if source.source_id in ambiguous:
            continue
        if source.source_id in sources:
            _LOGGER.warning("Ignoring duplicate Knowledge Library source ID")
            continue
        sources[source.source_id] = source
    if malformed:
        _LOGGER.warning(
            "Ignoring %d malformed Knowledge Library %s. Check Settings → Repairs.",
            malformed,
            "record" if malformed == 1 else "records",
        )
    return sources, _build_index(tuple(sources.values()))


class KnowledgeStorage(Protocol):
    """Persistence boundary for future alternative knowledge backends."""

    async def async_load(self) -> Mapping[str, Any] | Sequence[Any] | None:
        """Load stored knowledge data."""

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist stored knowledge data."""


class KnowledgeStore(PropagatingWriteStore):
    """Versioned Home Assistant Store backend."""

    _null_payload_label = "Knowledge"
    _migration_payload: dict[str, Any] | None = None

    async def _async_load_data(self) -> Any:
        try:
            return await super()._async_load_data()
        finally:
            self._migration_payload = None

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> dict[str, Any]:
        """Migrate older knowledge payloads."""
        if old_data is None:
            self._raise_null_payload_repair()
        if old_major_version in {0, 1}:
            old_data = _migrated_storage_payload(old_data)
        elif old_major_version != STORAGE_VERSION:
            raise NotImplementedError
        if not isinstance(old_data, dict):
            raise StorageRepairRequired("Knowledge Library")
        # HA saves the object returned from its migration hook. Knowledge can
        # read the validated legacy generation until a real mutation commits.
        self._migration_payload = old_data
        return old_data

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        if self._migration_payload is not None and data is self._migration_payload:
            return
        await super()._async_save_owned(data)


class HomeAssistantKnowledgeStorage:
    """Private, atomic, per-agent Home Assistant storage adapter."""

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str) -> None:
        key = f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}"
        self._store = KnowledgeStore(
            hass,
            STORAGE_VERSION,
            key,
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        ).bind_agent(entry_id, subentry_id)
        self.repairs = StorageRepairReporter(
            hass, entry_id, subentry_id, "knowledge", self._store
        )

    async def async_load(self) -> dict[str, Any] | None:
        return await self._store.async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        await self._store.async_save(data)


class KnowledgeLibrary:
    """Concurrency-safe source collection with an in-memory lexical index."""

    def __init__(self, storage: KnowledgeStorage) -> None:
        self._storage = storage
        self._sources: dict[str, KnowledgeSource] = {}
        self._deleted_creation_receipts: dict[str, tuple[str, str]] = {}
        self._chunks: dict[tuple[str, int], _Chunk] = {}
        self._source_features: dict[str, _SourceFeatures] = {}
        self._token_index: dict[str, _Postings] = {}
        self._lock = asyncio.Lock()
        self._initialized = False
        self._repair_required = False
        self._committed_state: dict[str, Any] | None = None
        self._committed_chunk_count = 0

    @property
    def initialized(self) -> bool:
        """Return whether sources and indexes are authoritative."""
        return self._initialized

    async def async_initialize(self) -> None:
        """Load and index the library exactly once."""
        async with async_storage_lock(self._storage, self._lock):
            if self._initialized:
                report_storage_repair(self._storage)
                return
            try:
                data = await self._storage.async_load()
                raw_sources = _stored_sources(data)
                raw_receipts = (
                    data.get("deleted_creation_receipts", {})
                    if isinstance(data, Mapping)
                    else {}
                )
                self._deleted_creation_receipts = {}
                if isinstance(raw_receipts, Mapping):
                    for key, receipt in tuple(raw_receipts.items())[
                        -_MAX_DELETED_CREATION_RECEIPTS:
                    ]:
                        if (
                            isinstance(key, str)
                            and re.fullmatch(r"[0-9a-f]{32}", key)
                            and isinstance(receipt, list)
                            and len(receipt) == 2
                            and isinstance(receipt[0], str)
                            and re.fullmatch(r"[0-9a-f]{64}", receipt[0])
                            and isinstance(receipt[1], str)
                            and parse_datetime(receipt[1]) is not None
                        ):
                            self._deleted_creation_receipts[key] = (
                                receipt[0],
                                receipt[1],
                            )
                sources, index = await asyncio.to_thread(_load_index, raw_sources)
                self._repair_required = len(sources) != len(raw_sources)
                if self._repair_required:
                    _LOGGER.warning(
                        "Knowledge Library needs repair. %d of %d records remain readable. Writes and backup export are blocked. The original data was kept",
                        len(sources),
                        len(raw_sources),
                    )
                self._sources = sources
                self._publish_index(index)
                self._remember_committed_state()
                self._initialized = True
            except BaseException as err:
                self._invalidate_after_unreadable_store()
                if isinstance(err, StorageRepairRequired):
                    report_storage_repair(self._storage, True)
                raise
            report_storage_repair(self._storage, self._repair_required)

    @property
    def source_count(self) -> int:
        """Return the number of model-available sources."""
        self._ensure_initialized()
        return sum(source.enabled for source in self._published_sources().values())

    def has_enabled_sources(self, allowed: frozenset[str] | None = None) -> bool:
        """Whether the current published library has an enabled permitted source."""
        return any(
            source.enabled and (allowed is None or source.source_id in allowed)
            for source in self._published_sources().values()
        )

    def enabled_source_ids(
        self, allowed: frozenset[str] | None = None
    ) -> frozenset[str]:
        """Return the IDs available to one Guest policy."""
        return frozenset(
            source.source_id
            for source in self._published_sources().values()
            if source.enabled and (allowed is None or source.source_id in allowed)
        )

    @property
    def total_source_count(self) -> int:
        """Return all stored sources, including disabled sources."""
        self._ensure_initialized()
        return len(self._published_sources())

    async def async_list(self) -> list[dict[str, Any]]:
        """List all source metadata for management, including disabled sources."""
        async with async_storage_lock(self._storage, self._lock):
            return [
                source_summary(source) for source in self._management_ordered_sources()
            ]

    def management_source_order(self) -> list[str]:
        """Return source IDs in the committed management list order."""
        return [source.source_id for source in self._management_ordered_sources()]

    def _management_ordered_sources(self) -> list[KnowledgeSource]:
        return sorted(
            self._published_sources().values(),
            key=lambda source: stored_timestamp_instant(source.updated_at),
            reverse=True,
        )

    async def async_get(self, source_id: str) -> KnowledgeSource:
        """Get one complete source for the management UI."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            return self._source(source_id)

    async def async_catalog(
        self,
        query: str | None = None,
        limit: int = DEFAULT_CATALOG_LIMIT,
        offset: int = 0,
        allowed_source_ids: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """List bounded enabled source metadata without returning content."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            if query is not None and not isinstance(query, str):
                raise ValueError("query must be a string")
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise ValueError("limit must be an integer")
            if not isinstance(offset, int) or isinstance(offset, bool):
                raise ValueError("offset must be an integer")
            limit = max(1, min(limit, MAX_CATALOG_LIMIT))
            offset = max(0, offset)
            normalized_query = _normalize_catalog(query or "")
            query_tokens = _search_tokens(query or "")
            embedded_query = has_unspaced_script(normalized_query)

            sources = [
                source
                for source in self._sources.values()
                if source.enabled
                and (
                    allowed_source_ids is None or source.source_id in allowed_source_ids
                )
            ]
            if normalized_query:
                sources = [
                    source
                    for source in sources
                    if (features := self._source_features.get(source.source_id))
                    is not None
                    and (
                        # A one-character identifier must not match inside an
                        # unrelated word or a distinct token such as C++/C#.
                        (
                            bounded_phrase(
                                normalized_query, features.normalized_metadata
                            )
                            if embedded_query
                            else len(normalized_query) > 1
                            and normalized_query in features.normalized_metadata
                        )
                        or bool(query_tokens & features.metadata_tokens)
                    )
                ]
            sources.sort(
                key=lambda source: (
                    stored_timestamp_instant(source.updated_at),
                    source.source_id,
                ),
                reverse=True,
            )
            total = len(sources)
            selected = sources[offset : offset + limit]
            next_offset = offset + len(selected)
            has_more = next_offset < total
            return {
                "sources": [source_summary(source) for source in selected],
                "total": total,
                "offset": offset,
                "returned": len(selected),
                "has_more": has_more,
                "next_offset": next_offset if has_more else None,
            }

    async def async_create(
        self,
        title: str,
        description: str,
        content: str,
        enabled: bool = True,
        *,
        create_token: str | None = None,
        confirm_duplicate: bool | None = None,
    ) -> KnowledgeSource | DeletedKnowledgeCreation:
        """Create a source or acknowledge the same submission again."""
        title, description, content = _validated_fields(title, description, content)
        enabled = _validated_enabled(enabled)
        if confirm_duplicate is not None and not isinstance(confirm_duplicate, bool):
            raise ValueError("confirm_duplicate must be a boolean")
        fields = (title, description, content, enabled)
        if create_token is not None:
            if not isinstance(create_token, str) or not re.fullmatch(
                r"[0-9a-f]{32}", create_token
            ):
                raise ValueError("Invalid Knowledge create token")
            source_id = sha256(f"knowledge/create/{create_token}".encode()).hexdigest()[
                :32
            ]
            fingerprint = sha256(json.dumps(fields).encode()).hexdigest()
        else:
            source_id = uuid4().hex
            fingerprint = None
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            if (existing := self._sources.get(source_id)) is not None:
                if fingerprint is None or existing.creation_fingerprint != fingerprint:
                    raise ValueError(
                        "Knowledge create token belongs to a different submission"
                    )
                # A receipt acknowledges the original create. Its revision
                # must not authorize an edit over a later writer's changes.
                return replace(
                    existing,
                    title=title,
                    description=description,
                    content=content,
                    enabled=enabled,
                    updated_at=existing.created_at,
                )
            if (receipt := self._deleted_creation_receipts.get(source_id)) is not None:
                old_fingerprint, created_at = receipt
                if fingerprint != old_fingerprint:
                    raise ValueError(
                        "Knowledge create token belongs to a different submission"
                    )
                return DeletedKnowledgeCreation(source_id, created_at)
            # A caller that supplies the confirmation flag supports the broader
            # content warning. Older callers still get their exact-copy check.
            if not confirm_duplicate and any(
                (
                    confirm_duplicate is False
                    or (source.title, source.description, source.enabled)
                    == (title, description, enabled)
                )
                and source.content == content
                for source in self._sources.values()
            ):
                raise DuplicateKnowledgeSource(
                    "Another Knowledge source has the same content"
                )
            if len(self._sources) >= MAX_SOURCES_PER_AGENT:
                raise ValueError(
                    "knowledge source limit reached; delete a source before adding more"
                )
            timestamp = dt_util.utcnow().isoformat()
            source = KnowledgeSource(
                source_id=source_id,
                title=title,
                description=description,
                content=content,
                created_at=timestamp,
                updated_at=timestamp,
                enabled=enabled,
                creation_fingerprint=fingerprint,
            )
            # The worker owns all derived structures. Cancellation before it
            # returns cannot mutate or publish any part of the live index.
            index = await asyncio.to_thread(_build_index, (source,))
            self._sources[source.source_id] = source
            self._merge_index(index)
            await self._async_save_locked()
            return source

    async def async_update(
        self,
        source_id: str,
        title: str | None = None,
        description: str | None = None,
        content: str | None = None,
        enabled: bool | None = None,
        expected_revision: str | None = None,
        *,
        confirm_duplicate: bool = False,
    ) -> KnowledgeSource:
        """Update and immediately re-index one source."""
        if not isinstance(confirm_duplicate, bool):
            raise ValueError("confirm_duplicate must be a boolean")
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            current = self._source(source_id)
            if (
                expected_revision is not None
                and expected_revision != current.updated_at
            ):
                raise ValueError(
                    "Knowledge source changed in another tab. Reload before saving."
                )
            new_title, new_description, new_content = _validated_fields(
                current.title if title is None else title,
                current.description if description is None else description,
                current.content if content is None else content,
            )
            new_enabled = (
                current.enabled if enabled is None else _validated_enabled(enabled)
            )
            updated = replace(
                current,
                title=new_title,
                description=new_description,
                content=new_content,
                enabled=new_enabled,
            )
            if updated == current:
                return current
            if (
                not confirm_duplicate
                and updated.content != current.content
                and any(
                    source.source_id != source_id and source.content == updated.content
                    for source in self._sources.values()
                )
            ):
                raise DuplicateKnowledgeSource(
                    "Another Knowledge source has the same content"
                )
            updated = replace(updated, updated_at=dt_util.utcnow().isoformat())
            index = await asyncio.to_thread(_build_index, (updated,))
            self._unindex(source_id)
            self._sources[source_id] = updated
            self._merge_index(index)
            await self._async_save_locked()
            return updated

    async def async_delete(self, source_id: str) -> bool:
        """Delete one source."""
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            if source_id not in self._sources:
                return False
            self._unindex(source_id)
            removed = self._sources.pop(source_id)
            if removed.creation_fingerprint:
                self._deleted_creation_receipts[source_id] = (
                    removed.creation_fingerprint,
                    removed.created_at,
                )
                if (
                    len(self._deleted_creation_receipts)
                    > _MAX_DELETED_CREATION_RECEIPTS
                ):
                    self._deleted_creation_receipts.pop(
                        next(iter(self._deleted_creation_receipts))
                    )
            await self._async_save_locked()
            return True

    async def async_search(
        self,
        query: str,
        source_ids: list[str] | None = None,
        limit: int = 5,
        *,
        offset: int = 0,
        lookahead: bool = False,
    ) -> list[SearchResult]:
        """Search enabled indexed chunks and return at most one excerpt per source."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            # Retain the lock until the executor future completes, including
            # repeated/global task cancellation. Wrapping to_thread in a child
            # task would allow cancellation of that child to abandon its thread.
            operation = partial(
                self._search_locked,
                query,
                source_ids.copy() if isinstance(source_ids, list) else source_ids,
                limit,
                offset=offset,
                lookahead=lookahead,
            )
            worker = asyncio.get_running_loop().run_in_executor(
                None, copy_context().run, operation
            )
            return await async_settle_owned_operation(worker)

    def _search_locked(
        self,
        query: str,
        source_ids: list[str] | None,
        limit: int,
        *,
        offset: int,
        lookahead: bool,
    ) -> list[SearchResult]:
        """Score the existing index while the async owner retains its lock."""
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("limit must be an integer")
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        raw_query_tokens = _tokens(query)
        query_tokens = _search_tokens(query, raw_query_tokens)
        normalized_query = _normalize(query)
        if not query_tokens or not normalized_query:
            return []
        allowed, _ = self.resolve_source_filter(source_ids)
        # Retain filler matches rather than removing them from the index.
        # A filler-only query keeps the original equal weighting, while a
        # substantive query is not overwhelmed by incidental title words.
        has_salient_terms = bool(raw_query_tokens - _SEARCH_FILLER_TERMS)
        query_weights = {
            token: (
                0.2
                if token.startswith(("morph:", "spelling:"))
                else _SEARCH_FILLER_WEIGHT
                if has_salient_terms and token in _SEARCH_FILLER_TERMS
                else 1.0
            )
            for token in query_tokens
        }
        # Preserve the existing exact-term denominator and its score scale.
        total_weight = sum(query_weights[token] for token in raw_query_tokens)

        def weighted_overlap(tokens: frozenset[str]) -> float:
            return (
                sum(query_weights[token] for token in query_tokens & tokens)
                / total_weight
            )

        candidates: set[tuple[str, int]] = set()
        embedded_query = has_unspaced_script(normalized_query)
        candidate_terms = (
            query_tokens | {_UNSPACED_POSTING} if embedded_query else query_tokens
        )
        for token in candidate_terms:
            postings = self._token_index.get(token)
            if postings:
                if allowed is None:
                    candidates.update(postings)
                else:
                    candidates.update(key for key in postings if key[0] in allowed)

        best_by_source: dict[str, tuple[bool, float, _Chunk]] = {}
        exact_terms = raw_query_tokens - _SEARCH_FILLER_TERMS
        salient_terms = query_tokens - _SEARCH_FILLER_TERMS
        source_scores: dict[str, tuple[bool, bool, float, float, bool, bool]] = {}
        for chunk_key in candidates:
            chunk = self._chunks[chunk_key]
            source_score = source_scores.get(chunk.source_id)
            if source_score is None:
                features = self._source_features[chunk.source_id]
                title_tokens = features.title_tokens
                description_tokens = features.description_tokens
                source_score = source_scores[chunk.source_id] = (
                    not exact_terms.isdisjoint(title_tokens)
                    or not exact_terms.isdisjoint(description_tokens),
                    not salient_terms.isdisjoint(title_tokens)
                    or not salient_terms.isdisjoint(description_tokens),
                    weighted_overlap(title_tokens) * 8,
                    weighted_overlap(description_tokens) * 4,
                    bounded_phrase(normalized_query, features.normalized_title),
                    bounded_phrase(normalized_query, features.normalized_description),
                )
            (
                exact,
                salient,
                title_score,
                description_score,
                title_phrase,
                description_phrase,
            ) = source_score
            content_phrase = bounded_phrase(normalized_query, chunk.normalized_text)
            embedded_match = embedded_query and (
                title_phrase or description_phrase or content_phrase
            )
            exact_salient = (
                embedded_match or exact or not exact_terms.isdisjoint(chunk.tokens)
            )
            if (
                has_salient_terms
                and not embedded_match
                and not salient
                and salient_terms.isdisjoint(chunk.tokens)
            ):
                continue
            score = weighted_overlap(chunk.tokens) + title_score + description_score
            if title_phrase:
                score += 8
            if description_phrase:
                score += 5
            if content_phrase:
                score += 4
            current = best_by_source.get(chunk.source_id)
            if (
                current is None
                or (exact_salient, score) > (current[0], current[1])
                or (
                    (exact_salient, score) == (current[0], current[1])
                    and chunk.start < current[2].start
                )
            ):
                best_by_source[chunk.source_id] = (exact_salient, score, chunk)

        ranked = [
            (
                exact,
                score,
                stored_timestamp_instant(self._sources[source_id].updated_at),
                source_id,
                chunk,
            )
            for source_id, (exact, score, chunk) in best_by_source.items()
            if score > 0
        ]
        ranked.sort(key=lambda item: item[:4], reverse=True)
        results: list[SearchResult] = []
        for _, score, _, source_id, chunk in ranked[
            offset : offset + limit + int(lookahead)
        ]:
            source = self._sources[source_id]
            results.append(
                SearchResult(
                    source_id=source.source_id,
                    title=source.title,
                    description=source.description,
                    excerpt=chunk.text[:MAX_EXCERPT_CHARACTERS],
                    score=round(score, 4),
                    updated_at=source.updated_at,
                    start_character=chunk.start,
                )
            )
        return results

    def resolve_source_filter(
        self, source_ids: list[str] | None
    ) -> tuple[set[str] | None, list[str]]:
        """Resolve model-provided IDs against enabled sources only."""
        self._ensure_initialized()
        if source_ids is None:
            return None, []

        valid: set[str] = set()
        ignored: list[str] = []
        sources = self._published_sources()
        for requested_id in source_ids:
            source = sources.get(requested_id)
            if source is not None and source.enabled:
                valid.add(requested_id)
            else:
                ignored.append(requested_id)
        return valid, ignored

    async def async_revalidate_search_results(
        self, results: list[SearchResult]
    ) -> list[SearchResult]:
        """Keep only search results that still match the current enabled source."""
        if not results:
            return results
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            current = self._published_sources()
            return [
                result
                for result in results
                if (
                    (source := current.get(result.source_id)) is not None
                    and source.enabled
                    and source.updated_at == result.updated_at
                )
            ]

    async def async_get_section(
        self,
        source_id: str,
        start_character: int = 0,
        max_characters: int = DEFAULT_GET_CHARACTERS,
    ) -> dict[str, Any]:
        """Return a bounded, pageable enabled source section for model use."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            if not isinstance(start_character, int) or isinstance(
                start_character, bool
            ):
                raise ValueError("start_character must be an integer")
            if not isinstance(max_characters, int) or isinstance(max_characters, bool):
                raise ValueError("max_characters must be an integer")
            if start_character < 0:
                raise ValueError("start_character must be at least 0")
            max_characters = max(500, min(max_characters, MAX_GET_CHARACTERS))
            source = self._available_source(source_id)
            total = len(source.content)
            start = min(start_character, total)
            page = {
                "source_id": source.source_id,
                "title": source.title,
                "description": source.description,
                "content": "",
                "start_character": start,
                "returned_characters": 0,
                "total_characters": total,
                "has_more": start < total,
                "next_start_character": start if start < total else None,
                "updated_at": source.updated_at,
            }
            # Budget the wire representation, including escaping and cursors.
            # Bisection preserves a contiguous section without quadratic retries.
            low, high = 0, min(max_characters, total - start)
            while low < high:
                count = (low + high + 1) // 2
                page.update(
                    content=source.content[start : start + count],
                    returned_characters=count,
                    has_more=start + count < total,
                    next_start_character=start + count
                    if start + count < total
                    else None,
                )
                if (
                    len(json.dumps(page, ensure_ascii=False))
                    <= MAX_MODEL_TOOL_RESULT_CHARACTERS
                ):
                    low = count
                else:
                    high = count - 1
            page.update(
                content=source.content[start : start + low],
                returned_characters=low,
                has_more=start + low < total,
                next_start_character=start + low if start + low < total else None,
            )
            if start < total and low == 0:
                raise ValueError(
                    "Knowledge record metadata exceeds model output budget"
                )
            return page

    @property
    def needs_storage_repair(self) -> bool:
        """Return the last confirmed storage validation result."""
        return self._repair_required

    def stats(self) -> dict[str, Any]:
        """Return non-sensitive diagnostics."""
        self._ensure_initialized()
        return {
            "knowledge_backend": "home_assistant_store",
            "knowledge_storage_version": STORAGE_VERSION,
            "knowledge_storage_repair_required": self._repair_required,
            "knowledge_source_count": len(self._published_sources()),
            "knowledge_enabled_source_count": self.source_count,
            "knowledge_total_character_count": sum(
                len(source.content) for source in self._published_sources().values()
            ),
            "knowledge_indexed_chunk_count": self._committed_chunk_count,
        }

    async def async_backup_data(self) -> dict[str, Any]:
        """Return canonical Knowledge sources, excluding the derived index."""
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            return {
                "sources": [
                    _stored_source_dict(source) for source in self._sources.values()
                ]
            }

    @staticmethod
    def validate_backup_data(data: Any) -> list[KnowledgeSource]:
        """Validate source material before a replacement restore."""
        if not isinstance(data, Mapping) or set(data) != {"sources"}:
            raise ValueError("Knowledge data is incomplete or corrupted")
        raw_sources = data["sources"]
        if (
            not isinstance(raw_sources, list)
            or len(raw_sources) > MAX_SOURCES_PER_AGENT
        ):
            raise ValueError("Knowledge source count is invalid")
        sources: list[KnowledgeSource] = []
        seen: set[str] = set()
        for raw in raw_sources:
            try:
                source = _source_from_stored(raw)
            except (KeyError, TypeError) as err:
                raise ValueError("Knowledge source is invalid") from err
            if source.source_id in seen:
                raise ValueError("Knowledge source IDs must be unique")
            seen.add(source.source_id)
            sources.append(source)
        return sources

    async def async_replace_backup(self, sources: list[KnowledgeSource]) -> None:
        """Replace source material and rebuild the derived lexical index."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            snapshot = tuple(sources)
            if not self._repair_required and snapshot == tuple(
                self._published_sources().values()
            ):
                return
            index = await asyncio.to_thread(_build_index, snapshot)
            # Cancellation during construction cannot mutate published state.
            self._sources = {source.source_id: source for source in snapshot}
            self._publish_index(index)
            try:
                await self._async_save_locked(replacing=True)
            finally:
                if self.initialized:
                    report_storage_repair(self._storage, self._repair_required)

    def _source(self, source_id: str) -> KnowledgeSource:
        source = self._sources.get(source_id)
        if source is None:
            raise ValueError("knowledge source not found")
        return source

    def _available_source(self, source_id: str) -> KnowledgeSource:
        """Return a source only when it is available to model retrieval."""
        source = self._sources.get(source_id)
        if source is None or not source.enabled:
            raise ValueError("knowledge source not found")
        return source

    def _merge_index(self, index: _KnowledgeIndex) -> None:
        """Publish one completed source index synchronously under the lock."""
        self._chunks.update(index.chunks)
        self._source_features.update(index.source_features)
        for token, keys in index.token_index.items():
            # Match _index_source's per-token ascending chunk insertion order,
            # retaining the existing candidate iteration/tie behavior too.
            existing = self._token_index.get(token)
            if existing is None:
                self._token_index[token] = keys
            else:
                if isinstance(existing, tuple):
                    existing = {existing[0]}
                    self._token_index[token] = existing
                existing.update(sorted(keys))

    def _publish_index(self, index: _KnowledgeIndex) -> None:
        """Swap completed structures synchronously while the library lock is held."""
        self._chunks = index.chunks
        self._source_features = index.source_features
        self._token_index = index.token_index

    def _unindex(self, source_id: str) -> None:
        features = self._source_features.pop(source_id, None)
        metadata_tokens = (
            features.metadata_tokens if features is not None else frozenset()
        )
        keys = [key for key in self._chunks if key[0] == source_id]
        for key in keys:
            chunk = self._chunks.pop(key)
            for token in chunk.tokens | metadata_tokens:
                indexed = self._token_index.get(token)
                if indexed is None:
                    continue
                if isinstance(indexed, tuple):
                    del self._token_index[token]
                else:
                    indexed.discard(key)
                    if len(indexed) == 1:
                        self._token_index[token] = (next(iter(indexed)),)

    async def _async_save_locked(self, *, replacing: bool = False) -> None:
        """Settle writes and rebuild the lexical index from persisted sources."""

        # The reconciler reloads authoritative disk state using the worker
        # builder. Never fall back to a synchronous complete-index rebuild.
        def commit() -> None:
            self._remember_committed_state()
            if replacing:
                self._repair_required = False

        await _async_settle_transactional_save(
            self._storage.async_save(
                {
                    "sources": [
                        _stored_source_dict(source) for source in self._sources.values()
                    ],
                    **(
                        {
                            "deleted_creation_receipts": {
                                key: list(receipt)
                                for key, receipt in self._deleted_creation_receipts.items()
                            }
                        }
                        if self._deleted_creation_receipts
                        else {}
                    ),
                }
            ),
            self._invalidate_after_unreadable_store,
            commit,
            self._async_reconcile_failed_save,
            self._invalidate_after_unreadable_store,
        )

    async def _async_reconcile_failed_save(self) -> None:
        """Reload validated sources and reconstruct every search index."""
        disk_state = KnowledgeLibrary(self._storage)
        await disk_state.async_initialize()
        self._repair_required = disk_state._repair_required
        self._sources = disk_state._sources
        self._deleted_creation_receipts = disk_state._deleted_creation_receipts
        self._publish_index(
            _KnowledgeIndex(
                disk_state._chunks,
                disk_state._source_features,
                disk_state._token_index,
            )
        )
        self._initialized = True
        self._remember_committed_state()

    def _invalidate_after_unreadable_store(self) -> None:
        """Block searches when persisted Knowledge cannot be validated."""
        self._sources.clear()
        self._chunks.clear()
        self._source_features.clear()
        self._token_index = {}
        self._initialized = False
        self._committed_state = None

    def _published_sources(self) -> dict[str, KnowledgeSource]:
        """Synchronous availability reads use the last settled source snapshot."""
        self._ensure_initialized()
        assert self._committed_state is not None
        return cast(dict[str, KnowledgeSource], self._committed_state["sources"])

    def _remember_committed_state(self) -> None:
        self._committed_state = {"sources": dict(self._sources)}
        self._committed_chunk_count = len(self._chunks)

    def _ensure_initialized(self) -> None:
        store = getattr(self._storage, "_store", None)
        if isinstance(store, PropagatingWriteStore):
            store.require_available()
        if not self._initialized:
            raise RuntimeError("Knowledge Library has not been initialized")

    def _require_writable(self) -> None:
        self._ensure_initialized()
        if self._repair_required:
            raise StorageRepairRequired("Knowledge Library")


_KNOWLEDGE_MANAGERS = f"{DOMAIN}.knowledge_managers"


def get_loaded_knowledge(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> KnowledgeLibrary | None:
    """Return a cached library without initializing it; check availability before use."""
    return cast(
        KnowledgeLibrary | None,
        hass.data.get(_KNOWLEDGE_MANAGERS, {}).get((entry_id, subentry_id)),
    )


async def async_get_knowledge(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> KnowledgeLibrary:
    """Get the shared in-process library for one conversation agent."""
    managers: dict[tuple[str, str], KnowledgeLibrary] = hass.data.setdefault(
        _KNOWLEDGE_MANAGERS, {}
    )
    key = (entry_id, subentry_id)
    if key not in managers:
        managers[key] = KnowledgeLibrary(
            HomeAssistantKnowledgeStorage(hass, entry_id, subentry_id)
        )
    library = managers[key]
    await library.async_initialize()
    return library


def knowledge_source_as_dict(source: KnowledgeSource) -> dict[str, Any]:
    """Serialize a complete source."""
    return {
        "source_id": source.source_id,
        "title": source.title,
        "description": source.description,
        "content": source.content,
        "created_at": source.created_at,
        "updated_at": source.updated_at,
        "enabled": source.enabled,
    }


def _stored_source_dict(source: KnowledgeSource) -> dict[str, Any]:
    result = asdict(source)
    if source.creation_fingerprint is None:
        del result["creation_fingerprint"]
    return result


def source_summary(source: KnowledgeSource) -> dict[str, Any]:
    """Serialize metadata safe for list views."""
    return {
        "source_id": source.source_id,
        "title": source.title,
        "description": source.description,
        "enabled": source.enabled,
        "created_at": source.created_at,
        "updated_at": source.updated_at,
        "character_count": len(source.content),
    }


def search_result_as_dict(result: SearchResult) -> dict[str, Any]:
    return asdict(result)


def knowledge_tools() -> list[dict[str, Any]]:
    """Return read-only built-in model tool definitions."""
    return [
        {
            "spec": {
                "name": runtime_function_tool_name("knowledge", "search"),
                "description": (
                    "Search the local Knowledge Library. Each result includes "
                    "start_character, a zero-based character cursor into the stored "
                    "source at the selected chunk's start, directly usable with "
                    "knowledge_get. It need not locate the excerpt's first character "
                    "or the query match."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_KNOWLEDGE_QUERY_CHARACTERS,
                            "description": "Short search keywords or phrase.",
                        },
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "source_ids": {
                            "type": "array",
                            "maxItems": MAX_SOURCES_PER_AGENT,
                            "items": {
                                "type": "string",
                                "maxLength": MAX_SOURCE_ID_LENGTH,
                            },
                            "description": "Exact IDs returned by Knowledge tools.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": 10,
                            "default": 5,
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "knowledge", "operation": "search"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("knowledge", "list"),
                "description": "Browse Knowledge source titles and descriptions.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "maxLength": MAX_KNOWLEDGE_QUERY_CHARACTERS,
                            "description": "Optional title/description filter.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_CATALOG_LIMIT,
                            "default": DEFAULT_CATALOG_LIMIT,
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "function": {"type": "knowledge", "operation": "list"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("knowledge", "get"),
                "description": "Read a Knowledge source page by exact source ID.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "source_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_SOURCE_ID_LENGTH,
                            "description": "Exact returned source ID.",
                        },
                        "start_character": {
                            "type": "integer",
                            "minimum": 0,
                            "default": 0,
                            "description": (
                                "Zero-based character cursor into the stored source. "
                                "Use a search result's start_character or a page's "
                                "next_start_character."
                            ),
                        },
                        "max_characters": {
                            "type": "integer",
                            "minimum": 500,
                            "maximum": MAX_GET_CHARACTERS,
                            "default": DEFAULT_GET_CHARACTERS,
                        },
                    },
                    "required": ["source_id"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "knowledge", "operation": "get"},
        },
    ]


def _migrated_storage_payload(old_data: Any) -> dict[str, Any]:
    """Normalize legacy stores and make previous sources explicitly enabled."""
    if not isinstance(old_data, (list, Mapping)):
        raise StorageRepairRequired("Knowledge Library")
    raw_sources = old_data if isinstance(old_data, list) else _stored_sources(old_data)
    migrated: list[Any] = []
    for raw in raw_sources:
        if isinstance(raw, Mapping):
            record = dict(raw)
            record.setdefault("enabled", True)
            migrated.append(record)
        else:
            migrated.append(raw)
    return {**(old_data if isinstance(old_data, Mapping) else {}), "sources": migrated}


def _stored_sources(data: Any) -> list[Any]:
    if data is None or (isinstance(data, Mapping) and not data):
        return []
    if not isinstance(data, Mapping):
        raise StorageRepairRequired(
            "Knowledge Library", detail="The store has invalid structure."
        )
    if "sources" not in data:
        raise StorageRepairRequired("Knowledge Library")
    sources = data["sources"]
    if not isinstance(sources, list):
        raise StorageRepairRequired(
            "Knowledge Library", detail="The sources have invalid structure."
        )
    return sources


def _source_from_stored(raw: Any) -> KnowledgeSource:
    if not isinstance(raw, Mapping):
        raise ValueError("record must be an object")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    fingerprint = raw.get("creation_fingerprint")
    if fingerprint is not None and (
        not isinstance(fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    ):
        raise ValueError("Knowledge creation fingerprint is invalid")
    source = KnowledgeSource(
        source_id=raw["source_id"],
        title=raw["title"],
        description=raw["description"],
        content=raw["content"],
        created_at=raw["created_at"],
        updated_at=raw["updated_at"],
        enabled=enabled,
        creation_fingerprint=fingerprint,
    )
    if not all(
        isinstance(value, str)
        for value in (
            source.source_id,
            source.title,
            source.description,
            source.content,
            source.created_at,
            source.updated_at,
        )
    ):
        raise ValueError("record fields must be strings")
    title, description, content = _validated_fields(
        source.title, source.description, source.content
    )
    if (
        not source.source_id
        or len(source.source_id) > MAX_SOURCE_ID_LENGTH
        or has_surrogate(source.source_id)
    ):
        raise ValueError("invalid source ID")
    if (
        parse_datetime(source.created_at) is None
        or parse_datetime(source.updated_at) is None
    ):
        raise ValueError("Knowledge source timestamp is invalid")
    return replace(source, title=title, description=description, content=content)


def validate_source_id(value: Any, *, allow_empty: bool = False) -> str:
    """Validate an exact Knowledge ID, including IDs from legacy stores."""
    if not isinstance(value, str):
        raise ValueError("source_id has an invalid type. Supply a string.")
    if len(value) > MAX_SOURCE_ID_LENGTH:
        raise ValueError(f"source_id must be at most {MAX_SOURCE_ID_LENGTH} characters")
    if (not allow_empty and not value) or has_surrogate(value):
        raise ValueError("source_id must be a valid nonempty string")
    return value


def _validated_enabled(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("enabled must be a boolean")
    return value


def _validated_fields(
    title: str, description: str, content: str
) -> tuple[str, str, str]:
    title = _clean_single_line("title", title, MAX_TITLE_LENGTH, required=True)
    description = _clean_single_line(
        "description", description, MAX_DESCRIPTION_LENGTH, required=False
    )
    content = _clean_content(content)
    if any(has_surrogate(value) for value in (title, description, content)):
        raise ValueError("Knowledge source contains malformed Unicode")
    return title, description, content


def _clean_single_line(name: str, value: str, limit: int, required: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    value = _SPACE_PATTERN.sub(" ", value).strip()
    minimum = 1 if required else 0
    if len(value) < minimum or len(value) > limit:
        raise ValueError(f"{name} must be {minimum} to {limit} characters")
    return value


def _clean_content(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("content must be a string")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = "\n".join(line.rstrip(" \t") for line in value.split("\n")).strip()
    if not value or len(value) > MAX_CONTENT_LENGTH:
        raise ValueError(f"content must be 1 to {MAX_CONTENT_LENGTH} characters")
    return value


def _search_tokens(value: str, exact: set[str] | None = None) -> set[str]:
    """Index exact lexical forms plus low-weight, separately tagged variants."""
    from .retrieval_text import _HYPHEN_SPELLING_ALIASES, _stem

    exact = _tokens(value) if exact is None else exact
    terms = set(exact)
    for token in exact:
        if alias := _HYPHEN_SPELLING_ALIASES.get(token):
            # Alias-only hits must not inherit the literal-match priority, even
            # when the alternate spelling occurs in a higher-weight title.
            terms.add("spelling:" + min(token, alias))
        if not (token.isascii() and token.isalpha() and len(token) >= 3):
            continue
        # Avoid known technical and ambiguous collisions in the shared stemmer.
        if token in _SEARCH_FILLER_TERMS or token in {
            "http",
            "https",
            "news",
            "status",
        }:
            continue
        stem = "schedule" if token in {"scheduled", "scheduling"} else _stem(token)
        if len(stem) >= 3:
            terms.add("morph:" + stem)
    return terms


def _tokens(value: str) -> set[str]:
    from .retrieval_text import lexical_terms

    return set(lexical_terms(value, include_spelling_aliases=False)) | cjk_terms(value)


def _normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value).casefold().replace("\u2019", "'")
    return " ".join(word_tokens(normalized, _PHRASE_TOKEN_PATTERN))


def _normalize_catalog(value: str) -> str:
    from .retrieval_text import lexical_tokens

    return " ".join(lexical_tokens(value))


def _searchable_chunks(content: str) -> list[tuple[int, str, str, str]]:
    """Exclude clipped lexical terms from scoring while retaining source excerpts."""
    chunks = _split_chunks(content)
    if len(chunks) <= 1:
        return [(start, text, text, text) for start, text in chunks]

    # Match lexical spans in coordinates of the original source. Combining
    # marks can compose with adjacent letters, so keep them within the span.
    edges = word_character_projection(content.replace("\u2019", "'"))

    def word_boundaries(pattern: re.Pattern[str]) -> tuple[list[int], list[int]]:
        starts, ends = [], []
        for match in pattern.finditer(edges):
            starts.append(match.start())
            ends.append(match.end())
        return starts, ends

    def continuous(start: int, end: int) -> bool:
        part = content[start:end]
        return bool(_CJK_RUN.fullmatch(part) or _SEA_RUN.fullmatch(part))

    def bounded_text(
        offset: int, end: int, boundaries: tuple[list[int], list[int]]
    ) -> str:
        starts, ends = boundaries
        first = bisect_right(ends, offset)
        last = bisect_left(starts, end) - 1
        left, right = offset, end
        if first <= last:
            if starts[first] < offset and not continuous(offset, min(ends[first], end)):
                left = ends[first]
            if ends[last] > end:
                if not continuous(max(starts[last], offset), end):
                    right = starts[last]
                elif unicodedata.category(content[end]).startswith("M"):
                    # Leave the clipped base and its marks to the overlapping
                    # chunk. A truncated syllable can be a different word.
                    while right > left and unicodedata.category(
                        content[right - 1]
                    ).startswith("M"):
                        right -= 1
                    right = max(left, right - 1)
        return content[left:right]

    lexical = word_boundaries(_LEXICAL_TOKEN)
    phrase = word_boundaries(_PHRASE_TOKEN_PATTERN)
    results = []
    for start, text in chunks:
        offset = start
        while content[offset].isspace():
            offset += 1
        end = offset + len(text)
        results.append(
            (
                start,
                text,
                bounded_text(offset, end, lexical),
                bounded_text(offset, end, phrase),
            )
        )
    return results


def _split_chunks(content: str) -> list[tuple[int, str]]:
    """Split content at nearby paragraph/line boundaries with overlap."""
    chunks: list[tuple[int, str]] = []
    start = 0
    length = len(content)
    while start < length:
        target = min(start + CHUNK_SIZE, length)
        end = target
        if target < length:
            lower = max(start + CHUNK_SIZE // 2, target - 350)
            paragraph = content.rfind("\n\n", lower, target)
            line = content.rfind("\n", lower, target)
            boundary = paragraph if paragraph >= lower else line
            if boundary >= lower:
                end = boundary + (2 if boundary == paragraph else 1)
        text = content[start:end].strip()
        if text:
            chunks.append((start, text))
        if end >= length:
            break
        next_start = max(start + 1, end - CHUNK_OVERLAP)
        # Align near the overlap start while retaining most of the context.
        line_after_overlap = content.find("\n", next_start, end - CHUNK_OVERLAP // 2)
        start = line_after_overlap + 1 if line_after_overlap != -1 else next_start
    return chunks
