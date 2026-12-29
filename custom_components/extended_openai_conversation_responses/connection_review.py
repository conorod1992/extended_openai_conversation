"""Review effective service destinations before client creation or credential use."""

import os
import re
from typing import Any
from urllib.parse import urlsplit

from homeassistant.exceptions import HomeAssistantError

from .const import CONF_CONNECTION_HEADERS_ONLY, DEFAULT_CONF_BASE_URL


def _origin(url: str) -> str:
    try:
        parts = urlsplit(url)
        if (
            parts.scheme in {"http", "https"}
            and parts.hostname
            and re.fullmatch(r"[a-zA-Z0-9._:\[\]-]+", parts.netloc)
            and not parts.fragment
            and not any(ord(c) < 33 for c in url)
        ):
            port = parts.port
            host = parts.hostname
            host = f"[{host}]" if ":" in host else host
            suffix = (
                ""
                if port is None or port == (443 if parts.scheme == "https" else 80)
                else f":{port}"
            )
            return f"{parts.scheme}://{host}{suffix}"
    except ValueError:
        pass
    raise HomeAssistantError(
        "Check the provider address. Use an explicit HTTP or HTTPS address without credentials or a fragment."
    )


def new_destination(original: Any, url: str) -> bool:
    """Compare effective origins, allowing repair of an invalid old address."""
    default = os.environ.get("OPENAI_BASE_URL", DEFAULT_CONF_BASE_URL)
    try:
        return _origin(original.get("base_url") or default) != _origin(url)
    except HomeAssistantError:
        return True


def review_change(
    original: dict[str, Any],
    candidate: dict[str, Any],
    approved: str | None,
    *,
    organization_supplied: bool = False,
) -> None:
    """Bind consent to one effective destination. Never store the approval."""
    if original.get("base_url") == candidate.get("base_url") and approved is None:
        return
    default = os.environ.get("OPENAI_BASE_URL", DEFAULT_CONF_BASE_URL)
    url = candidate.get("base_url") or default
    destination = _origin(url)
    if approved and approved != destination:
        raise HomeAssistantError(
            f"Check reuse_saved_key_for. The destination is {destination}. Only approve a trusted address."
        )
    if not new_destination(original, url):
        return
    if original.get("api_key") == candidate.get("api_key") and not approved:
        raise HomeAssistantError(
            f"Destination changed to {destination}. No request sent. Supply a replacement API key or set reuse_saved_key_for to {destination} after checking the address."
        )
    candidate["base_url"] = url
    candidate[CONF_CONNECTION_HEADERS_ONLY] = True
    if not organization_supplied:
        candidate.pop("organization", None)
