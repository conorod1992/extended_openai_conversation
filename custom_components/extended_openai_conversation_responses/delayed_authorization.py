"""Live account checks at delayed backend submission boundaries."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .execution_outcomes import execution_refused

_RECHECK_ORIGIN: ContextVar[Callable[[HomeAssistant], Awaitable[None]] | None] = (
    ContextVar("eoai_delayed_origin_recheck", default=None)
)


@contextmanager
def bind_delayed_origin(
    recheck: Callable[[HomeAssistant], Awaitable[None]],
) -> Iterator[None]:
    token = _RECHECK_ORIGIN.set(recheck)
    try:
        yield
    finally:
        _RECHECK_ORIGIN.reset(token)


async def async_recheck_delayed_origin(hass: HomeAssistant) -> None:
    """Recheck a claimed workflow's caller before submitting an effect."""
    if (recheck := _RECHECK_ORIGIN.get()) is not None:
        try:
            await recheck(hass)
        except HomeAssistantError:
            # Native Script's continue_on_error can consume the exception.
            execution_refused()
            raise
