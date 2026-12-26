"""Narrow OS failure probes at HA's actual atomic fsync/replace seam."""

from __future__ import annotations

import asyncio
from builtins import open as open_file
from collections.abc import Iterator
from datetime import timedelta
import errno
import os
from pathlib import Path
from types import SimpleNamespace

import atomicwrites
import pytest

from custom_components.extended_openai_conversation_responses.conversation_archive import (
    HomeAssistantArchiveStorage,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedToolManager,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestModeManager,
)
from custom_components.extended_openai_conversation_responses.intercom import (
    IntercomManager,
)
from custom_components.extended_openai_conversation_responses.knowledge import (
    HomeAssistantKnowledgeStorage,
    KnowledgeLibrary,
)
from custom_components.extended_openai_conversation_responses.memory import (
    HomeAssistantMemoryStorage,
)
from custom_components.extended_openai_conversation_responses.model_catalog_manager import (
    ModelCatalogManager,
)
from custom_components.extended_openai_conversation_responses.quiet_hours_runtime import (
    QuietHoursManager,
)
from custom_components.extended_openai_conversation_responses.request_rules import (
    STORAGE_VERSION as RULES_VERSION,
    RequestRules,
    RequestRuleStore,
)
from custom_components.extended_openai_conversation_responses.restore_recovery import (
    _async_write_journal_verified,
    _journal_store,
    _JournalVerificationUnavailable,
)
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemory,
    _temporary_memory_store,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage as ha_storage
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util, file as ha_file
from tests_stress.conftest import record

# Capture HA's implementation during collection, before pytest-HA replaces it
# with its in-memory shim. This preserves the native writer on stable and dev,
# including versions that no longer expose the synchronous _write_data helper.
_REAL_STORE_ASYNC_WRITE_DATA = Store._async_write_data
_REAL_STORE_ASYNC_REMOVE = Store.async_remove
# Newer Core moves its fixture shim below Store into an injected I/O class.
# Capture that class before hass_storage replaces it for each test as well.
_REAL_FILE_STORE_IO = getattr(ha_storage, "_FileStoreIO", None)


