"""Local persistent memory for conversation agents."""

from __future__ import annotations

from array import array
import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
import hashlib
import json
import logging
import math
from pathlib import Path
import re
from time import monotonic
from types import MappingProxyType
from typing import Any, Protocol
import unicodedata
from uuid import uuid4

from openai import APITimeoutError

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .agent_maintenance import get_agent_maintenance_gate
from .const import (
    CONF_MEMORY_AUTO_CREATE,
    CONF_MEMORY_ENABLED,
    CONF_MEMORY_MODE,
    DEFAULT_MEMORY_AUTO_CREATE,
    DEFAULT_MEMORY_ENABLED,
    DOMAIN,
    MEMORY_MODE_AUTOMATIC,
    MEMORY_MODE_MANUAL,
    MEMORY_MODE_OFF,
    MEMORY_MODES,
)
from .exceptions import DuplicateMemoryEdit
from .function_tool_policy import (
    runtime_function_tool_name,
    runtime_function_tool_names,
)
from .memory_tool_arguments import nullable_memory_tool_arguments
from .model_search_hardening import MAX_MEMORY_SEARCH_QUERY_CHARACTERS
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure
from .persistence_hardening import (
    StorageRepairRequired,
    _async_settle_transactional_save,
)
from .provider_errors import provider_failure_category, provider_log_remediation
from .record_timestamps import parse_datetime, stored_timestamp_instant
from .retrieval_text import (
    _stem,
    bounded_phrase,
    browse_spelling,
    browse_terms,
    browse_variants,
    has_unspaced_script,
    lexical_tokens,
    ordered_term_phrase,
    phrase_offset,
    word_tokens,
)
from .scope import LEGACY_ANONYMOUS_SCOPE_ID
from .storage_namespaces import MEMORY_PREFIX as STORAGE_KEY_PREFIX
from .storage_repairs import StorageRepairReporter, report_storage_repair
from .strict_store import (
    AcknowledgedWriteStore,
    PropagatingWriteStore,
    async_storage_lock,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 2

EMBEDDING_CACHE_VERSION = 1
EMBEDDING_CACHE_BATCH_SIZE = 64
MAX_CACHED_EMBEDDING_VALUES = 512 * 1024
MAX_EMBEDDING_CACHE_FILE_BYTES = 32 * 1024 * 1024
AUTO_RECALL_EMBEDDING_BATCHES = 2
INTERACTIVE_SEARCH_EMBEDDING_BATCHES = 4
AUTO_RECALL_EMBEDDING_SECONDS = 1.5
INTERACTIVE_SEARCH_EMBEDDING_SECONDS = 6.0
MAX_EMBEDDING_DIMENSIONS = 16_384
HYBRID_RETRY_INITIAL_SECONDS = 30.0
HYBRID_RETRY_MAX_SECONDS = 300.0
EMBEDDING_CACHE_RETRY_SECONDS = 60
ANONYMOUS_USER_ID = LEGACY_ANONYMOUS_SCOPE_ID
MAX_MEMORIES_PER_AGENT = 10_000
MAX_CONTENT_LENGTH = 1_000
MAX_CATEGORY_LENGTH = 64
MAX_SUBJECT_LENGTH = 128
MAX_KEY_LENGTH = 160
MAX_SEARCH_LIMIT = 50
MAX_MEMORY_SEARCH_QUERY_TERMS = 64
MAX_MEMORY_FUZZY_TERM_PAIRS = 500_000
MAX_LIST_LIMIT = 100
MEMORY_TOOL_NAMES = runtime_function_tool_names("memory")
MIN_LEXICAL_RELEVANCE_SCORE = 0.08
MIN_SEMANTIC_SIMILARITY = 0.55


class _EmbeddingPreparationBudgetExhausted(Exception):
    """The automatic recall turn used its document-embedding allowance."""


class _EmbeddingPreparationTimedOut(Exception):
    """The search used its overall allowance for provider preparation."""


@dataclass(frozen=True, slots=True)
class EmbeddingBatch:
    """Vectors and the model identity reported by the provider."""

    vectors: list[list[float]]
    provider_model: str | None = None


EmbeddingResult = EmbeddingBatch | list[list[float]]
EmbeddingProvider = Callable[[list[str]], Awaitable[EmbeddingResult]]


def _embedding_batch(result: EmbeddingResult) -> EmbeddingBatch:
    batch = result if isinstance(result, EmbeddingBatch) else EmbeddingBatch(result)
    if not isinstance(batch.vectors, list) or (
        batch.provider_model is not None
        and (
            not isinstance(batch.provider_model, str)
            or not batch.provider_model.strip()
        )
    ):
        raise ValueError("embedding provider returned an invalid batch")
    return batch


async def _async_embed_until(
    provider: EmbeddingProvider, inputs: list[str], deadline: float
) -> EmbeddingBatch:
    if asyncio.get_running_loop().time() >= deadline:
        raise _EmbeddingPreparationTimedOut
    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            batch = await provider(inputs)
    except TimeoutError:
        if timeout.expired():
            raise _EmbeddingPreparationTimedOut from None
        raise
    return _embedding_batch(batch)


class _PreparedQueryEmbedding(list[float]):
    """Carry the embedding space of one particular provider response."""

    def __init__(
        self,
        vector: list[float],
        provider_model: str | None,
        provider: EmbeddingProvider,
        model: str,
        space: str,
    ) -> None:
        super().__init__(vector)
        self.provider_model = provider_model
        self.binding = (provider, model, space)


class _UnsetType:
    """Marker for an omitted optional tool argument."""


_UNSET = _UnsetType()

# Keep programming-language and model suffixes in exact phrases, just as
# lexical_tokens does. A C++ guide is not an exact match for a C# guide.
_TOKEN_PATTERN = re.compile(r"[\w'-]+[+#]*", re.UNICODE)
_SPACE_PATTERN = re.compile(r"\s+")
_MEMORY_KEY_PATTERN = re.compile(r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*$")
_STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "for",
    "from",
    "i",
    "in",
    "is",
    "it",
    "my",
    "of",
    "on",
    "that",
    "the",
    "to",
    "user",
    "with",
    "what",
    "do",
    "does",
    "did",
    "normally",
    "usually",
    "use",
    "using",
    "how",
}

# Query-only, automatic-recall hint. Do not change stored tokens, explicit
# memory searches or the semantic threshold. These words supply conversational
# framing rather than distinguishing a fact; retain modal/control/negation
# words, numbers, names and identifiers at their original weight.
_AUTOMATIC_MEMORY_FILLER_TERMS = frozenset(
    _stem(word)
    for word in (
        "hey",
        "hi",
        "please",
        "kindly",
        "tell",
        "me",
        "you",
        "which",
        "perhaps",
        "maybe",
        "just",
        "curious",
        "wondering",
        "know",
        "recall",
        "remind",
        "remember",
        "about",
        "thanks",
    )
)


# Match complete, topic-free courtesy clauses at the edges of a request.
# Topic-bearing requests such as "remind me when the train arrives" must keep
# their terms. The ranking fallback still requires strong topic overlap.
_REMINDER_REQUEST = (
    r"i(?:\s+would|['\u2019]d)\s+appreciate\s+a\s+(?:(?:brief|quick)\s+)?"
    r"(?:reminder|refresher)\s+(?:of|about)\s+something\s+from\s+(?:before|earlier)"
)
_RECALL_CONVERSATIONAL_CLAUSE = (
    r"(?:could\s+you\s+jog\s+my\s+memory\s+and\s+help\s+me\s+think\s+of\s+what\s+we\s+discussed"
    r"|can\s+you\s+help\s+me\s+recall\s+what\s+we\s+said\s+about\s+this\s+before)"
)
_RECALL_COURTESY_CLAUSE = (
    r"(?:"
    r"(?:please\s+)?help\s+me\s+remember\s+something\s+we\s+"
    r"(?:discussed|talked\s+about)\s+(?:previously|before)"
    r"|(?:please\s+)?recall\s+the\s+details(?:\s+right\s+now)?"
    r"|(?:please\s+)?remind\s+me\s+when\s+you\s+have\s+a\s+moment"
    r"|(?:(?:if|when)\s+you\s+have\s+a\s+moment,?\s+)?"
    r"(?:would\s+you\s+mind\s+refreshing\s+my\s+memory"
    r"|could\s+you\s+help\s+me\s+think\s+back\s+to\s+this)"
    rf"|{_RECALL_CONVERSATIONAL_CLAUSE}"
    r"|i\s+just\s+want\s+to\s+remember,?\s+if\s+you\s+can\s+help"
    r"|could\s+you\s+tell\s+me\s+what\s+you\s+remember\s+about\s+that"
    r"|(?:can|could|would)\s+you\s+remind\s+me\s+what\s+we\s+went\s+over\s+"
    r"(?:the\s+)?last\s+time\s+we\s+spoke"
    r"|(?:can|could|would)\s+you\s+give\s+me\s+a\s+"
    r"(?:(?:little|brief|quick|short)\s+)?refresher\s+(?:on|about)\s+something\s+we\s+"
    r"(?:covered|discussed|talked\s+about)\s+(?:earlier|before|previously)"
    r")"
)
# Only consume punctuation attached to known framing. Spaced runs must end
# at a boundary so a topic starting with e.g. ".env" keeps its leading dot.
# Possessive repeats avoid repartitioning long runs on a near miss.
_RECALL_MARK = r"[.!?。\uff01\uff1f…؟‽‼⁇⁈⁉]"
_RECALL_CLOSE = r"""["'\u2019”»\u203a」』]"""
_RECALL_STOP = (
    rf"{_RECALL_MARK}++(?:\s++{_RECALL_MARK}++(?=\s|{_RECALL_CLOSE}|\Z))*+"
    rf"(?:{_RECALL_CLOSE}(?=\s|\Z))?+"
)
_RECALL_END = rf"\s*+(?:{_RECALL_STOP}\s*+)?+\Z"
# Look behind the separator to leave the topic's punctuation and quotes intact.
_RECALL_BOUNDARY = rf"(?:(?<={_RECALL_MARK})|(?<={_RECALL_MARK}{_RECALL_CLOSE}))"
# A reminder can itself be the last sentence of a quoted message. Don't
# detach it from that message just because it ends in a closing quote.
_RECALL_QUOTED_TAIL = re.compile(
    r"""(?:^|(?<=[\s:\uff1a]))(?:"[^"]*+"|'(?:[^']++|\b'\b)*+'|“[^“”]*+”"""
    r"|\u2018(?:[^\u2018\u2019]++|\b\u2019\b)*+\u2019"
    r"|«[^«»]*+»|\u2039[^\u2039\u203a]*+\u203a|「[^「」]*+」|『[^『』]*+』)\s*+\Z"
)
_RECALL_REQUEST_FRAMING = re.compile(
    rf"^\s*(?:{_REMINDER_REQUEST}|{_RECALL_COURTESY_CLAUSE})\s*+(?:{_RECALL_STOP}|[,:;])\s*"
    rf"|(?:(?<=\S)\s++|(?<=[,:;])|{_RECALL_BOUNDARY}){_REMINDER_REQUEST}{_RECALL_END}"
    rf"|{_RECALL_BOUNDARY}\s+{_RECALL_COURTESY_CLAUSE}{_RECALL_END}"
    rf"|^\s*{_RECALL_CONVERSATIONAL_CLAUSE}\s+(?=(?:who|what|when|where|why|which|how)\s)"
    rf"|,\s*{_RECALL_CONVERSATIONAL_CLAUSE}{_RECALL_END}",
    re.IGNORECASE,
)
_RECALL_STANDALONE_CLAUSE = (
    r"(?:could\s+you\s+remind\s+me\s+about\s+something\s+we\s+talked\s+about\s+earlier"
    r"|let\s+me\s+ask\s+again\s+about\s+something\s+i\s+would\s+like\s+to\s+remember"
    r"|can\s+you\s+recall\s+what\s+i\s+mentioned\s+before\s+and\s+tell\s+me\s+about\s+it"
    r"|i\s+would\s+appreciate\s+a\s+reminder,\s+thank\s+you)"
)
# Match complete sentences only. A greeting or a reason embedded in a
# fact (for example "the good morning routine") is part of the topic.
_RECALL_GREETING = (
    r"(?:(?:hi|hello|hey)(?:\s+there)?(?:,\s+good\s+(?:morning|afternoon|evening))?"
    r"|good\s+(?:morning|afternoon|evening)|i\s+hope\s+you\s+(?:slept\s+well|are\s+well))"
)
_RECALL_ASIDE = (
    r"(?:(?:thanks|thank\s+you)(?:,?\s+you(?:['\u2019]re|\s+are)\s+a\s+star)?"
    r"|i(?:['\u2019]m|\s+am)\s+(?:in\s+a\s+hurry|getting\s+ready\s+to\s+leave)"
    r"|i\s+need\s+to\s+(?:make\s+a\s+note|write\s+it\s+down))"
)
_RECALL_STANDALONE_PREFIX = re.compile(
    # A dotted identifier such as hello.spare.key must keep its first word.
    rf"^\s*(?:{_RECALL_STANDALONE_CLAUSE}\s*+{_RECALL_STOP}"
    rf"|{_RECALL_GREETING}\s*+{_RECALL_STOP}(?=\s|\Z))\s*",
    re.IGNORECASE,
)
_RECALL_STANDALONE_SUFFIX = re.compile(
    rf"{_RECALL_BOUNDARY}\s+(?:{_RECALL_STANDALONE_CLAUSE}|{_RECALL_ASIDE}){_RECALL_END}",
    re.IGNORECASE,
)
_RECALL_FRAMING_ONLY = re.compile(
    rf"\s*(?:{_REMINDER_REQUEST}|{_RECALL_COURTESY_CLAUSE}|{_RECALL_STANDALONE_CLAUSE}|{_RECALL_GREETING}|{_RECALL_ASIDE})"
    rf"{_RECALL_END}",
    re.IGNORECASE,
)


def _strip_recall_edges(query: str) -> str:
    """Strip one layer of recognized reminder clauses."""
    # Strip the trailing clauses first so their sentence boundary is present
    # even when the request consists entirely of reminder clauses.
    # Remove at most one suffix per pass. The newly exposed sentence may
    # end a quoted message, so check it against its own closing quote.
    topic = _RECALL_STANDALONE_SUFFIX.sub("", query)
    if topic == query:
        topic = _RECALL_REQUEST_FRAMING.sub("", query)
    topic = _RECALL_STANDALONE_PREFIX.sub("", topic)
    if not query.endswith(topic) and _RECALL_QUOTED_TAIL.search(query):
        return query
    return topic


def _recall_topic(query: str) -> str:
    """Extract a substantive topic for lexical fallback."""
    topic = _strip_recall_edges(query)
    if topic == query:
        return topic
    # Stacked clauses can expose more known framing as the new topic.
    # Each successful pass removes text from the bounded query.
    while topic and not _RECALL_FRAMING_ONLY.fullmatch(topic):
        remainder = _strip_recall_edges(topic)
        if remainder == topic:
            return topic
        topic = remainder
    return ""


@dataclass(slots=True, frozen=True)
class MemoryRecord:
    """A concise durable fact."""

    memory_id: str
    user_id: str
    content: str
    category: str
    source: str
    created_at: str
    updated_at: str
    subject: str | None = None
    key: str | None = None
    valid_from: str | None = None


@dataclass(slots=True, frozen=True)
class EmbeddingCacheEntry:
    """Regenerable embedding data kept outside the durable memory store."""

    model: str
    fingerprint: str
    vector: Sequence[float]
    space_id: str = ""
    provider_model: str | None = None

    def __post_init__(self) -> None:
        # Store doubles contiguously while keeping snapshots immutable and shared.
        vector = memoryview(array("d", self.vector).tobytes()).cast("d")
        object.__setattr__(self, "vector", vector)


@dataclass(slots=True)
class MemoryRankingRevision:
    """Bind a paged search to the snapshot that established its ordering."""

    expected: str | None = None
    actual: str | None = None


@dataclass(slots=True)
class _MemoryMutationSnapshot:
    """Last successfully committed live state for durable-write rollback."""

    memories: dict[str, MemoryRecord]
    key_index: dict[tuple[str, str], str]
    embedding_cache: dict[str, EmbeddingCacheEntry]
    embedding_cache_dirty: bool


class MemoryStorage(Protocol):
    """Persistence boundary for a future alternative memory backend."""

    async def async_load(self) -> Mapping[str, Any] | Sequence[Any] | None:
        """Load stored memory data."""

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist memory data."""


class EmbeddingCacheStorage(Protocol):
    """Persistence boundary for regenerable embedding cache data."""

    async def async_load(self) -> Mapping[str, Any] | None:
        """Load cached embeddings."""

    async def async_save(self, data: dict[str, Any]) -> None:
        """Save cached embeddings."""

    async def async_remove(self) -> None:
        """Remove persisted embeddings and propagate removal failures."""


class MemoryStore(PropagatingWriteStore):
    """Versioned Home Assistant Store backend."""

    _null_payload_label = "Persistent Memory"
    needs_format_upgrade = False
    _migration_payload: dict[str, Any] | None = None

    async def _async_load_data(self) -> Any:
        self.needs_format_upgrade = False
        try:
            return await super()._async_load_data()
        finally:
            self._migration_payload = None

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: Any
    ) -> dict[str, Any]:
        """Migrate older memory payloads."""
        if old_data is None:
            self._raise_null_payload_repair()
        if old_major_version == 0 and isinstance(old_data, list):
            old_data = {"memories": old_data}
        if old_major_version in {0, 1} and isinstance(old_data, dict):
            # Let the manager validate all records before rewriting the file.
            self.needs_format_upgrade = True
            self._migration_payload = dict(old_data)
            return self._migration_payload
        raise NotImplementedError

    async def _async_save_owned(self, data: dict[str, Any]) -> None:
        if self._migration_payload is not None and data is self._migration_payload:
            return
        await super()._async_save_owned(data)
        self.needs_format_upgrade = False


class HomeAssistantMemoryStorage:
    """Store adapter using Home Assistant's supported .storage API."""

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str) -> None:
        """Initialize a private per-agent store."""
        key = f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}"
        self._store = MemoryStore(
            hass,
            STORAGE_VERSION,
            key,
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        ).bind_agent(entry_id, subentry_id)
        self.repairs = StorageRepairReporter(
            hass, entry_id, subentry_id, "memory", self._store
        )

    async def async_load(self) -> dict[str, Any] | None:
        """Load data."""
        return await self._store.async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist data."""
        await self._store.async_save(data)

    @property
    def needs_format_upgrade(self) -> bool:
        return self._store.needs_format_upgrade


class _EmbeddingCacheStore(AcknowledgedWriteStore):
    """Keep derived cache disk reads bounded and allow an explicit reset."""

    async def _async_load_data(self) -> Any:
        if not self._load_empty and await self.hass.async_add_executor_job(
            _embedding_cache_is_oversized, self.path
        ):
            # The manager treats invalid cache payloads as empty and rewrites them.
            return {"embeddings": None}
        load: Callable[[], Awaitable[object]] = super()._async_load_data
        return await load()

    async def async_remove(self) -> None:
        await super().async_remove()
        # Store removes the file and its scheduled callbacks, but retains queued
        # data in memory. A subsequent load must not revive that generation.
        self._data = None


def _embedding_cache_is_oversized(path: str) -> bool:
    try:
        return Path(path).stat().st_size > MAX_EMBEDDING_CACHE_FILE_BYTES
    except FileNotFoundError:
        return False


class HomeAssistantEmbeddingCacheStorage:
    """Separate private Store for regenerable embedding vectors."""

    def __init__(self, hass: HomeAssistant, entry_id: str, subentry_id: str) -> None:
        """Initialize a private per-agent embedding cache."""
        key = f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}.embeddings"
        self._store = _EmbeddingCacheStore(
            hass,
            EMBEDDING_CACHE_VERSION,
            key,
            private=True,
            atomic_writes=True,
            serialize_in_event_loop=False,
        )
        # Register cleanup ownership. The Memory manager owns cache retry policy.
        get_agent_maintenance_gate(hass, entry_id, subentry_id).register_store(
            self._store
        )

    async def async_load(self) -> dict[str, Any] | None:
        """Load cache data."""
        return await self._store.async_load()

    async def async_save(self, data: dict[str, Any]) -> None:
        """Save cached embeddings."""
        await self._store.async_save(data)

    async def async_remove(self) -> None:
        """Remove the cache using the native operation that reports disk errors."""
        await self._store.async_remove()


class PersistentMemory:
    """Concurrency-safe memory collection with bounded indexed search."""

    def __init__(
        self,
        storage: MemoryStorage,
        embedding_cache_storage: EmbeddingCacheStorage | None = None,
    ) -> None:
        """Initialize memory collection."""
        self._storage = storage
        self._memories: dict[str, MemoryRecord] = {}
        self._key_index: dict[tuple[str, str], str] = {}
        self._embedding_provider: EmbeddingProvider | None = None
        self._embedding_owner: object | None = None
        self._embedding_model = "default"
        self._embedding_space_id = ""
        self._embedding_cache_storage = embedding_cache_storage
        self._embedding_cache: dict[str, EmbeddingCacheEntry] = {}
        self._embedding_cache_dirty = False
        self._embedding_cache_write_failed = False
        self._embedding_retry_identity: object = None
        self._query_embedding_model: str | None = None
        self._embedding_model_changed_at: float | None = None
        self._hybrid_retry_at = 0.0
        self._hybrid_retry_delay = 0.0
        # A zero deadline records the first no-progress timeout for that mode.
        self._preparation_retry_at: dict[bool, float] = {}
        self._embedding_cache_retry_at = 0.0
        self._hybrid_status: dict[str, Any] = {
            "configured": False,
            "status": "lexical_fallback",
            "model": "default",
            "reason": "provider_not_configured",
        }
        self._lock = asyncio.Lock()
        self._initialized = False
        self._repair_required = False
        self._committed_state: _MemoryMutationSnapshot | None = None

    @property
    def initialized(self) -> bool:
        """Return whether authoritative stored facts are ready for use."""
        return self._initialized

    async def async_initialize(self, *, persist_migrations: bool = True) -> None:
        """Load usable facts; normalize legacy data without discarding damage."""
        async with async_storage_lock(self._storage, self._lock):
            if self._initialized:
                report_storage_repair(self._storage)
                return
            try:
                data = await self._storage.async_load()
                memories, key_index, payload, repair_required = await asyncio.to_thread(
                    _prepare_stored_memories, data
                )
                self._repair_required = repair_required
                if repair_required:
                    _LOGGER.warning(
                        "Persistent Memory needs repair. %d records remain readable. Writes and backup export are blocked. The original data was kept",
                        len(memories),
                    )
                if persist_migrations and not repair_required:
                    if (
                        payload is None
                        and isinstance(data, Mapping)
                        and isinstance(self._storage, HomeAssistantMemoryStorage)
                        and self._storage.needs_format_upgrade
                    ):
                        payload = dict(data)
                    if payload is not None:
                        await self._storage.async_save(payload)
                self._memories = memories
                self._key_index = key_index
                await self._async_load_embedding_cache_locked(
                    persist_cleanup=persist_migrations
                )
                self._remember_committed_state()
                self._initialized = True
            except BaseException as err:
                self._memories.clear()
                self._key_index.clear()
                self._embedding_cache.clear()
                self._embedding_cache_dirty = False
                self._initialized = False
                self._committed_state = None
                if isinstance(err, StorageRepairRequired):
                    report_storage_repair(self._storage, True)
                raise
            report_storage_repair(self._storage, self._repair_required)

    def set_embedding_provider(
        self,
        provider: EmbeddingProvider | None,
        model: str = "default",
        *,
        space_id: str = "",
        retry_identity: object = None,
        owner: object | None = None,
    ) -> None:
        """Configure the optional provider used only by hybrid retrieval."""
        # This runtime-only identity must never enter vectors or diagnostics.
        model = str(model).strip() or "default"
        identity = (
            model,
            space_id,
            retry_identity if retry_identity is not None else provider,
        )
        self._embedding_owner = owner if provider is not None else None
        if identity == self._embedding_retry_identity:
            # Equality identifies equivalent wrappers. Retain their object identity
            # so a repeated sync cannot retire a valid in-flight retrieval. A new
            # entity/callback must still bind even when its retry identity matches.
            if self._embedding_provider != provider:
                self._embedding_provider = provider
            return
        self._install_embedding_binding(provider, model, space_id, identity)
        self._set_hybrid_status(
            "ready" if provider is not None else "lexical_fallback",
            None if provider is not None else "provider_not_configured",
        )

    def detach_embedding_provider(self, owner: object) -> None:
        """Release a retiring assistant's callback without clearing its successor."""
        if self._embedding_owner is owner:
            self.set_embedding_provider(None, self._embedding_model)

    def mark_embedding_binding_unavailable(self, model: str, error_type: str) -> bool:
        """Revoke the previous binding and report whether failure diagnostics changed."""
        changed = (
            self._embedding_provider is not None
            or self._embedding_model != model
            or self._hybrid_status.get("reason") != "provider_binding_failed"
            or self._hybrid_status.get("error_type") != error_type
        )
        self._install_embedding_binding(None, model, "", None)
        self._embedding_owner = None
        self._set_hybrid_status(
            "lexical_fallback", "provider_binding_failed", error_type=error_type
        )
        return changed

    def _install_embedding_binding(
        self,
        provider: EmbeddingProvider | None,
        model: str,
        space_id: str,
        identity: object,
    ) -> None:
        self._embedding_retry_identity = identity
        self._query_embedding_model = self._embedding_model_changed_at = None
        self._hybrid_retry_at = self._hybrid_retry_delay = 0.0
        self._preparation_retry_at.clear()
        self._embedding_provider = provider
        self._embedding_model = model
        self._embedding_space_id = space_id

    def hybrid_status(self) -> dict[str, Any]:
        """Return non-sensitive hybrid-retrieval availability diagnostics."""
        now = monotonic()
        return {
            **self._hybrid_status,
            **(
                {"cache_persistence_failed": True}
                if self._embedding_cache_write_failed
                else {}
            ),
            "retry_after_seconds": max(0, math.ceil(self._hybrid_retry_at - now)),
            **{
                f"{'automatic' if automatic else 'interactive'}_preparation_retry_after_seconds": math.ceil(
                    retry_at - now
                )
                for automatic, retry_at in self._preparation_retry_at.items()
                if retry_at > now
            },
        }

    async def async_add(
        self,
        user_id: str,
        content: str,
        category: str,
        source: str,
        subject: str | None = None,
        key: str | None = None,
        valid_from: str | None = None,
    ) -> dict[str, Any]:
        """Add a memory, or return a likely duplicate for an unkeyed fact."""
        status, record = await self.async_add_record(
            user_id, content, category, source, subject, key, valid_from
        )
        return {"status": status, "memory": memory_as_dict(record)}

    async def async_add_record(
        self,
        user_id: str,
        content: str,
        category: str,
        source: str,
        subject: str | None = None,
        key: str | None = None,
        valid_from: str | None = None,
    ) -> tuple[str, MemoryRecord]:
        """Return the committed immutable record without requiring a second read."""
        content = _clean_content(content)
        category = _clean_category(category)
        subject = _clean_optional(subject, "subject", MAX_SUBJECT_LENGTH)
        key = _clean_key(key)
        valid_from = _clean_timestamp(valid_from, "valid_from")
        if source not in {"explicit", "implicit"}:
            raise ValueError("source must be explicit or implicit")
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            if key and (user_id, key) in self._key_index:
                raise ValueError("canonical key already exists in this memory scope")
            if key is not None:
                # A key may identify one existing legacy fact, but must never
                # reassign the identity of an already keyed record.
                duplicate = self._find_unique_unkeyed_duplicate(
                    user_id, content, subject, valid_from
                )
                if duplicate is not None:
                    if duplicate.category != category:
                        raise ValueError(
                            "Existing memory conflicts with requested category; "
                            "no changes made. Open the existing memory and use Update "
                            "to intentionally edit its metadata before assigning a key."
                        )
                    if duplicate.source == "explicit" and source == "implicit":
                        return "duplicate", duplicate
                    promotion_changes: dict[str, Any] = {"key": key}
                    if duplicate.source == "implicit" and source == "explicit":
                        promotion_changes["source"] = "explicit"
                    if subject and not duplicate.subject:
                        promotion_changes["subject"] = subject
                    if valid_from is not None and duplicate.valid_from is None:
                        promotion_changes["valid_from"] = valid_from
                    timestamp = dt_util.utcnow().isoformat()
                    _set_updated_at_if_substantive(
                        duplicate, promotion_changes, timestamp
                    )
                    updated = self._replace_record(duplicate, **promotion_changes)
                    await self._async_save_locked()
                    return "updated", updated
            if key is None:
                duplicate = self._find_duplicate(user_id, content, subject)
                if duplicate:
                    conflict = None
                    if duplicate.key is not None:
                        conflict = "canonical keyed identity"
                    elif duplicate.category != category:
                        conflict = "category"
                    elif (
                        valid_from is not None
                        and duplicate.valid_from is not None
                        and not _same_validity_instant(duplicate.valid_from, valid_from)
                    ):
                        conflict = "valid_from"
                    elif (
                        duplicate.source == "explicit"
                        and source == "implicit"
                        and (
                            (subject and not duplicate.subject)
                            or (valid_from is not None and duplicate.valid_from is None)
                        )
                    ):
                        conflict = "explicit-memory metadata protection"
                    if conflict:
                        raise ValueError(
                            f"Existing memory conflicts with requested {conflict}; "
                            "no changes made. Open the existing memory and use Update "
                            "to intentionally edit its metadata."
                        )
                    changes: dict[str, Any] = {}
                    if duplicate.source == "implicit" and source == "explicit":
                        changes["source"] = "explicit"
                    if (
                        subject
                        and not duplicate.subject
                        and (source == "explicit" or duplicate.source == "implicit")
                    ):
                        changes["subject"] = subject
                    if valid_from is not None and duplicate.valid_from is None:
                        changes["valid_from"] = valid_from
                    if changes:
                        timestamp = dt_util.utcnow().isoformat()
                        _set_updated_at_if_substantive(duplicate, changes, timestamp)
                        duplicate = self._replace_record(duplicate, **changes)
                        await self._async_save_locked()
                        return "updated", duplicate
                    return "duplicate", duplicate
            if len(self._memories) >= MAX_MEMORIES_PER_AGENT:
                raise ValueError(
                    "memory limit reached; delete memories before adding more"
                )

            timestamp = dt_util.utcnow().isoformat()
            memory = MemoryRecord(
                memory_id=uuid4().hex,
                user_id=user_id,
                content=content,
                category=category,
                source=source,
                created_at=timestamp,
                updated_at=timestamp,
                subject=subject,
                key=key,
                valid_from=valid_from,
            )
            self._assert_key_available(memory)
            self._memories[memory.memory_id] = memory
            self._index(memory)
            await self._async_save_locked()
            return "created", memory

    async def async_propose(
        self,
        user_id: str,
        content: str,
        category: str,
        source: str,
        subject: str | _UnsetType | None = _UNSET,
        key: str | _UnsetType | None = _UNSET,
        valid_from: str | _UnsetType | None = _UNSET,
    ) -> dict[str, Any]:
        """Model-origin create/no-op/conflict path; never edit an existing record.

        The model's requested source is descriptive provenance only. It cannot
        establish permission to mutate existing state or promote its provenance.
        """
        content = _clean_content(content)
        category = _clean_category(category)
        if source not in {"explicit", "implicit"}:
            raise ValueError("source must be explicit or implicit")
        cleaned_subject = (
            _UNSET
            if isinstance(subject, _UnsetType)
            else _clean_optional(subject, "subject", MAX_SUBJECT_LENGTH)
        )
        cleaned_key = _UNSET if isinstance(key, _UnsetType) else _clean_key(key)
        cleaned_valid_from = (
            _UNSET
            if isinstance(valid_from, _UnsetType)
            else _clean_timestamp(valid_from, "valid_from")
        )

        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            candidate: MemoryRecord | None = None
            reason = "exact_duplicate"
            ambiguous = False
            if isinstance(cleaned_key, str):
                memory_id = self._key_index.get((user_id, cleaned_key))
                if memory_id is not None:
                    # A canonical key identifies an exact record, but cannot
                    # authorize replacing it, regardless of text similarity.
                    candidate = self._memories[memory_id]
                    reason = "key_collision"

            if candidate is None:
                # Literal equality is a deterministic duplicate check, not
                # semantic classification. Keep subjects and temporal identity
                # distinct; leave paraphrases and contradictions to the model.
                matches = self._find_exact_proposal_candidates(
                    user_id,
                    content,
                    cleaned_subject if isinstance(cleaned_subject, str) else None,
                    cleaned_valid_from if isinstance(cleaned_valid_from, str) else None,
                )
                if matches:
                    candidate = matches[0]
                    ambiguous = len(matches) != 1
                    if ambiguous:
                        reason = "ambiguous_exact_duplicate"
                    elif isinstance(cleaned_key, str) and candidate.key is None:
                        reason = "unkeyed_key_promotion"
                    elif cleaned_key is _UNSET:
                        reason = "duplicate_metadata"

            if candidate is not None:
                same = (
                    _fact_equality(candidate.content) == _fact_equality(content)
                    and candidate.category == category
                    # Source describes the proposal, not permission to change
                    # stored provenance. A source-only difference is a no-op.
                    and (
                        cleaned_subject is _UNSET
                        or candidate.subject == cleaned_subject
                    )
                    and (
                        isinstance(cleaned_valid_from, _UnsetType)
                        or _same_validity_instant(
                            candidate.valid_from, cleaned_valid_from
                        )
                    )
                    and (cleaned_key is _UNSET or candidate.key == cleaned_key)
                )
                # An unkeyed proposal must not silently take the identity of a
                # differently keyed record; an identical text alone is not proof
                # that two canonical identities are interchangeable.
                if (
                    not ambiguous
                    and same
                    and (cleaned_key is not _UNSET or candidate.key is None)
                ):
                    return {
                        "status": "unchanged",
                        "memory": memory_as_dict(candidate, include_revision=True),
                    }
                return {
                    "status": "needs_resolution",
                    "reason": reason,
                    "applied": False,
                    "candidate": memory_as_dict(candidate, include_revision=True),
                }

            if len(self._memories) >= MAX_MEMORIES_PER_AGENT:
                raise ValueError(
                    "memory limit reached; delete memories before adding more"
                )
            timestamp = dt_util.utcnow().isoformat()
            new_record = MemoryRecord(
                memory_id=uuid4().hex,
                user_id=user_id,
                content=content,
                category=category,
                source=source,
                created_at=timestamp,
                updated_at=timestamp,
                subject=cleaned_subject if isinstance(cleaned_subject, str) else None,
                key=cleaned_key if isinstance(cleaned_key, str) else None,
                valid_from=(
                    cleaned_valid_from if isinstance(cleaned_valid_from, str) else None
                ),
            )
            self._assert_key_available(new_record)
            self._memories[new_record.memory_id] = new_record
            self._index(new_record)
            await self._async_save_locked()
            return {
                "status": "created",
                "memory": memory_as_dict(new_record, include_revision=True),
            }

    async def async_search(
        self,
        user_id: str | Sequence[str],
        query: str,
        category: str | None = None,
        limit: int = 5,
        *,
        query_embedding: list[float] | None = None,
        hybrid: bool = False,
        offset: int = 0,
        allow_fuzzy_only: bool = True,
        automatic_recall: bool = False,
        revision: MemoryRankingRevision | None = None,
    ) -> list[MemoryRecord]:
        """Return deterministic BM25-style lexical or hybrid results."""
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        offset = max(0, offset)
        category_filter = _clean_category(category) if category else None
        scope_ids = {user_id} if isinstance(user_id, str) else set(user_id)
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            if self._embedding_cache_dirty:
                await async_settle_owned_operation(
                    self._async_save_embedding_cache_locked()
                )
            corpus = tuple(
                memory
                for memory in self._memories.values()
                if memory.user_id in scope_ids
                and (category_filter is None or memory.category == category_filter)
            )
            cache = dict(self._embedding_cache) if hybrid else {}
            model, space = self._embedding_model, self._embedding_space_id
            query_model = None
            if isinstance(query_embedding, _PreparedQueryEmbedding):
                if query_embedding.binding != (self._embedding_provider, model, space):
                    query_embedding = None
                else:
                    query_model = (query_embedding.provider_model,)
        if revision is not None and hybrid:

            def fingerprint() -> str:
                digest = hashlib.sha256(
                    json.dumps(
                        [
                            query,
                            category_filter,
                            model,
                            space,
                            sorted(scope_ids),
                            query_model,
                        ]
                    ).encode()
                )
                digest.update(array("d", query_embedding or ()).tobytes())
                for memory in corpus:
                    digest.update(memory_revision(memory).encode())
                    if (entry := cache.get(memory.memory_id)) is not None:
                        digest.update(
                            json.dumps(
                                [
                                    entry.model,
                                    entry.space_id,
                                    entry.provider_model,
                                    len(entry.vector),
                                ]
                            ).encode()
                        )
                        digest.update(array("d", entry.vector).tobytes())
                return digest.hexdigest()

            revision.actual = await asyncio.to_thread(fingerprint)
            if revision.expected is not None and revision.actual != revision.expected:
                raise ValueError(
                    "Hybrid ranking changed; restart memory_search at offset 0"
                )
        ranked = await asyncio.to_thread(
            _rank_memory_snapshot,
            corpus,
            query,
            limit,
            offset,
            tuple(query_embedding) if query_embedding is not None else None,
            hybrid,
            cache,
            model,
            space,
            allow_fuzzy_only,
            automatic_recall,
            query_model,
        )
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            # A concurrent delete, reassignment, or edit must not publish stale facts.
            return [
                memory
                for memory in ranked
                if self._memories.get(memory.memory_id) == memory
            ]

    async def async_prepare_hybrid(
        self,
        scope_ids: Sequence[str],
        query: str,
        *,
        category: str | None = None,
        automatic_recall: bool = False,
    ) -> list[float] | None:
        """Prepare embeddings for the search corpus and return the query vector."""
        category_filter = _clean_category(category) if category else None
        if self._embedding_provider is None:
            return None
        now = monotonic()
        if now < self._hybrid_retry_at:
            return None
        if now < self._preparation_retry_at.get(automatic_recall, 0.0):
            self._set_hybrid_status("lexical_fallback", "embedding_preparation_timeout")
            return None
        allowed_scopes = set(scope_ids) - {ANONYMOUS_USER_ID}
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            if not any(
                memory.user_id in allowed_scopes
                and (category_filter is None or memory.category == category_filter)
                for memory in self._memories.values()
            ):
                return None
        attempt_identity = self._embedding_retry_identity
        attempt_provider = self._embedding_provider
        if attempt_provider is None:
            return None
        model = self._embedding_model
        space_id = self._embedding_space_id

        def binding_changed() -> bool:
            if (
                self._embedding_provider is attempt_provider
                and self._embedding_retry_identity == attempt_identity
            ):
                return False
            # A stale request must not replace diagnostics for a new binding.
            if (
                self._embedding_provider is None
                and self._hybrid_status.get("reason") != "provider_binding_failed"
            ):
                self._set_hybrid_status("lexical_fallback", "provider_changed")
            return True

        made_progress = False

        def record_progress() -> None:
            nonlocal made_progress
            made_progress = True

        migrated_model = None
        deadline = asyncio.get_running_loop().time() + (
            AUTO_RECALL_EMBEDDING_SECONDS
            if automatic_recall
            else INTERACTIVE_SEARCH_EMBEDDING_SECONDS
        )
        batch_budget = iter(
            range(
                AUTO_RECALL_EMBEDDING_BATCHES
                if automatic_recall
                else INTERACTIVE_SEARCH_EMBEDDING_BATCHES
            )
        )
        try:
            prepared = await self._async_refresh_missing_embeddings(
                scope_ids,
                category_filter=category_filter,
                batch_budget=batch_budget,
                deadline=deadline,
                on_progress=record_progress,
            )
            if binding_changed():
                return None
            if not prepared:
                self._set_hybrid_status(
                    "lexical_fallback",
                    "embedding_preparation_failed",
                )
                return None
            async with async_storage_lock(self._storage, self._lock):
                if binding_changed():
                    return None
                if not any(
                    self._cached_embedding(memory) is not None
                    for memory in self._memories.values()
                    if memory.user_id in allowed_scopes
                    and (category_filter is None or memory.category == category_filter)
                ):
                    max_width = max(
                        (len(entry.vector) for entry in self._embedding_cache.values()),
                        default=0,
                    )
                    capacity_limited = bool(
                        max_width and self._embedding_capacity_limited(max_width)
                    )
                    self._set_hybrid_status(
                        "lexical_fallback",
                        "embedding_cache_capacity"
                        if capacity_limited
                        else "no_document_embeddings",
                        capacity_limited=capacity_limited,
                    )
                    return None
            batch = await _async_embed_until(
                attempt_provider, [query[:MAX_MEMORY_SEARCH_QUERY_CHARACTERS]], deadline
            )
            if binding_changed():
                return None
            if len(batch.vectors) != 1:
                raise ValueError(
                    "embedding provider returned the wrong number of vectors"
                )
            vector = _clean_embedding(batch.vectors[0])
            width = len(vector)
            readable = [
                entry
                for memory_id, entry in self._embedding_cache.items()
                if entry.model == model
                and entry.space_id == space_id
                and (memory := self._memories.get(memory_id)) is not None
                and memory.user_id in allowed_scopes
                and (category_filter is None or memory.category == category_filter)
            ]
            if batch.provider_model is None and any(
                entry.provider_model is not None for entry in readable
            ):
                raise ValueError("embedding provider did not identify the query model")
            if batch.provider_model is not None:
                previous = self._query_embedding_model
                if previous is not None and previous != batch.provider_model:
                    now = monotonic()
                    changed_at = self._embedding_model_changed_at
                    if (
                        changed_at is not None
                        and now - changed_at < HYBRID_RETRY_INITIAL_SECONDS
                    ):
                        self._hybrid_retry_at = now + HYBRID_RETRY_INITIAL_SECONDS
                        self._set_hybrid_status(
                            "lexical_fallback", "embedding_model_unstable"
                        )
                        return None
                    self._embedding_model_changed_at = now
                    migrated_model = batch.provider_model
                self._query_embedding_model = batch.provider_model
            # A compatible endpoint can repoint the same model name without
            # changing our cache identity. Refresh only affected readable facts.
            if any(
                len(entry.vector) != width
                or entry.provider_model != batch.provider_model
                for entry in readable
            ) and not await self._async_refresh_missing_embeddings(
                scope_ids,
                category_filter=category_filter,
                dimensions=width,
                provider_model=batch.provider_model,
                batch_budget=batch_budget,
                deadline=deadline,
                on_progress=record_progress,
            ):
                if not binding_changed():
                    self._set_hybrid_status("lexical_fallback", "provider_changed")
                return None
            if binding_changed():
                return None
            coverage = [
                self._cached_embedding(
                    memory, dimensions=width, provider_model=batch.provider_model
                )
                is not None
                for memory in self._memories.values()
                if memory.user_id in allowed_scopes
                and (category_filter is None or memory.category == category_filter)
            ]
            if not any(coverage):
                self._set_hybrid_status("lexical_fallback", "no_document_embeddings")
                return None
            self._hybrid_retry_at = self._hybrid_retry_delay = 0.0
            self._preparation_retry_at.pop(automatic_recall, None)
            partial_coverage = not all(coverage)
            self._set_hybrid_status(
                "active",
                "embedding_cache_not_persisted"
                if self._embedding_cache_write_failed and self._embedding_cache_dirty
                else None,
                partial_coverage=partial_coverage,
                capacity_limited=partial_coverage
                and self._embedding_capacity_limited(width),
            )
            return _PreparedQueryEmbedding(
                vector, batch.provider_model, attempt_provider, model, space_id
            )
        except _EmbeddingPreparationBudgetExhausted:
            if not binding_changed():
                self._preparation_retry_at.pop(automatic_recall, None)
                self._set_hybrid_status(
                    "lexical_fallback", "embedding_preparation_budget_exhausted"
                )
            return None
        except _EmbeddingPreparationTimedOut:
            if not binding_changed():
                if not made_progress:
                    self._preparation_retry_at[automatic_recall] = (
                        monotonic() + HYBRID_RETRY_INITIAL_SECONDS
                        if automatic_recall in self._preparation_retry_at
                        else 0.0
                    )
                self._set_hybrid_status(
                    "lexical_fallback", "embedding_preparation_timeout"
                )
            return None
        except Exception as err:
            if binding_changed():
                return None
            self._preparation_retry_at.pop(automatic_recall, None)
            self._hybrid_retry_delay = min(
                HYBRID_RETRY_MAX_SECONDS,
                max(HYBRID_RETRY_INITIAL_SECONDS, self._hybrid_retry_delay * 2),
            )
            self._hybrid_retry_at = monotonic() + self._hybrid_retry_delay
            reason = (
                "embedding_provider_timeout"
                if isinstance(err, (TimeoutError, APITimeoutError))
                else provider_failure_category(err)
            )
            changed = (
                self._hybrid_status.get("status") != "lexical_fallback"
                or self._hybrid_status.get("reason") != reason
                or self._hybrid_status.get("error_type") != type(err).__name__
            )
            self._set_hybrid_status(
                "lexical_fallback", reason, error_type=type(err).__name__
            )
            if changed:
                log_handled_failure(
                    _LOGGER,
                    f"Hybrid memory embeddings unavailable model={self._embedding_model} "
                    f"reason={reason}; using lexical retrieval. Memories remain available "
                    "through word matching, but semantic matches may be missed. "
                    + provider_log_remediation(err),
                    err,
                )
            return None
        finally:
            if (
                made_progress
                and self._embedding_provider is attempt_provider
                and self._embedding_retry_identity == attempt_identity
            ):
                self._preparation_retry_at.pop(automatic_recall, None)
            # A long refill must not consume its own stability window.
            if (
                migrated_model is not None
                and self._query_embedding_model == migrated_model
                and self._embedding_provider is attempt_provider
                and self._embedding_retry_identity == attempt_identity
            ):
                self._embedding_model_changed_at = monotonic()

    async def async_rebuild_embedding_cache(self) -> None:
        """Discard derived vectors so future searches embed their readable facts."""

        async def reset() -> None:
            if self._embedding_cache_storage is not None:
                try:
                    await self._embedding_cache_storage.async_remove()
                except Exception as err:
                    log_handled_failure(
                        _LOGGER,
                        "Could not remove the persistent memory embedding cache",
                        err,
                    )
                    raise HomeAssistantError(
                        "Could not persist the embedding cache reset"
                    ) from None
            self._embedding_cache.clear()
            self._embedding_cache_dirty = False
            self._embedding_cache_write_failed = False
            self._embedding_cache_retry_at = 0.0
            self._query_embedding_model = self._embedding_model_changed_at = None
            self._hybrid_retry_at = self._hybrid_retry_delay = 0.0
            self._preparation_retry_at.clear()
            if self._embedding_provider is not None:
                self._set_hybrid_status("ready")
            self._committed_state = self._snapshot_mutation_state()

        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            await async_settle_owned_operation(reset())

    async def async_get_many(
        self, references: Sequence[tuple[str, str]], readable_scope_ids: Sequence[str]
    ) -> list[MemoryRecord]:
        """Resolve a selected bundle by owner and ID without reranking."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            allowed = set(readable_scope_ids)
            return [
                record
                for scope_id, memory_id in references
                if scope_id in allowed
                and (record := self._memories.get(memory_id)) is not None
                and record.user_id == scope_id
            ]

    async def async_list(
        self,
        user_id: str | Sequence[str],
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MemoryRecord]:
        """List memories for one user scope."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            limit = max(1, min(limit, MAX_LIST_LIMIT))
            offset = max(0, offset)
            category_filter = _clean_category(category) if category else None
            scope_ids = {user_id} if isinstance(user_id, str) else set(user_id)
            memories = [
                memory
                for memory in self._memories.values()
                if memory.user_id in scope_ids
                and (category_filter is None or memory.category == category_filter)
            ]
            memories.sort(
                key=lambda memory: stored_timestamp_instant(memory.updated_at),
                reverse=True,
            )
            return memories[offset : offset + limit]

    async def async_list_page(
        self,
        user_id: str | Sequence[str],
        category: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[MemoryRecord], bool]:
        """List one page and continuation state with a single scan and sort."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            limit = max(1, min(limit, MAX_LIST_LIMIT))
            offset = max(0, offset)
            category_filter = _clean_category(category) if category else None
            scope_ids = {user_id} if isinstance(user_id, str) else set(user_id)
            memories = [
                memory
                for memory in self._memories.values()
                if memory.user_id in scope_ids
                and (category_filter is None or memory.category == category_filter)
            ]
            memories.sort(
                key=lambda memory: stored_timestamp_instant(memory.updated_at),
                reverse=True,
            )
            end = offset + limit
            return memories[offset:end], len(memories) > end

    @property
    def memory_count(self) -> int:
        """Return the number of retained persistent memories in O(1)."""
        self._ensure_initialized()
        return len(self._published_memories())

    async def async_browse(
        self,
        user_id: str,
        query: str,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[MemoryRecord], int]:
        """Browse one owner's complete management projection with bounded output."""
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            limit = max(1, min(limit, MAX_LIST_LIMIT))
            offset = max(0, offset)
            # Keep matching and sorting off HA's loop. Retain the read lock
            # through publication so a concurrent reassignment cannot leak a row.
            owned = [
                memory
                for memory in self._memories.values()
                if memory.user_id == user_id
            ]
            return await asyncio.to_thread(_browse_page, owned, query, limit, offset)

    async def async_update(
        self,
        user_id: str,
        memory_id: str,
        content: str | None = None,
        category: str | None = None,
        subject: str | None = None,
        key: str | None = None,
        valid_from: str | None = None,
        target_user_id: str | None = None,
        clear_fields: Sequence[str] | None = None,
        expected_revision: str | None = None,
        *,
        source: str | None = None,
        allow_explicit_edit: bool = True,
        model_origin: bool = False,
        confirm_duplicate: bool = True,
    ) -> MemoryRecord:
        """Revision-checked update; model writes preserve ownership and provenance."""
        if model_origin and expected_revision is None:
            raise ValueError("model-origin update requires expected_revision")
        if source is not None and source not in {"explicit", "implicit"}:
            raise ValueError("source must be explicit or implicit")
        if expected_revision is not None and (
            not isinstance(expected_revision, str)
            or not re.fullmatch(r"[0-9a-f]{64}", expected_revision)
        ):
            raise ValueError("expected_revision is invalid")
        if clear_fields is None:
            clear: set[str] = set()
        elif isinstance(clear_fields, (str, bytes)) or not isinstance(
            clear_fields, Sequence
        ):
            raise ValueError("clear_fields must be a list of metadata field names")
        else:
            if not all(isinstance(field, str) for field in clear_fields):
                raise ValueError("clear_fields must be a list of metadata field names")
            clear = set(clear_fields)
        allowed_clear = {"subject", "key", "valid_from"}
        if not clear <= allowed_clear:
            raise ValueError("clear_fields may contain subject, key, or valid_from")
        supplied_metadata = {
            "subject": subject,
            "key": key,
            "valid_from": valid_from,
        }
        if any(
            field in clear and supplied_metadata[field] is not None for field in clear
        ):
            raise ValueError("a metadata field cannot be updated and cleared together")

        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            current = self._owned_memory(user_id, memory_id)
            if not allow_explicit_edit and current.source == "explicit":
                raise ValueError(
                    "explicit memories require a direct user request or authenticated management editing"
                )
            if (
                expected_revision is not None
                and memory_revision(current) != expected_revision
            ):
                raise ValueError(
                    "memory changed since it was loaded; reopen it before saving"
                )
            target_user_id = target_user_id or user_id
            new_content = (
                _clean_content(content) if content is not None else current.content
            )
            new_category = (
                _clean_category(category) if category is not None else current.category
            )
            # Model-supplied origin cannot promote or demote existing records.
            effective_source = (
                current.source if model_origin else (source or current.source)
            )
            new_key = (
                None
                if "key" in clear
                else _clean_key(key)
                if key is not None
                else current.key
            )
            timestamp = dt_util.utcnow().isoformat()
            changes: dict[str, Any] = {
                "user_id": target_user_id,
                "content": new_content,
                "category": new_category,
                "source": effective_source,
                "subject": (
                    None
                    if "subject" in clear
                    else _clean_optional(subject, "subject", MAX_SUBJECT_LENGTH)
                    if subject is not None
                    else current.subject
                ),
                "key": new_key,
                "valid_from": (
                    None
                    if "valid_from" in clear
                    else _clean_timestamp(valid_from, "valid_from")
                    if valid_from is not None
                    else current.valid_from
                ),
            }
            if (
                not model_origin
                and current.source == "explicit"
                and source == "implicit"
            ):
                if any(
                    value != getattr(current, field)
                    for field, value in changes.items()
                    if field != "source"
                ):
                    raise ValueError(
                        "implicit updates cannot replace an explicitly confirmed memory"
                    )
                changes["source"] = current.source
            if all(
                value == getattr(current, field) for field, value in changes.items()
            ):
                # Validation and recovery barriers still apply to no-ops. Only
                # the regenerable cache may need an independently settled retry.
                await async_settle_owned_operation(
                    self._async_save_embedding_cache_locked()
                )
                return current
            if not model_origin and not confirm_duplicate and new_key is None:
                candidate = replace(current, **changes)
                identity = _unkeyed_edit_identity(candidate)
                if (
                    current.key is not None
                    or _unkeyed_edit_identity(current) != identity
                ) and any(
                    other.memory_id != memory_id
                    and other.user_id == candidate.user_id
                    and other.key is None
                    and _unkeyed_edit_identity(other) == identity
                    for other in self._memories.values()
                ):
                    raise DuplicateMemoryEdit
            _set_updated_at_if_substantive(current, changes, timestamp)
            updated = self._replace_record(current, **changes)
            await self._async_save_locked()
            return updated

    async def async_delete(
        self,
        user_id: str,
        memory_ids: list[str],
        *,
        expected_revisions: Mapping[str, str] | None = None,
        allow_explicit_delete: bool = True,
    ) -> int:
        """Delete scoped records, optionally validating an atomic guarded batch.

        Legacy authenticated Management calls retain their established
        best-effort missing-ID behaviour. Model-origin calls must supply a
        complete revision map; every requested target is validated under the
        lock before any record/index/cache mutation occurs.
        """
        if (
            not isinstance(memory_ids, list)
            or not memory_ids
            or len(memory_ids) > MAX_SEARCH_LIMIT
        ):
            raise ValueError(f"memory_ids must contain 1 to {MAX_SEARCH_LIMIT} IDs")
        if not all(isinstance(identity, str) and identity for identity in memory_ids):
            raise ValueError("memory_ids must contain non-empty strings")
        if expected_revisions is not None:
            if (
                not isinstance(expected_revisions, Mapping)
                or len(set(memory_ids)) != len(memory_ids)
                or set(expected_revisions) != set(memory_ids)
                or not all(
                    isinstance(revision, str)
                    and re.fullmatch(r"[0-9a-f]{64}", revision)
                    for revision in expected_revisions.values()
                )
            ):
                raise ValueError("expected_revisions must cover unique memory IDs")
        elif not allow_explicit_delete:
            raise ValueError("model-origin deletion requires expected_revisions")

        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            if expected_revisions is not None:
                for memory_id in memory_ids:
                    current = self._memories.get(memory_id)
                    if current is None or current.user_id != user_id:
                        raise ValueError("memory not found or changed; search again")
                    if not allow_explicit_delete and current.source == "explicit":
                        raise ValueError(
                            "explicit memories require a direct user request or authenticated management deletion"
                        )
                    if memory_revision(current) != expected_revisions[memory_id]:
                        raise ValueError(
                            "memory changed since it was loaded; search again"
                        )
            deleted = 0
            for memory_id in set(memory_ids):
                current = self._memories.get(memory_id)
                if current is None or current.user_id != user_id:
                    continue
                self._unindex(current)
                del self._memories[memory_id]
                self._invalidate_cached_embedding(memory_id)
                deleted += 1
            if deleted:
                await self._async_save_locked()
            return deleted

    async def async_clear(self, user_id: str, category: str | None = None) -> int:
        """Clear a user's memories, optionally within one category."""
        category_filter = _clean_category(category) if category else None
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            targets = [
                memory
                for memory in self._memories.values()
                if memory.user_id == user_id
                and (category_filter is None or memory.category == category_filter)
            ]
            for memory in targets:
                self._unindex(memory)
                del self._memories[memory.memory_id]
                self._invalidate_cached_embedding(memory.memory_id)
            if targets:
                await self._async_save_locked()
            return len(targets)

    async def async_reassign(
        self, source_scope_id: str, target_scope_id: str, memory_ids: list[str]
    ) -> dict[str, int]:
        """Move selected memories between explicit scopes and report exact counts."""
        if (
            not source_scope_id
            or not target_scope_id
            or source_scope_id == target_scope_id
        ):
            raise ValueError("different source and target scopes are required")
        if not memory_ids or len(memory_ids) > MAX_LIST_LIMIT:
            raise ValueError(f"memory_ids must contain 1 to {MAX_LIST_LIMIT} IDs")
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            requested = len(set(memory_ids))
            moved = 0
            for memory_id in set(memory_ids):
                current = self._memories.get(memory_id)
                if current is None or current.user_id != source_scope_id:
                    continue
                if current.key and (target_scope_id, current.key) in self._key_index:
                    continue
                self._replace_record(
                    current,
                    user_id=target_scope_id,
                    updated_at=dt_util.utcnow().isoformat(),
                )
                moved += 1
            if moved:
                await self._async_save_locked()
            return {
                "requested": requested,
                "reassigned": moved,
                "unchanged": requested - moved,
            }

    @property
    def needs_storage_repair(self) -> bool:
        """Return the last confirmed storage validation result."""
        return self._repair_required

    def stats(self) -> dict[str, Any]:
        """Return non-sensitive diagnostics."""
        self._ensure_initialized()
        memories = self._published_memories()
        return {
            "backend": "home_assistant_store",
            "storage_version": STORAGE_VERSION,
            "memory_storage_repair_required": self._repair_required,
            "memory_count": len(memories),
            "user_scope_count": len({m.user_id for m in memories.values()}),
            "hybrid_retrieval": self.hybrid_status(),
        }

    def scope_counts(self) -> dict[str, int]:
        """Return memory totals grouped by their exact storage owner."""
        self._ensure_initialized()
        counts: dict[str, int] = {}
        for memory in self._published_memories().values():
            counts[memory.user_id] = counts.get(memory.user_id, 0) + 1
        return counts

    def _published_memories(self) -> dict[str, MemoryRecord]:
        """Use committed facts for synchronous availability/owner diagnostics."""
        self._ensure_initialized()
        assert self._committed_state is not None
        return self._committed_state.memories

    async def async_backup_data(self) -> dict[str, Any]:
        """Return the stable durable representation used by full backups."""
        async with async_storage_lock(self._storage, self._lock):
            self._require_writable()
            return {
                "memories": [
                    _record_as_storage_dict(memory)
                    for memory in self._memories.values()
                ]
            }

    @staticmethod
    def validate_backup_data(data: Any) -> list[MemoryRecord]:
        """Validate a complete replacement without changing stored memories."""
        if not isinstance(data, Mapping) or set(data) != {"memories"}:
            raise ValueError("persistent memories are incomplete or corrupted")
        raw_memories = data["memories"]
        if (
            not isinstance(raw_memories, list)
            or len(raw_memories) > MAX_MEMORIES_PER_AGENT
        ):
            raise ValueError("persistent memory count is invalid")
        records: list[MemoryRecord] = []
        seen: set[str] = set()
        keys: set[tuple[str, str]] = set()
        for raw in raw_memories:
            record = _validate_persistent_memory_record(raw)
            if record.memory_id in seen:
                raise ValueError("persistent memory metadata is invalid")
            seen.add(record.memory_id)
            if record.key is not None:
                pair = (record.user_id, record.key)
                if pair in keys:
                    raise ValueError("duplicate canonical key in memory scope")
                keys.add(pair)
            records.append(record)
        return records

    async def async_replace_backup(self, records: list[MemoryRecord]) -> None:
        """Atomically replace all persistent memories with validated records."""
        seen_ids: set[str] = set()
        seen_keys: set[tuple[str, str]] = set()
        for record in records:
            if record.memory_id in seen_ids:
                raise ValueError("persistent memory metadata is invalid")
            seen_ids.add(record.memory_id)
            if record.key is not None:
                pair = (record.user_id, record.key)
                if pair in seen_keys:
                    raise ValueError("duplicate canonical key in memory scope")
                seen_keys.add(pair)
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            # Retain only exact local facts with valid fingerprints. Provider/model
            # space is checked at use time, including after cold recovery binds it.
            retained_cache = {
                record.memory_id: entry
                for record in records
                if self._memories.get(record.memory_id) == record
                and (entry := self._embedding_cache.get(record.memory_id)) is not None
                and entry.fingerprint == _embedding_fingerprint(record)
            }
            self._memories = {record.memory_id: record for record in records}
            self._embedding_cache = retained_cache
            self._embedding_cache_dirty = True
            self._key_index.clear()
            for record in records:
                self._index(record)
            await self._async_save_locked(replacing=True)

    def _find_duplicate(
        self, user_id: str, content: str, subject: str | None = None
    ) -> MemoryRecord | None:
        """Deduplicate only order-preserving normalized equality.

        Word overlap cannot establish equivalence: preferences, negation and
        numbers matter.
        """
        normalized = _fact_equality(content)
        matches = [
            memory
            for memory in self._memories.values()
            if memory.user_id == user_id
            and _fact_equality(memory.content) == normalized
            and (
                not subject
                or not memory.subject
                or _subject_identity(memory.subject) == _subject_identity(subject)
            )
        ]
        # Missing subject metadata is compatible, not evidence that a candidate
        # can be excluded. Never let dictionary order choose an existing identity.
        if len(matches) > 1:
            raise ValueError(
                "Multiple existing memories could match this addition; no changes made. "
                "Open the intended memory and use Update to edit its metadata."
            )
        return matches[0] if matches else None

    def _find_unique_unkeyed_duplicate(
        self,
        user_id: str,
        content: str,
        subject: str | None = None,
        valid_from: str | None = None,
    ) -> MemoryRecord | None:
        """Find one unkeyed exact fact without crossing canonical identities.

        Multiple unkeyed facts with identical text remain ambiguous even when
        one subject matches; leave them untouched for explicit resolution.
        """
        normalized = _fact_equality(content)
        matches = [
            memory
            for memory in self._memories.values()
            if memory.user_id == user_id
            and memory.key is None
            and _fact_equality(memory.content) == normalized
        ]
        if len(matches) != 1:
            return None
        candidate = matches[0]
        if (
            subject
            and candidate.subject
            and _subject_identity(subject) != _subject_identity(candidate.subject)
        ):
            return None
        if (
            valid_from is not None
            and candidate.valid_from is not None
            and not _same_validity_instant(valid_from, candidate.valid_from)
        ):
            return None
        return candidate

    def _find_exact_proposal_candidates(
        self,
        user_id: str,
        content: str,
        subject: str | None,
        valid_from: str | None,
    ) -> list[MemoryRecord]:
        """Find literal model-proposal duplicates without semantic inference.

        A different explicit subject or known validity date establishes distinct
        facts. An omitted field is not proof of a different identity, so retain
        an exact-content conflict rather than silently multiplying records.
        All matches are scoped to this owner; the caller publishes candidate
        data only when read access is independently authorized.
        """
        normalized = _fact_equality(content)
        matches = [
            memory
            for memory in self._memories.values()
            if memory.user_id == user_id
            and _fact_equality(memory.content) == normalized
            and not (
                subject
                and memory.subject
                and _subject_identity(subject) != _subject_identity(memory.subject)
            )
            and not (
                valid_from is not None
                and memory.valid_from is not None
                and not _same_validity_instant(valid_from, memory.valid_from)
            )
        ]
        return sorted(matches, key=lambda memory: memory.memory_id)

    def _owned_memory(self, user_id: str, memory_id: str) -> MemoryRecord:
        memory = self._memories.get(memory_id)
        if memory is None or memory.user_id != user_id:
            raise ValueError("memory not found")
        return memory

    def _assert_key_available(self, memory: MemoryRecord) -> None:
        """Reject a key collision before any derived index is mutated."""
        if memory.key is None:
            return
        existing = self._key_index.get((memory.user_id, memory.key))
        if existing is not None and existing != memory.memory_id:
            raise ValueError("canonical key already exists in this memory scope")

    def _index(self, memory: MemoryRecord) -> None:
        self._assert_key_available(memory)
        if memory.key:
            self._key_index[(memory.user_id, memory.key)] = memory.memory_id

    def _unindex(self, memory: MemoryRecord) -> None:
        if memory.key:
            pair = (memory.user_id, memory.key)
            if self._key_index.get(pair) == memory.memory_id:
                self._key_index.pop(pair, None)

    def _replace_record(self, current: MemoryRecord, **changes: Any) -> MemoryRecord:
        updated = replace(current, **changes)
        self._assert_key_available(updated)
        embedding_changed = _embedding_fingerprint(updated) != _embedding_fingerprint(
            current
        )
        if updated == current:
            return current
        self._unindex(current)
        self._memories[current.memory_id] = updated
        self._index(updated)
        if embedding_changed:
            self._invalidate_cached_embedding(current.memory_id)
        return updated

    def _snapshot_mutation_state(self) -> _MemoryMutationSnapshot:
        """Capture live structures so a rejected durable write can be rolled back."""
        return _MemoryMutationSnapshot(
            memories=dict(self._memories),
            key_index=dict(self._key_index),
            embedding_cache=dict(self._embedding_cache),
            embedding_cache_dirty=self._embedding_cache_dirty,
        )

    def _restore_mutation_state(self, snapshot: _MemoryMutationSnapshot) -> None:
        """Restore the last successfully committed live structures."""
        self._memories = dict(snapshot.memories)
        self._key_index = dict(snapshot.key_index)
        self._embedding_cache = dict(snapshot.embedding_cache)
        self._embedding_cache_dirty = snapshot.embedding_cache_dirty

    def _embedding_capacity_limited(self, width: int) -> bool:
        slots = MAX_CACHED_EMBEDDING_VALUES // width
        return (
            len(self._memories) > slots
            and sum(
                memory.user_id != ANONYMOUS_USER_ID
                for memory in self._memories.values()
            )
            > slots
        )

    def _embedding_capacity_targets(self, width: int) -> set[str] | None:
        """Allocate fixed slots across owners, preferring recent additions."""
        slots = MAX_CACHED_EMBEDDING_VALUES // width
        if len(self._memories) <= slots:
            return None
        by_owner: dict[str, list[str]] = {}
        # Authoritative storage preserves insertion order across restarts.
        for memory in reversed(self._memories.values()):
            if memory.user_id != ANONYMOUS_USER_ID:
                by_owner.setdefault(memory.user_id, []).append(memory.memory_id)
        owners = deque(map(iter, by_owner.values()))
        selected: set[str] = set()
        while owners and len(selected) < slots:
            owner = owners.popleft()
            if (memory_id := next(owner, None)) is not None:
                selected.add(memory_id)
                owners.append(owner)
        return selected

    def _trim_embedding_capacity(self, targets: set[str] | None) -> None:
        if targets is not None:
            for memory_id in self._embedding_cache.keys() - targets:
                self._invalidate_cached_embedding(memory_id)

    async def _async_refresh_missing_embeddings(
        self,
        scope_ids: Sequence[str],
        *,
        category_filter: str | None = None,
        dimensions: int | None = None,
        provider_model: str | None = None,
        batch_budget: Iterator[int] | None = None,
        deadline: float | None = None,
        on_progress: Callable[[], None] | None = None,
    ) -> bool:
        provider = self._embedding_provider
        if provider is None:
            return False
        if deadline is None:
            deadline = (
                asyncio.get_running_loop().time() + INTERACTIVE_SEARCH_EMBEDDING_SECONDS
            )
        model = self._embedding_model
        space_id = self._embedding_space_id
        retry_identity = self._embedding_retry_identity
        allowed_scopes = set(scope_ids) - {ANONYMOUS_USER_ID}
        async with async_storage_lock(self._storage, self._lock):
            self._ensure_initialized()
            if (
                self._embedding_provider is not provider
                or self._embedding_retry_identity != retry_identity
            ):
                return False
            # Only local cache metadata is inspected globally. Document requests
            # below are still restricted to this caller's readable corpus.
            for memory_id, entry in list(self._embedding_cache.items()):
                if (
                    entry.model != model
                    or entry.space_id != space_id
                    or (dimensions is not None and len(entry.vector) != dimensions)
                    or (
                        dimensions is not None
                        and entry.provider_model != provider_model
                    )
                ):
                    self._invalidate_cached_embedding(memory_id)
            eligible = {
                memory.memory_id: memory
                for memory in self._memories.values()
                if memory.user_id in allowed_scopes
                and (category_filter is None or memory.category == category_filter)
            }
            planning_width = dimensions or max(
                (len(entry.vector) for entry in self._embedding_cache.values()),
                default=0,
            )
            targets = self._embedding_capacity_targets(
                planning_width or MAX_EMBEDDING_DIMENSIONS // 2
            )
            if planning_width:
                self._trim_embedding_capacity(targets)

            def missing_targets() -> list[MemoryRecord]:
                return [
                    memory
                    for memory in eligible.values()
                    if self._memories.get(memory.memory_id) == memory
                    and (targets is None or memory.memory_id in targets)
                    and self._cached_embedding(
                        memory, dimensions=dimensions, provider_model=provider_model
                    )
                    is None
                ]

            if planning_width:
                missing = missing_targets()
            else:
                # Preserve the normal first batch size while putting likely
                # winners first when the document width is still unknown.
                missing = list(eligible.values())
                cold_targets = targets
                if cold_targets:
                    missing.sort(
                        key=lambda memory: memory.memory_id not in cold_targets
                    )
                elif cold_targets is not None:
                    missing.reverse()

        def provider_is_current() -> bool:
            return (
                self._embedding_provider is provider
                and self._embedding_model == model
                and self._embedding_space_id == space_id
                and self._embedding_retry_identity == retry_identity
            )

        try:
            batch_model = provider_model
            observed_width = dimensions
            offset = 0
            while offset < len(missing):
                if not provider_is_current():
                    return False
                count = EMBEDDING_CACHE_BATCH_SIZE
                if planning_width:
                    room = MAX_CACHED_EMBEDDING_VALUES - sum(
                        len(entry.vector) for entry in self._embedding_cache.values()
                    )
                    count = min(count, room // planning_width)
                if count <= 0:
                    # Keep this scope's cached subset stable across searches.
                    break
                if batch_budget is not None and next(batch_budget, None) is None:
                    raise _EmbeddingPreparationBudgetExhausted
                batch = missing[offset : offset + count]
                result = await _async_embed_until(
                    provider, [_embedding_text(memory) for memory in batch], deadline
                )
                vectors = result.vectors
                if (
                    observed_width is not None
                ) and result.provider_model != batch_model:
                    raise ValueError(
                        "embedding provider returned incompatible model identities"
                    )
                batch_model = result.provider_model
                if len(vectors) != len(batch):
                    raise ValueError(
                        "embedding provider returned the wrong number of vectors"
                    )
                cleaned_vectors = clean_embedding_vectors(vectors)
                width = len(cleaned_vectors[0])
                if observed_width is not None and width != observed_width:
                    raise ValueError(
                        "embedding provider returned incompatible document and query dimensions"
                    )
                observed_width = width
                async with async_storage_lock(self._storage, self._lock):
                    if not provider_is_current():
                        return False
                    replan = width != planning_width
                    if replan:
                        planning_width = width
                        targets = self._embedding_capacity_targets(width)
                        self._trim_embedding_capacity(targets)
                    room = MAX_CACHED_EMBEDDING_VALUES - sum(
                        len(entry.vector) for entry in self._embedding_cache.values()
                    )
                    installed = False
                    for memory, cleaned in zip(batch, cleaned_vectors, strict=True):
                        current = self._memories.get(memory.memory_id)
                        if (
                            current is None
                            or (
                                targets is not None and current.memory_id not in targets
                            )
                            or current.user_id != memory.user_id
                            or current.user_id not in allowed_scopes
                            or _embedding_fingerprint(current)
                            != _embedding_fingerprint(memory)
                            or self._cached_embedding(
                                current,
                                dimensions=dimensions,
                                provider_model=provider_model,
                            )
                            is not None
                        ):
                            continue
                        if len(cleaned) > room:
                            break
                        room -= len(cleaned)
                        self._embedding_cache[memory.memory_id] = EmbeddingCacheEntry(
                            model=model,
                            space_id=space_id,
                            provider_model=result.provider_model,
                            fingerprint=_embedding_fingerprint(memory),
                            vector=cleaned,
                        )
                        self._embedding_cache_dirty = True
                        installed = True
                    if installed and on_progress is not None:
                        on_progress()
                    if replan:
                        missing = missing_targets()
                        offset = 0
                    else:
                        offset += len(batch)
        finally:
            # Save once per refill, including progress before a failed batch.
            # A warm scope still retries a previous failed save after cooldown.
            async with async_storage_lock(self._storage, self._lock):
                if provider_is_current():
                    await async_settle_owned_operation(
                        self._async_save_embedding_cache_locked()
                    )
        return provider_is_current()

    async def _async_save_locked(self, *, replacing: bool = False) -> None:
        """Settle writes and rebuild memory indexes from authoritative storage."""
        if self._repair_required and not replacing:
            self._restore_committed_state()
            raise StorageRepairRequired("Persistent Memory")

        def commit() -> None:
            self._remember_committed_state()
            if replacing:
                self._repair_required = False
                report_storage_repair(self._storage, False)

        await _async_settle_transactional_save(
            self._async_persist_locked(),
            self._restore_committed_state,
            commit,
            self._async_reconcile_failed_save,
            self._invalidate_after_unreadable_store,
            reconcile_committed_state=(
                self._async_save_embedding_cache_locked
                if self._embedding_cache_dirty
                else None
            ),
        )

    async def _async_reconcile_failed_save(self) -> None:
        """Reload validated facts and rebuild indexes after an ambiguous write."""
        disk_state = PersistentMemory(self._storage, self._embedding_cache_storage)
        await disk_state.async_initialize(persist_migrations=False)
        self._repair_required = disk_state._repair_required
        self._restore_mutation_state(disk_state._snapshot_mutation_state())
        self._embedding_cache_write_failed = disk_state._embedding_cache_write_failed
        self._embedding_cache_retry_at = disk_state._embedding_cache_retry_at
        self._initialized = True
        self._committed_state = self._snapshot_mutation_state()

    def _invalidate_after_unreadable_store(self) -> None:
        """Block memory operations when persisted facts cannot be validated."""
        self._memories.clear()
        self._key_index.clear()
        self._embedding_cache.clear()
        self._embedding_cache_dirty = False
        self._initialized = False
        self._committed_state = None

    async def _async_persist_locked(self) -> None:
        """Write durable facts independently of the regenerable embedding cache."""
        await self._storage.async_save(
            {
                "memories": [
                    _record_as_storage_dict(memory)
                    for memory in self._memories.values()
                ]
            }
        )

    def _remember_committed_state(self) -> None:
        self._committed_state = self._snapshot_mutation_state()

    def _restore_committed_state(self) -> None:
        if self._committed_state is not None:
            self._restore_mutation_state(self._committed_state)
            # Embeddings are regenerable; a failed durable mutation invalidates them.
            self._embedding_cache.clear()
            self._embedding_cache_dirty = True

    def _cached_embedding(
        self,
        memory: MemoryRecord,
        *,
        dimensions: int | None = None,
        provider_model: str | None = None,
    ) -> Sequence[float] | None:
        entry = self._embedding_cache.get(memory.memory_id)
        if (
            entry is None
            or entry.model != self._embedding_model
            or entry.space_id != self._embedding_space_id
            or (dimensions is not None and len(entry.vector) != dimensions)
            or (dimensions is not None and entry.provider_model != provider_model)
            or entry.fingerprint != _embedding_fingerprint(memory)
        ):
            return None
        return entry.vector

    def _invalidate_cached_embedding(self, memory_id: str) -> None:
        if self._embedding_cache.pop(memory_id, None) is not None:
            self._embedding_cache_dirty = True

    async def _async_load_embedding_cache_locked(
        self, *, persist_cleanup: bool
    ) -> None:
        if self._embedding_cache_storage is None:
            return
        try:
            data = await self._embedding_cache_storage.async_load()
            (
                self._embedding_cache,
                self._embedding_cache_dirty,
            ) = await asyncio.to_thread(
                _prepare_stored_embedding_cache, data, self._memories
            )
        except Exception as err:
            self._embedding_cache.clear()
            log_handled_failure(
                _LOGGER,
                "Persistent memory embedding cache is unavailable; it will regenerate",
                err,
            )
            return
        if persist_cleanup and self._embedding_cache_dirty:
            await async_settle_owned_operation(
                self._async_save_embedding_cache_locked()
            )

    async def _async_save_embedding_cache_locked(self) -> bool:
        if not self._embedding_cache_dirty:
            return True
        if monotonic() < self._embedding_cache_retry_at:
            return False
        if self._embedding_cache_storage is None:
            self._embedding_cache_dirty = False
            if self._initialized:
                self._committed_state = self._snapshot_mutation_state()
            return True
        try:
            payload = await asyncio.to_thread(
                _embedding_cache_payload,
                dict(self._embedding_cache),
                frozenset(self._memories),
            )
            await self._embedding_cache_storage.async_save(payload)
            self._embedding_cache_dirty = False
            if self._embedding_cache_write_failed:
                _LOGGER.info(
                    "Persistent memory embedding cache save no longer reports a failure"
                )
            self._embedding_cache_write_failed = False
            self._embedding_cache_retry_at = 0.0
            if self._initialized:
                self._committed_state = self._snapshot_mutation_state()
            return True
        except Exception as err:
            if not self._embedding_cache_write_failed:
                log_handled_failure(
                    _LOGGER,
                    "Persistent memory embedding cache could not be saved; current in-memory "
                    "vectors remain usable. Cache persistence will retry on demand after a cooldown",
                    err,
                )
            self._embedding_cache_write_failed = True
            self._embedding_cache_retry_at = monotonic() + EMBEDDING_CACHE_RETRY_SECONDS
            return False

    def _set_hybrid_status(
        self,
        status: str,
        reason: str | None = None,
        *,
        error_type: str | None = None,
        partial_coverage: bool = False,
        capacity_limited: bool = False,
    ) -> None:
        if (
            status == "active"
            and self._hybrid_status.get("status") == "lexical_fallback"
        ):
            _LOGGER.info(
                "Hybrid memory semantic retrieval recovered model=%s",
                self._embedding_model,
            )
        self._hybrid_status = {
            "configured": self._embedding_provider is not None,
            "status": status,
            "model": self._embedding_model,
            **({"partial_coverage": True} if partial_coverage else {}),
            **({"capacity_limited": True} if capacity_limited else {}),
            **({"reason": reason} if reason is not None else {}),
            **({"error_type": error_type} if error_type is not None else {}),
        }

    def _require_writable(self) -> None:
        self._ensure_initialized()
        if self._repair_required:
            raise StorageRepairRequired("Persistent Memory")

    def _ensure_initialized(self) -> None:
        store = getattr(self._storage, "_store", None)
        if isinstance(store, PropagatingWriteStore):
            store.require_available()
        if not self._initialized:
            raise RuntimeError("persistent memory has not been initialized")


_MEMORY_MANAGERS = f"{DOMAIN}.memory_managers"


def get_memory_mode(options: dict[str, Any] | Any) -> str:
    """Return the memory mode, interpreting legacy settings when necessary."""
    configured = options.get(CONF_MEMORY_MODE)
    if configured in MEMORY_MODES:
        return str(configured)
    if not options.get(CONF_MEMORY_ENABLED, DEFAULT_MEMORY_ENABLED):
        return MEMORY_MODE_OFF
    if options.get(CONF_MEMORY_AUTO_CREATE, DEFAULT_MEMORY_AUTO_CREATE):
        return MEMORY_MODE_AUTOMATIC
    return MEMORY_MODE_MANUAL


def memory_enabled(options: dict[str, Any] | Any) -> bool:
    """Return whether persistent memory is enabled for an agent."""
    return get_memory_mode(options) != MEMORY_MODE_OFF


def automatic_memory_enabled(options: dict[str, Any] | Any) -> bool:
    """Return whether the model may create memories proactively."""
    return get_memory_mode(options) == MEMORY_MODE_AUTOMATIC


def get_loaded_memory(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> PersistentMemory | None:
    """Return the retained manager without creating or initializing it."""
    managers: dict[tuple[str, str], PersistentMemory] = hass.data.get(
        _MEMORY_MANAGERS, {}
    )
    return managers.get((entry_id, subentry_id))


async def async_get_memory(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> PersistentMemory:
    """Get the shared in-process manager for a conversation agent."""
    managers: dict[tuple[str, str], PersistentMemory] = hass.data.setdefault(
        _MEMORY_MANAGERS, {}
    )
    key = (entry_id, subentry_id)
    if key not in managers:
        managers[key] = PersistentMemory(
            HomeAssistantMemoryStorage(hass, entry_id, subentry_id),
            HomeAssistantEmbeddingCacheStorage(hass, entry_id, subentry_id),
        )
    manager = managers[key]
    await manager.async_initialize()
    return manager


def memory_user_id(context: Any) -> str:
    """Resolve Home Assistant's authenticated user scope."""
    ha_context = getattr(context, "context", None)
    return getattr(ha_context, "user_id", None) or ANONYMOUS_USER_ID


def memory_as_dict(
    memory: MemoryRecord,
    *,
    include_scope: bool = False,
    personal_scope_id: str | None = None,
    include_revision: bool = False,
) -> dict[str, Any]:
    """Serialize a memory, exposing its owner only to explicit admin callers."""
    result = {
        "memory_id": memory.memory_id,
        "content": memory.content,
        "category": memory.category,
        "source": memory.source,
        "created_at": memory.created_at,
        "updated_at": memory.updated_at,
        "subject": getattr(memory, "subject", None),
        "key": getattr(memory, "key", None),
        "valid_from": getattr(memory, "valid_from", None),
    }
    if include_revision:
        result["revision"] = memory_revision(memory)
    if include_scope:
        owner = getattr(memory, "user_id", personal_scope_id)
        result["scope_id"] = owner
        result["scope"] = (
            "Personal"
            if personal_scope_id == owner
            else "Shared household"
            if owner == "shared:household"
            else "Personal"
        )
    return result


def _unkeyed_edit_identity(memory: MemoryRecord) -> tuple[Any, ...]:
    return (
        memory.user_id,
        _fact_equality(memory.content),
        memory.category,
        memory.source,
        memory.subject,
        stored_timestamp_instant(memory.valid_from) if memory.valid_from else None,
    )


def memory_revision(memory: MemoryRecord) -> str:
    """Return a stable optimistic-concurrency token for substantive memory state."""
    payload = json.dumps(
        [
            memory.memory_id,
            memory.user_id,
            memory.content,
            memory.category,
            memory.source,
            memory.subject,
            memory.key,
            memory.valid_from,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


MEMORY_OPTIONAL_ARGUMENTS = {
    "add": frozenset({"subject", "key", "valid_from", "scope", "intent"}),
    "upsert": frozenset({"subject", "key", "valid_from", "scope", "intent"}),
    "search": frozenset(
        {"category", "scope", "offset", "limit", "ranking", "ranking_revision"}
    ),
    "list": frozenset({"category", "scope", "offset", "limit"}),
    "update": frozenset(
        {
            "source",
            "content",
            "category",
            "subject",
            "key",
            "valid_from",
            "scope",
            "intent",
            "clear_fields",
        }
    ),
    "delete": frozenset({"scope", "intent"}),
}


def memory_tools() -> list[dict[str, Any]]:
    """Return internal function definitions for persistent memory."""
    tools = [
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "add"),
                "description": "Store one concise, durable fact for the current user.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {
                            "type": "string",
                            "description": "Concise self-contained fact, not transcript text.",
                        },
                        "category": {
                            "type": "string",
                            "description": "Short flexible category such as preferences or devices.",
                        },
                        "source": {
                            "type": "string",
                            "enum": ["explicit", "implicit"],
                            "description": "Descriptive provenance only; use intent for the operation decision.",
                        },
                        **_memory_metadata_schema(include_scope=True),
                        **_memory_intent_schema(),
                    },
                    "required": ["content", "category", "source"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "add"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "upsert"),
                "description": (
                    "Propose a NEW durable fact; never overwrite or bypass a conflict by changing "
                    "keys. needs_resolution means no write; search and decide what the facts mean."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string"},
                        "category": {"type": "string"},
                        "source": {
                            "type": "string",
                            "enum": ["explicit", "implicit"],
                            "description": (
                                "Descriptive origin only; explicit is not model authorization."
                            ),
                        },
                        "subject": {
                            "type": "string",
                            "description": (
                                "Specific person, device or item the assertion concerns; never infer "
                                "another person's preference."
                            ),
                        },
                        "key": {
                            "type": "string",
                            "maxLength": MAX_KEY_LENGTH,
                            "pattern": r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*$",
                            "description": (
                                "Stable canonical identifier for this exact subject; never change it "
                                "to evade a conflict."
                            ),
                        },
                        "valid_from": {
                            "type": "string",
                            "description": "ISO 8601 time when the fact became true, if known.",
                        },
                        "scope": {"type": "string", "enum": ["personal", "household"]},
                        **_memory_intent_schema(),
                    },
                    "required": ["content", "category", "source"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "upsert"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "search"),
                "description": (
                    "Find relevant facts for answers and before proposing or correcting. Rankings are "
                    "candidates, not semantic matches; absence is not proof of novelty."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "minLength": 1},
                        "offset": {"type": "integer", "minimum": 0, "default": 0},
                        "ranking": {
                            "type": "string",
                            "enum": ["lexical", "hybrid"],
                            "description": "Omit ranking on the first page. For more results, keep the query and filters, copy the returned ranking and set offset to next_offset.",
                        },
                        "ranking_revision": {
                            "type": "string",
                            "description": "Omit on the first page. Copy ranking_revision only when continuing a hybrid page. If it expires, restart at offset 0.",
                        },
                        "category": {"type": "string"},
                        "scope": {"type": "string", "enum": ["personal", "household"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "search"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "list"),
                "description": "Browse existing facts, their provenance and exact revisions.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "category": {"type": "string"},
                        "scope": {"type": "string", "enum": ["personal", "household"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                        "offset": {"type": "integer", "minimum": 0},
                    },
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "list"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "update"),
                "description": (
                    "Correct a scoped record using its exact ID and current revision. "
                    "Use intent=user_request for a current user correction request, or automatic "
                    "for clear corrections in Automatic mode. If scope is omitted, the exact readable "
                    "record determines the scope. Use personal or household to select it explicitly."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "memory_id": {
                            "type": "string",
                            "description": "Exact ID of the record found in this scope, not a similar record.",
                        },
                        "expected_revision": {
                            "type": "string",
                            "pattern": "^[0-9a-f]{64}$",
                            "description": (
                                "Current revision from memory_search, memory_list or opening context; "
                                "never guess."
                            ),
                        },
                        "source": {
                            "type": "string",
                            "enum": ["explicit", "implicit"],
                            "description": "Legacy descriptive origin only; cannot authorize edits or change provenance.",
                        },
                        "content": {"type": "string"},
                        "category": {"type": "string"},
                        **_memory_metadata_schema(include_scope=True),
                        **_memory_intent_schema(),
                        "clear_fields": {
                            "type": "array",
                            "items": {
                                "type": "string",
                                "enum": ["subject", "key", "valid_from"],
                            },
                            "minItems": 1,
                            "maxItems": 3,
                            "description": "Optional metadata fields to clear explicitly.",
                        },
                    },
                    "required": ["memory_id", "expected_revision"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "update"},
        },
        {
            "spec": {
                "name": runtime_function_tool_name("memory", "delete"),
                "description": (
                    "Delete only specifically identified scoped records using their exact "
                    "IDs and fresh revisions. Set intent=user_request for current user requests, "
                    "or automatic for clear obsolete facts in Automatic mode. Omitted scope follows the exact "
                    "readable targets. Use separate calls for personal and household targets. "
                    "Confirm before broad deletion."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "targets": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "memory_id": {"type": "string"},
                                    "expected_revision": {
                                        "type": "string",
                                        "pattern": "^[0-9a-f]{64}$",
                                    },
                                },
                                "required": ["memory_id", "expected_revision"],
                                "additionalProperties": False,
                            },
                            "minItems": 1,
                            "maxItems": 50,
                        },
                        "scope": {"type": "string", "enum": ["personal", "household"]},
                        **_memory_intent_schema(),
                    },
                    "required": ["targets"],
                    "additionalProperties": False,
                },
            },
            "function": {"type": "memory", "operation": "delete"},
        },
    ]
    return nullable_memory_tool_arguments(tools, MEMORY_OPTIONAL_ARGUMENTS)


