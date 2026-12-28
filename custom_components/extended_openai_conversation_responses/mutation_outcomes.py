"""Transaction-owned failure evidence, independent of exception prose or type."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from homeassistant.exceptions import HomeAssistantError

type MutationOutcome = Literal["rejected", "committed", "uncertain"]


@dataclass(frozen=True, slots=True)
class MutationFailure:
    outcome: MutationOutcome
    recovery_pending: bool = False


def mark_mutation_failure[E: Exception](
    error: E,
    outcome: MutationOutcome,
    *,
    recovery_pending: bool = False,
) -> E:
    """Retain caller-compatible exceptions while carrying explicit write evidence."""
    error.__dict__["_eoai_mutation_failure"] = MutationFailure(
        outcome, recovery_pending
    )
    return error


def mutation_failure(error: Exception) -> MutationFailure | None:
    value = getattr(error, "_eoai_mutation_failure", None)
    return value if isinstance(value, MutationFailure) else None


@contextmanager
def after_confirmed_mutation(message: str) -> Iterator[None]:
    """Report a failed follow-up after its owner has confirmed the write."""
    try:
        yield
    except Exception as err:
        if mutation_failure(err) is not None:
            raise
        raise mark_mutation_failure(HomeAssistantError(message), "committed") from err


def mutation_error_message(error: Exception) -> str:
    """Keep OS paths and payloads out of WebSocket save failures."""
    if isinstance(error, OSError):
        from .operational_errors import storage_failure_reason

        reason = storage_failure_reason(error.errno)
        return (
            f"{reason[0].upper()}{reason[1:]}. "
            "Reload and check what was saved before retrying."
        )
    return str(error)


def mutation_error_code(error: Exception) -> str:
    """Use HA's existing error-code field without changing successful payloads."""
    if (failure := mutation_failure(error)) is None:
        return "invalid_request"
    suffix = "_recovery_pending" if failure.recovery_pending else ""
    return f"eoai_mutation_{failure.outcome}{suffix}"
