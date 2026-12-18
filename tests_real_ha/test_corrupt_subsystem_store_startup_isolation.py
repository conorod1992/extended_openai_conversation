"""Real-HA startup isolation when one persisted subsystem store is corrupt."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import timedelta
import json
from pathlib import Path
from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import MockUser

from custom_components.extended_openai_conversation_responses import storage_repairs
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_CONVERSATION_CONTINUITY,
    CONF_KNOWLEDGE_ENABLED,
    CONF_TEMPORARY_MEMORY,
    CONVERSATION_CONTINUITY_USER,
    DOMAIN,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_BALANCED,
)
from custom_components.extended_openai_conversation_responses.knowledge import (
    KnowledgeLibrary,
    async_get_knowledge,
)
from custom_components.extended_openai_conversation_responses.persistence_hardening import StorageRepairRequired
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemory,
)
from custom_components.extended_openai_conversation_responses.usage import UsageManager
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import issue_registry
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from tests_real_ha.native_storage import hass_storage  # noqa: F401
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_knowledge_provider_wire_e2e import _chat_sse_text
from tests_real_ha.test_provider_wire_e2e import _install_wire, _speech

_USER_ID = "corrupt-store-user"
_SCOPE_ID = f"user:{_USER_ID}"
_TEMPORARY_MARKER = "Sibling temporary memory survives the corrupt knowledge store."
_KNOWLEDGE_MARKER = "knowledge-store-before-corruption"
_MANAGER_TYPES = (KnowledgeLibrary, TemporaryMemory, UsageManager)
_CORRUPT_CONTENT = '{"version": 2, "data": '

# pytest-homeassistant-custom-component normally replaces these Store methods with
# an in-memory storage harness. Capture Home Assistant's genuine methods at module
# import time so this one acceptance test can cross the real .storage boundary.
_REAL_STORE_ASYNC_LOAD = Store._async_load
_REAL_STORE_ASYNC_WRITE_DATA = Store._async_write_data
_REAL_STORE_ASYNC_REMOVE = Store.async_remove


@pytest.fixture
def _real_store_io(hass: HomeAssistant) -> Iterator[None]:
    """Temporarily restore genuine Store I/O without leaking past this test."""
    # Depend on hass so this fixture is torn down before HA and its storage-mocking
    # dependencies. A private MonkeyPatch context restores the fixture-provided Store
    # mocks immediately when this fixture exits, instead of waiting for the shared
    # monkeypatch fixture teardown and poisoning later tests with stale AsyncMocks.
    del hass
    with pytest.MonkeyPatch.context() as store_patch:
        store_patch.setattr(Store, "_async_load", _REAL_STORE_ASYNC_LOAD)
        store_patch.setattr(Store, "_async_write_data", _REAL_STORE_ASYNC_WRITE_DATA)
        store_patch.setattr(Store, "async_remove", _REAL_STORE_ASYNC_REMOVE)
        yield


def _system_prompt(request_body: dict[str, Any]) -> str:
    """Return the system prompt from one serialized Chat Completions request."""
    message = next(
        item for item in request_body["messages"] if item.get("role") == "system"
    )
    return str(message["content"])


def _purge_cached_managers(value: Any) -> None:
    """Remove cached subsystem managers recursively from Home Assistant data."""
    if isinstance(value, dict):
        for key, item in list(value.items()):
            if isinstance(item, _MANAGER_TYPES):
                del value[key]
            else:
                _purge_cached_managers(item)
    elif isinstance(value, list):
        for item in value:
            _purge_cached_managers(item)


def _contains_cached_manager(value: Any) -> bool:
    """Return whether a purged subsystem-manager instance remains nested here."""
    if isinstance(value, _MANAGER_TYPES):
        return True
    if isinstance(value, dict):
        return any(_contains_cached_manager(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_cached_manager(item) for item in value)
    return False


@pytest.mark.no_fail_on_log_exception
@pytest.mark.asyncio
async def test_corrupt_knowledge_store_on_fresh_setup_does_not_poison_siblings(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    _real_store_io: None,
) -> None:
    """One corrupt real Store is quarantined while sibling state cold-starts."""
    MockUser(id=_USER_ID, name="Corrupt Store User").add_to_hass(hass)

    entry = _make_entry(
        "Corrupt Store Isolation",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_CONVERSATION_CONTINUITY: CONVERSATION_CONTINUITY_USER,
            CONF_KNOWLEDGE_ENABLED: True,
            CONF_TEMPORARY_MEMORY: TEMPORARY_MEMORY_BALANCED,
        },
    )
    await _setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED

    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    assert agent._knowledge is not None
    assert agent._temporary_memory is not None
    assert agent._usage is not None

    subentry_id = agent.subentry.subentry_id
    old_knowledge = agent._knowledge
    old_temporary = agent._temporary_memory
    old_usage = agent._usage

    # Persist genuine state in the subsystem we will later corrupt and in a sibling
    # subsystem that must survive the same unload/cold-start boundary.
    await old_knowledge.async_create(
        "Pre-corruption knowledge",
        "Valid source persisted before simulating disk corruption.",
        f"The marker is {_KNOWLEDGE_MARKER}.",
    )
    expires_at = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    await old_temporary.async_add(
        _SCOPE_ID,
        _TEMPORARY_MARKER,
        expires_at,
        "acceptance",
        owner_scope_id=_SCOPE_ID,
    )
    await hass.async_block_till_done()

    knowledge_path = Path(old_knowledge._storage._store.path)
    assert await hass.async_add_executor_job(knowledge_path.exists)
    original = await hass.async_add_executor_job(knowledge_path.read_bytes)

    # Cross a genuine config-entry unload boundary first. Then evict subsystem-manager
    # objects from hass.data so the next setup cannot accidentally reuse warmed state.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert conversation.async_get_agent(hass, entry.entry_id) is None

    _purge_cached_managers(hass.data)
    assert not _contains_cached_manager(hass.data)

    # Damage the actual Home Assistant Store file, not an injected storage adapter.
    await hass.async_add_executor_job(
        knowledge_path.write_text, _CORRUPT_CONTENT, "utf-8"
    )

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    restarted = conversation.async_get_agent(hass, entry.entry_id)
    assert restarted is not None
    assert restarted is not agent

    # HA preserves malformed JSON and returns None. That does not establish an
    # authoritative empty generation. Keep the damaged feature unavailable while
    # healthy siblings and the agent itself remain usable.
    assert restarted._knowledge is None
    assert restarted._temporary_memory is not None
    assert restarted._temporary_memory is not old_temporary
    assert restarted._usage is not None
    assert restarted._usage is not old_usage

    statuses = hass.data[SUBSYSTEM_STATUS_KEY][(entry.entry_id, subentry_id)]
    issue_id = f"storage_repair_knowledge_{entry.entry_id}_{subentry_id}"
    assert issue_registry.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert statuses["knowledge"]["configured"] is True
    assert statuses["knowledge"]["status"] == "failed"
    assert statuses["knowledge"]["error_type"] == "StorageRepairRequired"
    assert statuses["temporary_memory"]["configured"] is True
    assert statuses["temporary_memory"]["status"] == "healthy"

    restored_temporary = await restarted._temporary_memory.async_active(
        _SCOPE_ID, owner_scope_id=_SCOPE_ID
    )
    assert [record.content for record in restored_temporary] == [_TEMPORARY_MARKER]

    # Prove the recovered fresh-start agent still completes a public HA Conversation
    # turn and that the healthy sibling Temporary Memory survived the disk boundary.
    wire = _install_wire(
        monkeypatch,
        restarted,
        [_chat_sse_text("The healthy subsystems are still available.")],
    )
    result = await conversation.async_converse(
        hass=hass,
        text="Are the remaining subsystems healthy?",
        conversation_id=None,
        context=Context(user_id=_USER_ID),
        language="en",
        agent_id=entry.entry_id,
    )

    assert _speech(result) == "The healthy subsystems are still available."
    assert len(wire.requests) == 1
    request_body = wire.requests[0]["body"]
    assert _TEMPORARY_MARKER in _system_prompt(request_body)

    # HA must preserve the malformed bytes in its quarantine file rather than silently
    # replacing them. The active path is moved aside during the real Store load.
    assert not await hass.async_add_executor_job(knowledge_path.exists)
    corrupt_paths = await hass.async_add_executor_job(
        lambda: list(knowledge_path.parent.glob(f"{knowledge_path.name}.corrupt.*"))
    )
    assert len(corrupt_paths) == 1
    assert (
        await hass.async_add_executor_job(corrupt_paths[0].read_text, "utf-8")
        == _CORRUPT_CONTENT
    )

    # A subsequent ordinary create must not install a healthy empty generation
    # over the damaged one. Inspect the actual disk after attempting the action.
    def fail_repair_report(*_args):
        raise RuntimeError("Unavailable Repairs registry")

    with monkeypatch.context() as fault:
        fault.setattr(storage_repairs, "set_storage_repair", fail_repair_report)
        with pytest.raises(StorageRepairRequired):
            writer = await async_get_knowledge(hass, entry.entry_id, subentry_id)
            await writer.async_create("Unsafe retry", "", "Must not replace corruption")
    assert not await hass.async_add_executor_job(knowledge_path.exists)
    assert await hass.async_add_executor_job(corrupt_paths[0].read_text, "utf-8") == _CORRUPT_CONTENT

    await hass.async_add_executor_job(knowledge_path.write_bytes, original)
    recovered = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    assert recovered.source_count == 1
    assert issue_registry.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    wire = _install_wire(monkeypatch, restarted, [_chat_sse_text("Knowledge recovered.")])
    assert _speech(await conversation.async_converse(
        hass=hass,
        text="Check recovered Knowledge.",
        conversation_id=None,
        context=Context(user_id=_USER_ID),
        language="en",
        agent_id=entry.entry_id,
    )) == "Knowledge recovered."
    assert restarted._knowledge is recovered
    assert any(
        tool.get("function", {}).get("name") == "knowledge_search"
        for tool in wire.requests[0]["body"]["tools"]
    )


async def test_knowledge_normalizes_in_memory_until_an_explicit_write(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, _real_store_io: None,
) -> None:
    """Native legacy migration and current normalization both remain readable on read-only disk."""
    entry = _make_entry("Knowledge migration", include_ai_task=False)
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    subentry_id = agent.subentry.subentry_id
    library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    source = await library.async_create("Heating guide", "", "Use Celsius for heating.")
    path = Path(library._storage._store.path)
    canonical = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
    write = Store._async_write_data

    async def fail_knowledge_write(store, *args, **kwargs):
        if Path(store.path) == path:
            raise PermissionError("Knowledge Store write blocked")
        return await write(store, *args, **kwargs)

    for version in (1, 2):
        _purge_cached_managers(hass.data)
        document = {**canonical, "version": version}
        record = canonical["data"]["sources"][0]
        document["data"] = {"sources": [{**record, "title": f"  {source.title}  "}]}
        if version == 1:
            document["data"]["sources"][0].pop("enabled")
        original = json.dumps(document)
        await hass.async_add_executor_job(path.write_text, original, "utf-8")
        with monkeypatch.context() as patch:
            patch.setattr(Store, "_async_write_data", fail_knowledge_write)
            library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
            assert (await library.async_get(source.source_id)).title == source.title
            assert (await library.async_search("Celsius"))[0].source_id == source.source_id
            with pytest.raises(PermissionError, match="write blocked"):
                await library.async_update(source.source_id, title="Failed update")
            assert (await library.async_get(source.source_id)).title == source.title
            assert await hass.async_add_executor_job(path.read_text, "utf-8") == original
        await library.async_update(source.source_id, description="Confirmed write")
        persisted = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
        assert persisted["version"] == 2
        assert persisted["data"]["sources"][0]["title"] == source.title
        assert persisted["data"]["sources"][0]["description"] == "Confirmed write"
        assert persisted["data"]["sources"][0]["enabled"] is True


async def test_knowledge_repair_issue_follows_durable_replacement_under_cancellation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, _real_store_io: None,
) -> None:
    entry = _make_entry("Knowledge repair", include_ai_task=False)
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    subentry_id = agent.subentry.subentry_id
    library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    await library.async_create("Healthy guide", "", "Useful retained reference.")
    backup = library.validate_backup_data(await library.async_backup_data())
    store = library._storage._store
    path = Path(store.path)
    document = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
    document["version"] = 1
    document["data"]["sources"].append({"malformed": True})
    damaged = json.dumps(document)
    await hass.async_add_executor_job(path.write_text, damaged, "utf-8")
    _purge_cached_managers(hass.data)
    library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    assert library.needs_storage_repair
    assert await hass.async_add_executor_job(path.read_text, "utf-8") == damaged
    issue_id = f"storage_repair_knowledge_{entry.entry_id}_{subentry_id}"
    registry = issue_registry.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    with pytest.raises(StorageRepairRequired):
        await library.async_create("Blocked", "", "Writes remain blocked.")

    started, release = asyncio.Event(), asyncio.Event()
    write = Store._async_write_data

    async def delay_write(store, *args, **kwargs):
        if Path(store.path) == path:
            started.set()
            await release.wait()
        return await write(store, *args, **kwargs)

    monkeypatch.setattr(Store, "_async_write_data", delay_write)
    task = asyncio.create_task(library.async_replace_backup(backup))
    try:
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None
        assert library.needs_storage_repair
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
    assert registry.async_get_issue(DOMAIN, issue_id) is None
    assert not library.needs_storage_repair
    after = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
    assert after["version"] == 2
    assert len(after["data"]["sources"]) == 1


@pytest.mark.parametrize("outcome", ["commit", "cancel", "readback"])
async def test_knowledge_repair_reporting_keeps_authoritative_outcome(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    _real_store_io: None,
    outcome: str,
) -> None:
    entry = _make_entry("Knowledge Repairs reporting failure", include_ai_task=False)
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    subentry_id = agent.subentry.subentry_id
    library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    await library.async_create("Readable guide", "", "Use the reference.")
    backup = await library.async_backup_data()
    path = Path(library._storage._store.path)
    document = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
    document["data"]["sources"].append({"malformed": True})
    await hass.async_add_executor_job(path.write_text, json.dumps(document), "utf-8")
    _purge_cached_managers(hass.data)
    library = await async_get_knowledge(hass, entry.entry_id, subentry_id)
    issue_id = f"storage_repair_knowledge_{entry.entry_id}_{subentry_id}"
    registry = issue_registry.async_get(hass)
    assert registry.async_get_issue(DOMAIN, issue_id) is not None
    expected = {"sources": [{**backup["sources"][0], "title": "Restored guide"}]}
    replacement = library.validate_backup_data(expected)
    write = Store._async_write_data
    started, release = asyncio.Event(), asyncio.Event()

    async def write_with_fault(store, *args, **kwargs):
        if Path(store.path) == path and outcome == "cancel":
            started.set()
            await release.wait()
        await write(store, *args, **kwargs)
        if Path(store.path) == path and outcome == "readback":
            raise OSError("Original write acknowledgement failed")

    def fail_report(*_args):
        raise RuntimeError("PRIVATE_REPAIR_ERROR")

    with monkeypatch.context() as fault:
        fault.setattr(storage_repairs, "set_storage_repair", fail_report)
        fault.setattr(Store, "_async_write_data", write_with_fault)
        if outcome == "cancel":
            task = asyncio.create_task(library.async_replace_backup(replacement))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)
        elif outcome == "readback":
            with pytest.raises(OSError, match="Original write acknowledgement failed"):
                await library.async_replace_backup(replacement)
        else:
            await library.async_replace_backup(replacement)

        assert library.initialized
        assert not library.needs_storage_repair
        assert await library.async_backup_data() == expected
        disk = json.loads(await hass.async_add_executor_job(path.read_text, "utf-8"))
        assert disk["data"] == expected
        assert registry.async_get_issue(DOMAIN, issue_id) is not None

    warnings = [
        record for record in caplog.records
        if record.levelname == "WARNING"
        and record.getMessage().startswith("Unable to update Knowledge Repairs issue")
    ]
    assert len(warnings) == 1
    assert "error_type=RuntimeError" in warnings[0].getMessage()
    assert "PRIVATE_REPAIR_ERROR" not in caplog.text

    async def unexpected_reload():
        pytest.fail("Retrying Repairs must use the already validated generation")

    monkeypatch.setattr(library._storage, "async_load", unexpected_reload)
    assert await async_get_knowledge(hass, entry.entry_id, subentry_id) is library
    assert registry.async_get_issue(DOMAIN, issue_id) is None
