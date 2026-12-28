"""EOAI stream cancellation and pool ownership over actual loopback sockets."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import ipaddress
import json
from pathlib import Path
import socket
import ssl
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientSession, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import httpx
import pytest
from pytest_homeassistant_custom_component.common import MockUser
from pytest_socket import socket_allow_hosts

from custom_components.extended_openai_conversation_responses import helpers
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_FUNCTION_TOOLS,
    DEFAULT_CONF_FUNCTION_TOOLS,
)
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _prepare_service,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
    _speech,
    _tool_result_from_chat_request,
    _tool_result_from_responses_request,
)
from tests_stress.conftest import record
from tests_stress.test_active_provider_stream_cancellation import _partial_text


async def _say(
    hass: HomeAssistant, entry_id: str, marker: str
) -> conversation.ConversationResult:
    return await conversation.async_converse(
        hass=hass,
        text=marker,
        conversation_id=None,
        context=Context(user_id="real-pool-owner"),
        language="en",
        agent_id=entry_id,
    )


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_real_pool_wait_and_cancellation_release_sdk_stream(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    socket_enabled: Any,
    stress_trace: list[dict],
    mode: str,
) -> None:
    del socket_enabled
    MockUser(id="real-pool-owner", name="Pool owner", is_owner=True).add_to_hass(hass)
    arrived: list[str] = []
    stream_open = asyncio.Event()
    release_server = asyncio.Event()
    first, rest = _partial_text(mode)

    async def provider(request: web.Request) -> web.StreamResponse:
        assert request.path == (
            "/v1/responses" if mode == API_MODE_RESPONSES else "/v1/chat/completions"
        )
        body = await request.json()
        serialized = json.dumps(body)
        marker = next(
            marker
            for marker in ("Held", "CancelledWaiter", "Queued", "Healthy", "PostReload")
            if marker in serialized
        )
        arrived.append(marker)
        if marker != "Held":
            payload = (
                _responses_sse_text(marker)
                if mode == API_MODE_RESPONSES
                else _chat_sse_text(marker)
            )
            return web.Response(body=payload, content_type="text/event-stream")
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        await response.write(first)
        stream_open.set()
        await release_server.wait()
        with suppress(ConnectionResetError):
            await response.write(rest)
            await response.write_eof()
        return response

    app = web.Application()
    app.router.add_post("/v1/chat/completions", provider)
    app.router.add_post("/v1/responses", provider)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    assert site._server is not None
    url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1"
    attempted = {
        marker: asyncio.Event()
        for marker in ("CancelledWaiter", "Queued", "PostReload")
    }

    async def mark_attempt(request: httpx.Request) -> None:
        body = json.dumps(json.loads(request.content))
        for marker, event in attempted.items():
            if marker in body:
                event.set()

    client = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
        timeout=httpx.Timeout(10.0, pool=10.0),
        trust_env=False,
        event_hooks={"request": [mark_attempt]},
    )
    monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
    entry = _make_entry(
        "Real provider pool",
        include_ai_task=False,
        base_url=url,
        conversation_options={CONF_API_MODE: mode, CONF_CHAT_MODEL: "gpt-5.6"},
    )
    active: asyncio.Task[Any] | None = None
    cancelled_waiter: asyncio.Task[Any] | None = None
    queued: asyncio.Task[Any] | None = None
    try:
        await _setup_entry(hass, entry)
        active = asyncio.create_task(_say(hass, entry.entry_id, "Held"))
        await asyncio.wait_for(stream_open.wait(), 10)
        cancelled_waiter = asyncio.create_task(
            _say(hass, entry.entry_id, "CancelledWaiter")
        )
        await asyncio.wait_for(attempted["CancelledWaiter"].wait(), 10)
        assert arrived == ["Held"]
        cancelled_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled_waiter, 10)
        queued = asyncio.create_task(_say(hass, entry.entry_id, "Queued"))
        await asyncio.wait_for(attempted["Queued"].wait(), 10)
        assert arrived == ["Held"]
        assert not queued.done()
        hass.states.async_set("sensor.real_pool_probe", "responsive")
        assert hass.states.get("sensor.real_pool_probe").state == "responsive"
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(active, 10)
        assert _speech(await asyncio.wait_for(queued, 10)) == "Queued"
        assert (
            _speech(await asyncio.wait_for(_say(hass, entry.entry_id, "Healthy"), 10))
            == "Healthy"
        )
        assert arrived == ["Held", "Queued", "Healthy"]

        # A config-entry reload replaces the agent while the old agent still owns
        # a live stream. Cancelling that stale work frees the shared HTTP pool for
        # the replacement agent without requiring the provider to finish the stream.
        stream_open.clear()
        old_agent = conversation.async_get_agent(hass, entry.entry_id)
        active = asyncio.create_task(_say(hass, entry.entry_id, "Held"))
        await asyncio.wait_for(stream_open.wait(), 10)
        assert await asyncio.wait_for(
            hass.config_entries.async_reload(entry.entry_id), 10
        )
        assert entry.state is ConfigEntryState.LOADED
        assert conversation.async_get_agent(hass, entry.entry_id) is not old_agent
        queued = asyncio.create_task(_say(hass, entry.entry_id, "PostReload"))
        await asyncio.wait_for(attempted["PostReload"].wait(), 10)
        assert arrived == ["Held", "Queued", "Healthy", "Held"]
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(active, 10)
        assert _speech(await asyncio.wait_for(queued, 10)) == "PostReload"
        assert arrived[-1] == "PostReload"
        record(stress_trace, "real_connection_pool", mode=mode, arrivals=arrived)
    finally:
        release_server.set()
        for task in (active, cancelled_waiter, queued):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await client.aclose()
        await runner.cleanup()


@pytest.mark.parametrize("direction", ["ipv4-to-ipv6", "ipv6-to-ipv4"])
async def test_live_provider_client_re_resolves_endpoint_address_family(
    hass, monkeypatch, socket_enabled, stress_trace, direction
):
    """A DNS family change takes effect on the next request in the same HA run."""
    del socket_enabled
    socket_allow_hosts(["127.0.0.1", "::1"], allow_unix_socket=True)
    MockUser(id="real-pool-owner", name="DNS owner", is_owner=True).add_to_hass(hass)
    seen = []

    def handler_for(family, label):
        async def provider(request):
            body = await request.json()
            transport_socket = request.transport.get_extra_info("socket")
            assert transport_socket.family == family
            seen.append((family, label, body))
            response = web.Response(
                body=_chat_sse_text(f"Reached {label} endpoint"),
                content_type="text/event-stream",
                headers={"Connection": "close"},
            )
            return response

        return provider

    ipv4_app = web.Application()
    ipv4_app.router.add_post(
        "/v1/chat/completions", handler_for(socket.AF_INET, "IPv4")
    )
    ipv4_runner = web.AppRunner(ipv4_app)
    await ipv4_runner.setup()
    ipv4_site = web.TCPSite(ipv4_runner, "127.0.0.1", 0)
    await ipv4_site.start()
    port = ipv4_site._server.sockets[0].getsockname()[1]

    ipv6_app = web.Application()
    ipv6_app.router.add_post(
        "/v1/chat/completions", handler_for(socket.AF_INET6, "IPv6")
    )
    ipv6_runner = web.AppRunner(ipv6_app)
    client = None
    try:
        await ipv6_runner.setup()
        ipv6_site = web.TCPSite(ipv6_runner, "::1", port)
        await ipv6_site.start()

        old_family = socket.AF_INET if direction == "ipv4-to-ipv6" else socket.AF_INET6
        new_family = socket.AF_INET6 if direction == "ipv4-to-ipv6" else socket.AF_INET
        active_family = [old_family]
        real_getaddrinfo = socket.getaddrinfo

        def resolve(host, service, family=0, type=0, proto=0, flags=0):
            # AnyIO passes the IDNA-encoded hostname to socket.getaddrinfo.
            if host in ("eoai-dns.test", b"eoai-dns.test"):
                address = "127.0.0.1" if active_family[0] == socket.AF_INET else "::1"
                return real_getaddrinfo(
                    address,
                    service,
                    family=active_family[0],
                    type=type,
                    proto=proto,
                    flags=flags,
                )
            return real_getaddrinfo(host, service, family, type, proto, flags)

        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        client = httpx.AsyncClient(trust_env=False, timeout=10)
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
        entry = _make_entry(
            "Provider DNS family change",
            include_ai_task=False,
            base_url=f"http://eoai-dns.test:{port}/v1",
            conversation_options={
                CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
                CONF_CHAT_MODEL: "gpt-5.6",
            },
        )
        await _setup_entry(hass, entry)

        assert _speech(await _say(hass, entry.entry_id, "First address")) == (
            "Reached IPv4 endpoint"
            if old_family == socket.AF_INET
            else "Reached IPv6 endpoint"
        )
        active_family[0] = new_family
        assert _speech(await _say(hass, entry.entry_id, "After DNS change")) == (
            "Reached IPv4 endpoint"
            if new_family == socket.AF_INET
            else "Reached IPv6 endpoint"
        )
        assert [sample[0] for sample in seen] == [old_family, new_family]
        assert [sample[1] for sample in seen] == [
            "IPv4" if old_family == socket.AF_INET else "IPv6",
            "IPv4" if new_family == socket.AF_INET else "IPv6",
        ]
        record(
            stress_trace,
            "summary",
            journey="live_provider_dns_family_change",
            direction=direction,
            resolved_families=[
                "AF_INET" if old_family == socket.AF_INET else "AF_INET6",
                "AF_INET" if new_family == socket.AF_INET else "AF_INET6",
            ],
            same_provider_client=True,
        )
    finally:
        if client is not None:
            await client.aclose()
        await ipv6_runner.cleanup()
        await ipv4_runner.cleanup()


def _local_tls(tmp_path: Path) -> tuple[ssl.SSLContext, ssl.SSLContext, Path]:
    """Generate a private loopback CA; never disable certificate verification."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EOAI loopback")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "loopback.pem", tmp_path / "loopback.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_path, key_path)
    return server, ssl.create_default_context(), cert_path


