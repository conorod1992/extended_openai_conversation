"""Real-HA process restart coverage for durable delayed Function Tools."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from tests_real_ha.process_harness import (
    ensure_staged_custom_components_package,
    run_python_child,
)

DOMAIN = "extended_openai_conversation_responses"
_CHILD_PHASE = "DELAYED_TOOL_PROCESS_PHASE"
_CONFIG_DIR_ENV = "DELAYED_TOOL_PROCESS_CONFIG_DIR"
_METADATA_FILE = "delayed-tool-process-metadata.json"
_EXECUTIONS_FILE = "delayed-tool-process-executions.jsonl"
_STORE_KEY = f"{DOMAIN}.delayed_tools"
_SERVICE_DOMAIN = "delayed_restart_probe"
_SERVICE_NAME = "record"
_TOOL_NAME = "delayed_restart_probe"
_MARKER = "persisted-delayed-tool"
_DEVICE_ID = "delayed-restart-device"
_PAST_DUE = "2000-01-01T00:00:00+00:00"


def _tool_config() -> dict[str, Any]:
    """Return a configured script tool using the documented legacy delay field."""
    return {
        "spec": {
            "name": _TOOL_NAME,
            "description": "Record one deterministic delayed restart probe.",
            "parameters": {
                "type": "object",
                "properties": {
                    "marker": {"type": "string"},
                    "delay": {
                        "type": "object",
                        "properties": {"seconds": {"type": "number", "minimum": 0}},
                        "required": ["seconds"],
                        "additionalProperties": False,
                    },
                },
                "required": ["marker", "delay"],
                "additionalProperties": False,
            },
        },
        "function": {
            "type": "script",
            "sequence": [
                {
                    "action": f"{_SERVICE_DOMAIN}.{_SERVICE_NAME}",
                    "data": {"marker": "{{ marker }}"},
                }
            ],
        },
        "enabled": True,
    }


def _assert_source_component(config_dir: Path) -> None:
    """Ensure each child is exercising the copied integration under its HA config."""
    module = importlib.import_module(f"custom_components.{DOMAIN}")
    module_path = Path(module.__file__).resolve()
    component_root = (config_dir / "custom_components" / DOMAIN).resolve()
    assert component_root in module_path.parents, (
        "child Home Assistant process imported the integration outside its staged "
        f"config directory: {module_path}"
    )


def _stage_component(source: Path, destination: Path) -> None:
    """Stage the integration while excluding unrelated heavyweight HA dependencies."""
    shutil.copytree(source, destination)
    ensure_staged_custom_components_package(destination.parent.parent)
    manifest_path = destination / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # This subprocess regression is specifically about delayed-tool persistence across
    # a real HA process boundary. energy/history/recorder are unrelated to that path
    # and require optional runtime/system pieces absent from the lightweight Real-HA
    # CI child environment. Keep every other dependency and the production code exact.
    excluded = {"energy", "history", "recorder"}
    manifest["dependencies"] = [
        dependency
        for dependency in manifest.get("dependencies", [])
        if dependency not in excluded
    ]
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


async def _create_entry_and_schedule(
    config_dir: Path,
    *,
    exact: bool = False,
    delay_seconds: int = 30,
    after_schedule: Any = None,
) -> None:
    """First process: create the entry, persist a pending call, then stop HA."""
    from homeassistant import bootstrap, runner
    from homeassistant.components import conversation
    from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
    from homeassistant.const import CONF_API_KEY, CONF_NAME
    from homeassistant.core import Context
    from homeassistant.data_entry_flow import FlowResultType
    from homeassistant.helpers import llm
    from homeassistant.util import dt as dt_util

    sys.path.insert(0, str(config_dir))
    hass = await bootstrap.async_setup_hass(
        runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=False)
    )
    assert hass is not None
    await hass.async_start()

    try:
        agent_config = importlib.import_module(
            f"custom_components.{DOMAIN}.agent_config"
        )
        config_flow = importlib.import_module(f"custom_components.{DOMAIN}.config_flow")
        const = importlib.import_module(f"custom_components.{DOMAIN}.const")
        delayed_tools = importlib.import_module(
            f"custom_components.{DOMAIN}.delayed_tools"
        )
        _assert_source_component(config_dir)

        authenticate = AsyncMock(return_value=object())
        with patch.object(config_flow, "get_authenticated_client", authenticate):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_USER}
            )
            assert result["type"] is FlowResultType.FORM
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"],
                {
                    CONF_NAME: "Delayed Tool Process Restart",
                    CONF_API_KEY: "sk-delayed-process-restart",
                    const.CONF_BASE_URL: const.DEFAULT_CONF_BASE_URL,
                    const.CONF_SKIP_AUTHENTICATION: True,
                    const.CONF_API_PROVIDER: "openai",
                },
            )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        subentry = next(
            item
            for item in entry.subentries.values()
            if item.subentry_type == "conversation"
        )
        updated = dict(subentry.data)
        # Production agent storage keeps Function Tools as YAML text. Persist the
        # acceptance fixture through that same representation so a cold process
        # exercises the real deserialize/validate path rather than an impossible
        # in-memory list shape.
        tool = _tool_config()
        if exact:
            tool["action_timing"] = True
            tool["spec"]["parameters"]["required"] = ["marker"]
        updated[const.CONF_FUNCTION_TOOLS] = yaml.safe_dump(
            [tool], sort_keys=False, allow_unicode=True
        )
        hass.config_entries.async_update_subentry(entry, subentry, data=updated)
        await hass.async_block_till_done()

        entry = hass.config_entries.async_get_entry(entry.entry_id)
        assert entry is not None
        assert entry.state is ConfigEntryState.LOADED
        subentry = next(
            item
            for item in entry.subentries.values()
            if item.subentry_type == "conversation"
        )
        agent = conversation.async_get_agent(hass, entry.entry_id)
        assert agent is not None

        configured = agent_config.configured_function_tools_from_data(subentry.data)
        function_tool = next(
            tool for tool in configured if tool["spec"]["name"] == _TOOL_NAME
        )

        user = await hass.auth.async_create_user("Delayed Restart User")
        execution_arguments: dict[str, Any] = {"marker": _MARKER}
        due_at = None
        if exact:
            due_at = (dt_util.utcnow() + timedelta(minutes=10)).replace(microsecond=0)
            zone = dt_util.get_time_zone(hass.config.time_zone)
            assert zone is not None
            arguments = {
                **execution_arguments,
                "timing": {
                    "mode": "at",
                    "local_time": due_at.astimezone(zone).strftime("%Y-%m-%dT%H:%M:%S"),
                },
            }
        else:
            execution_arguments["delay"] = {"seconds": delay_seconds}
            arguments = execution_arguments
        tool_input = llm.ToolInput(
            id="call-delayed-process-restart",
            tool_name=_TOOL_NAME,
            tool_args=arguments,
            external=True,
        )
        llm_context = SimpleNamespace(
            context=Context(user_id=user.id),
            device_id=_DEVICE_ID,
        )

        if exact:
            timing = importlib.import_module(
                f"custom_components.{DOMAIN}.action_timing"
            )
            exchange = importlib.import_module(
                f"custom_components.{DOMAIN}.tool_exchange"
            )
            budget = importlib.import_module(
                f"custom_components.{DOMAIN}.function_call_budget"
            )
            await exchange.async_execute_tool_exchange(
                agent,
                conversation.ChatLog(hass, "exact-restart"),
                [tool_input],
                [function_tool],
                budget.FunctionCallBudget(1),
                llm_context,
                [],
                timing_specs={
                    _TOOL_NAME: timing.model_timing_spec(function_tool["spec"])
                },
                timing_zone=hass.config.time_zone,
            )
        else:
            await agent._execute_function_tool(
                function_tool, tool_input, llm_context, []
            )

        manager = hass.data[DOMAIN][delayed_tools.DATA_DELAYED_TOOL_MANAGER]
        assert len(manager._records) == 1
        record = next(iter(manager._records.values()))
        assert record.status == "pending"
        assert record.entry_id == entry.entry_id
        assert record.subentry_id == subentry.subentry_id
        assert record.tool_name == _TOOL_NAME
        assert record.user_id == user.id
        assert record.device_id == _DEVICE_ID
        assert record.arguments == execution_arguments
        if due_at is not None:
            assert record.due_at == due_at.isoformat()

        (config_dir / _METADATA_FILE).write_text(
            json.dumps(
                {
                    "entry_id": entry.entry_id,
                    "subentry_id": subentry.subentry_id,
                    "user_id": user.id,
                    "call_id": record.call_id,
                    **(
                        {"exact_due_at": due_at.isoformat()}
                        if due_at is not None
                        else {}
                    ),
                }
            ),
            encoding="utf-8",
        )
        if after_schedule is not None:
            await after_schedule(hass, agent, user, function_tool)
    finally:
        await hass.async_stop()


async def _register_execution_probe(hass: Any, config_dir: Path) -> None:
    """Register a local service whose calls survive as a parent-readable marker."""

    async def record(call: Any) -> None:
        payload = {
            "marker": call.data.get("marker"),
            "user_id": call.context.user_id,
        }
        path = config_dir / _EXECUTIONS_FILE
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")

    hass.services.async_register(_SERVICE_DOMAIN, _SERVICE_NAME, record)


async def _recover_and_execute(config_dir: Path) -> None:
    """Second process: recover the now-due pending call and execute it once."""
    from homeassistant import bootstrap, runner
    from homeassistant.config_entries import ConfigEntryState

    sys.path.insert(0, str(config_dir))
    metadata = json.loads((config_dir / _METADATA_FILE).read_text(encoding="utf-8"))
    hass = await bootstrap.async_setup_hass(
        runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=False)
    )
    assert hass is not None
    await _register_execution_probe(hass, config_dir)
    await hass.async_start()

    try:
        delayed_tools = importlib.import_module(
            f"custom_components.{DOMAIN}.delayed_tools"
        )
        _assert_source_component(config_dir)
        entries = hass.config_entries.async_entries(DOMAIN)
        assert len(entries) == 1
        entry = entries[0]
        assert entry.entry_id == metadata["entry_id"]
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED

        manager = hass.data[DOMAIN][delayed_tools.DATA_DELAYED_TOOL_MANAGER]
        for _ in range(100):
            await hass.async_block_till_done()
            if not manager._records and (config_dir / _EXECUTIONS_FILE).exists():
                break
            await asyncio.sleep(0.05)

        assert manager._records == {}
        executions = _read_executions(config_dir)
        assert executions == [{"marker": _MARKER, "user_id": metadata["user_id"]}]
    finally:
        await hass.async_stop()


async def _child_main() -> None:
    config_dir = Path(os.environ[_CONFIG_DIR_ENV]).resolve()
    phase = os.environ[_CHILD_PHASE]
    if phase in {"schedule", "schedule-exact"}:
        await _create_entry_and_schedule(config_dir, exact=phase == "schedule-exact")
    elif phase == "execute":
        metadata = json.loads((config_dir / _METADATA_FILE).read_text(encoding="utf-8"))
        if exact_due_at := metadata.get("exact_due_at"):
            from homeassistant.util import dt as dt_util

            # Move only the UTC clock used by scheduling. The persisted job
            # keeps the actual instant originally admitted in the other process.
            with patch.object(
                dt_util, "utcnow", return_value=datetime.fromisoformat(exact_due_at)
            ):
                await _recover_and_execute(config_dir)
        else:
            await _recover_and_execute(config_dir)
    else:
        raise AssertionError(f"Unknown delayed-tool process phase: {phase}")


def _run_child(config_dir: Path, phase: str) -> subprocess.CompletedProcess[str]:
    """Run one completely independent Home Assistant Python process."""
    return run_python_child(
        __file__,
        cwd=config_dir,
        extra_env={
            _CHILD_PHASE: phase,
            _CONFIG_DIR_ENV: str(config_dir),
        },
        timeout=30,
    )


def _storage_path(config_dir: Path) -> Path:
    return config_dir / ".storage" / _STORE_KEY


def _read_store(config_dir: Path) -> dict[str, Any]:
    return json.loads(_storage_path(config_dir).read_text(encoding="utf-8"))


def _write_store(config_dir: Path, payload: dict[str, Any]) -> None:
    _storage_path(config_dir).write_text(
        json.dumps(payload, separators=(",", ":")), encoding="utf-8"
    )


def _read_executions(config_dir: Path) -> list[dict[str, Any]]:
    path = config_dir / _EXECUTIONS_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _assert_child_ok(result: subprocess.CompletedProcess[str], phase: str) -> None:
    assert result.returncode == 0, (
        f"delayed-tool HA process phase {phase!r} failed\n"
        f"stdout:\n{result.stdout}\n\nstderr:\n{result.stderr}"
    )


@pytest.mark.usefixtures("socket_enabled")  # Select a free loopback port for HA.
@pytest.mark.parametrize("exact", [False, True], ids=["legacy-delay", "exact-time"])
def test_delayed_tool_survives_process_restart_and_never_replays_execution_boundary(
    tmp_path: Path,
    unused_tcp_port: int,
    exact: bool,
) -> None:
    """A pending delayed call survives a real restart and executes exactly once."""
    repo_root = Path(__file__).resolve().parents[1]
    source = repo_root / "custom_components" / DOMAIN
    config_dir = tmp_path / "ha-config"
    destination = config_dir / "custom_components" / DOMAIN
    destination.parent.mkdir(parents=True)
    _stage_component(source, destination)
    (config_dir / "configuration.yaml").write_text(
        "homeassistant:\n  name: Delayed Tool Process Restart\n"
        f"http:\n  server_host: 127.0.0.1\n  server_port: {unused_tcp_port}\n",
        encoding="utf-8",
    )

    scheduled = _run_child(config_dir, "schedule-exact" if exact else "schedule")
    _assert_child_ok(scheduled, "schedule")

    persisted = _read_store(config_dir)
    calls = persisted["data"]["calls"]
    assert len(calls) == 1
    original = calls[0]
    assert original["status"] == "pending"
    assert original["tool_name"] == _TOOL_NAME
    assert original["device_id"] == _DEVICE_ID

    if not exact:
        calls[0]["due_at"] = _PAST_DUE
        _write_store(config_dir, persisted)

    executed = _run_child(config_dir, "execute")
    _assert_child_ok(executed, "execute")
    assert len(_read_executions(config_dir)) == 1
    after_execution = _read_store(config_dir)
    assert after_execution["data"]["calls"] == []

    # A completely fresh third process supplies an independent replay witness:
    # durable scheduler state is empty and no second downstream effect appears.
    replay_probe = _run_child(config_dir, "execute")
    _assert_child_ok(replay_probe, "execute-replay-probe")
    assert _read_store(config_dir)["data"]["calls"] == []
    assert len(_read_executions(config_dir)) == 1


if __name__ == "__main__" and os.environ.get(_CHILD_PHASE):
    asyncio.run(_child_main())
