"""Confirmed loopback HTTP for disposable Home Assistant browser profiles."""

from __future__ import annotations

import json
from pathlib import Path

LOOPBACK = "127.0.0.1"


def uses_legacy_http_yaml() -> bool:
    """Only the oldest supported Core series still needs a YAML listener."""
    from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

    return (MAJOR_VERSION, MINOR_VERSION) == (2026, 7)


def write_local_http_config(config_dir: Path, port: int) -> None:
    """Seed a confirmed local listener in the disposable HA profile only."""
    from homeassistant.components.http import config as http
    from homeassistant.util import dt as dt_util

    # The Android emulator reaches the host loopback through 10.0.2.2.
    # YAML starts a temporary trial that can revert to all network interfaces.
    storage = config_dir / ".storage"
    storage.mkdir(exist_ok=True)
    stable = http.HTTP_STORAGE_SCHEMA({"server_host": [LOOPBACK], "server_port": port})
    stable.update(
        created_at=dt_util.utcnow().isoformat(), error=None, error_message=None
    )
    with (storage / http.STORAGE_KEY).open("x", encoding="utf-8") as file:
        json.dump(
            {
                "version": http.STORAGE_VERSION,
                "minor_version": http.STORAGE_MINOR_VERSION,
                "key": http.STORAGE_KEY,
                "data": {
                    http.KEY_STABLE: stable,
                    http.KEY_PENDING: None,
                    http.KEY_YAML_MIGRATION_DONE: True,
                },
            },
            file,
        )


async def require_local_listener(hass, port: int) -> None:
    """Do not create or reuse test credentials on an unexpected listener."""
    error = "Browser acceptance requires a confirmed local HTTP listener"
    if hass.http.server_host != [LOOPBACK] or hass.http.server_port != port:
        raise RuntimeError(error)
    if uses_legacy_http_yaml():
        return

    from homeassistant.components.http.config import async_get_and_load_store

    store = await async_get_and_load_store(hass)
    if (
        store.stable.get("server_host") != [LOOPBACK]
        or store.stable.get("server_port") != port
        or store.pending is not None
        or store.revert_deadline is not None
    ):
        raise RuntimeError(error)
