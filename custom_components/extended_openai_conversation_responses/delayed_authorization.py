"""Live account checks at delayed backend submission boundaries."""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .execution_outcomes import execution_refused
from .ha_permissions import async_require_control_permission

type OriginCheck = Callable[[HomeAssistant, set[str] | None], Awaitable[None]]
_RECHECK_ORIGIN: ContextVar[OriginCheck | None] = ContextVar(
    "eoai_delayed_origin_recheck", default=None
)


@contextmanager
def bind_delayed_origin(recheck: OriginCheck) -> Iterator[None]:
    token = _RECHECK_ORIGIN.set(recheck)
    try:
        yield
    finally:
        _RECHECK_ORIGIN.reset(token)


async def async_recheck_delayed_origin(hass: HomeAssistant) -> None:
    """Recheck a claimed workflow's caller before submitting an effect."""
    await async_recheck_dispatch_access(hass, None, None)


async def async_recheck_dispatch_access(
    hass: HomeAssistant, context: Context | None, control_targets: set[str] | None
) -> None:
    """Use one live user lookup at submission, including for targetless services."""
    try:
        if (recheck := _RECHECK_ORIGIN.get()) is not None:
            await recheck(hass, control_targets)
        elif control_targets is not None:
            # An empty set needs full control. None means no service policy here.
            await async_require_control_permission(
                hass, control_targets, context=context
            )
    except HomeAssistantError:
        # Native Script's continue_on_error can consume the exception.
        execution_refused()
        raise
