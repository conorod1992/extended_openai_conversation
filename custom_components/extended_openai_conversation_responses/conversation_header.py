"""Opt-in correlation for a single provider connection and HA lifetime."""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
import hmac
import json
import os
import re
import secrets
from typing import Any

from homeassistant.core import HomeAssistant

from .const import CONF_CONVERSATION_HEADER, DEFAULT_CONF_BASE_URL, DOMAIN

DEFAULT_NAME = "X-Conversation-Id"
_KEY = f"{DOMAIN}.conversation_header_key"


def validate_name(name: str, headers: Mapping[str, str]) -> None:
    """Reserve an extension header and account for its maximum wire size."""
    from .custom_headers import validate

    if not isinstance(name, str) or not re.fullmatch(
        r"[Xx]-[a-zA-Z0-9][a-zA-Z0-9_-]{0,125}", name
    ):
        raise ValueError("conversation_header_name")
    key = name.lower().replace("_", "-")
    if key.startswith(
        ("x-stainless-", "x-forwarded-", "x-openai-", "x-auth-", "x-proxy-")
    ) or key in {
        "x-api-key",
        "x-auth-token",
        "x-real-ip",
        "x-http-method-override",
        "x-request-id",
    }:
        raise ValueError("header_reserved")
    if any(field.lower().replace("_", "-") == key for field in headers):
        raise ValueError("conversation_header_duplicate")
    validate({**headers, name: "eoai-" + "0" * 32}, True)


def endpoint_id(data: Mapping[str, Any]) -> str:
    """Pin approval to the complete effective URL, including gateway path."""
    url = data.get("base_url") or os.environ.get(
        "OPENAI_BASE_URL", DEFAULT_CONF_BASE_URL
    )
    return sha256(str(url).encode()).hexdigest()


def configured_name(data: Mapping[str, Any]) -> str | None:
    record = data.get(CONF_CONVERSATION_HEADER)
    if isinstance(record, Mapping) and record.get("endpoint") == endpoint_id(data):
        name = record.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def conversation_tag(
    hass: HomeAssistant,
    entry_id: str,
    endpoint: str,
    assistant_id: str,
    scope_id: str,
    guest: bool,
    conversation_id: str,
) -> str:
    """Pseudonymize only the admitted conversation, never the incoming hint."""
    key = hass.data.get(_KEY)
    if key is None:
        key = hass.data[_KEY] = secrets.token_bytes(32)
    identity = json.dumps(
        [entry_id, endpoint, assistant_id, scope_id, guest, conversation_id]
    ).encode()
    return "eoai-" + hmac.digest(key, identity, "sha256").hex()[:32]
