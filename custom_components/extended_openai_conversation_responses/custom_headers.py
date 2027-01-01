"""Destination-bound provider headers. No header values in errors or SDK defaults."""

from __future__ import annotations

from collections.abc import Mapping
from http.cookiejar import DefaultCookiePolicy
import os
import re
from typing import Any, cast

import httpx

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.httpx_client import create_async_httpx_client

from .connection_review import _origin
from .const import CONF_CUSTOM_HTTP_HEADERS as FIELD, DEFAULT_CONF_BASE_URL, DOMAIN

AUTH = frozenset(
    {"authorization", "api-key", "cookie", "openai-organization", "openai-project"}
)
RESERVED = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "proxy-connection",
        "proxy-authorization",
        "proxy-authenticate",
        "keep-alive",
        "te",
        "trailer",
        "upgrade",
        "expect",
        "content-encoding",
        "content-type",
        "accept-encoding",
    }
)
_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,128}")
_VALUE = re.compile(r"[ -~]{1,8192}")


def destination(data: Mapping[str, Any]) -> str:
    """Resolve environment defaults before asking for approval."""
    url = data.get("base_url") or os.environ.get(
        "OPENAI_BASE_URL", DEFAULT_CONF_BASE_URL
    )
    if not isinstance(url, str):
        raise HomeAssistantError("Check the provider address.")
    return _origin(url)


def validate(headers: Mapping[str, str], approved: bool) -> None:
    """Validate drafts and persisted records with the same case-insensitive rules."""
    seen: set[str] = set()
    size = 0
    for name, value in headers.items():
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError("header_name")
        key = name.lower()
        if key in RESERVED:
            raise ValueError("header_reserved")
        if key in seen:
            raise ValueError("header_duplicate")
        if (
            not isinstance(value, str)
            or not _VALUE.fullmatch(value)
            or value.strip() != value
        ):
            raise ValueError("header_value")
        if key in AUTH and not approved:
            raise ValueError("header_override")
        size += len(name) + len(value) + 4
        seen.add(key)
    if len(seen) > 32 or size > 16384:
        raise ValueError("header_limit")


def bound_to_destination(data: Mapping[str, Any]) -> bool:
    """Compare with the approved origin, even after an environment change."""
    record = data.get(FIELD)
    try:
        return isinstance(record, Mapping) and record.get("origin") == destination(data)
    except HomeAssistantError:
        return False


def checked(data: Mapping[str, Any]) -> dict[str, str]:
    """Fail closed on corrupt settings or a changed effective endpoint."""
    record = data[FIELD]
    if not bound_to_destination(data):
        raise ValueError("header_destination")
    headers = record.get("headers")
    if not isinstance(headers, Mapping) or not headers:
        raise ValueError("header_value")
    validate(headers, record.get("override") is True)
    return dict(headers)


def masks_api_key(data: Mapping[str, Any]) -> bool:
    """Check only the field that carries this SDK client's key."""
    from .helpers import _is_azure_v1_endpoint, api_provider_from_data

    record = data.get(FIELD)
    headers = record.get("headers") if isinstance(record, Mapping) else None
    if not isinstance(headers, Mapping):
        return False
    legacy = api_provider_from_data(data) == "azure" and not _is_azure_v1_endpoint(
        data.get("base_url")
    )
    field = "api-key" if legacy else "authorization"
    return any(isinstance(name, str) and name.lower() == field for name in headers)


def require_visible_key(data: Mapping[str, Any]) -> None:
    if masks_api_key(data):
        raise HomeAssistantError(
            "A custom header replaces the provider API key. Open Configure → Custom HTTP headers "
            "to update that header or remove it before replacing the key."
        )


def _pool(hass: HomeAssistant) -> httpx.AsyncClient:
    """Share HA-managed sockets, never a gateway's cookies, between connections."""
    key = f"{DOMAIN}.custom_header_pool"
    client: Any = hass.data.get(key)
    if client is None:
        client = create_async_httpx_client(hass)
        # HTTPX extracts cookies even for send(..., follow_redirects=False).
        # Only the outer, connection-local client should retain a session.
        client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=()))
        hass.data[key] = client
    return cast(httpx.AsyncClient, client)


class _BoundTransport(httpx.AsyncBaseTransport):
    """Use HA's pool without editing its shared headers, hooks or redirect policy."""

    def __init__(
        self,
        shared: httpx.AsyncClient,
        origin: str,
        headers: dict[str, str],
        conversation_header: str | None = None,
    ) -> None:
        self._shared = shared
        self._origin = origin
        self._headers = headers
        self._conversation_header = conversation_header

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.userinfo or _origin(str(url)) != self._origin:
            raise httpx.RequestError("Unexpected provider destination", request=request)
        # Apply last, including SDK copies and Azure's per-request authentication.
        # Keep the SDK's own request and exception objects free of these values.
        wire = httpx.Request(
            request.method,
            url,
            headers=request.headers,
            stream=request.stream,
            extensions=dict(request.extensions),
        )
        headers = self._headers
        tag = None
        if (
            self._conversation_header is not None
            and request.method == "POST"
            and url.path.rstrip("/").endswith(("/responses", "/chat/completions"))
        ):
            from .debug import active_conversation_tag

            if tag := active_conversation_tag():
                headers = {**headers, self._conversation_header: tag}
        wire.headers.update(headers)
        try:
            response = await self._shared.send(
                wire, stream=True, auth=None, follow_redirects=False
            )
        finally:
            for name in headers:
                wire.headers.pop(name, None)
        if response.has_redirect_location:
            await response.aclose()
            raise httpx.RequestError("Use the final provider address", request=request)
        # The outer SDK client persists response cookies across all conversations
        # on this connection. Drop reflected IDs before its cookie jar sees them.
        if tag and "set-cookie" in response.headers:
            marker = tag.encode("ascii")
            response.headers = httpx.Headers(
                [
                    (key, value)
                    for key, value in response.headers.raw
                    if key.lower() != b"set-cookie" or marker not in value
                ]
            )
        return response


def scoped_client(
    hass: HomeAssistant,
    record: Mapping[str, Any] | None,
    base_url: str | None,
    conversation_header: str | None = None,
) -> httpx.AsyncClient:
    """Check the binding before allocating a pool and again on every send."""
    data = {FIELD: record, "base_url": base_url}
    headers = checked(data) if record is not None else {}
    if conversation_header is not None:
        from .conversation_header import validate_name

        validate_name(conversation_header, headers)
    shared = _pool(hass)
    return httpx.AsyncClient(
        transport=_BoundTransport(
            shared, destination(data), headers, conversation_header
        ),
        follow_redirects=False,
        trust_env=False,
        timeout=shared.timeout,
    )
