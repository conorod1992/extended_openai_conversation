"""Independent, staged Home Assistant process for dual installation trials."""

from __future__ import annotations

import asyncio
import importlib
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.components import ai_task, conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_NAME
from homeassistant.core import Context
from homeassistant.helpers import entity_registry as er

# Core initializes the HTTP client alias before the historical OpenAI SDK.
# isort: split

import pytest
from tests_real_ha.provider_wire_helpers import (
    _chat_sse_text,
    _install_wire,
    _raw_client,
    _ScriptedWire,
)

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_REASONING_EFFORT,
    DEFAULT_WORKING_DIRECTORY,
    DOMAIN,
    SERVICE_PROCESS,
)

_ORIGINAL_DOMAIN = "extended_openai_conversation"


def _speech(result: Any) -> str:
    return result.response.as_dict()["speech"]["plain"]["speech"]


async def _assert_fork_default_prompt_turn(hass, agent, agent_id):
    with pytest.MonkeyPatch.context() as monkeypatch:
        wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Fork prompt ready")])
        result = await conversation.async_converse(
            hass=hass,
            text="Check the assistant prompt",
            conversation_id=None,
            context=Context(),
            language="en",
            agent_id=agent_id,
        )
    assert result.response.error_code is None
    assert _speech(result) == "Fork prompt ready"
    assert len(wire.requests) == 1
    messages = wire.requests[0]["body"]["messages"]
    workspace = Path(hass.config.config_dir) / DEFAULT_WORKING_DIRECTORY
    workspace_lines = [
        line
        for message in messages
        if message["role"] in {"system", "developer"}
        for line in message["content"].splitlines()
        if line.startswith("- Workspace:")
    ]
    assert workspace_lines == [f"- Workspace: {workspace}"]


def _assert_component_path(domain: str, config_dir: Path) -> None:
    module = importlib.import_module(f"custom_components.{domain}")
    path = Path(module.__file__).resolve()
    expected = (config_dir / "custom_components" / domain).resolve()
    assert expected in path.parents, f"{domain} loaded from unexpected path: {path}"


async def _create_real_flow_entry(hass: Any, domain: str, title: str) -> Any:
    """Create an entry using that installed integration's real config flow."""
    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.data_entry_flow import FlowResultType

    flow_module = importlib.import_module(f"custom_components.{domain}.config_flow")
    const = importlib.import_module(f"custom_components.{domain}.const")
    with patch.object(
        flow_module,
        "get_authenticated_client",
        AsyncMock(return_value=object()),
    ):
        result = await hass.config_entries.flow.async_init(
            domain, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        payload = {
            CONF_NAME: title,
            CONF_API_KEY: f"sk-{domain}-side-by-side",
            const.CONF_SKIP_AUTHENTICATION: True,
            const.CONF_API_PROVIDER: "openai",
        }
        if hasattr(const, "CONF_BASE_URL") and hasattr(const, "DEFAULT_CONF_BASE_URL"):
            payload[const.CONF_BASE_URL] = const.DEFAULT_CONF_BASE_URL
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], payload
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def _create_builtin(hass: Any) -> Any:
    """Load Core's actual OpenAI platforms without contacting the provider."""
    from openai.resources.models import AsyncModels

    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.data_entry_flow import FlowResultType

    domain = "openai_conversation"
    with patch.object(AsyncModels, "list", AsyncMock()) as models:
        result = await hass.config_entries.flow.async_init(
            domain, context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "sk-local-built-in-only"}
        )
        await hass.async_block_till_done()
        models.assert_awaited()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    assert entry.domain == domain and entry.state is ConfigEntryState.LOADED
    return entry