@pytest.mark.parametrize(
    "phase,boundary,timing",
    [
        ("schedule", boundary, timing)
        for boundary in ("before", "after")
        for timing in ("future", "overdue")
    ]
    + [("execution", boundary, "overdue") for boundary in ("before", "after")],
)
async def test_delayed_scheduler_same_process_recovers_after_write_and_read_failure(
    hass, monkeypatch, real_store_io, stress_trace, phase, boundary, timing
):
    from copy import deepcopy
    import json

    from custom_components.extended_openai_conversation_responses import delayed_tools
    from custom_components.extended_openai_conversation_responses.agent_config import (
        normalize_agent_config,
    )
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_API_MODE,
        CONF_FUNCTION_TOOLS,
        DEFAULT_CONF_FUNCTION_TOOLS,
    )
    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        async_setup_delayed_tools,
    )
    from homeassistant.components import conversation
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.core import Context
    from homeassistant.helpers import storage as ha_storage
    from homeassistant.helpers.intent import IntentResponseErrorCode
    from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
    from tests_real_ha.test_cross_feature_acceptance import _speech
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
    )

    owner = await hass.auth.async_create_user("Delayed recovery owner")
    delivered = asyncio.Event()
    effects = []

    async def turn_off(call):
        effects.append(call)
        hass.states.async_set("light.scheduler_recovery", "off")
        delivered.set()

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set("light.scheduler_recovery", "on")
    async_expose_entity(hass, conversation.DOMAIN, "light.scheduler_recovery", True)
    await hass.async_start()
    entry = _make_entry(
        "Delayed recovery",
        include_ai_task=False,
        conversation_options=normalize_agent_config(
            {
                CONF_API_MODE: "chat_completions",
                CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
            }
        ),
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    manager = await async_setup_delayed_tools(hass)
    path = Path(manager._store.path)

    # A slow provider response can outlive the two-second delay. Hold the
    # real due worker until the intended filesystem fault is armed, otherwise
    # its claim can run before the injection, or steal the schedule fault.
    fault_ready = asyncio.Event()
    execute_due = manager._async_execute_due

    async def execute_after_injection(call_id):
        await fault_ready.wait()
        return await execute_due(call_id)

    monkeypatch.setattr(manager, "_async_execute_due", execute_after_injection)

    async def schedule(call_id, *, expect_uncertain=False):
        arguments = {
            "delay": {"seconds": 2},
            "list": [
                {
                    "domain": "light",
                    "service": "turn_off",
                    "service_data": {"entity_id": ["light.scheduler_recovery"]},
                }
            ],
        }
        wire = _install_wire(
            monkeypatch,
            agent,
            [
                _chat_sse_tool_call(call_id, "execute_services", arguments),
                _chat_sse_text("Finished scheduling attempt"),
            ],
        )
        result = await conversation.async_converse(
            hass=hass,
            text="Schedule the light",
            conversation_id=None,
            context=Context(user_id=owner.id),
            language="en",
            agent_id=entry.entry_id,
        )
        if expect_uncertain:
            assert result.response.error_code == IntentResponseErrorCode.UNKNOWN
            assert "Check the result before retrying" in _speech(
                result, successful=False
            )
            assert len(wire.requests) == 1
            return None
        assert result.response.error_code is None
        return next(
            json.loads(message["content"])
            for message in wire.requests[-1]["body"]["messages"]
            if message.get("tool_call_id") == call_id
        )

    assert "Scheduled" in json.dumps(await schedule("initial"))
    assert len(manager._records) == 1
    original_worker = next(iter(manager._tasks.values()))
    assert not effects
    replace = atomicwrites.replace_atomic
    write_attempted = asyncio.Event()
    fail_writes = True
    failed_reads = 0
    monkeypatch.setattr(delayed_tools, "_STORAGE_RECOVERY_DELAYS", (0, 0, 0))

    def failed_replace(source, destination):
        if fail_writes and Path(destination) == path:
            if boundary == "after":
                replace(source, destination)
            hass.loop.call_soon_threadsafe(write_attempted.set)
            raise OSError(errno.EIO, "Controlled delayed write failure")
        return replace(source, destination)

    def failed_open(filename, *args, **kwargs):
        nonlocal failed_reads
        # Fail both the transactional readback and the first recovery read.
        # Let HA's real JSON reader wrap the filesystem error.
        if Path(filename) == path and failed_reads < 2:
            failed_reads += 1
            raise OSError(errno.EIO, "Controlled delayed readback failure")
        return open_file(filename, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", failed_replace)
        fault.setattr(ha_storage.json_util, "open", failed_open, raising=False)
        # Let the triggering transaction finish before releasing the automatic
        # recovery task to perform its first read.
        async with manager._setup_lock:
            if phase == "schedule":
                await schedule("unacknowledged", expect_uncertain=True)
                assert write_attempted.is_set()
                fault_ready.set()
            else:
                fault_ready.set()
                await asyncio.wait_for(write_attempted.wait(), 8)
                await asyncio.gather(original_worker, return_exceptions=True)
            assert not manager._quarantined
            assert not manager.available and not manager._started
            assert not manager._records and not manager._tasks and not effects
            assert failed_reads == 1
            recovery = manager._recovery_task
            assert recovery is not None
            if phase == "schedule" and timing == "overdue":
                await asyncio.sleep(2.1)
            disk = json.loads(path.read_text())["data"]["calls"]
            pending_ids = {
                item["call_id"] for item in disk if item["status"] == "pending"
            }
            fail_writes = False
        await asyncio.wait_for(asyncio.shield(recovery), 8)
        assert failed_reads == 2
    expected = len(pending_ids)
    assert manager._setup_complete and manager._started
    assert not manager._invalidated_tasks
    assert manager._tasks.keys() <= pending_ids
    async with asyncio.timeout(8):
        while len(effects) < expected:
            delivered.clear()
            await delivered.wait()
        while manager._tasks:
            await asyncio.sleep(0.01)
    assert len(effects) == expected
    assert hass.states.get("light.scheduler_recovery").state == (
        "off" if expected else "on"
    )
    assert not manager._records
    assert json.loads(path.read_text())["data"]["calls"] == []
    # A discarded executing tombstone must not hide or replay the next healthy call.
    assert "Scheduled" in json.dumps(await schedule("healthy-retry"))
    async with asyncio.timeout(8):
        while len(effects) < expected + 1:
            delivered.clear()
            await delivered.wait()
        while manager._tasks:
            await asyncio.sleep(0.01)
    assert len(effects) == expected + 1
    assert json.loads(path.read_text())["data"]["calls"] == []
    _install_wire(monkeypatch, agent, [_chat_sse_text("Healthy foreground")])
    result = await conversation.async_converse(
        hass=hass,
        text="Are you healthy?",
        conversation_id=None,
        context=Context(user_id=owner.id),
        language="en",
        agent_id=entry.entry_id,
    )
    assert result.response.error_code is None
    record(
        stress_trace,
        "summary",
        delayed_same_manager_recoveries=1,
        delayed_compound_storage_faults=1,
        delayed_recovered_service_effects=expected,
        delayed_healthy_retry_effects=1,
        delayed_indeterminate_replay_rejections=int(
            phase == "execution" and boundary == "after"
        ),
    )


@pytest.mark.parametrize(
    "barrier",
    ["corrupt-json", "corrupt-rename-denied", "malformed-queue", "unsupported-version"],
)
async def test_delayed_scheduler_quarantines_native_storage_barriers(
    hass, monkeypatch, real_store_io, barrier
):
    import json

    await hass.async_start()
    manager = DelayedToolManager(hass)
    await manager.async_setup()
    await manager._store.async_save({"calls": []})
    path = Path(manager._store.path)
    corrupt = barrier.startswith("corrupt-")
    data = (
        "{"
        if corrupt
        else json.dumps(
            {
                "version": 999
                if barrier == "unsupported-version"
                else manager._store.version,
                "minor_version": manager._store.minor_version,
                "key": manager._store.key,
                "data": {"calls": [None]}
                if barrier == "malformed-queue"
                else {"calls": []},
            }
        )
    )
    await hass.async_add_executor_job(path.write_text, data)
    replace = atomicwrites.replace_atomic
    rename = os.rename

    def failed_replace(source, destination):
        if Path(destination) == path:
            raise OSError(errno.EIO, "Controlled delayed write failure")
        return replace(source, destination)

    def failed_rename(source, destination, *args, **kwargs):
        if Path(source) == path:
            raise PermissionError(
                errno.EACCES, "Controlled corrupt-file rename failure"
            )
        return rename(source, destination, *args, **kwargs)

    entity = SimpleNamespace(
        entry=SimpleNamespace(entry_id="entry"),
        subentry=SimpleNamespace(subentry_id="assistant"),
    )
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", failed_replace)
        if barrier == "corrupt-rename-denied":
            fault.setattr(os, "rename", failed_rename)
        with pytest.raises(OSError):
            await manager.async_schedule(
                entity, "probe", {}, None, execution_delay={"seconds": 900}
            )

    assert manager._quarantined and not manager.available
    assert manager._recovery_task is None
    assert not manager._tasks and not manager._records
    if barrier == "corrupt-json":
        [path] = list(path.parent.glob(path.name + ".corrupt.*"))
    assert await hass.async_add_executor_job(path.read_text) == data


def _raise_os_error(number: int):
    def fail(*args, **kwargs):
        del args, kwargs
        raise OSError(number, "seeded private storage failure")

    return fail


def _files(path: str) -> set[str]:
    return {child.name for child in Path(path).parent.iterdir()}


@pytest.mark.parametrize("owner", ["memory", "knowledge"])
@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
async def test_public_consumer_recovers_first_after_commit_and_failed_readback(
    hass, monkeypatch, real_store_io, stress_trace, owner, api_mode
):
    """Assist recovers the committed generation on its first eligible attempt."""
    import json

    from custom_components.extended_openai_conversation_responses import agent_configuration
    from custom_components.extended_openai_conversation_responses.memory import (
        PersistentMemory,
    )
    from homeassistant.components import conversation
    from homeassistant.core import Context
    from tests_real_ha.test_cross_feature_acceptance import _agent
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _chat_sse_tool_call,
        _install_wire,
        _responses_sse_text,
        _responses_sse_tool_call,
        _speech,
    )
    from tests_stress.test_function_provider_wire_remaining import _provider_result

    user = await hass.auth.async_create_user("Recovery consumer")
    agent = await _agent(
        hass,
        api_mode=api_mode,
        memory_mode="manual",
        memory_auto_retrieve_limit=0,
        knowledge_enabled=True,
        function_tool_error_recovery=True,
    )
    entry = agent.entry
    now = 100.0
    if owner == "knowledge":
        monkeypatch.setattr(agent_configuration, "monotonic", lambda: now)
    if owner == "memory":
        manager = agent._memory
        await manager.async_add(
            user.id, "BASELINE recovery calibration", "recovery", "explicit"
        )

        async def mutate():
            return await manager.async_add(
                user.id, "UNCERTAIN recovery calibration", "recovery", "explicit"
            )

        name, args = (
            "memory_search",
            {"query": "recovery calibration", "scope": "personal", "limit": 10},
        )
    else:
        manager = agent._knowledge
        source = await manager.async_create(
            "Recovery calibration", "Recovery", "BASELINE recovery calibration"
        )

        async def mutate():
            return await manager.async_update(
                source.source_id, content="BASELINE UNCERTAIN recovery calibration"
            )

        name, args = "knowledge_search", {"query": "recovery calibration", "limit": 10}
    store = manager._storage._store
    call = _responses_sse_tool_call if api_mode == "responses" else _chat_sse_tool_call
    text = _responses_sse_text if api_mode == "responses" else _chat_sse_text

    async def say(call_id):
        wire = _install_wire(
            monkeypatch,
            agent,
            [call(call_id, name, args), text("Read committed state")],
        )
        result = await conversation.async_converse(
            hass=hass,
            text="Read recovery calibration",
            conversation_id=None,
            context=Context(user_id=user.id),
            language="en",
            agent_id=entry.entry_id,
        )
        return result, wire

    try:
        result, wire = await say("healthy-before")
        assert _speech(result) == "Read committed state"
        assert "BASELINE" in json.dumps(
            _provider_result(wire.requests[1], api_mode, "healthy-before")
        )
        original_write = store._async_write_data
        readbacks = []

        async def lose_ack(data):
            await original_write(data)
            raise OSError("controlled commit acknowledgement failure")

        original_load = Store._async_load_data

        async def unreadable(candidate, *args, **kwargs):
            if candidate.path == store.path:
                readbacks.append("failed")
                raise OSError("controlled failed readback")
            return await original_load(candidate, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(store, "_async_write_data", lose_ack)
            fault.setattr(Store, "_async_load_data", unreadable)
            with pytest.raises(OSError, match="commit acknowledgement"):
                await mutate()
            reads_after_write = len(readbacks)
            result, failed_wire = await say("degraded-consumer")
            if owner == "knowledge":
                assert len(readbacks) == reads_after_write + 1
                assert result.response.error_code is not None
                assert len(failed_wire.requests) == 1
            else:
                # The tool catalogue withholds access until memory can recover.
                assert result.response.error_code is not None
                assert len(failed_wire.requests) == 1
                tools = failed_wire.requests[0]["body"].get("tools", [])
                assert all(tool.get("function", tool).get("name") != name for tool in tools)
                assert not manager.initialized
        assert readbacks
        if owner == "knowledge":
            # Restoring the disk does not probe it during cooldown. The first
            # eligible Assist request owns recovery of the original manager.
            result, cooldown_wire = await say("cooldown-consumer")
            assert result.response.error_code is not None
            assert len(cooldown_wire.requests) == 1
            assert not manager.initialized
            now += agent_configuration._KNOWLEDGE_FAILURE_RETRY_SECONDS
        result, recovered_wire = await say("restored-consumer")
        assert _speech(result) == "Read committed state"
        payload = json.dumps(
            _provider_result(recovered_wire.requests[1], api_mode, "restored-consumer")
        )
        assert "BASELINE" in payload and "UNCERTAIN" in payload
        wire = _install_wire(monkeypatch, agent, [text("Independent healthy reply")])
        result = await conversation.async_converse(
            hass=hass,
            text="Answer without tools",
            conversation_id=None,
            context=Context(user_id=user.id),
            language="en",
            agent_id=entry.entry_id,
        )
        assert _speech(result) == "Independent healthy reply"
        assert len(wire.requests) == 1
        if owner == "memory":
            fresh = PersistentMemory(
                HomeAssistantMemoryStorage(
                    hass, entry.entry_id, agent.subentry.subentry_id
                )
            )
            await fresh.async_initialize()
            assert {row.content for row in await fresh.async_list(user.id)} == {
                "BASELINE recovery calibration",
                "UNCERTAIN recovery calibration",
            }
        else:
            fresh = KnowledgeLibrary(
                HomeAssistantKnowledgeStorage(
                    hass, entry.entry_id, agent.subentry.subentry_id
                )
            )
            await fresh.async_initialize()
            assert (
                await fresh.async_get(source.source_id)
            ).content == "BASELINE UNCERTAIN recovery calibration"
        record(
            stress_trace,
            "summary",
            campaign_action="consumer_first_recovery",
            consumer_first_recoveries=1,
            owner=owner,
            api=api_mode,
            healthy_before=True,
            committed_uncertain=True,
            failed_readbacks=len(readbacks),
            same_feature_recovered=True,
            independent_healthy=True,
        )
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.fixture
def real_store_io(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Undo pytest-HA's in-memory Store shim for these OS-boundary probes."""

    async def load_from_disk(store: Store):
        return await store._async_load_data()

    # Restore the plugin's Store shim before its own fixture tears down. A
    # function-scoped monkeypatch teardown runs too late for its autospec.
    with monkeypatch.context() as scoped:
        if _REAL_FILE_STORE_IO is not None:
            scoped.setattr(ha_storage, "_FileStoreIO", _REAL_FILE_STORE_IO)
        scoped.setattr(Store, "_async_write_data", _REAL_STORE_ASYNC_WRITE_DATA)
        scoped.setattr(Store, "_async_load", load_from_disk)
        scoped.setattr(Store, "async_remove", _REAL_STORE_ASYNC_REMOVE)
        yield


async def test_knowledge_fsync_enospc_rolls_back_and_recovers(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    stress_trace: list[dict],
    real_store_io: None,
) -> None:
    del real_store_io
    storage = HomeAssistantKnowledgeStorage(hass, "disk-entry", "disk-agent")
    library = KnowledgeLibrary(storage)
    await library.async_initialize()
    first = await library.async_create("Saved title", "Description", "Saved content")
    path = storage._store.path
    before_files = _files(path)
    before_bytes = Path(path).read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "_proper_fsync", _raise_os_error(errno.ENOSPC))
        with pytest.raises(OSError) as error:
            await library.async_update(first.source_id, content="Undurable content")
    assert error.value.errno == errno.ENOSPC
    assert (await library.async_get(first.source_id)).content == "Saved content"
    assert Path(path).read_bytes() == before_bytes
    assert _files(path) == before_files
    restarted = KnowledgeLibrary(
        HomeAssistantKnowledgeStorage(hass, "disk-entry", "disk-agent")
    )
    await restarted.async_initialize()
    assert (await restarted.async_get(first.source_id)).content == "Saved content"
    await library.async_update(first.source_id, content="Recovered content")
    recovered = KnowledgeLibrary(
        HomeAssistantKnowledgeStorage(hass, "disk-entry", "disk-agent")
    )
    await recovered.async_initialize()
    assert (await recovered.async_get(first.source_id)).content == "Recovered content"
    record(
        stress_trace,
        "os_storage_fault",
        store="knowledge",
        seam="fsync",
        errno="ENOSPC",
    )


async def test_request_rules_atomic_replace_erofs_rolls_back_and_recovers(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    stress_trace: list[dict],
    real_store_io: None,
) -> None:
    del real_store_io
    key = "extended_openai_conversation.disk_fault_rules"
    store = RequestRuleStore(hass, RULES_VERSION, key)
    rules = RequestRules(store)
    await rules.async_initialize()
    await rules.async_set_groups(
        [{"id": "saved", "name": "Saved"}], expected_revision=rules.revision()
    )
    path = store.path
    before_files = _files(path)
    before_bytes = Path(path).read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.EROFS))
        with pytest.raises(OSError) as error:
            await rules.async_set_groups(
                [{"id": "lost", "name": "Lost"}], expected_revision=rules.revision()
            )
    assert error.value.errno == errno.EROFS
    assert rules.snapshot()["groups"] == [{"id": "saved", "name": "Saved"}]
    assert Path(path).read_bytes() == before_bytes
    assert _files(path) == before_files
    restarted = RequestRules(RequestRuleStore(hass, RULES_VERSION, key))
    await restarted.async_initialize()
    assert restarted.snapshot()["groups"] == [{"id": "saved", "name": "Saved"}]
    await rules.async_set_groups(
        [{"id": "recovered", "name": "Recovered"}], expected_revision=rules.revision()
    )
    recovered = RequestRules(RequestRuleStore(hass, RULES_VERSION, key))
    await recovered.async_initialize()
    assert recovered.snapshot()["groups"] == [{"id": "recovered", "name": "Recovered"}]
    record(
        stress_trace,
        "os_storage_fault",
        store="request_rules",
        seam="replace",
        errno="EROFS",
    )