def _rotating_tls_material(tmp_path: Path):
    """Create a trusted CA and current, expired, and replacement server leaves."""
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "EOAI test CA")])
    now = datetime.now(UTC)
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=True, crl_sign=True,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])

    def issue(filename, start, end):
        certificate = (
            x509.CertificateBuilder()
            .subject_name(leaf_name)
            .issuer_name(ca_name)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(end)
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None), critical=True
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
            .sign(ca_key, hashes.SHA256())
        )
        path = tmp_path / f"{filename}.pem"
        path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        return path

    current = issue("current", now - timedelta(minutes=1), now + timedelta(days=2))
    expired = issue("expired", now - timedelta(days=3), now - timedelta(days=2))
    replacement = issue(
        "replacement", now - timedelta(minutes=1), now + timedelta(days=3)
    )
    key_path = tmp_path / "rotating.key"
    key_path.write_bytes(
        leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ca_path = tmp_path / "test-ca.pem"
    ca_path.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(current, key_path)
    verifier = ssl.create_default_context(cafile=str(ca_path))
    return server, verifier, key_path, expired, replacement


class _LoopbackEndpoint:
    """Identify a rejected peer by its protocol, even after TLS drops the socket."""

    def __init__(self, runner):
        self.runner = runner
        self.listener: asyncio.Server
        self._expected = None

    def _protocol(self):
        factory = self.runner.server
        assert factory is not None
        protocol = factory()
        if self._expected is not None:
            self._expected.append(protocol)
        return protocol

    async def start(self, tls):
        loop = asyncio.get_running_loop()
        self.listener = await loop.create_server(
            self._protocol, "127.0.0.1", 0, ssl=tls
        )
        return self.listener.sockets[0].getsockname()[1]

    async def cleanup(self):
        self.listener.close()
        try:
            await self.runner.cleanup()
        finally:
            await self.listener.wait_closed()

    @asynccontextmanager
    async def rejected_certificate(self):
        """Account for at most one expected handshake error on this endpoint."""
        loop = asyncio.get_running_loop()
        previous = loop.get_exception_handler()
        observed = asyncio.Event()
        errors = []
        protocols = []

        def account_rejection(active_loop, context):
            if (
                len(protocols) == 1
                and context.get("protocol") is protocols[0]
                and not errors
                and context.get("message")
                == "Error on transport creation for incoming connection"
                and isinstance(
                    context.get("exception"), (ConnectionResetError, ssl.SSLError)
                )
            ):
                errors.append(type(context["exception"]).__name__)
                observed.set()
            elif previous is not None:
                previous(active_loop, context)
            else:
                active_loop.default_exception_handler(context)

        assert self._expected is None
        self._expected = protocols
        loop.set_exception_handler(account_rejection)
        try:
            yield errors
            assert len(protocols) == 1
            # Debug loops can report the peer reset after the client has failed.
            # Some SSL implementations close quietly without a callback.
            if loop.get_debug() and not observed.is_set():
                with suppress(TimeoutError):
                    await asyncio.wait_for(observed.wait(), timeout=1)
        finally:
            self._expected = None
            loop.set_exception_handler(previous)


@pytest.mark.parametrize("use_default", [False, True])
async def test_certificate_rejection_is_limited_to_one_server_protocol(
    monkeypatch, use_default
):
    """Unrelated failures still reach HA, even during a deliberate rejection."""
    loop = asyncio.get_running_loop()
    original = loop.get_exception_handler()
    forwarded = []

    def previous(active_loop, context):
        assert active_loop is loop
        forwarded.append(context)

    endpoint = _LoopbackEndpoint(SimpleNamespace(server=asyncio.Protocol))
    expected_handler = None if use_default else previous
    if use_default:
        monkeypatch.setattr(loop, "default_exception_handler", forwarded.append)
    loop.set_exception_handler(expected_handler)
    try:
        async with endpoint.rejected_certificate() as errors:
            peer = endpoint._protocol()
            rejected = {
                "message": "Error on transport creation for incoming connection",
                "exception": ConnectionResetError(),
                "protocol": peer,
            }
            unrelated = [
                {**rejected, "protocol": asyncio.Protocol()},
                {**rejected, "protocol": None},
                {**rejected, "message": "Unexpected reset"},
                {**rejected, "exception": ValueError()},
            ]
            for context in unrelated:
                loop.call_exception_handler(context)
            assert forwarded == unrelated
            assert not errors
            # A closed transport may already have lost all its socket metadata.
            loop.call_exception_handler(rejected)
            assert errors == ["ConnectionResetError"]
            loop.call_exception_handler(rejected)
            assert forwarded == [*unrelated, rejected]
        assert loop.get_exception_handler() is expected_handler

        with pytest.raises(asyncio.CancelledError):
            async with endpoint.rejected_certificate():
                raise asyncio.CancelledError
        assert loop.get_exception_handler() is expected_handler
    finally:
        loop.set_exception_handler(original)


async def _local_endpoint(handler, *, tls=None, idle_probe=None):
    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    app.router.add_post("/v1/responses", handler)
    if idle_probe is not None:
        app.router.add_get("/v1/models", idle_probe)
    runner = web.AppRunner(app)
    await runner.setup()
    endpoint = _LoopbackEndpoint(runner)
    try:
        port = await endpoint.start(tls)
    except BaseException:
        await runner.cleanup()
        raise
    return endpoint, f"{'https' if tls else 'http'}://127.0.0.1:{port}/v1"


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_verified_https_buffered_sse_and_idle_close_recover(
    hass,
    monkeypatch,
    socket_enabled,
    tmp_path,
    stress_trace,
    mode,
):
    """A real reverse proxy buffers a fragmented upstream and closes idle TLS."""
    del socket_enabled
    MockUser(id="real-pool-owner", name="TLS owner", is_owner=True).add_to_hass(hass)
    server_tls, verifier, cert_path = await hass.async_add_executor_job(
        _local_tls, tmp_path
    )
    upstream_bodies, transports = [], []
    payload = (
        _responses_sse_text("Buffered audio-ready reply")
        if mode == API_MODE_RESPONSES
        else _chat_sse_text("Buffered audio-ready reply")
    )

    async def upstream(request):
        upstream_bodies.append(await request.json())
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        for start in range(0, len(payload), 47):
            await response.write(payload[start : start + 47])
            await asyncio.sleep(0.005)
        await response.write_eof()
        return response

    upstream_runner, upstream_url = await _local_endpoint(upstream)
    proxy_client = ClientSession(trust_env=False)

    async def proxy(request):
        transports.append(request.transport)
        async with proxy_client.post(
            upstream_url + request.path.removeprefix("/v1"), json=await request.json()
        ) as upstream_response:
            buffered = await upstream_response.read()
        assert buffered == payload  # Real buffering, rather than an exception shim.
        response = web.StreamResponse(
            headers={
                "content-type": "text/event-stream",
                "content-length": str(len(buffered)),
            }
        )
        await response.prepare(request)
        for start in range(0, len(buffered), 61):
            await response.write(buffered[start : start + 61])
            await asyncio.sleep(0.005)
        await response.write_eof()
        return response

    idle_transports = []

    async def idle_probe(request):
        idle_transports.append(request.transport)
        return web.json_response({"object": "list", "data": []})

    proxy_runner, proxy_url = await _local_endpoint(
        proxy, tls=server_tls, idle_probe=idle_probe
    )
    client = httpx.AsyncClient(verify=verifier, trust_env=False, timeout=10)
    monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
    entry = _make_entry(
        "TLS proxy",
        include_ai_task=False,
        base_url=proxy_url,
        conversation_options={CONF_API_MODE: mode, CONF_CHAT_MODEL: "gpt-5.6"},
    )
    try:
        await _setup_entry(hass, entry)
        agent = conversation.async_get_agent(hass, entry.entry_id)
        _raw_client(agent).max_retries = 0
        async with proxy_runner.rejected_certificate() as handshake_errors:
            failed = await _say(hass, entry.entry_id, "Untrusted certificate")
            assert failed.response.error_code is not None
            assert upstream_bodies == [] and transports == []
        # Add this CA to the same live client after the failed handshake. A new
        # Assist request must recover through a genuinely verified TLS connection.
        await hass.async_add_executor_job(
            verifier.load_verify_locations, str(cert_path)
        )
        assert (
            _speech(await _say(hass, entry.entry_id, "Trusted proxy"))
            == "Buffered audio-ready reply"
        )
        # Chat SSE may close its connection when the SDK stops at [DONE].
        # A completed native SDK JSON request deterministically leaves an idle
        # verified socket in the SAME client pool for either API mode. Close it
        # at the server, then require the actual Assist path to recover.
        assert (await _raw_client(agent).models.list()).data == []
        assert len(idle_transports) == 1 and not idle_transports[0].is_closing()
        idle_transports[0].close()
        await asyncio.sleep(0.05)
        assert (
            _speech(await _say(hass, entry.entry_id, "After idle close"))
            == "Buffered audio-ready reply"
        )
        assert len(upstream_bodies) == 2 and len(transports) == 2
        assert idle_transports[0] is not transports[1]
        assert "Trusted proxy" in json.dumps(upstream_bodies[0])
        assert "After idle close" in json.dumps(upstream_bodies[1])
        record(
            stress_trace,
            "summary",
            journey="verified_https_proxy",
            mode=mode,
            tls_verified_requests=2,
            provider_requests=2,
            certificate_rejections=1,
            accounted_peer_handshake_errors=len(handshake_errors),
            buffered_sse_responses=2,
            idle_connection_recoveries=1,
        )
    finally:
        await client.aclose()
        await proxy_runner.cleanup()
        await proxy_client.close()
        await upstream_runner.cleanup()


async def test_expired_provider_certificate_rotation_recovers_same_live_client(
    hass, monkeypatch, socket_enabled, tmp_path, stress_trace
):
    """An expired leaf fails closed, then a replacement cert recovers in place."""
    del socket_enabled
    MockUser(id="real-pool-owner", name="Certificate owner", is_owner=True).add_to_hass(
        hass
    )
    (
        server_tls,
        verifier,
        key_path,
        expired_path,
        replacement_path,
    ) = await hass.async_add_executor_job(_rotating_tls_material, tmp_path)
    request_bodies = []

    async def provider(request):
        request_bodies.append(await request.json())
        return web.Response(
            body=_chat_sse_text("Verified replacement certificate recovered."),
            content_type="text/event-stream",
            headers={"Connection": "close"},
        )

    runner, url = await _local_endpoint(provider, tls=server_tls)
    client = httpx.AsyncClient(verify=verifier, trust_env=False, timeout=10)
    monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
    entry = _make_entry(
        "Rotating provider certificate",
        include_ai_task=False,
        base_url=url,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
        },
    )
    try:
        await _setup_entry(hass, entry)
        agent = conversation.async_get_agent(hass, entry.entry_id)
        _raw_client(agent).max_retries = 0
        assert _speech(
            await _say(hass, entry.entry_id, "Before certificate rotation")
        ) == ("Verified replacement certificate recovered.")
        server_tls.load_cert_chain(expired_path, key_path)
        async with runner.rejected_certificate() as expected_expiry_rejections:
            rejected = await _say(hass, entry.entry_id, "Expired provider certificate")
            assert rejected.response.error_code is not None
            assert len(request_bodies) == 1

        server_tls.load_cert_chain(replacement_path, key_path)
        assert _speech(
            await _say(hass, entry.entry_id, "After certificate replacement")
        ) == ("Verified replacement certificate recovered.")
        assert len(request_bodies) == 2
        assert "Before certificate rotation" in json.dumps(request_bodies[0])
        assert "After certificate replacement" in json.dumps(request_bodies[1])
        record(
            stress_trace,
            "summary",
            journey="provider_certificate_rotation",
            trusted_initial_certificate=True,
            expired_certificate_rejected=True,
            certificate_replaced=True,
            next_request_recovered=True,
            expected_server_handshake_errors=len(expected_expiry_rejections),
        )
    finally:
        await client.aclose()
        await runner.cleanup()


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_https_socket_break_after_tool_preserves_once_only_actions(
    hass,
    monkeypatch,
    socket_enabled,
    tmp_path,
    stress_trace,
    mode,
):
    """A severed continuation cannot replay a committed real HA service action."""
    del socket_enabled
    MockUser(id="real-pool-owner", name="Socket owner", is_owner=True).add_to_hass(hass)
    server_tls, verifier, cert_path = await hass.async_add_executor_job(
        _local_tls, tmp_path
    )
    await hass.async_add_executor_job(verifier.load_verify_locations, str(cert_path))
    calls = await _prepare_service(hass)
    bodies = []
    reply = _responses_sse_text if mode == API_MODE_RESPONSES else _chat_sse_text
    tool = (
        _responses_sse_tool_call if mode == API_MODE_RESPONSES else _chat_sse_tool_call
    )
    replies = [
        tool(),
        None,
        tool(),
        reply("Recovered after rejected replay."),
        tool(call_id="call-socket-new-request"),
        reply("Completed a new request."),
    ]

    async def provider(request):
        bodies.append(await request.json())
        index = len(bodies) - 1
        assert index < len(replies)
        if index != 1:
            return web.Response(body=replies[index], content_type="text/event-stream")
        tool_result = (
            _tool_result_from_responses_request
            if mode == API_MODE_RESPONSES
            else _tool_result_from_chat_request
        )(bodies[index])
        assert tool_result["result"][0]["success"] is True
        assert len(calls) == 1
        first, _ = _partial_text(mode)
        response = web.StreamResponse(
            headers={
                "content-type": "text/event-stream",
                "content-length": str(len(first) + 1000),
            }
        )
        await response.prepare(request)
        await response.write(first)
        await asyncio.sleep(0.01)
        assert request.transport is not None
        request.transport.abort()  # Actual TLS/TCP break with an incomplete body.
        return response

    runner, url = await _local_endpoint(provider, tls=server_tls)
    client = httpx.AsyncClient(verify=verifier, trust_env=False, timeout=10)
    monkeypatch.setattr(helpers, "get_async_client", lambda _hass: client)
    entry = _make_entry(
        "TLS tool recovery",
        include_ai_task=False,
        base_url=url,
        conversation_options={
            CONF_API_MODE: mode,
            CONF_CHAT_MODEL: "gpt-5.6",
            CONF_FUNCTION_TOOLS: [deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])],
        },
    )
    try:
        await _setup_entry(hass, entry)
        agent = conversation.async_get_agent(hass, entry.entry_id)
        _raw_client(agent).max_retries = 0

        async def turn(text):
            return await conversation.async_converse(
                hass=hass,
                text=text,
                conversation_id=f"real-socket-{mode}",
                context=Context(user_id="real-pool-owner"),
                language="en",
                agent_id=entry.entry_id,
            )

        failed = await turn("Turn off the test light")
        assert failed.response.error_code is not None and len(calls) == 1
        replay = await turn("Retry the interrupted request")
        assert replay.response.error_code is not None and len(calls) == 1
        assert (
            _speech(await turn("Report status")) == "Recovered after rejected replay."
        )
        assert len(calls) == 1
        assert (
            _speech(await turn("Turn off the test light again"))
            == "Completed a new request."
        )
        assert len(calls) == 2 and len(bodies) == 6
        record(
            stress_trace,
            "summary",
            journey="https_tool_socket_recovery",
            mode=mode,
            ha_service_calls=2,
            provider_requests=len(bodies),
            transport_tool_recovery_cases=1,
            duplicate_side_effects=0,
            public_turns=4,
        )
    finally:
        await client.aclose()
        await runner.cleanup()


