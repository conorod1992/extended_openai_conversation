"""Tests for the generated production frontend asset boundary."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.extended_openai_conversation_responses import frontend_assets
from custom_components.extended_openai_conversation_responses.const import DOMAIN


async def test_checked_in_production_entry_is_hashed_and_present(hass) -> None:
    hass.http.register_view = Mock()
    await frontend_assets.async_register_frontend_assets(hass)
    management = frontend_assets.frontend_entry_url(hass, "management")

    assert management.startswith(f"/{DOMAIN}/frontend/assets/management-")
    assert management.endswith(".js")

    relative = management.removeprefix(f"/{DOMAIN}/frontend/")
    assert (frontend_assets._PRODUCTION_DIR / relative).is_file()

    manifest = json.loads(frontend_assets._MANIFEST_PATH.read_text(encoding="utf-8"))
    debug_panel = next(
        entry
        for source, entry in manifest.items()
        if source.endswith("/debug-panel.js")
    )
    assert debug_panel.get("isDynamicEntry") is True
    assert str(debug_panel.get("file", "")).startswith("assets/debug-panel-")


async def test_frontend_entry_rejects_missing_manifest_asset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hass
) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "source.js": {
                    "file": "assets/management-missing.js",
                    "name": "management",
                    "isEntry": True,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", manifest)
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", tmp_path)

    with pytest.raises(RuntimeError, match="management"):
        await frontend_assets.async_register_frontend_assets(hass)
    assert frontend_assets._FRONTEND_ENTRY_URLS not in hass.data
    assert frontend_assets._FRONTEND_ASSET_SETUP not in hass.data
    hass.http.register_view.assert_not_called()


@pytest.mark.asyncio
async def test_register_frontend_assets_once_with_cache_headers() -> None:
    listeners = []
    register = Mock()
    hass = SimpleNamespace(
        data={},
        async_add_executor_job=AsyncMock(side_effect=lambda callback: callback()),
        bus=SimpleNamespace(
            async_listen_once=lambda _, callback: listeners.append(callback)
        ),
        http=SimpleNamespace(register_view=register),
    )
    await frontend_assets.async_register_frontend_assets(cast(Any, hass))
    await frontend_assets.async_register_frontend_assets(cast(Any, hass))
    register.assert_called_once()
    view = register.call_args.args[0]
    assert view.url == f"/{DOMAIN}/frontend/assets/{{filename}}"
    assert view.assets
    await listeners[0](None)
    assert not view.assets


async def test_concurrent_asset_registration_survives_caller_cancellation(
    hass, monkeypatch
):
    entered = asyncio.Event()
    finish = asyncio.Event()
    original = hass.async_add_executor_job

    async def load(callback, *args):
        if callback is frontend_assets._snapshot_sync:
            entered.set()
            await finish.wait()
        return await original(callback, *args)

    monkeypatch.setattr(hass, "async_add_executor_job", load)
    hass.http.register_view = Mock()
    first = asyncio.create_task(frontend_assets.async_register_frontend_assets(hass))
    await entered.wait()
    second = asyncio.create_task(frontend_assets.async_register_frontend_assets(hass))
    first.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    hass.http.register_view.assert_called_once()
    assert frontend_assets.frontend_entry_url(hass, "management")


async def test_manifest_invalid_utf8_is_reported_as_unavailable(monkeypatch, tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"\xff")
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", manifest)
    with pytest.raises(RuntimeError, match="manifest is unavailable"):
        frontend_assets._load_entry_urls_sync()


async def test_failed_registration_can_retry(hass):
    hass.http.register_view = Mock(
        side_effect=[RuntimeError("registration failed"), None]
    )
    with pytest.raises(RuntimeError, match="registration failed"):
        await frontend_assets.async_register_frontend_assets(hass)
    assert frontend_assets._FRONTEND_ENTRY_URLS not in hass.data
    await frontend_assets.async_register_frontend_assets(hass)
    assert hass.http.register_view.call_count == 2


def test_asset_snapshot_rejects_external_links(tmp_path, monkeypatch):
    folder = tmp_path / "dist"
    folder.mkdir()
    external = tmp_path / "external"
    external.mkdir()
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", folder)
    manifest = folder / "manifest.json"
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", manifest)
    assets = folder / "assets"
    assets.symlink_to(external, target_is_directory=True)
    with pytest.raises(RuntimeError, match="Invalid production frontend bundle"):
        frontend_assets._snapshot_sync()
    assets.unlink()
    assets.mkdir()
    (external / "private.js").write_text("private", encoding="utf-8")
    (assets / "management.js").symlink_to(external / "private.js")
    manifest.write_text(
        json.dumps(
            {
                "entry": {
                    "isEntry": True,
                    "name": "management",
                    "file": "assets/management.js",
                }
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="entry is unavailable"):
        frontend_assets._snapshot_sync()


async def test_partial_bundle_fails_before_publication_and_retries(
    hass, tmp_path, monkeypatch
):
    import shutil

    root = tmp_path / "dist"
    await hass.async_add_executor_job(
        shutil.copytree, frontend_assets._PRODUCTION_DIR, root
    )
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", root)
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", root / "manifest.json")
    hass.http.register_view = Mock()
    lazy = next((root / "assets").glob("debug-panel-*.js"))
    saved = lazy.read_bytes()
    lazy.unlink()
    with pytest.raises(RuntimeError, match="Incomplete frontend update"):
        await frontend_assets.async_register_frontend_assets(hass)
    lazy.write_bytes(saved)
    gz = lazy.with_suffix(".js.gz")
    original = gz.read_bytes()
    gz.unlink()
    with pytest.raises(RuntimeError, match="Invalid production frontend asset"):
        await frontend_assets.async_register_frontend_assets(hass)
    gz.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="Incomplete frontend update"):
        await frontend_assets.async_register_frontend_assets(hass)
    hass.http.register_view.assert_not_called()
    gz.write_bytes(original)
    await frontend_assets.async_register_frontend_assets(hass)
    hass.http.register_view.assert_called_once()


async def test_snapshot_http_variants_and_private_paths():
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request

    assets, _ = await asyncio.to_thread(frontend_assets._snapshot_sync)
    view = frontend_assets._AssetView(assets)
    name = next(n for n in assets if n.endswith(".js"))
    for path in ("../manifest.json", "bundle.sha256", name + ".gz", "other.js"):
        with pytest.raises(web.HTTPNotFound):
            await view.get(make_mocked_request("GET", "/"), path)
    with pytest.raises(web.HTTPNotAcceptable):
        await view.get(
            make_mocked_request("GET", "/", headers={"Accept-Encoding": "*;q=0"}), name
        )
    for accept, compressed in (
        ("gzip", True),
        ("identity;q=1,gzip;q=0.4", False),
        ("gzip;q=0,*", False),
        ("gzip;q=0", False),
        ("br, gzip;q=0.5", True),
        ("identity", False),
    ):
        request = make_mocked_request("GET", "/", headers={"Accept-Encoding": accept})
        response = await view.get(request, name)
        assert response.body == assets[name][int(compressed)][0]
        assert response.headers["Vary"] == "Accept-Encoding"
        assert "max-age=" in response.headers["Cache-Control"]
        conditional = make_mocked_request(
            "GET",
            "/",
            headers={
                "Accept-Encoding": accept,
                "If-None-Match": response.headers["ETag"],
            },
        )
        assert (await view.get(conditional, name)).status == 304


async def test_read_failure_and_no_temp_storage(hass, monkeypatch):
    from tempfile import TemporaryDirectory

    hass.http.register_view = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(
            Path, "read_bytes", Mock(side_effect=PermissionError("unreadable"))
        )
        with pytest.raises(PermissionError):
            await frontend_assets.async_register_frontend_assets(hass)
    hass.http.register_view.assert_not_called()
    monkeypatch.setattr(
        TemporaryDirectory, "__init__", Mock(side_effect=OSError("no space"))
    )
    await frontend_assets.async_register_frontend_assets(hass)
    hass.http.register_view.assert_called_once()


def test_unlisted_upgrade_files_are_ignored_and_never_served(tmp_path, monkeypatch):
    import shutil

    expected = frontend_assets._snapshot_sync()
    root = shutil.copytree(frontend_assets._PRODUCTION_DIR, tmp_path / "dist")
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", root)
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", root / "manifest.json")
    for name in ["old.js", "old.js.gz", "._management.js", "stale.css"]:
        (root / "assets" / name).write_bytes(b"never publish")
        assert frontend_assets._snapshot_sync() == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "invalid\n../outside.js",
        "invalid\nunsafe\\x.js",
        "invalid\n._sidecar.js",
        "invalid\nmanifest.json",
    ],
)
def test_inventory_rejects_empty_or_unsafe_paths(bad, tmp_path, monkeypatch):
    import shutil

    root = shutil.copytree(frontend_assets._PRODUCTION_DIR, tmp_path / "dist")
    monkeypatch.setattr(frontend_assets, "_PRODUCTION_DIR", root)
    monkeypatch.setattr(frontend_assets, "_MANIFEST_PATH", root / "manifest.json")
    (root / "bundle.sha256").write_text(bad, encoding="ascii")
    with pytest.raises(RuntimeError, match=r"inventory|Incomplete frontend update"):
        frontend_assets._snapshot_sync()
