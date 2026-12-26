"""Core stores and fresh disk readers share the per-instance test directory."""

import asyncio
import errno
import json
from pathlib import Path
import threading

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from tests.ha_store_test_helpers import (
    invalidate_store_cache,
    prepared_disk_write_boundary,
)
from tests_real_ha.native_storage import hass_storage  # noqa: F401
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401

from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.strict_store import (
    PropagatingWriteStore,
)
from custom_components.extended_openai_conversation_responses.usage import _UsageStore
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError


@pytest.mark.parametrize("kind", [PropagatingWriteStore, _UsageStore])
@pytest.mark.usefixtures("real_store_io")
async def test_immediate_eoai_saves_reach_disk(hass, tmp_path, kind):
    """Cover both write callback overrides, including the agent maintenance gate."""
    key = f"immediate-{kind.__name__}"
    store = kind(hass, 1, key).bind_agent("test-entry", "test-agent")
    path = tmp_path / ".storage" / key
    for generation in (1, 2):
        data = {"generation": generation}
        await store.async_save(data)
        assert (
            json.loads(await hass.async_add_executor_job(path.read_bytes))["data"]
            == data
        )
        invalidate_store_cache(store)
        assert await kind(hass, 1, key).async_load() == data


@pytest.mark.usefixtures("real_store_io")
async def test_core_config_store_and_fresh_reader_share_physical_path(hass, tmp_path):
    """Early-created Core storage must persist where restore verification reads."""
    store = hass.config_entries._store
    path = tmp_path / ".storage" / "core.config_entries"
    assert Path(hass.config.config_dir) == tmp_path
    assert Path(store.path) == path

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Fixture storage owner",
        data={"fixture_marker": "entry-data"},
        subentries_data=[
            {
                "subentry_type": "conversation",
                "title": "Fixture storage subentry",
                "data": {"fixture_marker": "subentry-data"},
                "unique_id": None,
            }
        ],
    )
    entry.add_to_hass(hass)
    await store.async_save(hass.config_entries._data_to_save())

    # Read the actual file independently of Store's pending-data/cache paths.
    envelope = json.loads(await hass.async_add_executor_job(path.read_bytes))
    assert envelope["key"] == store.key == "core.config_entries"
    assert envelope["version"] == store.version
    persisted_entry = next(
        item
        for item in envelope["data"]["entries"]
        if item["entry_id"] == entry.entry_id
    )
    assert persisted_entry["title"] == entry.title
    assert persisted_entry["data"] == {"fixture_marker": "entry-data"}
    assert persisted_entry["subentries"] == [
        subentry.as_dict() for subentry in entry.subentries.values()
    ]

    verifier = Store(hass, store.version, store.key, minor_version=store.minor_version)
    assert Path(verifier.path) == path
    assert await verifier.async_load() == envelope["data"]

    await store.async_remove()
    with pytest.raises(FileNotFoundError):
        await hass.async_add_executor_job(path.read_bytes)
    after_removal = Store(
        hass, store.version, store.key, minor_version=store.minor_version
    )
    assert await after_removal.async_load() is None


@pytest.mark.parametrize("serialize_in_event_loop", [False, True])
@pytest.mark.parametrize("atomic", [False, True])
@pytest.mark.parametrize("after_write", [False, True])
@pytest.mark.usefixtures("real_store_io")
async def test_prepared_write_fault_preserves_native_disk_semantics(
    hass, monkeypatch, serialize_in_event_loop, atomic, after_write
):
    """Failure timing is proved by physical bytes and a fresh native reader."""
    store = PropagatingWriteStore(
        hass,
        1,
        "prepared-fault",
        atomic_writes=atomic,
        serialize_in_event_loop=serialize_in_event_loop,
    )
    sibling = PropagatingWriteStore(hass, 1, "unrelated-writer")
    await store.async_save({"marker": "original"})
    await sibling.async_save({"marker": "sibling"})
    path = Path(store.path)
    original = path.read_bytes()
    writer, name = prepared_disk_write_boundary(store)
    native = getattr(writer, name)
    reached = []

    def fail(mode, data):
        envelope = json.loads(data)
        assert envelope["key"] == store.key
        assert envelope["version"] == 1
        reached.append(envelope["data"])
        if after_write:
            native(mode, data)
        raise WriteError("Injected disk failure") from OSError(errno.EIO, "injected")

    with monkeypatch.context() as fault:
        fault.setattr(writer, name, fail)
        await sibling.async_save({"marker": "unaffected"})
        with pytest.raises(OSError, match="Private storage write failed") as error:
            await store.async_save({"marker": "attempted λ"})
        assert error.value.errno == errno.EIO
    assert reached == [{"marker": "attempted λ"}]
    expected = {"marker": "attempted λ" if after_write else "original"}
    assert json.loads(path.read_bytes())["data"] == expected
    assert (path.read_bytes() == original) is (not after_write)
    assert json.loads(Path(sibling.path).read_bytes())["data"] == {
        "marker": "unaffected"
    }
    assert await PropagatingWriteStore(hass, 1, store.key).async_load() == expected
    await store.async_save({"marker": "recovered"})
    assert await PropagatingWriteStore(hass, 1, store.key).async_load() == {
        "marker": "recovered"
    }


