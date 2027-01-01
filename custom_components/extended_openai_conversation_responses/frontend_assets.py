"""Production frontend asset manifest and static registration."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from typing import Final

from homeassistant.components.http import StaticPathConfig
from homeassistant.const import EVENT_HOMEASSISTANT_CLOSE
from homeassistant.core import Event, HomeAssistant

from .const import DOMAIN
from .operation_settlement import async_settle_owned_operation

_FRONTEND_ASSET_SETUP: Final = f"{DOMAIN}.frontend_asset_setup"
_FRONTEND_ASSET_LOCK: Final = f"{DOMAIN}.frontend_asset_lock"
_FRONTEND_ENTRY_URLS: Final = f"{DOMAIN}.frontend_entry_urls"
_PRODUCTION_DIR: Final = Path(__file__).parent / "frontend" / "dist"
_MANIFEST_PATH: Final = _PRODUCTION_DIR / "manifest.json"
_ASSET_URL_PREFIX: Final = f"/{DOMAIN}/frontend"


def _load_entry_urls_sync(root: Path | None = None) -> dict[str, str]:
    """Load and validate Vite entry URLs off the Home Assistant event loop."""
    try:
        manifest = root / "manifest.json" if root is not None else _MANIFEST_PATH
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as err:
        raise RuntimeError("Production frontend manifest is unavailable") from err
    if not isinstance(data, dict):
        raise RuntimeError("Production frontend manifest is invalid")

    urls: dict[str, str] = {}
    for entry in data.values():
        if not isinstance(entry, dict) or entry.get("isEntry") is not True:
            continue
        name = entry.get("name")
        filename = entry.get("file")
        if not isinstance(name, str) or not isinstance(filename, str):
            continue
        if not filename.startswith("assets/") or Path(filename).parent != Path(
            "assets"
        ):
            raise RuntimeError(f"Production frontend entry is invalid: {name}")
        candidate = (root or _PRODUCTION_DIR) / filename
        if not candidate.is_file():
            raise RuntimeError(f"Production frontend entry is unavailable: {name}")
        urls[name] = f"{_ASSET_URL_PREFIX}/{filename}"

    if "management" not in urls:
        raise RuntimeError("Production frontend entry is unavailable: management")
    return urls


def _snapshot_sync() -> tuple[TemporaryDirectory[str], dict[str, str]]:
    """Pin the loader, lazy chunks and gzip variants to the running HA version."""
    bundle = TemporaryDirectory(prefix="eoai-frontend-")
    try:
        root = Path(bundle.name)
        # Never follow links outside the public bundle during the copy.
        if (_PRODUCTION_DIR / "assets").is_symlink() or _MANIFEST_PATH.is_symlink():
            raise RuntimeError("Invalid production frontend bundle")
        shutil.copyfile(_MANIFEST_PATH, root / "manifest.json")
        assets = root / "assets"
        assets.mkdir()
        for source in (_PRODUCTION_DIR / "assets").glob("*"):
            if source.is_file() and not source.is_symlink():
                shutil.copyfile(source, assets / source.name)
        return bundle, _load_entry_urls_sync(root)
    except BaseException:
        bundle.cleanup()
        raise


def frontend_entry_url(hass: HomeAssistant, name: str) -> str:
    """Return one previously validated Vite entry URL from memory."""
    urls = hass.data.get(_FRONTEND_ENTRY_URLS)
    if not isinstance(urls, dict):
        raise RuntimeError("Production frontend assets are not registered")
    url = urls.get(name)
    if not isinstance(url, str):
        raise RuntimeError(f"Production frontend entry is unavailable: {name}")
    return url


async def async_register_frontend_assets(hass: HomeAssistant) -> None:
    """Register generated assets after one executor-backed manifest validation."""
    if hass.data.get(_FRONTEND_ASSET_SETUP):
        return

    async with hass.data.setdefault(_FRONTEND_ASSET_LOCK, asyncio.Lock()):
        if hass.data.get(_FRONTEND_ASSET_SETUP):
            return

        async def register() -> None:
            bundle, entry_urls = await hass.async_add_executor_job(_snapshot_sync)

            async def close_bundle(_event: Event) -> None:
                await asyncio.to_thread(bundle.cleanup)

            try:
                await hass.http.async_register_static_paths(
                    [
                        StaticPathConfig(
                            _ASSET_URL_PREFIX, bundle.name, cache_headers=True
                        )
                    ]
                )
            except BaseException:
                await asyncio.to_thread(bundle.cleanup)
                raise
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_bundle)
            hass.data[_FRONTEND_ENTRY_URLS] = entry_urls
            hass.data[_FRONTEND_ASSET_SETUP] = True

        await async_settle_owned_operation(register())
