"""Broadcast sends stay unavailable while their saved settings are uncertain."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import intercom
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import storage
from homeassistant.util.file import WriteError
from tests.test_memory import FakeStorage


async def test_failed_atomic_replace_keeps_confirmed_broadcast_settings(hass, monkeypatch):
    manager = intercom.IntercomManager(hass)
    await manager.async_initialize()
    await manager.async_set_enabled(True)
    path = Path(manager._store.path)
    original = path.read_bytes()
    replace = storage.write_utf8_file_atomic
    fail = False

    def writer(*args, **kwargs):
        if fail:
            raise WriteError("atomic replace failed")
        return replace(*args, **kwargs)

    monkeypatch.setattr(storage, "write_utf8_file_atomic", writer)
    fail = True
    with pytest.raises(OSError, match="could not be persisted"):
        await manager.async_set_enabled(False)
    assert path.read_bytes() == original
    assert manager.enabled
    fail = False
    await manager.async_set_enabled(False)
    assert not manager.enabled and path.read_bytes() != original
    await manager.async_shutdown()


@pytest.mark.parametrize("setting", ["master", "voice"])
async def test_broadcast_reloads_authoritative_settings_before_retry(
    hass, monkeypatch, setting
):
    manager = intercom.IntercomManager(hass)
    before = {
        "enabled": True,
        "builtin_voice_command": True,
        "future_option": "preserve",
    }
    store = FakeStorage(before)
    manager._store = store
    await manager.async_initialize()
    load = store.async_load

    with monkeypatch.context() as fault:
        fail = AsyncMock(
            side_effect=OSError("configuration storage temporarily unavailable")
        )
        fault.setattr(store, "async_save", fail)
        fault.setattr(store, "async_load", fail)
        with pytest.raises(OSError, match="storage temporarily unavailable"):
            await manager.async_set_enabled(False)
        assert not manager.enabled and manager._settings_recovery_pending
        with pytest.raises(HomeAssistantError, match="Broadcast is disabled"):
            await manager.async_send("This must never be dispatched", whole_home=True)
        assert store.data == before

    readback = AsyncMock(wraps=load)
    monkeypatch.setattr(store, "async_load", readback)
    if setting == "master":
        await manager.async_set_enabled(False)
        expected = {**before, "enabled": False}
    else:
        await manager.async_set_builtin_voice_command(False)
        expected = {**before, "builtin_voice_command": False}
    readback.assert_awaited_once()
    assert store.data == expected
    assert manager.enabled is expected["enabled"]
    assert manager.builtin_voice_command is expected["builtin_voice_command"]
    assert not manager._settings_recovery_pending
    hass.services.async_call.assert_not_awaited()
    await manager.async_shutdown()


@pytest.mark.parametrize(
    ("invalid", "error"),
    [
        ("syntax", "Invalid Broadcast operation identifier"),
        ("window", "Invalid Broadcast retry window"),
        ("anonymous", "requires an authenticated user"),
    ],
)
async def test_invalid_broadcast_retry_does_not_reserve_admission(
    hass, monkeypatch, invalid, error
):
    manager = intercom.IntercomManager(hass)
    now = 100
    monkeypatch.setattr(intercom, "time", SimpleNamespace(monotonic=lambda: now))
    deadline = now + (intercom.RETRY_WINDOW_SECONDS + 1 if invalid == "window" else 2)
    operation = f"{manager._retry_epoch}:{deadline}:{'a' * 32}"
    if invalid == "syntax":
        operation = "missing-server-epoch"
    send = AsyncMock()
    monkeypatch.setattr(manager, "async_send", send)
    with pytest.raises(HomeAssistantError, match=error):
        await manager.async_send_once(
            "test message",
            operation_id=operation,
            whole_home=True,
            entity_ids=[],
            context=Context(user_id=None if invalid == "anonymous" else "alice"),
        )
    send.assert_not_awaited()
    assert not manager._retry_admissions
    await manager.async_shutdown()


async def test_broadcast_retry_window_is_checked_again_under_admission_lock(
    hass, monkeypatch
):
    manager = intercom.IntercomManager(hass)
    now = 100
    monkeypatch.setattr(intercom, "time", SimpleNamespace(monotonic=lambda: now))
    operation = f"{manager._retry_epoch}:102:{'a' * 32}"
    send = AsyncMock()
    monkeypatch.setattr(manager, "async_send", send)
    async with manager._retry_lock:
        pending = asyncio.create_task(
            manager.async_send_once(
                "test message",
                operation_id=operation,
                whole_home=True,
                entity_ids=[],
                context=Context(user_id="alice"),
            )
        )
        await asyncio.sleep(0)
        assert not pending.done()
        now = 102
    with pytest.raises(intercom.BroadcastRetryExpired, match="no longer available"):
        await pending
    send.assert_not_awaited()
    assert not manager._retry_admissions
    await manager.async_shutdown()
