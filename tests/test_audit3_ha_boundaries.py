"""Regression contracts for HA authorization and registration boundaries."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tests.ha_store_test_helpers import initialize_config_entries

from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.functions.script import (
    ScriptFunction,
)
from custom_components.extended_openai_conversation_responses.functions.template import (
    TemplateFunction,
)
from custom_components.extended_openai_conversation_responses.legacy_agent_alias import (
    register_legacy_agent,
    unregister_legacy_agent,
)
from custom_components.extended_openai_conversation_responses.quiet_hours import (
    QuietHoursManager,
)
from homeassistant.components.conversation import ConversationEntity
from homeassistant.components.conversation.agent_manager import AgentManager
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er

DEVICE = {"device_id": "0" * 32, "domain": "nut", "type": "load_off"}


@pytest.mark.parametrize(
    "sequence",
    [
        [DEVICE],
        [{"if": "{{ true }}", "then": DEVICE}],
        [{"repeat": {"count": 1, "sequence": [DEVICE]}}],
        [{"choose": [{"conditions": "{{ true }}", "sequence": [DEVICE]}]}],
        [{"parallel": [{"sequence": [DEVICE]}]}],
    ],
)
async def test_device_actions_rejected_before_dispatch(hass, sequence):
    function = ScriptFunction()
    with patch(
        "custom_components.extended_openai_conversation_responses.functions.script.Script"
    ) as runner:
        with pytest.raises(HomeAssistantError, match="do not support device actions"):
            await function.execute(
                hass, {"type": "script", "sequence": sequence}, {}, None, []
            )
        runner.assert_not_called()
    with pytest.raises(HomeAssistantError, match="do not support device actions"):
        function.validate_schema({"type": "script", "sequence": sequence})


@pytest.mark.parametrize("state", [None, "unavailable", "on"])
def test_hidden_entities_have_uniform_errors_without_state_lookup(hass, state):
    hass.states.get.return_value = SimpleNamespace(state=state) if state else None
    with pytest.raises(HomeAssistantError, match="Entity access is denied"):
        TemplateFunction().validate_entity_ids(hass, ["sensor.hidden"], [])
    hass.states.get.assert_not_called()


@pytest.mark.parametrize("remove_owner", [False, True])
async def test_shared_alias_survives_either_sibling_removal(
    tmp_path, monkeypatch, remove_owner
):
    hass = HomeAssistant(str(tmp_path))
    manager = AgentManager(hass)
    monkeypatch.setattr(
        "homeassistant.components.conversation.get_agent_manager", lambda _: manager
    )
    entry = SimpleNamespace(
        entry_id="parent", domain=DOMAIN, subentries={"a": {}, "b": {}}
    )
    first, second = Mock(spec=ConversationEntity), Mock(spec=ConversationEntity)
    first.subentry = SimpleNamespace(subentry_id="a")
    second.subentry = SimpleNamespace(subentry_id="b")
    register_legacy_agent(hass, entry, first)
    register_legacy_agent(hass, entry, second)
    assert manager.async_get_agent("parent") is second
    register_legacy_agent(hass, entry, first)
    assert manager.async_get_agent("parent") is second
    removed, remaining = (second, first) if remove_owner else (first, second)
    unregister_legacy_agent(hass, entry, removed)
    assert manager.async_get_agent("parent") is remaining
    unregister_legacy_agent(hass, entry, remaining)
    assert "parent" not in manager._agents


async def test_disabled_quiet_sensor_stays_absent_and_can_be_reenabled(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    await initialize_config_entries(hass)
    dr.async_setup(hass)
    await dr.async_load(hass)
    registry = er.async_get(hass)
    await registry.async_load()
    manager = QuietHoursManager(hass)
    manager._publish_state(None)
    entity_id = manager._registered_state_entity_id
    registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    manager._publish_state(None)
    assert hass.states.get(entity_id) is None
    manager._publish_state(None)
    assert hass.states.get(entity_id) is None
    registry.async_update_entity(entity_id, disabled_by=None)
    manager._publish_state(None)
    assert hass.states.get(entity_id).state == "off"
    await hass.async_stop(force=True)


def test_quiet_publication_waits_for_registry_storage(hass, monkeypatch):
    manager = QuietHoursManager(hass)
    monkeypatch.setattr(manager, "_state_entity_id", lambda: "binary_sensor.quiet")
    registry = SimpleNamespace(async_get=Mock(side_effect=AttributeError(name="_entities_data")))
    monkeypatch.setattr(er, "async_get", lambda _: registry)
    manager._publish_state(None)
    hass.states.async_set.assert_not_called()


@pytest.mark.parametrize("serialized", [False, True])
async def test_migration_review_targets_static_aliases_and_server_identity(monkeypatch, serialized):
    import asyncio
    import yaml
    from homeassistant.components import assist_pipeline
    from homeassistant.config_entries import ConfigEntry
    from custom_components.extended_openai_conversation_responses import migration_repairs as mr

    ref = {"type":"ha_llm", "api_id":"mcp-kitchen", "source_id":mr._SOURCE + ":old", "tool_name":"lights"}
    child = SimpleNamespace(title="Kitchen", subentry_type="conversation", data={"functions":[{"function":ref}]})
    entry = Mock(spec=ConfigEntry, entry_id="shared", title="House", subentries={"a":child,"b":child})
    if serialized:
        child.data["functions"] = yaml.safe_dump(child.data["functions"])
        entry.subentries["broken"] = SimpleNamespace(
            title="Another", subentry_type="conversation", data={"functions": "[invalid"}
        )
    automation = SimpleNamespace(entity_id="automation.notify",raw_config={"actions":[{"data":{"agent_id":"shared","text":"private"}}]})
    hass = SimpleNamespace(config=SimpleNamespace(components={"assist_pipeline"}), data={"automation":SimpleNamespace(entities=[automation])},
        config_entries=SimpleNamespace(async_get_entry=lambda key:None))
    hass.async_add_executor_job = asyncio.to_thread
    pipelines = [SimpleNamespace(name="Hall",conversation_engine="shared"), SimpleNamespace(name="Other",conversation_engine="conversation.example")]
    monkeypatch.setattr(assist_pipeline,"async_get_pipelines",lambda hass:pipelines)
    issues = {}
    def create_issue(hass, domain, key, **kwargs):
        if hasattr(mr.ir.IssueRegistry, "async_is_hidden"):
            assert kwargs["config_entry_id"] == entry.entry_id
        issues[key] = kwargs["translation_placeholders"]

    monkeypatch.setattr(mr.ir, "async_create_issue", create_issue)
    monkeypatch.setattr(mr.ir, "async_delete_issue", lambda h,d,key:issues.pop(key,None))
    await mr.async_review_references(hass,entry)
    assert issues["shared_assistant_shared"]["items"] == "Hall, automation.notify"
    assert issues["reselect_mcp_shared"]["items"] == "Kitchen / lights"
    assert "private" not in repr(issues)
    second = {**ref, "tool_name": "curtains"}
    child.data["functions"] = yaml.safe_dump([{"function": ref}, {"function": second}])
    await mr.async_review_references(hass, entry)
    assert issues["reselect_mcp_shared"]["items"] == "Kitchen / curtains, Kitchen / lights"
    child.data["functions"] = yaml.safe_dump([{"function": second}])
    await mr.async_review_references(hass, entry)
    assert issues["reselect_mcp_shared"]["items"] == "Kitchen / curtains"
    cyclic = {}
    cyclic["alias"] = cyclic
    assert not mr._references(cyclic, "shared")
    pipelines.clear()
    automation.raw_config = {"agent_id":"conversation.kitchen"}
    hass.config_entries.async_get_entry = lambda key:SimpleNamespace(domain="mcp",data={"slug":"kitchen"})
    await mr.async_review_references(hass,entry)
    assert issues == {}


async def test_migration_review_discards_stale_yaml():
    from custom_components.extended_openai_conversation_responses import migration_repairs as mr

    child = SimpleNamespace(data={"functions": "[]"})
    entry = SimpleNamespace(subentries={"a": child})

    async def replace_while_decoding(decode, documents):
        child.data = {"functions": "- function: {type: native}"}
        return decode(documents)

    hass = SimpleNamespace(async_add_executor_job=replace_while_decoding)
    assert await mr.replaced_tools(hass, entry) is None
