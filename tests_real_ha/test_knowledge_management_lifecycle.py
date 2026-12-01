"""Knowledge management lifecycle acceptance through real HA and provider wire."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_KNOWLEDGE_ENABLED,
)
from custom_components.extended_openai_conversation_responses.knowledge import (
    HomeAssistantKnowledgeStorage,
)
from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_knowledge_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _chat_tool_result,
    _say,
    _tool_names,
)
from tests_real_ha.test_management_backend_acceptance import (
    _admin_client,
    _management_call,
    _management_response,
)
from tests_real_ha.test_provider_wire_e2e import _install_wire

_QUERY = "lifecycle reference marker"
_OLD_MARKER = "atlas-copper"
_NEW_MARKER = "atlas-indigo"
_CREATE_CALL = "call-knowledge-live-create"
_UPDATE_CALL = "call-knowledge-live-update"
_REENABLE_CALL = "call-knowledge-live-reenable"
_KNOWLEDGE_TOOLS = {"knowledge_search", "knowledge_list", "knowledge_get"}


def _search_results(wire: Any, call_id: str) -> list[dict[str, Any]]:
    """Decode one Knowledge search result by exact provider tool-call identity."""
    for request in wire.requests:
        body = request["body"]
        if any(
            item.get("role") == "tool" and item.get("tool_call_id") == call_id
            for item in body.get("messages", [])
        ):
            result = _chat_tool_result(body, call_id)
            return result["results"]
    raise AssertionError(
        f"Provider request containing Knowledge tool result {call_id!r} was not captured"
    )


def _assert_knowledge_tools_absent(body: dict[str, Any]) -> None:
    """Assert an unavailable Knowledge Library is not exposed to the provider."""
    assert _KNOWLEDGE_TOOLS.isdisjoint(
        _tool_names(body, API_MODE_CHAT_COMPLETIONS)
    )


@pytest.mark.asyncio
async def test_management_mutations_update_loaded_agent_knowledge_immediately(
    hass: HomeAssistant,
    hass_ws_client: Any,
    monkeypatch: Any,
) -> None:
    """Join real management CRUD to the same loaded agent and provider boundary."""
    entry = _make_entry(
        "Knowledge Lifecycle Acceptance",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_KNOWLEDGE_ENABLED: True,
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    assert agent._knowledge is not None

    client = await _admin_client(hass, hass_ws_client)
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(
                _CREATE_CALL,
                "knowledge_search",
                {"query": _QUERY, "limit": 5},
            ),
            _chat_sse_text("The created Knowledge source is available."),
            _chat_sse_tool_call(
                _UPDATE_CALL,
                "knowledge_search",
                {"query": _QUERY, "limit": 5},
            ),
            _chat_sse_text("The updated Knowledge source is available."),
            _chat_sse_text("The disabled Knowledge source is unavailable."),
            _chat_sse_tool_call(
                _REENABLE_CALL,
                "knowledge_search",
                {"query": _QUERY, "limit": 5},
            ),
            _chat_sse_text("The re-enabled Knowledge source is available."),
            _chat_sse_text("The deleted Knowledge source is unavailable."),
        ],
    )

    creation = dict(
        title="Runtime lifecycle handbook",
        description="Knowledge management lifecycle reference",
        content=f"The lifecycle reference marker is {_OLD_MARKER}.",
        enabled=True,
        create_token="a" * 32,
    )
    created = await _management_call(
        client, entry=entry, section="knowledge", action="create", **creation,
    )
    source_id = created["source"]["source_id"]

    for action, payload, field in (
        ("get", {"source_id": 12}, "source_id"),
        ("update", {"source_id": source_id, "confirm_duplicate": "true"}, "confirm_duplicate"),
        ("delete", {"source_id": "x" * 129, "confirm": True}, "source_id"),
    ):
        rejected = await _management_response(
            client, entry=entry, section="knowledge", action=action, **payload,
        )
        assert not rejected["success"], rejected
        assert field in rejected["error"]["message"]

    await _say(hass, agent, "Find the lifecycle reference marker.")
    created_results = _search_results(wire, _CREATE_CALL)
    assert len(created_results) == 1
    assert created_results[0]["source_id"] == source_id
    assert _OLD_MARKER in created_results[0]["excerpt"]

    updated = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="update",
        source_id=source_id,
        content=f"The lifecycle reference marker is {_NEW_MARKER}.",
    )
    assert updated["source"]["source_id"] == source_id

    await _say(hass, agent, "Find the lifecycle reference marker again.")
    updated_results = _search_results(wire, _UPDATE_CALL)
    assert len(updated_results) == 1
    assert updated_results[0]["source_id"] == source_id
    assert _NEW_MARKER in updated_results[0]["excerpt"]
    assert _OLD_MARKER not in updated_results[0]["excerpt"]

    disabled = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="update",
        source_id=source_id,
        enabled=False,
    )
    assert disabled["source"]["enabled"] is False

    disabled_request_index = len(wire.requests)
    await _say(hass, agent, "Search for the lifecycle reference marker.")
    assert len(wire.requests) == disabled_request_index + 1
    _assert_knowledge_tools_absent(wire.requests[disabled_request_index]["body"])

    listed = await _management_call(
        client, entry=entry, section="knowledge", action="list"
    )
    stored = next(source for source in listed["sources"] if source["source_id"] == source_id)
    assert stored["enabled"] is False

    reenabled = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="update",
        source_id=source_id,
        enabled=True,
    )
    assert reenabled["source"]["enabled"] is True

    await _say(hass, agent, "Search after re-enabling the lifecycle reference marker.")
    reenabled_results = _search_results(wire, _REENABLE_CALL)
    assert len(reenabled_results) == 1
    assert reenabled_results[0]["source_id"] == source_id
    assert _NEW_MARKER in reenabled_results[0]["excerpt"]
    assert _OLD_MARKER not in reenabled_results[0]["excerpt"]

    deleted = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="delete",
        source_id=source_id,
        confirm=True,
    )
    assert deleted["deleted"] == 1

    deleted_request_index = len(wire.requests)
    await _say(hass, agent, "Search once more for the lifecycle reference marker.")
    assert len(wire.requests) == deleted_request_index + 1
    _assert_knowledge_tools_absent(wire.requests[deleted_request_index]["body"])

    after_delete = await _management_call(
        client, entry=entry, section="knowledge", action="list"
    )
    assert all(source["source_id"] != source_id for source in after_delete["sources"])

    for _ in range(2):
        replay = await _management_call(
            client, entry=entry, section="knowledge", action="create", **creation,
        )
        assert replay == {
            "status": "deleted_after_create",
            "creation_receipt": {
                "source_id": source_id,
                "created_at": created["source"]["created_at"],
            },
        }
    get_deleted = await _management_response(
        client, entry=entry, section="knowledge", action="get", source_id=source_id,
    )
    assert not get_deleted["success"]
    assert agent._knowledge.total_source_count == 0

    # Knowledge is stored outside config-entry options: management mutations must be
    # visible to the already-loaded agent without an integration reload.
    assert conversation.async_get_agent(hass, entry.entry_id) is agent


async def test_partially_corrupted_library_is_read_only_over_management(
    hass: HomeAssistant, hass_ws_client: Any,
) -> None:
    entry = _make_entry(
        "Read-only Knowledge", include_ai_task=False,
        conversation_options={CONF_KNOWLEDGE_ENABLED: True},
    )
    subentry_id = next(iter(entry.subentries))
    storage = HomeAssistantKnowledgeStorage(hass, entry.entry_id, subentry_id)
    timestamp = "2026-01-01T00:00:00+00:00"
    records = {"sources": [
        {
            "source_id": "readable",
            "title": "Readable reference",
            "description": "",
            "content": "Keep this readable during repair.",
            "created_at": timestamp,
            "updated_at": timestamp,
            "enabled": True,
        },
        {"source_id": "malformed"},
    ]}
    await storage.async_save(records)
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    async def command(action, **payload):
        return await _management_call(client, entry=entry, section="knowledge", action=action, **payload)

    listing = await command("list")
    assert listing["sources_read_only"] is True
    assert [item["source_id"] for item in listing["sources"]] == ["readable"]
    read = await command("get", source_id="readable")
    assert read["sources_read_only"] is True
    assert read["source"]["content"] == "Keep this readable during repair."
    assert (await command("set_enabled", enabled=False))["knowledge_enabled"] is False
    for action, payload in (
        ("create", {"title": "New", "content": "Cannot create"}),
        ("update", {"source_id": "readable", "title": "Cannot update"}),
        ("delete", {"source_id": "readable", "confirm": True}),
        ("set_enabled", {"enabled": True}),
    ):
        response = await _management_response(
            client, entry=entry, section="knowledge", action=action, **payload,
        )
        assert not response["success"]
        assert "needs repair" in response["error"]["message"]
    assert await storage.async_load() == records
