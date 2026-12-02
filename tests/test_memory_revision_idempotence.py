"""Updating a saved Memory with its existing value keeps its revision stable."""

import pytest

from custom_components.extended_openai_conversation_responses.memory import (
    memory_revision,
)
from tests.test_memory import FakeStorage, _memory


@pytest.mark.parametrize("field", ["content", "category", "subject"])
async def test_reapplying_existing_memory_value_keeps_revision_after_restart(
    freezer, field
):
    freezer.move_to("2026-12-01T22:00:00Z")
    storage = FakeStorage()
    memory = await _memory(storage)
    fields = {"content": "Water tomatoes", "category": "garden", "subject": "Tomatoes"}
    _, before = await memory.async_add_record("alice", **fields, source="explicit")
    revision = memory_revision(before)
    freezer.move_to("2026-12-02T22:00:00Z")

    same = await memory.async_update(
        "alice", before.memory_id, **{field: fields[field]}, expected_revision=revision
    )
    assert same == before
    restarted = await _memory(storage)
    changed = await restarted.async_update(
        "alice",
        before.memory_id,
        content="Water tomatoes on Thursday",
        expected_revision=revision,
    )
    assert memory_revision(changed) != revision
    assert changed.updated_at != before.updated_at
