"""Management reports readable Knowledge and historical receipts across restarts."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import (
    knowledge,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_KNOWLEDGE_ENABLED,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from tests.test_knowledge import FakeStorage, _library


async def test_management_can_read_surviving_source_but_cannot_enable_damaged_library(
    hass, management_agent, management_message, monkeypatch
):
    _, agent = management_agent
    agent.data[CONF_KNOWLEDGE_ENABLED] = False
    storage = FakeStorage()
    first = await _library(storage)
    source = await first.async_create("Manual", "", "Water the plants")
    storage.data["sources"].append({"title": "Incomplete persisted record"})
    previous = deepcopy(storage.data)
    reopened = await _library(storage)

    async def open_library(*_args):
        return reopened

    monkeypatch.setattr(management_ui, "async_get_knowledge", open_library)
    result = await management_ui.async_management_command(
        hass,
        "admin",
        True,
        management_message("knowledge", "get", source_id=source.source_id),
    )
    assert result["sources_read_only"] is True
    assert result["source"]["content"] == "Water the plants"
    with pytest.raises(StorageRepairRequired, match="Knowledge Library"):
        await management_ui.async_management_command(
            hass,
            "admin",
            True,
            management_message("knowledge", "set_enabled", enabled=True),
        )
    assert agent.data[CONF_KNOWLEDGE_ENABLED] is False
    hass.config_entries.async_update_subentry.assert_not_called()
    assert storage.data == previous


async def test_management_create_retry_reports_deleted_receipt_after_reload(
    hass, management_agent, management_message, monkeypatch
):
    _, agent = management_agent
    agent.data[CONF_KNOWLEDGE_ENABLED] = True
    storage = FakeStorage()
    library = await _library(storage)
    token = "9" * 32
    create = management_message(
        "knowledge",
        "create",
        title="Manual",
        content="Stored notes",
        create_token=token,
    )

    async def open_library(*_args):
        return library

    monkeypatch.setattr(management_ui, "async_get_knowledge", open_library)
    first = await management_ui.async_management_command(hass, "admin", True, create)
    source_id = first["source"]["source_id"]
    await library.async_delete(source_id)
    # A damaged unrelated receipt in an older store must not mask a valid one.
    storage.data["deleted_creation_receipts"]["bad-token"] = ["bad marker"]
    library = await _library(storage)
    result = await management_ui.async_management_command(hass, "admin", True, create)

    assert result == {
        "status": "deleted_after_create",
        "creation_receipt": {
            "source_id": source_id,
            "created_at": first["source"]["created_at"],
        },
    }
    assert library.total_source_count == 0


@pytest.mark.parametrize("source_id", ["", "legacy\ud800identifier"])
def test_malformed_knowledge_lookup_id_is_rejected(source_id):
    with pytest.raises(ValueError, match="valid nonempty string"):
        knowledge.validate_source_id(source_id)