async def _remove_during_reply(
    hass: Any, removed: Any, survivor: Any, agent_id: str, removed_id: str
) -> None:
    """Hold the real SDK's response until the other entry has been removed."""
    agent = conversation.async_get_agent(hass, agent_id)
    assert agent is not None
    content = f"Reply owned by {survivor.domain}"
    if survivor.domain == DOMAIN:
        client = _raw_client(agent)
        wire = _ScriptedWire([_chat_sse_text(content)])
    else:
        client = agent.client
        wire = _ScriptedWire(
            [
                (
                    200,
                    {
                        "id": "chatcmpl-upstream-isolation",
                        "model": "gpt-4.1",
                        "created": 1234,
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": content},
                            }
                        ],
                    },
                )
            ]
        )

    started, release = asyncio.Event(), asyncio.Event()

    async def hold(*args: Any, **kwargs: Any) -> Any:
        started.set()
        await release.wait()
        return await wire.send(*args, **kwargs)

    with patch.object(client._client, "send", hold):
        async with asyncio.timeout(30):
            async with asyncio.TaskGroup() as group:
                reply = group.create_task(
                    conversation.async_converse(
                        hass=hass,
                        text="Still there?",
                        conversation_id=None,
                        context=Context(),
                        language="en",
                        agent_id=agent_id,
                    )
                )
                await started.wait()
                try:
                    await hass.config_entries.async_remove(removed.entry_id)
                    assert hass.config_entries.async_get_entry(removed.entry_id) is None
                    assert not reply.done()
                finally:
                    release.set()

    await hass.async_block_till_done()
    assert len(wire.requests) == 1
    assert _speech(reply.result()) == content
    assert survivor.state is ConfigEntryState.LOADED
    assert conversation.async_get_agent(hass, agent_id) is agent
    registry = er.async_get(hass)
    assert registry.async_get(agent_id).config_entry_id == survivor.entry_id
    assert registry.async_get(removed_id) is None
    assert hass.services.has_service(survivor.domain, "query_image")


