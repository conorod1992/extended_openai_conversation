"""Real Home Assistant acceptance tests for the management WebSocket backend."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import (
    CLIENT_ID,
    MockConfigEntry,
    MockUser,
)

from custom_components.extended_openai_conversation_responses import (
    memory as memory_module,
    request_rules as request_rules_module,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_MEMORY_MODE,
    CONF_SKIP_AUTHENTICATION,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    FUNCTION_GROUP_LOADING_ON_DEMAND,
    MEMORY_MODE_MANUAL,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    WS_COMMAND,
)
from homeassistant.components.frontend import DATA_PANELS
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant

ADMIN_ID = "management-acceptance-admin"


async def test_manual_shared_memory_creation_uses_selected_owner_when_sharing_is_off(
    hass, hass_ws_client
):
    from custom_components.extended_openai_conversation_responses.const import SHARED_MEMORY_DISABLED
    from custom_components.extended_openai_conversation_responses.scope import SHARED_HOUSEHOLD_SCOPE_ID
    from tests_real_ha.test_cross_feature_acceptance import _agent

    agent = await _agent(hass, memory_mode=MEMORY_MODE_MANUAL, shared_memory_mode=SHARED_MEMORY_DISABLED)
    client = await _admin_client(hass, hass_ws_client)
    personal = f"user:{ADMIN_ID}"
    shared = SHARED_HOUSEHOLD_SCOPE_ID
    async def command(action, **payload):
        return await _management_call(client, entry=agent.entry, section="memories", action=action, **payload)

    direct = await command("add", scope_id=shared, content="The spare key is in the cupboard")
    crossed = await command("add", scope_id=personal, target_scope_id=shared, content="The spare key is in the cupboard")
    assert direct["scope_id"] == crossed["scope_id"] == shared
    assert crossed["status"] == "duplicate"
    assert direct["memory"]["memory_id"] == crossed["memory"]["memory_id"]
    record = await command("add", scope_id=personal, content="Personal fact")
    moved = await _management_response(
        client, entry=agent.entry, section="memories", action="update",
        scope_id=personal, target_scope_id=shared, memory_id=record["memory"]["memory_id"],
        expected_revision=record["memory"]["revision"], content="Personal fact",
    )
    assert not moved["success"]
    assert "Shared household memory is disabled" in moved["error"]["message"]


@pytest.mark.asyncio
async def test_only_unified_memory_and_knowledge_commands_are_registered(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Real startup leaves legacy APIs unreachable and preserves Knowledge CRUD."""
    entry = _entry("Unified Data Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    assert "extended-openai-memory" not in hass.data[DATA_PANELS]
    assert "extended-openai" in hass.data[DATA_PANELS]
    registered_routes = "\n".join(
        str(resource) for resource in hass.http.app.router.resources()
    )
    assert "memory-panel.js" not in registered_routes
    assert "memory-management-panel.js" not in registered_routes

    for legacy_command in ("manage", "knowledge"):
        await client.send_json_auto_id(
            {"type": f"{DOMAIN}/{legacy_command}", "action": "agents"}
        )
        response = await client.receive_json()
        assert response["success"] is False
        assert response["error"]["code"] == "unknown_command"

    memories = await _management_call(
        client, entry=entry, section="memories", action="list"
    )
    assert memories["memories"] == []
    await _management_call(
        client,
        entry=entry,
        section="memories",
        action="add",
        content="Bins go out Friday",
        category="home",
        subject="Bins",
        key="bins.day",
        valid_from="2026-09-01T00:00:00Z",
    )
    listed_memory = (
        await _management_call(client, entry=entry, section="memories", action="list")
    )["memories"][0]
    updated_memory = await _management_call(
        client,
        entry=entry,
        section="memories",
        action="update",
        memory_id=listed_memory["memory_id"],
        content="Bins go out Thursday",
        expected_revision=listed_memory["revision"],
        clear_fields=["subject"],
    )
    assert updated_memory["memory"]["subject"] is None
    assert "last_confirmed_at" not in updated_memory["memory"]
    assert "importance" not in updated_memory["memory"]
    conflict = await _management_response(
        client,
        entry=entry,
        section="memories",
        action="update",
        memory_id=listed_memory["memory_id"],
        content="Stale edit",
        expected_revision=listed_memory["revision"],
    )
    assert conflict["success"] is False
    assert "changed since it was loaded" in conflict["error"]["message"]
    created = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="create",
        title="Manual",
        content="Original content",
        enabled=False,
    )
    source_id = created["source"]["source_id"]
    listed = await _management_call(
        client, entry=entry, section="knowledge", action="list"
    )
    assert listed["stats"]["knowledge_source_count"] == 1
    assert listed["stats"]["knowledge_enabled_source_count"] == 0
    assert listed["sources"][0]["enabled"] is False
    assert "content" not in listed["sources"][0]
    await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="update",
        source_id=source_id,
        content="Updated content",
        enabled=True,
    )
    fetched = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="get",
        source_id=source_id,
    )
    assert fetched["source"]["content"] == "Updated content"
    assert fetched["source"]["enabled"] is True

    normal_user = MockUser(id="knowledge-non-admin", is_owner=False)
    assert normal_user.is_admin is False
    normal_user.add_to_hass(hass)
    token = await hass.auth.async_create_refresh_token(normal_user, CLIENT_ID)
    normal_client = await hass_ws_client(
        hass, hass.auth.async_create_access_token(token)
    )
    for action in ("list", "get", "create", "update", "delete"):
        response = await _management_response(
            normal_client,
            entry=entry,
            section="knowledge",
            action=action,
            source_id=source_id,
            confirm=True,
        )
        assert response["success"] is False
        assert "Administrator permission" in response["error"]["message"]

    unconfirmed = await _management_response(
        client,
        entry=entry,
        section="knowledge",
        action="delete",
        source_id=source_id,
    )
    assert unconfirmed["success"] is False
    assert "confirmation" in unconfirmed["error"]["message"]
    deleted = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="delete",
        source_id=source_id,
        confirm=True,
    )
    assert deleted["deleted"] == 1
    assert deleted["stats"]["knowledge_source_count"] == 0


