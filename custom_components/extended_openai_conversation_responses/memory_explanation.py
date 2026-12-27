"""Explain one saved memory using only the latest live, eligible session.

The marker lives with its session, never in the archive, diagnostic trace or
backup. It records references and update times from the assembled prompt, not
questions, text, embeddings, device IDs or a guess at model reasoning.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from .const import CONVERSATION_CONTINUITY_OPTIONS
from .scope import SHARED_HOUSEHOLD_SCOPE_ID, ResolvedDataScope, memory_scope_id

if TYPE_CHECKING:
    from .memory import MemoryRecord
    from .prompt import EffectivePrompt
    from .temporary_memory import TemporaryMemoryRecord

_IDENTITY_SOURCES = frozenset(
    {
        "authenticated_user",
        "device_mapping",
        "agent_default_user",
        "shared_voice_policy",
    }
)


@dataclass(frozen=True, slots=True, repr=False)
class PromptMemories:
    """The selected owner's automatically included records, before any tool calls."""

    persistent: frozenset[tuple[str, str]]
    temporary: frozenset[tuple[str, str]]
    shared_context: bool


def prompt_memories(
    scope: ResolvedDataScope,
    prompt: EffectivePrompt,
    memories: list[MemoryRecord] | None,
    temporary: list[TemporaryMemoryRecord] | None,
) -> PromptMemories:
    """Do not count candidates that the final prompt builder left out."""
    sections = {section.key for section in prompt.sections}
    long_term = (memories or []) if "persistent_memory_context" in sections else []
    short_term = (temporary or []) if "temporary_memory_context" in sections else []
    owner = memory_scope_id(scope)
    return PromptMemories(
        frozenset(
            (item.memory_id, item.updated_at)
            for item in long_term
            if item.user_id == owner
        ),
        frozenset(
            (item.memory_id, item.updated_at)
            for item in short_term
            if item.owner_scope_id == scope.scope_id
        ),
        any(item.user_id == SHARED_HOUSEHOLD_SCOPE_ID for item in long_term),
    )


@dataclass(frozen=True, slots=True, repr=False)
class MemoryUse:
    """At most one successful prompt per current, non-private session."""

    entry_id: str
    scope_id: str
    identity: str
    mode: str
    selection: PromptMemories
    at: datetime = field(default_factory=dt_util.utcnow)

    def explain(
        self, *, temporary: bool, memory_id: str, updated_at: str, expires_at: datetime
    ) -> dict[str, str | bool]:
        """Return allowlisted metadata for one record whose owner was checked."""
        records = self.selection.temporary if temporary else self.selection.persistent
        if (memory_id, updated_at) in records:
            automatic = "included"
        elif any(record_id == memory_id for record_id, _ in records):
            automatic = "earlier"
        else:
            automatic = "absent"
        return {
            "identity": self.identity
            if self.identity in _IDENTITY_SOURCES
            else "unknown",
            "mode": self.mode
            if self.mode in CONVERSATION_CONTINUITY_OPTIONS
            else "unknown",
            "at": self.at.isoformat(),
            "expires_at": expires_at.isoformat(),
            "automatic": automatic,
            "shared_context": self.selection.shared_context,
        }
