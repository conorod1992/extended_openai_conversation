"""Memory provenance follows the actual prompt and current session owner."""

from __future__ import annotations

from datetime import datetime, timedelta
import json

import pytest

from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
)
from custom_components.extended_openai_conversation_responses.scope import (
    SHARED_HOUSEHOLD_SCOPE_ID as SHARED,
)
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _install_wire,
    _responses_sse_text,
    _speech,
)

pytestmark = pytest.mark.asyncio

QUESTION = "What is my observatory calibration marker?"
DEVICE = "synthetic-hall-satellite"
ANSWER = "Reply for the observatory."


async def make_agent(hass, mode="user", api="chat_completions", **options):
    return await _agent(
        hass,
        api,
        **{
            "memory_mode": "manual",
            "memory_auto_retrieve_limit": 5,
            "shared_memory_mode": "explicit",
            "temporary_memory": "balanced",
            "conversation_continuity": mode,
            "conversation_timeout_minutes": 15,
            **options,
        },
    )


async def ask(agent, user=None, conversation_id=None):
    result = await conversation.async_converse(
        hass=agent.hass,
        text=QUESTION,
        context=Context(user_id=user.id if user else None),
        conversation_id=conversation_id,
        language="en",
        agent_id=agent.entry.entry_id,
        device_id=DEVICE,
    )
    assert _speech(result) == ANSWER
    return result.conversation_id


async def fact(agent, owner, text="Observatory calibration marker is sapphire-pine"):
    _, record = await agent._memory.async_add_record(owner, text, "general", "explicit")
    return record


async def short(agent, scope):
    await agent._temporary_memory.async_add_owned(
        scope,
        "Temporary calibration marker is saffron-quartz",
        (dt_util.utcnow() + timedelta(hours=2)).isoformat(),
    )
    (item,) = await agent._temporary_memory.async_list_owned(scope)
    return item


async def explain(agent, user, item, kind="memory", *, admin=False, **fields):
    return await async_management_command(
        agent.hass,
        user.id,
        admin,
        {
            "section": "memories",
            "action": "explain",
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            "memory_id": item.memory_id,
            "scope_kind": kind,
            **fields,
        },
    )


@pytest.mark.parametrize("api", ["chat_completions", "responses"])
@pytest.mark.parametrize("mode", ["ha_default", "user", "device"])
async def test_explanation_agrees_with_actual_wire_without_revealing_data(
    hass, hass_admin_user, monkeypatch, mode, api
):
    alice = hass_admin_user
    bob = await hass.auth.async_create_user("Bob")
    agent = await make_agent(
        hass,
        mode,
        api,
        voice_scope_policy="device_mapping",
        voice_device_mappings={DEVICE: f"user:{bob.id}"},
    )
    personal = await fact(agent, alice.id)
    foreign = await fact(
        agent, bob.id, "Observatory calibration marker is forest-lilac"
    )
    shared = await fact(
        agent, SHARED, "Observatory calibration marker is shared-indigo"
    )
    other = await fact(agent, alice.id, "Carrots are orange")
    temporary = await short(agent, "user:" + alice.id)
    assert (await explain(agent, alice, personal))["session"] is None
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            (_chat_sse_text if api == "chat_completions" else _responses_sse_text)(
                ANSWER
            )
        ],
    )
    conversation_id = await ask(agent, alice)
    body = json.dumps(wire.requests[0]["body"])
    for item in (personal, shared, temporary):
        assert item.content in body
    for item in (foreign, other):
        assert item.content not in body
    for item, kind, expected in (
        (personal, "memory", "included"),
        (other, "memory", "absent"),
        (temporary, "temporary", "included"),
    ):
        report = await explain(agent, alice, item, kind)
        assert set(report) == {
            "available",
            "updated_at",
            "automatic_enabled",
            "repeat_enabled",
            "session",
        }
        assert (
            report["available"]
            and report["automatic_enabled"]
            and report["repeat_enabled"]
        )
        assert report["updated_at"] == item.updated_at
        session = report["session"]
        assert set(session) == {
            "identity",
            "mode",
            "at",
            "expires_at",
            "automatic",
            "shared_context",
        }
        assert session["identity"] == "authenticated_user"
        assert session["shared_context"] is True
        assert session["mode"] == mode and session["automatic"] == expected
        assert datetime.fromisoformat(session["at"]) < datetime.fromisoformat(
            session["expires_at"]
        )
        serialized = json.dumps(report)
        for marker in (
            alice.id,
            bob.id,
            DEVICE,
            conversation_id,
            QUESTION,
            ANSWER,
            agent.entry.entry_id,
            agent.subentry.subentry_id,
            personal.content,
            shared.content,
            temporary.content,
            personal.memory_id,
            temporary.memory_id,
        ):
            assert marker not in serialized
    assert (await explain(agent, alice, shared, admin=True, scope_id=SHARED))[
        "session"
    ] is None
    assert (
        await explain(agent, alice, foreign, admin=True, scope_id=f"user:{bob.id}")
    )["session"] is None
    assert await explain(agent, bob, personal) == {"available": False}
    assert await explain(agent, bob, temporary, "temporary") == {"available": False}
    with pytest.raises(HomeAssistantError, match="scope"):
        await explain(agent, bob, personal, scope_id=f"user:{alice.id}")
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    "policy,assignment,expected",
    [
        ("device_mapping", "user", "device_mapping"),
        ("device_mapping", "shared", "device_mapping"),
        ("default_user", "user", "agent_default_user"),
        ("shared", "shared", "shared_voice_policy"),
    ],
)
async def test_upstream_device_and_fallback_ownership(
    hass, hass_admin_user, monkeypatch, policy, assignment, expected
):
    alice = hass_admin_user
    scope = SHARED if assignment == "shared" else "user:" + alice.id
    options = {"voice_scope_policy": policy, "repeat_last_response": False}
    if policy == "device_mapping":
        options["voice_device_mappings"] = {DEVICE: scope}
    if policy == "default_user":
        options["voice_default_user_id"] = alice.id
    agent = await make_agent(hass, mode="device", **options)
    item = await fact(agent, scope.removeprefix("user:"))
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent)
    assert item.content in json.dumps(wire.requests)
    report = await explain(agent, alice, item, admin=True, scope_id=scope)
    assert report["repeat_enabled"] is False
    assert report["session"]["identity"] == expected
    assert report["session"]["automatic"] == "included"
    assert report["session"]["mode"] == "device"
    assert report["session"]["shared_context"] is (assignment == "shared")


