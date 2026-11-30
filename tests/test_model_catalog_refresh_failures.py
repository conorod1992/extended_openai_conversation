"""Model Catalog refresh failures, persistence atomicity, publication and retry contracts."""

from __future__ import annotations

import asyncio
from copy import deepcopy
import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import ClientError
import pytest

from custom_components.extended_openai_conversation_responses import (
    model_catalog as catalog,
    model_catalog as data,
    model_catalog_manager as runtime,
)


@pytest.fixture(autouse=True)
def isolated_catalog():
    """Keep catalogue publication local to each test."""
    data.activate_catalog(None)
    yield
    data.activate_catalog(None)


def _label_candidate():
    value = deepcopy(data.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    value["models"][0]["display_name"] = "Astra (catalog update)"
    return value


class MemoryStore:
    """Copy persisted state and inject save failures without publishing partial writes."""

    def __init__(self, saved=None):
        self.saved = deepcopy(saved)
        self.fail = False
        self.save_calls = 0

    async def async_load(self):
        return deepcopy(self.saved)

    async def async_save(self, value):
        self.save_calls += 1
        if self.fail:
            raise OSError("disk full")
        self.saved = deepcopy(value)


@pytest.fixture
def check_manager(hass):
    result = runtime.ModelCatalogManager(hass)
    result.store = MemoryStore()
    return result


@pytest.mark.parametrize("outcome", ["rejected", "committed", "uncertain"])
async def test_catalogue_publication_reconciles_the_generation_before_reporting_outcome(
    check_manager, monkeypatch, outcome,
):
    manager = check_manager
    candidate = _label_candidate()
    manager.available_catalog = candidate
    await manager._save(None, candidate, None, 0)
    original_load = manager.store.async_load
    original_save = manager.store.async_save
    writes = 0

    async def interrupted_save(payload):
        nonlocal writes
        writes += 1
        if outcome != "rejected":
            await original_save(payload)
        raise OSError("writer did not acknowledge")

    monkeypatch.setattr(manager.store, "async_save", interrupted_save)
    if outcome == "uncertain":
        monkeypatch.setattr(manager.store, "async_load", AsyncMock(side_effect=OSError("offline")))
    result = await manager.async_apply_update()
    if outcome == "rejected":
        assert result["storage_error_code"] == "eoai_mutation_rejected"
        assert result["update_available"] and result["source"] == "bundled"
    elif outcome == "uncertain":
        assert result["storage_error_code"] == "eoai_mutation_uncertain_recovery_pending"
        assert result["source"] == "bundled"
        assert (await manager.async_reset())["storage_error_code"] == result["storage_error_code"]
        with pytest.raises(runtime.HomeAssistantError):
            runtime.require_catalogue_publication_complete(manager.hass)
        monkeypatch.setattr(manager.store, "async_load", original_load)
        result = await manager.async_apply_update()
        assert result["catalog_version"] == candidate["catalog_version"]
        runtime.require_catalogue_publication_complete(manager.hass)
    else:
        assert result["catalog_version"] == candidate["catalog_version"]
        assert result["last_error"] is None
    assert writes == 1


async def test_read_only_native_store_cannot_acknowledge_catalogue_publication(hass):
    manager = runtime.ModelCatalogManager(hass)
    resident_version = manager.status()["catalog_version"]
    manager.available_catalog = _label_candidate()
    manager.store.make_read_only()

    status = await manager.async_apply_update()

    assert status["storage_error_code"] == "eoai_mutation_rejected"
    assert status["catalog_version"] == resident_version
    assert status["update_available"]


async def test_durable_model_update_recovers_from_repeated_publication_failure(
    check_manager, monkeypatch
):
    manager = check_manager
    candidate = _label_candidate()
    manager.available_catalog = candidate
    activate = runtime.activate_catalog
    attempts = 0

    def fail_then_publish(value):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("active catalogue could not be installed")
        activate(value)

    monkeypatch.setattr(runtime, "activate_catalog", fail_then_publish)
    for _ in range(2):
        pending = await manager.async_apply_update()
        assert pending["source"] == "bundled"
        assert pending["storage_error_code"] == "eoai_mutation_committed_recovery_pending"
        assert manager.store.saved["catalog"] == candidate
        assert manager.store.save_calls == 1
        with pytest.raises(runtime.HomeAssistantError):
            runtime.require_catalogue_publication_complete(manager.hass)

    recovered = await manager.async_apply_update()
    assert recovered["catalog_version"] == candidate["catalog_version"]
    assert recovered["last_error"] is None
    assert "storage_error_code" not in recovered
    assert not recovered["update_available"]
    assert attempts == 3 and manager.store.save_calls == 1
    runtime.require_catalogue_publication_complete(manager.hass)


def _chunked_transport(monkeypatch, raw, *, status=200, etag='"v3"', error=None):
    async def chunks(_size):
        for offset in range(0, len(raw), 100):
            yield raw[offset : offset + 100]

    response = SimpleNamespace(
        status=status,
        headers={"ETag": etag},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    if error:
        context.__aenter__.side_effect = error
    session = SimpleNamespace(get=Mock(return_value=context))
    monkeypatch.setattr(runtime, "async_get_clientsession", lambda _: session)
    return session.get


@pytest.mark.parametrize("commit", [True, False])
async def test_cancelled_model_refresh_drains_writer_and_reconciles_next_read(
    check_manager, monkeypatch, commit
):
    manager = check_manager
    candidate = _label_candidate()
    fetch = _chunked_transport(monkeypatch, json.dumps(candidate).encode())
    original_save = manager.store.async_save
    entered, release = asyncio.Event(), asyncio.Event()

    async def write(payload):
        entered.set()
        await release.wait()
        if commit:
            await original_save(payload)
        else:
            raise OSError("write was rejected")

    monkeypatch.setattr(manager.store, "async_save", write)
    refresh = asyncio.create_task(manager.async_check(force=True))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        refresh.cancel()
        await asyncio.sleep(0)
        assert not refresh.done()
        assert manager.available_catalog is None
        assert manager._lock.locked()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await refresh

    monkeypatch.setattr(manager.store, "async_save", original_save)
    status = await manager.async_check()
    assert status["update_available"]
    assert manager.available_catalog == candidate
    assert fetch.call_count == (1 if commit else 2)
    assert manager.store.save_calls == 1


async def test_clock_rollback_expires_future_refresh_timestamp(
    check_manager, monkeypatch
) -> None:
    now = 1_900_000_000
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    check_manager.last_checked = now + 7 * 86400
    check_manager.etag = '"v3"'
    request = _chunked_transport(monkeypatch, b"", status=304)

    assert (await check_manager.async_check())["last_checked"] == now
    await check_manager.async_check()
    request.assert_called_once()


async def test_scheduled_catalogue_refresh_recovers_from_live_clock_rollback(
    check_manager, monkeypatch
) -> None:
    from datetime import timedelta

    hass = check_manager.hass
    now = 1_900_000_000
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: now))
    track = Mock(return_value=Mock())
    monkeypatch.setattr(runtime, "async_track_time_interval", track)
    check_manager.etag = '"v3"'
    get = _chunked_transport(monkeypatch, b"", status=304)
    await check_manager.async_check()
    hass.data[runtime.DATA_MANAGER] = check_manager
    runtime.async_start_model_catalog_refresh(hass)
    try:
        _, scheduled, interval = track.call_args.args
        assert interval == timedelta(hours=1)
        now -= 3600
        assert check_manager.last_checked > now
        await scheduled(None)
        assert get.call_count == 2
        assert get.call_args.kwargs["headers"] == {"If-None-Match": '"v3"'}
        assert check_manager.last_checked == now
        assert check_manager.store.saved["last_checked"] == now
        await scheduled(None)
        assert get.call_count == 2
    finally:
        runtime.async_stop_model_catalog_refresh(hass)


