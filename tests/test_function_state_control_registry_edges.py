"""Verify native Registry ownership determines whether a rule blocks a rename."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    function_dependency_integrity as integrity,
    management_ui,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry
from tests.test_state_control_rename_boundary import rule


@pytest.mark.parametrize(
    "destination", ["current", "other", "missing", "no-parent", "no-agent"]
)
async def test_rename_checks_current_entity_registry_owner(
    hass, management_agent, monkeypatch, destination
):
    entry, target = management_agent
    candidate = "conversation.saved_assistant"
    row = None
    if destination != "missing":
        row = SimpleNamespace(
            config_entry_id=None if destination == "no-parent" else entry.entry_id,
            config_subentry_id=(
                None
                if destination == "no-agent"
                else "different"
                if destination == "other"
                else target.subentry_id
            ),
        )
    lookup = Mock(return_value=row)
    monkeypatch.setattr(
        entity_registry, "async_get", lambda _hass: SimpleNamespace(async_get=lookup)
    )

    stored = {
        "rules": [rule("functions", "disable", entry=entry.entry_id, agent=candidate)]
    }
    getter = AsyncMock(
        return_value=SimpleNamespace(async_backup_data=AsyncMock(return_value=stored))
    )

    async def rename():
        await integrity.async_require_unreferenced_state_control_rename(
            hass,
            entry,
            target,
            "functions",
            "old_tool",
            "replacement",
            get_rules=getter,
        )

    if destination == "current":
        with pytest.raises(HomeAssistantError, match="Keep working"):
            await rename()
    else:
        await rename()
    lookup.assert_called_once_with(candidate)
    hass.config_entries.async_update_subentry.assert_not_called()


async def test_unchanged_function_name_cannot_require_a_rule_inventory(
    hass, management_agent
):
    entry, agent = management_agent
    unavailable = AsyncMock(side_effect=OSError("store unavailable"))
    await integrity.async_require_unreferenced_state_control_rename(
        hass, entry, agent, "functions", "same", "same", get_rules=unavailable
    )
    unavailable.assert_not_awaited()


def test_dynamic_service_payload_key_is_an_unresolved_state_control_reference():
    source = rule("functions", "disable")
    action = source["action"]["actions"][0]["choose"][0]["sequence"][0]
    action["data"] = {"{{ target_field }}": ["old_tool"]}
    assert integrity.state_control_references(
        [source], "functions", "old_tool", "entry-1", "agent-1", lambda _: None
    ) == ["Keep working"]


def test_management_does_not_load_function_source_for_state_only_rule():
    source = rule("functions", "disable")
    assert (
        management_ui._request_rule_function_tools(source, {"functions": "[damaged"})
        == []
    )
