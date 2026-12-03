"""Native Archive append durability and compatibility across cold reads."""

import json
import os
from pathlib import Path
from threading import get_ident

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive,
)
from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ConversationArchive,
    HomeAssistantArchiveStorage,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401


@pytest.mark.usefixtures("real_store_io")
@pytest.mark.parametrize("cut", ["committed", "partial-tail", "lost-ack"])
async def test_archive_appends_retain_native_store_and_recover_after_interruption(hass, monkeypatch, cut):
    def new_archive():
        storage = HomeAssistantArchiveStorage(hass, "partition-append", "assistant")
        return storage, ConversationArchive(storage, "assistant")

    storage, archive = new_archive()
    await archive.async_initialize()
    owner = user_scope("sample", source="test")
    session = await archive.async_begin_session(
        "conversation:example", owner, "example", archive_enabled=True,
        shared_archive_enabled=False, inactivity_minutes=30,
    )

    async def record(text):
        return await archive.async_record_turn(
            session.session_id, run_id=None, user_text=text,
            assistant_text="An answer", successful=True,
        )

    first = await record("From the original monthly format")
    month = first.timestamp[:7]
    store = storage._partition_store(month)
    path = Path(store.path)
    original = path.read_bytes()
    offset = await storage.async_partition_tail_offset(month)
    assert offset is not None
    native_append = conversation_archive._append_archive_partition
    next_text = "A new retained fact: café\n東京"

    def interrupt(path, key, offset, turn):
        if cut == "partial-tail":
            with path.open("r+b") as stream:
                stream.seek(offset)
                stream.write(b',{"turn_id":"torn')
                stream.flush()
                os.fsync(stream.fileno())
        else:
            native_append(path, key, offset, turn)
        raise OSError("interrupted append")

    if cut == "committed":
        await record(next_text)
        saved = path.read_bytes()
        assert saved[:offset] == original[:offset]
        assert 0 < len(saved) - len(original) < 1024
        assert json.loads(saved)["version"] == json.loads(original)["version"] == 1
        # A plain version-1 Store reader still sees both records after rollback.
        assert len((await storage.async_load_partition(month))["turns"]) == 2
    else:
        with monkeypatch.context() as patch:
            patch.setattr(conversation_archive, "_append_archive_partition", interrupt)
            with pytest.raises(OSError, match="interrupted append"):
                await record(next_text)
        assert (await storage.async_load_metadata())["pending_append"]["tail_offset"] == offset

    main = get_ident()
    validate = conversation_archive._validated_turn
    seen = []

    def track(raw):
        seen.append(get_ident())
        return validate(raw)

    monkeypatch.setattr(conversation_archive, "_validated_turn", track)
    fresh_storage, fresh = new_archive()
    await fresh.async_initialize()
    assert len(seen) >= 2 and main not in seen[-2:]
    assert "pending_append" not in await fresh_storage.async_load_metadata()
    assert [turn["user_text"] for turn in (await fresh.async_backup_data())["turns"]] == [first.user_text, next_text]

    await fresh.async_make_private(session.session_id)
    assert (await fresh.async_backup_data())["turns"] == []
    assert not path.exists() or b"A new retained fact" not in path.read_bytes()