def _stored_manager(hass) -> runtime.ModelCatalogManager:
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore()
    return manager


def _downloaded_candidate() -> dict:
    candidate = deepcopy(data.BUNDLED_CATALOG)
    candidate["catalog_version"] += 1
    candidate["models"][0]["display_name"] = "Downloaded catalogue"
    return candidate


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(schema_version=value["schema_version"] + 1),
        lambda value: value["compatibility"].update(minimum_eoai_version="99.0.0"),
    ],
)
async def test_incompatible_check_preserves_catalog_and_etag_recovery(
    manager, monkeypatch, change
):
    candidate = _downloaded_candidate()
    change(candidate)
    manager._candidate_preserves_saved_requests = AsyncMock()
    get = _install_transport(monkeypatch, candidate, etag='"incompatible"')

    result = await manager.async_check(force=True)
    assert result["incompatible_catalog"] == {
        "schema_version": candidate["schema_version"],
        "catalog_version": candidate["catalog_version"],
        "minimum_eoai_version": candidate["compatibility"]["minimum_eoai_version"],
    }
    assert result["last_error"] is None
    assert result["source"] == "bundled"
    assert result["update_available"] is False
    assert manager.store.saved["catalog"] is None
    assert manager.store.saved["available_catalog"] is None
    assert manager.store.saved["etag"] is None
    assert manager.etag is None
    manager._candidate_preserves_saved_requests.assert_not_called()
    assert data.model_metadata("gpt-6-astra")["display_name"] == "gpt-6-astra"

    restarted = runtime.ModelCatalogManager(manager.hass)
    restarted.store = MemoryStore(manager.store.saved)
    await restarted.async_load()
    assert restarted.status()["incompatible_catalog"] == result["incompatible_catalog"]
    assert restarted.etag is None

    compatible = _downloaded_candidate()
    _install_transport(monkeypatch, compatible, etag='"compatible"')
    recovered = await restarted.async_check(force=True)
    assert recovered["incompatible_catalog"] is None
    assert recovered["update_available"] is True
    assert recovered["available_catalog_version"] == compatible["catalog_version"]
    assert get.call_args.kwargs["headers"] == {}


@pytest.mark.parametrize("offset", [-1, 0])
async def test_incompatible_rollbacks_do_not_replace_staged_status(manager, monkeypatch, offset):
    staged = _downloaded_candidate()
    _install_transport(monkeypatch, staged, etag='"staged"')
    assert (await manager.async_check(force=True))["update_available"]
    incompatible = deepcopy(staged)
    incompatible["schema_version"] += 1
    incompatible["catalog_version"] += offset
    _install_transport(monkeypatch, incompatible, etag='"rollback"')

    result = await manager.async_check(force=True)

    assert result["check_outcome"] == "validation"
    assert result["incompatible_catalog"] is None
    assert result["available_catalog_version"] == staged["catalog_version"]
    assert manager.etag == '"staged"'