def _memory_intent_schema() -> dict[str, Any]:
    return {
        "intent": {
            "type": "string",
            "enum": ["automatic", "user_request"],
            "description": (
                "Your interpretation: user_request only when the current user asks "
                "to modify persistent Memory in the target scope; otherwise automatic. "
                "Not proof of consent. Omission means automatic; source never authorizes."
            ),
        }
    }


def _memory_metadata_schema(*, include_scope: bool) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "subject": {"type": "string"},
        "key": {
            "type": "string",
            "maxLength": MAX_KEY_LENGTH,
            "pattern": r"^[a-z0-9_-]+(?:\.[a-z0-9_-]+)*$",
            "description": (
                "Optional stable lowercase identifier such as pet.oscar.breed. "
                "Use only a-z, 0-9, underscore, hyphen, and dot-separated components."
            ),
        },
        "valid_from": {
            "type": "string",
            "description": "ISO 8601 time when the fact became true, if known.",
        },
    }
    if include_scope:
        schema["scope"] = {"type": "string", "enum": ["personal", "household"]}
    return schema


def _browse_page(
    owned: list[MemoryRecord],
    query: str,
    limit: int,
    offset: int,
) -> tuple[list[MemoryRecord], int]:
    """Rank complete phrases, typed prefixes, then separated words by recency."""
    folded = unicodedata.normalize("NFC", str(query)).casefold()
    terms = browse_terms(str(query))
    variants = browse_variants(terms)
    exact: list[MemoryRecord] = []
    partial: list[MemoryRecord] = []
    separated: list[MemoryRecord] = []
    alternatives: list[MemoryRecord] = []
    for memory in owned:
        text = unicodedata.normalize(
            "NFC",
            " ".join(
                (
                    memory.content,
                    memory.category,
                    memory.source,
                    memory.subject or "",
                    memory.key or "",
                )
            ),
        ).casefold()
        if folded in text:
            if len(terms) < 2 or bounded_phrase(folded, text):
                exact.append(memory)
                continue
            if phrase_offset(folded, text, allow_partial_end=True) >= 0:
                partial.append(memory)
                continue
        if len(terms) > 1 or (
            variants
            and not exact
            and not separated
            and (not text.isascii() or not folded.isascii())
        ):
            words = set(lexical_tokens(text))
            if terms <= words:
                separated.append(memory)
            elif (
                variants
                and not exact
                and not separated
                and variants <= {browse_spelling(word) for word in words}
            ):
                alternatives.append(memory)
    for group in (exact, partial, separated, alternatives):
        group.sort(
            key=lambda item: stored_timestamp_instant(item.updated_at), reverse=True
        )
    matches = (exact + partial + separated) or alternatives
    return matches[offset : offset + limit], len(matches)


