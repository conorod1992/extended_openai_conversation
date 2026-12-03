"""Shared YAML schemas stay independent through startup persistence/reload."""

from copy import deepcopy
import json
from types import SimpleNamespace

import yaml

from custom_components import extended_openai_conversation_responses as integration
from custom_components.extended_openai_conversation_responses.agent_config import (
    configured_function_tools_from_data,
)
from custom_components.extended_openai_conversation_responses.function_execution import (
    validate_function_arguments,
)
from custom_components.extended_openai_conversation_responses.native_function_schema_migration import (
    _LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS,
)
from tests.test_function_quarantine_roundtrip import _restart_and_migrate


async def test_startup_persisted_alias_does_not_change_custom_calls(hass, monkeypatch):
    shared = deepcopy(_LEGACY_DEFAULT_EXECUTE_SERVICE_PARAMETERS)
    native = {
        "spec": {"name": "native_service", "parameters": shared},
        "function": {"type": "native", "name": "execute_service"},
    }
    custom = {
        "spec": {"name": "custom_template", "parameters": shared},
        "function": {"type": "template", "value_template": "{{ list | default([]) }}"},
    }
    source = {
        "functions": yaml.safe_dump([native, custom], sort_keys=False),
        "function_groups": [],
    }
    assert "&id" in source["functions"]
    before = configured_function_tools_from_data(source)[1]
    validate_function_arguments(before["spec"], {})
    restarted, affected, _healthy, writes = _restart_and_migrate(
        SimpleNamespace(data=source), monkeypatch
    )
    await integration.async_migrate_integration(restarted)
    # Drop identities through HA's persisted JSON boundary, then reload Tools.
    saved = json.loads(json.dumps(affected.data))
    after = configured_function_tools_from_data(saved)[1]
    assert after["spec"] == before["spec"]
    validate_function_arguments(after["spec"], {})
    assert configured_function_tools_from_data(saved)[0]["spec"]["strict"] is False
    assert writes == ["restored", "healthy"]
    await integration.async_migrate_integration(restarted)
    assert affected.data == saved and writes == ["restored", "healthy"]


async def test_startup_migration_skips_future_provider_and_subentry(hass):
    from unittest.mock import AsyncMock

    future = SimpleNamespace(
        entry_id="future",
        disabled_by=None,
        version=integration.CONFIG_ENTRY_VERSION + 1,
        data={"base_url": "https://example.openai.azure.com"},
        subentries={"child": SimpleNamespace(subentry_type="conversation", data={})},
    )
    hass.config_entries.async_entries.return_value = [future]
    hass.config_entries.async_add_subentry = AsyncMock()
    await integration.async_migrate_integration(hass)
    hass.config_entries.async_update_entry.assert_not_called()
    hass.config_entries.async_update_subentry.assert_not_called()
    hass.config_entries.async_add_subentry.assert_not_called()