async def test_integration_upgrade_rechecks_a_now_compatible_cached_response(manager, monkeypatch):
    compatible = _downloaded_candidate()
    manager.store.saved = {
        "last_checked": 100.0,
        "check_outcome": "incompatible",
        "etag": '"obsolete"',
        "incompatible_catalog": {
            **compatible["compatibility"],
            "catalog_version": compatible["catalog_version"],
            "schema_version": compatible["schema_version"],
        },
    }
    monkeypatch.setattr(runtime.time, "time", lambda: 101.0)
    transport = _install_transport(monkeypatch, compatible, etag='"compatible"')

    await manager.async_load()
    transport.assert_not_called()
    assert manager.last_checked == 0.0
    assert manager.incompatible_catalog is None
    assert manager.check_outcome == "unchecked"
    checked = await manager.async_check()
    assert checked["source"] == "bundled"
    assert checked["update_available"]
    assert transport.call_args.kwargs["headers"] == {}


async def test_ordinary_refresh_recovers_after_persistence_returns(manager, monkeypatch):
    publication = _downloaded_candidate()
    now = 1000.0
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    transport = _install_transport(monkeypatch, publication, etag='"new"')
    manager.store.fail = True

    failed = await manager.async_check()
    assert failed["check_outcome"] == "persistence"
    assert failed["last_checked"] == 0
    assert manager.available_catalog is None
    assert manager.etag is None

    now += 3600
    manager.store.fail = False
    recovered = await manager.async_check()
    assert transport.call_count == 2
    assert recovered["last_checked"] == now
    assert recovered["source"] == "bundled"
    assert manager.available_catalog == publication
    restarted = _stored_manager(manager.hass)
    restarted.store = MemoryStore(manager.store.saved)
    await restarted.async_load()
    assert restarted.available_catalog == publication
    assert restarted.status()["source"] == "bundled"


def _versioned_candidate(*, increment: int = 1) -> dict:
    value = deepcopy(catalog.BUNDLED_CATALOG)
    value["catalog_version"] += increment
    value["models"][0]["display_name"] = f"Updated {increment}"
    return value


class _ResponseContext:
    def __init__(self, response) -> None:
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *_args) -> None:
        return None


