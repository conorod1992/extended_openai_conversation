"""Focused edge-case coverage for persisted Function Tool recovery."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import gc
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import yaml

from custom_components.extended_openai_conversation_responses import (
    management_function_repair as repair,
    management_loading_performance,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
    parse_configured_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.function_configuration_repair import (
    function_tools_issue,
    isolated_function_tools,
)
from custom_components.extended_openai_conversation_responses.management_function_repair import (
    async_function_repair,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError


@pytest.fixture(autouse=True)
async def retained_rules(monkeypatch, hass):
    from custom_components.extended_openai_conversation_responses.request_rules import (
        RequestRules,
    )
    from tests.test_request_rules import MemoryStore

    manager = RequestRules(MemoryStore())
    await manager.async_initialize()

    async def load(*args):
        return manager

    monkeypatch.setattr(management_ui, "async_get_request_rules", load)
    return manager


class _FakeConfigEntries:
    def async_entries(self, _domain):
        return []

    def __init__(self) -> None:
        self.updates = 0

    def async_update_subentry(
        self, _entry: Any, subentry: Any, *, data: dict[str, Any], **_kwargs: Any
    ) -> None:
        subentry.data = data
        self.updates += 1


def _invalid_legacy_tool_data() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    defaults = agent_config_defaults()
    tools = yaml.safe_load(defaults[CONF_FUNCTION_TOOLS])
    assert isinstance(tools, list) and tools
    parameters = tools[0]["spec"].setdefault(
        "parameters", {"type": "object", "properties": {}}
    )
    parameters["description"] = 123
    return (
        {
            CONF_FUNCTION_TOOLS: yaml.safe_dump(
                tools, sort_keys=False, allow_unicode=True
            ),
            CONF_FUNCTION_GROUPS: deepcopy(defaults[CONF_FUNCTION_GROUPS]),
        },
        tools,
    )


def _mixed_legacy_tool_data() -> tuple[
    dict[str, Any], list[dict[str, Any]], dict[str, Any]
]:
    defaults = agent_config_defaults()
    tools = yaml.safe_load(defaults[CONF_FUNCTION_TOOLS])
    assert isinstance(tools, list) and tools
    valid_tool = deepcopy(tools[0])
    broken_tool = deepcopy(tools[0])
    broken_tool["spec"]["name"] = f"{broken_tool['spec']['name']}_broken"
    broken_tool["spec"].setdefault("parameters", {"type": "object", "properties": {}})[
        "description"
    ] = 123
    mixed = [valid_tool, broken_tool]
    return (
        {
            CONF_FUNCTION_TOOLS: yaml.safe_dump(
                mixed, sort_keys=False, allow_unicode=True
            ),
            CONF_FUNCTION_GROUPS: deepcopy(defaults[CONF_FUNCTION_GROUPS]),
        },
        mixed,
        valid_tool,
    )


def _entry_and_subentry(data: dict[str, Any]) -> tuple[Any, Any]:
    subentry = SimpleNamespace(
        subentry_id="agent-1",
        subentry_type="conversation",
        title="Broken agent",
        data=data,
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        title="Extended OpenAI",
        data={},
        subentries={subentry.subentry_id: subentry},
    )
    return entry, subentry


def test_function_tools_issue_isolates_malformed_yaml() -> None:
    """Malformed persisted YAML must not collapse the agent catalogue."""
    configured, issue = function_tools_issue({CONF_FUNCTION_TOOLS: "[unterminated"})

    assert configured == []
    assert issue is not None


def test_editable_function_tool_parser_preserves_broken_and_nontext_values() -> None:
    malformed = "[unterminated"
    assert repair.editable_function_tools({CONF_FUNCTION_TOOLS: malformed}) == malformed
    assert repair.editable_function_tools({CONF_FUNCTION_TOOLS: "---\n"}) == []

    raw = [{"spec": {"name": "tool"}}]
    editable = repair.editable_function_tools({CONF_FUNCTION_TOOLS: raw})
    editable[0]["spec"]["name"] = "edited"
    assert raw[0]["spec"]["name"] == "tool"
    assert repair.editable_function_tools({}) == []


def test_revision_lineage_handles_unweakrefable_and_prunes_dead_owners() -> None:
    lightweight = SimpleNamespace()
    repair._remember_revision_lineage(lightweight, {}, "agent", "revision")
    assert id(lightweight) not in repair._revision_lineages

    class WeakOwner:
        pass

    owner = WeakOwner()
    key = id(owner)
    repair._remember_revision_lineage(owner, {}, "agent", "revision")
    assert key in repair._revision_lineages
    del owner
    gc.collect()
    assert key not in repair._revision_lineages


async def test_projection_prewarm_discards_yaml_after_subentry_replacement(
    monkeypatch,
) -> None:
    original_data = {CONF_FUNCTION_TOOLS: "[]"}
    entry, subentry = _entry_and_subentry(original_data)
    entry.state = ConfigEntryState.LOADED
    projection = repair.persisted_config_projection(subentry)

    async def executor(function, configured):
        assert function is parse_configured_function_tools
        subentry.data = dict(configured)
        return function(configured)

    hass = SimpleNamespace(async_add_executor_job=executor)
    await repair.async_prewarm_persisted_config_projection(hass, entry, subentry)

    assert subentry.data is not original_data
    assert projection.snapshot is None


def test_function_tools_issue_rejects_collection_level_duplicate_names() -> None:
    defaults = agent_config_defaults()
    tools = yaml.safe_load(defaults[CONF_FUNCTION_TOOLS])
    assert isinstance(tools, list) and tools

    configured, issue = function_tools_issue(
        {CONF_FUNCTION_TOOLS: [tools[0], deepcopy(tools[0])]}
    )

    assert configured == []
    assert issue is not None and "duplicate tool name" in issue


def test_function_group_repair_helpers_preserve_unrelated_groups() -> None:
    groups = [
        {"name": "lights", "functions": ["turn_on", "turn_off"]},
        {"name": "empty", "functions": []},
        "legacy-malformed-group",
    ]

    renamed = repair._replace_group_function_name(groups, "turn_on", "lights_on")
    assert renamed[0]["functions"] == ["lights_on", "turn_off"]
    assert groups[0]["functions"] == ["turn_on", "turn_off"]
    assert repair._replace_group_function_name(groups, None, "new") == groups
    assert repair._replace_group_function_name(groups, "same", "same") == groups
    assert repair._replace_group_function_name(None, "old", "new") is None

    removed = repair._remove_group_function_name(groups, "turn_off")
    assert removed[0]["functions"] == ["turn_on"]
    assert groups[0]["functions"] == ["turn_on", "turn_off"]
    assert repair._remove_group_function_name(groups, None) == groups
    assert repair._remove_group_function_name(None, "turn_off") is None


def test_function_health_cache_evicts_oldest_revision(monkeypatch) -> None:
    cache: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
    monkeypatch.setattr(repair, "_health_cache", cache)
    monkeypatch.setattr(repair, "_HEALTH_CACHE_LIMIT", 2)
    monkeypatch.setattr(
        repair,
        "_uncached_function_tool_health",
        lambda options: {"value": options[CONF_FUNCTION_TOOLS]},
    )

    for value in ("first", "second", "third"):
        assert repair.management_function_tool_health({CONF_FUNCTION_TOOLS: value}) == {
            "value": value
        }

    assert len(cache) == 2
    assert repair.peek_function_tool_health({CONF_FUNCTION_TOOLS: "first"}) is None
    assert repair.peek_function_tool_health({CONF_FUNCTION_TOOLS: "second"}) == {
        "value": "second"
    }


def test_isolated_function_tools_keeps_valid_siblings() -> None:
    """Per-tool repair isolates a bad tool without presenting valid siblings as broken."""
    data, _mixed, valid_tool = _mixed_legacy_tool_data()

    valid, invalid, issue = isolated_function_tools(data)

    assert issue is not None
    assert len(valid) == 1
    assert valid[0]["spec"]["name"] == valid_tool["spec"]["name"]
    assert len(invalid) == 1
    assert invalid[0]["index"] == 1
    assert invalid[0]["name"].endswith("_broken")
    assert "description" in invalid[0]["validation_error"]


def test_function_tools_issue_returns_valid_subset_when_one_tool_is_bad() -> None:
    """A persisted bad tool is excluded while independently valid tools remain usable."""
    data, _mixed, valid_tool = _mixed_legacy_tool_data()

    configured, issue = function_tools_issue(data)

    assert issue is not None
    assert [tool["spec"]["name"] for tool in configured] == [valid_tool["spec"]["name"]]


@pytest.mark.asyncio
async def test_function_repair_get_returns_only_invalid_tool_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair metadata identifies only bad tools while retaining the raw collection."""
    data, mixed, _valid_tool = _mixed_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )

    repair = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "get",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
        },
    )

    assert repair["tools"] == mixed
    assert len(repair["invalid_tools"]) == 1
    assert repair["invalid_tools"][0]["index"] == 1
    assert repair["invalid_tools"][0]["tool"] == mixed[1]