def _token_list(value: str) -> list[str]:
    from .retrieval_text import cjk_terms, lexical_terms

    normalized = unicodedata.normalize("NFC", value).casefold().replace("\u2019", "'")
    normalized = re.sub(r"(?<=\w)'s\b|(?<=s)'(?=\W|$)", "", normalized)
    terms = [
        _stem(token) for token in lexical_terms(normalized) if token not in _STOP_WORDS
    ]
    return terms + sorted(cjk_terms(normalized) - set(terms))


def _tokens(value: str) -> set[str]:
    """Return fresh mutable tokens from the immutable lexical cache."""
    return set(_cached_memory_tokens(value))


@lru_cache(maxsize=20_000)
def _cached_memory_record_terms(memory: MemoryRecord) -> tuple[str, ...]:
    return tuple(
        _token_list(
            " ".join(
                filter(
                    None, (memory.content, memory.category, memory.subject, memory.key)
                )
            )
        )
    )


@lru_cache(maxsize=20_000)
def _cached_memory_record_token_set(memory: MemoryRecord) -> frozenset[str]:
    """Return the immutable token membership set for one memory revision."""
    return frozenset(_cached_memory_record_terms(memory))


def _snapshot_embedding(
    memory: MemoryRecord,
    cache: Mapping[str, EmbeddingCacheEntry],
    model: str,
    space: str,
    provider_model: tuple[str | None] | None,
    width: int,
) -> Sequence[float] | None:
    entry = cache.get(memory.memory_id)
    if (
        entry is None
        or entry.model != model
        or entry.space_id != space
        or (provider_model is not None and entry.provider_model != provider_model[0])
        or len(entry.vector) != width
        or entry.fingerprint != _embedding_fingerprint(memory)
    ):
        return None
    return entry.vector


