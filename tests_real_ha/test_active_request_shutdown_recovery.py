"""Real-HA recovery when shutdown interrupts an in-flight provider request."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import AsyncMock, patch

import homeassistant  # Initialize Core HTTP aliases before the child process imports the SDK.
import httpx
import pytest

from tests_real_ha.process_harness import isolated_ha_configuration, run_python_child
from tests_real_ha.provider_wire_helpers import (
    _TOOL_ARGUMENTS,
    _chat_sse_text,
    _chat_sse_tool_call,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
)

DOMAIN = "extended_openai_conversation_responses"
_CHILD_PHASE = "ACTIVE_REQUEST_SHUTDOWN_PHASE"
_CONFIG_DIR = "ACTIVE_REQUEST_SHUTDOWN_CONFIG_DIR"
_STATE_FILE = "active-request-shutdown-state.json"
_AFTER_TOOL = "ACTIVE_REQUEST_SHUTDOWN_AFTER_TOOL"
_SLOW_NATIVE = "ACTIVE_REQUEST_SHUTDOWN_SLOW_NATIVE"


class _BlockingWire:
    """Hold the SDK's outbound request until Home Assistant shutdown cancels it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.requests: list[str] = []

    async def send(
        self, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        del args, kwargs
        if os.environ.get(_AFTER_TOOL) == "1" and not self.requests:
            self.requests.append(request.url.path)
            # This assistant was just created with the maintained timing preset.
            arguments = {**_TOOL_ARGUMENTS, "timing": {"mode": "now"}}
            content = (
                _chat_sse_tool_call(arguments=arguments)
                if request.url.path == "/v1/chat/completions"
                else _responses_sse_tool_call(tool_arguments=arguments)
            )
            if request.url.path == "/v1/responses":
                events = [
                    json.loads(part.removeprefix("data: "))
                    for part in content.decode().split("\n\n")
                    if part
                ]
                events[-1]["response"]["usage"] = {
                    "input_tokens": 10,
                    "output_tokens": 3,
                    "total_tokens": 13,
                    "input_tokens_details": {
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                    "output_tokens_details": {"reasoning_tokens": 0},
                }
                content = "".join(
                    f"data: {json.dumps(event)}\n\n" for event in events
                ).encode()
            else:
                usage_chunk = {
                    "id": "usage",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "gpt-5.6",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 3,
                        "total_tokens": 13,
                    },
                }
                content = content.replace(
                    b"data: [DONE]",
                    f"data: {json.dumps(usage_chunk)}\n\ndata: [DONE]".encode(),
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=content,
                request=request,
            )
        self.requests.append(request.url.path)
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        raise AssertionError("blocking provider request unexpectedly resumed")


class _RecoveryWire:
    """Return one real-SDK-compatible response after the restart."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.requests: list[str] = []

    async def send(
        self, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        del args, kwargs
        self.requests.append(request.url.path)
        if request.url.path == "/v1/chat/completions":
            content = _chat_sse_text(self.text)
        elif request.url.path == "/v1/responses":
            content = _responses_sse_text(self.text)
        else:
            raise AssertionError(f"Unexpected provider path: {request.url.path}")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=content,
            request=request,
        )


async def _create_entry(hass: Any) -> Any:
    """Create a persisted entry through the integration's real config flow."""
    from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
    from homeassistant.const import CONF_API_KEY, CONF_NAME
    from homeassistant.data_entry_flow import FlowResultType

    config_flow = importlib.import_module(f"custom_components.{DOMAIN}.config_flow")
    const = importlib.import_module(f"custom_components.{DOMAIN}.const")
    authenticate = AsyncMock(return_value=object())
    with patch.object(config_flow, "get_authenticated_client", authenticate):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Active Request Shutdown Acceptance",
                CONF_API_KEY: "sk-active-request-shutdown",
                const.CONF_BASE_URL: const.DEFAULT_CONF_BASE_URL,
                const.CONF_SKIP_AUTHENTICATION: True,
                const.CONF_API_PROVIDER: "openai",
            },
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def _interrupt_phase(hass: Any, config_dir: Path) -> None:
    """Stop HA while a real SDK request is blocked in its HTTP send call."""
    from homeassistant.components import conversation
    from homeassistant.core import Context

    entry = await _create_entry(hass)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None

    markers = []
    native_started = asyncio.Event()
    native_cancelled = asyncio.Event()
    if os.environ.get(_AFTER_TOOL) == "1":
        from homeassistant.components.homeassistant.exposed_entities import (
            async_expose_entity,
        )

        hass.states.async_set("light.provider_wire", "on")
        async_expose_entity(hass, conversation.DOMAIN, "light.provider_wire", True)

        async def mark(call):
            markers.append(call.data)
            if os.environ.get(_SLOW_NATIVE) == "1":
                native_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    native_cancelled.set()
                    raise

        hass.services.async_register("light", "turn_off", mark)

    wire = _BlockingWire()
    raw_client = _raw_client(agent)
    with patch.object(raw_client._client, "send", wire.send):
        request_task = hass.async_create_task(
            conversation.async_converse(
                hass=hass,
                text="This request should still be in flight when Home Assistant stops",
                conversation_id=None,
                context=Context(),
                language="en",
                agent_id=entry.entry_id,
            )
        )
        if os.environ.get(_SLOW_NATIVE) == "1":
            async with asyncio.timeout(15):
                await native_started.wait()
        else:
            async with asyncio.timeout(15):
                await wire.started.wait()

        assert wire.requests, "provider request never reached the real SDK HTTP seam"
        assert len(markers) == (1 if os.environ.get(_AFTER_TOOL) == "1" else 0)
        (config_dir / _STATE_FILE).write_text(
            json.dumps({"entry_id": entry.entry_id}), encoding="utf-8"
        )

        # This is the contract under test: shutdown must cancel the request that is
        # blocked below the OpenAI SDK instead of hanging indefinitely on it.
        async with asyncio.timeout(20):
            await hass.async_stop()

        if os.environ.get(_SLOW_NATIVE) == "1":
            assert native_cancelled.is_set(), "native function outlived HA shutdown"
        if os.environ.get(_SLOW_NATIVE) != "1":
            assert wire.cancelled.is_set(), "provider send did not receive cancellation"
        assert request_task.done(), "conversation task survived Home Assistant shutdown"
        assert request_task.cancelled(), (
            "interrupted conversation did not end by cancellation"
        )
        assert agent._usage.totals.conversation_count == 1
        assert agent._usage.runs[-1].successful is False