@pytest.mark.asyncio
async def test_function_repair_save_one_replaces_only_selected_invalid_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A one-tool repair persists while the valid sibling stays intact."""
    data, _mixed, valid_tool = _mixed_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    config_entries = _FakeConfigEntries()
    hass = SimpleNamespace(data={}, config_entries=config_entries)
    monkeypatch.setattr(
        management_ui, "entry_and_agent", lambda *_args, **_kwargs: (entry, subentry)
    )
    before = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "get",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
        },
    )
    replacement = deepcopy(valid_tool)
    replacement["spec"]["name"] = "repaired_tool"

    saved = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "save_one",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "revision": before["revision"],
            "index": 1,
            "tool": replacement,
        },
    )
    assert saved["revision"] != before["revision"]
    assert config_entries.updates == 1
    persisted_tools, issue = function_tools_issue(dict(subentry.data))
    assert issue is None
    assert persisted_tools[0] == valid_tool
    assert persisted_tools[1]["spec"]["name"] == "repaired_tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("representation", ["list", "yaml"])
async def test_function_repair_save_replaces_invalid_collection(
    monkeypatch: pytest.MonkeyPatch, representation,
) -> None:
    """The whole-field repair publishes a valid replacement and new revision."""
    data, _mixed, valid_tool = _mixed_legacy_tool_data()
    corrected = yaml.safe_dump([valid_tool], sort_keys=False)
    if representation == "yaml":
        data[CONF_FUNCTION_TOOLS] = corrected.replace("type: object", "type: [object", 1)
        assert repair.editable_function_tools(data) == data[CONF_FUNCTION_TOOLS]
    entry, subentry = _entry_and_subentry(data)
    config_entries = _FakeConfigEntries()
    hass = SimpleNamespace(data={}, config_entries=config_entries)
    monkeypatch.setattr(
        management_ui, "entry_and_agent", lambda *_args, **_kwargs: (entry, subentry)
    )
    before = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "get",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
        },
    )
    saved = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "save",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "revision": before["revision"],
            "tools": corrected if representation == "yaml" else [valid_tool],
        },
    )
    assert saved["valid"] is True
    assert saved["revision"] != before["revision"]
    assert config_entries.updates == 1
    assert function_tools_issue(dict(subentry.data))[1] is None
    assert saved["config"]["functions"] == saved["tools"]
    assert saved["config"]["function_groups"] == []
    assert saved["title"] == subentry.title
    assert saved["function_repair"]["invalid_count"] == 0
    assert saved["function_repair"]["validation_error"] is None
    assert saved["revision"] == repair.repair_revision(subentry)


@pytest.mark.asyncio
async def test_function_repair_rejects_stale_raw_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unrelated concurrent config change invalidates a repair write."""
    data, tools = _invalid_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    config_entries = _FakeConfigEntries()
    hass = SimpleNamespace(data={}, config_entries=config_entries)
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )

    repair = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "get",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
        },
    )
    subentry.data = {**subentry.data, "concurrent_change": True}
    repaired_tools = deepcopy(tools)
    repaired_tools[0]["spec"]["parameters"].pop("description")

    with pytest.raises(HomeAssistantError, match="changed in another tab"):
        await async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "save",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": repair["revision"],
                "tools": repaired_tools,
            },
        )

    assert config_entries.updates == 0


