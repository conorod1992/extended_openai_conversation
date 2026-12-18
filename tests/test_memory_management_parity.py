"""Unified Management parity and shared Memory store safety regressions."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import management_ui
from custom_components.extended_openai_conversation_responses.const import (
    CONF_SHARED_MEMORY_MODE,
    SHARED_MEMORY_DISABLED,
    SHARED_MEMORY_EXPLICIT,
)
from custom_components.extended_openai_conversation_responses.memory import (
    PersistentMemory,
    memory_revision,
)
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemory,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util


class _Storage:
    """Small detached store for optimistic-concurrency tests."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = deepcopy(data)
        self.save_count = 0

    async def async_load(self) -> dict[str, Any] | None:
        return deepcopy(self.data)

    async def async_save(self, data: dict[str, Any]) -> None:
        self.data = deepcopy(data)
        self.save_count += 1


@pytest.fixture
async def store(monkeypatch):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    monkeypatch.setattr(
        management_ui, "async_get_memory", AsyncMock(return_value=memory)
    )
    return memory


async def command(action, *, admin=False, config=None, **payload):
    request = management_ui._ManagementRequest(
        SimpleNamespace(),
        "user-7",
        admin,
        {"section": "memories", "action": action, **payload},
        "entry-1",
        "agent-1",
        SimpleNamespace(entry_id="entry-1"),
        SimpleNamespace(
            subentry_id="agent-1",
            data=config or {CONF_SHARED_MEMORY_MODE: SHARED_MEMORY_EXPLICIT},
        ),
    )
    return await management_ui.async_memories_command(request)


async def test_rich_metadata_revision_and_clear_fields(store):
    await command(
        "add",
        content="Bins go out Friday",
        category="home",
        subject="Bins",
        key="bins.day",
        valid_from="2026-09-01T00:00:00+00:00",
    )
    record = (await command("list"))["memories"][0]
    assert record["subject"] == "Bins"
    assert record["key"] == "bins.day"
    assert record["valid_from"] == "2026-09-01T00:00:00+00:00"
    assert len(record["revision"]) == 64
    assert "scope_id" not in record
    result = await command(
        "update",
        memory_id=record["memory_id"],
        expected_revision=record["revision"],
        content="Bins go out Thursday",
        category="chores",
        clear_fields=["subject", "key", "valid_from"],
    )
    updated = result["memory"]
    assert updated["revision"] != record["revision"]
    assert updated["category"] == "chores"
    assert all(updated[field] is None for field in ("subject", "key", "valid_from"))
    with pytest.raises(ValueError, match="changed since it was loaded"):
        await command(
            "update",
            memory_id=record["memory_id"],
            expected_revision=record["revision"],
            content="Stale",
        )
    fresh = (await command("search", query="Thursday"))["memories"][0]
    assert fresh["revision"] == updated["revision"]
    await command(
        "update",
        memory_id=fresh["memory_id"],
        expected_revision=fresh["revision"],
        content="Reopened",
    )
    assert len(await store.async_list("user-7")) == 1


@pytest.mark.parametrize(
    "source,target",
    [("user:user-7", "shared:household"), ("shared:household", "user:user-7")],
)
async def test_atomic_owner_move_and_stale_move_rejection(store, source, target):
    await command("add", admin=True, scope_id=source, content="Family fact")
    record = (await command("list", admin=True, scope_id=source))["memories"][0]
    await command(
        "update",
        admin=True,
        scope_id=source,
        memory_id=record["memory_id"],
        content="Newer fact",
        expected_revision=record["revision"],
    )
    with pytest.raises(ValueError, match="changed since"):
        await command(
            "update",
            admin=True,
            scope_id=source,
            target_scope_id=target,
            memory_id=record["memory_id"],
            expected_revision=record["revision"],
        )
    assert not (await command("list", admin=True, scope_id=target))["memories"]
    fresh = (await command("list", admin=True, scope_id=source))["memories"][0]
    await command(
        "update",
        admin=True,
        scope_id=source,
        target_scope_id=target,
        memory_id=fresh["memory_id"],
        expected_revision=fresh["revision"],
    )
    assert not (await command("list", admin=True, scope_id=source))["memories"]
    moved = (await command("list", admin=True, scope_id=target))["memories"]
    assert len(moved) == 1 and moved[0]["memory_id"] == record["memory_id"]