async def test_request_rules_target_path_temporarily_unavailable_recovers_next_mutation(
    hass: HomeAssistant,
    stress_trace: list[dict],
    real_store_io: None,
) -> None:
    """Recover a temporarily unavailable Store path on the same invalidated owner."""
    del real_store_io
    key = "extended_openai_conversation.path_unavailable_rules"
    store = RequestRuleStore(hass, RULES_VERSION, key)
    rules = RequestRules(store)
    await rules.async_initialize()
    await rules.async_set_groups(
        [{"id": "saved", "name": "Saved"}], expected_revision=rules.revision()
    )
    path = Path(store.path)
    held = path.with_name(path.name + ".temporarily-unavailable")
    before = path.read_bytes()

    # Make only this test's target unavailable: preserve its committed generation
    # beside it and place a directory at the expected file path. The real atomic
    # writer must fail at its filesystem boundary without touching the runner disk.
    path.rename(held)
    path.mkdir()
    try:
        with pytest.raises(OSError):
            await rules.async_set_groups(
                [{"id": "lost", "name": "Lost"}], expected_revision=rules.revision()
            )
    finally:
        path.rmdir()
        held.rename(path)

    assert path.read_bytes() == before
    # An unreadable authoritative Store deliberately invalidates the manager
    # rather than exposing a possibly stale management snapshot.
    assert not rules._initialized
    reopened = RequestRules(RequestRuleStore(hass, RULES_VERSION, key))
    await reopened.async_initialize()
    assert reopened.snapshot()["groups"] == [{"id": "saved", "name": "Saved"}]

    # Once storage is available again, reinitialize the same owner and prove
    # that its next ordinary public mutation persists normally.
    await rules.async_initialize()
    assert rules.snapshot()["groups"] == [{"id": "saved", "name": "Saved"}]
    await rules.async_set_groups(
        [{"id": "recovered", "name": "Recovered"}],
        expected_revision=rules.revision(),
    )
    fresh = RequestRules(RequestRuleStore(hass, RULES_VERSION, key))
    await fresh.async_initialize()
    assert fresh.snapshot()["groups"] == [{"id": "recovered", "name": "Recovered"}]
    record(
        stress_trace,
        "os_storage_fault",
        store="request_rules",
        seam="temporarily_unavailable_target",
        recovery_operation="same_manager_reinitialize_then_public_mutation",
    )