@pytest.mark.asyncio
async def test_function_repair_requires_admin() -> None:
    """Persisted agent repair remains an administrator-only operation."""
    data, _tools = _invalid_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())

    with pytest.raises(HomeAssistantError, match="Administrator permission"):
        await async_function_repair(
            hass,
            "user-1",
            False,
            {
                "action": "get",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
            },
        )


@pytest.mark.parametrize(
    ("action", "extra", "message"),
    [
        ("configuration_validate", {"config": []}, "config must be an object"),
        ("configuration_save", {"config": []}, "config must be an object"),
        ("unknown", {}, "Unknown Function Tool repair action"),
        ("save", {"tools": "not-an-array"}, "top-level value must be a list"),
    ],
)
async def test_function_repair_rejects_malformed_action_payloads(
    monkeypatch: pytest.MonkeyPatch, action, extra, message
) -> None:
    data, _tools = _invalid_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )
    payload = {
        "action": action,
        "entry_id": entry.entry_id,
        "subentry_id": subentry.subentry_id,
        **extra,
    }
    if action == "save":
        payload["revision"] = repair.repair_revision(subentry)

    with pytest.raises(HomeAssistantError, match=message):
        await async_function_repair(hass, "admin", True, payload)


async def test_function_repair_rejects_calls_when_tools_are_already_valid(
    monkeypatch: pytest.MonkeyPatch,
    hass,
) -> None:
    entry, subentry = _entry_and_subentry(agent_config_defaults())
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )

    with pytest.raises(HomeAssistantError, match="do not require repair"):
        await async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "get",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
            },
        )