_RECALL_SUBJECT_PREFIX = re.compile(
    r"^(?:(?:where|what|when|who)(?: is| are| was| were|'s)"
    r"|where (?:can i find|do i keep|did i put)) "
    r"(?:(?:the|my|our) )?"
)


def _exact_recall_topic(topic: str, normalized_query: str) -> str:
    """Require the whole subject, without counting stems or aliases twice."""
    phrase = _RECALL_SUBJECT_PREFIX.sub("", topic)
    if phrase == normalized_query:
        # The existing full-query phrase check already covers this case.
        return ""
    words = phrase.split()
    if len(words) == 1:
        # A complete equipment label or code is useful even on its own.
        label = words[0]
        if len(label) >= 4 and any(char.isdigit() for char in label):
            return phrase
    anchors = {_stem(word) for word in words if word not in _STOP_WORDS}
    anchors.difference_update(_AUTOMATIC_MEMORY_FILLER_TERMS)
    return phrase if len(anchors) >= 2 else ""


def _contains_subject(terms: Sequence[str], subject: Sequence[str]) -> bool:
    """Require every term in order, allowing intervening words in the fact."""
    remaining = iter(terms)
    return all(word in remaining for word in subject)


def _focused_question(query: str) -> str:
    """Score one explicit recall question independently of adjacent narration."""
    # Do not detach quoted speech, competing questions or corrections. Keep
    # every qualifier inside the question and use the original semantic vector.
    if query.count("?") != 1 or any(c in query for c in '"“”«»\uff1f'):
        return query
    before, after = query.split("?")
    question = re.split(r"(?<=[.!:])\s+", before)[-1].strip()
    if not _RECALL_SUBJECT_PREFIX.match(_normalize(question)):
        return query
    context = before.rstrip().removesuffix(question) + " " + after
    if re.match(r"\s*(?:for|in|from|with|at|on)\b", after, re.I):
        return query
    if re.search(
        r"\b(?:not|instead|except|actually|rather|ignore|forget|mean|meant|correction|"
        r"but|only|which|where|what|whose|or)\b|"
        r"\b(?:when|who)(?:\s+(?:is|are|was|were)|['\u2019]s)\b|n['\u2019]t\b",
        context,
        re.I,
    ):
        return query
    return question + "?"


