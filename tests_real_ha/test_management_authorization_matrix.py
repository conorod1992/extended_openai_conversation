"""Compact real-HA authorization check for reviewed Management action classes."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import (
    backup,
    management_loading_performance as overview,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_management_backend_acceptance import (
    CLIENT_ID,
    _admin_client,
    _conversation_subentry,
    _entry,
    _management_response,
    _setup_entry,
)

INVENTORY = (
    Path(__file__).resolve().parents[1]
    / "tests_stress/management_action_inventory.json"
)

# One representative per admin-controlled section. Handler-specific privacy and
# cross-user ID tests remain in test_user_ownership_privacy.py.
ADMIN_REPRESENTATIVES = {
    "backup": "create",
    "configuration": "get",
    "conversations": "active",
    "diagnostics": "test_agent",
    "function_repair": "get",
    "guest_mode": "save_policy",
    "knowledge": "list",
    "memories": "reassign_legacy",
    "quiet_hours": "get",
    "request_rules": "list",
    "service_catalog": "get",
    "scheduled_actions": "cleanup",
    "settings": "update",
    "tools": "starter",
    "usage": "runs",
}


@pytest.mark.asyncio
async def test_reviewed_admin_sections_reject_non_admin_at_real_websocket(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    inventory = json.loads(INVENTORY.read_text(encoding="utf-8"))
    classified = {
        section
        for section, spec in inventory["sections"].items()
        if "admin_only" in spec["authorization_classes"].values()
    }
    assert set(ADMIN_REPRESENTATIVES) == classified

    entry = _entry("Management authorization matrix")
    await _setup_entry(hass, entry)
    admin = await _admin_client(hass, hass_ws_client)
    restricted = MockUser(id="management-matrix-restricted", is_owner=False)
    restricted.add_to_hass(hass)
    token = await hass.auth.async_create_refresh_token(restricted, CLIENT_ID)
    client = await hass_ws_client(hass, hass.auth.async_create_access_token(token))

    for section, action in ADMIN_REPRESENTATIVES.items():
        assert (
            inventory["sections"][section]["authorization_classes"][action]
            == "admin_only"
        )
        denied = await _management_response(
            client, entry=entry, section=section, action=action
        )
        assert denied["success"] is False, (section, action, denied)
        assert "Administrator permission is required" in denied["error"]["message"]

    # Safe reads prove that the same registered command remains usable for an
    # owner. Mutating admin actions have their own feature acceptance evidence.
    for section, action in (
        ("backup", "create"),
        ("configuration", "get"),
        ("knowledge", "list"),
        ("quiet_hours", "get"),
        ("request_rules", "list"),
        ("scheduled_actions", "list"),
        ("service_catalog", "get"),
        ("tools", "starter"),
        ("usage", "runs"),
    ):
        allowed = await _management_response(
            admin, entry=entry, section=section, action=action
        )
        assert allowed["success"] is True, (section, action, allowed)
        if (section, action) == ("backup", "create"):
            assert "format" in allowed["result"]["document"]
            assert "memories" in allowed["result"]["document"]

    for section, action in (
        ("overview", "summary"),
        ("guest_mode", "get"),
        ("usage", "summary"),
    ):
        assert (
            inventory["sections"][section]["authorization_classes"][action]
            == "authenticated_read"
        )
        allowed = await _management_response(
            client, entry=entry, section=section, action=action
        )
        assert allowed["success"] is True, (section, action, allowed)


async def test_overview_and_catalog_public_projections_at_real_websocket(
    hass: HomeAssistant, hass_ws_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _entry("Public assistant status")
    entry.add_to_hass(hass)
    subentry = _conversation_subentry(entry)
    voice_owner = "synthetic-voice-owner"
    voice_mappings = {"synthetic-voice-device": f"user:{voice_owner}"}
    hass.config_entries.async_update_subentry(
        entry,
        subentry,
        data={
            **subentry.data,
            "archive_retention_days": 30,
            "voice_default_user_id": voice_owner,
            "voice_device_mappings": voice_mappings,
        },
    )
    await _setup_entry(hass, entry)
    admin = await _admin_client(hass, hass_ws_client)
    restricted = MockUser(id="management-public-projection-user", is_owner=False)
    restricted.add_to_hass(hass)
    token = await hass.auth.async_create_refresh_token(restricted, CLIENT_ID)
    user = await hass_ws_client(hass, hass.auth.async_create_access_token(token))

    # The caller's HA identity owns the count even if they request another scope.
    memory = await overview.async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    await memory.async_add(restricted.id, "Personal note", "general", "explicit")
    await memory.async_add(voice_owner, "Private note", "general", "explicit")
    for scope in (restricted.id, voice_owner):
        for action, extra in (("summary", {}), ("detail", {"kind": "memory"})):
            reply = await _management_response(
                user, entry=entry, section="overview", action=action,
                scope_id=f"user:{scope}", **extra,
            )
            assert reply["success"], reply
            projected = reply["result"]["agent"]
            assert projected["personal_memory_count"] == 1
            assert "memory_count" not in projected and "tokens_today" not in projected
            if action == "summary":
                assert reply["result"]["usage"] == {"restricted": True, "latest": None}
    for section, action, extra in (
        ("overview", "detail", {"kind": "usage"}), ("usage", "summary", {})
    ):
        reply = await _management_response(
            user, entry=entry, section=section, action=action, **extra
        )
        assert reply["success"], reply
        result = reply["result"]
        assert result.get("usage", result) == {"restricted": True, "latest": None}
    totals = await _management_response(
        admin, entry=entry, section="overview", action="summary"
    )
    assert totals["result"]["agent"]["memory_count"] == 2
    assert "lifetime" in totals["result"]["usage"]

    marker = "SYNTHETIC_ADMIN_ONLY_FIELD"
    health = {
        "enabled_count": 1,
        "usable_count": 1,
        "invalid_count": 1,
        "total_count": 2,
        "isolatable": True,
        "validation_error": f"Invalid authored configuration: {marker}",
        "invalid_names": [marker],
        "future_diagnostics": {"credential": marker},
    }
    monkeypatch.setattr(overview, "peek_function_tool_health", lambda _options: health)
    monkeypatch.setattr(
        overview, "management_function_tool_health", lambda _options: health
    )
    snapshot = overview._agent_snapshot

    def snapshot_with_future_fields(*args, **kwargs):
        result = snapshot(*args, **kwargs)
        result["future_diagnostics"] = marker
        result["feature_status"]["memory"]["future_diagnostics"] = {"secret": marker}
        result["guest_mode"]["future_diagnostics"] = marker
        return result

    monkeypatch.setattr(overview, "_agent_snapshot", snapshot_with_future_fields)

    settings_by_role = {}
    for client, is_admin in ((admin, True), (user, False)):
        reply = await _management_response(
            client, entry=entry, section="conversations", action="settings"
        )
        assert reply["success"], reply
        settings = settings_by_role[is_admin] = reply["result"]
        assert settings["archive_retention_days"] == 30
        if is_admin:
            assert settings["voice_default_user_id"] == voice_owner
            assert settings["voice_device_mappings"] == voice_mappings
        else:
            assert "voice_default_user_id" not in settings
            assert "voice_device_mappings" not in settings
            assert voice_owner not in json.dumps(settings)

    for action, payload in (
        ("agents", {}),
        ("primary", {}),
        ("summary", {}),
        ("detail", {"kind": "setup_health"}),
    ):
        for client, is_admin in ((admin, True), (user, False)):
            reply = await _management_response(
                client, entry=entry, section="overview", action=action, **payload
            )
            assert reply["success"], reply
            result = reply["result"]
            assert (marker in json.dumps(result)) is is_admin
            agent = result["agents"][0] if action == "agents" else result["agent"]
            assert agent["function_count"] == 1
            assert agent["configuration_issue"]["repairable"] is True
            if action != "detail":
                assert agent["title"] == "Public assistant status Conversation"
                assert agent["temporary_memory"] == "off"
                assert agent["feature_status"]["memory"]["enabled"] is True
                assert "state" in agent["guest_mode"]
            if action != "agents":
                facts = result["setup_health"]
                assert facts["can_manage"] is is_admin
                assert facts["function_tools"]["invalid_count"] == 1
                assert ("invalid_names" in facts["function_tools"]) is is_admin
            if action in {"primary", "summary"}:
                assert result["conversations"] == settings_by_role[is_admin]

    monkeypatch.setattr(
        overview, "async_get_memory", AsyncMock(side_effect=HomeAssistantError(marker))
    )
    reply = await _management_response(
        user, entry=entry, section="overview", action="detail", kind="memory"
    )
    assert reply["success"] is False
    assert (
        reply["error"]["message"] == "Overview status is unavailable. Try again later."
    )
    reply = await _management_response(
        user, entry=entry, section="overview", action="summary"
    )
    assert reply["success"] is True
    assert marker not in json.dumps(reply["result"])
    assert any(issue["key"] == "memories" for issue in reply["result"]["load_errors"])


@pytest.mark.asyncio
async def test_each_admin_action_denies_non_admin_before_any_mutation(
    hass: HomeAssistant, hass_ws_client: Any
) -> None:
    """Catch an action added to a section without its per-action admin gate."""
    inventory = json.loads(INVENTORY.read_text(encoding="utf-8"))
    actions = [
        (section, action)
        for section, spec in inventory["sections"].items()
        for action in spec["actions"]
        if spec["authorization_classes"][action] == "admin_only"
    ]
    entry = _entry("Per-action authorization")
    await _setup_entry(hass, entry)
    subentry = next(
        s for s in entry.subentries.values() if s.subentry_type == "conversation"
    )
    initial_config = dict(subentry.data)
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    snapshot.pop("created_at", None)
    restricted = MockUser(id="management-action-restricted", is_owner=False)
    restricted.add_to_hass(hass)
    token = await hass.auth.async_create_refresh_token(restricted, CLIENT_ID)
    client = await hass_ws_client(hass, hass.auth.async_create_access_token(token))

    for section, action in actions:
        denied = await _management_response(
            client, entry=entry, section=section, action=action
        )
        assert denied["success"] is False, (section, action, denied)
        assert "Administrator permission is required" in denied["error"]["message"], (
            section,
            action,
            denied,
        )
        assert subentry.data == initial_config, (section, action)

    after = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    after.pop("created_at", None)
    assert after == snapshot


@pytest.mark.parametrize("number", [errno.EACCES, errno.EIO])
@pytest.mark.parametrize("kind", ["knowledge", "memory", "guest_mode"])
async def test_overview_read_fault_is_handled_and_retryable(
    hass, hass_ws_client, monkeypatch, caplog, number, kind
):
    """Expected storage failures cannot escape to Core or disclose a path."""
    entry = _entry("Overview storage")
    await _setup_entry(hass, entry)
    admin = await _admin_client(hass, hass_ws_client)
    restricted = MockUser(id="overview-reader", is_owner=False)
    restricted.add_to_hass(hass)
    token = await hass.auth.async_create_refresh_token(restricted, CLIENT_ID)
    user = await hass_ws_client(hass, hass.auth.async_create_access_token(token))

    async def detail(client, key):
        return await _management_response(
            client, entry=entry, section="overview", action="detail", kind=key
        )

    marker = "PRIVATE_STORAGE_PATH"
    with monkeypatch.context() as patch:
        patch.setattr(
            overview,
            f"async_get_{kind}",
            AsyncMock(side_effect=OSError(number, marker, "/fake/" + marker)),
        )
        for client in (admin, user):
            caplog.clear()
            result = await detail(client, kind)
            assert not result["success"]
            assert result["error"]["code"] != "unknown_error"
            message = result["error"]["message"]
            if client is admin:
                assert "refresh Overview" in message
            else:
                assert message == "Overview status is unavailable. Try again later."
            assert marker not in message + caplog.text
            assert not any(
                r.exc_info for r in caplog.records if "websocket_api" in r.name
            )
            warnings = [
                r
                for r in caplog.records
                if r.name
                == "custom_components.extended_openai_conversation_responses.management_ui"
                and r.levelno >= 30
            ]
            assert len(warnings) == 1
            assert (
                "permissions" if number == errno.EACCES else "storage device"
            ) in warnings[0].getMessage()
            assert (await detail(client, "usage"))["success"]
    assert (await detail(admin, kind))["success"]
