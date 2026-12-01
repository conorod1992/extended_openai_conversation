"""Catalogue generations accompany every effective Management projection."""

import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.extended_openai_conversation_responses import (
    management_ui,
    model_catalog,
    model_catalog_manager,
)


@pytest.mark.parametrize("minimum", [None, "2026.11.0", "1" * 65])
def test_cached_incompatible_catalogue_bounds_version_and_retains_repair_metadata(
    minimum,
):
    status = {
        "schema_version": 2,
        "catalog_version": 7,
        "minimum_eoai_version": minimum,
        "unknown": "ignored",
    }
    saved = {"etag": '"version"', "incompatible_catalog": status}
    if minimum is not None and len(minimum) > 64:
        with pytest.raises(ValueError, match="Invalid minimum EOAI version"):
            model_catalog_manager._stored_refresh_metadata(saved)
    else:
        etag, checked, restored = model_catalog_manager._stored_refresh_metadata(saved)
        assert etag == '"version"'
        assert checked == 0
        assert restored == {
            key: status[key]
            for key in ("schema_version", "catalog_version", "minimum_eoai_version")
        }


async def test_catalogue_setup_rechecks_published_manager_after_waiting(
    hass, monkeypatch
):
    lock = asyncio.Lock()
    hass.data[model_catalog_manager._DATA_SETUP_LOCK] = lock
    constructor = Mock(side_effect=AssertionError("duplicate manager"))
    monkeypatch.setattr(model_catalog_manager, "ModelCatalogManager", constructor)
    existing = object()
    async with lock:
        setup = asyncio.create_task(
            model_catalog_manager.async_setup_model_catalog(hass)
        )
        await asyncio.sleep(0)
        assert not setup.done()
        hass.data[model_catalog_manager.DATA_MANAGER] = existing
    await setup
    assert hass.data[model_catalog_manager.DATA_MANAGER] is existing
    constructor.assert_not_called()


async def test_catalogue_status_is_lightweight_and_reports_active_generation(
    hass, monkeypatch
):
    manager = model_catalog_manager.ModelCatalogManager(hass)
    hass.data[model_catalog_manager.DATA_MANAGER] = manager
    connection = SimpleNamespace(send_result=Mock(), send_error=Mock())
    metadata = Mock(
        side_effect=AssertionError("Status must not build model projections")
    )
    monkeypatch.setattr(model_catalog_manager, "model_metadata", metadata)
    await inspect.unwrap(model_catalog_manager.websocket_catalog)(
        hass, connection, {"id": 1, "action": "status"}
    )
    connection.send_result.assert_called_once_with(1, manager.status())
    assert manager.status()["catalog_generation"] == model_catalog.catalog_generation()
    connection.send_error.assert_not_called()
    metadata.assert_not_called()


@pytest.mark.parametrize("action", ["get", "retention_get", "validate"])
async def test_effective_projection_generation_changes_without_configuration_revision(
    hass, management_agent, management_message, action
):
    message = management_message("configuration", action)
    if action == "validate":
        message["config"] = {"api_mode": "responses"}
    before = await management_ui.async_management_command(hass, "admin", True, message)
    generation = model_catalog.catalog_generation()
    assert before["catalog_generation"] == generation
    assert before["catalog_version"] == model_catalog.active_catalog_version()
    model_catalog.activate_catalog(None)
    try:
        after = await management_ui.async_management_command(
            hass, "admin", True, message
        )
        assert after["catalog_generation"] > generation
        assert after["config"] == before["config"]
        assert after.get("revision") == before.get("revision")
    finally:
        model_catalog.activate_catalog(None)
