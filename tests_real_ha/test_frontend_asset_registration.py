"""Serve the complete bundled frontend through Home Assistant's actual HTTP app."""

from __future__ import annotations

import gzip
import json
from typing import Any

import pytest

from custom_components.extended_openai_conversation_responses import frontend_assets
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.debug_ui import async_setup_debug_ui
from custom_components.extended_openai_conversation_responses.management_ui import async_setup_management_ui
from homeassistant.core import HomeAssistant

from tests_real_ha.test_management_backend_acceptance import _entry, _setup_entry


@pytest.mark.asyncio
@pytest.mark.usefixtures("socket_enabled")  # The HTTP client starts a real loopback server.
async def test_startup_serves_bundled_assets_idempotently(
    hass: HomeAssistant, aiohttp_client: Any
) -> None:
    """Repeated setup preserves one production asset root and serves every chunk."""
    await _setup_entry(hass, _entry("Frontend Bundle Acceptance"))
    await async_setup_debug_ui(hass)
    await async_setup_management_ui(hass)

    client = await aiohttp_client(hass.http.app)
    manifest = json.loads(
        await hass.async_add_executor_job(
            frontend_assets._MANIFEST_PATH.read_text, "utf-8"
        )
    )
    files = {entry["file"] for entry in manifest.values()}

    for filename in files:
        expected = await hass.async_add_executor_job(
            (frontend_assets._PRODUCTION_DIR / filename).read_bytes
        )
        url = f"{frontend_assets._ASSET_URL_PREFIX}/{filename}"
        response = await client.get(url)
        assert response.status == 200, url
        assert await response.read() == expected, url

    management_url = frontend_assets.frontend_entry_url(hass, "management")
    response = await client.get(management_url)
    assert response.status == 200
    assert response.content_type in {"text/javascript", "application/javascript"}

    # The same hashed URL serves the gzip sidecar or original bytes.
    compressed = await client.get(
        management_url, headers={"Accept-Encoding": "gzip"}, auto_decompress=False
    )
    assert compressed.status == 200
    assert compressed.headers["Content-Encoding"] == "gzip"
    assert compressed.headers["Vary"] == "Accept-Encoding"
    assert compressed.content_type == response.content_type
    identity = await client.get(management_url, headers={"Accept-Encoding": "identity"})
    assert identity.status == 200
    assert "Content-Encoding" not in identity.headers
    assert gzip.decompress(await compressed.read()) == await identity.read()

    # Raw source modules are build inputs, not production HTTP assets.
    for name in ("management-panel.js", "debug-panel.js", "knowledge-panel.js"):
        response = await client.get(f"/{DOMAIN}/{name}")
        assert response.status == 404 or (
            response.status == 200 and response.content_type == "text/html"
        ), name


@pytest.mark.usefixtures("socket_enabled")
async def test_registered_frontend_survives_in_place_replacement(
    hass, aiohttp_client, tmp_path, monkeypatch
):
    """Cold entry and lazy imports use the same release until HA restarts."""
    import shutil

    original = frontend_assets._PRODUCTION_DIR
    installed = tmp_path / "dist"
    await hass.async_add_executor_job(shutil.copytree, original, installed)
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", installed)
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", installed / "manifest.json")
    await _setup_entry(hass, _entry("Upgrade in progress"))
    entry = frontend_assets.frontend_entry_url(hass, "management")
    client = await aiohttp_client(hass.http.app)
    # No browser cache or warm request. Remove the entire old public directory.
    await hass.async_add_executor_job(installed.rename, tmp_path / "old")
    await frontend_assets.async_register_frontend_assets(hass)
    assert frontend_assets.frontend_entry_url(hass, "management") == entry
    manifest = json.loads(await hass.async_add_executor_job(
        (original / "manifest.json").read_text, "utf-8"
    ))
    for part in manifest.values():
        filename = part["file"]
        response = await client.get(f"{frontend_assets._ASSET_URL_PREFIX}/{filename}")
        assert response.status == 200
        assert await response.read() == await hass.async_add_executor_job(
            (original / filename).read_bytes
        )