async def test_failed_durable_move_preserves_owner(store):
    await command("add", content="Family fact")
    original = (await command("list"))["memories"][0]
    store._storage.async_save = AsyncMock(side_effect=OSError("disk full"))
    with pytest.raises(OSError):
        await command(
            "update",
            admin=True,
            memory_id=original["memory_id"],
            target_scope_id="shared:household",
            expected_revision=original["revision"],
        )
    assert (await command("list"))["memories"] == [original]
    assert not (await command("list", admin=True, scope_id="shared:household"))[
        "memories"
    ]


@pytest.mark.parametrize(
    "payload",
    [
        {"scope_id": "shared:household"},
        {"target_scope_id": "shared:household"},
        {"scope_id": "user:other"},
        {"target_scope_id": "user:other"},
    ],
)
async def test_nonadmin_cannot_spoof_source_or_target(store, payload):
    await command("add", content="Private fact")
    record = (await command("list"))["memories"][0]
    with pytest.raises(HomeAssistantError, match="not available"):
        await command("update", memory_id=record["memory_id"], **payload)
    assert (await command("list"))["memories"] == [record]


async def test_disabled_shared_destination_and_invalid_controls(store):
    await command("add", content="Private fact")
    record = (await command("list"))["memories"][0]
    with pytest.raises(HomeAssistantError, match="disabled"):
        await command(
            "update",
            admin=True,
            config={CONF_SHARED_MEMORY_MODE: SHARED_MEMORY_DISABLED},
            target_scope_id="shared:household",
            memory_id=record["memory_id"],
        )
    for values, error in [
        ({"clear_fields": "subject"}, ValueError),
        ({"expected_revision": "bad"}, ValueError),
    ]:
        with pytest.raises(error):
            await command("update", memory_id=record["memory_id"], **values)
    assert (await command("list"))["memories"] == [record]


async def test_temporary_clear_is_atomic_for_more_than_fifty_records(
    monkeypatch,
):
    storage = _Storage()
    manager = TemporaryMemory(storage)
    expires_at = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    for index in range(55):
        await manager.async_add_owned("user:user-7", f"Fact {index}", expires_at)
    await manager.async_add_owned("user:other", "Other fact", expires_at)
    get = AsyncMock(return_value=manager)
    monkeypatch.setattr(management_ui, "async_get_temporary_memory", get)
    save_count = storage.save_count
    with pytest.raises(HomeAssistantError, match="confirmation"):
        await command("temporary_clear")
    with pytest.raises(HomeAssistantError, match="not available"):
        await command("temporary_clear", scope_id="user:other", confirm=True)
    assert storage.save_count == save_count
    with monkeypatch.context() as fault:
        fail = AsyncMock(side_effect=OSError("cannot save clear"))
        fault.setattr(storage, "async_save", fail)
        with pytest.raises(OSError, match="cannot save clear"):
            await command("temporary_clear", confirm=True)
        fail.assert_awaited_once()
        assert len(fail.await_args.args[0]["records"]) == 1
    assert await manager.async_list_owned("user:user-7")
    assert len(await TemporaryMemory(storage).async_list_owned("user:user-7")) == 55
    assert await command("temporary_clear", confirm=True) == {"deleted": 55}
    assert storage.save_count == save_count + 1
    assert not await manager.async_list_owned("user:user-7")
    assert [row.content for row in await manager.async_list_owned("user:other")] == [
        "Other fact"
    ]
    assert get.await_args.args[1:] == ("entry-1", "agent-1")