def _rank_memory_snapshot(
    corpus: tuple[MemoryRecord, ...],
    query: str,
    limit: int,
    offset: int,
    query_embedding: Sequence[float] | None,
    hybrid: bool,
    embedding_cache: Mapping[str, EmbeddingCacheEntry],
    embedding_model: str,
    embedding_space_id: str,
    allow_fuzzy_only: bool = True,
    automatic_recall: bool = False,
    query_model: tuple[str | None] | None = None,
) -> list[MemoryRecord]:
    """Rank an immutable generation without holding the live store lock."""
    query = query[:MAX_MEMORY_SEARCH_QUERY_CHARACTERS]
    query_terms = _token_list(query)[:MAX_MEMORY_SEARCH_QUERY_TERMS]
    query_tokens = set(query_terms)
    query_weights = _automatic_query_weights(query_terms) if automatic_recall else None
    previous_weights = (
        _automatic_query_weights(query_terms, composed_framing=False)
        if query_weights is not None
        else None
    )
    anchor_terms = (
        {term for term in query_tokens if query_weights[term] >= 0.5}
        if query_weights
        else set()
    )
    if not corpus or (not query_tokens and not (hybrid and query_embedding)):
        return []
    topic = _recall_topic(query)
    focused = _focused_question(topic)
    subject_terms: list[str] = []
    if focused != topic:
        subject = _RECALL_SUBJECT_PREFIX.sub("", _normalize(focused)).removesuffix(
            " again"
        )
        # Count original words, not generated aliases, as independent anchors.
        if (
            len(
                {_stem(word) for word in subject.split() if word not in _STOP_WORDS}
                - _AUTOMATIC_MEMORY_FILLER_TERMS
            )
            >= 2
        ):
            subject_terms = _token_list(subject)
            topic = focused
    topic_terms = (
        _token_list(topic)[:MAX_MEMORY_SEARCH_QUERY_TERMS] if topic != query else []
    )
    # A category in the surrounding story (e.g. "home") can clear the
    # lexical threshold by itself. Only boost metadata in the actual question.
    metadata_tokens = (
        set(topic_terms) if automatic_recall and subject_terms else query_tokens
    )
    topic_weights = _bm25_term_weights(topic_terms)
    # In a tiny corpus even two exact matches can have very little IDF.
    # Preserve the existing phrase bonus for a complete, bounded subject.
    # Partial matches still have to pass the normal BM25 and topic gates.
    normalized_query = _normalize(query)
    embedded_query = has_unspaced_script(normalized_query)
    exact_topic = _exact_recall_topic(
        _normalize(topic) if topic_terms else normalized_query, normalized_query
    )
    document_data: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {}
    document_frequency = dict.fromkeys(query_tokens | topic_weights.keys(), 0)
    total_length = 0
    for memory in corpus:
        terms = _cached_memory_record_terms(memory)
        token_set = _cached_memory_record_token_set(memory)
        document_data[memory.memory_id] = (terms, token_set)
        total_length += len(terms)
        for token in token_set & document_frequency.keys():
            document_frequency[token] += 1
    average_length = max(1.0, total_length / len(corpus))
    document_count = len(corpus)
    base_bm25 = _prepare_bm25_query(
        _bm25_term_weights(query_terms), document_frequency, document_count
    )
    automatic_bm25 = _prepare_bm25_query(
        query_weights or {}, document_frequency, document_count
    )
    previous_bm25 = _prepare_bm25_query(
        previous_weights or {}, document_frequency, document_count
    )
    topic_bm25 = _prepare_bm25_query(topic_weights, document_frequency, document_count)
    fuzzy_pairs_remaining = MAX_MEMORY_FUZZY_TERM_PAIRS
    prepared_query = _prepare_cosine_query(query_embedding) if hybrid else None
    embeddings = (
        {
            memory.memory_id: vector
            for memory in corpus
            if (
                vector := _snapshot_embedding(
                    memory,
                    embedding_cache,
                    embedding_model,
                    embedding_space_id,
                    query_model,
                    len(prepared_query[0]),
                )
            )
            is not None
        }
        if prepared_query is not None
        else {}
    )
    complete_coverage = len(embeddings) == len(corpus)
    ranked: list[tuple[float, str, MemoryRecord]] = []
    for memory in corpus:
        terms, token_set = document_data[memory.memory_id]
        # Reweight framing only when the candidate matches substantial facts.
        # Otherwise retain the original score, avoiding new name-only false
        # positives from conversationally padded questions.
        previously_eligible = (
            previous_weights is not None
            and sum(
                weight
                for term, weight in previous_weights.items()
                if weight >= 0.5 and term in token_set
            )
            >= 2.5
        )
        candidate_weights = query_weights
        candidate_bm25 = automatic_bm25 if query_weights is not None else base_bm25
        if query_weights is not None and (
            sum(query_weights[term] for term in anchor_terms & token_set) < 2.5
        ):
            # New phrase discounts must not turn a previously eligible
            # weighted candidate into an unweighted threshold miss. Retain
            # the previous weights only if that same gate admitted them;
            # never give the stronger discounts to a two-anchor candidate.
            candidate_weights = previous_weights if previously_eligible else None
            candidate_bm25 = previous_bm25 if previously_eligible else base_bm25
        lexical = _score_prepared_bm25(candidate_bm25, terms, average_length)
        lexical += _metadata_bonus(metadata_tokens, memory, candidate_weights)
        previous_lexical = None
        if previously_eligible and candidate_weights != previous_weights:
            previous_lexical = _score_prepared_bm25(
                previous_bm25, terms, average_length
            ) + _metadata_bonus(metadata_tokens, memory, previous_weights)
        normalized_content = _normalize(memory.content)
        phrase_bonus = 0.0
        if (
            normalized_query
            and (embedded_query or query_tokens & token_set)
            and (
                bounded_phrase(normalized_query, normalized_content)
                or (exact_topic and bounded_phrase(exact_topic, normalized_content))
            )
        ):
            phrase_bonus = 0.35
        elif len(query_terms) > 1 and ordered_term_phrase(query_terms, terms):
            phrase_bonus = 0.18
        lexical += phrase_bonus
        # Phrase words can match the memory itself, reducing the numerator
        # as well as the denominator even when both anchor gates pass. Only
        # previously admitted weighted scores receive a compatibility floor;
        # new candidates still need the new weights and existing anchor gate.
        if previous_lexical is not None:
            previous_lexical += phrase_bonus
            if previous_lexical >= MIN_LEXICAL_RELEVANCE_SCORE:
                lexical = max(lexical, previous_lexical)
        # A standalone reminder request can drown out a strong topic match.
        # Retry the lexical score with just the topic when the full query
        # missed. Compound aliases count collectively as one anchor.
        if (
            lexical < MIN_LEXICAL_RELEVANCE_SCORE
            and topic_weights
            and (
                _contains_subject(terms, subject_terms)
                if subject_terms
                else sum(
                    weight
                    for term, weight in topic_weights.items()
                    if term in token_set
                )
                >= 2.5
            )
        ):
            topic_lexical = _score_prepared_bm25(topic_bm25, terms, average_length)
            if topic_lexical >= MIN_LEXICAL_RELEVANCE_SCORE:
                lexical = topic_lexical
        genuine_lexical = lexical
        semantic = (
            _prepared_cosine_similarity(
                prepared_query,
                embeddings.get(memory.memory_id),
            )
            if prepared_query is not None
            else None
        )
        fuzzy_pairs = len(query_tokens) * len(token_set)
        if (
            lexical <= 0
            # One edit can remove a vowel or tone mark and change the word.
            and not embedded_query
            and 0 < fuzzy_pairs <= fuzzy_pairs_remaining
            and (
                allow_fuzzy_only
                or (semantic is not None and semantic >= MIN_SEMANTIC_SIMILARITY)
            )
        ):
            fuzzy_pairs_remaining -= fuzzy_pairs
            lexical = _fuzzy_relevance(query_tokens, token_set)
        relevance = lexical
        if complete_coverage:
            relevance = 0.58 * lexical + 0.42 * max(0.0, semantic or 0.0)
        elif semantic is not None and semantic >= MIN_SEMANTIC_SIMILARITY:
            # Missing semantic evidence must not devalue a lexical match.
            relevance = max(lexical, 0.58 * lexical + 0.42 * semantic)
        if not (
            (lexical if allow_fuzzy_only else genuine_lexical)
            >= MIN_LEXICAL_RELEVANCE_SCORE
            or (semantic is not None and semantic >= MIN_SEMANTIC_SIMILARITY)
        ):
            continue
        ranked.append((relevance, memory.memory_id, memory))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [memory for _, _, memory in ranked[offset : offset + limit]]