async def test_function_repair_requires_both_identifiers() -> None:
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())

    with pytest.raises(
        HomeAssistantError, match="entry_id and subentry_id are required"
    ):
        await async_function_repair(
            hass, "admin", True, {"action": "get", "entry_id": "entry-1"}
        )


@pytest.mark.parametrize(
    ("index", "message"),
    [
        ("0", "valid Function Tool index"),
        (-1, "changed position"),
        (100, "changed position"),
    ],
)
async def test_function_repair_rejects_invalid_or_stale_single_tool_index(
    monkeypatch: pytest.MonkeyPatch, index: Any, message: str
) -> None:
    """A stale UI index must not edit or delete a different Function Tool."""
    data, _tools = _invalid_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(
        management_ui, "entry_and_agent", lambda *_args, **_kwargs: (entry, subentry)
    )

    with pytest.raises(HomeAssistantError, match=message):
        await async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "delete_one",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": repair.repair_revision(subentry),
                "index": index,
            },
        )


@pytest.mark.asyncio
async def test_save_one_repairs_and_renames_group_reference_without_touching_sibling(
    monkeypatch: pytest.MonkeyPatch,
    retained_rules,
) -> None:
    data, mixed, valid_tool = _mixed_legacy_tool_data()
    old_name = mixed[1]["spec"]["name"]
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from tests.test_request_rules import local_rule

    rule = local_rule()
    rule["action"]["actions"] = [
        {
            "action": f"{DOMAIN}.call_function",
            "data": {
                "function": old_name,
                "arguments": {
                    "list": [
                        {
                            "domain": "light",
                            "service": "turn_on",
                            "service_data": {"entity_id": "light.kitchen"},
                        }
                    ]
                },
            },
        }
    ]
    await retained_rules.async_create(rule)
    data["guest_allowed_function_names"] = [old_name]
    data[CONF_FUNCTION_GROUPS] = [
        {
            "id": "repair-group",
            "name": "Repair group",
            "description": "Contains the broken tool",
            "loading_mode": "always",
            "functions": [old_name, valid_tool["spec"]["name"]],
            "enabled": True,
        }
    ]
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(
        data={},
        config_entries=_FakeConfigEntries(),
        async_add_executor_job=AsyncMock(side_effect=lambda fn, *args: fn(*args)),
    )
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )
    monkeypatch.setattr(
        repair,
        "_safe_configuration_payload",
        lambda *_args, **_kwargs: {"title": subentry.title, "function_repair": {"invalid_count": 0}},
    )
    monkeypatch.setattr(
        management_loading_performance,
        "_agent_snapshot",
        lambda *_args, **_kwargs: {"id": "agent-1"},
    )

    repaired = deepcopy(mixed[1])
    repaired["spec"]["parameters"].pop("description")
    repaired["spec"]["name"] = "repaired_tool"

    result = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "save_one",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "revision": repair.repair_revision(subentry),
            "index": 1,
            "tool": repaired,
        },
    )

    persisted_tools = yaml.safe_load(subentry.data[CONF_FUNCTION_TOOLS])
    assert persisted_tools[0] == valid_tool
    assert persisted_tools[1]["spec"]["name"] == "repaired_tool"
    assert subentry.data[CONF_FUNCTION_GROUPS][0]["functions"] == [
        "repaired_tool",
        valid_tool["spec"]["name"],
    ]
    assert result["function_repair"]["invalid_count"] == 0
    assert result["agent"] == {"id": "agent-1"}
    assert subentry.data["guest_allowed_function_names"] == ["repaired_tool"]
    assert (
        retained_rules.snapshot()["rules"][0]["action"]["actions"][0]["data"][
            "function"
        ]
        == "repaired_tool"
    )