async def _recovery_phase(hass: Any, config_dir: Path) -> None:
    """Cold-start the same config and prove a later conversation works normally."""
    from homeassistant.components import conversation
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.core import Context

    state = json.loads((config_dir / _STATE_FILE).read_text(encoding="utf-8"))
    entries = hass.config_entries.async_entries(DOMAIN)
    assert len(entries) == 1
    entry = entries[0]
    await hass.async_block_till_done()
    assert entry.entry_id == state["entry_id"]
    assert entry.state is ConfigEntryState.LOADED

    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    usage = agent._usage
    assert usage.totals.conversation_count == 1
    assert len(usage.runs) == 1
    interrupted = usage.runs[0]
    assert not interrupted.successful
    assert interrupted.completed_at
    assert interrupted.error_type == "CancelledError"
    assert interrupted.tool_call_count == (
        1 if os.environ.get(_AFTER_TOOL) == "1" else 0
    )
    assert interrupted.total_tokens == (13 if os.environ.get(_AFTER_TOOL) == "1" else 0)
    assert usage.totals.total_tokens == interrupted.total_tokens
    assert interrupted.failed_request_count == (
        0 if os.environ.get(_SLOW_NATIVE) == "1" else 1
    )
    expected_requests = (
        1
        if os.environ.get(_SLOW_NATIVE) == "1"
        else 2
        if os.environ.get(_AFTER_TOOL) == "1"
        else 1
    )
    assert interrupted.request_count == expected_requests
    wire = _RecoveryWire("Recovered cleanly after the interrupted request.")
    raw_client = _raw_client(agent)
    with patch.object(raw_client._client, "send", wire.send):
        result = await conversation.async_converse(
            hass=hass,
            text="Confirm the restarted conversation agent is healthy",
            conversation_id=None,
            context=Context(),
            language="en",
            agent_id=entry.entry_id,
        )

    assert result.response.error_code is None
    assert (
        result.response.as_dict()["speech"]["plain"]["speech"]
        == "Recovered cleanly after the interrupted request."
    )
    assert len(wire.requests) == 1


