"""Read-only views of action receipts. No dispatch, retention or retry authority.

A completion records acceptance by a handler, not a physical state change.
Rejection adds no evidence of an effect. Once dispatch starts, cancellation
or a lost response leaves that occurrence uncertain until the owner settles it.
A tool's own result, the provider reply and a scheduled promise are separate.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .execution_outcomes import EffectReceipt, ExecutionOutcome
    from .native_action_plan import PreparedNativePlan


@dataclass(frozen=True, slots=True)
class EffectSummary:
    """Only totals. Never retain arguments, signatures, identifiers or results."""

    completed: int
    rejected: int
    uncertain: int

    @property
    def outcome(self) -> ExecutionOutcome | None:
        """No receipt is distinct from a recorded refusal."""
        if self.uncertain:
            return "uncertain"
        if self.completed:
            return "partial" if self.rejected else "completed"
        return "rejected" if self.rejected else None


def summarize_effects(receipts: Iterable[EffectReceipt]) -> EffectSummary:
    """Summarize one invocation or a caller's selection of distinct occurrences."""
    completed = rejected = uncertain = 0
    for item in receipts:
        if item.outcome == "completed":
            completed += 1
        elif item.outcome == "rejected":
            rejected += 1
        else:
            uncertain += 1
    return EffectSummary(completed, rejected, uncertain)


def spoken_effects(
    receipts: Iterable[EffectReceipt], *, uncertainty_reported: bool
) -> str:
    """Count accepted commands once, even when validated input aliases agree."""
    commands = {}
    completed_lookup = uncertain_lookup = other = False
    for receipt in receipts:
        if receipt.outcome == "rejected":
            continue
        if receipt.kind != "ha_service":
            # Completion of a custom tool does not prove its business result.
            other = True
        elif receipt.lookup:
            if receipt.outcome == "completed":
                completed_lookup = True
            else:
                uncertain_lookup = True
        else:
            commands[receipt.invocation_id, receipt.ordinal, receipt.outcome] = receipt
    effects = summarize_effects(commands.values())
    accepted, uncertain = effects.completed, effects.uncertain
    parts = []
    if accepted:
        parts.append(
            "Home Assistant accepted one command."
            if accepted == 1 and (completed_lookup or uncertain_lookup)
            else "Home Assistant accepted the command."
            if accepted == 1
            else f"Home Assistant accepted {accepted} commands."
        )
    # An execution error may already include specific recovery instructions.
    # Keep that detail and add only separately confirmed commands.
    if uncertainty_reported:
        return " ".join(parts)
    if uncertain:
        parts.append(
            "I couldn't confirm whether another command ran."
            if accepted and uncertain == 1
            else "The command may have run."
            if uncertain == 1
            else f"I couldn't confirm {uncertain} commands."
        )
    if other:
        parts.append(
            "Another action may have run." if parts else "An action may have run."
        )
    if uncertain_lookup:
        parts.append("I couldn't confirm a lookup.")
    elif completed_lookup and not parts:
        parts.append("Home Assistant completed a lookup.")
    if accepted or uncertain or other:
        parts.append("Check the result before repeating the request.")
    return " ".join(parts)


def native_action_summary(
    receipts: Iterable[EffectReceipt], plan: PreparedNativePlan
) -> dict[str, Any] | None:
    """Describe plan positions for a provider, keeping distinct allowed lookups."""
    completed = set()
    uncertain = set()
    for receipt in receipts:
        if receipt.kind != "ha_service":
            continue
        index = receipt.child_path[0] + 1 if receipt.child_path else 1
        if receipt.outcome == "completed":
            completed.add(index)
        elif receipt.outcome == "uncertain":
            uncertain.add(index)
    if not completed and not uncertain:
        return None
    return {
        "effect_outcome": "uncertain"
        if uncertain
        else ("completed" if len(completed) == len(plan.actions) else "partial"),
        "completed_actions": sorted(completed),
        "uncertain_actions": sorted(uncertain),
    }
