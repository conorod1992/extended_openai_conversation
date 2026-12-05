"""Regression coverage for durable delayed Function Tool lifecycle wiring."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, sentinel

import pytest

import custom_components.extended_openai_conversation_responses as integration
from custom_components.extended_openai_conversation_responses import (
    delayed_tools,
    entity as entity_module,
    function_execution,
)
from custom_components.extended_openai_conversation_responses.agent_maintenance import (
    get_agent_maintenance_gate,
)
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    _DELAYED_EXECUTION_MARKER,
    DATA_DELAYED_TOOL_MANAGER,
    DelayedToolCall,
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.entity import (
    ExtendedOpenAIBaseLLMEntity,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
)
from homeassistant.helpers import llm


def _tool(delay_schema: dict | None = None) -> dict:
    properties: dict = {"value": {"type": "integer"}}
    required = ["value"]
    if delay_schema is not None:
        properties["delay"] = delay_schema
        required.append("delay")
    return {
        "spec": {
            "name": "control_light",
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        },
        "function": {"type": "native", "name": "execute_service_single"},
    }


def _legacy_delay_schema() -> dict:
    return {
        "type": "object",
        "properties": {"seconds": {"type": "integer"}},
        "required": ["seconds"],
    }


def _entity(hass) -> SimpleNamespace:
    return SimpleNamespace(
        hass=hass,
        entity_id="conversation.extended_openai",
        should_run_in_background=lambda execution_delay: execution_delay is not None,
    )


async def test_async_setup_activates_delayed_tool_manager_after_entity_hardening(
    hass, monkeypatch
) -> None:
    """Normal integration startup must activate the previously dormant scheduler."""
    order: list[str] = []
    sync_helpers = (
        "apply_openai_compatibility",
        "setup_provider_credentials_websocket",
    )
    for name in sync_helpers:
        monkeypatch.setattr(integration, name, MagicMock())

    async_setup_delayed_tools = AsyncMock(
        side_effect=lambda _hass: order.append("delayed")
    )
    monkeypatch.setattr(
        integration, "async_setup_delayed_tools", async_setup_delayed_tools
    )
    for name in (
        "async_migrate_integration",
        "async_setup_ha_permissions",
        "async_setup_services",
        "async_setup_intercom_services",
        "async_setup_debug_ui",
        "async_setup_management_ui",
    ):
        monkeypatch.setattr(integration, name, AsyncMock())

    from custom_components.extended_openai_conversation_responses import (
        transfer_staging,
    )

    monkeypatch.setattr(transfer_staging, "async_get_transfer_staging", AsyncMock())
    assert await integration.async_setup(hass, {}) is True
    async_setup_delayed_tools.assert_awaited_once_with(hass)
    assert order == ["delayed"]
    assert not hasattr(integration, "install_agent_maintenance_barrier")


@pytest.mark.parametrize(
    ("function_tool", "arguments"),
    [
        (_tool(), {"value": 1}),
        (_tool({"type": "string"}), {"value": 1, "delay": "literal-value"}),
    ],
)
async def test_delay_hook_leaves_immediate_and_literal_delay_arguments_alone(
    hass, monkeypatch, function_tool, arguments
) -> None:
    """Only the documented legacy delay object opts a call into scheduling."""
    original = AsyncMock(return_value=sentinel.immediate)
    monkeypatch.setattr(
        entity_module, "get_function", lambda _kind: SimpleNamespace(execute=original)
    )
    monkeypatch.setattr(
        function_execution,
        "async_validate_function_arguments",
        AsyncMock(side_effect=lambda _hass, _spec, values: dict(values)),
    )

    tool_input = llm.ToolInput(
        id="call-1",
        tool_name="control_light",
        tool_args=arguments,
    )
    result = await ExtendedOpenAIBaseLLMEntity._execute_function_tool(
        _entity(hass), function_tool, tool_input, None, []
    )

    assert tool_result_data(result) == {"result": str(sentinel.immediate)}
    original.assert_awaited_once()


async def test_legacy_delay_object_is_scheduled_durably(hass, monkeypatch) -> None:
    """The documented legacy delay shape is handed to the durable manager."""
    original = AsyncMock(return_value=sentinel.immediate)
    monkeypatch.setattr(
        entity_module, "get_function", lambda _kind: SimpleNamespace(execute=original)
    )
    monkeypatch.setattr(
        function_execution,
        "async_validate_function_arguments",
        AsyncMock(side_effect=lambda _hass, _spec, values: dict(values)),
    )

    manager = DelayedToolManager(hass)
    manager.async_schedule = AsyncMock(
        return_value=SimpleNamespace(call_id="a" * 32, due_at="2026-11-25T14:00:00+00:00")
    )
    hass.data.setdefault(DOMAIN, {})[DATA_DELAYED_TOOL_MANAGER] = manager
    arguments = {"value": 1, "delay": {"seconds": 5}}
    tool_input = llm.ToolInput(
        id="call-2", tool_name="control_light", tool_args=arguments
    )
    entity = _entity(hass)

    result = await ExtendedOpenAIBaseLLMEntity._execute_function_tool(
        entity, _tool(_legacy_delay_schema()), tool_input, None, []
    )

    original.assert_not_awaited()
    manager.async_schedule.assert_awaited_once_with(
        entity,
        "control_light",
        arguments,
        None,
        function_tool=_tool(_legacy_delay_schema()),
        execution_delay=timedelta(seconds=5),
        exposed_entities=[],
    )
    assert tool_result_data(result) == {
        "result": "Scheduled",
        "action_id": "a" * 32,
        "scheduled_at": "2026-11-25T14:00:00+00:00",
        "scheduled_at_local": "2026-11-25T14:00:00+00:00",
    }


async def test_recovered_delayed_execution_strips_scheduler_metadata(
    hass, monkeypatch
) -> None:
    """A recovered durable call executes the function without its legacy delay field."""
    original = AsyncMock(return_value=sentinel.immediate)
    monkeypatch.setattr(
        entity_module, "get_function", lambda _kind: SimpleNamespace(execute=original)
    )
    monkeypatch.setattr(
        function_execution,
        "async_validate_function_arguments",
        AsyncMock(side_effect=lambda _hass, _spec, values: dict(values)),
    )
    function = SimpleNamespace(execute=AsyncMock(return_value="done"))
    monkeypatch.setattr(entity_module, "get_function", MagicMock(return_value=function))

    context = SimpleNamespace()
    setattr(context, _DELAYED_EXECUTION_MARKER, True)
    tool_input = llm.ToolInput(
        id="call-3",
        tool_name="control_light",
        tool_args={"value": 1, "delay": {"seconds": 5}},
    )

    await ExtendedOpenAIBaseLLMEntity._execute_function_tool(
        _entity(hass), _tool(_legacy_delay_schema()), tool_input, context, []
    )

    original.assert_not_awaited()
    function.execute.assert_awaited_once()
    assert function.execute.await_args.args[2] == {"value": 1}


def _due_call(call_id: str = "call-due") -> DelayedToolCall:
    now = delayed_tools.dt_util.utcnow().isoformat()
    return DelayedToolCall(
        call_id=call_id,
        entry_id="entry-1",
        subentry_id="agent-1",
        tool_name="control_light",
        arguments={"value": 1},
        due_at=now,
        created_at=now,
    )


async def test_due_delayed_tool_waits_behind_exclusive_restore(
    hass, monkeypatch
) -> None:
    """A due action cannot cross its live execution boundary during restore."""
    manager = DelayedToolManager(hass)
    manager._started = True
    record = _due_call()
    manager._records[record.call_id] = record
    execute_due = AsyncMock(return_value=False)
    monkeypatch.setattr(manager, "_async_execute_due_detached", execute_due)
    gate = get_agent_maintenance_gate(hass, record.entry_id, record.subentry_id)

    async with gate.exclusive():
        task = asyncio.create_task(manager._async_wait_and_execute(record.call_id))
        await asyncio.sleep(0)
        assert not execute_due.await_count

    await asyncio.wait_for(task, timeout=1)
    execute_due.assert_awaited_once_with(record.call_id)


async def test_active_delayed_tool_holds_restore_until_execution_finishes(
    hass, monkeypatch
) -> None:
    """Restore waits for an already-started delayed execution lease to drain."""
    manager = DelayedToolManager(hass)
    manager._started = True
    record = _due_call("call-active")
    manager._records[record.call_id] = record
    execution_entered = asyncio.Event()
    release_execution = asyncio.Event()
    writer_entered = asyncio.Event()

    async def execute_due(_call_id: str) -> bool:
        execution_entered.set()
        await release_execution.wait()
        return False

    monkeypatch.setattr(manager, "_async_execute_due_detached", execute_due)
    delayed = asyncio.create_task(manager._async_wait_and_execute(record.call_id))
    await asyncio.wait_for(execution_entered.wait(), timeout=1)

    gate = get_agent_maintenance_gate(hass, record.entry_id, record.subentry_id)

    async def restore() -> None:
        async with gate.exclusive():
            writer_entered.set()

    writer = asyncio.create_task(restore())
    await asyncio.sleep(0)
    assert not writer_entered.is_set()

    release_execution.set()
    await asyncio.wait_for(delayed, timeout=1)
    await asyncio.wait_for(writer_entered.wait(), timeout=1)
    await writer
