"""Exercise Management admission and recovery using its ordinary command interface."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_function_repair,
    management_ui as ui,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from homeassistant.exceptions import HomeAssistantError
from tests.test_conversation_archive import _archive


async def test_archive_reverse_page_preserves_the_exclusive_turn_cursor(
    hass, management_message, monkeypatch
):
    manager = await _archive()
    session = await manager.async_begin_session(
        "device",
        user_scope("alice", source="test"),
        "conversation",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    for index in range(3):
        await manager.async_record_turn(
            session.session_id,
            run_id=f"run-{index}",
            user_text=f"question {index}",
            assistant_text=f"reply {index}",
            successful=True,
        )
    monkeypatch.setattr(ui, "async_get_archive", AsyncMock(return_value=manager))
    reply = await ui.async_management_command(
        hass,
        "alice",
        False,
        management_message(
            "conversations",
            "get_before",
            session_id=session.session_id,
            before_turn=2,
            limit=1,
        ),
    )
    assert [turn["user_text"] for turn in reply["turns"]] == ["question 1"]


async def test_guest_details_keep_policy_if_loaded_knowledge_list_fails(
    hass, management_message, monkeypatch
):
    guest = SimpleNamespace(
        status=lambda: {"state": "inactive", "currently_active": False},
        is_active=lambda: False,
    )
    library = SimpleNamespace(
        async_list=AsyncMock(side_effect=OSError("list unavailable"))
    )
    monkeypatch.setattr(ui, "async_get_guest_mode", AsyncMock(return_value=guest))
    monkeypatch.setattr(ui, "async_get_knowledge", AsyncMock(return_value=library))
    monkeypatch.setattr(ui, "get_exposed_entities", lambda _hass: [])

    reply = await ui.async_management_command(
        hass, "admin", True, management_message("guest_mode", "details")
    )
    assert reply["policy"]["active"] is False
    assert reply["knowledge_catalogue_unavailable"] is True
    assert reply["knowledge_sources"] == []
    library.async_list.assert_awaited_once()


@pytest.mark.parametrize("names", [[], ["same", "same"]])
async def test_tool_editor_refuses_to_guess_saved_definition(
    hass, management_agent, management_message, names
):
    _, agent = management_agent
    agent.data = {
        **agent.data,
        CONF_FUNCTION_TOOLS: [
            {
                "spec": {"name": name},
                "function": {"type": "template", "value_template": "value"},
            }
            for name in names
        ],
    }
    revision = management_function_repair.persisted_config_projection(agent).revision
    with pytest.raises(HomeAssistantError, match="missing or ambiguous"):
        await ui.async_management_command(
            hass,
            "admin",
            True,
            management_message("tools", "serialize", name="same", revision=revision),
        )
    hass.config_entries.async_update_subentry.assert_not_called()