def _entry(title: str = "Management Backend Acceptance") -> MockConfigEntry:
    """Build one local-only conversation entry for management acceptance tests."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data={
            CONF_API_KEY: "sk-management-backend-acceptance",
            CONF_SKIP_AUTHENTICATION: True,
        },
        version=CONFIG_ENTRY_VERSION,
        subentries_data=[
            {
                "data": {CONF_MEMORY_MODE: MEMORY_MODE_MANUAL},
                "subentry_type": "conversation",
                "title": f"{title} Conversation",
                "unique_id": None,
            }
        ],
    )


async def _setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Load the integration through Home Assistant's real config-entry manager."""
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


def _conversation_subentry(entry: MockConfigEntry):
    """Return the entry's conversation subentry."""
    return next(
        subentry
        for subentry in entry.subentries.values()
        if subentry.subentry_type == "conversation"
    )


async def _admin_client(
    hass: HomeAssistant,
    hass_ws_client: Any,
    *,
    user_id: str = ADMIN_ID,
    name: str = "Management Acceptance Admin",
) -> Any:
    """Create a genuine authenticated Home Assistant admin WebSocket client."""
    admin = MockUser(id=user_id, name=name, is_owner=True)
    admin.add_to_hass(hass)
    refresh_token = await hass.auth.async_create_refresh_token(admin, CLIENT_ID)
    access_token = hass.auth.async_create_access_token(refresh_token)
    client = await hass_ws_client(hass, access_token)
    client._eoai_test_hass = hass
    return client


async def _management_response(
    client: Any,
    *,
    entry: MockConfigEntry,
    section: str,
    action: str,
    **payload: Any,
) -> dict[str, Any]:
    """Call the registered management command and return the raw HA WS response."""
    subentry = _conversation_subentry(entry)
    await client.send_json_auto_id(
        {
            "type": WS_COMMAND,
            "section": section,
            "action": action,
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            **payload,
        }
    )
    response = await client.receive_json()
    if (
        section == "configuration"
        and action == "update"
        and (test_hass := getattr(client, "_eoai_test_hass", None))
    ):
        await test_hass.async_block_till_done()
    return response