@pytest.mark.parametrize(
    "caller_options",
    [None, {"mode": "caller", "ttl": "10m"}],
    ids=["default", "caller"],
)
async def test_explicit_prompt_cache_crosses_supported_sdk_wire(caller_options) -> None:
    """The SDK floor must send explicit caching, preserving caller body fields."""
    from custom_components.extended_openai_conversation_responses.prompt_cache import (
        _PROMPT_CACHE_CONTEXT,
        PerformanceOpenAIClientProxy,
        PromptCacheContext,
    )
    from tests.test_openai_sdk_wire import (
        _client,
        _close_client,
        _responses_text_stream,
        _stream_response,
        _Wire,
    )

    wire = _Wire([_stream_response(_responses_text_stream("Cache accepted."))])
    client = _client(wire)
    proxy = PerformanceOpenAIClientProxy(client, direct_openai=True)
    token = _PROMPT_CACHE_CONTEXT.set(
        PromptCacheContext(prefix="Stable\n", key="eoc-test")
    )
    body = {"metadata": {"purpose": "sdk-cache-contract"}}
    if caller_options is not None:
        body["prompt_cache_options"] = caller_options
    try:
        stream = await proxy.responses.create(
            model="gpt-5.6",
            input=[
                {"type": "message", "role": "system", "content": "Stable\nVolatile"}
            ],
            stream=True,
            extra_body=body,
        )
        events = [event async for event in stream]
        assert any(event.type == "response.completed" for event in events)
    finally:
        _PROMPT_CACHE_CONTEXT.reset(token)
        await _close_client(client)
    assert len(wire.requests) == 1
    payload = json.loads(wire.requests[0].content)
    assert payload["prompt_cache_key"] == "eoc-test"
    assert payload["prompt_cache_options"] == (
        caller_options or {"mode": "explicit", "ttl": "30m"}
    )
    assert payload["metadata"] == {"purpose": "sdk-cache-contract"}
    assert payload["input"][0]["role"] == "developer"
    assert payload["input"][0]["content"] == [
        {
            "type": "input_text",
            "text": "Stable\n",
            "prompt_cache_breakpoint": {"mode": "explicit"},
        },
        {"type": "input_text", "text": "Volatile"},
    ]
