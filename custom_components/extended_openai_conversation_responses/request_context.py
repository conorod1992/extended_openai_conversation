"""Typed bindings for public invocations and claimed conversation turns.

The invocation owns response metadata and speculative retrieval. A claimed turn
owns its data scope and borrows logical-conversation session handles. Native HA
authorization, Guest policy, provider snapshots and effect receipts retain their
own boundaries. Records are replaced within a task, never mutated across tasks.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .operation_settlement import async_wait_owned_cleanup

if TYPE_CHECKING:
    from .function_groups import FunctionGroupSession
    from .memory_explanation import PromptMemories
    from .scope import ResolvedDataScope


@dataclass(frozen=True, slots=True, repr=False)
class RuleHandoff:
    """Local work finished before this assistant forwarded the request to AI."""

    owner: object
    power_key: str | None


@dataclass(frozen=True, slots=True)
class ConversationTurnContext:
    """One claimed turn's data ownership and logical-conversation handles.

    Scope and session keys stay fixed. Archive/privacy changes replace the current
    task's record. The Function Group session is borrowed from its runtime: its
    loaded groups intentionally remain shared by that logical conversation.
    """

    scope: ResolvedDataScope | None = None
    archive: tuple[str, str] | None = None
    archive_turn_private: bool = False
    archive_scope: ResolvedDataScope | None = None
    temporary_scope: str | None = None
    function_group_session: FunctionGroupSession | None = None
    memory_session: tuple[str, int] | None = None
    prompt_memories: PromptMemories | None = None
    rule_handoff: RuleHandoff | None = None
    request_skips: frozenset[str] = frozenset()
    conversation_tag: str | None = field(default=None, repr=False)


_NO_TURN = ConversationTurnContext()
_ACTIVE_TURN: ContextVar[ConversationTurnContext] = ContextVar(
    "extended_openai_conversation_turn", default=_NO_TURN
)


def current_rule_handoff(entity: object) -> RuleHandoff | None:
    """Nested calls and other assistants cannot inherit a command receipt."""
    handoff = _ACTIVE_TURN.get().rule_handoff
    return handoff if handoff is not None and handoff.owner is entity else None


@dataclass(frozen=True, slots=True)
class RequestInvocation:
    """Task-local binding, with explicitly shared metadata and an owned task.

    Replacing this record preserves ContextVar copy semantics in child tasks.
    Nested public calls install fresh records; metadata keeps its existing shared
    dictionary semantics within one invocation.
    """

    metadata: dict[str, Any] | None = None
    temporary_memory_prefetch: asyncio.Task[Any] | None = None
    routing_rule: str | None = None
    retained_routing_rules: tuple[str, ...] = ()


_NO_INVOCATION = RequestInvocation()
_ACTIVE_INVOCATION: ContextVar[RequestInvocation] = ContextVar(
    "extended_openai_request_invocation", default=_NO_INVOCATION
)


def set_temporary_memory_prefetch(task: asyncio.Task[Any] | None) -> None:
    """Replace only this task's speculative retrieval handle."""
    _ACTIVE_INVOCATION.set(
        replace(_ACTIVE_INVOCATION.get(), temporary_memory_prefetch=task)
    )


def set_invocation_routing_rule(rule_id: str | None, retained: tuple[str, ...]) -> None:
    """Retain routing provenance for provider failure diagnostics."""
    _ACTIVE_INVOCATION.set(
        replace(
            _ACTIVE_INVOCATION.get(),
            routing_rule=rule_id,
            retained_routing_rules=retained,
        )
    )


@asynccontextmanager
async def conversation_invocation(
    metadata: dict[str, Any] | None = None,
) -> AsyncIterator[None]:
    """Restore the caller and drain only this invocation's abandoned retrieval.

    A failed speculative read must not replace the actual request outcome. Caller
    cancellation during cleanup still propagates after that owned read settles.
    """
    token = _ACTIVE_INVOCATION.set(RequestInvocation(metadata=metadata))
    primary_error: BaseException | None = None
    try:
        yield
    except BaseException as err:
        primary_error = err
        raise
    finally:
        task = _ACTIVE_INVOCATION.get().temporary_memory_prefetch
        _ACTIVE_INVOCATION.reset(token)
        if task is not None:
            if not task.done():
                task.cancel()
            cancellation = await async_wait_owned_cleanup(task)
            with suppress(BaseException):
                task.result()
            if cancellation is not None and primary_error is None:
                raise cancellation