async def test_restore_journal_replace_eacces_never_claims_commit(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    stress_trace: list[dict],
    real_store_io: None,
) -> None:
    del real_store_io
    store = _journal_store(hass, "disk-entry", "disk-agent")
    saved = {"phase": "saved", "private_marker": "do-not-log-this"}
    assert await _async_write_journal_verified(store, saved)
    path = store.path
    before_files = _files(path)
    before_bytes = Path(path).read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.EACCES))
        with pytest.raises(_JournalVerificationUnavailable):
            await _async_write_journal_verified(store, {"phase": "not-committed"})
    assert Path(path).read_bytes() == before_bytes
    assert _files(path) == before_files
    assert await _journal_store(hass, "disk-entry", "disk-agent").async_load() == saved
    assert await _async_write_journal_verified(store, {"phase": "recovered"})
    assert await _journal_store(hass, "disk-entry", "disk-agent").async_load() == {
        "phase": "recovered"
    }
    record(
        stress_trace,
        "os_storage_fault",
        store="restore_journal",
        seam="replace",
        errno="EACCES",
    )


@pytest.mark.parametrize(
    "owner",
    (
        "persistent_memory",
        "temporary_memory",
        "archive_metadata",
        "archive_partition",
        "guest_mode",
        "delayed_tools",
        "model_catalogue",
        "quiet_hours",
        "broadcast_settings",
    ),
)
async def test_transactional_store_writer_failure_is_observable_and_retryable(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    stress_trace: list[dict],
    real_store_io: None,
    owner: str,
) -> None:
    """Every transaction owner must see HA's real atomic writer failure."""
    del real_store_io
    archive = HomeAssistantArchiveStorage(hass, "disk-entry", "disk-agent")
    stores = {
        "persistent_memory": HomeAssistantMemoryStorage(
            hass, "disk-entry", "disk-agent"
        )._store,
        "temporary_memory": _temporary_memory_store(hass, "disk-entry", "disk-agent"),
        "archive_metadata": archive._metadata,
        "archive_partition": archive._partition_store("2026-09"),
        "guest_mode": GuestModeManager(hass, "disk-entry", "disk-agent")._store,
        "delayed_tools": DelayedToolManager(hass)._store,
        "model_catalogue": ModelCatalogManager(hass).store,
        "quiet_hours": QuietHoursManager(hass)._store,
        "broadcast_settings": IntercomManager(hass)._store,
    }
    store = stores[owner]
    await store.async_save({"generation": "A"})
    before = Path(store.path).read_bytes()
    replacements = []

    def fail_replace(_source, destination):
        replacements.append(Path(destination))
        raise OSError(errno.EACCES, "Injected storage replacement failure")

    with monkeypatch.context() as fault:
        # Exercise either physical writer without depending on where Core keeps
        # its private atomic-write flag. Each backend reaches exactly one seam.
        fault.setattr(atomicwrites, "replace_atomic", fail_replace)
        fault.setattr(ha_file.os, "replace", fail_replace)
        with pytest.raises(OSError) as error:
            await store.async_save({"generation": "B"})
    assert error.value.errno == errno.EACCES
    assert replacements == [Path(store.path)]
    assert Path(store.path).read_bytes() == before
    assert await store.async_load() == {"generation": "A"}
    await store.async_save({"generation": "C"})
    assert await store.async_load() == {"generation": "C"}
    record(
        stress_trace,
        "durable_mutation",
        owner=owner,
        classification="transactional_durable",
        failure_phase="atomic_replace",
        runtime_rolled_back=True,
        reload_preserved_prior_generation=True,
        recovery_write_succeeded=True,
    )


