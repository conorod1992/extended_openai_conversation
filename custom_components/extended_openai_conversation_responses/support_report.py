"""An administrator's opt-in support preview for one saved Conversation assistant."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
import re
from typing import Any

from openai import __version__ as SDK_VERSION

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .agent_config import parse_configured_function_tools
from .const import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    DEFAULT_API_MODE,
    DEFAULT_CHAT_MODEL,
)
from .debug import latest_capture_status
from .diagnostics import diagnostic_provider_category, diagnostic_request_snapshot
from .model_catalog import BUNDLED_CATALOG, EOAI_VERSION
from .read_only import read_only_enabled

_RELEASE = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}(?:(?:a|b|rc|\.dev)[0-9]{1,5})?")
_ROUTES = (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS)


def _version(value: str) -> str | None:
    """Omit local builds with arbitrary site or branch identifiers."""
    return value if _RELEASE.fullmatch(value) else None


def _definition_count(data: Mapping[str, Any]) -> int | None:
    """Count saved definitions, including disabled ones, without executing tools."""
    try:
        definitions = parse_configured_function_tools(data)
    except Exception:
        # Damaged YAML can contain private text. Never include a parser error.
        return None
    return len(definitions) if isinstance(definitions, list) else None


async def async_support_preview(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, settings: object
) -> dict[str, Any]:
    """Build only allowed categories. Never fetch the full diagnostic export."""
    if (
        not isinstance(settings, dict)
        or settings.keys() - {"include_debug"}
        or not isinstance(settings.get("include_debug", False), bool)
    ):
        raise HomeAssistantError("Choose whether to include a request summary.")
    data = subentry.data
    parent = entry.data
    count = await hass.async_add_executor_job(_definition_count, data)
    if (
        hass.config_entries.async_get_entry(entry.entry_id) is not entry
        or entry.subentries.get(subentry.subentry_id) is not subentry
        or entry.data is not parent
        or subentry.data is not data
    ):
        raise HomeAssistantError(
            "Assistant settings changed. Preview the report again."
        )

    provider = diagnostic_provider_category(entry)
    model = data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
    configured = data.get(CONF_API_MODE, DEFAULT_API_MODE)
    effective = None
    # Keep the rest of the preview useful when the settings themselves are broken.
    with suppress(Exception):
        effective = diagnostic_request_snapshot(entry, subentry).api_mode
    result: dict[str, Any] = {
        "schema": 1,
        "assistant": "conversation",
        "integration": _version(str(EOAI_VERSION)),
        "core": _version(HA_VERSION),
        "sdk": _version(SDK_VERSION),
        "provider": provider,
        "catalogue_model": provider == "openai"
        and isinstance(model, str)
        and model in BUNDLED_CATALOG.resolved,
        "configured_api": configured
        if configured in (*_ROUTES, API_MODE_AUTO)
        else None,
        "effective_api": effective if effective in _ROUTES else None,
        "read_only": read_only_enabled(data),
        "definitions": count,
    }
    if settings.get("include_debug") is True:
        result["capture"] = latest_capture_status(
            hass, entry.entry_id, subentry.subentry_id
        )
    return result
