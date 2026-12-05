"""Check older Home Assistant REST authentication and uninitialized sessions."""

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


@pytest.mark.parametrize("auth", ["basic", "digest"])
async def test_legacy_rest_auth_preserves_ha_transport_contract(auth):
    @asynccontextmanager
    async def request(*_args, **_kwargs):
        yield SimpleNamespace(
            status=200,
            headers={"Content-Type": "application/json"},
            text=AsyncMock(return_value='{"value":6}'),
        )

    credential = (
        aiohttp.BasicAuth("fixture-user", "fixture-password")
        if auth == "basic"
        else Mock()
    )
    session = SimpleNamespace(request=Mock(side_effect=request))
    data = _rest_data(session, auth=credential)
    await web._private_rest_update(data)

    positional, options = session.request.call_args
    assert positional == ("GET", "https://example.test/reading")
    assert data.data == '{"value":6}' and data.last_exception is None
    if auth == "basic":
        assert options["auth"] is credential
        assert "middlewares" not in options
    else:
        assert options["middlewares"] == (credential,)
        assert "auth" not in options


async def test_rest_adapter_refuses_requests_before_ha_publishes_session():
    with pytest.raises(HomeAssistantError, match="REST session is unavailable"):
        await web._private_rest_update(_rest_data(None))