@pytest.mark.parametrize("serialize_in_event_loop", [False, True])
@pytest.mark.usefixtures("real_store_io")
async def test_prepared_write_gate_waits_for_native_disk_settlement(
    hass, monkeypatch, serialize_in_event_loop
):
    """Holding the actual writer cannot acknowledge or change its file early."""
    store = PropagatingWriteStore(
        hass,
        1,
        "prepared-held",
        atomic_writes=True,
        serialize_in_event_loop=serialize_in_event_loop,
    )
    sibling = PropagatingWriteStore(hass, 1, "prepared-held-sibling")
    await store.async_save({"marker": "original"})
    path = Path(store.path)
    original = path.read_bytes()
    writer, name = prepared_disk_write_boundary(store)
    native = getattr(writer, name)
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    reached = []

    def held(mode, data):
        reached.append(json.loads(data)["data"])
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(10), "Native write was not released"
        return native(mode, data)

    with monkeypatch.context() as fault:
        fault.setattr(writer, name, held)
        task = asyncio.create_task(store.async_save({"marker": "released"}))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not task.done()
            assert path.read_bytes() == original
            await sibling.async_save({"marker": "unaffected"})
            assert json.loads(Path(sibling.path).read_bytes())["data"] == {
                "marker": "unaffected"
            }
            release.set()
            await task
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    assert reached == [{"marker": "released"}]
    assert json.loads(path.read_bytes())["data"] == {"marker": "released"}
    assert await PropagatingWriteStore(hass, 1, store.key).async_load() == {
        "marker": "released"
    }
    await store.async_save({"marker": "next"})
    assert json.loads(path.read_bytes())["data"] == {"marker": "next"}


@pytest.mark.usefixtures("real_store_io")
async def test_store_cache_invalidation_uses_native_owner_and_only_target_key(hass):
    """A primed native cache must not hide the read fault's physical boundary."""
    from homeassistant.helpers.storage import get_internal_store_manager

    target = Store(hass, 1, "cache-fault-target")
    sibling = Store(hass, 1, "cache-fault-sibling")

    def seed(store, marker):
        path = Path(store.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "key": store.key,
                    "version": 1,
                    "minor_version": 1,
                    "data": {"marker": marker},
                }
            ),
            encoding="utf-8",
        )

    seed(target, "cached")
    seed(sibling, "sibling-cached")
    cache = get_internal_store_manager(hass)
    await cache.async_initialize()
    await cache.async_preload([target.key, sibling.key])
    cached = cache.async_fetch(target.key)
    assert cached and cached[0] and cached[1]["data"] == {"marker": "cached"}
    await cache.async_preload([target.key])
    seed(target, "disk")
    seed(sibling, "sibling-disk")
    invalidate_store_cache(target)
    assert await Store(hass, 1, target.key).async_load() == {"marker": "disk"}
    assert await Store(hass, 1, sibling.key).async_load() == {
        "marker": "sibling-cached"
    }