@pytest.mark.parametrize("mode", ["ha_default", "user"])
async def test_edit_delete_expiry_and_private_mode_do_not_claim_current_content(
    hass, hass_admin_user, monkeypatch, mode
):
    owner = hass_admin_user
    agent = await make_agent(hass, mode, archive_enabled=True)
    item = await fact(agent, owner.id)
    short_item = await short(agent, "user:" + owner.id)
    _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER), _chat_sse_text(ANSWER)])
    first = await ask(agent, owner)
    original = await explain(agent, owner, item)
    assert original["session"]["automatic"] == "included"
    await agent._memory.async_update(owner.id, item.memory_id, "Corrected marker")
    changed = await explain(agent, owner, item)
    assert changed["session"]["automatic"] == "earlier"
    assert changed["session"]["expires_at"] == original["session"]["expires_at"]
    await agent._memory.async_delete(owner.id, [item.memory_id])
    assert await explain(agent, owner, item) == {"available": False}
    assert (await explain(agent, owner, short_item, "temporary"))["session"][
        "automatic"
    ] == "included"
    (session,) = agent._archive._sessions.values()
    await agent._archive.async_make_private(session.session_id)
    assert (await explain(agent, owner, short_item, "temporary"))["session"] is None
    await ask(agent, owner, first)
    assert (await explain(agent, owner, short_item, "temporary"))["session"] is None
    later = dt_util.utcnow() + timedelta(days=1)
    monkeypatch.setattr(dt_util, "utcnow", lambda: later)
    assert await explain(agent, owner, short_item, "temporary") == {"available": False}


@pytest.mark.parametrize("mode", ["ha_default", "user", "device"])
async def test_summary_expires_without_extending_a_session(
    hass, hass_admin_user, monkeypatch, mode
):
    agent = await make_agent(hass, mode, memory_auto_retrieve_limit=0)
    item = await fact(agent, hass_admin_user.id)
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent, hass_admin_user)
    assert item.content not in json.dumps(wire.requests)
    first = await explain(agent, hass_admin_user, item)
    assert first["automatic_enabled"] is False
    assert first["session"]["automatic"] == "absent"
    deadline = datetime.fromisoformat(first["session"]["expires_at"])
    monkeypatch.setattr(dt_util, "utcnow", lambda: deadline - timedelta(seconds=1))
    assert await explain(agent, hass_admin_user, item) == first
    monkeypatch.setattr(dt_util, "utcnow", lambda: deadline)
    assert (await explain(agent, hass_admin_user, item))["session"] is None