async def test_temporary_memory_failure_does_not_publish_or_reload_new_fact(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    real_store_io: None,
) -> None:
    del real_store_io
    manager = TemporaryMemory(_temporary_memory_store(hass, "temp-entry", "temp-agent"))
    await manager.async_initialize()
    expiry = (dt_util.utcnow() + timedelta(days=1)).isoformat()
    first = await manager.async_add(
        "scope", "Known fact", expiry, owner_scope_id="user:alice"
    )
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.ENOSPC))
        with pytest.raises(OSError, match="Private storage write failed"):
            await manager.async_add(
                "scope", "Undurable fact", expiry, owner_scope_id="user:alice"
            )
    assert len(manager._records) == 1
    assert first["memory"]["memory_id"] in manager._records
    restarted = TemporaryMemory(
        _temporary_memory_store(hass, "temp-entry", "temp-agent")
    )
    await restarted.async_initialize()
    assert set(restarted._records) == set(manager._records)
    await manager.async_add(
        "scope", "Recovered fact", expiry, owner_scope_id="user:alice"
    )
    assert len(manager._records) == 2


async def test_guest_schedule_failure_does_not_publish_and_retries(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    real_store_io: None,
) -> None:
    del real_store_io
    manager = GuestModeManager(hass, "guest-entry", "guest-agent")
    await manager.async_initialize()
    assert manager._schedule is None
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.EROFS))
        with pytest.raises(OSError, match="Private storage write failed"):
            await manager.async_update_trusted(indefinite=True)
    assert manager._schedule is None
    restarted = GuestModeManager(hass, "guest-entry", "guest-agent")
    await restarted.async_initialize()
    assert restarted._schedule is None
    await manager.async_update_trusted(indefinite=True)
    assert manager._schedule is not None


