"""Cover recoverable Knowledge corruption and bounded source paging."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import knowledge
from custom_components.extended_openai_conversation_responses.persistence_hardening import (
    StorageRepairRequired,
)
from tests.test_knowledge import FakeStorage, _library


async def test_malformed_creation_fingerprint_preserves_original_store():
    storage = FakeStorage()
    initial = await _library(storage)
    await initial.async_create("Readable", "", "Garden notes")
    await initial.async_create("Damaged", "", "Garage notes")
    bad = next(item for item in storage.data["sources"] if item["title"] == "Damaged")
    bad["creation_fingerprint"] = "incomplete"
    storage.data["deleted_creation_receipts"] = []

    document = deepcopy(storage.data)
    restored = await _library(storage)
    assert [item["title"] for item in await restored.async_list()] == ["Readable"]
    with pytest.raises(StorageRepairRequired, match="Knowledge"):
        await restored.async_backup_data()
    assert storage.data == document


async def test_section_rejects_wire_budget_too_small_for_even_one_character(
    monkeypatch,
):
    library = await _library()
    item = await library.async_create("Large title", "Long metadata", "Visible content")
    monkeypatch.setattr(knowledge, "MAX_MODEL_TOOL_RESULT_CHARACTERS", 32)
    with pytest.raises(ValueError, match="metadata exceeds model output budget"):
        await library.async_get_section(item.source_id)
    assert (await library.async_get_section(item.source_id, 200))["content"] == ""


def test_chunk_building_does_not_index_whitespace_only_regions():
    fragment = " " * (knowledge.CHUNK_SIZE * 2) + "Visible notes"
    chunks = knowledge._split_chunks(fragment)
    assert [text for _, text in chunks] == ["Visible notes"]