async def test_temporary_delete_uses_authorized_scope(monkeypatch):
    manager = SimpleNamespace(async_delete_owned=AsyncMock(return_value=1))
    monkeypatch.setattr(
        management_ui, "async_get_temporary_memory", AsyncMock(return_value=manager)
    )
    await command("temporary_delete", memory_id="mine")
    manager.async_delete_owned.assert_awaited_once_with("user:user-7", ["mine"])
    with pytest.raises(HomeAssistantError, match="not available"):
        await command("temporary_delete", memory_id="other", scope_id="user:other")


async def test_persistent_revision_rejects_stale_save_without_mutation() -> None:
    """A stale editor cannot overwrite a newer substantive memory state."""
    storage = _Storage()
    memory = PersistentMemory(storage)
    await memory.async_initialize()
    created = await memory.async_add(
        "user-7",
        "Oscar is a Cavachon.",
        "pets",
        "explicit",
        subject="Oscar",
        key="pet.oscar.breed",
    )
    assert "revision" not in created["memory"]
    memory_id = created["memory"]["memory_id"]
    original = (await memory.async_list("user-7"))[0]
    first_revision = memory_revision(original)

    updated = await memory.async_update(
        "user-7",
        memory_id,
        content="Oscar is a Cavachon dog.",
        clear_fields=["subject"],
        expected_revision=first_revision,
    )
    second_revision = memory_revision(updated)
    assert second_revision != first_revision
    assert updated.subject is None

    with pytest.raises(ValueError, match="changed since it was loaded"):
        await memory.async_update(
            "user-7",
            memory_id,
            content="Stale overwrite.",
            expected_revision=first_revision,
        )

    current = (await memory.async_list("user-7"))[0]
    assert current.content == "Oscar is a Cavachon dog."
    assert current.subject is None
    assert memory_revision(current) == second_revision


async def test_persistent_blank_update_is_rejected_without_mutation() -> None:
    """Backend validation independently prevents a blank editor save."""
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    created = await memory.async_add(
        "user-7", "Driving lessons are one hour.", "work", "explicit"
    )
    memory_id = created["memory"]["memory_id"]
    original = (await memory.async_list("user-7"))[0]
    revision = memory_revision(original)

    with pytest.raises(ValueError, match="content must be 1 to"):
        await memory.async_update(
            "user-7", memory_id, content="   ", expected_revision=revision
        )

    current = (await memory.async_list("user-7"))[0]
    assert current.content == "Driving lessons are one hour."
    assert memory_revision(current) == revision


def test_websocket_schema_accepts_rich_edit_controls():
    payload = {
        "id": 1,
        "type": management_ui.WS_COMMAND,
        "section": "memories",
        "action": "update",
        "entry_id": "entry-1",
        "subentry_id": "agent-1",
        "scope_id": "user:user-7",
        "target_scope_id": "shared:household",
        "memory_id": "m",
        "subject": "Bins",
        "key": "bins.day",
        "valid_from": "2026-09-01T00:00:00Z",
        "clear_fields": [],
        "expected_revision": "a" * 64,
    }
    assert management_ui.websocket_management._ws_schema(payload) == payload


async def test_unchanged_edit_preserves_revision_and_timestamp(store):
    await command("add", content="Fact remains true")
    original = (await command("list"))["memories"][0]
    result = await command("update", memory_id=original["memory_id"], expected_revision=original["revision"])
    assert result["memory"] == original
    assert "last_confirmed_at" not in result["memory"]
    assert "importance" not in result["memory"]


@pytest.mark.parametrize(
    "scope", ["device:kitchen", "conversation:session", "__anonymous__"]
)
async def test_temporary_clear_rejects_non_owner_scopes(monkeypatch, scope):
    get = AsyncMock()
    monkeypatch.setattr(management_ui, "async_get_temporary_memory", get)
    with pytest.raises(HomeAssistantError):
        await command("temporary_clear", admin=True, scope_id=scope, confirm=True)
    get.assert_not_awaited()


