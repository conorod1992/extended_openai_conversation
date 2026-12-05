"""Verify model catalogue recovery treats persisted generations as authoritative."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.extended_openai_conversation_responses import (
    model_catalog_manager as catalog,
)
from homeassistant.exceptions import UnsupportedStorageVersionError


async def test_invalid_unicode_does_not_replace_last_saved_route(hass):
    manager = catalog.ModelCatalogManager(hass)
    await manager._async_load_saved({"affected_route": ["previous", "model"]})
    await manager._async_load_saved({"affected_route": ["invalid\ud800", None]})
    assert manager._last_check_route == ("previous", "model")


@pytest.mark.parametrize("cached_generation", ["buffered", "empty"])
async def test_catalogue_refuses_ambiguous_store_readback(hass, cached_generation):
    manager = catalog.ModelCatalogManager(hass)
    if cached_generation == "buffered":
        manager.store._data = {}
    else:
        manager.store._load_empty = True
    with pytest.raises(OSError, match="no authoritative readback"):
        await manager._async_readback()


async def test_unsupported_catalogue_store_is_a_rejected_write(hass):
    manager = catalog.ModelCatalogManager(hass)
    error = UnsupportedStorageVersionError("catalogue", 99, 1)
    manager.store = SimpleNamespace(
        async_save=AsyncMock(side_effect=error),
        async_load=AsyncMock(),
    )
    with pytest.raises(UnsupportedStorageVersionError) as raised:
        await manager._save(None, None, None, 42)
    assert raised.value is error
    assert catalog.mutation_failure(error).outcome == "rejected"
    assert manager._pending_payload is None
    manager.store.async_load.assert_not_awaited()


async def test_failed_check_keeps_existing_uncertain_generation_for_retry(
    hass, monkeypatch
):
    manager = catalog.ModelCatalogManager(hass)
    pending = {"catalog": None, "last_checked": 21}
    manager._pending_payload = pending
    save = AsyncMock(side_effect=OSError("cannot write"))
    monkeypatch.setattr(manager, "_save", save)

    await manager._record_failed_check(
        42, transient=False, error=ValueError("invalid update")
    )

    save.assert_awaited_once()
    assert manager.last_checked == 0
    assert manager.last_error == catalog._PENDING_MESSAGE
    assert manager._pending_payload is pending
