"""Exercise archive and diagnostics visibility when only part of the data matches."""

from custom_components.extended_openai_conversation_responses import (
    conversation_id_ownership as ownership,
    conversation_ids,
    management_ui,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from tests.test_conversation_archive import _archive
from tests.test_hybrid_memory_cold_path import _memory


def test_guest_conversation_ids_cannot_be_used_as_retained_archive_bindings(hass):
    guest = conversation_ids.create_conversation_id(
        "agent", conversation_ids.GUEST_CONTINUITY_NAMESPACE
    )
    assert guest.startswith(ownership.GUEST_CONVERSATION_ID_PREFIX)
    assert not ownership.has_live_conversation_owner(hass, "agent", guest, "user:alice")


async def test_archive_excerpt_can_skip_unrelated_cjk_text_before_the_match():
    manager = await _archive()
    retained = await manager.async_begin_session(
        "device",
        user_scope("alice", source="test"),
        "history",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    await manager.async_record_turn(
        retained.session_id,
        run_id="run",
        user_text="顧客対応記録" + " and historical notes" * 30 + " kitchen tap valve",
        assistant_text="Replaced the kitchen tap valve",
        successful=True,
    )
    report = await manager.async_search("user:alice", "tap valve")
    [match] = report["results"]
    assert match["session_id"] == retained.session_id
    assert "tap valve" in match["excerpt"]


async def test_memory_update_with_same_scope_keeps_existing_owner(
    hass, management_message, monkeypatch
):
    manager = await _memory()
    await manager.async_add("alice", "Spare key in cupboard.", "home", "explicit")
    [fact] = await manager.async_list("alice")

    async def get_memory(*_args):
        return manager

    monkeypatch.setattr(management_ui, "async_get_memory", get_memory)
    result = await management_ui.async_management_command(
        hass,
        "alice",
        False,
        management_message(
            "memories",
            "update",
            memory_id=fact.memory_id,
            target_scope_id="user:alice",
            content="Spare key in hall cupboard.",
        ),
    )
    assert result["scope_id"] == "user:alice"
    assert result["memory"]["content"] == "Spare key in hall cupboard."
    assert (await manager.async_list("alice"))[0].memory_id == fact.memory_id