async def test_broadcast_switch_failure_does_not_report_enabled(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    real_store_io: None,
) -> None:
    del real_store_io
    manager = IntercomManager(hass)
    await manager.async_initialize()
    assert manager.enabled is False
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.EACCES))
        with pytest.raises(OSError, match="Private storage write failed"):
            await manager.async_set_enabled(True)
    assert manager.enabled is False
    restarted = IntercomManager(hass)
    await restarted.async_initialize()
    assert restarted.enabled is False
    await manager.async_set_enabled(True)
    assert manager.enabled is True


async def _usage_with_rows(hass, monkeypatch):
    from tests_real_ha.test_cross_feature_acceptance import _agent, _say, _speech
    from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _install_wire

    agent = await _agent(hass, title="Durable Usage operations")
    _install_wire(monkeypatch, agent, [_chat_sse_text("Accounted")])
    assert _speech(await _say(hass, agent, "Create genuine usage rows")) == "Accounted"
    await hass.async_block_till_done()
    usage = agent._usage
    await usage._async_save_aggregates()
    await usage._async_save_details()
    assert len(usage.requests) == len(usage.runs) == 1
    return agent, usage


async def _fresh_usage(hass, usage):
    from custom_components.extended_openai_conversation_responses.usage import (
        UsageManager,
        _UsageStore,
    )

    def store(original):
        return _UsageStore(
            hass,
            original.version,
            original.key,
            atomic_writes=True,
            serialize_in_event_loop=False,
        )

    fresh = UsageManager(
        store(usage._storage),
        store(usage._daily_storage),
        store(usage._detail_storage),
        agent_subentry_id=usage._agent_subentry_id,
    )
    await fresh.async_initialize()
    return fresh