async def _management_call(
    client: Any,
    *,
    entry: MockConfigEntry,
    section: str,
    action: str,
    **payload: Any,
) -> dict[str, Any]:
    """Call the registered management command and require a successful response."""
    response = await _management_response(
        client,
        entry=entry,
        section=section,
        action=action,
        **payload,
    )
    assert response["success"], response
    return response["result"]


def _evict_durable_management_managers(hass: HomeAssistant) -> None:
    """Discard process-local manager objects while retaining HA's durable stores."""
    hass.data.pop(memory_module._MEMORY_MANAGERS, None)
    hass.data.pop(request_rules_module._MANAGERS, None)
    hass.data.pop(request_rules_module._RUNTIMES, None)


async def _fresh_reload(hass: HomeAssistant, entry: MockConfigEntry, *, extra_manager_keys: tuple[str, ...] = ()) -> None:
    """Reload the entry with fresh durable managers, approximating a restart boundary."""
    # Config-subentry writes can schedule the integration's update listener. Let any
    # such reload finish before deliberately crossing our own unload/load boundary.
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED

    _evict_durable_management_managers(hass)
    for key in extra_manager_keys:
        hass.data.pop(key, None)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.asyncio
async def test_prompt_preview_actions_reach_real_websocket_without_mutating_config(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Both preview aliases return assembled data without saving a draft."""
    entry = _entry("Management prompt preview")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    before = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    for action in ("prompt_preview", "request_preview"):
        preview = await _management_call(
            client, entry=entry, section="configuration", action=action, config={}
        )
        assert isinstance(preview["prompt"], str) and preview["prompt"]
        assert isinstance(preview["notes"], list)
    after = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    assert after["revision"] == before["revision"]
    assert after["config"] == before["config"]


@pytest.mark.asyncio
async def test_support_preview_requires_admin_and_explicit_capture_opt_in(
    hass: HomeAssistant, hass_ws_client: Any, monkeypatch
) -> None:
    """Keep support requests strictly local and separate from the debug export."""
    from custom_components.extended_openai_conversation_responses.debug import (
        get_debug_manager,
    )

    marker = "Private conversation and deployment"
    entry = _entry(marker)
    await _setup_entry(hass, entry)
    agent = _conversation_subentry(entry)
    before = agent.data
    admin = await _admin_client(hass, hass_ws_client)
    user = MockUser(id="support-reader", is_owner=False, groups=[])
    user.add_to_hass(hass)
    refresh = await hass.auth.async_create_refresh_token(user, CLIENT_ID)
    reader = await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))
    command = {"entry": entry, "section": "diagnostics", "action": "support_preview"}
    denied = await _management_response(
        reader, **command, settings={"include_debug": True}
    )
    assert denied["success"] is False
    assert "Administrator" in denied["error"]["message"]

    manager = get_debug_manager(hass, entry.entry_id, agent.subentry_id)
    assert not manager.enabled
    network = AsyncMock(
        side_effect=AssertionError("Support preview contacted provider")
    )
    monkeypatch.setattr(entry.runtime_data, "post", network)
    initial = await _management_call(admin, **command, settings={"include_debug": True})
    assert initial["capture"] is None
    assert not manager.enabled
    manager.configure(enabled=True)
    trace = manager.begin(
        entry_id=entry.entry_id,
        subentry_id=agent.subentry_id,
        user_input={"text": marker},
        incoming_conversation_id=marker,
    )
    trace.record_phase("provider_response", {"output": marker})
    manager.finish(trace, successful=False, error=RuntimeError(marker))
    try:
        plain = await _management_call(admin, **command)
        assert "capture" not in plain
        assert plain["provider"] == "openai"
        assert plain["definitions"] > 0
        captured = await _management_call(
            admin, **command, settings={"include_debug": True}
        )
        assert captured.pop("capture") == {
            "incomplete": False,
            "result": "failed",
            "phase": "provider_response",
            "effect": None,
        }
        assert captured == plain
        for secret in (
            entry.entry_id,
            agent.subentry_id,
            entry.data[CONF_API_KEY],
            marker,
        ):
            assert secret not in json.dumps(plain)
        bad = await _management_response(
            admin, **command, settings={"include_debug": "yes"}
        )
        assert bad["success"] is False
        assert manager.enabled and len(manager.summaries()) == 1
        assert _conversation_subentry(entry).data is before
        network.assert_not_awaited()
    finally:
        manager.configure(enabled=False)
        manager.clear()


@pytest.mark.asyncio
async def test_configuration_round_trip_through_management_websocket(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Configuration written over WS survives a genuine integration reload."""
    entry = _entry("Configuration Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    before = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    saved = await _management_call(
        client,
        entry=entry,
        section="configuration",
        action="update",
        revision=before["revision"],
        title="Configuration Acceptance Saved",
        config={CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 47},
    )
    assert saved["title"] == "Configuration Acceptance Saved"
    assert saved["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 47

    await _fresh_reload(hass, entry)

    reloaded = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    assert reloaded["title"] == "Configuration Acceptance Saved"
    assert reloaded["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 47


@pytest.mark.asyncio
async def test_configuration_live_metadata_uses_non_reserved_websocket_field(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Live configuration metadata must cross the genuine HA WS schema boundary."""
    entry = _entry("Live Metadata Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    result = await _management_call(
        client,
        entry=entry,
        section="configuration",
        action="live_metadata",
        metadata_keys=["local_handling", "exposed_attribute_catalog"],
    )

    assert "local_handling" in result
    assert "exposed_attribute_catalog" in result


@pytest.mark.asyncio
async def test_stale_configuration_revision_cannot_overwrite_newer_save(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Two genuine HA clients must not lose a newer configuration update."""
    entry = _entry("Configuration Concurrency Acceptance")
    await _setup_entry(hass, entry)
    client_a = await _admin_client(
        hass,
        hass_ws_client,
        user_id="management-concurrency-a",
        name="Management Concurrency A",
    )
    client_b = await _admin_client(
        hass,
        hass_ws_client,
        user_id="management-concurrency-b",
        name="Management Concurrency B",
    )

    snapshot_a = await _management_call(
        client_a, entry=entry, section="configuration", action="get"
    )
    snapshot_b = await _management_call(
        client_b, entry=entry, section="configuration", action="get"
    )
    assert snapshot_b["revision"] == snapshot_a["revision"]
    assert snapshot_b["title"] == snapshot_a["title"]
    baseline_timeout = snapshot_a["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES]

    winner = await _management_call(
        client_a,
        entry=entry,
        section="configuration",
        action="update",
        revision=snapshot_a["revision"],
        title="Configuration Concurrency Winner",
        config={CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 41},
    )
    assert winner["title"] == "Configuration Concurrency Winner"
    assert winner["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 41
    assert winner["revision"] != snapshot_a["revision"]

    stale_response = await _management_response(
        client_b,
        entry=entry,
        section="configuration",
        action="update",
        revision=snapshot_b["revision"],
        title="Configuration Concurrency Stale",
        config={CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: 52},
    )
    assert stale_response["success"] is False
    assert "changed in another tab" in stale_response["error"]["message"].lower()

    authoritative = await _management_call(
        client_b, entry=entry, section="configuration", action="get"
    )
    assert authoritative["title"] == "Configuration Concurrency Winner"
    assert authoritative["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == 41
    assert authoritative["revision"] == winner["revision"]

    # After re-reading the authoritative revision, the stale client is healthy and
    # can make a normal subsequent write. Restore the original values as cleanup.
    recovered = await _management_call(
        client_b,
        entry=entry,
        section="configuration",
        action="update",
        revision=authoritative["revision"],
        title=snapshot_a["title"],
        config={CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES: baseline_timeout},
    )
    assert recovered["title"] == snapshot_a["title"]
    assert recovered["config"][CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES] == baseline_timeout
    assert recovered["revision"] != winner["revision"]


@pytest.mark.asyncio
async def test_function_tools_and_groups_round_trip_through_management_websocket(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Function Tool and Group management writes survive a real reload."""
    entry = _entry("Function Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    tool = {
        "spec": {
            "name": "acceptance_user_lookup",
            "description": "Return the current Home Assistant user's display name.",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "get_user_from_user_id"},
    }
    tool_saved = await _management_call(
        client,
        entry=entry,
        section="tools",
        action="save",
        tool=tool,
    )
    assert any(
        item["spec"]["name"] == "acceptance_user_lookup"
        for item in tool_saved["functions"]
    )

    group = {
        "id": "acceptance_group",
        "name": "Acceptance Group",
        "description": "Functions persisted by the real-HA management acceptance test.",
        "loading_mode": FUNCTION_GROUP_LOADING_ON_DEMAND,
        "functions": ["acceptance_user_lookup"],
        "enabled": True,
    }
    group_saved = await _management_call(
        client,
        entry=entry,
        section="tools",
        action="save_group",
        group=group,
    )
    assert any(
        item["id"] == "acceptance_group"
        and item["functions"] == ["acceptance_user_lookup"]
        for item in group_saved["function_groups"]
    )

    await _fresh_reload(hass, entry)

    reloaded = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    reloaded_tool = next(
        item
        for item in reloaded["config"]["functions"]
        if item["spec"]["name"] == "acceptance_user_lookup"
    )
    assert reloaded_tool["function"] == {
        "type": "native",
        "name": "get_user_from_user_id",
    }
    reloaded_group = next(
        item
        for item in reloaded["config"]["function_groups"]
        if item["id"] == "acceptance_group"
    )
    assert reloaded_group["functions"] == ["acceptance_user_lookup"]
    assert reloaded_group["loading_mode"] == FUNCTION_GROUP_LOADING_ON_DEMAND


@pytest.mark.asyncio
async def test_consecutive_live_management_writes_do_not_reload_or_block_overview(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """Live subentry writes leave the next WS operation immediately available."""
    entry = _entry("Consecutive Live Management Write Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    reload_entry = AsyncMock(return_value=True)
    hass.config_entries.async_reload = reload_entry

    revision: str | None = None
    for name in ("delete_probe_a", "delete_probe_b"):
        saved = await _management_call(
            client,
            entry=entry,
            section="tools",
            action="save",
            **({"revision": revision} if revision is not None else {}),
            tool={
                "spec": {
                    "name": name,
                    "description": "Consecutive deletion lifecycle probe.",
                    "parameters": {"type": "object", "properties": {}},
                },
                "function": {"type": "native", "name": "get_user_from_user_id"},
            },
        )
        revision = saved["revision"]

    group_saved = await _management_call(
        client,
        entry=entry,
        section="tools",
        action="save_group",
        revision=revision,
        group={
            "id": "delete_probe_group",
            "name": "Delete probe group",
            "description": "Exercises the shared Function Tool persistence boundary.",
            "loading_mode": FUNCTION_GROUP_LOADING_ON_DEMAND,
            "functions": ["delete_probe_a"],
            "enabled": True,
        },
    )
    revision = group_saved["revision"]
    group_deleted = await _management_call(
        client,
        entry=entry,
        section="tools",
        action="delete_group",
        group_id="delete_probe_group",
        confirm=True,
        revision=revision,
    )
    revision = group_deleted["revision"]

    results = []
    for name in ("delete_probe_a", "delete_probe_b"):
        deleted = await _management_call(
            client,
            entry=entry,
            section="tools",
            action="delete",
            name=name,
            confirm=True,
            revision=revision,
        )
        revision = deleted["revision"]
        results.append(deleted)

    knowledge = await _management_call(
        client,
        entry=entry,
        section="knowledge",
        action="set_enabled",
        enabled=True,
    )
    assert knowledge["knowledge_enabled"] is True

    guest = await _management_call(
        client, entry=entry, section="guest_mode", action="get"
    )
    guest_saved = await _management_call(
        client,
        entry=entry,
        section="guest_mode",
        action="save_policy",
        revision=guest["revision"],
        config=guest["config"],
    )
    settings_current = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    settings_saved = await _management_call(
        client,
        entry=entry,
        section="settings",
        action="update",
        settings={},
        revision=settings_current["revision"],
    )

    overview = await _management_call(
        client, entry=entry, section="overview", action="summary"
    )
    await hass.async_block_till_done()

    assert overview["agent"]["subentry_id"] == _conversation_subentry(entry).subentry_id
    assert reload_entry.await_count == 0
    assert guest_saved["revision"]
    assert "settings" in settings_saved
    assert all(result["_performance"]["live_runtime_update"] for result in results)
    assert all(
        result["_performance"]["maintenance_lease_ms"] >= 0 for result in results
    )
    assert all(
        result["_performance"]["dependency_reference_lookup_ms"] >= 0
        for result in results
    )


@pytest.mark.asyncio
async def test_request_rules_round_trip_through_management_websocket(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """A Request Rule created over WS is rehydrated from storage after reload."""
    entry = _entry("Request Rules Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    created = await _management_call(
        client,
        entry=entry,
        section="request_rules",
        action="create",
        rule={
            "id": "acceptance-good-night",
            "name": "Acceptance good night",
            "enabled": True,
            "phrases": ["acceptance good night"],
            "match_type": "equals",
            "action_type": "local_action",
            "action": {
                "actions": [
                    {
                        "domain": "script",
                        "service": "turn_on",
                        "target": {"entity_id": ["script.acceptance_goodnight"]},
                        "data": {},
                    }
                ],
                "success_response": "Acceptance complete",
                "failure_response": "Acceptance failed safely",
            },
            "matching_behavior": "defaults",
            "matching": dict(request_rules_module.DEFAULT_MATCHING),
            "order": 0,
        },
    )
    assert created["rule"]["id"] == "acceptance-good-night"

    await _fresh_reload(hass, entry)

    reloaded = await _management_call(
        client, entry=entry, section="request_rules", action="list"
    )
    rule = next(
        item for item in reloaded["rules"] if item["id"] == "acceptance-good-night"
    )
    assert rule["name"] == "Acceptance good night"
    assert rule["phrases"] == ["acceptance good night"]
    assert rule["action"]["success_response"] == "Acceptance complete"


@pytest.mark.asyncio
async def test_memories_round_trip_through_management_websocket(
    hass: HomeAssistant,
    hass_ws_client: Any,
) -> None:
    """A Memory created over WS is rehydrated from storage after reload."""
    entry = _entry("Memory Acceptance")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)

    created = await _management_call(
        client,
        entry=entry,
        section="memories",
        action="add",
        content="Management WebSocket persistence acceptance marker.",
        category="acceptance",
    )
    assert created["memory"]["content"] == (
        "Management WebSocket persistence acceptance marker."
    )

    await _fresh_reload(hass, entry)

    reloaded = await _management_call(
        client, entry=entry, section="memories", action="list"
    )
    assert reloaded["scope_id"] == f"user:{ADMIN_ID}"
    assert [(item["content"], item["category"]) for item in reloaded["memories"]] == [
        ("Management WebSocket persistence acceptance marker.", "acceptance")
    ]

@pytest.mark.parametrize(("section", "action"), [
    ("conversations", "clear"), ("conversations", "delete"), ("conversations", "delete_range"),
    ("memories", "clear"), ("memories", "reassign_legacy"),
    ("memories", "temporary_update"), ("memories", "temporary_delete"), ("memories", "temporary_clear"),
    ("guest_mode", "update"), ("guest_mode", "disable"),
])
async def test_undercovered_management_mutations_survive_reload(hass, hass_ws_client, section, action):
    """Committed effects survive fresh managers; rejected cross-user writes aren't durability evidence."""
    from custom_components.extended_openai_conversation_responses.memory import (
        ANONYMOUS_USER_ID,
        async_get_memory,
    )
    from tests_real_ha.test_user_ownership_privacy import (
        _seed_personal_data,
        _seed_temporary_memory,
    )

    entry = _entry(f"Durability {section}/{action}")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    admin = await hass.auth.async_get_user(ADMIN_ID)
    assert admin is not None
    _memory_id, session_id = await _seed_personal_data(hass, entry, user=admin, memory_text="Committed memory", conversation_text="Committed archive")
    temporary_id = await _seed_temporary_memory(hass, entry, user=admin, content="Committed temporary memory")
    other = MockUser(id="durability-other", name="Unaffected owner")
    other.add_to_hass(hass)
    await _seed_personal_data(hass, entry, user=other, memory_text="Unaffected personal memory", conversation_text="Unaffected archive")
    await _seed_temporary_memory(hass, entry, user=other, content="Unaffected temporary memory")
    payload = {"confirm":True}
    if section == "conversations":
        payload.update(session_id=session_id, start_date="2000-01-01", end_date="2100-01-01")
    elif action == "reassign_legacy":
        subentry = _conversation_subentry(entry)
        memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
        legacy = await memory.async_add(ANONYMOUS_USER_ID, "Moved legacy memory", "general", "explicit")
        payload.update(memory_ids=[legacy["memory"]["memory_id"]], target_scope_id=f"user:{ADMIN_ID}")
    elif action.startswith("temporary_"):
        payload.update(memory_id=temporary_id, content="Edited temporary memory")
    elif section == "guest_mode":
        if action == "disable":
            await _management_call(client, entry=entry, section=section, action="update", indefinite=True)
        payload.update(indefinite=True)
    await _management_call(client, entry=entry, section=section, action=action, **payload)
    manager_keys = tuple(f"{DOMAIN}.{kind}_managers" for kind in ("archive", "temporary_memory", "guest_mode"))
    before_managers = {key: dict(hass.data.get(key, {})) for key in manager_keys}
    await _fresh_reload(hass, entry, extra_manager_keys=manager_keys)
    read_action = "temporary_list" if action.startswith("temporary_") else "get" if section == "guest_mode" else "list"
    observed = await _management_call(client, entry=entry, section=section, action=read_action)
    for key, managers in before_managers.items():
        for identity, manager in hass.data.get(key, {}).items():
            assert manager is not managers.get(identity)
    if section == "conversations":
        assert observed["sessions"] == []
    elif section == "guest_mode":
        assert observed["status"]["state"] == ("active_indefinitely" if action == "update" else "inactive")
    elif action == "temporary_update":
        assert [(item["memory_id"], item["content"]) for item in observed["memories"]] == [(temporary_id, "Edited temporary memory")]
    elif action == "reassign_legacy":
        assert {item["content"] for item in observed["memories"]} == {"Committed memory", "Moved legacy memory"}
    else:
        assert observed["memories"] == []
    if section != "guest_mode":
        unaffected = await _management_call(client, entry=entry, section=section, action=read_action, scope_id=f"user:{other.id}")
        if section == "conversations":
            assert len(unaffected["sessions"]) == 1
        else:
            expected = "Unaffected temporary memory" if action.startswith("temporary_") else "Unaffected personal memory"
            assert [item["content"] for item in unaffected["memories"]] == [expected]

@pytest.mark.parametrize("action", ["duplicate", "import"])
async def test_configuration_transfer_survives_reload(hass, hass_ws_client, action):
    import yaml
    from custom_components.extended_openai_conversation_responses.agent_config import configured_function_tools_from_data

    entry = _entry("Durable configuration transfer")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    before = await _management_call(client, entry=entry, section="configuration", action="get")
    tool = {
        "spec": {"name": "transfer_numbers", "description": "Typed transfer", "parameters": {"type": "object", "properties": {}}},
        "function": {"type": "script", "variables": {"factor": 0.000001, "literal": "1e-06", "flag": True, "empty": None}, "sequence": [{"stop": "Done"}]},
    }
    saved = await _management_call(client, entry=entry, section="configuration", action="save", revision=before["revision"], config={"max_tokens":777, "functions":yaml.safe_dump([tool])})
    source_id = _conversation_subentry(entry).subentry_id
    if action == "duplicate":
        result = await _management_call(client, entry=entry, section="configuration", action=action, title="Durable transferred assistant")
        target_id = result["subentry_id"]
        expected_tokens = 777
    else:
        from tests.test_agent_config_transfer import historical_reviewed_configuration

        document = historical_reviewed_configuration(
            {"max_tokens": 888, "functions": [tool]}, title="Durable transferred assistant"
        )
        await _management_call(client, entry=entry, section="configuration", action=action, document=json.dumps(document), mode="current", confirm=True, revision=saved["revision"])
        target_id = source_id
        expected_tokens = 888
    await _fresh_reload(hass, entry)
    readback = await _management_call(client, entry=entry, section="configuration", action="get", subentry_id=target_id)
    assert readback["title"] == "Durable transferred assistant"
    assert readback["config"]["max_tokens"] == expected_tokens
    fresh = hass.config_entries.async_get_entry(entry.entry_id).subentries[target_id]
    variables = configured_function_tools_from_data(fresh.data)[0]["function"]["variables"].async_render(hass, {})
    assert variables == tool["function"]["variables"]
    assert type(variables["factor"]) is float
    assert type(variables["literal"]) is str
    assert type(variables["flag"]) is bool
    assert variables["empty"] is None
    if action == "duplicate":
        original = await _management_call(client, entry=entry, section="configuration", action="get", subentry_id=source_id)
        assert original["title"] != readback["title"]
        assert original["config"]["max_tokens"] == 777


async def test_sparse_memory_projection_survives_function_and_knowledge_saves_and_reload(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Warm save projections agree with cold reads without materializing flags."""
    entry = _entry("Sparse memory projection")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    subentry = _conversation_subentry(entry)
    raw = dict(subentry.data)
    assert raw["memory_mode"] == "manual"
    tool = {
        "spec": {
            "name": "sparse_memory_probe",
            "description": "Probe",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "get_user_from_user_id"},
    }
    operations = [
        {"section": "tools", "action": "save", "tool": tool},
        {
            "section": "tools",
            "action": "save_group",
            "group": {
                "id": "sparse_memory_group",
                "name": "Sparse memory group",
                "description": "Probe",
                "loading_mode": FUNCTION_GROUP_LOADING_ON_DEMAND,
                "functions": ["sparse_memory_probe"],
                "enabled": True,
            },
        },
        {"section": "knowledge", "action": "set_enabled", "enabled": True},
    ]
    for operation in operations:
        before = await _management_call(
            client, entry=entry, section="configuration", action="get"
        )
        await _management_call(
            client, entry=entry, revision=before["revision"], **operation
        )
        warm = await _management_call(
            client, entry=entry, section="configuration", action="get"
        )
        assert warm["config"]["memory_mode"] == "manual"
        assert warm["config"]["memory_enabled"] is True
        assert warm["config"]["memory_auto_create"] is False
        for key in ("memory_mode", "memory_enabled", "memory_auto_create"):
            assert (key in subentry.data) == (key in raw)
            if key in raw:
                assert subentry.data[key] == raw[key]
        saved = dict(subentry.data)
        await _fresh_reload(hass, entry)
        cold = await _management_call(
            client, entry=entry, section="configuration", action="get"
        )
        assert cold["config"] == warm["config"]
        assert cold["revision"] == warm["revision"]
        assert dict(_conversation_subentry(entry).data) == saved


async def test_manual_duplicate_metadata_outcomes_and_noop_write_through_real_ha(
    hass, hass_ws_client, monkeypatch
):
    entry = _entry("Memory focused fixes")
    await _setup_entry(hass, entry)
    client = await _admin_client(hass, hass_ws_client)
    base = dict(
        entry=entry,
        section="memories",
        content="Tea is kept in the pantry.",
        category="home",
    )
    created = await _management_call(client, action="add", **base)
    assert created["status"] == "created"
    updated = await _management_call(
        client, action="add", valid_from="2026-10-01T00:00:00Z", **base
    )
    assert updated["status"] == "updated"
    assert updated["memory"]["memory_id"] == created["memory"]["memory_id"]
    assert updated["memory"]["revision"] != created["memory"]["revision"]
    memory = await memory_module.async_get_memory(
        hass, entry.entry_id, _conversation_subentry(entry).subentry_id
    )
    save = AsyncMock(wraps=memory._storage.async_save)
    monkeypatch.setattr(memory._storage, "async_save", save)
    duplicate = await _management_call(
        client, action="add", valid_from="2026-10-01T00:00:00Z", **base
    )
    assert (
        duplicate["status"] == "duplicate" and duplicate["memory"] == updated["memory"]
    )
    noop = await _management_call(
        client,
        action="update",
        memory_id=updated["memory"]["memory_id"],
        expected_revision=updated["memory"]["revision"],
        **base,
    )
    assert noop["status"] == "updated" and noop["memory"] == updated["memory"]
    conflict = await _management_response(
        client, action="add", valid_from="2026-10-02T00:00:00Z", **base
    )
    assert not conflict["success"]
    assert "valid_from; no changes made" in conflict["error"]["message"]
    assert "Update" in conflict["error"]["message"]
    save.assert_not_called()
    await _fresh_reload(hass, entry)
    listed = await _management_call(
        client, entry=entry, section="memories", action="list"
    )
    assert listed["memories"] == [updated["memory"]]