async def _side_by_side_child(config_dir: Path) -> None:
    """Boot both delivered integrations in one genuine Home Assistant process."""
    from homeassistant import bootstrap, runner
    from homeassistant.components.frontend import DATA_PANELS
    from homeassistant.exceptions import HomeAssistantError

    hass = await bootstrap.async_setup_hass(
        runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=True)
    )
    assert hass is not None
    await hass.async_start()
    try:
        titles = {
            _ORIGINAL_DOMAIN: "Side by side Original",
            DOMAIN: "Side by side Fork",
        }
        order = os.environ["EOAI_FIRST"]
        assert order in {"upstream", "fork"}
        domains = list(titles) if order == "upstream" else list(reversed(titles))
        entries = {
            domain: await _create_real_flow_entry(hass, domain, titles[domain])
            for domain in domains
        }
        original, fork = entries[_ORIGINAL_DOMAIN], entries[DOMAIN]
        builtin = (
            await _create_builtin(hass)
            if os.environ["ORIGINAL_RELEASE"] == "2.0.3"
            else None
        )

        _assert_component_path(_ORIGINAL_DOMAIN, config_dir)
        _assert_component_path(DOMAIN, config_dir)
        assert original.domain == _ORIGINAL_DOMAIN
        assert fork.domain == DOMAIN
        assert original.entry_id != fork.entry_id

        registry = er.async_get(hass)
        original_rows = er.async_entries_for_config_entry(registry, original.entry_id)
        fork_rows = er.async_entries_for_config_entry(registry, fork.entry_id)
        assert any(row.domain == conversation.DOMAIN for row in original_rows)
        assert any(row.domain == conversation.DOMAIN for row in fork_rows)
        assert any(row.domain == ai_task.DOMAIN for row in fork_rows)
        assert {row.entity_id for row in original_rows}.isdisjoint(
            {row.entity_id for row in fork_rows}
        )
        assert all(row.config_entry_id == original.entry_id for row in original_rows)
        assert all(row.config_entry_id == fork.entry_id for row in fork_rows)

        assert hass.services.has_service(_ORIGINAL_DOMAIN, "query_image")
        assert hass.services.has_service(_ORIGINAL_DOMAIN, "change_config")
        assert hass.services.has_service(DOMAIN, "query_image")
        assert hass.services.has_service(DOMAIN, SERVICE_PROCESS)

        fork_subentry = next(
            item
            for item in fork.subentries.values()
            if item.subentry_type == "conversation"
        )
        assert hass.config_entries.async_update_subentry(
            fork,
            fork_subentry,
            data={
                **fork_subentry.data,
                CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
                CONF_CHAT_MODEL: "gpt-5.6",
                CONF_REASONING_EFFORT: "none",
                CONF_FUNCTION_TOOLS: [],
            },
        )
        await hass.async_block_till_done()
        from custom_components.extended_openai_conversation_responses.memory import (
            async_get_memory,
        )

        fork_memory = await async_get_memory(
            hass, fork.entry_id, fork_subentry.subentry_id
        )
        await fork_memory.async_add(
            "side-by-side-owner",
            "FORK_SIDE_BY_SIDE_STORAGE_MARKER",
            "identity",
            "explicit",
        )
        storage_files = list((config_dir / ".storage").glob(f"{DOMAIN}.memory.*"))
        assert storage_files
        assert any(
            "FORK_SIDE_BY_SIDE_STORAGE_MARKER" in path.read_text(encoding="utf-8")
            for path in storage_files
        )
        assert not list(
            (config_dir / ".storage").glob(
                f"{_ORIGINAL_DOMAIN}.memory.{fork.entry_id}.*"
            )
        )

        fork_conversation_id = next(
            row.entity_id for row in fork_rows if row.domain == conversation.DOMAIN
        )
        original_conversation_id = next(
            row.entity_id for row in original_rows if row.domain == conversation.DOMAIN
        )
        fork_agent = conversation.async_get_agent(hass, fork_conversation_id)
        assert fork_agent is not None

        async def fork_service_answer(log: Any, **kwargs: Any) -> None:
            del kwargs
            log.async_add_assistant_content_without_tools(
                conversation.AssistantContent(
                    agent_id=fork_agent.entity_id,
                    content="FORK_SERVICE_ROUTE_MARKER",
                )
            )

        with patch.object(fork_agent, "_async_handle_chat_log", fork_service_answer):
            response = await hass.services.async_call(
                DOMAIN,
                SERVICE_PROCESS,
                {"text": "route through the fork", "agent_id": fork_conversation_id},
                blocking=True,
                return_response=True,
            )
        assert response["response"] == "FORK_SERVICE_ROUTE_MARKER"
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_PROCESS,
                {
                    "text": "must not cross domains",
                    "agent_id": original_conversation_id,
                },
                blocking=True,
                return_response=True,
            )

        original_workspace = config_dir / _ORIGINAL_DOMAIN
        fork_workspace = config_dir / DOMAIN
        original_workspace.mkdir(exist_ok=True)
        fork_workspace.mkdir(exist_ok=True)
        (original_workspace / "ownership-marker.txt").write_text(
            "ORIGINAL_WORKSPACE_MARKER", encoding="utf-8"
        )
        (fork_workspace / "ownership-marker.txt").write_text(
            "FORK_WORKSPACE_MARKER", encoding="utf-8"
        )
        assert original_workspace != fork_workspace
        assert (original_workspace / "ownership-marker.txt").read_text(
            encoding="utf-8"
        ) == "ORIGINAL_WORKSPACE_MARKER"
        assert (fork_workspace / "ownership-marker.txt").read_text(
            encoding="utf-8"
        ) == "FORK_WORKSPACE_MARKER"

        assert "extended-openai" in hass.data[DATA_PANELS]
        fork_panel = hass.data[DATA_PANELS]["extended-openai"]

        assert await hass.config_entries.async_unload(original.entry_id)
        await hass.async_block_till_done()
        assert original.state is ConfigEntryState.NOT_LOADED
        assert fork.state is ConfigEntryState.LOADED
        assert conversation.async_get_agent(hass, fork_conversation_id) is fork_agent
        await _assert_fork_default_prompt_turn(hass, fork_agent, fork_conversation_id)
        assert hass.data[DATA_PANELS]["extended-openai"] == fork_panel
        assert (fork_workspace / "ownership-marker.txt").read_text(
            encoding="utf-8"
        ) == "FORK_WORKSPACE_MARKER"
        assert [
            item.content
            for item in await fork_memory.async_search(
                "side-by-side-owner", "FORK_SIDE_BY_SIDE_STORAGE_MARKER"
            )
        ] == ["FORK_SIDE_BY_SIDE_STORAGE_MARKER"]

        assert await hass.config_entries.async_setup(original.entry_id)
        await hass.async_block_till_done()
        assert original.state is ConfigEntryState.LOADED
        assert fork.state is ConfigEntryState.LOADED

        original_agent = conversation.async_get_agent(hass, original_conversation_id)
        assert original_agent is not None
        assert await hass.config_entries.async_unload(fork.entry_id)
        await hass.async_block_till_done()
        assert fork.state is ConfigEntryState.NOT_LOADED
        assert original.state is ConfigEntryState.LOADED
        assert (
            conversation.async_get_agent(hass, original_conversation_id)
            is original_agent
        )
        assert (original_workspace / "ownership-marker.txt").read_text(
            encoding="utf-8"
        ) == "ORIGINAL_WORKSPACE_MARKER"

        assert await hass.config_entries.async_setup(fork.entry_id)
        await hass.async_block_till_done()
        assert fork.state is ConfigEntryState.LOADED
        reloaded_memory = await async_get_memory(
            hass, fork.entry_id, fork_subentry.subentry_id
        )
        assert [
            item.content
            for item in await reloaded_memory.async_search(
                "side-by-side-owner", "FORK_SIDE_BY_SIDE_STORAGE_MARKER"
            )
        ] == ["FORK_SIDE_BY_SIDE_STORAGE_MARKER"]
        assert hass.data[DATA_PANELS]["extended-openai"] == fork_panel

        if builtin is not None:
            builtin_id = next(
                row.entity_id
                for row in er.async_entries_for_config_entry(registry, builtin.entry_id)
                if row.domain == conversation.DOMAIN
            )
            assert builtin_id not in {fork_conversation_id, original_conversation_id}
            builtin_agent = conversation.async_get_agent(hass, builtin_id)
            assert builtin_agent is not None
        if os.environ["EOAI_REMOVE"] == "upstream":
            await _remove_during_reply(
                hass, original, fork, fork_conversation_id, original_conversation_id
            )
            assert hass.data[DATA_PANELS]["extended-openai"] == fork_panel
            assert hass.services.has_service(DOMAIN, SERVICE_PROCESS)
            assert [
                item.content
                for item in await reloaded_memory.async_search(
                    "side-by-side-owner", "FORK_SIDE_BY_SIDE_STORAGE_MARKER"
                )
            ] == ["FORK_SIDE_BY_SIDE_STORAGE_MARKER"]
            await _assert_fork_default_prompt_turn(
                hass,
                conversation.async_get_agent(hass, fork_conversation_id),
                fork_conversation_id,
            )
            workspace, marker = fork_workspace, "FORK_WORKSPACE_MARKER"
        else:
            assert os.environ["EOAI_REMOVE"] == "fork"
            await _remove_during_reply(
                hass, fork, original, original_conversation_id, fork_conversation_id
            )
            assert hass.services.has_service(_ORIGINAL_DOMAIN, "change_config")
            workspace, marker = original_workspace, "ORIGINAL_WORKSPACE_MARKER"
        assert (workspace / "ownership-marker.txt").read_text(
            encoding="utf-8"
        ) == marker
        if builtin is not None:
            assert builtin.state is ConfigEntryState.LOADED
            assert conversation.async_get_agent(hass, builtin_id) is builtin_agent
            assert registry.async_get(builtin_id).config_entry_id == builtin.entry_id
    finally:
        await hass.async_stop()


if __name__ == "__main__":
    import httpx

    with patch.object(
        httpx.AsyncClient, "send", side_effect=AssertionError("Unscripted HTTP request")
    ):
        asyncio.run(_side_by_side_child(Path.cwd()))
