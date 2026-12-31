"""Absolute provider-loop safety for multi-step tool conversations."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx

from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_PROVIDER_TIMEOUT,
    CONF_SATELLITE_PROVIDER_TIMEOUT,
    DEFAULT_AI_TASK_PROVIDER_TIMEOUT,
    DEFAULT_PROVIDER_TIMEOUT,
    DEFAULT_SATELLITE_PROVIDER_TIMEOUT,
)
from .provider_errors import ProviderDeadlineExceeded
from .request_origin import get_request_satellite

# Ordinary model-requested functions are already constrained independently by the
# configured per-conversation execution budget. This is deliberately a separate,
# larger emergency ceiling for pathological/non-compliant provider loops.
MAX_PROVIDER_REQUESTS = 64


def reply_timeout(options: Mapping[str, Any], purpose: str) -> int:
    """Choose one budget using the trusted HA origin, never provider input."""
    from .agent_config import normalized_provider_timeout

    if purpose == "ai_task":
        return normalized_provider_timeout(
            options, CONF_PROVIDER_TIMEOUT, DEFAULT_AI_TASK_PROVIDER_TIMEOUT
        )
    if get_request_satellite():
        return normalized_provider_timeout(
            options, CONF_SATELLITE_PROVIDER_TIMEOUT, DEFAULT_SATELLITE_PROVIDER_TIMEOUT
        )
    return normalized_provider_timeout(
        options, CONF_PROVIDER_TIMEOUT, DEFAULT_PROVIDER_TIMEOUT
    )


class ProviderDeadline:
    """Charge elapsed time across rounds. Cancel only waits for model output."""

    def __init__(self, options: Mapping[str, Any], purpose: str) -> None:
        self._start = asyncio.get_running_loop().time()
        self._end = self._start + reply_timeout(options, purpose)
        self._satellite = purpose != "ai_task" and bool(get_request_satellite())

    def _expired(self) -> ProviderDeadlineExceeded:
        return ProviderDeadlineExceeded(
            "The model reply timed out.",
            satellite=self._satellite,
            elapsed=asyncio.get_running_loop().time() - self._start,
        )

    def remaining(self) -> float:
        """Check synchronously too, including after non-yielding SDK callbacks."""
        seconds = self._end - asyncio.get_running_loop().time()
        if seconds <= 0:
            raise self._expired()
        return seconds

    def http_timeout(self) -> httpx.Timeout:
        """Cap every HTTP phase without changing HA's shared client."""
        remaining = self.remaining()
        return httpx.Timeout(remaining, connect=min(remaining, 5))

    @asynccontextmanager
    async def limit(self) -> AsyncIterator[None]:
        """Share an absolute limit and preserve unrelated cancellation/errors."""
        self.remaining()
        timer = asyncio.timeout_at(self._end)
        try:
            async with timer:
                yield
                self.remaining()
        except TimeoutError as err:
            if not timer.expired():
                raise
            raise self._expired() from err


def assert_provider_loop_completed(chat_log: object, request_limit: int) -> None:
    """Turn provider-loop exhaustion into an explicit failure."""
    outstanding = getattr(chat_log, "unresponded_tool_results", None)
    if not outstanding:
        return
    try:
        count = len(outstanding)
    except TypeError:
        count = 1
    raise HomeAssistantError(
        "Provider tool loop exceeded the safety limit of "
        f"{request_limit} requests with {count} unresolved tool result(s)"
    )
