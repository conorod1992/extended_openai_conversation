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


async def test_cancellation_during_worker_failure_waits_for_reaping(monkeypatch):
    """A late cancellation must neither abandon the worker nor report a timeout."""
    waiting, release, reaped = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def wait():
        waiting.set()
        await release.wait()
        reaped.set()

    process = Mock(
        returncode=None,
        communicate=AsyncMock(side_effect=TimeoutError),
        wait=AsyncMock(side_effect=wait),
    )
    monkeypatch.setattr(
        regex.asyncio, "create_subprocess_exec", AsyncMock(return_value=process)
    )
    task = asyncio.create_task(
        regex._async_communicate_with_regex_worker({"op": "match"})
    )
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reaped.is_set()
        process.kill.assert_called_once()
        process.wait.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
def schema_processes(monkeypatch):
    """Observe genuine child lifetimes without replacing their pipes or timers."""
    if not regex._SELECTABLE_PIPES:
        pytest.skip("This platform cannot select on subprocess pipes")
    launched = []
    popen = regex.subprocess.Popen

    def track(*args, **kwargs):
        process = popen(*args, **kwargs)
        process.communicate = Mock(wraps=process.communicate)
        launched.append(process)
        return process

    monkeypatch.setattr(regex.subprocess, "Popen", track)
    yield launched
    assert launched
    for process in launched:
        assert process.returncode is not None
        assert process.stdin.closed and process.stdout.closed and process.stderr.closed


def test_schema_readiness_withholds_input_and_preserves_decisions(
    monkeypatch, schema_processes
):
    """Even a large payload must remain in the parent until imports finish."""
    monkeypatch.setattr(
        regex,
        "_SCHEMA_STARTUP",
        "import select, sys\n"
        "if select.select([sys.stdin], [], [], 0.1)[0]: raise SystemExit(4)\n"
        + regex._SCHEMA_STARTUP,
    )
    schema = {"type": "object", "patternProperties": {"^l.bel$": {"type": "string"}}}
    valid = {"làbel": "聴" * 25000}
    assert regex.match_native_schema_keys(schema, valid, {(): {"làbel"}}) == {
        (): {"làbel"}
    }
    assert regex.match_authored_schema_keys(schema, valid, ["làbel", "other"]) == {
        "làbel"
    }
    assert regex.match_native_schema_keys(schema, {"label": 3}, {}) is None
    assert len(schema_processes) == 3
    for process in schema_processes:
        process.communicate.assert_called_once()
        assert process.communicate.call_args.kwargs["timeout"] == 1.0
        assert process.returncode == 0


@pytest.mark.parametrize(
    ("prelude", "message"),
    [
        ("import time\ntime.sleep(10)\n", "did not start in time"),
        ("raise SystemExit(1)\n", "could not start"),
        (
            "import sys\nsys.stdout.buffer.write(b'\\r')\nsys.stdout.flush()\n",
            "could not start",
        ),
    ],
)
def test_schema_startup_failure_sends_nothing_and_reaps(
    monkeypatch, schema_processes, prelude, message
):
    monkeypatch.setattr(regex, "_SCHEMA_STARTUP", prelude)
    if "sleep" in prelude:
        monkeypatch.setattr(regex, "_SCHEMA_STARTUP_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(HomeAssistantError, match=message):
        regex.match_native_schema_keys({}, {"sensitive": "never sent"}, {})
    (process,) = schema_processes
    process.communicate.assert_not_called()


def test_schema_execution_still_stops_after_readiness(monkeypatch, schema_processes):
    """A started worker cannot use the startup allowance to evade its limit."""
    monkeypatch.setattr(regex, "_CONFIGURED_REGEX_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(regex, "_REGEX_WORKER", "import time\ntime.sleep(10)\n")
    with pytest.raises(HomeAssistantError, match="execution limit"):
        regex.match_authored_schema_keys({}, {"text": "x" * 200000}, ["text"])
    (process,) = schema_processes
    process.communicate.assert_called_once()
    assert process.communicate.call_args.kwargs["timeout"] == 0.05
    assert process.returncode != 0


def test_platform_without_pipe_readiness_keeps_the_original_deadline(monkeypatch):
    monkeypatch.setattr(regex, "_SELECTABLE_PIPES", False)
    run = Mock(
        return_value=Mock(stdout='{"valid":true,"results":[]}', stderr="", returncode=0)
    )
    monkeypatch.setattr(regex.subprocess, "run", run)
    assert regex.match_native_schema_keys({"type": "object"}, {}, {}) == {}
    run.assert_called_once()
    assert run.call_args.args[0][-1] == regex._REGEX_WORKER
    assert run.call_args.kwargs["timeout"] == 1.0
