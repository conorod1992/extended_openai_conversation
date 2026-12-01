"""Real-HA coverage for successful backup restore refreshing live runtime state."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses.private_backup import encode_document
from custom_components.extended_openai_conversation_responses import (
    backup,
    management_ui,
    transfer,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_CONTINUITY,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_MODE,
    CONF_TEMPORARY_MEMORY,
    CONVERSATION_CONTINUITY_USER,
    MEMORY_MODE_MANUAL,
    TEMPORARY_MEMORY_BALANCED,
    SUBSYSTEM_STATUS_KEY,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    async_get_archive,
)
from custom_components.extended_openai_conversation_responses.knowledge import (
    async_get_knowledge,
)
from custom_components.extended_openai_conversation_responses.memory import async_get_memory
from custom_components.extended_openai_conversation_responses.scope import user_scope
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    async_get_temporary_memory,
)
from custom_components.extended_openai_conversation_responses.usage import (
    async_get_durable_usage,
)
from custom_components.extended_openai_conversation_responses import usage as usage_module
from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockUser
from tests.test_usage import _coverage_request, _coverage_run
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_knowledge_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
)
from tests_real_ha.test_provider_wire_e2e import _install_wire, _speech

_USER_ID = "live-restore-user"
_OWNER_SCOPE = f"user:{_USER_ID}"
_TARGET_MEMORY = "Restored persistent marker is delta-saffron."
_CURRENT_MEMORY = "Current persistent marker is stale-violet."
_TARGET_TEMPORARY = "Restored temporary marker is glacier-mint."
_CURRENT_TEMPORARY = "Current temporary marker is stale-copper."
_TARGET_KNOWLEDGE = "restored-orbit-cobalt"
_CURRENT_KNOWLEDGE = "stale-orbit-amber"
_SEARCH_CALL_ID = "call-restored-knowledge-search"


async def test_selective_archive_restore_reconciles_verified_live_health(hass):
    entry = _make_entry(
        "Archive health after restore", include_ai_task=False,
        conversation_options={CONF_ARCHIVE_ENABLED: True, CONF_MEMORY_MODE: MEMORY_MODE_MANUAL},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None and agent._archive.read_available
    subentry = agent.subentry
    key = (entry.entry_id, subentry.subentry_id)
    archive = agent._archive
    agent._set_subsystem_status("archive", True, OSError("old Archive write failed"))
    agent._set_subsystem_status("persistent_memory", True, RuntimeError("unrelated failure"))
    unrelated = dict(hass.data[SUBSYSTEM_STATUS_KEY][key]["persistent_memory"])
    incoming = await transfer.async_collect_transfer_snapshot(
        hass, entry, subentry, sections=[transfer.SECTION_CONVERSATION_ARCHIVE]
    )

    assert (await transfer.async_restore_transfer(hass, entry, subentry, incoming))["status"] == "restored"
    assert agent._archive is archive and archive.read_available
    statuses = hass.data[SUBSYSTEM_STATUS_KEY][key]
    assert statuses["archive"] == {"configured": True, "status": "healthy"}
    assert statuses["persistent_memory"] == unrelated


@pytest.mark.parametrize(
    "include_config,include_archive", [(True, False), (True, True), (False, True)]
)
async def test_shorter_archive_retention_requires_selecting_the_archive(
    hass, include_config, include_archive
):
    entry = _make_entry(
        "Archive retention restore",
        include_ai_task=False,
        conversation_options={
            CONF_ARCHIVE_ENABLED: True,
            CONF_ARCHIVE_RETENTION_DAYS: 90 if include_config else 7,
        },
    )
    await _setup_entry(hass, entry)
    subentry = next(iter(entry.subentries.values()))
    archive = await async_get_archive(hass, entry.entry_id, subentry.subentry_id)
    session = await archive.async_begin_session(
        "session",
        user_scope(_USER_ID, source="authenticated_user"),
        "chat",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    turn = await archive.async_record_turn(
        session.session_id,
        run_id=None,
        user_text="Previous transcript",
        assistant_text="Archived reply",
        successful=True,
    )
    timestamp = (dt_util.utcnow() - timedelta(days=20)).isoformat()
    await archive.async_replace_backup(
        [
            replace(
                session,
                started_at=timestamp,
                last_message_at=timestamp,
                last_activity_at=timestamp,
                turn_count=1,
                title="Previous transcript",
            )
        ],
        [replace(turn, timestamp=timestamp)],
    )
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    snapshot["agent"]["config"][CONF_ARCHIVE_RETENTION_DAYS] = (
        7 if include_config else 90
    )
    document = backup.finalize_backup_snapshot(snapshot)["document"]
    sections = [transfer.SECTION_CONFIGURATION] if include_config else []
    if include_archive:
        sections.append(transfer.SECTION_CONVERSATION_ARCHIVE)
    result = await transfer.async_restore_transfer(
        hass, entry, subentry, document, sections=sections
    )
    assert result["status"] == "restored"
    saved = entry.subentries[subentry.subentry_id].data
    assert saved[CONF_ARCHIVE_RETENTION_DAYS] == (7 if include_archive else 90)
    archive = await async_get_archive(hass, entry.entry_id, subentry.subentry_id)
    assert len((await archive.async_backup_data())["turns"]) == (
        0 if include_archive else 1
    )
    results = await archive.async_search(_OWNER_SCOPE, "Previous transcript")
    assert bool(results["results"]) is not include_archive


@pytest.mark.parametrize("selection", ["usage", "both", "configuration", "full_backup"])
async def test_usage_restore_projects_retention_and_keeps_aggregate_totals(
    hass, selection, monkeypatch
):
    request_days, run_days = "usage_request_retention_days", "usage_run_retention_days"
    entry = _make_entry(
        "Usage retention restore",
        include_ai_task=False,
        conversation_options={request_days: 0, run_days: 30},
    )
    await _setup_entry(hass, entry)
    subentry = next(iter(entry.subentries.values()))
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    original = snapshot["usage"]
    now = dt_util.utcnow().isoformat()
    original["requests"] = [_coverage_request(timestamp=now)]
    original["runs"] = [_coverage_run(started_at=now, completed_at=now)]
    original["totals"]["api_request_count"] = 1
    snapshot["agent"]["config"].update({request_days: 30, run_days: 0})
    usage = await async_get_durable_usage(hass, entry.entry_id, subentry.subentry_id)
    async with usage.async_run():
        await usage.async_record_request(successful=True, usage=None)
    before = await usage.async_backup_data()
    original["daily"] = before["daily"]
    document = backup.finalize_backup_snapshot(snapshot)["document"]
    if selection == "full_backup":
        prune = AsyncMock()
        monkeypatch.setattr(usage_module, "async_apply_usage_retention", prune)
        result = await management_ui.async_management_command(
            hass,
            _USER_ID,
            True,
            {
                "entry_id": entry.entry_id,
                "subentry_id": subentry.subentry_id,
                "section": "backup",
                "action": "restore",
                "document": document,
                "confirm": True,
            },
        )
        assert result["status"] == "restored"
        prune.assert_not_awaited()
    else:
        sections = []
        if selection != "configuration":
            sections.append(transfer.SECTION_USAGE)
        if selection != "usage":
            sections.append(transfer.SECTION_CONFIGURATION)
        result = await transfer.async_restore_transfer(
            hass, entry, subentry, document, sections=sections, confirm_retention=True
        )
    actual_usage = await async_get_durable_usage(
        hass, entry.entry_id, subentry.subentry_id
    )
    actual = await actual_usage.async_backup_data()
    if selection == "full_backup":
        assert len(actual["requests"]) == 1
        assert actual["runs"] == []
    else:
        projected = result["transfer"]
        assert projected["usage_requests"] == len(actual["requests"])
        assert projected["usage_runs"] == len(actual["runs"])
    if selection == "usage":
        assert projected["usage_retention"] == {
            "expired_requests": 1,
            "expired_runs": 0,
        }
    if selection == "both":
        assert projected["usage_retention"] == {
            "expired_requests": 0,
            "expired_runs": 1,
        }
    if selection == "configuration":
        assert projected["usage_retention"] == {
            "expired_requests": 0,
            "expired_runs": 1,
        }
    assert (
        actual["totals"]["api_request_count"]
        == before["totals"]["api_request_count"]
        == 1
    )
    assert actual["daily"] == before["daily"]


async def test_configuration_restore_prunes_unloaded_volatile_usage(hass, monkeypatch):
    days = {"usage_request_retention_days": 30, "usage_run_retention_days": 30}
    entry = _make_entry("Fallback retention restore", include_ai_task=False, conversation_options=days)
    await _setup_entry(hass, entry)
    subentry = next(iter(entry.subentries.values()))
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    snapshot["agent"]["config"].update(dict.fromkeys(days, 0))
    assert await hass.config_entries.async_unload(entry.entry_id)

    async def unavailable(*_):
        raise OSError("Usage storage temporarily unavailable")

    with monkeypatch.context() as scoped:
        scoped.setattr(usage_module, "async_get_durable_usage", unavailable)
        fallback = await usage_module.async_get_usage(hass, entry.entry_id, subentry.subentry_id)
    async with fallback.async_run():
        await fallback.async_record_request(
            successful=True, usage=usage_module.RequestUsage(total_tokens=23)
        )
    runs = fallback.recent_runs()["runs"]
    assert len(runs) == 1
    run_id = runs[0]["run_id"]
    assert len(fallback.requests_for_run(run_id)["requests"]) == 1
    totals, daily = fallback.as_dict(), fallback.today_summary()

    result = await transfer.async_restore_transfer(
        hass, entry, subentry, backup.finalize_backup_snapshot(snapshot)["document"],
        sections=[transfer.SECTION_CONFIGURATION], confirm_retention=True,
    )
    assert result["status"] == "restored"
    effective = await usage_module.async_get_usage(hass, entry.entry_id, subentry.subentry_id)
    assert effective is fallback
    assert effective.recent_runs()["runs"] == []
    assert effective.requests_for_run(run_id)["requests"] == []
    assert effective.as_dict() == totals
    assert effective.today_summary() == daily


def _system_prompt(body: dict[str, Any]) -> str:
    """Return the SDK-serialized system prompt from one Chat Completions request."""
    message = next(item for item in body["messages"] if item.get("role") == "system")
    return str(message["content"])


def _knowledge_tool_result(body: dict[str, Any]) -> dict[str, Any]:
    """Decode the production Knowledge tool result from one provider request."""
    message = next(
        item
        for item in body["messages"]
        if item.get("role") == "tool"
        and item.get("tool_call_id") == _SEARCH_CALL_ID
    )
    outer = json.loads(message["content"])
    return json.loads(outer["result"])


async def _say(
    hass: HomeAssistant,
    agent: Any,
    text: str,
) -> conversation.ConversationResult:
    """Enter through Home Assistant's public Conversation API as the test user."""
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=None,
        context=Context(user_id=_USER_ID),
        language="en",
        agent_id=agent.entry.entry_id,
    )