@pytest.mark.parametrize("operation", ["clear", "prune"])
@pytest.mark.parametrize(
    "seam,number", [("replace", errno.EACCES), ("fsync", errno.ENOSPC)]
)
async def test_usage_explicit_deletion_requires_real_durable_write(
    hass, monkeypatch, real_store_io, stress_trace, operation, seam, number
):
    from copy import deepcopy
    import json

    from custom_components.extended_openai_conversation_responses import (
        usage as usage_module,
    )
    from custom_components.extended_openai_conversation_responses.management_ui import (
        async_management_command,
    )
    from tests_real_ha.test_cross_feature_acceptance import _say, _speech
    from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _install_wire

    agent, usage = await _usage_with_rows(hass, monkeypatch)
    path = Path(usage._detail_storage.path)
    before = path.read_bytes()
    rows = deepcopy((usage.requests, usage.runs))
    old_prune_date = usage._last_prune_date
    old_retry = usage._next_prune_retry
    # A queued telemetry snapshot must not restore deleted rows after a clear.
    old_snapshot = json.loads(before)["data"]
    usage._detail_storage.async_delay_save(lambda: old_snapshot, 60)
    base = dt_util.utcnow()

    async def delete():
        if operation == "prune":
            return await usage.async_prune_details()
        return await async_management_command(
            hass,
            None,
            True,
            {
                "entry_id": agent.entry.entry_id,
                "subentry_id": agent.subentry.subentry_id,
                "section": "usage",
                "action": "clear_details",
                "confirm": True,
            },
        )

    with monkeypatch.context() as clock:
        if operation == "prune":
            clock.setattr(
                usage_module.dt_util, "utcnow", lambda: base + timedelta(days=400)
            )
        with monkeypatch.context() as fault:
            if seam == "replace":
                replace = atomicwrites.replace_atomic

                def fail_target(source, destination):
                    if Path(destination) == path:
                        raise OSError(number, "Usage destination cannot be replaced")
                    return replace(source, destination)

                fault.setattr(atomicwrites, "replace_atomic", fail_target)
            else:
                fault.setattr(atomicwrites, "_proper_fsync", _raise_os_error(number))
            with pytest.raises(OSError) as error:
                await delete()
            assert error.value.errno == number
            assert (usage.requests, usage.runs) == rows
            assert usage._last_prune_date == old_prune_date
            assert usage._next_prune_retry == old_retry
            assert path.read_bytes() == before
            # Compare the stored generation at its original retention clock.
            with monkeypatch.context() as read_clock:
                read_clock.setattr(usage_module.dt_util, "utcnow", lambda: base)
                fresh = await _fresh_usage(hass, usage)
            assert len(fresh.requests) == len(fresh.runs) == 1
        result = await delete()
        expected = {"deleted_requests": 1, "deleted_runs": 1}
        if operation == "clear":
            expected["storage_warning"] = None
        assert result == expected
        assert usage.requests == usage.runs == []
        assert json.loads(path.read_bytes())["data"] == {"requests": [], "runs": []}
        assert usage._detail_storage._delay_handle is None
        # Even a surviving native callback has no pre-clear snapshot to publish.
        await usage._detail_storage._async_callback_delayed_write()
        fresh = await _fresh_usage(hass, usage)
        assert fresh.requests == fresh.runs == []
        assert json.loads(path.read_bytes())["data"] == {"requests": [], "runs": []}
    _install_wire(monkeypatch, agent, [_chat_sse_text("Healthy after retry")])
    assert (
        _speech(await _say(hass, agent, "Healthy after retry")) == "Healthy after retry"
    )
    record(
        stress_trace,
        "summary",
        usage_durable_deletions=1,
        usage_writer_failures=1,
        usage_fresh_reads=2,
        recovery_conversations=1,
    )