def _install_transport(
    monkeypatch, payload: dict, *, etag: str | None = '"next"'
) -> Mock:
    raw = json.dumps(payload).encode()

    async def chunks(_size: int):
        yield raw

    response = SimpleNamespace(
        status=200,
        headers={} if etag is None else {"ETag": etag},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    get = Mock(return_value=_ResponseContext(response))
    monkeypatch.setattr(
        runtime,
        "async_get_clientsession",
        lambda _hass: SimpleNamespace(get=get),
    )
    return get


def _websocket_handler():
    """Return the undecorated handler when HA decorators expose wrapped callables."""
    return inspect.unwrap(runtime.websocket_catalog)


@pytest.fixture
def manager(hass):
    result = runtime.ModelCatalogManager(hass)
    result.store = MemoryStore()
    return result


def candidate():
    """Return a valid downloaded catalogue with a download-only effort."""
    value = deepcopy(data.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    model = next(item for item in value["models"] if item["id"] == "gpt-5.6")
    model["reasoning"]["efforts"].append("minimal")
    model["reasoning"]["by_api"]["responses"]["efforts"].append("minimal")
    return value


def transport(monkeypatch, raw=b"", *, status=200, error=None, etag='"v2"'):
    async def chunks(_size):
        for offset in range(0, len(raw), 100):
            yield raw[offset : offset + 100]

    response = SimpleNamespace(
        status=status,
        headers={"ETag": etag} if etag else {},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    context = AsyncMock()
    context.__aenter__.return_value = response
    if error is not None:
        context.__aenter__.side_effect = error
    get = Mock(return_value=context)
    monkeypatch.setattr(
        runtime, "async_get_clientsession", lambda _: SimpleNamespace(get=get)
    )
    return get


@pytest.mark.parametrize(
    "raw",
    [
        b"{",
        b"[]",
        b'{"schema_version":2,"schema_version":2}',
        b" " * (data.MAX_CATALOG_BYTES + 1),
    ],
    ids=["truncated", "array", "duplicate-key", "oversized"],
)
async def test_malformed_and_oversized_download_rejected(
    check_manager, monkeypatch, raw
):
    _chunked_transport(monkeypatch, raw)
    assert (await check_manager.async_check(force=True))["last_error"]
    assert check_manager.catalog is None
    assert check_manager.available_catalog is None
    assert data.model_metadata("gpt-5.6")["status"] == "current"


@pytest.mark.parametrize(
    "failure",
    ["http-rate-limit", "http-server", "http-client", "storage", "old", "same-version"],
)
async def test_failed_check_never_replaces_current_data(
    check_manager, monkeypatch, failure
):
    first = _label_candidate()
    _chunked_transport(monkeypatch, json.dumps(first).encode())
    await check_manager.async_check(force=True)
    await check_manager.async_apply_update()
    previous = deepcopy(check_manager.catalog)
    previous_etag = check_manager.etag

    value = deepcopy(first)
    value["catalog_version"] += 1
    value["models"][0]["display_name"] = "Another label"
    if failure == "old":
        value["catalog_version"] = data.BUNDLED_CATALOG["catalog_version"] - 1
    elif failure == "same-version":
        value["catalog_version"] = previous["catalog_version"]
    elif failure == "storage":
        check_manager.store.fail = True

    _chunked_transport(
        monkeypatch,
        json.dumps(value).encode(),
        status={"http-rate-limit": 429, "http-server": 500, "http-client": 400}.get(
            failure, 200
        ),
    )
    result = await check_manager.async_check(force=True)
    if failure == "storage":
        assert result["storage_error_code"] == "eoai_mutation_rejected"
        assert "Check Home Assistant storage and retry" in result["last_error"]
    else:
        assert result["last_error"] == "Model data check failed; the current catalogue was kept."
    assert check_manager.etag == previous_etag
    assert check_manager.catalog == previous
    assert check_manager.available_catalog is None
    assert (
        data.model_metadata("gpt-6-astra")["display_name"] == "Astra (catalog update)"
    )
    if not check_manager.store.fail:
        assert check_manager.store.saved["catalog"] == previous
        assert check_manager.store.saved["available_catalog"] is None


async def test_migrated_load_survives_rewrite_failure(hass, monkeypatch) -> None:
    manager = _stored_manager(hass)
    candidate = _downloaded_candidate()
    manager.store = MemoryStore(
        {"catalog": {"legacy": True}, "etag": None, "last_checked": 0}
    )
    manager.store.fail = True
    monkeypatch.setattr(
        runtime,
        "validate_or_migrate_catalog",
        lambda _value: (deepcopy(candidate), True),
    )

    await manager.async_load()

    assert manager.catalog == candidate
    assert manager.last_error is None
    assert data.model_metadata(candidate["models"][0]["id"])["display_name"] == (
        "Downloaded catalogue"
    )


async def test_load_rejects_same_version_conflict_and_keeps_independent_update(hass):
    manager = _stored_manager(hass)
    conflicting = deepcopy(data.BUNDLED_CATALOG)
    conflicting["models"][0]["display_name"] = "Conflicting same version"
    pending = _downloaded_candidate()
    manager.store = MemoryStore({
        "catalog": conflicting,
        "available_catalog": pending,
        "etag": '"checked"',
        "last_checked": 12,
    })

    await manager.async_load()

    assert manager.status()["source"] == "bundled"
    assert manager.available_catalog == pending
    assert manager.last_checked == 0
    assert manager.etag is None
    assert "using bundled data" in manager.last_error
    assert manager.store.saved["catalog"] == conflicting


async def test_load_rejects_same_version_staging_conflict_but_keeps_active(hass):
    manager = _stored_manager(hass)
    active = _downloaded_candidate()
    conflicting = deepcopy(active)
    conflicting["models"][0]["display_name"] = "Conflicting staged version"
    manager.store = MemoryStore({
        "catalog": active,
        "available_catalog": conflicting,
        "etag": '"checked"',
        "last_checked": 12,
    })

    await manager.async_load()

    assert manager.catalog == active
    assert manager.available_catalog is None
    assert manager.etag is None
    assert "Stored model update could not be loaded" in manager.last_error


async def test_v1_replacement_at_bundled_version_remains_a_valid_migration(hass):
    manager = _stored_manager(hass)
    manager.store = MemoryStore({"catalog": {"schema_version": 1, "catalog_version": 1}})
    await manager.async_load()
    assert manager.catalog == manager.store.saved["catalog"] == data.BUNDLED_CATALOG
    assert manager.last_error is None


async def test_unsolicited_not_modified_is_rejected(hass, monkeypatch) -> None:
    manager = _stored_manager(hass)
    response = SimpleNamespace(status=304, headers={}, content=None)
    context = AsyncMock()
    context.__aenter__.return_value = response
    session = SimpleNamespace(get=lambda *_args, **_kwargs: context)
    monkeypatch.setattr(runtime, "async_get_clientsession", lambda _hass: session)

    status = await manager.async_update(force=True)

    assert status["source"] == "bundled"
    assert status["last_error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "etag", ["x" * 257, '"bad\nvalue"', '"bad\rvalue"', '"bad\x00value"', '"bad\udcffvalue"']
)
async def test_update_rejects_invalid_response_etag(
    hass, monkeypatch, etag: str
) -> None:
    manager = runtime.ModelCatalogManager(hass)
    _install_transport(monkeypatch, _versioned_candidate(), etag=etag)
    save = AsyncMock()
    activate = Mock()
    monkeypatch.setattr(manager, "_save", save)
    monkeypatch.setattr(runtime, "activate_catalog", activate)

    result = await manager.async_update(force=True)

    assert (
        result["last_error"]
        == "Model data check failed; the current catalogue was kept."
    )
    assert manager.catalog is None
    assert manager.etag is None
    activate.assert_not_called()
    assert save.await_count == 1
    saved_catalog, saved_available, saved_etag, _checked, incompatible = save.await_args.args
    assert saved_catalog is None
    assert saved_available is None
    assert saved_etag is None
    assert incompatible is None


@pytest.mark.asyncio
async def test_update_rejects_catalogue_version_rollback(hass, monkeypatch) -> None:
    manager = runtime.ModelCatalogManager(hass)
    current = _versioned_candidate(increment=2)
    manager.catalog = current
    manager.etag = '"current"'
    _install_transport(monkeypatch, _versioned_candidate(increment=1), etag='"older"')
    save = AsyncMock()
    activate = Mock()
    monkeypatch.setattr(manager, "_save", save)
    monkeypatch.setattr(runtime, "activate_catalog", activate)

    result = await manager.async_update(force=True)

    assert (
        result["last_error"]
        == "Model data check failed; the current catalogue was kept."
    )
    assert manager.catalog == current
    assert manager.etag == '"current"'
    activate.assert_not_called()
    assert save.await_count == 1
    saved_catalog, saved_available, saved_etag, _checked, incompatible = save.await_args.args
    assert saved_catalog == current
    assert saved_available is None
    assert saved_etag == '"current"'
    assert incompatible is None


@pytest.mark.asyncio
async def test_websocket_update_failure_sends_error_without_metadata_work(
    hass, monkeypatch
) -> None:
    failed_status = {
        "source": "bundled",
        "catalog_version": 2,
        "schema_version": 2,
        "update_available": False,
        "available_catalog_version": None,
        "last_checked": 123.0,
        "last_error": "refresh failed",
    }
    manager = SimpleNamespace(
        catalog=None,
        status=Mock(),
        async_check=AsyncMock(return_value=failed_status),
        async_reset=AsyncMock(),
    )
    hass.data[runtime.DATA_MANAGER] = manager
    connection = SimpleNamespace(send_result=Mock(), send_error=Mock())
    monkeypatch.setattr(
        runtime,
        "model_metadata",
        lambda *_args: pytest.fail(
            "metadata should not be evaluated after update failure"
        ),
    )
    monkeypatch.setattr(
        runtime,
        "frontend_capabilities",
        lambda *_args: pytest.fail(
            "capabilities should not be evaluated after update failure"
        ),
    )
    monkeypatch.setattr(
        runtime,
        "catalog_picker_models",
        lambda *_args: pytest.fail(
            "picker should not be evaluated after update failure"
        ),
    )

    await _websocket_handler()(
        hass,
        connection,
        {"id": 99, "action": "update", "model": "gpt-test"},
    )

    manager.async_check.assert_awaited_once_with(force=True)
    connection.send_error.assert_called_once_with(
        99, "model_catalog_check_failed", "refresh failed"
    )
    connection.send_result.assert_not_called()
    manager.status.assert_not_called()


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (200, TimeoutError()),
        (200, ClientError("offline")),
        (429, None),
        (503, None),
    ],
    ids=["timeout", "client-error", "rate-limit", "server-error"],
)
async def test_transient_refresh_failures_do_not_warn_or_error(
    manager, monkeypatch, caplog, status, error
):
    get = transport(monkeypatch, status=status, error=error)

    with caplog.at_level(logging.DEBUG, logger=runtime.__name__):
        result = await manager.async_update()

    assert result["last_error"]
    assert result["source"] == "bundled"
    assert manager.store.saved["catalog"] is None
    assert not [
        record
        for record in caplog.records
        if record.name == runtime.__name__ and record.levelno >= logging.WARNING
    ]

    # A background outage is remembered, so the hourly scheduler does not retry
    # until the normal daily refresh interval has elapsed.
    await manager.async_update()
    assert get.call_count == 1


async def test_permanent_http_failure_retains_warning_visibility(
    manager, monkeypatch, caplog
):
    transport(monkeypatch, status=404)

    with caplog.at_level(logging.WARNING, logger=runtime.__name__):
        result = await manager.async_update()

    assert result["last_error"]
    assert result["source"] == "bundled"
    assert any(
        record.name == runtime.__name__ and record.levelno == logging.WARNING
        for record in caplog.records
    )


async def test_reset_persistence_failure_keeps_published_catalog_and_can_retry(
    manager, monkeypatch
):
    downloaded = candidate()
    manager.catalog = downloaded
    manager.etag = '"v2"'
    manager.store.saved = {
        "catalog": deepcopy(downloaded),
        "etag": manager.etag,
        "last_checked": manager.last_checked,
    }
    await manager.async_load()
    monkeypatch.setattr(
        manager.hass.config_entries, "async_entries", lambda _domain: []
    )
    manager.store.fail = True

    failed = await manager.async_reset()

    assert failed["source"] == "downloaded"
    assert failed["storage_error_code"] == "eoai_mutation_rejected"
    assert "Check Home Assistant storage and retry" in failed["last_error"]
    assert manager.catalog == downloaded
    assert manager.etag == '"v2"'
    assert manager.store.saved["catalog"] == downloaded
    assert runtime.model_metadata("gpt-5.6")["reasoning"]["efforts"][-1] == "minimal"

    manager.store.fail = False
    succeeded = await manager.async_reset()

    assert succeeded["source"] == "bundled"
    assert succeeded["last_error"] is None
    assert manager.catalog is None
    assert manager.available_catalog == downloaded
    assert manager.etag == '"v2"'
    assert manager.store.saved["catalog"] is None
    assert manager.store.saved["available_catalog"] == downloaded
    assert runtime.model_metadata("gpt-5.6")["reasoning"]["efforts"] == [
        "none",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    ]


async def test_failed_refresh_keeps_downloaded_catalog_and_forced_retry_succeeds(
    manager, monkeypatch
):
    downloaded = candidate()
    transport(monkeypatch, json.dumps(downloaded).encode(), etag='"v2"')
    await manager.async_check(force=True)
    await manager.async_apply_update()
    manager.last_checked = 0.0
    failed_get = transport(monkeypatch, error=TimeoutError())

    failed = await manager.async_update()

    assert failed["source"] == "downloaded"
    assert failed["last_error"]
    assert manager.catalog == downloaded
    assert manager.store.saved["catalog"] == downloaded
    assert failed_get.call_count == 1
    assert manager.available_catalog is None
    assert manager.store.saved["available_catalog"] is None
    assert manager.etag == '"v2"'
    assert runtime.model_metadata("gpt-5.6")["reasoning"]["efforts"][-1] == "minimal"

    refreshed = candidate()
    refreshed["catalog_version"] += 1
    refreshed["models"][0]["display_name"] += " refreshed"
    success_get = transport(monkeypatch, json.dumps(refreshed).encode(), etag='"v3"')

    succeeded = await manager.async_update(force=True)

    assert success_get.call_count == 1
    assert succeeded["source"] == "downloaded"
    assert succeeded["update_available"] is True
    assert succeeded["last_error"] is None
    assert manager.catalog == downloaded
    assert manager.available_catalog == refreshed
    assert manager.etag == '"v3"'
    assert manager.store.saved["catalog"] == downloaded
    assert manager.store.saved["available_catalog"] == refreshed


@pytest.mark.parametrize("damaged", ["available_catalog", "etag", "last_checked"])
async def test_load_keeps_active_catalog_when_other_cached_data_is_invalid(
    hass, damaged
):
    active = _versioned_candidate(increment=1)
    pending = _versioned_candidate(increment=2)
    saved = {
        "catalog": active,
        "available_catalog": pending,
        "etag": '"pending"',
        "last_checked": 1,
    }
    saved[damaged] = {"invalid": True}
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore(saved)
    await manager.async_load()
    assert manager.catalog == active and manager.status()["source"] == "downloaded"
    assert manager.available_catalog == (
        None if damaged == "available_catalog" else pending
    )
    assert manager.etag is None and manager.last_checked == 0.0


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("save_failure", [False, True])
async def test_clock_rollback_preserves_catalogues_through_failed_refresh_and_restart(
    hass, monkeypatch, pending, save_failure
):
    """A skewed saved clock cannot replace active/pending data with the bundle."""
    active = _versioned_candidate(increment=1)
    available = _versioned_candidate(increment=2) if pending else None
    store = MemoryStore(
        {
            "catalog": active,
            "available_catalog": available,
            "etag": '"downloaded"',
            "last_checked": 1_000_000.0,
        }
    )
    store.fail = save_failure
    now = 100.0  # Also proves zero/unchecked bypasses the near-epoch cooldown.
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    get = _chunked_transport(monkeypatch, b"", error=TimeoutError())
    manager = runtime.ModelCatalogManager(hass)
    manager.store = store

    await manager.async_load()

    assert manager.catalog == active
    assert manager.available_catalog == available
    assert manager.etag == '"downloaded"'
    assert manager.last_checked == 0.0
    assert manager.last_error is None
    assert data.model_metadata("gpt-6-astra")["display_name"] == "Updated 1"
    get.assert_not_called()  # Startup remains network-independent.
    assert store.save_calls == 0  # Normalize in memory; refresh owns persistence.

    failed = await manager.async_check()
    assert failed["last_error"]
    assert get.call_count == 1
    assert store.save_calls == 1
    assert store.saved["catalog"] == active
    assert store.saved["available_catalog"] == available
    assert store.saved["last_checked"] == (1_000_000.0 if save_failure else now)

    # Restart from the exact persisted snapshot, including an uncorrected future
    # timestamp if the failed refresh could not write its check time.
    restarted = runtime.ModelCatalogManager(hass)
    restarted.store = MemoryStore(store.saved)
    await restarted.async_load()
    assert restarted.catalog == active
    assert restarted.available_catalog == available
    assert restarted.etag == '"downloaded"'
    assert restarted.last_error is None
    assert restarted.last_checked == (0.0 if save_failure else now)

    now += runtime.UPDATE_INTERVAL
    get = _chunked_transport(monkeypatch, b"", status=304)
    refreshed = await restarted.async_check()
    assert get.call_count == 1
    assert get.call_args.kwargs["headers"] == {"If-None-Match": '"downloaded"'}
    assert refreshed["last_error"] is None
    assert refreshed["last_checked"] == now
    assert restarted.store.saved["catalog"] == active
    assert restarted.store.saved["available_catalog"] == available
    assert restarted.store.saved["last_checked"] == now
    final = runtime.ModelCatalogManager(hass)
    final.store = MemoryStore(restarted.store.saved)
    await final.async_load()
    assert final.catalog == active
    assert final.available_catalog == available
    assert final.etag == '"downloaded"'
    assert final.last_checked == now


@pytest.mark.parametrize("now", [0.0, 0.1, 100.0])
async def test_unchecked_catalogue_refreshes_near_epoch(hass, monkeypatch, now):
    """A zero timestamp is an unchecked sentinel, even at the Unix epoch."""
    active = _versioned_candidate(increment=1)
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore(
        {"catalog": active, "etag": '"active"', "last_checked": 0}
    )
    monkeypatch.setattr(runtime.time, "time", lambda: now)
    await manager.async_load()
    get = _chunked_transport(monkeypatch, b"", status=304)
    await manager.async_check()
    assert get.call_count == 1
    assert manager.catalog == active
    assert manager.store.saved["last_checked"] == now
    await manager.async_check()
    assert get.call_count == (2 if now == 0 else 1)


async def test_skewed_timestamp_download_keeps_explicit_apply_semantics(
    hass, monkeypatch
):
    active = _versioned_candidate(increment=1)
    pending = _versioned_candidate(increment=2)
    downloaded = _versioned_candidate(increment=3)
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore(
        {
            "catalog": active,
            "available_catalog": pending,
            "etag": '"pending"',
            "last_checked": 1_000_000,
        }
    )
    monkeypatch.setattr(runtime.time, "time", lambda: 100.0)
    await manager.async_load()
    manager._candidate_preserves_saved_requests = AsyncMock(return_value=True)
    get = _chunked_transport(monkeypatch, json.dumps(downloaded).encode(), etag='"new"')
    await manager.async_check()
    assert get.call_count == 1
    assert manager.catalog == active
    assert manager.available_catalog == downloaded
    assert data.model_metadata("gpt-6-astra")["display_name"] == "Updated 1"
    restarted = runtime.ModelCatalogManager(hass)
    restarted.store = MemoryStore(manager.store.saved)
    await restarted.async_load()
    assert restarted.catalog == active
    assert restarted.available_catalog == downloaded
    assert restarted.etag == '"new"'
    assert restarted.last_checked == 100.0


@pytest.mark.parametrize(
    "corruption", ["catalog", "available_catalog", "etag", "incompatible_catalog"]
)
async def test_future_timestamp_does_not_bypass_other_storage_validation(
    hass, monkeypatch, corruption
):
    saved = {
        "catalog": _versioned_candidate(increment=1),
        "available_catalog": _versioned_candidate(increment=2),
        "etag": '"valid"',
        "last_checked": 1_000_000,
    }
    saved[corruption] = {"invalid": True} if corruption != "etag" else "bad\netag"
    manager = runtime.ModelCatalogManager(hass)
    manager.store = MemoryStore(saved)
    monkeypatch.setattr(runtime.time, "time", lambda: 100.0)
    await manager.async_load()
    assert manager.catalog == (None if corruption == "catalog" else saved["catalog"])
    assert manager.available_catalog == (
        None if corruption == "available_catalog" else saved["available_catalog"]
    )
    assert manager.incompatible_catalog is None
    assert manager.last_checked == 0.0
    assert manager.etag is None
    assert manager.last_error
    assert manager.store.save_calls == 0


@pytest.mark.parametrize("raw", [[], "invalid catalogue"])
async def test_malformed_catalogue_store_falls_back_without_overwriting(
    check_manager, raw
):
    check_manager.store = MemoryStore(raw)
    await check_manager.async_load()
    assert check_manager.catalog is None
    assert check_manager.available_catalog is None
    assert check_manager.status()["source"] == "bundled"
    assert "using bundled data" in check_manager.last_error
    assert check_manager.store.saved == raw
    assert check_manager.store.save_calls == 0


@pytest.mark.parametrize("malformed", ["v3", "deep"])
async def test_malformed_active_generation_preserves_independent_staged_update(
    hass, malformed
):
    if malformed == "v3":
        damaged = {
            "schema_version": 3,
            "catalog_version": 3,
            "defaults": {},
            "models": [None],
        }
    else:
        nested = []
        for _ in range(1200):
            nested = [nested]
        damaged = {
            "schema_version": data.BUNDLED_CATALOG["schema_version"],
            "extra": nested,
        }
    staged = _versioned_candidate()
    manager = runtime.ModelCatalogManager(hass)
    # Return the decoded Store payload, without adding a recursive copy in the test.
    manager.store = SimpleNamespace(
        async_load=AsyncMock(
            return_value={"catalog": damaged, "available_catalog": staged}
        ),
        async_save=AsyncMock(),
    )
    await manager.async_load()
    assert manager.catalog is None
    assert manager.available_catalog == staged
    assert manager.status()["last_error"]
    manager.store.async_save.assert_not_awaited()


@pytest.mark.parametrize("increment", [0, 1, 2])
async def test_staged_integrity_and_failed_check_status_survive_restart(
    check_manager, monkeypatch, increment
):
    staged = _versioned_candidate(increment=2)
    _chunked_transport(monkeypatch, json.dumps(staged).encode())
    assert (await check_manager.async_check(force=True))["check_outcome"] == "success"

    replacement = _versioned_candidate(increment=increment)
    replacement["models"][0]["display_name"] = "Different release"
    _chunked_transport(monkeypatch, json.dumps(replacement).encode())
    rejected = await check_manager.async_check(force=True)
    assert rejected["check_outcome"] == "validation"
    assert rejected["last_check_error"]
    assert check_manager.available_catalog == staged

    restarted = runtime.ModelCatalogManager(check_manager.hass)
    restarted.store = check_manager.store
    await restarted.async_load()
    assert restarted.available_catalog == staged
    assert (await restarted.async_check())["last_check_error"] == rejected[
        "last_check_error"
    ]

    newer = _versioned_candidate(increment=3)
    _chunked_transport(monkeypatch, json.dumps(newer).encode())
    assert (await restarted.async_check(force=True))["last_check_error"] is None
    assert restarted.available_catalog == newer


async def test_explicit_bundled_reset_repairs_native_store_and_keeps_evidence(
    hass, monkeypatch
):
    manager = runtime.ModelCatalogManager(hass)
    path = Path(manager.store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = path.with_name(path.name + ".corrupt.test")
    evidence.write_bytes(b"quarantined catalogue bytes")
    await manager.async_load()
    assert manager.store.corruption_unavailable
    assert manager.status()["source"] == "bundled"
    assert manager.status()["check_outcome"] == "unchecked"
    assert not path.exists()
    inventory = AsyncMock(side_effect=ValueError("Unavailable assistant"))
    monkeypatch.setattr(manager, "_candidate_inventory", inventory)

    result = await manager.async_reset()
    assert result["last_error"] is None
    inventory.assert_not_awaited()
    assert evidence.read_bytes() == b"quarantined catalogue bytes"
    assert not manager.store.corruption_unavailable
    restarted = runtime.ModelCatalogManager(hass)
    await restarted.async_load()
    assert restarted.status()["last_error"] is None
    assert restarted.catalog is None
    staged = _versioned_candidate()
    _chunked_transport(monkeypatch, json.dumps(staged).encode())
    assert (await restarted.async_check(force=True))["update_available"]
    assert evidence.read_bytes() == b"quarantined catalogue bytes"


async def test_catalogue_setup_retry_cleans_up_partial_registration(hass, monkeypatch):
    cancelled = Mock()
    register = Mock(side_effect=[RuntimeError("registration failed"), None])
    monkeypatch.setattr(
        runtime, "async_track_time_interval", Mock(return_value=cancelled)
    )
    monkeypatch.setattr(runtime.websocket_api, "async_register_command", register)
    monkeypatch.setattr(runtime.ModelCatalogManager, "async_load", AsyncMock())
    with pytest.raises(RuntimeError, match="registration failed"):
        await runtime.async_setup_model_catalog(hass)
    assert runtime.DATA_MANAGER not in hass.data
    assert runtime._DATA_REFRESH not in hass.data
    cancelled.assert_called_once()

    await runtime.async_setup_model_catalog(hass)
    manager = hass.data[runtime.DATA_MANAGER]
    await runtime.async_setup_model_catalog(hass)
    assert hass.data[runtime.DATA_MANAGER] is manager
    assert register.call_count == 2
    runtime.async_stop_model_catalog_refresh(hass)


async def test_refresh_waits_for_authoritative_readback_after_lost_write_acknowledgement(
    check_manager, monkeypatch
):
    manager = check_manager
    candidate = _label_candidate()
    fetch = _chunked_transport(monkeypatch, json.dumps(candidate).encode())
    write = manager.store.async_save

    async def committed_then_failed(payload):
        await write(payload)
        raise OSError("catalogue write acknowledgement lost")

    unavailable = AsyncMock(side_effect=OSError("readback unavailable"))
    with monkeypatch.context() as fault:
        fault.setattr(manager.store, "async_save", committed_then_failed)
        fault.setattr(manager.store, "async_load", unavailable)
        pending = await manager.async_check(force=True)
        assert not pending["update_available"]
        assert (
            pending["storage_error_code"] == "eoai_mutation_uncertain_recovery_pending"
        )
        assert await manager.async_check(force=True) == pending
        assert fetch.call_count == 1
        assert manager.store.save_calls == 1
        assert unavailable.await_count == 2
    recovered = await manager.async_check()
    assert recovered["update_available"]
    assert recovered["last_error"] is None
    assert "storage_error_code" not in recovered
    assert manager.available_catalog == candidate
    assert fetch.call_count == 1 and manager.store.save_calls == 1


async def test_reset_recovers_committed_bundled_catalogue_without_second_write(
    check_manager, monkeypatch
):
    manager = check_manager
    candidate = _label_candidate()
    manager.available_catalog = candidate
    assert (await manager.async_apply_update())["source"] == "downloaded"
    activate = runtime.activate_catalog

    def interrupt(value):
        if value is None:
            raise RuntimeError("cannot publish bundled model metadata yet")
        activate(value)

    with monkeypatch.context() as fault:
        fault.setattr(runtime, "activate_catalog", interrupt)
        pending = await manager.async_reset()
        assert pending["source"] == "downloaded"
        assert (
            pending["storage_error_code"] == "eoai_mutation_committed_recovery_pending"
        )
        assert manager.store.saved["catalog"] is None
        assert manager.store.save_calls == 2
    recovered = await manager.async_reset()
    assert recovered["source"] == "bundled"
    assert recovered["last_error"] is None
    assert recovered["update_available"]
    assert manager.available_catalog == candidate
    assert manager.store.save_calls == 2


async def test_bundled_reset_keeps_store_restored_by_operator_during_repair(
    hass, monkeypatch
):
    manager = runtime.ModelCatalogManager(hass)
    native_store = manager.store
    path = Path(native_store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = path.with_name(path.name + ".corrupt.test")
    evidence.write_bytes(b"quarantined")
    await manager.async_load()
    assert native_store.corruption_unavailable and not path.exists()
    restored = json.dumps(
        {
            "version": 1,
            "minor_version": 1,
            "key": native_store.key,
            "data": {"catalog": _label_candidate()},
        }
    ).encode()
    write = manager._write_repaired_store

    def concurrent_restore(payload):
        path.write_bytes(restored)
        write(payload)

    monkeypatch.setattr(manager, "_write_repaired_store", concurrent_restore)
    outcome = await manager.async_reset()
    assert outcome["last_error"]
    assert path.read_bytes() == restored
    assert evidence.read_bytes() == b"quarantined"
    assert manager.catalog is None


async def test_catalogue_setup_failure_before_listener_registration_is_retryable(
    hass, monkeypatch
):
    load = AsyncMock(side_effect=[OSError("catalogue load failed"), None])
    monkeypatch.setattr(runtime.ModelCatalogManager, "async_load", load)
    timer = Mock(return_value=Mock())
    monkeypatch.setattr(runtime, "async_track_time_interval", timer)
    register = Mock()
    monkeypatch.setattr(runtime.websocket_api, "async_register_command", register)
    initial_listeners = hass.bus.async_listen_once.call_count
    with pytest.raises(OSError, match="catalogue load failed"):
        await runtime.async_setup_model_catalog(hass)
    assert runtime.DATA_MANAGER not in hass.data
    assert hass.bus.async_listen_once.call_count == initial_listeners
    timer.assert_not_called()
    register.assert_not_called()
    await runtime.async_setup_model_catalog(hass)
    try:
        assert runtime.DATA_MANAGER in hass.data
        assert hass.bus.async_listen_once.call_count == initial_listeners + 1
        timer.assert_called_once()
        register.assert_called_once()
    finally:
        runtime.async_stop_model_catalog_refresh(hass)


def test_catalogue_rejects_hosted_web_search_on_chat_completions():
    candidate = _versioned_candidate()
    model = next(item for item in candidate["models"] if item["id"] == "gpt-4.1")
    model["tools"]["web_search"]["chat_completions"] = {"support": "always"}
    with pytest.raises(
        ValueError, match="Hosted web search requires the Responses API"
    ):
        data.validate_catalog(candidate)
