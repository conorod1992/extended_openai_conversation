"""Real HA Assist coverage for Voice Identity source precedence."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import (
    conversation as extended_conversation,
)
from custom_components.extended_openai_conversation_responses.agent_config import AgentConfigError
from custom_components.extended_openai_conversation_responses.voice_identity_runtime import async_validate_voice_identity_changes
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_MODE_ENABLED,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    VOICE_POLICY_DEVICE_MAPPING,
    VOICE_POLICY_SHARED,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    async_get_archive,
)
from homeassistant.components import conversation
from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
from homeassistant.components.assist_pipeline.pipeline import (
    PipelineEvent,
    PipelineEventType,
    PipelineInput,
    PipelineRun,
    PipelineStage,
    async_get_pipeline,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from tests_real_ha.chat_sessions import async_get_chat_session
from tests_real_ha.test_acceptance_lifecycle import (
    _conversation_subentry,
    _make_entry,
    _setup_entry,
)
from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _install_wire

_DEVICE_ID = "voice-identity-device"
_SATELLITE_ID = "assist_satellite.voice_identity_kitchen"
_DEVICE_USER_ID = "voice-device-user"
_SATELLITE_USER_ID = "voice-satellite-user"
_CONVERSATION_ID = "assist-voice-identity-both-origins"
_RESPONSE_TEXT = "Voice identity precedence accepted."


async def test_real_registry_blocks_conflicts_and_reactivation_but_allows_conversion(hass):
    user = _add_user(hass, _DEVICE_USER_ID, "Device User")
    entry, _ = await _agent(hass, user, user)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "voice-device")}
    ).id
    satellite = er.async_get(hass).async_get_or_create(
        "assist_satellite", "test", "voice-owner", device_id=device
    ).entity_id
    assignments = CONF_VOICE_DEVICE_MAPPINGS
    before = {assignments: {satellite: user.id, device: "unretained"}}
    await async_validate_voice_identity_changes(hass, before, {**before, CONF_VOICE_SCOPE_POLICY: "unretained"})
    with pytest.raises(AgentConfigError, match="re-enable"):
        await async_validate_voice_identity_changes(hass, before, {assignments: {satellite: user.id}})
    with pytest.raises(AgentConfigError, match="conflicting"):
        await async_validate_voice_identity_changes(
            hass, before, {assignments: {satellite: user.id, device: "shared"}}
        )
    await async_validate_voice_identity_changes(hass, before, {assignments: {device: f"user:{user.id}"}})


def _add_user(hass: HomeAssistant, user_id: str, name: str) -> MockUser:
    user = MockUser(id=user_id, name=name)
    user.add_to_hass(hass)
    return user


async def _agent(hass: HomeAssistant, device_user: MockUser, satellite_user: MockUser):
    entry = _make_entry(
        "Assist Voice Identity",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [],
            CONF_ARCHIVE_ENABLED: True,
            CONF_GUEST_MODE_ENABLED: False,
            CONF_VOICE_SCOPE_POLICY: VOICE_POLICY_DEVICE_MAPPING,
            CONF_VOICE_UNMAPPED_POLICY: VOICE_POLICY_SHARED,
            CONF_VOICE_DEVICE_MAPPINGS: {
                _DEVICE_ID: device_user.id,
                _SATELLITE_ID: satellite_user.id,
            },
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    return entry, agent


async def _run_genuine_assist(
    hass: HomeAssistant, *, pipeline_id: str
) -> list[PipelineEvent]:
    assert await async_setup_component(hass, "assist_pipeline", {})
    events: list[PipelineEvent] = []
    with async_get_chat_session(hass, _CONVERSATION_ID) as session:
        pipeline_input = PipelineInput(
            intent_input="Which Voice Identity owns this Assist turn?",
            session=session,
            device_id=_DEVICE_ID,
            satellite_id=_SATELLITE_ID,
            run=PipelineRun(
                hass,
                context=Context(),
                pipeline=async_get_pipeline(hass, pipeline_id=pipeline_id),
                start_stage=PipelineStage.INTENT,
                end_stage=PipelineStage.INTENT,
                event_callback=events.append,
            ),
        )
        # Explicit validation works before and after HA added execute(validate=...).
        await pipeline_input.validate()
        await pipeline_input.execute()
    return events


def _event(events: list[PipelineEvent], event_type: PipelineEventType) -> PipelineEvent:
    matches = [event for event in events if event.type == event_type]
    assert len(matches) == 1
    return matches[0]


@pytest.mark.parametrize("lookup_failure", [False, True])
async def test_genuine_assist_prefers_registry_device_voice_identity_when_both_ids_exist(
    hass: HomeAssistant,
    monkeypatch: Any,
    lookup_failure: bool,
) -> None:
    """Prefer the HA registry device when Assist supplies both source identifiers."""
    device_user = _add_user(hass, _DEVICE_USER_ID, "Device User")
    satellite_user = _add_user(hass, _SATELLITE_USER_ID, "Satellite User")
    entry, agent = await _agent(hass, device_user, satellite_user)

    mappings = agent.subentry.data[CONF_VOICE_DEVICE_MAPPINGS]
    assert mappings[_DEVICE_ID] == device_user.id
    assert mappings[_SATELLITE_ID] == satellite_user.id

    if lookup_failure:
        original_lookup = hass.auth.async_get_user

        async def fail_configured_lookup(user_id: str):
            if user_id == device_user.id:
                raise OSError("Temporary authentication store failure")
            return await original_lookup(user_id)

        monkeypatch.setattr(hass.auth, "async_get_user", fail_configured_lookup)

    delivered_identities: list[tuple[str | None, str | None]] = []
    original_process = agent.async_process

    async def capture_input(user_input: Any):
        delivered_identities.append((user_input.device_id, user_input.satellite_id))
        return await original_process(user_input)

    monkeypatch.setattr(agent, "async_process", capture_input)

    resolved_scopes: list[tuple[str | None, Any]] = []
    original_resolve_data_scope = extended_conversation.resolve_data_scope

    def capture_resolved_scope(context: Any, options: Any):
        scope = original_resolve_data_scope(context, options)
        resolved_scopes.append((getattr(context, "device_id", None), scope))
        return scope

    monkeypatch.setattr(
        extended_conversation, "resolve_data_scope", capture_resolved_scope
    )

    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(_RESPONSE_TEXT)])
    events = await _run_genuine_assist(hass, pipeline_id=agent.entity_id)

    assert events[0].type == PipelineEventType.RUN_START
    assert events[-1].type == PipelineEventType.RUN_END
    intent_start = _event(events, PipelineEventType.INTENT_START)
    assert intent_start.data is not None
    assert intent_start.data["device_id"] == _DEVICE_ID
    assert intent_start.data["satellite_id"] == _SATELLITE_ID

    intent_end = _event(events, PipelineEventType.INTENT_END)
    assert intent_end.data is not None
    assert (
        intent_end.data["intent_output"]["response"]["speech"]["plain"]["speech"]
        == _RESPONSE_TEXT
    )

    # HA genuinely delivers both identifiers to the custom conversation agent.
    assert delivered_identities == [(_DEVICE_ID, _SATELLITE_ID)]

    # Voice Identity intentionally normalizes a dual-origin Assist request to HA's
    # device-registry ID. The Assist satellite entity ID is a fallback only when no
    # registry device ID exists.
    assert len(resolved_scopes) == 1
    resolved_source_id, resolved_scope = resolved_scopes[0]
    assert resolved_source_id == _DEVICE_ID
    if lookup_failure:
        assert resolved_scope.scope_type == "unretained"
        subentry = _conversation_subentry(entry)
        archive = await async_get_archive(hass, entry.entry_id, subentry.subentry_id)
        for owner in (f"user:{device_user.id}", f"user:{satellite_user.id}", "shared:household"):
            assert (await archive.async_list_sessions(owner))["sessions"] == []
        assert len(wire.requests) == 1
        return
    assert resolved_scope.scope_id == f"user:{device_user.id}"
    assert resolved_scope.scope_type == "user"
    assert resolved_scope.source == "device_mapping"
    assert resolved_scope.device_id == _DEVICE_ID

    subentry = _conversation_subentry(entry)
    archive = await async_get_archive(hass, entry.entry_id, subentry.subentry_id)
    device_sessions = await archive.async_list_sessions(f"user:{device_user.id}")
    satellite_sessions = await archive.async_list_sessions(f"user:{satellite_user.id}")

    assert len(device_sessions["sessions"]) == 1
    assert satellite_sessions["sessions"] == []
    session = device_sessions["sessions"][0]
    assert session["scope_id"] == f"user:{device_user.id}"
    assert session["scope_type"] == "user"
    assert session["scope_source"] == "device_mapping"
    assert session["source_device_id"] == _DEVICE_ID
    assert (
        session["home_assistant_conversation_id"]
        == intent_end.data["intent_output"]["conversation_id"]
    )
    delivered_id = intent_end.data["intent_output"]["conversation_id"]
    assert delivered_id in hass.data[DATA_CHAT_LOGS]
    assert hass.data[DATA_CHAT_LOGS][delivered_id].content[-1].content == _RESPONSE_TEXT
    assert session["turn_count"] == 1
    assert session["retention_state"] == "retained"

    assert len(wire.requests) == 1
    assert wire.requests[0]["path"] == "/v1/chat/completions"
    assert wire.requests[0]["body"]["stream"] is True