@pytest.mark.parametrize("mode", ["ha_default", "user"])
@pytest.mark.parametrize("guest", [True, False])
async def test_guest_and_unretained_turns_never_report_selections(
    hass, hass_admin_user, monkeypatch, guest, mode
):
    agent = await make_agent(
        hass,
        mode,
        voice_scope_policy="unretained",
        guest_policy_version=2,
        guest_shared_memory_policy="read_only",
    )
    shared = await fact(agent, SHARED)
    personal = await fact(agent, hass_admin_user.id)
    if guest:
        await agent._guest_mode.async_update_trusted(indefinite=True)
    _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent, hass_admin_user if guest else None)
    assert (await explain(agent, hass_admin_user, shared, admin=True, scope_id=SHARED))[
        "session"
    ] is None
    assert (await explain(agent, hass_admin_user, personal))["session"] is None


@pytest.mark.parametrize("kind", ["memory", "temporary"])
async def test_registered_websocket_explains_only_a_current_item(
    hass, hass_ws_client, monkeypatch, kind
):
    from tests_real_ha.test_management_backend_acceptance import (
        ADMIN_ID,
        _admin_client,
        _management_call,
        _management_response,
    )

    agent = await make_agent(hass)
    client = await _admin_client(hass, hass_ws_client)
    user = await hass.auth.async_get_user(ADMIN_ID)
    item = (
        await fact(agent, ADMIN_ID)
        if kind == "memory"
        else await short(agent, "user:" + ADMIN_ID)
    )
    _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent, user)
    fields = dict(
        entry=agent.entry,
        section="memories",
        action="explain",
        scope_kind=kind,
        memory_id=item.memory_id,
    )
    response = await _management_call(client, **fields)
    assert response == await explain(agent, user, item, kind)
    assert response["session"]["automatic"] == "included"
    assert item.content not in json.dumps(response)
    assert await _management_call(client, **{**fields, "memory_id": "not-an-item"}) == {
        "available": False
    }
    for invalid in ({"scope_kind": "archive"}, {"memory_id": ""}, {"memory_id": None}):
        bad = await _management_response(client, **{**fields, **invalid})
        assert not bad["success"]
        assert item.content not in json.dumps(bad)
    if kind == "temporary":
        bad = await _management_response(client, **fields, scope_id="__anonymous__")
        assert not bad["success"]
        assert "personal or shared" in bad["error"]["message"]


@pytest.mark.parametrize("mode", ["ha_default", "user"])
async def test_disabled_memories_do_not_create_session_metadata(
    hass, hass_admin_user, monkeypatch, mode
):
    from custom_components.extended_openai_conversation_responses.memory import (
        async_get_memory,
    )
    from custom_components.extended_openai_conversation_responses.temporary_memory import (
        async_get_temporary_memory,
    )

    user = hass_admin_user
    agent = await make_agent(hass, mode, memory_mode="off", temporary_memory="off")
    ids = (hass, agent.entry.entry_id, agent.subentry.subentry_id)
    store = await async_get_memory(*ids)
    _, item = await store.async_add_record(
        user.id, "Observatory calibration marker was silver", "general", "explicit"
    )
    temporary = await async_get_temporary_memory(*ids)
    await temporary.async_add_owned(
        "user:" + user.id,
        "Temporary calibration marker was gold",
        (dt_util.utcnow() + timedelta(hours=2)).isoformat(),
    )
    (temp,) = await temporary.async_list_owned("user:" + user.id)
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent, user)
    for record, kind in ((item, "memory"), (temp, "temporary")):
        result = await explain(agent, user, record, kind)
        assert result["available"]
        assert result["automatic_enabled"] is False
        assert result["session"] is None
        assert record.content not in json.dumps(wire.requests)


async def test_shared_and_legacy_items_cannot_claim_automatic_recall_when_unavailable(
    hass,
    hass_admin_user,
    monkeypatch,
):
    agent = await make_agent(hass, shared_memory_mode="disabled")
    items = [(scope, await fact(agent, scope)) for scope in (SHARED, "__anonymous__")]
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    await ask(agent, hass_admin_user)
    for scope, item in items:
        result = await explain(agent, hass_admin_user, item, admin=True, scope_id=scope)
        assert result["available"]
        assert result["automatic_enabled"] is False
        assert result["session"] is None
        assert item.content not in json.dumps(wire.requests)


