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
@pytest.mark.parametrize(
    "cut", ["committed", "partial-tail", "lost-ack", "recovery-rewrite", "lost-base"]
)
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
    expected = [first.user_text]
    if cut == "recovery-rewrite":
        initial = path.read_bytes()
        fast_offset = await storage.async_partition_tail_offset(month)
        assert fast_offset is not None
        fast = await record("An already acknowledged fast append")
        expected.append(fast.user_text)
        assert path.read_bytes()[:fast_offset] == initial[:fast_offset]
    original = path.read_bytes()
    offset = await storage.async_partition_tail_offset(month)
    assert offset is not None
    native_append = conversation_archive._append_archive_partition
    next_text = "A new retained fact: café\n東京"

    def interrupt(path, key, offset, turn):
        if cut == "lost-base":
            with path.open("r+b") as stream:
                stream.truncate(offset - 1)
                stream.flush()
                os.fsync(stream.fileno())
        elif cut in {"partial-tail", "recovery-rewrite"}:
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
        # A plain version-1 Store reader still sees both records.
        assert len((await storage.async_load_partition(month))["turns"]) == 2
    else:
        with monkeypatch.context() as patch:
            patch.setattr(conversation_archive, "_append_archive_partition", interrupt)
            with pytest.raises(OSError, match="interrupted append"):
                await record(next_text)
        assert (await storage.async_load_metadata())["pending_append"]["tail_offset"] == offset

    if cut == "lost-base":
        metadata_path = Path(storage._metadata.path)
        saved_journal = metadata_path.read_bytes()
        truncated = path.read_bytes()
        assert truncated == original[: offset - 1]
        for _ in range(2):
            _, fresh = new_archive()
            with pytest.raises(ValueError, match="missing its last turn"):
                await fresh.async_initialize()
            assert path.read_bytes() == truncated
            assert metadata_path.read_bytes() == saved_journal
        return

    expected.append(next_text)
    if cut == "recovery-rewrite":
        recovering_storage, recovering = new_archive()
        torn = path.read_bytes()
        assert torn[:offset] == original[:offset]

        async def preserve_tail_evidence(partition):
            pytest.fail(f"Loaded torn partition {partition} through the HA Store")

        async def stop_after_partition_rewrite(data):
            assert "pending_append" not in data
            reserialized = path.read_bytes()
            assert reserialized[:offset] != torn[:offset]
            assert [record["user_text"] for record in json.loads(reserialized)["data"]["turns"]] == expected
            raise OSError("interrupted recovery")

        with monkeypatch.context() as patch:
            patch.setattr(recovering_storage, "async_load_partition", preserve_tail_evidence)
            patch.setattr(recovering_storage, "async_save_metadata", stop_after_partition_rewrite)
            with pytest.raises(OSError, match="interrupted recovery"):
                await recovering.async_initialize()
        assert (await recovering_storage.async_load_metadata())["pending_append"]["tail_offset"] == offset
        applied = path.read_bytes()
        conflict = applied.replace(b"A new retained fact", b"A mismatched fact")
        assert conflict != applied
        path.write_bytes(conflict)
        _, conflicting = new_archive()
        with pytest.raises(ValueError, match="does not contain the journaled append"):
            await conflicting.async_initialize()
        assert path.read_bytes() == conflict
        assert "pending_append" in await recovering_storage.async_load_metadata()
        path.write_bytes(applied)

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
    assert [turn["user_text"] for turn in (await fresh.async_backup_data())["turns"]] == expected
    if cut == "recovery-rewrite":
        continued = await fresh.async_record_turn(
            session.session_id, run_id=None, user_text="Recording resumes",
            assistant_text="An answer", successful=True,
        )
        assert [turn["user_text"] for turn in (await fresh.async_backup_data())["turns"]] == [
            *expected, continued.user_text,
        ]
        assert "pending_append" not in await fresh_storage.async_load_metadata()

    await fresh.async_make_private(session.session_id)
    assert (await fresh.async_backup_data())["turns"] == []
    assert not path.exists() or b"A new retained fact" not in path.read_bytes()