async def _child_main() -> None:
    """Run one independent Home Assistant process for one acceptance phase."""
    from homeassistant import bootstrap, runner
    from homeassistant.helpers import recorder as recorder_helper

    config_dir = Path(os.environ[_CONFIG_DIR]).resolve()
    phase = os.environ[_CHILD_PHASE]
    sys.path.insert(0, str(config_dir))
    hass = await bootstrap.async_setup_hass(
        runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=True)
    )
    assert hass is not None

    # bootstrap.async_setup_hass() is being used directly rather than via HA's
    # normal runner. Mirror the runner's recorder initialization contract before
    # the config flow loads this integration and its recorder/history/energy
    # dependencies.
    if recorder_helper.DATA_RECORDER not in hass.data:
        recorder_helper.async_initialize_recorder(hass)

    await hass.async_start()

    if phase == "interrupt":
        # _interrupt_phase performs the actual Home Assistant shutdown itself so
        # cancellation happens while the provider request is demonstrably in flight.
        await _interrupt_phase(hass, config_dir)
        return

    try:
        if phase == "recover":
            await _recovery_phase(hass, config_dir)
        else:
            raise AssertionError(f"Unknown active-request shutdown phase: {phase}")
        await hass.async_block_till_done()
    finally:
        await hass.async_stop()


def _run_child(
    config_dir: Path,
    phase: str,
    after_tool: bool = False,
    slow_native: bool = False,
) -> subprocess.CompletedProcess[str]:
    return run_python_child(
        __file__,
        cwd=config_dir,
        extra_env={
            _CHILD_PHASE: phase,
            _CONFIG_DIR: str(config_dir),
            _AFTER_TOOL: "1" if after_tool else "0",
            _SLOW_NATIVE: "1" if slow_native else "0",
        },
        timeout=90,
    )


def _assert_child_ok(result: subprocess.CompletedProcess[str], phase: str) -> None:
    assert result.returncode == 0, (
        f"active-request shutdown phase {phase!r} failed\n"
        f"stdout:\n{result.stdout}\n\nstderr:\n{result.stderr}"
    )


@pytest.mark.parametrize(
    ("after_tool", "slow_native"),
    [(False, False), (True, False), (True, True)],
    ids=["provider", "after-tool-provider", "slow-native-function"],
)
@pytest.mark.usefixtures("socket_enabled")
def test_shutdown_cancels_inflight_provider_request_and_next_boot_is_healthy(
    tmp_path: Path,
    after_tool: bool,
    slow_native: bool,
    unused_tcp_port: int,
) -> None:
    """Stop HA during provider or native work, cold-start, and converse again."""
    repo_root = Path(__file__).resolve().parent.parent
    source = repo_root / "custom_components" / DOMAIN
    config_dir = tmp_path / "ha-config"
    destination = config_dir / "custom_components" / DOMAIN
    destination.parent.mkdir(parents=True)
    shutil.copytree(source, destination)
    (config_dir / "configuration.yaml").write_text(
        isolated_ha_configuration("Active Request Shutdown Acceptance", unused_tcp_port),
        encoding="utf-8",
    )

    interrupted = _run_child(config_dir, "interrupt", after_tool, slow_native)
    _assert_child_ok(interrupted, "interrupt")
    assert (config_dir / ".storage" / "core.config_entries").exists()
    assert (config_dir / _STATE_FILE).exists()

    recovered = _run_child(config_dir, "recover", after_tool, slow_native)
    _assert_child_ok(recovered, "recover")


if __name__ == "__main__" and os.environ.get(_CHILD_PHASE):
    asyncio.run(_child_main())
