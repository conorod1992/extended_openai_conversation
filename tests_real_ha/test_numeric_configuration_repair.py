"""Preserve repaired setting types through Management and Core persistence."""

import pytest

from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
    write_configuration_subentry,
)
from homeassistant.components import conversation
from tests_real_ha.test_cross_feature_acceptance import _agent
from tests_real_ha.test_management_backend_acceptance import (
    _admin_client,
    _fresh_reload,
    _management_call,
)


@pytest.mark.parametrize(
    ("field", "legacy", "number"),
    [
        ("conversation_timeout_minutes", True, 1),
        ("context_threshold", True, 1),
        ("max_function_calls_per_conversation", False, 0),
    ],
)
async def test_management_persists_numeric_repair_after_reload(
    hass, hass_ws_client, field, legacy, number
):
    agent = await _agent(hass, **{field: number})
    entry = agent.entry
    subentry_id = agent.subentry.subentry_id
    hass.config_entries.async_update_subentry(
        entry,
        agent.subentry,
        data={**agent.subentry.data, field: legacy, "prompt": "Legacy options"},
    )
    await hass.async_block_till_done()
    assert entry.subentries[subentry_id].data[field] is legacy
    client = await _admin_client(hass, hass_ws_client)
    before = await _management_call(
        client, entry=entry, section="configuration", action="get"
    )
    saved = await _management_call(
        client,
        entry=entry,
        section="configuration",
        action="save",
        config={field: number},
        revision=before["revision"],
    )
    assert saved["valid"] is True
    assert type(entry.subentries[subentry_id].data[field]) is int
    await _fresh_reload(hass, entry)
    reloaded = conversation.async_get_agent(hass, entry.entry_id)
    assert type(reloaded.subentry.data[field]) is int
    assert reloaded.subentry.data[field] == number


@pytest.mark.parametrize(
    ("field", "legacy", "number"),
    [
        ("archive_session_timeout_minutes", True, 1),
        ("memory_auto_retrieve_limit", False, 0),
        ("archive_retention_days", 7.0, 7),
    ],
)
async def test_core_write_repairs_equal_values_in_nearby_fields(
    hass, field, legacy, number
):
    agent = await _agent(hass, **{field: legacy})
    entry, subentry = agent.entry, agent.subentry
    assert type(subentry.data[field]) is type(legacy)
    write_configuration_subentry(
        hass, entry, subentry, data={**subentry.data, field: number}
    )
    await hass.async_block_till_done()
    assert type(entry.subentries[subentry.subentry_id].data[field]) is int
