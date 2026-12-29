"""Tests for authenticated agent configuration management operations."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from custom_components.extended_openai_conversation_responses.agent_config import (
    GUEST_V2_FIELDS,
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_EXCLUDED_DOMAINS,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_POLICY_VERSION,
    CONVERSATION_CONTINUITY_USER,
    DOMAIN,
    GUEST_POLICY_VERSION,
)
from custom_components.extended_openai_conversation_responses.continuity import (
    async_get_continuity,
)
from custom_components.extended_openai_conversation_responses.function_groups import (
    reset_function_group_runtime,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    _agent_config_revision,
    async_management_command,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from homeassistant.exceptions import HomeAssistantError


def test_management_frontend_production_entry_is_built() -> None:
    """The shipped Management frontend is the checked-in Vite production entry."""
    frontend_dir = (
        Path(__file__).parents[1]
        / "custom_components"
        / "extended_openai_conversation_responses"
        / "frontend"
        / "dist"
    )
    manifest = json.loads((frontend_dir / "manifest.json").read_text(encoding="utf-8"))
    management = next(
        entry
        for entry in manifest.values()
        if entry.get("isEntry") is True and entry.get("name") == "management"
    )
    assert management["file"].startswith("assets/management-")
    assert (frontend_dir / management["file"]).is_file()


def _setup_entry(hass):
    subentry = SimpleNamespace(
        subentry_id="agent-1",
        subentry_type="conversation",
        title="Jarvis",
        data=agent_config_defaults(),
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        domain=DOMAIN,
        title="Provider",
        data={},
        subentries={subentry.subentry_id: subentry},
    )
    hass.config_entries.async_get_entry.return_value = entry
    return entry, subentry


async def test_backup_management_requires_admin(hass) -> None:
    _setup_entry(hass)
    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await async_management_command(
            hass,
            "user-1",
            False,
            {
                "section": "backup",
                "action": "create",
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
            },
        )


async def test_configuration_read_and_update_require_admin(hass) -> None:
    _entry, _subentry = _setup_entry(hass)
    message = {
        "section": "configuration",
        "action": "get",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
    }
    with pytest.raises(HomeAssistantError, match="Administrator"):
        await async_management_command(hass, "user", False, message)

    result = await async_management_command(hass, "admin", True, message)
    assert result["title"] == "Jarvis"
    assert result["defaults"]["max_tokens"] == 500
    assert result["options"]["api_mode"][0] == {"value": "auto", "label": "Auto"}

    updated = await async_management_command(
        hass,
        "admin",
        True,
        {
            **message,
            "action": "update",
            "revision": result["revision"],
            "title": "Jarvis Home",
            "config": {"max_tokens": 750},
        },
    )
    assert updated["config"]["max_tokens"] == 750
    hass.config_entries.async_update_subentry.assert_called_once()


async def test_configuration_get_defers_live_metadata_and_reuses_snapshot_revision(
    hass, monkeypatch
) -> None:
    _setup_entry(hass)
    from custom_components.extended_openai_conversation_responses import management_ui

    local_handling = Mock(
        return_value={"supported": True, "intents": [], "pipeline_conflicts": []}
    )
    exposed_catalog = Mock(
        return_value={
            "entities": [],
            "saved_unexposed": [],
            "identity_policy": "entity_registry",
        }
    )
    monkeypatch.setattr(management_ui, "local_handling_snapshot", local_handling)
    monkeypatch.setattr(management_ui, "exposed_attribute_catalog", exposed_catalog)
    monkeypatch.setattr(
        management_ui,
        "_agent_config_revision",
        Mock(side_effect=AssertionError("cold get must reuse its normalized snapshot")),
    )

    base = {
        "section": "configuration",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
    }
    result = await async_management_command(
        hass, "admin", True, {**base, "action": "get"}
    )

    assert "local_handling" not in result
    assert "exposed_attribute_catalog" not in result
    assert result["_performance"]["request_total_ms"] >= 0
    assert result["_performance"]["decoration_ms"] >= 0
    local_handling.assert_not_called()
    exposed_catalog.assert_not_called()

    live = await async_management_command(
        hass,
        "admin",
        True,
        {
            **base,
            "action": "live_metadata",
            "metadata_keys": ["local_handling", "exposed_attribute_catalog"],
        },
    )
    assert live["local_handling"]["supported"] is True
    assert live["exposed_attribute_catalog"]["identity_policy"] == "entity_registry"
    local_handling.assert_called_once()
    exposed_catalog.assert_called_once()


async def test_guest_policy_requires_explicit_central_save(hass, monkeypatch) -> None:
    _entry, subentry = _setup_entry(hass)
    legacy = dict(subentry.data)
    for key in GUEST_V2_FIELDS:
        legacy.pop(key, None)
    subentry.data = legacy
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_ui.async_get_guest_mode",
        AsyncMock(return_value=SimpleNamespace()),
    )

    await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "configuration",
            "action": "update",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "revision": _agent_config_revision(subentry.data, subentry.title),
            "config": {"max_tokens": 700},
        },
    )
    generic_data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    assert CONF_GUEST_POLICY_VERSION not in generic_data

    hass.config_entries.async_update_subentry.reset_mock()
    await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "guest_mode",
            "action": "save_policy",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "config": {
                **{key: value for key, value in agent_config_defaults().items() if key in GUEST_V2_FIELDS},
                CONF_GUEST_EXCLUDED_DOMAINS: ["lock"],
                CONF_GUEST_FUNCTION_POLICY: "off",
            },
        },
    )
    saved = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    assert saved[CONF_GUEST_POLICY_VERSION] == GUEST_POLICY_VERSION
    assert saved[CONF_GUEST_EXCLUDED_DOMAINS] == ["lock"]


async def test_guest_management_marks_unscopable_functions_unsafe(
    hass, monkeypatch
) -> None:
    _entry, subentry = _setup_entry(hass)
    subentry.data[CONF_GUEST_POLICY_VERSION] = GUEST_POLICY_VERSION
    subentry.data[CONF_GUEST_FUNCTION_POLICY] = "on"
    subentry.data[CONF_FUNCTION_TOOLS] = yaml.safe_dump(
        [
            {
                "spec": {
                    "name": "scoped_control",
                    "description": "Scoped control",
                    "parameters": {"type": "object", "properties": {}},
                },
                "function": {"type": "native", "name": "execute_service"},
            },
            {
                "spec": {
                    "name": "automation_builder",
                    "description": "Build automation",
                    "parameters": {"type": "object", "properties": {}},
                },
                "function": {"type": "native", "name": "add_automation"},
            },
            {
                "spec": {
                    "name": "dynamic_script",
                    "description": "Dynamic script",
                    "parameters": {"type": "object", "properties": {}},
                },
                "function": {
                    "type": "script",
                    "sequence": [
                        {
                            "service": "{{ service_name }}",
                            "target": {"entity_id": "light.guest"},
                        }
                    ],
                },
            },
        ]
    )
    manager = SimpleNamespace(
        is_active=lambda: True,
        status=lambda: {
            "state": "active",
            "currently_active": True,
            "active_from": None,
            "active_until": None,
        },
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_ui.async_get_guest_mode",
        AsyncMock(return_value=manager),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_ui.async_get_knowledge",
        AsyncMock(return_value=SimpleNamespace(async_list=AsyncMock(return_value=[]))),
    )
    monkeypatch.setattr(
        "custom_components.extended_openai_conversation_responses.management_ui.get_exposed_entities",
        lambda _hass: [],
    )

    result = await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "guest_mode",
            "action": "details",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
        },
    )
    safety = {
        item["name"]: item["unsafe_in_guest_mode"] for item in result["functions"]
    }
    assert safety == {
        "scoped_control": False,
        "automation_builder": True,
        "dynamic_script": True,
    }


async def test_configuration_validation_returns_field_errors(hass) -> None:
    _setup_entry(hass)
    result = await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "configuration",
            "action": "validate",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "config": {
                "speech_regex_replacements": [{"pattern": "[", "replacement": ""}]
            },
        },
    )
    assert result["valid"] is False
    assert "speech_regex_replacements[0].pattern" in result["errors"]


async def test_duplicate_copies_configuration_not_runtime_history(hass) -> None:
    _entry, subentry = _setup_entry(hass)
    subentry.data["prompt"] = "Custom prompt"
    subentry.data["function_groups"] = [
        {
            "id": "general",
            "name": "General",
            "description": "General tools",
            "loading_mode": "always",
            "functions": [],
        }
    ]
    result = await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "configuration",
            "action": "duplicate",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
        },
    )
    assert result["title"] == "Jarvis - Copy"
    duplicate = hass.config_entries.async_add_subentry.call_args.args[1]
    assert duplicate.data["prompt"] == "Custom prompt"
    assert duplicate.data["function_groups"][0]["id"] == "general"
    assert "archive_history" not in duplicate.data
    assert "memory_contents" not in duplicate.data


async def test_ending_continuity_discards_loaded_function_groups(hass) -> None:
    """Ending model context also ends its on-demand function-group session."""
    _setup_entry(hass)
    continuity = async_get_continuity(hass, "entry-1", "agent-1")
    resolution = await continuity.async_resolve(
        CONVERSATION_CONTINUITY_USER,
        user_scope("admin", source="test"),
        None,
        None,
        30,
    )
    assert resolution.key is not None
    runtime = reset_function_group_runtime(hass, "entry-1", "agent-1")
    previous = runtime.begin(f"continuity:{resolution.key}", 30)
    previous.loaded_group_ids.add("reminders")

    result = await async_management_command(
        hass,
        "admin",
        True,
        {
            "section": "conversations",
            "action": "end_active",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
            "continuity_key": resolution.key,
        },
    )

    assert result == {"ended": 1}
    recreated = runtime.begin(f"continuity:{resolution.key}", 30)
    assert recreated is not previous
    assert recreated.loaded_group_ids == set()


async def test_function_tool_yaml_management_operations(hass) -> None:
    _setup_entry(hass)
    tool = {
        "spec": {
            "name": "test_tool",
            "description": "Test tool",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "execute_service"},
        "x-extension": {"enabled": True},
    }
    base = {
        "section": "tools",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
    }
    serialized = await async_management_command(
        hass, "admin", True, {**base, "action": "serialize", "tool": tool}
    )
    assert serialized["yaml"].startswith("spec:\n")
    assert "x-extension:" in serialized["yaml"]

    validated = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "validate_yaml", "yaml": serialized["yaml"]},
    )
    assert validated["valid"] is True
    assert validated["name"] == "test_tool"
    assert validated["type"] == "native"
    assert validated["config"]["x-extension"] == {"enabled": True}

    invalid = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "validate_yaml", "yaml": "spec: ["},
    )
    assert invalid["valid"] is False
    assert "functions" in invalid["errors"]

    starter = await async_management_command(
        hass, "admin", True, {**base, "action": "starter"}
    )
    assert starter["yaml"].startswith("spec:\n")

    catalog = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "built_in_catalog", "tools": [tool]},
    )
    execute_service = next(
        item
        for item in catalog["functions"]
        if item["implementation"] == "execute_service"
    )
    for mode in ("propose", "managed"):
        item = next(row for row in catalog["functions"] if row["implementation"] == f"add_automation_{mode}")
        assert f"automation_mode: {mode}" in item["yaml"]
        assert item["name"] == "add_automation"
        review = await async_management_command(
            hass, "admin", True, {**base, "action":"validate_yaml","yaml":item["yaml"]}
        )
        assert review["valid"], review
        assert review["config"]["function"]["automation_mode"] == mode
    assert execute_service["already_configured"] is True
    assert execute_service["yaml"].startswith("spec:\n")


@pytest.mark.parametrize("from_yaml", [False, True])
async def test_function_mutations_patch_latest_persisted_fields_only(
    hass, from_yaml
) -> None:
    entry, subentry = _setup_entry(hass)
    original = {
        "spec": {
            "name": "original",
            "description": "Original tool",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "native", "name": "execute_service"},
    }
    subentry.data.update(
        {
            "prompt": "latest persisted prompt",
            "max_tokens": 901,
            "runtime_only": {"preserved": True},
            CONF_FUNCTION_TOOLS: yaml.safe_dump([original], sort_keys=False),
            CONF_FUNCTION_GROUPS: [
                {
                    "id": "originals",
                    "name": "Originals",
                    "description": "Original tools",
                    "loading_mode": "always",
                    "functions": ["original"],
                }
            ],
        }
    )
    base = {
        "section": "tools",
        "entry_id": entry.entry_id,
        "subentry_id": subentry.subentry_id,
    }

    renamed = {
        **original,
        "spec": {**original["spec"], "name": "renamed"},
    }
    result = await async_management_command(
        hass,
        "admin",
        True,
        {
            **base,
            "action": "save",
            "original_name": "original",
            **({"yaml": yaml.safe_dump(renamed)} if from_yaml else {"tool": renamed}),
        },
    )
    saved = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    assert saved["prompt"] == "latest persisted prompt"
    assert saved["max_tokens"] == 901
    assert saved["runtime_only"] == {"preserved": True}
    assert result["functions"][0]["spec"]["name"] == "renamed"
    assert result["function_groups"][0]["functions"] == ["renamed"]

    subentry.data = saved
    created_tool = {
        **original,
        "spec": {**original["spec"], "name": "created"},
    }
    created = await async_management_command(
        hass,
        "admin",
        True,
        {
            **base,
            "action": "save",
            **(
                {"yaml": yaml.safe_dump(created_tool)}
                if from_yaml
                else {"tool": created_tool}
            ),
        },
    )
    assert [tool["spec"]["name"] for tool in created["functions"]] == [
        "renamed",
        "created",
    ]

    subentry.data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    hass.config_entries.async_update_subentry.reset_mock()
    toggled = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "set_enabled", "name": "renamed", "enabled": False},
    )
    assert toggled["functions"][0]["enabled"] is False

    subentry.data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    hass.config_entries.async_update_subentry.reset_mock()
    grouped = await async_management_command(
        hass,
        "admin",
        True,
        {
            **base,
            "action": "save_group",
            "group": {
                "id": "updated",
                "name": "Updated",
                "description": "Updated group",
                "loading_mode": "on_demand",
                "functions": ["renamed"],
            },
            "original_id": "originals",
        },
    )
    assert grouped["function_groups"][0]["id"] == "updated"

    subentry.data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    created_group = await async_management_command(
        hass,
        "admin",
        True,
        {
            **base,
            "action": "save_group",
            "group": {
                "id": "created",
                "name": "Created",
                "description": "Created group",
                "loading_mode": "always",
                "functions": ["created"],
            },
        },
    )
    assert [group["id"] for group in created_group["function_groups"]] == [
        "updated",
        "created",
    ]

    subentry.data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    hass.config_entries.async_update_subentry.reset_mock()
    ungrouped = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "delete_group", "group_id": "updated", "confirm": True},
    )
    assert [group["id"] for group in ungrouped["function_groups"]] == ["created"]
    assert ungrouped["functions"][0]["spec"]["name"] == "renamed"

    subentry.data = hass.config_entries.async_update_subentry.call_args.kwargs["data"]
    deleted = await async_management_command(
        hass,
        "admin",
        True,
        {**base, "action": "delete", "name": "renamed", "confirm": True},
    )
    assert [tool["spec"]["name"] for tool in deleted["functions"]] == ["created"]
    assert [group["id"] for group in deleted["function_groups"]] == ["created"]


async def test_invalid_direct_function_mutation_persists_nothing(hass) -> None:
    entry, subentry = _setup_entry(hass)
    with pytest.raises(HomeAssistantError):
        await async_management_command(
            hass,
            "admin",
            True,
            {
                "section": "tools",
                "action": "save",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "tool": {"spec": {"name": "invalid"}},
            },
        )
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize(
    "invalid_yaml", ["spec: [", "spec: {}\nfunction: {}", "- spec: {}"]
)
async def test_save_yaml_returns_validation_errors_without_persisting(
    hass, invalid_yaml
) -> None:
    _setup_entry(hass)
    message = {
        "section": "tools",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "yaml": invalid_yaml,
    }
    validation = await async_management_command(
        hass, "admin", True, {**message, "action": "validate_yaml"}
    )
    saved = await async_management_command(
        hass, "admin", True, {**message, "action": "save"}
    )
    assert saved == validation
    assert saved["valid"] is False
    hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize("action", ["starter", "save"])
async def test_function_tool_yaml_operations_require_admin(hass, action) -> None:
    _setup_entry(hass)
    with pytest.raises(HomeAssistantError, match="Administrator"):
        await async_management_command(
            hass,
            "user",
            False,
            {
                "section": "tools",
                "action": action,
                "yaml": "spec: [",
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
            },
        )


@pytest.mark.parametrize("action", ["save", "update"])
async def test_configuration_mutation_requires_revision(hass, action) -> None:
    _setup_entry(hass)
    with pytest.raises(HomeAssistantError, match="revision is required"):
        await async_management_command(
            hass,
            "admin",
            True,
            {
                "section": "configuration",
                "action": action,
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
                "config": {"max_tokens": 700},
            },
        )
    hass.config_entries.async_update_subentry.assert_not_called()


async def test_stale_agent_configuration_revision_is_rejected(hass) -> None:
    _entry, subentry = _setup_entry(hass)
    get_message = {
        "section": "configuration",
        "action": "get",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
    }
    snapshot = await async_management_command(hass, "admin", True, get_message)
    assert snapshot["revision"] == _agent_config_revision(subentry.data, subentry.title)

    subentry.data = {**subentry.data, "max_tokens": 900}
    with pytest.raises(HomeAssistantError, match="changed in another tab"):
        await async_management_command(
            hass,
            "admin",
            True,
            {
                **get_message,
                "action": "update",
                "config": {"max_tokens": 700},
                "revision": snapshot["revision"],
            },
        )
    hass.config_entries.async_update_subentry.assert_not_called()
