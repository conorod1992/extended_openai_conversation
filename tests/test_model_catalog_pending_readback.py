"""Verify uncertain catalogue writes reconcile against the original durable generation."""

from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    model_catalog_manager as catalog,
)
from tests.test_model_catalog_refresh_failures import MemoryStore, _label_candidate


async def test_catalogue_discards_uncommitted_candidate_when_original_disk_data_returns(
    hass, monkeypatch
):
    manager = catalog.ModelCatalogManager(hass)
    store = manager.store = MemoryStore()
    candidate = _label_candidate()
    await manager._save(None, candidate, None, 0)
    await manager.async_load()
    original_load = store.async_load
    original_save = store.async_save
    failed_load = AsyncMock(side_effect=OSError("readback unavailable"))
    fail_write = AsyncMock(side_effect=OSError("write unavailable"))
    monkeypatch.setattr(store, "async_load", failed_load)
    monkeypatch.setattr(store, "async_save", fail_write)
    try:
        pending = await manager.async_apply_update()
        assert pending["source"] == "bundled"
        assert (
            pending["storage_error_code"] == "eoai_mutation_uncertain_recovery_pending"
        )
        with pytest.raises(catalog.HomeAssistantError):
            catalog.require_catalogue_publication_complete(hass)
        monkeypatch.setattr(store, "async_load", original_load)
        monkeypatch.setattr(store, "async_save", original_save)
        result = await manager.async_apply_update()
        assert result["catalog_version"] == candidate["catalog_version"]
        assert result["last_error"] is None
        assert store.save_calls == 2
        fail_write.assert_awaited_once()
        catalog.require_catalogue_publication_complete(hass)
    finally:
        catalog.activate_catalog(None)


async def test_newly_compatible_cached_receipt_does_not_replace_a_saved_success_outcome(
    hass,
):
    manager = catalog.ModelCatalogManager(hass)
    manager.store = MemoryStore(
        {
            "check_outcome": "success",
            "last_checked": 100.0,
            "etag": '"old"',
            "incompatible_catalog": {
                "minimum_eoai_version": None,
                "catalog_version": catalog.BUNDLED_CATALOG["catalog_version"],
                "schema_version": catalog.BUNDLED_CATALOG["schema_version"],
            },
        }
    )
    try:
        await manager.async_load()
        assert manager.incompatible_catalog is None
        assert manager.check_outcome == "success"
        assert manager.last_checked == 0.0
        assert manager.etag is None
    finally:
        catalog.activate_catalog(None)
