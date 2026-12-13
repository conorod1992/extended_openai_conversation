"""Save and effective preview use the same authoritative model/template contract."""

import json

import pytest

from custom_components.extended_openai_conversation_responses.agent_config import (
    AgentConfigError,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
)
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.test_cross_feature_acceptance import _agent
from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _install_wire


async def test_permission_recovery_read_supplies_disabled_defaults(hass, hass_admin_user):
    """A full read must cover submitted grants even if the save never arrived."""
    agent = await _agent(hass)
    snapshot = await async_management_command(
        hass,
        hass_admin_user.id,
        True,
        {
            "section": "configuration", "action": "get",
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
        },
    )
    assert snapshot["config"]["camera_inspection"] is False
    assert snapshot["config"]["shortcut_creation"] == "off"
    assert snapshot["config"]["shortcut_creation_mode"] == "disabled"
    assert snapshot["config"]["repeat_last_response"] is True
    assert snapshot["config"]["shortcut_creators"] == []
    assert snapshot["config"]["shortcut_creation_in_guest_mode"] is False


async def test_camera_and_shortcut_preview_matches_the_signed_in_first_request(
    hass, monkeypatch, hass_admin_user,
):
    from custom_components.extended_openai_conversation_responses import management_request_preview as preview
    from custom_components.extended_openai_conversation_responses.camera_inspection import CAMERA_TOOL
    from custom_components.extended_openai_conversation_responses.simple_request_rules import RULE_SUGGESTION, SHORTCUT_TOOL_NAME
    from homeassistant.components import camera
    from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
    from homeassistant.setup import async_setup_component
    from tests_real_ha.test_provider_wire_e2e import _agent as provider_agent, _responses_sse_text
    from tests_real_ha.test_user_permission_acceptance import _restricted_user, _say_as_user

    fetches = []

    class Still(camera.Camera):
        _attr_should_poll = False
        _attr_name = "Synthetic preview"
        _attr_unique_id = "synthetic-preview"

        async def async_camera_image(self, width=None, height=None):
            fetches.append(1)
            return b""

    restricted = _restricted_user()
    restricted.add_to_hass(hass)
    agent = await provider_agent(
        hass, "responses", model="gpt-6.1-terra", camera_inspection=True,
        shortcut_creation="admins",
    )
    assert await async_setup_component(hass, "camera", {})
    cam = Still()
    await hass.data[camera.DATA_COMPONENT].async_add_entities([cam])
    await hass.async_block_till_done()
    async_expose_entity(hass, "conversation", cam.entity_id, True)
    await hass.async_block_till_done()
    wire = _install_wire(monkeypatch, agent, [_responses_sse_text("Hello.")])
    revision = agent._request_rules.revision()

    async def command(action, **extra):
        return await async_management_command(
            hass, hass_admin_user.id, True,
            {"section": "configuration", "action": action,
             "entry_id": agent.entry.entry_id, "subentry_id": agent.subentry.subentry_id, **extra},
        )

    def tools(result):
        return [
            tool for section in result["sections"]
            if section["key"] in {"integration_tools", "function_tools", "provider_tools", "function_group_loader"}
            for tool in json.loads(section["content"])
        ]

    draft = (await command("get"))["config"]
    assert draft["shortcut_creation_mode"] == "on_request"
    request = await command("request_preview", config=draft)
    offered = tools(request)
    proactive = await command(
        "request_preview", config=draft | {"shortcut_creation_mode": "proactive"}
    )
    assert tools(proactive) == offered
    assert proactive["prompt"].count(RULE_SUGGESTION) == 1
    assert RULE_SUGGESTION not in request["prompt"]
    blocked = await command(
        "request_preview",
        config=draft | {"shortcut_creation_mode": "proactive", "max_function_calls_per_conversation": 0},
    )
    assert RULE_SUGGESTION not in blocked["prompt"]
    disabled = await command(
        "request_preview", config=draft | {"shortcut_creation_mode": "disabled"}
    )
    assert RULE_SUGGESTION not in disabled["prompt"]
    assert SHORTCUT_TOOL_NAME not in str(tools(disabled))
    names = {tool.get("name") for tool in offered}
    assert {CAMERA_TOOL, SHORTCUT_TOOL_NAME} <= names
    assert cam.entity_id in str(offered)

    # A configured function with the same name must not acquire the built-in
    # camera tool's parameters or cause the preview to fetch a frame.
    custom = {
        "spec": {
            "name": CAMERA_TOOL,
            "description": "User-defined template",
            "parameters": {"type": "object", "properties": {}},
        },
        "function": {"type": "template", "value_template": "Example"},
    }
    collision = await command(
        "request_preview", config=draft | {"functions": [custom], "function_groups": []}
    )
    (selected,) = (tool for tool in tools(collision) if tool.get("name") == CAMERA_TOOL)
    assert selected["description"] == "User-defined template"
    assert cam.entity_id not in str(selected)
    assert any("configured function already uses" in note for note in collision["notes"])

    for updates in (
        {"camera_inspection": False},
        {"chat_model": "gpt-5-mini"},
        {"max_function_calls_per_conversation": 0},
    ):
        result = await command("request_preview", config=draft | updates)
        assert CAMERA_TOOL not in str(tools(result))
    result = await command("request_preview", config=draft | {"shortcut_creation": "off"})
    assert SHORTCUT_TOOL_NAME not in str(tools(result))
    for user_id in (restricted.id, ""):
        result = await preview.async_preview_effective_request(
            hass, agent.entry, agent.subentry, draft, user_id,
        )
        assert cam.entity_id not in str(result["sections"])
        assert SHORTCUT_TOOL_NAME not in str(tools(result))

    async def hide_camera(*_args):
        async_expose_entity(hass, "conversation", cam.entity_id, False)

    with monkeypatch.context() as patch:
        patch.setattr(preview, "async_prepare_exposed_entity_context", hide_camera)
        hidden = await command("request_preview", config=draft)
        assert cam.entity_id not in str(hidden["sections"])
    async_expose_entity(hass, "conversation", cam.entity_id, True)
    await hass.async_block_till_done()
    async def activate_guest(*_args):
        await agent._guest_mode.async_update_trusted(indefinite=True)

    with monkeypatch.context() as patch:
        patch.setattr(preview, "async_prepare_exposed_entity_context", activate_guest)
        with pytest.raises(HomeAssistantError, match="Refresh the preview"):
            await command("request_preview", config=draft)
    guest = await command("request_preview", config=draft)
    assert CAMERA_TOOL not in str(tools(guest))
    assert SHORTCUT_TOOL_NAME not in str(tools(guest))
    assert any("Camera inspection is unavailable" in note for note in guest["notes"])
    await agent._guest_mode.async_disable_trusted()
    assert not fetches and not wire.requests
    assert agent._request_rules.revision() == revision

    await _say_as_user(hass, agent, hass_admin_user, "Hello")
    assert len(wire.requests) == 1
    actual = wire.requests[0]["body"]["tools"]
    def key(tool):
        return tool.get("name", tool["type"])

    assert sorted(offered, key=key) == sorted(actual, key=key)
    assert not fetches and agent._request_rules.revision() == revision