@pytest.mark.parametrize("destination", ["user:user-7", "shared:household"])
async def test_temporary_add_from_legacy_view_uses_selected_owner(
    monkeypatch, destination
):
    """Creation authorizes its destination rather than its unrelated source view."""
    manager = SimpleNamespace(
        async_add_owned=AsyncMock(
            return_value={"status": "created", "memory": {"memory_id": "created"}}
        )
    )
    monkeypatch.setattr(
        management_ui, "async_get_temporary_memory", AsyncMock(return_value=manager)
    )
    check_user = AsyncMock()
    monkeypatch.setattr(management_ui, "_require_existing_user_destination", check_user)
    result = await command(
        "temporary_add",
        admin=True,
        scope_id="__anonymous__",
        target_scope_id=destination,
        content="New fact",
        expires_at="2099-01-01T00:00:00Z",
    )
    assert result["scope_id"] == destination
    assert check_user.await_count == 1
    assert check_user.await_args.args[1] == destination
    manager.async_add_owned.assert_awaited_once_with(
        destination, "New fact", "2099-01-01T00:00:00Z", "general"
    )


@pytest.mark.parametrize(
    "action",
    ["temporary_list", "temporary_update", "temporary_delete", "temporary_clear"],
)
async def test_temporary_existing_operations_cannot_redirect_legacy_scope(
    monkeypatch, action
):
    get = AsyncMock()
    monkeypatch.setattr(management_ui, "async_get_temporary_memory", get)
    with pytest.raises(HomeAssistantError, match="Personal or Shared"):
        await command(
            action,
            admin=True,
            scope_id="__anonymous__",
            target_scope_id="user:user-7",
            memory_id="other",
            confirm=True,
        )
    get.assert_not_awaited()


@pytest.mark.parametrize("scope", ["user:user-7", "shared:household"])
async def test_management_sensitive_content_keeps_revision_and_owner_checks(store, scope):
    await command(
        "add", admin=True, scope_id=scope,
        content="The Wi-Fi password is synthetic-management-value.",
        category="password: synthetic-category", subject="medical diagnosis: synthetic-condition",
        key="sk-synthetic-management123",
    )
    [record] = (await command("list", admin=True, scope_id=scope))["memories"]
    assert record["source"] == "explicit"
    result = await command(
        "update", admin=True, scope_id=scope, memory_id=record["memory_id"],
        expected_revision=record["revision"], content="The gate PIN is 2468.",
    )
    assert result["memory"]["subject"] == record["subject"]
    assert result["memory"]["content"] == "The gate PIN is 2468."
    with pytest.raises(ValueError, match="changed since"):
        await command(
            "update", admin=True, scope_id=scope, memory_id=record["memory_id"],
            expected_revision=record["revision"], content="Stale update",
        )
    with pytest.raises(HomeAssistantError, match="not available"):
        await command("list", scope_id="user:other")


async def test_display_failure_preserves_private_memory_receipt_and_next_edit(
    store, monkeypatch
):
    """The saved revision still works if HA cannot format the receipt's dates."""
    from custom_components.extended_openai_conversation_responses import (
        management_browser,
    )

    first = (await command("add", content="Recycling on Tuesday"))["memory"]
    with monkeypatch.context() as fault:
        formatter = Mock(side_effect=OverflowError)
        fault.setattr(management_browser, "parse_datetime", formatter)
        result = await command(
            "update",
            memory_id=first["memory_id"],
            expected_revision=first["revision"],
            content="Recycling on Friday",
        )
    formatter.assert_called_once()
    saved = result["memory"]
    assert result["status"] == "updated"
    assert saved["content"] == "Recycling on Friday"
    assert saved["revision"] != first["revision"]
    assert "scope_id" not in saved and "scope" not in saved
    assert (await command("list"))["memories"] == [saved]
    edited = await command(
        "update",
        memory_id=saved["memory_id"],
        expected_revision=saved["revision"],
        content="Recycling on Thursday",
    )
    assert edited["status"] == "updated"
    assert edited["memory"]["content"] == "Recycling on Thursday"