@pytest.mark.asyncio
async def test_delete_one_removes_only_broken_tool_and_its_group_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data, mixed, valid_tool = _mixed_legacy_tool_data()
    broken_name = mixed[1]["spec"]["name"]
    sibling = deepcopy(mixed[1])
    sibling["spec"]["name"] = "untouched_quarantined_sibling"
    data[CONF_FUNCTION_TOOLS] = yaml.safe_dump([*mixed, sibling])
    data[CONF_FUNCTION_GROUPS] = [
        {
            "id": "repair-group",
            "name": "Repair group",
            "description": "Contains both tools",
            "loading_mode": "always",
            "functions": [valid_tool["spec"]["name"], broken_name, sibling["spec"]["name"]],
            "enabled": True,
        }
    ]
    entry, subentry = _entry_and_subentry(data)
    hass = SimpleNamespace(data={}, config_entries=_FakeConfigEntries())
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )
    monkeypatch.setattr(
        repair,
        "_safe_configuration_payload",
        lambda *_args, **_kwargs: {"title": subentry.title, "function_repair": {"invalid_count": 0}},
    )
    monkeypatch.setattr(
        management_loading_performance,
        "_agent_snapshot",
        lambda *_args, **_kwargs: {"id": "agent-1"},
    )

    saved = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "delete_one",
            "entry_id": entry.entry_id,
            "subentry_id": subentry.subentry_id,
            "revision": repair.repair_revision(subentry),
            "index": 1,
        },
    )

    persisted_tools = yaml.safe_load(subentry.data[CONF_FUNCTION_TOOLS])
    assert persisted_tools == [valid_tool, sibling]
    assert subentry.data[CONF_FUNCTION_GROUPS][0]["functions"] == [
        valid_tool["spec"]["name"], sibling["spec"]["name"]
    ]
    assert saved["revision"] == repair.repair_revision(subentry)


@pytest.mark.asyncio
async def test_save_one_rejects_duplicate_name_without_persisting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data, mixed, valid_tool = _mixed_legacy_tool_data()
    entry, subentry = _entry_and_subentry(data)
    config_entries = _FakeConfigEntries()
    hass = SimpleNamespace(data={}, config_entries=config_entries)
    monkeypatch.setattr(
        management_ui,
        "entry_and_agent",
        lambda *_args, **_kwargs: (entry, subentry),
    )
    repaired = deepcopy(mixed[1])
    repaired["spec"]["parameters"].pop("description")
    repaired["spec"]["name"] = valid_tool["spec"]["name"]

    with pytest.raises(HomeAssistantError, match="already exists"):
        await async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "save_one",
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "revision": repair.repair_revision(subentry),
                "index": 1,
                "tool": repaired,
            },
        )

    assert config_entries.updates == 0


async def test_quarantine_repair_cannot_leave_state_control_rule_stale(
    monkeypatch, retained_rules
):
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from tests.test_request_rules import local_rule

    data, mixed, valid = _mixed_legacy_tool_data()
    old = mixed[1]["spec"]["name"]
    rule = local_rule()
    rule["action"]["actions"] = [
        {
            "action": f"{DOMAIN}.disable_function_tools",
            "data": {
                "config_entry": "entry-1",
                "agent_id": "agent-1",
                "functions": [old],
            },
        }
    ]
    await retained_rules.async_create(rule)
    entry, subentry = _entry_and_subentry(data)
    config_entries = _FakeConfigEntries()
    hass = SimpleNamespace(data={}, config_entries=config_entries)
    monkeypatch.setattr(
        management_ui, "entry_and_agent", lambda *args, **kwargs: (entry, subentry)
    )
    before = deepcopy(subentry.data)
    snapshot = await async_function_repair(
        hass,
        "admin",
        True,
        {
            "action": "get",
            "entry_id": "entry-1",
            "subentry_id": "agent-1",
        },
    )
    replacement = deepcopy(valid)
    replacement["spec"]["name"] = "repaired_tool"
    with pytest.raises(HomeAssistantError, match="enable/disable references"):
        await async_function_repair(
            hass,
            "admin",
            True,
            {
                "action": "save_one",
                "entry_id": "entry-1",
                "subentry_id": "agent-1",
                "revision": snapshot["revision"],
                "index": 1,
                "tool": replacement,
            },
        )
    assert config_entries.updates == 0
    assert subentry.data == before
