"""A restore journal receipt requires file evidence, including during shutdown."""

from pathlib import Path

import pytest

from tests.ha_store_test_helpers import disk_write_boundary
from tests.malformed_json_corpus import DUPLICATE_JSON_KEYS, NONFINITE_JSON_NUMBERS

from custom_components.extended_openai_conversation_responses import restore_recovery
from custom_components.extended_openai_conversation_responses.restore_recovery import (
    _async_write_journal_verified,
    _journal_store,
    _JournalVerificationUnavailable,
    _UnreadableRestoreJournal,
)
from homeassistant.core import CoreState


async def test_pending_ram_candidate_is_not_disk_evidence(hass):
    store = _journal_store(hass, "entry", "agent")
    store._data = {"data": {"candidate": True}}
    assert await store.async_load() is None
    assert not Path(store.path).exists()


async def test_journal_readback_ignores_replaced_disk_generation(hass):
    store = _journal_store(hass, "entry", "agent")
    await store.async_save({"generation": 1})
    assert await store.async_load() == {"generation": 1}
    other = _journal_store(hass, "entry", "agent")
    await other.async_save({"generation": 2})
    assert await store.async_load() == {"generation": 2}


async def test_shutdown_save_finishes_on_disk_before_verification(hass):
    hass.state = CoreState.stopping
    store = _journal_store(hass, "entry", "agent")
    assert await _async_write_journal_verified(store, {"candidate": True})
    assert await _journal_store(hass, "entry", "agent").async_load() == {
        "candidate": True
    }
    assert store._data is None


async def test_shutdown_write_failure_cannot_be_verified_as_success(hass, monkeypatch):
    hass.state = CoreState.stopping
    store = _journal_store(hass, "entry", "agent")

    def fail(*_data):
        raise OSError("write failed")

    writer, write_name = disk_write_boundary(store)
    monkeypatch.setattr(writer, write_name, fail)
    with pytest.raises(_JournalVerificationUnavailable):
        await _async_write_journal_verified(store, {"candidate": True})
    assert await store.async_load() is None


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", "true"),
        ("minor_version", "1.0"),
        ("data", "null"),
        ("data", r'{"value":"\ud800"}'),
        *(("data", payload) for payload in DUPLICATE_JSON_KEYS),
        *(("data", f'{{"value":{number}}}') for number in NONFINITE_JSON_NUMBERS),
    ],
)
async def test_invalid_journal_wire_is_preserved(
    hass, monkeypatch, streaming, field, value
):
    if streaming:
        monkeypatch.setattr(restore_recovery, "_STREAM_JOURNAL_BYTES", 1)
    store = _journal_store(hass, "entry", "agent")
    fields = {
        "version": str(store.version),
        "minor_version": str(store.minor_version),
        "key": f'"{store.key}"',
        "data": "{}",
    }
    fields[field] = value
    evidence = (
        "{" + ",".join(f'"{key}":{raw}' for key, raw in fields.items()) + "}"
    ).encode()
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(evidence)
    with pytest.raises(_UnreadableRestoreJournal):
        await store.async_load()
    assert path.read_bytes() == evidence
