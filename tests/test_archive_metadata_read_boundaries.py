"""Archive metadata keeps disk evidence across failed reads and migrations."""

import json
from pathlib import Path

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
)
from homeassistant.helpers.storage import Store


async def test_metadata_read_failure_does_not_turn_existing_archive_into_empty(
    hass, monkeypatch
):
    storage = archive.HomeAssistantArchiveStorage(hass, "entry", "agent")
    original = {"sessions": [], "partitions": [], "active": {}}
    await storage.async_save_metadata(original)
    path = Path(storage._metadata.path)
    evidence = path.read_bytes()
    native_load = Store._async_load_data

    async def blocked_read(store):
        if store.key == storage._metadata.key:
            raise OSError("metadata temporarily unreadable")
        return await native_load(store)

    manager = archive.ConversationArchive(storage, "agent")
    with monkeypatch.context() as patch:
        patch.setattr(Store, "_async_load_data", blocked_read)
        with pytest.raises(OSError, match="metadata temporarily unreadable"):
            await manager.async_initialize()
        assert not manager.initialized
        assert path.read_bytes() == evidence

    await manager.async_initialize()
    assert manager.initialized
    assert path.read_bytes() == evidence


async def test_archive_version_zero_cannot_be_migrated_in_place(hass):
    storage = archive.HomeAssistantArchiveStorage(hass, "entry", "agent")
    path = Path(storage._metadata.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = json.dumps(
        {
            "version": 0,
            "minor_version": 1,
            "key": storage._metadata.key,
            "data": {"sessions": [], "partitions": [], "active": {}},
        }
    ).encode()
    path.write_bytes(evidence)

    manager = archive.ConversationArchive(storage, "agent")
    with pytest.raises(NotImplementedError):
        await manager.async_initialize()
    assert not manager.initialized
    assert path.read_bytes() == evidence
