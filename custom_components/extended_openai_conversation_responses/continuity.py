"""Provider-neutral continuity across separate Assist invocations."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, cast
from uuid import uuid4

from homeassistant.components import conversation
from homeassistant.components.conversation.chat_log import current_chat_log
from homeassistant.helpers.chat_session import ChatSession, current_session
from homeassistant.util import dt as dt_util

from .const import (
    CONVERSATION_CONTINUITY_DEVICE,
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
)
from .conversation_id_ownership import (
    conversation_id_is_owned,
    retain_unclaimed_chat_log,
)
from .conversation_ids import (
    GUEST_CONTINUITY_NAMESPACE as GUEST_CONTINUITY_NAMESPACE,
    GUEST_CONVERSATION_ID_PREFIX,
    create_conversation_id,
)
from .exceptions import NestedConversationRejected
from .memory_explanation import MemoryUse
from .scope import ResolvedDataScope


@dataclass(slots=True)
class _ProcessingConversation:
    manager: object
    conversation_id: str | None
    claimed_conversation_id: str | None
    active: bool = True


_PROCESSING_CONVERSATIONS: ContextVar[tuple[_ProcessingConversation, ...]] = ContextVar(
    "eoai_processing_conversations", default=()
)


@dataclass(slots=True)
class _ChatLogAdmission:
    source: conversation.ChatLog
    source_owned: bool
    claimed: bool = False
    active: bool = True


_CHAT_LOG_ADMISSIONS: ContextVar[tuple[_ChatLogAdmission | None, ...]] = ContextVar(
    "eoai_chat_log_admissions", default=()
)


@contextmanager
def chat_log_admission_scope(
    source: conversation.ChatLog | None,
    conversation_id: str | None,
    request_text: str,
) -> Generator[None]:
    """Retire an untouched Core admission unless this invocation owns its log.

    Core 2026.11 retains live inputs even if preparation fails before continuity
    can route a Guest turn. Only a previously claimed EOAI log authorizes input
    removal. Unowned caller logs keep their content and leave EOAI's eligible
    histories. Never capture a tracked ancestor's admission, and keep an owned
    turn on failure: its history may contain unresolved tool effects.
    """
    if source is not None:
        # A foreign parent stays separate even when it delegates different text
        # or explicitly requests another child conversation ID.
        retain_unclaimed_chat_log(source)
    if (
        source is not None
        and getattr(source, "turn_active", None) is False
        and current_chat_log.get() is source
    ):
        # A task can inherit these ContextVars and run after its caller closed
        # or expired. Let Core reopen current stored state rather than borrow a
        # retired log/session, while preserving a live parent's separate binding.
        current_chat_log.set(None)
        session = current_session.get()
        if session is not None and session.conversation_id == source.conversation_id:
            current_session.set(None)
        # Leave retired native contexts cleared in this task. Restoring them
        # would let Core's caller borrow or publish into the same closed log.
        source = None
    if (
        source is None
        or source.conversation_id != conversation_id
        or getattr(source, "turn_active", None) is False
        or (
            getattr(source, "turn_active", None) is True
            and getattr(source, "turn_start", None) != len(source.content) - 1
        )
        or not source.content
        or not isinstance(source.content[-1], conversation.UserContent)
        or source.content[-1].content != request_text
        or any(
            item is not None and item.active and item.source is source
            for item in _CHAT_LOG_ADMISSIONS.get()
        )
        or any(
            item.active
            and source.conversation_id
            in {item.conversation_id, item.claimed_conversation_id}
            for item in _PROCESSING_CONVERSATIONS.get()
        )
    ):
        token = _CHAT_LOG_ADMISSIONS.set((*_CHAT_LOG_ADMISSIONS.get(), None))
        try:
            yield
        finally:
            _CHAT_LOG_ADMISSIONS.reset(token)
        return
    admission = _ChatLogAdmission(
        source, conversation_id_is_owned(source.hass, source.conversation_id)
    )
    pending = source.content[-1]
    token = _CHAT_LOG_ADMISSIONS.set((*_CHAT_LOG_ADMISSIONS.get(), admission))
    try:
        yield
    finally:
        admission.active = False
        _CHAT_LOG_ADMISSIONS.reset(token)
        if not admission.claimed and not admission.source_owned:
            retain_unclaimed_chat_log(source)
        if (
            not admission.claimed
            and admission.source_owned
            and getattr(source, "turn_active", False)
            and getattr(source, "turn_start", None) == len(source.content) - 1
            and source.content
            and source.content[-1] is pending
        ):
            source.content.pop()


@contextmanager
def processing_conversation_scope(
    manager: object,
    conversation_id: str | None,
    claimed_conversation_id: str | None = None,
) -> Generator[None]:
    """Expose active ancestor requests to nested calls, including HA service tasks."""
    # HA can allocate a different ChatLog ID while continuity still owns the
    # caller-supplied ID's lock. Both names identify this active invocation.
    owner = _ProcessingConversation(manager, conversation_id, claimed_conversation_id)
    token = _PROCESSING_CONVERSATIONS.set((*_PROCESSING_CONVERSATIONS.get(), owner))
    try:
        yield
    finally:
        # Descendant background tasks can outlive this context. Their inherited
        # record must stop authorizing rejection when the ancestor has completed.
        owner.active = False
        _PROCESSING_CONVERSATIONS.reset(token)


@contextmanager
def forward_chat_log_deltas(
    source: conversation.ChatLog | None,
    target: conversation.ChatLog,
    request_text: str,
    *,
    rerouted_input: bool = False,
) -> Generator[None]:
    """Keep the current Assist listener when continuity selects another ChatLog.

    Only the live listener follows this request. History and ownership remain on
    their separate logs, and the callback must never survive this request.
    An owned rerouted input is removed from Core's otherwise unused live log.
    """
    admissions = _CHAT_LOG_ADMISSIONS.get()
    admission = admissions[-1] if admissions else None
    if admission is not None and admission.active and admission.source is target:
        admission.claimed = True
    if (
        source is None
        or source is target
        or (
            bool(admissions)
            and (
                admission is None
                or not admission.active
                or admission.source is not source
            )
        )
        or not source.content
        or not isinstance(source.content[-1], conversation.UserContent)
        or source.content[-1].content != request_text
    ):
        yield
        return
    # New Core retains live log mutations even when the agent routes the turn
    # elsewhere. Remove only this input's untouched admission from the original
    # log; otherwise Guest text can become part of the owner's future context.
    # The caller confirms the source ID, excluding unrelated ancestor requests.
    if (
        rerouted_input
        and (
            not admissions
            or (
                admission is not None
                and admission.active
                and admission.source_owned
                and admission.source is source
            )
        )
        and getattr(source, "turn_active", False)
        and getattr(source, "turn_start", None) == len(source.content) - 1
    ):
        source.content.pop()
    if source.delta_listener is None:
        yield
        return
    previous_listener = target.delta_listener
    target.delta_listener = source.delta_listener
    try:
        yield
    finally:
        target.delta_listener = previous_listener


@dataclass(slots=True)
class ContinuityResolution:
    """Resolved conversation and the history needed if Core recreated its log."""

    conversation_id: str | None
    key: str | None
    history: list[conversation.Content]
    resumed: bool
    claim_token: str | None = None
    extra_system_prompt: str | None = None
    discard_history: bool = False
    effective_mode: str = CONVERSATION_CONTINUITY_HA_DEFAULT


@dataclass(slots=True)
class ActiveConversation:
    """A bounded in-process logical conversation."""

    key: str
    conversation_id: str
    label: str
    last_active: Any
    history: list[conversation.Content]
    in_flight: bool = False
    claim_token: str | None = None
    extra_system_prompt: str | None = None
    discard_history: bool = False
    memory_use: MemoryUse | None = None


@dataclass(slots=True)
class ConversationMemoryBundle:
    """Automatically selected memory references for one logical conversation."""

    references: list[tuple[str, str]]
    selected_at: Any
    last_active: Any
    timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES


class ConversationContinuity:
    """Resolve and retain active model context without relying on a provider."""

    def __init__(self, agent_id: str) -> None:
        self._agent_id = agent_id
        self._sessions: dict[str, ActiveConversation] = {}
        self._memory_bundles: dict[str, ConversationMemoryBundle] = {}
        self._pending_ends: set[str] = set()
        self._retired_chat_sessions: dict[str, ChatSession] = {}
        self._ha_default_locks: dict[str, asyncio.Lock] = {}
        self._ha_default_lock_users: dict[str, int] = {}
        self._ha_default_claims: dict[str, tuple[str, asyncio.Lock]] = {}
        self._lock = asyncio.Lock()
        self.resume_count = 0
        self.new_session_count = 0
        self._guest_access: object = None
        self._guest_namespace: str | None = None

    def guest_namespace(self, access: object) -> str | None:
        """Rotate Guest continuity as a unit whenever its effective access changes."""
        if access != self._guest_access:
            self._guest_access = access
            self._guest_namespace = (
                f"{GUEST_CONTINUITY_NAMESPACE}-{uuid4().hex}"
                if access is not None
                else None
            )
        return self._guest_namespace

    def reset_all(
        self,
        *,
        private_bindings: dict[str, str] | None = None,
        retained_bindings: dict[str, str] | None = None,
        retained_ha_default_ids: frozenset[str] = frozenset(),
        preserve_unverified_bindings: bool = False,
    ) -> frozenset[tuple[str | None, str]]:
        """Discard transient context under the caller's exclusive restore lease.

        Retain diagnostics and HA-default lock ownership, as restoration did
        before this operation became part of the continuity API.
        """
        retained = {
            key: active
            for key, active in self._sessions.items()
            if retained_bindings is not None
            and retained_bindings.get(key) == active.conversation_id
            and key not in self._pending_ends
        }
        self._sessions = {
            key: replace(
                active,
                history=[],
                extra_system_prompt=None,
                in_flight=False,
                claim_token=None,
                discard_history=True,
                memory_use=None,
            )
            for key, active in self._sessions.items()
            if (
                preserve_unverified_bindings
                or (
                    private_bindings is not None
                    and private_bindings.get(key) == active.conversation_id
                )
            )
            and key not in self._pending_ends
        }
        self._sessions.update(retained)
        retained_defaults = retained_ha_default_ids - self._retired_chat_sessions.keys()
        retained_bundles = {f"continuity:{key}" for key in retained} | {
            f"conversation:{conversation_id}" for conversation_id in retained_defaults
        }
        self._memory_bundles = {
            key: bundle
            for key, bundle in self._memory_bundles.items()
            if key in retained_bundles
        }
        self._pending_ends.clear()
        return frozenset(
            (key, active.conversation_id) for key, active in retained.items()
        ) | frozenset((None, conversation_id) for conversation_id in retained_defaults)

    def has_live_managed_conversation(
        self, key: str, conversation_id: str, timeout_minutes: int
    ) -> bool:
        """Check an existing managed session under the exclusive restore lease."""
        active = self._sessions.get(key)
        return (
            active is not None
            and active.conversation_id == conversation_id
            and key not in self._pending_ends
            and active.last_active
            >= dt_util.utcnow() - timedelta(minutes=timeout_minutes)
        )

    @staticmethod
    def identity_key(
        mode: str,
        scope: ResolvedDataScope,
        device_id: str | None,
        namespace: str | None = None,
        *,
        native_authenticated: bool = True,
    ) -> tuple[str | None, str]:
        """Return the safe continuity owner and a human-readable label."""
        if mode == CONVERSATION_CONTINUITY_USER and scope.scope_type == "user":
            key, label = scope.scope_id, "Resolved user"
        elif mode in {
            CONVERSATION_CONTINUITY_DEVICE,
            CONVERSATION_CONTINUITY_USER,
        }:
            if device_id:
                key, label = f"device:{device_id}", "Assist device"
                # Guest namespaces separate policy, not authenticated owners.
                # A shared device must never resume another owner's cached history.
                key = f"{scope.scope_id}:{key}"
            else:
                key, label = None, "Home Assistant default"
        else:
            key, label = None, "Home Assistant default"
        if key is not None:
            if namespace is not None:
                key, label = f"{namespace}:{key}", f"Guest {label.lower()}"
            if not native_authenticated and scope.scope_type == "user":
                # Retained-data ownership from voice mapping grants no Core identity.
                key += ":native-unauthenticated"
        return key, label

    async def async_resolve(
        self,
        mode: str,
        scope: ResolvedDataScope,
        device_id: str | None,
        incoming_conversation_id: str | None,
        timeout_minutes: int,
        *,
        namespace: str | None = None,
        native_authenticated: bool = True,
    ) -> ContinuityResolution:
        """Resolve the owned session and record opt-in latency diagnostics."""
        import time

        from .debug import record_continuity_resolution

        started = time.monotonic()
        result = await self._async_resolve(
            mode,
            scope,
            device_id,
            incoming_conversation_id,
            timeout_minutes,
            namespace=namespace,
            native_authenticated=native_authenticated,
        )
        record_continuity_resolution(
            result,
            started,
            result.effective_mode,
            scope,
            device_id,
            incoming_conversation_id,
            timeout_minutes,
            namespace,
        )
        return result

    async def _async_resolve(
        self,
        mode: str,
        scope: ResolvedDataScope,
        device_id: str | None,
        incoming_conversation_id: str | None,
        timeout_minutes: int,
        *,
        namespace: str | None = None,
        native_authenticated: bool,
    ) -> ContinuityResolution:
        """Resolve one request using a small lock and no network I/O."""
        if incoming_conversation_id is not None:
            async with self._lock:
                if incoming_conversation_id in self._retired_chat_sessions:
                    incoming_conversation_id = None
        if namespace is None and self._is_guest_conversation_id(
            incoming_conversation_id
        ):
            # HA may return the last Guest ChatLog ID on the first owner turn after
            # Guest Mode ends. HA-default owner continuity must not reopen that log.
            incoming_conversation_id = None
        if mode == CONVERSATION_CONTINUITY_HA_DEFAULT:
            if namespace is None:
                conversation_id = incoming_conversation_id
            else:
                # Preserve HA-default session behavior, but accept only a Guest-issued
                # ID. An owner ID starts a fresh, structurally marked Guest ChatLog.
                conversation_id = (
                    incoming_conversation_id
                    if self._is_namespaced_conversation_id(
                        incoming_conversation_id, namespace
                    )
                    else self._new_conversation_id(namespace)
                )
            claim_token = (
                await self._async_claim_ha_default_conversation(conversation_id)
                if conversation_id is not None
                else None
            )
            return ContinuityResolution(
                conversation_id, None, [], False, claim_token=claim_token
            )
        key, label = self.identity_key(
            mode,
            scope,
            device_id,
            namespace,
            native_authenticated=native_authenticated,
        )
        if key is None:
            if namespace is not None:
                conversation_id = (
                    incoming_conversation_id
                    if self._is_namespaced_conversation_id(
                        incoming_conversation_id, namespace
                    )
                    else self._new_conversation_id(namespace)
                )
            else:
                conversation_id = incoming_conversation_id
            claim_token = (
                await self._async_claim_ha_default_conversation(conversation_id)
                if conversation_id is not None
                else None
            )
            return ContinuityResolution(
                conversation_id, None, [], False, claim_token=claim_token
            )
        effective_mode = (
            CONVERSATION_CONTINUITY_USER
            if mode == CONVERSATION_CONTINUITY_USER and scope.scope_type == "user"
            else CONVERSATION_CONTINUITY_DEVICE
        )
        now = dt_util.utcnow()
        cutoff = now - timedelta(minutes=timeout_minutes)
        async with self._lock:
            self._prune_locked(cutoff)
            active = self._sessions.get(key)
            if active is not None:
                if active.in_flight:
                    # Never let simultaneous satellites mutate the same HA ChatLog.
                    # The overlapping request starts independently and does not take
                    # ownership of the established continuity mapping.
                    return ContinuityResolution(
                        self._new_conversation_id(namespace),
                        None,
                        [],
                        False,
                    )
                claim_token = uuid4().hex
                active.in_flight = True
                active.claim_token = claim_token
                self.resume_count += 1
                return ContinuityResolution(
                    active.conversation_id,
                    key,
                    active.history.copy(),
                    True,
                    claim_token=claim_token,
                    extra_system_prompt=active.extra_system_prompt,
                    discard_history=active.discard_history,
                    effective_mode=effective_mode,
                )
            # A non-ULID caller-selected ID is explicitly supported by HA's
            # chat-session helper and remains stable if Core recreates its log.
            conversation_id = self._new_conversation_id(namespace)
            claim_token = uuid4().hex
            self._sessions[key] = ActiveConversation(
                key, conversation_id, label, now, [], True, claim_token
            )
            self.new_session_count += 1
            return ContinuityResolution(
                conversation_id,
                key,
                [],
                False,
                claim_token=claim_token,
                effective_mode=effective_mode,
            )

    async def async_replace_conversation_id(
        self, resolution: ContinuityResolution, conversation_id: str | None
    ) -> ContinuityResolution:
        """Move an ownership-rejected resolution to a fresh, claimed ChatLog."""
        if resolution.key is None:
            await self.async_release(None, resolution.claim_token)
            token = (
                await self._async_claim_ha_default_conversation(conversation_id)
                if conversation_id is not None
                else None
            )
            return replace(
                resolution,
                conversation_id=conversation_id,
                history=[],
                resumed=False,
                extra_system_prompt=None,
                claim_token=token,
            )
        async with self._lock:
            active = self._sessions.get(resolution.key)
            if active is not None and active.claim_token == resolution.claim_token:
                if conversation_id is not None:
                    active.conversation_id = conversation_id
                active.history = []
                active.extra_system_prompt = None
                active.memory_use = None
                self._memory_bundles.pop(f"continuity:{resolution.key}", None)
        return replace(
            resolution,
            conversation_id=conversation_id,
            history=[],
            resumed=False,
            extra_system_prompt=None,
        )

    async def _async_claim_ha_default_conversation(self, conversation_id: str) -> str:
        """Serialize mutations of one caller-owned HA-default ChatLog."""
        if any(
            owner.active
            and owner.manager is self
            and conversation_id
            in (owner.conversation_id, owner.claimed_conversation_id)
            for owner in _PROCESSING_CONVERSATIONS.get()
        ):
            raise NestedConversationRejected(
                "Nested processing cannot reuse an active parent conversation; "
                "supply a different conversation_id or omit it."
            )
        lock = self._ha_default_locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._ha_default_locks[conversation_id] = lock
            self._ha_default_lock_users[conversation_id] = 0
        self._ha_default_lock_users[conversation_id] += 1
        try:
            await lock.acquire()
        except BaseException:
            self._drop_ha_default_lock_user(conversation_id, lock)
            raise
        claim_token = uuid4().hex
        self._ha_default_claims[claim_token] = (conversation_id, lock)
        return claim_token

    def _release_ha_default_claim(self, claim_token: str) -> bool:
        """Release one HA-default ChatLog claim and prune its lock when unused."""
        claim = self._ha_default_claims.pop(claim_token, None)
        if claim is None:
            return False
        conversation_id, lock = claim
        lock.release()
        self._drop_ha_default_lock_user(conversation_id, lock)
        return True

    def _drop_ha_default_lock_user(
        self, conversation_id: str, lock: asyncio.Lock
    ) -> None:
        """Drop one user reference without replacing a lock that still has waiters."""
        users = self._ha_default_lock_users.get(conversation_id, 0) - 1
        if users > 0:
            self._ha_default_lock_users[conversation_id] = users
            return
        self._ha_default_lock_users.pop(conversation_id, None)
        if self._ha_default_locks.get(conversation_id) is lock:
            self._ha_default_locks.pop(conversation_id, None)

    def _new_conversation_id(self, namespace: str | None) -> str:
        """Create an integration-owned ID with an inspectable privacy namespace."""
        return create_conversation_id(self._agent_id, namespace)

    def _is_namespaced_conversation_id(
        self, conversation_id: str | None, namespace: str
    ) -> bool:
        """Return whether an incoming ID belongs to an integration namespace."""
        return bool(
            conversation_id
            and conversation_id.startswith(
                f"extended-openai-{namespace}-{self._agent_id}-"
            )
        )

    @staticmethod
    def _is_guest_conversation_id(conversation_id: str | None) -> bool:
        """Return whether an incoming ID belongs to Guest continuity."""
        return bool(
            conversation_id and conversation_id.startswith(GUEST_CONVERSATION_ID_PREFIX)
        )

    async def async_record_success(
        self,
        key: str | None,
        claim_token: str | None,
        content: list[conversation.Content],
        *,
        extra_system_prompt: str | None = None,
        memory_use: MemoryUse | None = None,
    ) -> None:
        """Record a successful turn only for the request that owns the claim."""
        if key is None or claim_token is None:
            return
        async with self._lock:
            active = self._sessions.get(key)
            if active is None or active.claim_token != claim_token:
                return
            if key in self._pending_ends:
                self._remove_session_locked(key)
                return
            active.discard_history = False
            active.history = content.copy()
            active.extra_system_prompt = extra_system_prompt
            active.memory_use = memory_use
            active.last_active = dt_util.utcnow()
            active.in_flight = False
            active.claim_token = None

    async def async_release(self, key: str | None, claim_token: str | None) -> None:
        """Release only the request claim identified by its opaque token."""
        if claim_token is None:
            return
        if key is None:
            self._release_ha_default_claim(claim_token)
            return
        async with self._lock:
            active = self._sessions.get(key)
            if active is None or active.claim_token != claim_token:
                return
            if key in self._pending_ends:
                self._remove_session_locked(key)
                return
            active.in_flight = False
            active.claim_token = None

    async def async_end(self, key: str) -> bool:
        """End one active conversation immediately for explicit management."""
        async with self._lock:
            session = self._sessions.get(key)
            if session is None:
                self._pending_ends.discard(key)
                return False
            self._remove_session_locked(key)
            return True

    async def async_request_end(self, key: str) -> bool:
        """End when safe, deferring if a newer request currently owns the claim."""
        async with self._lock:
            session = self._sessions.get(key)
            if session is None:
                self._pending_ends.discard(key)
                return False
            if session.in_flight:
                self._pending_ends.add(key)
                return True
            self._remove_session_locked(key)
            return True

    async def async_retire_chat_session(self, session: ChatSession) -> None:
        """Keep a reset native session out of model context until Core expires it."""
        conversation_id = session.conversation_id
        async with self._lock:
            if self._retired_chat_sessions.get(conversation_id) is session:
                return
            self._retired_chat_sessions[conversation_id] = session

            def release() -> None:
                if self._retired_chat_sessions.get(conversation_id) is session:
                    self._retired_chat_sessions.pop(conversation_id)

            session.async_on_cleanup(release)

    async def async_clear_memory_bundle(self, session_key: str) -> bool:
        """Forget cached memory references without deleting any stored memories."""
        async with self._lock:
            return self._memory_bundles.pop(session_key, None) is not None

    async def async_get_memory_bundle(
        self, session_key: str, timeout_minutes: int
    ) -> list[tuple[str, str]] | None:
        """Load and touch a bundle without changing its selected references."""
        now = dt_util.utcnow()
        async with self._lock:
            self._prune_memory_bundles_locked(now)
            bundle = self._memory_bundles.get(session_key)
            if bundle is None:
                return None
            bundle.last_active = now
            bundle.timeout_minutes = timeout_minutes
            return bundle.references.copy()

    async def async_set_memory_bundle(
        self, session_key: str, references: list[tuple[str, str]], timeout_minutes: int
    ) -> list[tuple[str, str]]:
        """Store the first selection; concurrent later callers reuse it."""
        now = dt_util.utcnow()
        async with self._lock:
            self._prune_memory_bundles_locked(now)
            existing = self._memory_bundles.get(session_key)
            if existing is not None:
                existing.last_active = now
                existing.timeout_minutes = timeout_minutes
                return existing.references.copy()
            self._memory_bundles[session_key] = ConversationMemoryBundle(
                references.copy(), now, now, timeout_minutes
            )
            return references.copy()

    async def async_latest_memory_use(
        self, entry_id: str, scope_id: str, timeout_minutes: int
    ) -> tuple[MemoryUse, datetime, str] | None:
        """Read a live scope without extending, pruning or claiming a session."""
        async with self._lock:
            now = dt_util.utcnow()
            timeout = timedelta(minutes=timeout_minutes)
            return max(
                (
                    (use, active.last_active + timeout, f"continuity:{active.key}")
                    for active in self._sessions.values()
                    if (use := active.memory_use) is not None
                    and use.scope_id == scope_id
                    and use.entry_id == entry_id
                    and not active.in_flight
                    and active.key not in self._pending_ends
                    and active.last_active + timeout > now
                ),
                key=lambda pair: pair[0].at,
                default=None,
            )

    async def async_list(self, timeout_minutes: int) -> list[dict[str, Any]]:
        """List compact non-transcript management data."""
        now = dt_util.utcnow()
        cutoff = now - timedelta(minutes=timeout_minutes)
        async with self._lock:
            self._prune_locked(cutoff)
            return [
                {
                    "key": item.key,
                    "label": item.label,
                    "last_active": item.last_active.isoformat(),
                    "expires_at": (
                        item.last_active + timedelta(minutes=timeout_minutes)
                    ).isoformat(),
                }
                for item in sorted(
                    self._sessions.values(),
                    key=lambda value: value.last_active,
                    reverse=True,
                )
            ]

    def stats(self) -> dict[str, int]:
        """Return non-sensitive counters."""
        return {
            "active_continuity_sessions": len(self._sessions),
            "continuity_resume_count": self.resume_count,
            "continuity_new_session_count": self.new_session_count,
            "active_memory_bundles": len(self._memory_bundles),
        }

    def _remove_session_locked(self, key: str) -> None:
        """Remove one managed session and all continuity-owned ephemeral state."""
        self._sessions.pop(key, None)
        self._memory_bundles.pop(f"continuity:{key}", None)
        self._pending_ends.discard(key)

    def _prune_locked(self, cutoff: Any) -> None:
        for key, session in list(self._sessions.items()):
            if not session.in_flight and session.last_active < cutoff:
                self._remove_session_locked(key)

    def _prune_memory_bundles_locked(self, now: Any) -> None:
        for key, bundle in list(self._memory_bundles.items()):
            cutoff = now - timedelta(minutes=bundle.timeout_minutes)
            if bundle.last_active >= cutoff:
                continue
            # Managed session expiry and reset already remove the exact bundle.
            if (
                key.startswith("continuity:")
                and key.removeprefix("continuity:") in self._sessions
            ):
                continue
            del self._memory_bundles[key]


_MANAGERS = "extended_openai_conversation_responses.continuity_managers"


def async_get_continuity(
    hass: Any, entry_id: str, subentry_id: str
) -> ConversationContinuity:
    """Return the shared per-agent continuity manager."""
    managers = hass.data.setdefault(_MANAGERS, {})
    key = (entry_id, subentry_id)
    if key not in managers:
        managers[key] = ConversationContinuity(subentry_id)
    return cast(ConversationContinuity, managers[key])
