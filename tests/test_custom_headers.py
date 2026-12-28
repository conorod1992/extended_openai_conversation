"""Exercise scoped provider HTTP clients with the real SDK, no network."""

import json
import logging
from urllib.parse import quote

import httpx
from openai import APIConnectionError
import pytest

from custom_components.extended_openai_conversation_responses import (
    custom_headers as ch,
    helpers,
)
from custom_components.extended_openai_conversation_responses.debug import (
    _header_secrets,
)
from custom_components.extended_openai_conversation_responses.private_backup import (
    decode_document,
    encode_document,
    encode_field,
)
from custom_components.extended_openai_conversation_responses.secret_redaction import (
    redact_debug_text,
)

SECRET = "unique-test-header/secret+contents"
ORIGIN = "https://gateway.example:8443"


def record(**values):
    return {
        "origin": ORIGIN,
        "override": True,
        "headers": {"X-Private": SECRET, **values},
    }


@pytest.mark.parametrize(
    "headers, reason",
    [
        ({"Bad Name": "x"}, "header_name"),
        ({"Bad\n": "x"}, "header_name"),
        ({"X": "a\rb"}, "header_value"),
        ({"X": "a\nb"}, "header_value"),
        ({"X": "   "}, "header_value"),
        ({"X": "a\0"}, "header_value"),
        ({"X": "é"}, "header_value"),
        ({"X": "a" * 8193}, "header_value"),
        ({"X": "a", "x": "b"}, "header_duplicate"),
        ({"HosT": "x"}, "header_reserved"),
        ({"Content-Length": "1"}, "header_reserved"),
        ({"Transfer-Encoding": "x"}, "header_reserved"),
        ({"Proxy-Authorization": "x"}, "header_reserved"),
        ({"AUTHORIZATION": "x"}, "header_override"),
        ({"api-KEY": "x"}, "header_override"),
        ({"OpenAI-Project": "x"}, "header_override"),
        ({f"x-{i}": "a" for i in range(33)}, "header_limit"),
        ({"x": "x" * 8192, "y": "y" * 8192}, "header_limit"),
    ],
)
def test_custom_header_validation(headers, reason):
    with pytest.raises(ValueError, match=reason):
        ch.validate(headers, False)


@pytest.mark.parametrize("format", ["extended_openai_conversation_backup", "custom"])
def test_custom_header_exports_and_debug(format):
    data = {ch.FIELD: record(Authorization=f"Bearer {SECRET}"), "api_key": "backup-key"}
    snapshot = {
        "format": format,
        "sections": {"configuration": {}},
        "agent": {"config": {}},
        "request_rules": {},
        "provider_connection": data,
    }
    encoded = encode_document(snapshot)
    assert SECRET not in json.dumps(encoded) and "provider_connection" not in encoded
    assert "provider_connection" not in decode_document(encoded)
    with pytest.raises(ValueError, match="Invalid private provider"):
        decode_document({**encoded, "provider_connection": encode_field(data)})
    cookies = _header_secrets(
        {ch.FIELD: record(Cookie='id=first-token; session="next/secret"')}
    )
    for token in ("first-token", "next/secret", "next%2Fsecret"):
        assert token not in redact_debug_text("echo " + token, cookies)
    secrets = _header_secrets(data)
    for value in (SECRET, quote(SECRET, safe="")):
        assert value not in redact_debug_text("echo " + value, secrets)


