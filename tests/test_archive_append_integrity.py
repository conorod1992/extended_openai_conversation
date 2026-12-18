"""Only append in place to the exact private Store selected by the journal."""

import json
import os

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
)

pytestmark = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"), reason="POSIX private Store fast path"
)


@pytest.fixture
def partition(tmp_path):
    path = tmp_path / "month"
    path.write_text(
        json.dumps(
            {
                "version": archive._PARTITION_STORAGE_VERSION,
                "minor_version": 1,
                "key": "month",
                "data": {"turns": [{"id": "first"}]},
            }
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    assert archive._archive_partition_tail_offset(path, "month") is not None
    return path


@pytest.mark.parametrize(
    "damage",
    [
        "public",
        "wrong-key",
        "wrong-version",
        "no-turns",
        "invalid-json",
        "symlink",
        "empty",
    ],
)
def test_untrusted_partitions_cannot_use_fast_append(partition, damage):
    if damage == "public":
        partition.chmod(0o644)
    elif damage == "symlink":
        link = partition.with_name("link")
        link.symlink_to(partition)
        partition = link
    elif damage == "invalid-json":
        partition.write_bytes(b'broken "turns": [{}]}}')
    else:
        data = json.loads(partition.read_bytes())
        if damage == "wrong-key":
            data["key"] = "other"
        elif damage == "wrong-version":
            data["version"] += 1
        elif damage == "no-turns":
            data["data"] = {}
        else:
            data["data"]["turns"] = []
        partition.write_text(json.dumps(data), encoding="utf-8")
    assert archive._archive_partition_tail_offset(partition, "month") is None


def test_replaced_partition_is_never_overwritten_at_old_offset(partition):
    offset = archive._archive_partition_tail_offset(partition, "month")
    archive._append_archive_partition(partition, "month", offset, {"id": "second"})
    updated = partition.read_bytes()
    with pytest.raises(OSError, match="journaled append offset"):
        archive._append_archive_partition(partition, "month", offset, {"id": "stale"})
    assert partition.read_bytes() == updated
    assert json.loads(updated)["data"]["turns"] == [{"id": "first"}, {"id": "second"}]
