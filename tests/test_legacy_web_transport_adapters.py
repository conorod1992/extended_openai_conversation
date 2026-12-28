"""Exercise the REST adapter with both generations of Home Assistant credentials."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from custom_components.extended_openai_conversation_responses.functions import web
from homeassistant.exceptions import HomeAssistantError


def _rest_data(session, *, auth=None):
    return SimpleNamespace(
        _headers={},
        _params={},
        _timeout=10,
        _auth=auth,
        _request_data=None,
        _session=session,
        _resource="https://example.test/reading",
        _method="GET",
    )


@pytest.fixture
def reply_session():
    """Keep the original request options and never open a network connection."""

    @asynccontextmanager
    async def request(*_args, **_kwargs):
        yield SimpleNamespace(
            status=200,
            headers={"Content-Type": "application/json"},
            text=AsyncMock(return_value='{"value":6}'),
        )

    return SimpleNamespace(request=Mock(side_effect=request))


@pytest.mark.parametrize("auth", ["basic", "digest"])
async def test_legacy_rest_auth_preserves_ha_transport_contract(
    auth, reply_session, monkeypatch
):
    class EarlierBasicAuth:
        def encode(self):
            return "Basic Zml4dHVyZTp0b2tlbg=="

    monkeypatch.setattr(
        web,
        "aiohttp",
        SimpleNamespace(
            BasicAuth=EarlierBasicAuth,
            DigestAuthMiddleware=aiohttp.DigestAuthMiddleware,
            ClientError=aiohttp.ClientError,
        ),
    )
    credential = (
        EarlierBasicAuth()
        if auth == "basic"
        else aiohttp.DigestAuthMiddleware("fixture", "token")
    )
    data = _rest_data(reply_session, auth=credential)
    await web._private_rest_update(data)

    positional, options = reply_session.request.call_args
    assert positional == ("GET", "https://example.test/reading")
    assert data.data == '{"value":6}' and data.last_exception is None
    if auth == "basic":
        assert options["auth"] is credential
        assert "middlewares" not in options
    else:
        assert options["middlewares"] == (credential,)
        assert "auth" not in options


@pytest.mark.parametrize("auth", ["none", "basic", "digest"])
async def test_installed_rest_credentials_match_the_core_request(
    hass, auth, reply_session, monkeypatch
):
    """Exercise the installed Core's own RestData constructor on every supported version."""
    monkeypatch.setattr(web, "_install_bounded_session", lambda *_: None)
    config = {"resource": "https://example.invalid/fixture"}
    if auth != "none":
        config.update(authentication=auth, username="fixture", password="token")
    data = web.get_rest_data(hass, config, {})
    data._session = reply_session
    await data.async_update()
    reply_session.request.assert_called_once()
    options = reply_session.request.call_args.kwargs
    authorization = (options["headers"] or {}).get("Authorization")
    if auth == "digest":
        (handler,) = options["middlewares"]
        assert isinstance(handler, aiohttp.DigestAuthMiddleware)
        assert "auth" not in options and authorization is None
    elif auth == "basic":
        if hasattr(data, "_auth"):
            assert options["auth"] is data._auth and authorization is None
            authorization = options["auth"].encode()
        else:
            assert "auth" not in options
        assert authorization == "Basic Zml4dHVyZTp0b2tlbg=="
        assert "middlewares" not in options
    else:
        assert "middlewares" not in options
        assert "auth" not in options and authorization is None


@pytest.mark.parametrize(
    "mode", ["none", "basic", "explicit", "digest", "legacy_digest"]
)
async def test_rest_request_does_not_depend_on_deprecated_basic_auth(
    mode, reply_session, monkeypatch
):
    """Removing the old class must leave unrelated credentials and receipts intact."""
    client = SimpleNamespace(
        ClientError=aiohttp.ClientError,
        DigestAuthMiddleware=aiohttp.DigestAuthMiddleware,
    )
    monkeypatch.setattr(web, "aiohttp", client)
    started = Mock(wraps=web.execution_started)
    monkeypatch.setattr(web, "execution_started", started)
    digest = client.DigestAuthMiddleware("fixture", "token")
    data = _rest_data(reply_session)
    if mode == "legacy_digest":
        data._auth = digest
    else:
        del data._auth
        data._basic_auth = "Basic fixture" if mode in ("basic", "explicit") else None
        data._digest_auth = digest if mode == "digest" else None
    if mode == "explicit":
        data._headers["aUtHoRiZaTiOn"] = "Bearer explicit"
    await web._private_rest_update(data)
    reply_session.request.assert_called_once()
    assert data.data == '{"value":6}'
    options = reply_session.request.call_args.kwargs
    assert "auth" not in options
    prepared = started.call_args.kwargs["prepared"]
    if mode in ("basic", "explicit"):
        expected = "Bearer explicit" if mode == "explicit" else "Basic fixture"
        assert options["headers"].getall("Authorization") == [expected]
        assert prepared["headers"] == [("authorization", [expected])]
    else:
        assert not options["headers"] and not prepared["headers"]
    expected_handler = (digest,) if mode.endswith("digest") else None
    assert options.get("middlewares") == prepared["authentication"] == expected_handler


@pytest.mark.parametrize("missing", [False, True])
async def test_unsupported_legacy_credentials_stop_before_a_request(
    missing, reply_session, monkeypatch
):
    """An unfamiliar credential must never be treated as a request middleware."""
    data = _rest_data(reply_session, auth="private-placeholder")
    if missing:
        del data._auth
    started = Mock()
    monkeypatch.setattr(web, "execution_started", started)
    with pytest.raises(HomeAssistantError, match="REST authentication") as error:
        await web._private_rest_update(data)
    assert "private-placeholder" not in str(error.value)
    assert data._eoai_request_phase == "pre_dispatch"
    started.assert_not_called()
    reply_session.request.assert_not_called()


async def test_rest_adapter_refuses_requests_before_ha_publishes_session():
    with pytest.raises(HomeAssistantError, match="REST session is unavailable"):
        await web._private_rest_update(_rest_data(None))