@pytest.mark.parametrize("section", ["memories", "request_rules"])
@pytest.mark.parametrize(
    "stage", ["callback_type", "callback_io", "writer_io", "after_commit", "read_only"]
)
@pytest.mark.usefixtures("real_store_io")
async def test_failed_edit_never_piggybacks_on_unrelated_save(
    hass, tmp_path, hass_ws_client, monkeypatch, section, stage
):
    """Compare the public view with actual files before, after and at shutdown."""
    from tests.test_store_ambiguous_acknowledgement import _rule
    from tests_real_ha.test_management_backend_acceptance import (
        _admin_client,
        _conversation_subentry,
        _entry,
        _management_response,
        _setup_entry,
    )

    from custom_components.extended_openai_conversation_responses.storage_namespaces import (
        MEMORY_PREFIX,
        REQUEST_RULES_PREFIX,
    )

    entry = _entry()
    await _setup_entry(hass, entry)
    await hass.async_start()
    client = await _admin_client(hass, hass_ws_client)
    memory = section == "memories"
    prefix = MEMORY_PREFIX if memory else REQUEST_RULES_PREFIX
    key = f"{prefix}.{entry.entry_id}.{_conversation_subentry(entry).subentry_id}"
    file = tmp_path / ".storage" / key
    field, collection = ("content", "memories") if memory else ("id", "rules")

    async def call(action, **payload):
        return await _management_response(
            client, entry=entry, section=section, action=action, **payload
        )

    async def add(label):
        if memory:
            return await call("add", content=label, category="acceptance")
        return await call("create", rule=_rule(label, label, label, 0))

    def disk():
        payload = json.loads(file.read_bytes())["data"]
        return {row[field] for row in payload[collection]}

    async def verify(expected):
        result = await call("list")
        assert result["success"]
        visible = {row[field] for row in result["result"][collection]}
        assert visible == expected == await hass.async_add_executor_job(disk)

    assert (await add("seed-record"))["success"]
    await verify({"seed-record"})
    method = "_async_write_data" if stage == "writer_io" else "_async_handle_write_data"
    original = getattr(Store, method)
    hits = []

    async def interrupted(self, *args, **kwargs):
        if self.key != key:
            return await original(self, *args, **kwargs)
        hits.append(self)
        if stage == "read_only":
            # The native handler consumes the pending slot and returns normally.
            fault.setattr(self, "_read_only", True)
            return await original(self, *args, **kwargs)
        if stage == "after_commit":
            await original(self, *args, **kwargs)
        if stage == "callback_type":
            raise TypeError("private callback payload")
        raise OSError("private write payload")

    with monkeypatch.context() as fault:
        fault.setattr(Store, method, interrupted)
        failed = await add("uncertain-record")
    assert not failed["success"]
    assert failed["error"]["code"] == "eoai_mutation_uncertain"
    assert "private" not in str(failed)
    assert "check what was saved" in failed["error"]["message"]
    if stage == "read_only":
        assert "read-only" in failed["error"]["message"]
    [store] = hits
    assert store._data is None
    expected = {"seed-record"}
    if stage == "after_commit":
        expected.add("uncertain-record")
    await verify(expected)
    assert (await add("independent-record"))["success"]
    expected.add("independent-record")
    await verify(expected)
    await client.close()
    await hass.async_stop()
    assert disk() == expected


@pytest.mark.parametrize("kind", [PropagatingWriteStore, _UsageStore])
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("fail_write", [False, True])
@pytest.mark.usefixtures("real_store_io")
async def test_checkpoint_cannot_hide_the_result_of_an_explicit_save(
    hass, tmp_path, monkeypatch, kind, bound, fail_write
):
    """A queued delayed job must not hide a disk failure from a later edit."""
    store = kind(hass, 1, "overlap")
    if bound:
        store.bind_agent("overlap-entry", "overlap-agent")
    path = tmp_path / ".storage" / store.key
    old, edit = {"generation": 1}, {"generation": 3}
    await store.async_save(old)
    store.async_delay_save(lambda: {"generation": 2}, 3600)
    native = Store._async_handle_write_data
    queued, direct = asyncio.Event(), asyncio.Event()
    calls = []

    writer = Store._async_write_data

    async def write(self, data):
        calls.append(data["data"])
        if fail_write:
            raise OSError("deliberate write failure")
        await writer(self, data)

    async def observe(self, *args):
        (direct if self._data.get("data") is edit else queued).set()
        await native(self, *args)

    with monkeypatch.context() as fault:
        fault.setattr(Store, "_async_handle_write_data", observe)
        fault.setattr(Store, "_async_write_data", write)
        async with store._write_lock:
            callback = asyncio.create_task(store._async_handle_write_data())
            await asyncio.wait_for(queued.wait(), 5)
            request = asyncio.create_task(store.async_save(edit))
            await asyncio.wait_for(direct.wait(), 5)
        checkpoint, result = await asyncio.gather(
            callback, request, return_exceptions=True
        )
    assert calls == [edit]
    expected = old if fail_write else edit
    assert (
        json.loads(await hass.async_add_executor_job(path.read_bytes))["data"]
        == expected
    )
    if fail_write:
        assert isinstance(result, OSError), (checkpoint, result)
    else:
        assert checkpoint is result is None
    assert store._receipt is None
    assert await store.async_load() == expected
    await store.async_save({"generation": 4})
    assert await kind(hass, 1, store.key).async_load() == {"generation": 4}