@pytest.mark.asyncio
async def test_custom_header_destination_and_redirect(hass, monkeypatch):
    visits = []

    def respond(request):
        visits.append(str(request.url))
        return httpx.Response(
            307, headers={"Location": "https://other.invalid/private"}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as shared:
        monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
        for url in (
            "http://gateway.example:8443",
            "https://gateway.example",
            "https://other.invalid",
        ):
            with pytest.raises(helpers.ProviderEndpointError):
                await helpers.get_authenticated_client(
                    hass,
                    "key",
                    url,
                    None,
                    None,
                    "openai",
                    True,
                    custom_headers=record(),
                )
        client = ch.scoped_client(hass, record(), ORIGIN)
        with pytest.raises(httpx.RequestError):
            await client.get("https://other.invalid")
        assert not visits
        with pytest.raises(APIConnectionError):
            await helpers.get_authenticated_client(
                hass,
                "key",
                ORIGIN + "/v1",
                None,
                None,
                "openai",
                custom_headers=record(),
            )
        assert visits == [ORIGIN + "/v1/models"]
        assert "x-private" not in shared.headers
        await client.aclose()
        assert not shared.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("azure", [True, False])
async def test_custom_header_sdk_routes_and_isolation(hass, monkeypatch, caplog, azure):
    sent = []

    def respond(request):
        sent.append((request.url.path, dict(request.headers)))
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [{"index": 0, "object": "embedding", "embedding": [0.5]}]
                if request.url.path.endswith("/embeddings")
                else [],
                "choices": [],
                "id": "x",
                "output": [],
            },
        )

    caplog.set_level(logging.DEBUG)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
        name = "api-key" if azure else "Authorization"
        client = await helpers.get_authenticated_client(
            hass,
            "sdk-key",
            ORIGIN + ("/" if azure else "/v1"),
            "2024-10-21" if azure else None,
            None,
            "azure" if azure else "openai",
            custom_headers=record(**{name: "explicit"}),
        )
        await client.chat.completions.create(model="sample", messages=[])
        await client.embeddings.create(input="sample", model="sample")
        await client.images.generate(prompt="sample", model="sample")
        if not azure:
            await client.with_options(max_retries=0).responses.create(
                input="sample", model="sample"
            )
        assert len(sent) == (4 if azure else 5)
        for _, headers in sent:
            assert headers[name.lower()] == "explicit"
            assert headers["x-private"] == SECRET
        assert SECRET not in caplog.text
        await shared.get(ORIGIN)
        assert "x-private" not in sent[-1][1]


def test_custom_header_binding_and_non_overriding_authentication():
    for url in (12, "https://invalid host", "https://other.invalid"):
        assert not ch.bound_to_destination({ch.FIELD: record(), "base_url": url})
    for provider, url, name in (
        ("azure", ORIGIN + "/openai", "Authorization"),
        ("openai", ORIGIN + "/v1", "api-key"),
        ("azure", ORIGIN + "/openai/v1", "api-key"),
    ):
        data = {
            "base_url": url,
            "api_provider": provider,
            ch.FIELD: record(**{name: "other"}),
        }
        assert ch.bound_to_destination(data)
        ch.require_visible_key(data)
    for invalid in (None, {}, {"headers": {}}, {"origin": ORIGIN, "headers": []}):
        with pytest.raises(ValueError):
            ch.checked({ch.FIELD: invalid, "base_url": ORIGIN})


@pytest.mark.asyncio
async def test_custom_header_cookie_isolation(hass, monkeypatch):
    """A gateway session belongs only to the scoped client."""
    seen = []

    def reply(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(
            200,
            json={"object": "list", "data": []},
            headers={"Set-Cookie": "session=sample; Path=/; Secure"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as global_pool:
        monkeypatch.setattr(helpers, "get_async_client", lambda hass: global_pool)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(reply)
        ) as local_pool:
            monkeypatch.setattr(
                ch, "create_async_httpx_client", lambda hass: local_pool
            )
            for _ in range(2):
                await helpers.get_authenticated_client(
                    hass,
                    "key",
                    ORIGIN + "/v1",
                    None,
                    None,
                    "openai",
                    custom_headers=record(),
                )
            assert seen == [None, None]
            assert not global_pool.cookies
            assert not local_pool.cookies


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,url,name",
    [
        ("openai", ORIGIN + "/v1", "aUthorization"),
        ("azure", ORIGIN + "/openai", "API-KEY"),
        ("azure", ORIGIN + "/openai/v1", "Authorization"),
    ],
)
async def test_custom_header_key_replacement_requires_unmasked_key(
    hass, monkeypatch, provider, url, name
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses import (
        provider_credentials,
    )
    from custom_components.extended_openai_conversation_responses.const import DOMAIN
    from homeassistant.exceptions import HomeAssistantError

    entry = SimpleNamespace(
        domain=DOMAIN,
        entry_id="test",
        data={
            "base_url": url,
            "api_provider": provider,
            "api_version": "2024-10-21",
            "api_key": "saved",
            ch.FIELD: record(**{name: "override"}),
        },
    )
    hass.config_entries.async_get_entry.return_value = entry
    seen = []

    def reply(request):
        seen.append(request.headers.get(name))
        return httpx.Response(200, json={"object": "list", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda hass: shared)
        monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
        with pytest.raises(HomeAssistantError, match="Custom HTTP headers"):
            await provider_credentials.async_replace_api_key(hass, entry, "replacement")
        assert entry.data["api_key"] == "saved"
        assert not seen
