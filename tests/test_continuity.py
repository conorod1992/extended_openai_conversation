"""Focused conversation-continuity tests."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses import continuity
from custom_components.extended_openai_conversation_responses.const import (
    CONVERSATION_CONTINUITY_DEVICE,
    CONVERSATION_CONTINUITY_HA_DEFAULT,
    CONVERSATION_CONTINUITY_USER,
)
from custom_components.extended_openai_conversation_responses.continuity import (
    GUEST_CONTINUITY_NAMESPACE,
    ConversationContinuity,
    async_get_continuity,
)
from custom_components.extended_openai_conversation_responses.scope import (
    shared_scope,
    unretained_scope,
    user_scope,
)
from homeassistant.components import conversation
from homeassistant.util import dt as dt_util


async def test_ha_default_preserves_incoming_id() -> None:
    manager = ConversationContinuity("agent")
    result = await manager.async_resolve(
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        user_scope("one", source="test"),
        "kitchen",
        "incoming",
        30,
    )
    assert result.conversation_id == "incoming"
    assert result.key is None


async def test_replacing_ha_default_id_releases_old_claim_and_claims_new_id() -> None:
    manager = ConversationContinuity("agent")
    original = await manager.async_resolve(
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        user_scope("one", source="test"),
        None,
        "incoming",
        30,
    )

    replacement = await manager.async_replace_conversation_id(original, "fresh")

    assert replacement.conversation_id == "fresh"
    assert replacement.history == []
    assert replacement.claim_token != original.claim_token
    assert manager._release_ha_default_claim("unknown-claim") is False
    await manager.async_release(replacement.key, replacement.claim_token)


async def test_device_owner_changes_isolate_history_and_memory_bundles() -> None:
    from custom_components.extended_openai_conversation_responses.function_groups import FunctionGroupRuntime
    from custom_components.extended_openai_conversation_responses.request_rules import RequestRuleRuntime, request_rule_session_id

    manager = ConversationContinuity("agent")
    groups, rules = FunctionGroupRuntime(), RequestRuleRuntime()
    scopes = [
        user_scope("alice", source="test"),
        user_scope("bob", source="test"),
        shared_scope(source="test"),
        unretained_scope(),
    ]
    resolutions = []
    for index, scope in enumerate(scopes):
        resolution = await manager.async_resolve(
            CONVERSATION_CONTINUITY_DEVICE, scope, "kitchen", None, 30
        )
        assert not resolution.history
        session = request_rule_session_id(resolution.key, resolution.conversation_id)
        assert not groups.begin(session, 30).loaded_group_ids
        assert rules.get(session, 30) == {}
        groups.begin(session, 30).loaded_group_ids.add(str(index))
        rules.set(session, {"model": str(index)}, 30)
        assert (
            await manager.async_get_memory_bundle(f"continuity:{resolution.key}", 30)
            is None
        )
        await manager.async_set_memory_bundle(
            f"continuity:{resolution.key}", [(scope.scope_id, str(index))], 30
        )
        await manager.async_record_success(
            resolution.key,
            resolution.claim_token,
            [conversation.SystemContent(content=scope.scope_id)],
        )
        resolutions.append(resolution)
    assert len({item.key for item in resolutions}) == 4
    resumed = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scopes[0], "kitchen", None, 30
    )
    assert resumed.history[0].content == "user:alice"
    session = request_rule_session_id(resumed.key, resumed.conversation_id)
    assert groups.begin(session, 30).loaded_group_ids == {"0"}
    assert rules.get(session, 30) == {"model": "0"}
    assert await manager.async_get_memory_bundle(f"continuity:{resumed.key}", 30) == [
        ("user:alice", "0")
    ]
    await manager.async_release(resumed.key, resumed.claim_token)


@pytest.mark.parametrize(
    "mode",
    [
        CONVERSATION_CONTINUITY_HA_DEFAULT,
        CONVERSATION_CONTINUITY_DEVICE,
        CONVERSATION_CONTINUITY_USER,
    ],
)
@pytest.mark.parametrize("namespace", [None, GUEST_CONTINUITY_NAMESPACE])
async def test_effective_ha_default_serializes_and_releases_cancelled_waiter(
    mode, namespace
) -> None:
    manager = ConversationContinuity("agent")
    scope = shared_scope(source="test")

    async def resolve(conversation_id):
        return await manager.async_resolve(
            mode, scope, None, conversation_id, 30, namespace=namespace
        )

    first = await resolve(None if namespace else "same")
    if not namespace:
        assert first.conversation_id == "same"
    second = asyncio.create_task(resolve(first.conversation_id))
    await asyncio.sleep(0)
    assert not second.done()
    other = await resolve(
        "other" if not namespace else manager._new_conversation_id(namespace)
    )
    await manager.async_release(other.key, other.claim_token)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    await manager.async_release(first.key, first.claim_token)
    third = await resolve(first.conversation_id)
    await manager.async_release(third.key, third.claim_token)
    assert not manager._ha_default_locks
    assert not manager._ha_default_claims


async def test_rejected_conversation_id_moves_claim_to_final_id() -> None:
    manager = ConversationContinuity("agent")
    original = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, shared_scope(source="test"), None, "old", 30
    )
    replacement = await manager.async_replace_conversation_id(original, "fresh")
    assert "old" not in manager._ha_default_locks
    waiting = asyncio.create_task(
        manager.async_resolve(
            CONVERSATION_CONTINUITY_DEVICE,
            shared_scope(source="test"),
            None,
            "fresh",
            30,
        )
    )
    await asyncio.sleep(0)
    assert not waiting.done()
    await manager.async_release(replacement.key, replacement.claim_token)
    resolved = await waiting
    await manager.async_release(resolved.key, resolved.claim_token)
    assert not manager._ha_default_locks


async def test_per_device_resume_isolated_and_reset() -> None:
    manager = ConversationContinuity("agent")
    scope = unretained_scope(device_id="kitchen")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scope, "kitchen", None, 30
    )
    history = [conversation.SystemContent(content="system")]
    await manager.async_record_success(first.key, first.claim_token, history)
    resumed = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scope, "kitchen", "fresh-ha-id", 30
    )
    other = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scope, "bedroom", None, 30
    )
    assert resumed.conversation_id == first.conversation_id
    assert resumed.history == history
    assert other.conversation_id != first.conversation_id
    assert first.key is not None and await manager.async_end(first.key)
    reset = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scope, "kitchen", None, 30
    )
    assert reset.conversation_id != first.conversation_id


async def test_per_user_cross_device_and_safe_fallback() -> None:
    manager = ConversationContinuity("agent")
    known = user_scope("alice", source="test")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, known, "kitchen", None, 30
    )
    await manager.async_record_success(
        first.key, first.claim_token, [conversation.SystemContent(content="system")]
    )
    cross_device = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, known, "study", None, 30
    )
    unknown = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER,
        unretained_scope(device_id="kitchen"),
        "kitchen",
        None,
        30,
    )
    shared = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER,
        shared_scope(source="test"),
        None,
        "ha-id",
        30,
    )
    assert cross_device.conversation_id == first.conversation_id
    assert unknown.conversation_id != first.conversation_id
    assert unknown.key == "unretained:device:kitchen"
    assert shared.conversation_id == "ha-id"
    assert shared.key is None


async def test_inactivity_and_success_reset_timer() -> None:
    manager = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    await manager.async_release(first.key, first.claim_token)
    manager._sessions[first.key].last_active = dt_util.utcnow() - timedelta(minutes=31)
    expired = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    assert expired.conversation_id != first.conversation_id
    manager._sessions[expired.key].last_active = dt_util.utcnow() - timedelta(
        minutes=29
    )
    await manager.async_record_success(
        expired.key,
        expired.claim_token,
        [conversation.SystemContent(content="bounded")],
    )
    assert manager._sessions[expired.key].last_active > dt_util.utcnow() - timedelta(
        seconds=2
    )


async def test_overlapping_requests_do_not_share_mutable_chat_log() -> None:
    manager = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "kitchen", None, 30
    )
    overlapping = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, "study", None, 30
    )
    assert overlapping.key is None
    assert first.effective_mode == CONVERSATION_CONTINUITY_USER
    assert overlapping.effective_mode == CONVERSATION_CONTINUITY_HA_DEFAULT
    assert overlapping.conversation_id != first.conversation_id


@pytest.mark.parametrize("device_id, expected", [
    ("kitchen", CONVERSATION_CONTINUITY_DEVICE),
    (None, CONVERSATION_CONTINUITY_HA_DEFAULT),
])
async def test_debug_reports_effective_user_continuity_fallback(device_id, expected):
    from custom_components.extended_openai_conversation_responses import debug

    agent = SimpleNamespace(
        hass=SimpleNamespace(data={}), entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="agent"),
    )
    debug_manager = debug.get_debug_manager(agent.hass, "entry", "agent")
    debug_manager.configure(enabled=True)
    manager = ConversationContinuity("agent")

    with debug.conversation_debug_trace(agent, SimpleNamespace(conversation_id=None)):
        await manager.async_resolve(
            CONVERSATION_CONTINUITY_USER, unretained_scope(), device_id, None, 30
        )

    [summary] = debug_manager.summaries()
    assert summary["continuity_mode"] == expected


async def test_in_flight_session_is_not_pruned_until_released() -> None:
    manager = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    active = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 1
    )
    assert active.key is not None
    manager._sessions[active.key].last_active = dt_util.utcnow() - timedelta(minutes=2)

    await manager.async_list(1)
    assert active.key in manager._sessions

    await manager.async_release(active.key, active.claim_token)
    await manager.async_list(1)
    assert active.key not in manager._sessions


async def test_consecutive_guest_turns_resume_guest_history() -> None:
    manager = ConversationContinuity("agent")
    scope = unretained_scope(device_id="kitchen")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        "owner-conversation",
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )
    history = [conversation.SystemContent(content="guest follow-up context")]
    await manager.async_record_success(first.key, first.claim_token, history)

    resumed = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        first.conversation_id,
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )

    assert first.key == "guest:unretained:device:kitchen"
    assert resumed.conversation_id == first.conversation_id
    assert resumed.history == history
    assert resumed.resumed is True


async def test_owner_to_guest_never_inherits_owner_history() -> None:
    manager = ConversationContinuity("agent")
    scope = unretained_scope(device_id="kitchen")
    owner = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE, scope, "kitchen", None, 30
    )
    owner_history = [conversation.SystemContent(content="owner private history")]
    await manager.async_record_success(owner.key, owner.claim_token, owner_history)

    guest = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        owner.conversation_id,
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )

    assert owner.key == "unretained:device:kitchen"
    assert guest.key == "guest:unretained:device:kitchen"
    assert guest.conversation_id != owner.conversation_id
    assert guest.history == []


async def test_guest_to_owner_never_inherits_guest_history() -> None:
    cases = (
        (
            CONVERSATION_CONTINUITY_HA_DEFAULT,
            unretained_scope(device_id="kitchen"),
            "kitchen",
        ),
        (CONVERSATION_CONTINUITY_USER, shared_scope(source="test"), None),
    )
    for mode, scope, device_id in cases:
        manager = ConversationContinuity("agent")
        guest = await manager.async_resolve(
            mode,
            scope,
            device_id,
            "owner-conversation",
            30,
            namespace=GUEST_CONTINUITY_NAMESPACE,
        )
        await manager.async_release(guest.key, guest.claim_token)

        guest_follow_up = await manager.async_resolve(
            mode,
            scope,
            device_id,
            guest.conversation_id,
            30,
            namespace=GUEST_CONTINUITY_NAMESPACE,
        )
        await manager.async_release(guest_follow_up.key, guest_follow_up.claim_token)

        owner = await manager.async_resolve(
            mode,
            scope,
            device_id,
            guest.conversation_id,
            30,
        )

        assert guest.conversation_id is not None
        assert guest.conversation_id.startswith("extended-openai-guest-")
        assert guest.conversation_id != "owner-conversation"
        assert guest_follow_up.conversation_id == guest.conversation_id
        assert owner.conversation_id is None
        assert owner.key is None
        assert owner.history == []


async def test_guest_continuity_respects_timeout_and_explicit_end() -> None:
    manager = ConversationContinuity("agent")
    scope = unretained_scope(device_id="kitchen")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        None,
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )
    await manager.async_record_success(
        first.key,
        first.claim_token,
        [conversation.SystemContent(content="expired guest history")],
    )
    assert first.key is not None
    manager._sessions[first.key].last_active = dt_util.utcnow() - timedelta(minutes=31)

    expired = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        first.conversation_id,
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )
    assert expired.conversation_id != first.conversation_id
    assert expired.history == []
    await manager.async_release(expired.key, expired.claim_token)
    assert expired.key is not None and await manager.async_end(expired.key)

    restarted = await manager.async_resolve(
        CONVERSATION_CONTINUITY_DEVICE,
        scope,
        "kitchen",
        expired.conversation_id,
        30,
        namespace=GUEST_CONTINUITY_NAMESPACE,
    )
    assert restarted.conversation_id != expired.conversation_id
    assert restarted.history == []


async def test_stale_success_cannot_mutate_replacement_session() -> None:
    manager = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    assert first.key is not None
    assert first.claim_token is not None
    assert await manager.async_end(first.key)

    replacement = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    assert replacement.key == first.key
    assert replacement.claim_token is not None
    assert replacement.claim_token != first.claim_token

    stale_history = [conversation.SystemContent(content="stale")]
    await manager.async_record_success(first.key, first.claim_token, stale_history)

    active = manager._sessions[first.key]
    assert active.history == []
    assert active.in_flight is True
    assert active.claim_token == replacement.claim_token

    fresh_history = [conversation.SystemContent(content="fresh")]
    await manager.async_record_success(
        replacement.key, replacement.claim_token, fresh_history
    )
    assert active.history == fresh_history
    assert active.in_flight is False
    assert active.claim_token is None


async def test_stale_release_cannot_clear_newer_claim() -> None:
    manager = ConversationContinuity("agent")
    scope = user_scope("alice", source="test")
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    assert first.key is not None
    assert first.claim_token is not None
    await manager.async_record_success(
        first.key,
        first.claim_token,
        [conversation.SystemContent(content="first")],
    )

    second = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 30
    )
    assert second.claim_token is not None
    assert second.claim_token != first.claim_token

    await manager.async_release(first.key, first.claim_token)
    active = manager._sessions[first.key]
    assert active.in_flight is True
    assert active.claim_token == second.claim_token

    await manager.async_release(second.key, second.claim_token)
    assert active.in_flight is False
    assert active.claim_token is None


async def test_release_ignores_empty_and_stale_claims() -> None:
    manager = ConversationContinuity("agent")

    await manager.async_release(None, None)
    await manager.async_release("missing", "stale-token")

    assert manager.stats()["active_continuity_sessions"] == 0


async def test_end_missing_session_clears_stale_pending_marker() -> None:
    manager = ConversationContinuity("agent")
    manager._pending_ends.add("missing")

    assert await manager.async_end("missing") is False
    assert "missing" not in manager._pending_ends


async def test_request_end_missing_session_and_deferred_release_cleanup() -> None:
    manager = ConversationContinuity("agent")
    manager._pending_ends.add("missing")

    assert await manager.async_request_end("missing") is False
    assert "missing" not in manager._pending_ends

    resolved = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER,
        user_scope("alice", source="test"),
        None,
        None,
        30,
    )
    assert resolved.key is not None
    assert resolved.claim_token is not None

    assert await manager.async_request_end(resolved.key) is True
    assert resolved.key in manager._pending_ends
    assert resolved.key in manager._sessions

    await manager.async_release(resolved.key, resolved.claim_token)

    assert resolved.key not in manager._sessions
    assert resolved.key not in manager._pending_ends


async def test_retired_chat_id_is_ignored_until_native_session_cleanup() -> None:
    from homeassistant.helpers.chat_session import ChatSession

    manager = ConversationContinuity("agent")
    session = ChatSession("retired-id")
    await manager.async_retire_chat_session(session)
    await manager.async_retire_chat_session(session)
    # The markers are owned by live Core sessions, including across a restore.
    for index in range(65):
        await manager.async_retire_chat_session(ChatSession(f"other-{index}"))
    manager.reset_all()

    async def resolve():
        resolved = await manager.async_resolve(
            CONVERSATION_CONTINUITY_HA_DEFAULT,
            user_scope("alice", source="test"),
            None,
            session.conversation_id,
            30,
        )
        await manager.async_release(resolved.key, resolved.claim_token)
        return resolved

    assert (await resolve()).conversation_id is None
    assert (await resolve()).conversation_id is None
    session.async_cleanup()
    assert (await resolve()).conversation_id == session.conversation_id

    # A late cleanup for an older session must not reopen a reused ID.
    older = ChatSession(session.conversation_id)
    replacement = ChatSession(session.conversation_id)
    await manager.async_retire_chat_session(older)
    await manager.async_retire_chat_session(replacement)
    older.async_cleanup()
    assert (await resolve()).conversation_id is None
    replacement.async_cleanup()
    assert (await resolve()).conversation_id == session.conversation_id


async def test_memory_bundle_reuses_first_selection_and_clear_reports_state() -> None:
    manager = ConversationContinuity("agent")
    first = [("user", "memory-a")]

    assert await manager.async_get_memory_bundle("continuity:alice", 30) is None
    assert await manager.async_set_memory_bundle("continuity:alice", first, 30) == first

    first.append(("user", "mutated-after-store"))
    reused = await manager.async_set_memory_bundle(
        "continuity:alice", [("user", "memory-b")], 30
    )

    assert reused == [("user", "memory-a")]
    assert await manager.async_get_memory_bundle("continuity:alice", 30) == [
        ("user", "memory-a")
    ]
    assert await manager.async_clear_memory_bundle("continuity:alice") is True
    assert await manager.async_clear_memory_bundle("continuity:alice") is False


async def test_expired_memory_bundle_is_pruned_on_read() -> None:
    manager = ConversationContinuity("agent")
    key = "continuity:alice"
    await manager.async_set_memory_bundle(key, [("user", "memory-a")], 30)
    manager._memory_bundles[key].last_active = dt_util.utcnow() - timedelta(minutes=31)

    assert await manager.async_get_memory_bundle(key, 30) is None
    assert key not in manager._memory_bundles


async def test_success_only_extends_the_claimed_managed_memory_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ConversationContinuity("agent")
    now = dt_util.utcnow()
    monkeypatch.setattr(continuity, "dt_util", SimpleNamespace(utcnow=lambda: now))
    first = [("alice", "memory-a")]
    second = [("bob", "memory-b")]
    alice_scope = user_scope("alice", source="test")
    alice = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, alice_scope, None, None, 5
    )
    bob = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, user_scope("bob", source="test"), None, None, 5
    )
    alice_bundle = f"continuity:{alice.key}"
    bob_bundle = f"continuity:{bob.key}"
    ha_bundle = "conversation:existing"
    await manager.async_set_memory_bundle(alice_bundle, first, 5)
    await manager.async_set_memory_bundle(bob_bundle, second, 5)
    await manager.async_set_memory_bundle(ha_bundle, first, 5)
    await manager.async_release(bob.key, bob.claim_token)

    now += timedelta(minutes=3)
    await manager.async_record_success(bob.key, alice.claim_token, [])
    await manager.async_record_success(alice.key, alice.claim_token, [])
    await manager.async_record_success(None, alice.claim_token, [])

    now += timedelta(minutes=3)
    resumed = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, alice_scope, None, None, 5
    )
    assert resumed.resumed
    assert await manager.async_get_memory_bundle(alice_bundle, 5) == first
    assert await manager.async_get_memory_bundle(bob_bundle, 5) is None
    assert await manager.async_get_memory_bundle(ha_bundle, 5) is None
    assert alice.key is not None
    assert await manager.async_end(alice.key)
    assert await manager.async_get_memory_bundle(alice_bundle, 5) is None


@pytest.mark.parametrize("successful", [False, True])
async def test_unrelated_memory_reads_preserve_an_in_flight_managed_bundle(
    monkeypatch: pytest.MonkeyPatch, successful: bool
) -> None:
    manager = ConversationContinuity("agent")
    now = dt_util.utcnow()
    monkeypatch.setattr(continuity, "dt_util", SimpleNamespace(utcnow=lambda: now))
    scope = user_scope("alice", source="test")
    references = [("alice", "memory-a")]
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 5
    )
    bundle_key = f"continuity:{first.key}"
    await manager.async_set_memory_bundle(bundle_key, references, 5)
    await manager.async_record_success(first.key, first.claim_token, [])

    now += timedelta(minutes=3)
    active = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 5
    )
    assert active.resumed
    now += timedelta(minutes=3)
    assert await manager.async_get_memory_bundle("conversation:unrelated", 5) is None

    if successful:
        await manager.async_record_success(active.key, active.claim_token, [])
    else:
        await manager.async_release(active.key, active.claim_token)

    following = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 5
    )
    assert following.resumed is successful
    assert await manager.async_get_memory_bundle(bundle_key, 5) == (
        references if successful else None
    )


async def test_managed_memory_bundle_uses_current_conversation_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ConversationContinuity("agent")
    now = dt_util.utcnow()
    monkeypatch.setattr(continuity, "dt_util", SimpleNamespace(utcnow=lambda: now))
    scope = user_scope("alice", source="test")
    references = [("alice", "memory-a")]
    first = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 5
    )
    bundle_key = f"continuity:{first.key}"
    await manager.async_set_memory_bundle(bundle_key, references, 5)
    await manager.async_record_success(first.key, first.claim_token, [])

    now += timedelta(minutes=6)
    assert await manager.async_get_memory_bundle("conversation:unrelated", 5) is None
    resumed = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 10
    )
    assert resumed.resumed
    assert await manager.async_get_memory_bundle(bundle_key, 10) == references
    await manager.async_release(resumed.key, resumed.claim_token)

    now += timedelta(minutes=5)
    expired = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER, scope, None, None, 10
    )
    assert not expired.resumed
    assert await manager.async_get_memory_bundle(bundle_key, 10) is None


async def test_list_stats_and_session_removal_include_ephemeral_state() -> None:
    manager = ConversationContinuity("agent")
    resolved = await manager.async_resolve(
        CONVERSATION_CONTINUITY_USER,
        user_scope("alice", source="test"),
        None,
        None,
        30,
    )
    assert resolved.key is not None
    await manager.async_release(resolved.key, resolved.claim_token)
    await manager.async_set_memory_bundle(
        f"continuity:{resolved.key}", [("user", "memory-a")], 30
    )

    listing = await manager.async_list(30)
    stats = manager.stats()

    assert listing[0]["key"] == resolved.key
    assert listing[0]["label"] == "Resolved user"
    assert "last_active" in listing[0]
    assert "expires_at" in listing[0]
    assert stats == {
        "active_continuity_sessions": 1,
        "continuity_resume_count": 0,
        "continuity_new_session_count": 1,
        "active_memory_bundles": 1,
    }

    assert await manager.async_end(resolved.key) is True
    assert f"continuity:{resolved.key}" not in manager._memory_bundles


async def test_async_get_continuity_creates_and_reuses_per_agent_manager() -> None:
    hass = SimpleNamespace(data={})

    first = async_get_continuity(hass, "entry", "agent-a")
    again = async_get_continuity(hass, "entry", "agent-a")
    other = async_get_continuity(hass, "entry", "agent-b")

    assert first is again
    assert other is not first
