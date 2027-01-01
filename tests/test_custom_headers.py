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
        decode_document({**encoded, "provider_connection": encode_field([])})
    recovered = decode_document({**encoded, "provider_connection": encode_field(data)})
    assert "provider_connection" not in recovered
    assert recovered.excluded_header_connection
    assert SECRET not in json.dumps(recovered)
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


def test_custom_header_debug_variants():
    token = 'session/"quoted"+value'
    cookies = "; ".join(
        [f"k{i}=sample{i}" for i in range(32)] + ["last=late-cookie-secret"]
    )
    secrets = _header_secrets({ch.FIELD: record(Cookie=cookies, Team=token)})
    assert secrets
    for value in (
        "late-cookie-secret",
        quote(token, safe="").lower(),
        json.dumps(token)[1:-1],
    ):
        assert value not in redact_debug_text("echo " + value, secrets)


def test_custom_header_many_cookies_omit_trace_instead_of_partial_redaction():
    from custom_components.extended_openai_conversation_responses.debug import (
        DebugManager,
    )

    manager = DebugManager()
    cookies = "; ".join(f"k{i}=token{i}" for i in range(300))
    data = {ch.FIELD: record(Cookie=cookies)}
    ch.checked({**data, "base_url": ORIGIN})
    assert (
        manager.begin(
            entry_id="test",
            subentry_id="test",
            user_input="private",
            incoming_conversation_id=None,
            header_secrets=_header_secrets(data),
        )
        is None
    )
    assert manager._omissions == {"header_redaction_limit": 1}
    assert not manager._active


def test_custom_header_cookie_in_split_response():
    from custom_components.extended_openai_conversation_responses.debug_stream_redaction import (
        StreamCredentialRedactor,
    )

    cookies = "; ".join([f"k{i}=sample{i}" for i in range(32)] + ["last=My/Token"])
    secrets = _header_secrets({ch.FIELD: record(Cookie=cookies)})
    assert secrets
    redactor = StreamCredentialRedactor(secrets)
    first = {"type": None, "delta": "My%2", "output_index": 0}
    last = {"type": None, "delta": "fToken", "output_index": 0}
    assert not redactor.redact(first)[0]
    assert redactor.redact(last)[0]
    assert "My%2" not in first["delta"]
    assert "fToken" not in last["delta"]


@pytest.mark.parametrize(("name", "token", "text"), [
    ("X-Title", "Home Assistant", "You are Home Assistant today"),
    ("X-Count", "1", "There is 1 light"),
])
def test_debug_masks_metadata_without_losing_prose(name, token, text):
    secrets = _header_secrets({ch.FIELD: record(**{name: token})})
    from custom_components.extended_openai_conversation_responses.debug import DebugManager

    manager = DebugManager()
    trace = manager.begin(
        entry_id="test", subentry_id="test", user_input=text,
        incoming_conversation_id=None, header_secrets=secrets,
    )
    assert trace.user_input == text.replace(token, "•" * len(token))
    manager.finish(trace, successful=True)
    for sensitive in ("Bearer " + token, "echo " + SECRET + token, "https://x/" + token):
        assert redact_debug_text(sensitive, secrets) == "<redacted credential>"


@pytest.mark.parametrize(("name", "value", "prompt"), [
    ("X-Title", "Home-Assistant", "Ask Home-Assistant now"),
    ("X-Region", "en", "Turn on the kitchen lights"),
])
def test_debug_masks_only_unambiguous_metadata(name, value, prompt):
    def secrets(**extra):
        return _header_secrets({ch.FIELD: {"headers": {name: value, **extra}}})

    assert redact_debug_text(prompt, secrets()) == prompt.replace(value, "•" * len(value))
    for other in (
        {"X-Key": value},
        {"Authorization": "Bearer " + value},
        {"Cookie": "session=" + value},
        {"X-Private": "longer-" + value},
    ):
        assert redact_debug_text(prompt, secrets(**other)) == "<redacted credential>"
    for prefix in ("https://example.test/ ", "basic ", "Bearer "):
        assert redact_debug_text(prefix + prompt, secrets()) == "<redacted credential>"
    assert redact_debug_text(prompt, secrets(), partial=True) == "<redacted credential>"


