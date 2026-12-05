"""Diagnostics retain independent facts across persisted representations/failures."""

from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    diagnostics as module,
    guest_mode,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
    configured_function_tools_from_data,
    parse_configured_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_FUNCTION_POLICY,
    CONF_GUEST_POLICY_VERSION,
    GUEST_POLICY_VERSION,
)
from custom_components.extended_openai_conversation_responses.function_groups import (
    safe_function_groups,
)
from custom_components.extended_openai_conversation_responses.function_tool_quarantine import (
    _runtime_configured_function_tools,
)
from custom_components.extended_openai_conversation_responses.management_configuration_guidance import (
    configuration_skill_loader_status,
)
from custom_components.extended_openai_conversation_responses.management_loading_performance import (
    async_overview_detail,
)
from tests.function_configuration_corpus import (
    FUNCTION_CONFIGURATION_CASES,
    corpus_config,
)
from tests.test_diagnostics import (
    _conversation_subentry,
    _entry,
    _patch_healthy_collectors,
)


@pytest.mark.parametrize(
    "case", FUNCTION_CONFIGURATION_CASES, ids=lambda case: case["id"]
)
async def test_diagnostic_function_reader_matches_canonical_persisted_reader(hass, case):
    data = corpus_config(case)
    before = deepcopy(data)
    if case["effective"] == "quarantined":
        with pytest.raises(AgentConfigError):
            module._configured_function_tools(data)
    else:
        actual = module._configured_function_tools(data)
        expected = configured_function_tools_from_data(data)
        assert [(tool["spec"], tool.get("enabled", True)) for tool in actual] == [
            (tool["spec"], tool.get("enabled", True)) for tool in expected
        ]
    assert data == before


async def test_structured_functions_and_invalid_groups_keep_counts_and_guest_status(
    hass, monkeypatch
):
    read_tools = module._configured_function_tools
    validate_groups = module.validate_function_groups
    collectors = _patch_healthy_collectors(monkeypatch)
    monkeypatch.setattr(module, "_configured_function_tools", read_tools)
    monkeypatch.setattr(module, "validate_function_groups", validate_groups)
    tools = parse_configured_function_tools({})
    data = {"functions": tools, "function_groups": 42}
    result = await module.async_get_config_entry_diagnostics(
        hass, _entry(_conversation_subentry(data=data))
    )
    agent = result["conversation_agents"][0]
    assert agent["configured_function_tools"] == len(tools)
    assert agent["function_group_configuration_error"] == "AgentConfigError"
    assert agent["guest_mode"] == {"status": {}, "policy": {}}
    assert agent["memory_items"] == 2 and agent["archive"] == {"archive_items": 4}
    collectors.guest.assert_awaited_once()


@pytest.mark.parametrize(
    ("group_update", "available", "expected_group_count"),
    [
        ({}, True, 1),
        ({"enabled": False}, False, 1),
        ({"loading_mode": "corrupt"}, False, 0),
        ({"functions": ["load_skill", "control", "unknown"]}, False, 0),
    ],
)
async def test_management_and_runtime_share_persisted_group_membership(
    hass, monkeypatch, group_update, available, expected_group_count
):
    read_tools = module._configured_function_tools
    validate_groups = module.validate_function_groups
    collectors = _patch_healthy_collectors(monkeypatch)
    collectors.guest.return_value.is_active = lambda: True
    monkeypatch.setattr(module, "_configured_function_tools", read_tools)
    monkeypatch.setattr(module, "validate_function_groups", validate_groups)
    monkeypatch.setattr(module, "resolve_guest_policy", guest_mode.resolve_guest_policy)
    loader = next(
        tool for tool in parse_configured_function_tools({})
        if tool["spec"]["name"] == "load_skill"
    )
    data = {
        "functions": [
            loader,
            {"spec": {"name": "control"},
             "function": {"type": "native", "name": "execute_service"}},
            {"spec": {"name": "missing"},
             "function": {"type": "native", "name": "removed"}},
        ],
        "function_groups": [{
            "id": "group", "name": "Group", "description": "Saved tools",
            "loading_mode": "always", "functions": ["load_skill", "control", "missing"],
            **group_update,
        }],
        "skills": ["example"],
        CONF_GUEST_POLICY_VERSION: GUEST_POLICY_VERSION,
        CONF_GUEST_FUNCTION_POLICY: "custom",
        CONF_GUEST_ALLOWED_GROUP_IDS: ["group"],
    }
    original = deepcopy(data)
    subentry = _conversation_subentry(data=data)
    subentry.title = "Assistant"
    entry = _entry(subentry)

    tools = _runtime_configured_function_tools(data)
    groups = safe_function_groups(data, tools)
    assert groups[0]["enabled"] is available
    assert configuration_skill_loader_status(data).available is available
    overview = await async_overview_detail(
        hass, entry, subentry, is_admin=True, kind="setup_health"
    )
    assert overview["agent"]["effective_function_count"] == (2 if available else 0)
    diagnostics = (await module.async_get_config_entry_diagnostics(hass, entry))[
        "conversation_agents"
    ][0]
    assert diagnostics["function_tool_configuration_error"] == "AgentConfigError"
    assert diagnostics["configured_function_tools"] == 2
    assert diagnostics["configured_function_groups"] == expected_group_count
    assert diagnostics["guest_mode"]["policy"]["configured_tool_count"] == int(available)
    assert data == original


@pytest.mark.parametrize(
    "failed", ["continuity", "group_runtime", "guest_store", "guest_policy"]
)
async def test_diagnostic_section_failures_preserve_other_sections(
    hass, monkeypatch, failed
):
    _patch_healthy_collectors(monkeypatch)
    failure = OSError("private source or endpoint must not escape diagnostics")
    key = {
        "continuity": "async_get_continuity",
        "group_runtime": "get_function_group_runtime",
        "guest_store": "async_get_guest_mode",
        "guest_policy": "resolve_guest_policy",
    }[failed]
    monkeypatch.setattr(
        module,
        key,
        AsyncMock(side_effect=failure)
        if failed == "guest_store"
        else MagicMock(side_effect=failure),
    )
    result = await module.async_get_config_entry_diagnostics(
        hass, _entry(_conversation_subentry())
    )
    agent = result["conversation_agents"][0]
    assert agent["configured_function_tools"] == 0
    assert agent["configured_function_groups"] == 0
    assert agent["temporary_memory_items"] == 1 and agent["knowledge_items"] == 3
    assert agent["archive"] == {"archive_items": 4}
    if failed == "guest_store":
        assert agent["guest_mode_storage_error"] == "OSError"
    elif failed == "guest_policy":
        assert agent["guest_mode"] == {"status": {}, "policy_error": "OSError"}
    else:
        assert agent["guest_mode"] == {"status": {}, "policy": {}}
        assert (
            agent[
                "continuity_error"
                if failed == "continuity"
                else "function_group_runtime_error"
            ]
            == "OSError"
        )
    assert str(failure) not in str(result)
