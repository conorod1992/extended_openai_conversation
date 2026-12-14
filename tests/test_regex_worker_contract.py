"""Schema decisions and worker lifetimes remain authoritative on failure."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    regex_execution as regex,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("reply", [{}, {"valid": "yes"}, {"valid": 1}])
def test_native_schema_worker_requires_explicit_boolean_validation(monkeypatch, reply):
    monkeypatch.setattr(
        regex, "_run_regex_worker", lambda payload: {"results": [True], **reply}
    )
    with pytest.raises(HomeAssistantError, match="schema worker returned invalid data"):
        regex.match_native_schema_keys({}, {"delay": 1}, {(): {"delay"}})


def test_rejected_schema_cannot_claim_matched_keys(monkeypatch):
    monkeypatch.setattr(
        regex, "_run_regex_worker", lambda payload: {"valid": False, "results": [True]}
    )
    assert regex.match_native_schema_keys({}, {"delay": 1}, {(): {"delay"}}) is None


async def test_cancelled_match_drains_worker_pipes_before_returning(monkeypatch):
    started = asyncio.Event()
    drained = asyncio.Event()

    async def communicate(payload):
        started.set()
        try:
            await asyncio.Future()
        finally:
            drained.set()

    process = Mock(returncode=None, communicate=communicate, wait=AsyncMock())
    monkeypatch.setattr(
        regex.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    task = asyncio.create_task(
        regex._async_communicate_with_regex_worker({"op": "match"})
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()
    assert drained.is_set()