async def test_usage_delayed_writer_failure_keeps_foreground_accounting_best_effort(
    hass, monkeypatch, real_store_io, stress_trace
):
    from tests_real_ha.test_cross_feature_acceptance import _say, _speech
    from tests_real_ha.test_provider_wire_e2e import _chat_sse_text, _install_wire

    agent, usage = await _usage_with_rows(hass, monkeypatch)
    before = Path(usage._detail_storage.path).read_bytes()
    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", _raise_os_error(errno.ENOSPC))
        _install_wire(monkeypatch, agent, [_chat_sse_text("Foreground succeeds")])
        assert (
            _speech(await _say(hass, agent, "Telemetry remains optional"))
            == "Foreground succeeds"
        )
        # Exercise HA's actual delayed callback, below the immediate-save error boundary.
        for store in (usage._storage, usage._daily_storage, usage._detail_storage):
            await store._async_callback_delayed_write()
        assert len(usage.requests) == len(usage.runs) == 2
        assert Path(usage._detail_storage.path).read_bytes() == before
    await usage._async_save_aggregates()
    await usage._async_save_details()
    fresh = await _fresh_usage(hass, usage)
    assert len(fresh.requests) == len(fresh.runs) == 2
    record(
        stress_trace,
        "summary",
        best_effort_usage_writer_failures=3,
        recovery_usage_flushes=1,
    )


@pytest.mark.parametrize("category", ["daily", "details"])
async def test_usage_restore_writer_failure_retains_recovery_evidence(
    hass, monkeypatch, real_store_io, stress_trace, category
):
    import json

    from custom_components.extended_openai_conversation_responses import (
        backup,
        restore_recovery,
    )
    from custom_components.extended_openai_conversation_responses.agent_maintenance import (
        get_agent_maintenance_gate,
    )

    agent, usage = await _usage_with_rows(hass, monkeypatch)
    entry, subentry = agent.entry, agent.subentry
    target = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    previous = await usage.async_backup_data()
    target["usage"]["requests"] = []
    target["usage"]["runs"] = []
    path = Path(
        getattr(usage, f"_{'daily' if category == 'daily' else 'detail'}_storage").path
    )
    before = path.read_bytes()
    replace = atomicwrites.replace_atomic
    faults = []

    def fail_target(source, destination):
        if Path(destination) == path:
            faults.append(category)
            raise OSError(errno.EROFS, "Usage restore destination is read-only")
        return replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(atomicwrites, "replace_atomic", fail_target)
        with pytest.raises(backup.BackupError, match="pending"):
            await backup.async_restore_backup(hass, entry, subentry, target)
        assert len(faults) >= 2  # Both application and rollback encountered the fault.
        assert path.read_bytes() == before
        journal = restore_recovery._journal_store(
            hass, entry.entry_id, subentry.subentry_id
        )
        assert (
            json.loads(Path(journal.path).read_bytes())["data"]["phase"] == "applying"
        )
        assert get_agent_maintenance_gate(
            hass, entry.entry_id, subentry.subentry_id
        ).recovery_required
    assert await restore_recovery.async_recover_pending_restore(hass, entry, subentry)
    assert not Path(journal.path).exists()
    fresh = await _fresh_usage(hass, usage)
    assert await fresh.async_backup_data() == previous
    assert not get_agent_maintenance_gate(
        hass, entry.entry_id, subentry.subentry_id
    ).recovery_required
    record(
        stress_trace,
        "summary",
        usage_restore_writer_faults=1,
        usage_restore_recoveries=1,
    )


async def test_usage_explicit_clear_during_shutdown_finishes_native_write(
    hass, monkeypatch, real_store_io, stress_trace
):
    import json

    from homeassistant.core import CoreState

    _, usage = await _usage_with_rows(hass, monkeypatch)
    original_state = hass.state
    try:
        hass.set_state(CoreState.stopping)
        result = await usage.async_clear_details(confirm=True)
        assert result == {"deleted_requests": 1, "deleted_runs": 1}
        assert json.loads(Path(usage._detail_storage.path).read_bytes())["data"] == {
            "requests": [],
            "runs": [],
        }
        assert usage._detail_storage._data is None
    finally:
        hass.set_state(original_state)
    fresh = await _fresh_usage(hass, usage)
    assert fresh.requests == fresh.runs == []
    record(stress_trace, "summary", usage_shutdown_durable_clears=1)