def _bm25_term_weights(
    query_terms: Sequence[str],
    *,
    reduce_filler: bool = False,
    composed_framing: bool = True,
) -> dict[str, float]:
    """Preserve compound weights while optionally discounting auto-query framing."""
    weights = dict.fromkeys(query_terms, 1.0)
    if reduce_filler:
        # Nearly zero weight for *framing* rather than for meaning-bearing
        # controls, names, identifiers or negation. Missing query words carry
        # high IDF in BM25, so a modest 0.15 still suppresses true positives.
        for term in weights:
            if term in _AUTOMATIC_MEMORY_FILLER_TERMS:
                weights[term] = 0.03
        # These particular phrases are conversational framing, not assertions
        # about the past or control requests. Never discount "was", "might",
        # "if", "or" or "happen" globally.
        for index, term in enumerate(query_terms):
            if term == "hope" and index and query_terms[index - 1] == "was":
                weights["was"] = min(weights["was"], 0.03)
                weights["hope"] = min(weights["hope"], 0.03)
            if term == "happen" and "know" in query_terms[index + 1 : index + 3]:
                weights["happen"] = min(weights["happen"], 0.03)
        # Discount these words only in recall-framing phrases. In isolation,
        # "previously", "details" and "right" can distinguish stored facts.
        # Match the same tokenization as scoring (including stop-word removal).
        framing_positions: set[int] = set()
        for phrase in (
            (
                "help me remember",
                "something we discussed previously",
                "recall the details right now",
            )
            if composed_framing
            else ()
        ):
            framing = _token_list(phrase)
            for index in range(len(query_terms) - len(framing) + 1):
                if list(query_terms[index : index + len(framing)]) == framing:
                    framing_positions.update(range(index, index + len(framing)))
        for term in {query_terms[index] for index in framing_positions}:
            # A term also used outside framing may distinguish the question.
            if all(
                index in framing_positions
                for index, other in enumerate(query_terms)
                if other == term
            ):
                weights[term] = min(weights[term], 0.03)
    # Compound expansion must not multiply the weight of an original word.
    for term in weights:
        parts = set(term.split("-")) if "-" in term else set()
        if parts and parts <= weights.keys():
            weight = 1.0 / (len(parts) + 1)
            weights[term] = min(weights[term], weight)
            for part in parts:
                weights[part] = min(weights[part], weight)
    return weights