def test_conversation_policy_and_private_backup(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        conversation_header as policy,
    )

    name = policy.DEFAULT_NAME
    key = policy.CONF_CONVERSATION_HEADER
    monkeypatch.setenv("OPENAI_BASE_URL", ORIGIN + "/v1")
    data = {
        "api_key": "test-key",
        key: {"name": name, "endpoint": policy.endpoint_id({})},
    }
    assert helpers.connection_options(data)["conversation_header"] == name
    assert policy.configured_name({key: {"endpoint": policy.endpoint_id({})}}) is None
    monkeypatch.setenv("OPENAI_BASE_URL", ORIGIN + "/other")
    assert "conversation_header" not in helpers.connection_options(data)
    for invalid in (
        "X-Api-Key",
        "X-Forwarded-For",
        "X-Stainless-OS",
        "Authorization",
        "X-a\r\nb",
        "X-ä",
        "X-" + "a" * 127,
    ):
        with pytest.raises(ValueError):
            policy.validate_name(invalid, {})
    with pytest.raises(ValueError, match="header_limit"):
        policy.validate_name(name, {f"X-{i}": "x" for i in range(32)})
    with pytest.raises(ValueError, match="conversation_header_duplicate"):
        policy.validate_name(name, {"x_conversation_id": "x"})
    snapshot = {
        "format": "extended_openai_conversation_backup",
        "sections": {"configuration": {}},
        "agent": {"config": {}},
        "request_rules": {},
        "provider_connection": data,
    }
    encoded = encode_document(snapshot)
    for source in (encoded, {**encoded, "provider_connection": encode_field(data)}):
        assert decode_document(source)["provider_connection"] == {"api_key": "test-key"}
    with pytest.raises(ValueError, match="Invalid private provider"):
        decode_document(encode_document({**snapshot, "provider_connection": []}))


def test_conversation_isolation():
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.conversation_header import (
        conversation_tag,
    )

    runtime = SimpleNamespace(data={})
    args = ["entry", "gateway", "assistant", "owner", False, "guest-küche"]
    tag = conversation_tag(runtime, *args)
    assert tag == conversation_tag(runtime, *args)
    assert tag != conversation_tag(SimpleNamespace(data={}), *args)
    for i, value in enumerate(
        ["other", "other_address", "second", "user", True, "new"]
    ):
        changed = args.copy()
        changed[i] = value
        assert tag != conversation_tag(runtime, *changed)


@pytest.mark.asyncio
async def test_tag_only_live_attempt_and_generation_routes(hass, monkeypatch):
    import asyncio

    from custom_components.extended_openai_conversation_responses.debug import (
        DebugProviderAttempt,
    )

    sent = []
    name = "X-Conversation-Id"
    tag = "eoai-" + "a" * 32

    def respond(request):
        sent.append(request.headers.get(name))
        if len(sent) == 1:
            return httpx.Response(
                200,
                headers=[
                    ("Set-Cookie", f"correlation={tag}; Path=/"),
                    ("Set-Cookie", "route=sticky; Path=/"),
                ],
            )
        # A gateway can echo the conversation identifier back as a cookie.
        assert request.headers.get("cookie") == "route=sticky"
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
        async with ch.scoped_client(hass, None, ORIGIN, name) as client:
            url = ORIGIN + "/v1/responses"

            class Endpoint:
                async def create(self):
                    await client.post(url)
                    await asyncio.create_task(client.post(url))
                    await client.get(url)
                    for path in ("models", "embeddings", "images/generations"):
                        await client.post(ORIGIN + "/v1/" + path)
                    raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                await DebugProviderAttempt(conversation_tag=tag).create(Endpoint())
            await client.post(url)
            with pytest.raises(asyncio.CancelledError):
                await DebugProviderAttempt(purpose="ai_task").create(Endpoint())
            assert sent == [tag] + [None] * 12


@pytest.mark.asyncio
async def test_chat_tool_reflection_is_rejected_after_fragment_assembly(hass):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
    )
    from custom_components.extended_openai_conversation_responses.request_context import (
        _ACTIVE_TURN,
        ConversationTurnContext,
    )
    from tests.test_provider_tool_protocol import (
        _chat_chunk,
        _chat_log,
        _entity,
        _FakeStream,
    )

    tag = "eoai-" + "c" * 32
    stream = _FakeStream(
        [
            _chat_chunk(
                tool_calls=[
                    SimpleNamespace(
                        index=0,
                        id=call_id,
                        function=SimpleNamespace(name=name, arguments=arguments),
                    )
                ]
            )
            for call_id, name, arguments in [
                ("call_1", "test", '{"value":"' + tag[:16]),
                (None, None, tag[16:] + '"}'),
            ]
        ]
        + [_chat_chunk(finish_reason="tool_calls")]
    )
    with _ACTIVE_TURN.set(ConversationTurnContext(conversation_tag=tag)):
        with pytest.raises(
            ProviderStreamError, match="unexpected conversation header"
        ) as rejected:
            async for delta in _entity(hass, [])._transform_chat_stream(
                _chat_log(hass), stream
            ):
                assert "tool_calls" not in delta
        assert tag not in str(rejected.value)
