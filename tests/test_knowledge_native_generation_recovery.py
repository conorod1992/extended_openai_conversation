"""Exercise legacy Knowledge disk generations and advisory Repairs failures."""

import json
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import knowledge, storage_repairs
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from tests.test_knowledge_availability import _stored_source


def _write_native(storage, version, minor, data):
    store = storage._store
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    file = json.dumps(
        {"version": version, "minor_version": minor, "key": store.key, "data": data}
    ).encode()
    path.write_bytes(file)
    return path, file


@pytest.mark.parametrize("major", [0, 1])
async def test_knowledge_loads_legacy_generation_and_upgrades_at_real_mutation(
    hass, major
):
    storage = knowledge.HomeAssistantKnowledgeStorage(hass, "entry", "agent")
    path, original = _write_native(
        storage, major, 1, [_stored_source(enabled_marker=None)]
    )
    library = knowledge.KnowledgeLibrary(storage)
    await library.async_initialize()
    [source] = await library.async_list()
    assert source["enabled"] is True
    assert path.read_bytes() == original

    await library.async_update(source["source_id"], title="Updated reference")
    saved = json.loads(path.read_bytes())
    assert saved["version"] == knowledge.STORAGE_VERSION
    assert saved["data"]["sources"][0]["title"] == "Updated reference"


async def test_bad_same_major_minor_migration_preserves_native_evidence(hass):
    storage = knowledge.HomeAssistantKnowledgeStorage(hass, "entry", "agent")
    path, original = _write_native(storage, knowledge.STORAGE_VERSION, 0, [])
    library = knowledge.KnowledgeLibrary(storage)
    with pytest.raises(StorageRepairRequired, match="Knowledge"):
        await library.async_initialize()
    assert not library.initialized
    assert path.read_bytes() == original


async def test_knowledge_retries_repairs_notification_without_reloading_data(
    hass, caplog, monkeypatch
):
    storage = knowledge.HomeAssistantKnowledgeStorage(hass, "entry", "agent")
    await storage.async_save({"sources": [_stored_source(), {"title": "Damaged"}]})
    path = Path(storage._store.path)
    original = path.read_bytes()
    report = Mock(side_effect=[OSError("private"), OSError("private"), None])
    monkeypatch.setattr(storage_repairs, "set_storage_repair", report)
    library = knowledge.KnowledgeLibrary(storage)
    for _ in range(4):
        await library.async_initialize()
        assert library.initialized
        assert library.needs_storage_repair
        assert len(await library.async_list()) == 1
        assert path.read_bytes() == original
    assert report.call_count == 3
    assert all(call.args[-2:] == ("knowledge", True) for call in report.call_args_list)
    assert (
        sum(
            record.levelno == logging.WARNING
            and "Unable to update Knowledge Repairs issue" in record.message
            for record in caplog.records
        )
        == 1
    )
    assert "private" not in caplog.text