def _automatic_query_weights(
    query_terms: list[str], *, composed_framing: bool = True
) -> dict[str, float] | None:
    """Use lower padding weights only for long queries with real search anchors."""
    unique = set(query_terms)
    if (
        len(unique) < 8
        or len(unique - _AUTOMATIC_MEMORY_FILLER_TERMS) < 2
        or not unique & _AUTOMATIC_MEMORY_FILLER_TERMS
    ):
        return None
    return _bm25_term_weights(
        query_terms, reduce_filler=True, composed_framing=composed_framing
    )


def _bm25_score(
    query_terms: list[str],
    document_terms: Sequence[str],
    document_frequency: Mapping[str, int],
    document_count: int,
    average_length: float,
    *,
    query_weights: Mapping[str, float] | None = None,
) -> float:
    """Score BM25 with matching weighted numerator and normalization."""
    weights = (
        query_weights if query_weights is not None else _bm25_term_weights(query_terms)
    )
    prepared = _prepare_bm25_query(weights, document_frequency, document_count)
    return _score_prepared_bm25(prepared, document_terms, average_length)


def _prepare_bm25_query(
    weights: Mapping[str, float],
    document_frequency: Mapping[str, int],
    document_count: int,
) -> tuple[dict[str, float], float]:
    """Calculate corpus-dependent query weights once for all candidates."""
    weighted_idfs = {}
    max_score = 0.0
    for term, weight in weights.items():
        df = document_frequency.get(term, 0)
        weighted_idf = weight * math.log(1 + (document_count - df + 0.5) / (df + 0.5))
        weighted_idfs[term] = weighted_idf
        max_score += weighted_idf * (1.2 + 1) / (1 + 1.2 * (1 - 0.75))
    return weighted_idfs, max_score


