"""Production frontend asset manifest and static registration."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Final

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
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


def _load_entry_urls_sync(manifest: bytes | None = None) -> dict[str, str]:
    """Load and validate Vite entry URLs off the Home Assistant event loop."""
    try:
        data = json.loads(
            manifest if manifest is not None else _MANIFEST_PATH.read_bytes()
        )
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
        candidate = _PRODUCTION_DIR / filename
        if candidate.is_symlink() or not candidate.is_file():
            raise RuntimeError(f"Production frontend entry is unavailable: {name}")
        urls[name] = f"{_ASSET_URL_PREFIX}/{filename}"

    if "management" not in urls:
        raise RuntimeError("Production frontend entry is unavailable: management")
    return urls


# Content and validators are prepared once off the event loop. Request paths
# only ever select a key, never a file on the Home Assistant host.
type _Variant = tuple[bytes, str]
type _Assets = dict[str, tuple[_Variant, _Variant]]


def _snapshot_sync() -> tuple[_Assets, dict[str, str]]:
    """Pin one complete build without depending on writable or temporary storage."""
    directory = _PRODUCTION_DIR / "assets"
    checksum = _PRODUCTION_DIR / "bundle.sha256"
    if any(
        path.is_symlink()
        for path in (_PRODUCTION_DIR, directory, _MANIFEST_PATH, checksum)
    ):
        raise RuntimeError("Invalid production frontend bundle")
    manifest = _MANIFEST_PATH.read_bytes()
    urls = _load_entry_urls_sync(manifest)
    digest = sha256(manifest)
    assets: _Assets = {}

    def read(path: Path) -> _Variant:
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(
                "Incomplete frontend update. Invalid production frontend asset"
            )
        body = path.read_bytes()
        validator = sha256(body)
        digest.update(validator.digest())
        return body, validator.hexdigest()

    # The digest covers the ordered names as well as both representations.
    # Upgrades may leave unrelated chunks behind. Never open or serve them.
    inventory = checksum.read_text("ascii").splitlines()
    for name in inventory[1:]:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.(?:js|css)", name):
            raise RuntimeError("Invalid production frontend inventory")
        digest.update((name + "\0").encode())
        assets[name] = (read(directory / name), read(directory / (name + ".gz")))
    if len(inventory) < 2 or digest.hexdigest() != inventory[0]:
        raise RuntimeError(
            "Incomplete frontend update. Finish installing Extended OpenAI and restart Home Assistant."
        )
    return assets, urls


class _AssetView(HomeAssistantView):
    """Serve only public build assets, including late imports after an update."""

    url = _ASSET_URL_PREFIX + "/assets/{filename}"
    name = f"api:{DOMAIN}:frontend"
    requires_auth = False

    def __init__(self, assets: _Assets) -> None:
        self.assets = assets

    async def get(self, request: web.Request, filename: str) -> web.Response:
        variants = self.assets.get(filename)
        if variants is None:
            raise web.HTTPNotFound
        # Parse bounded HTTP quality values. A client may explicitly disable
        # gzip even when a wildcard permits other encodings.
        quality = {
            match[1].lower(): float(match[2] or 1)
            for part in request.headers.get("Accept-Encoding", "").split(",")
            if (
                match := re.fullmatch(
                    r"\s*(gzip|identity|\*)\s*(?:;\s*q=(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?))?\s*",
                    part,
                    re.I,
                )
            )
        }
        gzip_quality = quality.get("gzip", quality.get("*", 0))
        identity = quality.get("identity", 0 if quality.get("*") == 0 else 1)
        if not gzip_quality and not identity:
            raise web.HTTPNotAcceptable
        compressed = gzip_quality > 0 and gzip_quality >= quality.get("identity", 0)
        body, tag = variants[int(compressed)]
        headers = {
            "Vary": "Accept-Encoding",
            "Cache-Control": "public, max-age=2678400",
            "ETag": f'"{tag}"',
        }
        if any(t.value in (tag, "*") for t in request.if_none_match or ()):
            return web.Response(status=304, headers=headers)
        if compressed:
            headers["Content-Encoding"] = "gzip"
        return web.Response(
            body=body,
            headers=headers,
            content_type="text/css" if filename.endswith(".css") else "text/javascript",
        )

    head = get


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
            assets, entry_urls = await hass.async_add_executor_job(_snapshot_sync)

            async def close_bundle(_event: Event) -> None:
                assets.clear()

            hass.http.register_view(_AssetView(assets))
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_bundle)
            hass.data[_FRONTEND_ENTRY_URLS] = entry_urls
            hass.data[_FRONTEND_ASSET_SETUP] = True

        await async_settle_owned_operation(register())