@pytest.mark.asyncio
async def test_successful_loaded_restore_refreshes_live_subsystem_objects_and_turns(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful restore is immediately effective in the loaded conversation runtime."""
    MockUser(id=_USER_ID, name="Live Restore User").add_to_hass(hass)

    entry = _make_entry(
        "Live Backup Restore Runtime",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_USER,
            CONF_MEMORY_MODE: MEMORY_MODE_MANUAL,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
            CONF_KNOWLEDGE_ENABLED: True,
        },
    )
    await _setup_entry(hass, entry)
    agent_before = conversation.async_get_agent(hass, entry.entry_id)
    assert agent_before is not None
    subentry = agent_before.subentry

    memory = await async_get_memory(hass, entry.entry_id, subentry.subentry_id)
    temporary = await async_get_temporary_memory(
        hass, entry.entry_id, subentry.subentry_id
    )
    knowledge = await async_get_knowledge(hass, entry.entry_id, subentry.subentry_id)

    assert agent_before._memory is memory
    assert agent_before._temporary_memory is temporary
    assert agent_before._knowledge is knowledge

    target_memory = await memory.async_add(
        _OWNER_SCOPE,
        _TARGET_MEMORY,
        "acceptance",
        "explicit",
    )
    target_memory_id = target_memory["memory"]["memory_id"]

    target_temporary = await temporary.async_add(
        _OWNER_SCOPE,
        _TARGET_TEMPORARY,
        (dt_util.utcnow() + timedelta(hours=4)).isoformat(),
        "acceptance",
        owner_scope_id=_OWNER_SCOPE,
    )
    target_temporary_id = target_temporary["memory"]["memory_id"]

    target_knowledge = await knowledge.async_create(
        "Restored runtime handbook",
        "Reference containing the restored runtime marker.",
        f"The restored runtime knowledge marker is {_TARGET_KNOWLEDGE}.",
    )

    # Capture the complete desired state while the entry and conversation entity are
    # genuinely loaded. The restore later has to make this snapshot effective in the
    # active runtime, not merely write equivalent bytes to Home Assistant storage.
    target_snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)

    assert await memory.async_delete(_OWNER_SCOPE, [target_memory_id]) == 1
    current_memory = await memory.async_add(
        _OWNER_SCOPE,
        _CURRENT_MEMORY,
        "acceptance",
        "explicit",
    )
    current_memory_id = current_memory["memory"]["memory_id"]

    assert await temporary.async_delete(
        _OWNER_SCOPE,
        [target_temporary_id],
        owner_scope_id=_OWNER_SCOPE,
    ) == 1
    current_temporary = await temporary.async_add(
        _OWNER_SCOPE,
        _CURRENT_TEMPORARY,
        (dt_util.utcnow() + timedelta(hours=4)).isoformat(),
        "acceptance",
        owner_scope_id=_OWNER_SCOPE,
    )
    current_temporary_id = current_temporary["memory"]["memory_id"]

    assert await knowledge.async_delete(target_knowledge.source_id)
    current_knowledge = await knowledge.async_create(
        "Current stale runtime handbook",
        "Reference that must disappear after restore.",
        f"The pre-restore runtime marker is {_CURRENT_KNOWLEDGE}.",
    )

    assert [item.memory_id for item in await memory.async_list(_OWNER_SCOPE)] == [
        current_memory_id
    ]
    assert [
        item.memory_id
        for item in await temporary.async_active(
            _OWNER_SCOPE, owner_scope_id=_OWNER_SCOPE
        )
    ] == [current_temporary_id]
    assert (await knowledge.async_search(_CURRENT_KNOWLEDGE))[0].source_id == (
        current_knowledge.source_id
    )

    restored = await backup.async_restore_backup(hass, entry, subentry, encode_document(target_snapshot))
    assert restored["status"] == "restored"
    await hass.async_block_till_done()

    # A restore may keep the exact conversation entity or cause Home Assistant to
    # recreate it as configuration persistence settles. Either outcome is valid; the
    # currently registered entity must point at the canonical restored managers.
    live_agent = conversation.async_get_agent(hass, entry.entry_id)
    assert live_agent is not None
    live_memory = await async_get_memory(
        hass, entry.entry_id, live_agent.subentry.subentry_id
    )
    live_temporary = await async_get_temporary_memory(
        hass, entry.entry_id, live_agent.subentry.subentry_id
    )
    live_knowledge = await async_get_knowledge(
        hass, entry.entry_id, live_agent.subentry.subentry_id
    )

    assert live_agent._memory is live_memory
    assert live_agent._temporary_memory is live_temporary
    assert live_agent._knowledge is live_knowledge

    memories = await live_agent._memory.async_list(_OWNER_SCOPE)
    assert [(item.memory_id, item.content) for item in memories] == [
        (target_memory_id, _TARGET_MEMORY)
    ]
    assert all(item.memory_id != current_memory_id for item in memories)

    temporary_records = await live_agent._temporary_memory.async_active(
        _OWNER_SCOPE, owner_scope_id=_OWNER_SCOPE
    )
    assert [(item.memory_id, item.content) for item in temporary_records] == [
        (target_temporary_id, _TARGET_TEMPORARY)
    ]
    assert all(item.memory_id != current_temporary_id for item in temporary_records)

    knowledge_results = await live_agent._knowledge.async_search(_TARGET_KNOWLEDGE)
    assert len(knowledge_results) == 1
    assert knowledge_results[0].source_id == target_knowledge.source_id
    assert _TARGET_KNOWLEDGE in knowledge_results[0].excerpt
    with pytest.raises(ValueError):
        await live_agent._knowledge.async_get(current_knowledge.source_id)
    # Compound components can legitimately match the restored source via "orbit".
    old_query_results = await live_agent._knowledge.async_search(_CURRENT_KNOWLEDGE)
    assert all(
        item.source_id != current_knowledge.source_id
        and _CURRENT_KNOWLEDGE not in item.excerpt
        for item in old_query_results
    )

    # Finally exercise the restored objects through the actual loaded conversation
    # entity. Temporary Memory must already be injected into the next provider prompt,
    # and Knowledge must answer through the model-facing production tool immediately.
    wire = _install_wire(
        monkeypatch,
        live_agent,
        [
            _chat_sse_tool_call(
                _SEARCH_CALL_ID,
                "knowledge_search",
                {"query": "restored runtime knowledge marker", "limit": 5},
            ),
            _chat_sse_text(
                f"The restored knowledge marker is {_TARGET_KNOWLEDGE}."
            ),
        ],
    )

    result = await _say(
        hass,
        live_agent,
        "What is the restored runtime knowledge marker?",
    )

    assert _speech(result) == f"The restored knowledge marker is {_TARGET_KNOWLEDGE}."
    assert len(wire.requests) == 2

    first_body = wire.requests[0]["body"]
    prompt = _system_prompt(first_body)
    assert _TARGET_TEMPORARY in prompt
    assert _CURRENT_TEMPORARY not in prompt

    tool_result = _knowledge_tool_result(wire.requests[1]["body"])
    assert len(tool_result["results"]) == 1
    assert tool_result["results"][0]["source_id"] == target_knowledge.source_id
    assert _TARGET_KNOWLEDGE in tool_result["results"][0]["excerpt"]
    assert _CURRENT_KNOWLEDGE not in json.dumps(tool_result, ensure_ascii=False)

    # No restart/reload is performed by the test itself. At this point both direct
    # runtime access and a public Conversation turn agree on the restored state.
    assert live_agent.entry.state.name == "LOADED"