def _score_prepared_bm25(
    prepared: tuple[dict[str, float], float],
    document_terms: Sequence[str],
    average_length: float,
) -> float:
    weighted_idfs, max_score = prepared
    if not max_score:
        return 0.0
    cached_terms = (
        document_terms if isinstance(document_terms, tuple) else tuple(document_terms)
    )
    frequencies = _cached_memory_term_frequencies(cached_terms)
    k1, b = 1.2, 0.75
    length_penalty = k1 * (1 - b + b * len(document_terms) / average_length)
    score = 0.0
    for term, weight in weighted_idfs.items():
        if tf := frequencies.get(term, 0):
            score += weight * (tf * (k1 + 1) / (tf + length_penalty))
    return score / max_score


def _metadata_bonus(
    query_tokens: set[str],
    memory: MemoryRecord,
    query_weights: Mapping[str, float] | None = None,
) -> float:
    category = _cached_memory_tokens(memory.category)
    subject = _cached_memory_tokens(memory.subject or "")
    key = _cached_memory_tokens((memory.key or "").replace(".", " "))
    if query_weights is None:
        return (
            0.10 * len(query_tokens & category)
            + 0.16 * len(query_tokens & subject)
            + 0.18 * len(query_tokens & key)
        )
    return sum(
        factor * sum(query_weights[term] for term in query_tokens & tokens)
        for factor, tokens in (
            (0.10, category),
            (0.16, subject),
            (0.18, key),
        )
    )


def _edit_distance_one(left: str, right: str) -> bool:
    if abs(len(left) - len(right)) > 1 or min(len(left), len(right)) < 4:
        return False
    if len(left) == len(right):
        different = False
        for a, b in zip(left, right, strict=True):
            if a != b:
                if different:
                    return False
                different = True
        return True
    shorter, longer = (left, right) if len(left) < len(right) else (right, left)
    index = 0
    while index < len(shorter) and shorter[index] == longer[index]:
        index += 1
    return shorter[index:] == longer[index + 1 :]


def _fuzzy_relevance(
    query_tokens: set[str], document_tokens: set[str] | frozenset[str]
) -> float:
    matches = 0
    for query in query_tokens:
        if any(
            (
                min(len(query), len(token)) >= 5
                and (query.startswith(token) or token.startswith(query))
            )
            or _edit_distance_one(query, token)
            for token in document_tokens
        ):
            matches += 1
    return 0.16 * matches / max(1, len(query_tokens))


def _cosine_similarity(
    left: Sequence[float] | None, right: Sequence[float] | None
) -> float | None:
    if not left or not right or len(left) != len(right):
        return None
    return _prepared_cosine_similarity(_prepare_cosine_query(left), right)


def _prepare_cosine_query(
    left: Sequence[float] | None,
) -> tuple[tuple[float, ...], float] | None:
    if not left:
        return None
    left_scale = max(map(abs, left))
    if not left_scale or not math.isfinite(left_scale):
        return None
    scaled = tuple(value / left_scale for value in left)
    squared = 0.0
    for value in scaled:
        squared += value * value
    return scaled, squared


def _prepared_cosine_similarity(
    prepared: tuple[tuple[float, ...], float] | None,
    right: Sequence[float] | None,
) -> float | None:
    if prepared is None or not right:
        return None
    left, left_squared = prepared
    if len(left) != len(right):
        return None
    # Scale each vector independently to bound products for extreme floats.
    right_scale = max(map(abs, right))
    if not right_scale or not math.isfinite(right_scale):
        return None
    dot = right_squared = 0.0
    for a, b in zip(left, right, strict=True):
        b /= right_scale
        dot += a * b
        right_squared += b * b
    if not math.isfinite(dot):
        return None
    cosine = dot / math.sqrt(left_squared * right_squared)
    return max(-1.0, min(1.0, cosine))


def _embedding_text(memory: MemoryRecord) -> str:
    return " | ".join(
        filter(None, (memory.subject, memory.key, memory.category, memory.content))
    )


def _embedding_fingerprint(memory: MemoryRecord) -> str:
    payload = json.dumps(
        [memory.content, memory.category, memory.subject, memory.key],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _clean_embedding(value: Any) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("embedding must be a numeric sequence")
    if not 0 < len(value) <= MAX_EMBEDDING_DIMENSIONS:
        raise ValueError("embedding is invalid")
    if not all(type(item) in (int, float) for item in value):
        raise ValueError("embedding components must be real numbers")
    try:
        result = [float(item) for item in value]
    except OverflowError as err:
        raise ValueError("embedding is invalid") from err
    if not all(math.isfinite(item) for item in result) or not any(result):
        raise ValueError("embedding is invalid")
    return result


def clean_embedding_vectors(vectors: Iterable[Sequence[float]]) -> list[list[float]]:
    """Validate intrinsic vector values and batch dimensions."""
    cleaned = [_clean_embedding(vector) for vector in vectors]
    if cleaned and any(len(vector) != len(cleaned[0]) for vector in cleaned):
        raise ValueError("embedding response returned inconsistent vector dimensions")
    return cleaned


def _prepare_stored_memories(
    data: Any,
) -> tuple[
    dict[str, MemoryRecord], dict[tuple[str, str], str], dict[str, Any] | None, bool
]:
    """Validate detached stored facts and build indices without touching live state."""
    memories: dict[str, MemoryRecord] = {}
    key_index: dict[tuple[str, str], str] = {}
    needs_save = False
    repair_required = False
    if data is None:
        raw_memories: list[Any] = []
    elif not isinstance(data, Mapping) or "memories" not in data:
        raw_memories = []
        needs_save = True
        repair_required = True
    else:
        candidate = data.get("memories")
        if not isinstance(candidate, list):
            raw_memories = []
            needs_save = True
            repair_required = True
        else:
            raw_memories = candidate
            if len(raw_memories) > MAX_MEMORIES_PER_AGENT:
                raw_memories = raw_memories[:MAX_MEMORIES_PER_AGENT]
                needs_save = True
                repair_required = True

    legacy_embeddings_found = False
    malformed = 0
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    for raw in raw_memories:
        needs_save |= isinstance(raw, Mapping) and bool(
            {"importance", "last_confirmed_at"} & raw.keys()
        )
        legacy_embeddings_found |= isinstance(raw, Mapping) and "embedding" in raw
        try:
            memory = _validate_persistent_memory_record(raw)
            if memory.memory_id in seen_ids:
                raise ValueError("duplicate persistent memory ID")
            if memory.key is not None:
                key_pair = (memory.user_id, memory.key)
                if key_pair in seen_keys:
                    raise ValueError("duplicate canonical key in memory scope")
                seen_keys.add(key_pair)
        except TypeError, ValueError:
            needs_save = True
            repair_required = True
            malformed += 1
            continue
        seen_ids.add(memory.memory_id)
        memories[memory.memory_id] = memory
        if memory.key:
            key_index[(memory.user_id, memory.key)] = memory.memory_id
    payload = (
        {"memories": [_record_as_storage_dict(memory) for memory in memories.values()]}
        if legacy_embeddings_found or needs_save
        else None
    )
    if malformed:
        _LOGGER.warning(
            "Ignoring %d malformed persistent memory %s. Check Settings → Repairs.",
            malformed,
            "record" if malformed == 1 else "records",
        )
    if repair_required:
        # Keep corruption in place, including overflow records and opaque fields.
        payload = None
    return memories, key_index, payload, repair_required


def _prepare_stored_embedding_cache(
    data: Any, memories: Mapping[str, MemoryRecord]
) -> tuple[dict[str, EmbeddingCacheEntry], bool]:
    """Keep only usable embeddings for the loaded generation of memory facts."""
    entries: dict[str, EmbeddingCacheEntry] = {}
    if data is None:
        return entries, False
    if not isinstance(data, Mapping):
        return entries, True
    raw_entries = data.get("embeddings", {})
    if not isinstance(raw_entries, Mapping):
        return entries, True
    remaining = MAX_CACHED_EMBEDDING_VALUES
    for memory_id, raw in raw_entries.items():
        if not isinstance(memory_id, str) or not isinstance(raw, Mapping):
            continue
        memory = memories.get(memory_id)
        model = raw.get("model")
        fingerprint = raw.get("fingerprint")
        if (
            memory is None
            or memory.user_id == ANONYMOUS_USER_ID
            or not isinstance(model, str)
            or not isinstance(fingerprint, str)
        ):
            continue
        try:
            if fingerprint != _embedding_fingerprint(memory):
                continue
            raw_vector = raw.get("vector")
            if isinstance(raw_vector, (list, tuple)) and len(raw_vector) > remaining:
                continue
            vector = _clean_embedding(raw_vector)
        except TypeError, ValueError, OverflowError:
            continue
        if len(vector) > remaining:
            continue
        remaining -= len(vector)
        entries[memory_id] = EmbeddingCacheEntry(
            model=model,
            fingerprint=fingerprint,
            space_id=raw.get("space_id", "")
            if isinstance(raw.get("space_id", ""), str)
            else "",
            provider_model=raw.get("provider_model")
            if isinstance(raw.get("provider_model"), str)
            else None,
            vector=vector,
        )
        if remaining == 0:
            break
    return entries, len(entries) != len(raw_entries)


def _record_as_storage_dict(memory: MemoryRecord) -> dict[str, Any]:
    return asdict(memory)


def _validate_persistent_memory_record(raw: Any) -> MemoryRecord:
    """Validate one stored record using the same contract as backup restore."""
    if not isinstance(raw, Mapping):
        raise ValueError("persistent memory record must be an object")
    try:
        record = MemoryRecord(**_migrate_raw_record(raw))
    except (TypeError, ValueError) as err:
        raise ValueError("persistent memory record is invalid") from err
    if not all(
        isinstance(value, str)
        for value in (
            record.memory_id,
            record.user_id,
            record.content,
            record.category,
            record.source,
            record.created_at,
            record.updated_at,
        )
    ):
        raise ValueError("persistent memory fields must be strings")
    if (
        not record.memory_id
        or len(record.memory_id) > 128
        or not record.user_id
        or len(record.user_id) > 128
        or record.source not in {"explicit", "implicit"}
    ):
        raise ValueError("persistent memory metadata is invalid")
    record = replace(
        record,
        content=_clean_content(record.content),
        category=_clean_category(record.category),
        subject=_clean_optional(record.subject, "subject", MAX_SUBJECT_LENGTH),
        key=_clean_key(record.key),
    )
    if (
        parse_datetime(record.created_at) is None
        or parse_datetime(record.updated_at) is None
    ):
        raise ValueError("persistent memory timestamp is invalid")
    for value in (record.valid_from,):
        if value is not None and (
            not isinstance(value, str) or parse_datetime(value) is None
        ):
            raise ValueError("persistent memory timestamp is invalid")
    return record


def _migrate_raw_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(raw)
    result.pop("importance", None)
    result.pop("last_confirmed_at", None)
    result.setdefault("subject", None)
    result.setdefault("key", None)
    result.setdefault("valid_from", None)
    result.pop("embedding", None)
    return result


def _fact_equality(value: str) -> str:
    """Normalize whitespace without discarding significant case or punctuation."""
    return " ".join(unicodedata.normalize("NFC", value).split())


@lru_cache(maxsize=20_000)
def _subject_identity(value: str | None) -> str:
    """Fold case and whitespace without erasing subject punctuation."""
    return " ".join(unicodedata.normalize("NFC", value or "").casefold().split())


@lru_cache(maxsize=20_000)
def _normalize(value: str) -> str:
    return " ".join(
        word_tokens(
            unicodedata.normalize("NFC", value).casefold().replace("\u2019", "'"),
            _TOKEN_PATTERN,
        )
    )


def _clean_content(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("content must be a string")
    value = _SPACE_PATTERN.sub(" ", value).strip()
    if not value or len(value) > MAX_CONTENT_LENGTH:
        raise ValueError(f"content must be 1 to {MAX_CONTENT_LENGTH} characters")
    return value


def _clean_category(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("category must be a string")
    value = _SPACE_PATTERN.sub(" ", value).strip()
    normalized = value.casefold()
    if not normalized or len(normalized) > MAX_CATEGORY_LENGTH:
        raise ValueError(f"category must be 1 to {MAX_CATEGORY_LENGTH} characters")
    return normalized


def _clean_optional(value: str | None, field: str, maximum: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    cleaned = _SPACE_PATTERN.sub(" ", value).strip()
    if not cleaned:
        return None
    if len(cleaned) > maximum:
        raise ValueError(f"{field} must be at most {maximum} characters")
    return cleaned


def _clean_key(value: str | None) -> str | None:
    """Validate a stable memory identifier without lossy normalization."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("key must be a string")
    if len(value) > MAX_KEY_LENGTH:
        raise ValueError(f"key must be at most {MAX_KEY_LENGTH} characters")
    if not _MEMORY_KEY_PATTERN.fullmatch(value):
        raise ValueError(
            "key must be a lowercase dot-separated identifier using only a-z, "
            "0-9, underscore, and hyphen (for example pet.oscar.breed)"
        )
    return value


def _same_validity_instant(first: str | None, second: str | None) -> bool:
    return first == second or (
        first is not None
        and second is not None
        and stored_timestamp_instant(first) == stored_timestamp_instant(second)
    )


def _clean_timestamp(value: str | None, field: str) -> str | None:
    cleaned = _clean_optional(value, field, 64)
    if cleaned is not None and parse_datetime(cleaned) is None:
        raise ValueError(f"{field} must be an ISO 8601 timestamp")
    return cleaned


def _set_updated_at_if_substantive(
    current: MemoryRecord, changes: dict[str, Any], timestamp: str
) -> None:
    substantive = {
        "user_id",
        "content",
        "category",
        "source",
        "subject",
        "key",
        "valid_from",
    }
    if any(
        field in changes and changes[field] != getattr(current, field)
        for field in substantive
    ):
        changes["updated_at"] = timestamp


@lru_cache(maxsize=20_000)
def _cached_memory_tokens(value: str) -> frozenset[str]:
    return frozenset(_token_list(value))


@lru_cache(maxsize=20_000)
def _cached_memory_term_frequencies(
    document_terms: tuple[str, ...],
) -> Mapping[str, int]:
    """Build one immutable frequency map per distinct tokenized memory document."""
    frequencies: dict[str, int] = {}
    for term in document_terms:
        frequencies[term] = frequencies.get(term, 0) + 1
    return MappingProxyType(frequencies)


def _embedding_cache_payload(
    entries: Mapping[str, EmbeddingCacheEntry], memory_ids: frozenset[str]
) -> dict[str, Any]:
    """Serialize bounded cache snapshots away from the event loop."""
    records: dict[str, Any] = {}
    remaining_values = MAX_CACHED_EMBEDDING_VALUES
    # Leave room for the HA storage envelope. Allow for worst-case JSON double
    # widths and object punctuation before allocating lists of Python floats.
    remaining_bytes = MAX_EMBEDDING_CACHE_FILE_BYTES - 1024
    for memory_id, entry in entries.items():
        width = len(entry.vector)
        if memory_id not in memory_ids or width > remaining_values:
            continue
        metadata = {
            "model": entry.model,
            "fingerprint": entry.fingerprint,
            "space_id": entry.space_id,
            "provider_model": entry.provider_model,
        }
        estimated_bytes = (
            len(json.dumps({memory_id: metadata}).encode()) + 32 * width + 32
        )
        if estimated_bytes > remaining_bytes:
            continue
        remaining_values -= width
        remaining_bytes -= estimated_bytes
        records[memory_id] = {**metadata, "vector": list(entry.vector)}
    return {"embeddings": records}