async def test_full_editor_draft_model_switch_previews_and_sends_without_reasoning(
    hass, monkeypatch
):
    agent = await _agent(hass, reasoning_effort="minimal", chat_model="gpt-5-mini")
    owner = await hass.auth.async_create_user(
        "Configuration owner", group_ids=["system-admin"]
    )
    base = {
        "section": "configuration",
        "entry_id": agent.entry.entry_id,
        "subentry_id": agent.subentry.subentry_id,
    }

    async def command(action, **extra):
        return await async_management_command(
            hass, owner.id, True, {**base, "action": action, **extra}
        )

    snapshot = await command("get")
    draft = {
        **snapshot["config"],
        "chat_model": "gpt-4o",
        "api_mode": "chat_completions",
    }
    await command("update", config=draft, revision=snapshot["revision"])
    await hass.async_block_till_done()
    previous_agent = agent
    agent = conversation.async_get_agent(hass, agent.entry.entry_id)
    assert agent is not previous_agent
    assert "reasoning_effort" not in agent.subentry.data
    # The browser can still carry the old model's value even after a sparse Save.
    preview = await command("request_preview", config=draft)
    settings = json.loads(
        next(
            section["content"]
            for section in preview["sections"]
            if section["key"] == "request_settings"
        )
    )
    assert "reasoning_effort" not in settings
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Healthy")])
    result = await conversation.async_converse(
        hass=hass,
        text="Previewed model",
        conversation_id=None,
        context=Context(user_id=owner.id),
        language="en",
        agent_id=agent.entry.entry_id,
    )
    assert result.response.error_code is None
    assert "reasoning_effort" not in wire.requests[0]["body"]


async def test_invalid_system_prompt_save_is_rejected_without_changing_saved_data(hass):
    agent = await _agent(hass)
    owner = await hass.auth.async_create_user(
        "Prompt owner", group_ids=["system-admin"]
    )
    base = {
        "section": "configuration",
        "entry_id": agent.entry.entry_id,
        "subentry_id": agent.subentry.subentry_id,
    }
    snapshot = await async_management_command(
        hass, owner.id, True, {**base, "action": "get"}
    )
    original = dict(agent.subentry.data)
    with pytest.raises(AgentConfigError, match=r"prompt.*invalid template"):
        await async_management_command(
            hass,
            owner.id,
            True,
            {
                **base,
                "action": "update",
                "config": {"prompt": "{{ invalid"},
                "revision": snapshot["revision"],
            },
        )
    assert dict(agent.subentry.data) == original
    valid = "{% set names = states.light | map(attribute='name') | list %}{{ names | join(', ') }}"
    await async_management_command(
        hass,
        owner.id,
        True,
        {
            **base,
            "action": "update",
            "config": {"prompt": valid},
            "revision": snapshot["revision"],
        },
    )
    assert agent.subentry.data["prompt"] == valid
    await hass.async_block_till_done()