@pytest.mark.parametrize("mode", ["ha_default", "user"])
@pytest.mark.parametrize("ending", ["release", "restore"])
async def test_ending_or_resetting_the_owned_session_retires_the_explanation(
    hass,
    hass_admin_user,
    monkeypatch,
    mode,
    ending,
):
    from custom_components.extended_openai_conversation_responses import (
        conversation_id_ownership as owners,
    )

    agent = await make_agent(hass, mode)
    owner = hass_admin_user
    item = await fact(agent, owner.id)
    _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    cid = await ask(agent, owner)
    report = await explain(agent, owner, item)
    assert report["session"]["automatic"] == "included"
    scope = "user:" + owner.id
    aid = agent.subentry.subentry_id
    if mode == "ha_default":
        assert (
            owners.latest_default_memory_use(hass, "another-entry", aid, scope) is None
        )
        assert (
            owners.latest_default_memory_use(
                hass, agent.entry.entry_id, "another-agent", scope
            )
            is None
        )
        registration = hass.data[owners._CLEANUP_REGISTRATIONS][cid]
        owners.record_default_memory_use(
            hass, registration.session, aid, "other-owner", None
        )
        assert await explain(agent, owner, item) == report
        if ending == "restore":
            owners.mark_default_history_for_restore(hass, aid, frozenset())
            assert registration.memory_use is None
        else:
            owners.release_conversation_id_claim(hass, cid, (aid, scope))
    else:
        manager = agent._continuity
        (active,) = manager._sessions.values()
        assert await manager.async_latest_memory_use("another-entry", scope, 15) is None
        await manager.async_record_success(active.key, "old-claim", [])
        assert await explain(agent, owner, item) == report
        if ending == "restore":
            manager.reset_all(preserve_unverified_bindings=True)
            assert manager._sessions[active.key].memory_use is None
        else:
            assert await manager.async_end(active.key)
    assert (await explain(agent, owner, item))["session"] is None


@pytest.mark.parametrize("mode", ["ha_default", "user"])
async def test_separate_assistants_and_owners_do_not_borrow_each_others_session(
    hass, hass_admin_user, monkeypatch, mode
):
    owner = hass_admin_user
    other = await hass.auth.async_create_user("Different owner")
    first = await make_agent(hass, mode)
    second = await make_agent(hass, mode)
    item1 = await fact(first, owner.id)
    item2 = await fact(second, owner.id)
    other_item = await fact(first, other.id)
    _install_wire(monkeypatch, first, [_chat_sse_text(ANSWER), _chat_sse_text(ANSWER)])
    await ask(first, owner)
    original = await explain(first, owner, item1)
    assert original["session"]["automatic"] == "included"
    assert (await explain(second, owner, item2))["session"] is None
    assert (await explain(first, other, other_item))["session"] is None
    await ask(first, other)
    assert await explain(first, owner, item1) == original
    assert (await explain(first, other, other_item))["session"][
        "automatic"
    ] == "included"
    assert (await explain(second, owner, item2))["session"] is None


async def test_unknown_future_session_metadata_never_passes_unrecognized_values_to_the_panel():
    from custom_components.extended_openai_conversation_responses.memory_explanation import (
        MemoryUse,
        PromptMemories,
    )

    private = "Unknown mechanism with private details."
    use = MemoryUse(
        "entry",
        "scope",
        private,
        private,
        PromptMemories(frozenset(), frozenset(), False),
    )
    result = use.explain(
        temporary=True,
        memory_id="missing",
        updated_at="never",
        expires_at=dt_util.utcnow(),
    )
    assert result["identity"] == result["mode"] == "unknown"
    assert private not in json.dumps(result) and private not in repr(use)


@pytest.mark.parametrize("event", ["new-id", "retired-id", "pending-end"])
async def test_ownership_change_drops_the_selection_and_ignores_stale_claims(
    hass, hass_admin_user, monkeypatch, event
):
    from dataclasses import replace

    from custom_components.extended_openai_conversation_responses.scope import (
        ResolvedDataScope,
    )

    user = hass_admin_user
    agent = await make_agent(hass)
    item = await fact(agent, user.id)
    _install_wire(monkeypatch, agent, [_chat_sse_text(ANSWER)])
    previous_id = await ask(agent, user)
    assert (await explain(agent, user, item))["session"]["automatic"] == "included"
    manager = agent._continuity
    (active,) = manager._sessions.values()
    marker = active.memory_use
    scope = ResolvedDataScope(
        "user:" + user.id, "user", "authenticated_user", user.id, DEVICE
    )
    claim = await manager.async_resolve("user", scope, DEVICE, previous_id, 15)
    assert claim.resumed and claim.key == active.key
    assert (await explain(agent, user, item))["session"] is None
    await manager.async_replace_conversation_id(
        replace(claim, claim_token="obsolete"), "wrong"
    )
    assert active.memory_use is marker
    if event == "pending-end":
        await manager.async_request_end(active.key)
        await manager.async_record_success(
            active.key, claim.claim_token, [], memory_use=marker
        )
        assert not manager._sessions
    else:
        await manager.async_replace_conversation_id(
            claim, "new" if event == "new-id" else None
        )
        assert active.memory_use is None
        await manager.async_release(active.key, claim.claim_token)
    assert (await explain(agent, user, item))["session"] is None
