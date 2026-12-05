"""Check Function Repair rejects malformed or obsolete requests before saving."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_function_repair as repair,
    management_ui as ui,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from tests.test_function_group_collection_repair import _group, _source
from tests.test_management_function_repair import (
    _entry_and_subentry,
    _invalid_legacy_tool_data,
)


async def _repair_command(hass, monkeypatch, data, action, **fields):
    entry, subentry = _entry_and_subentry(data)
    original = deepcopy(data)
    monkeypatch.setattr(ui, "entry_and_agent", lambda *_: (entry, subentry))
    try:
        return await repair.async_function_repair(
            hass,
            "admin",
            True,
            {
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "action": action,
                "revision": repair.repair_revision(subentry),
                **fields,
            },
        )
    finally:
        assert subentry.data == original
        hass.config_entries.async_update_subentry.assert_not_called()


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"groups": "[broken"}, "must be valid YAML/JSON"),
        (
            {"groups": [_group()], "guest_allowed_group_ids": ["repaired", "repaired"]},
            "list of unique Group identifiers",
        ),
        (
            {"groups": [_group()], "guest_allowed_group_ids": [""]},
            "list of unique Group identifiers",
        ),
    ],
)
async def test_group_repair_rejects_malformed_documents_and_references(
    hass, monkeypatch, fields, message
):
    with pytest.raises(HomeAssistantError, match=message):
        await _repair_command(hass, monkeypatch, _source(42), "save_groups", **fields)


async def test_tool_repair_rejects_mapping_as_whole_collection(hass, monkeypatch):
    data, _ = _invalid_legacy_tool_data()
    with pytest.raises(HomeAssistantError, match="tools must be a list"):
        await _repair_command(hass, monkeypatch, data, "save", tools={"wrong": "shape"})


async def test_configuration_repair_rejects_a_nonempty_invalid_title(hass, monkeypatch):
    data, _ = _invalid_legacy_tool_data()
    result = await _repair_command(
        hass, monkeypatch, data, "configuration_save", config={}, title="x" * 1000
    )
    assert result["valid"] is False
    assert "title" in result["errors"]


@pytest.mark.parametrize("retire", [False, True])
async def test_optional_projection_rechecks_owner_after_preparation(
    hass, monkeypatch, retire
):
    entry, subentry = _entry_and_subentry({})
    entry.state = ConfigEntryState.LOADED
    projection = repair.persisted_config_projection(subentry)
    failure = HomeAssistantError("cannot read persisted Tools")

    async def prepare(_hass, candidate):
        assert candidate is projection
        if not retire:
            raise failure
        entry.subentries.pop(subentry.subentry_id)
        return []

    monkeypatch.setattr(repair, "async_prepare_persisted_function_tools", prepare)
    if retire:
        await repair.async_prewarm_persisted_config_projection(hass, entry, subentry)
    else:
        with pytest.raises(HomeAssistantError) as raised:
            await repair.async_prewarm_persisted_config_projection(
                hass, entry, subentry
            )
        assert raised.value is failure
    assert projection.snapshot is None


async def test_named_tool_with_guest_dependency_cannot_be_deleted_in_repair(
    hass, monkeypatch
):
    data, _ = _invalid_legacy_tool_data()
    references = AsyncMock(
        return_value=(None, {"request_rules": [], "guest_mode": ["policy"]})
    )
    monkeypatch.setattr(ui, "_function_reference_state", references)
    with pytest.raises(HomeAssistantError, match="Guest"):
        await _repair_command(hass, monkeypatch, data, "delete_one", index=0)
    references.assert_awaited_once()
