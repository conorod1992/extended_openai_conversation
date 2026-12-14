"""Exercise HTTP failures and decoding through HA's real REST implementation."""

import asyncio
from compression import zstd
import gzip
import zlib
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web as http_web
import brotli
import pytest

from custom_components.extended_openai_conversation_responses.functions import web
from custom_components.extended_openai_conversation_responses.functions.composite import (
    CompositeFunction,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.template import Template
from tests.test_remote_response_bounds import _FakeResponse, _FakeSession, _rest_config


@pytest.mark.parametrize("function", ["rest", "scrape"])
@pytest.mark.parametrize("status", [302, 307, 308])
async def test_redirects_are_scoped_to_the_configured_origin(
    hass, socket_enabled, aiohttp_server, monkeypatch, function, status,
):
    requested = []
    crossed = []

    async def other_origin(request):
        crossed.append(request.method)
        return http_web.Response()

    async def finish(request):
        requested.append((request.method, request.headers["X-Private-Key"], await request.text()))
        return http_web.Response(text="<p>finished</p>", content_type="text/html")

    other = http_web.Application()
    other.router.add_route("*", "/finish", other_origin)
    target = await aiohttp_server(other)

    async def redirect(request):
        location = str(target.make_url("/finish")) if request.path == "/cross" else "/finish"
        return http_web.Response(status=status, headers={"Location": location})

    app = http_web.Application()
    app.router.add_post("/cross", redirect)
    app.router.add_post("/same", redirect)
    app.router.add_route("*", "/finish", finish)
    server = await aiohttp_server(app)
    handler = web.RestFunction() if function == "rest" else web.ScrapeFunction()
    config = {**_rest_config(), "method": "POST", "headers": {"X-Private-Key": "canary"},
              "payload": "private body", "sensor": [{"select": "p"}]}

    async with aiohttp.ClientSession() as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        with pytest.raises(HomeAssistantError, match="different origin"):
            await handler.execute(hass, {**config, "resource": str(server.make_url("/cross"))}, {}, None, [])
        result = await handler.execute(hass, {**config, "resource": str(server.make_url("/same"))}, {}, None, [])

    assert crossed == []
    method, body = ("GET", "") if status == 302 else ("POST", "private body")
    assert requested == [(method, "canary", body)]
    assert result == ("<p>finished</p>" if function == "rest" else "finished")


@pytest.fixture
async def rest_server(hass, socket_enabled, aiohttp_server, monkeypatch):
    """Use an actual local HTTP server and the real HA RestData request path."""
    app = http_web.Application()

    async def respond(request):
        status = int(request.match_info["status"])
        kind = request.match_info["kind"]
        body = (
            b'{"answer":42,"private":"secret"}' if kind == "json" else b"<p>secret</p>"
        )
        return http_web.Response(
            status=status,
            body=b"" if status == 204 else body,
            content_type="application/json" if kind == "json" else "text/html",
        )

    app.router.add_get("/{status}/{kind}", respond)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        yield lambda status, kind: {
            **_rest_config(),
            "type": "rest",
            "resource": str(server.make_url(f"/{status}/{kind}")),
        }


@pytest.mark.parametrize("function", ["rest", "scrape"])
@pytest.mark.parametrize("advertisement", ["implicit", "request", "session", "disabled"])
async def test_unbounded_brotli_is_removed_only_from_automatic_advertising(
    hass, socket_enabled, aiohttp_server, monkeypatch, function, advertisement,
):
    encoding = aiohttp.hdrs.ACCEPT_ENCODING
    monkeypatch.setitem(aiohttp.ClientRequest.DEFAULT_HEADERS, encoding, "gzip, deflate, br")
    compression = aiohttp.compression_utils
    monkeypatch.setattr(compression, "HAS_BROTLI", True)
    monkeypatch.setattr(compression.brotli, "Decompressor", object)
    received = []

    async def respond(request):
        received.append(request.headers.get(encoding))
        return http_web.Response(
            body=gzip.compress(b"<p>bounded</p>"),
            headers={"Content-Encoding": "gzip"}, content_type="text/html",
        )

    app = http_web.Application()
    app.router.add_get("/", respond)
    server = await aiohttp_server(app)
    config = {**_rest_config(), "resource": str(server.make_url("/")), "sensor": [{"select": "p"}]}
    session_options = {}
    if advertisement == "request":
        config["headers"] = {"aCcEpT-eNcOdInG": "gzip, br"}
    elif advertisement == "session":
        session_options["headers"] = {"accept-encoding": "deflate, br"}
    elif advertisement == "disabled":
        session_options["skip_auto_headers"] = {"accept-encoding"}
    async with aiohttp.ClientSession(**session_options) as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        handler = web.RestFunction() if function == "rest" else web.ScrapeFunction()
        result = await handler.execute(hass, config, {}, None, [])
    assert result == ("<p>bounded</p>" if function == "rest" else "bounded")
    assert received == [{
        "implicit": "gzip, deflate",
        "request": "gzip, br",
        "session": "deflate, br",
        "disabled": None,
    }[advertisement]]


@pytest.mark.parametrize("status", [400, 401, 404, 500, 304])
@pytest.mark.parametrize("kind", ["json", "html"])
async def test_http_failure_stops_composite(hass, rest_server, status, kind):
    # A template after the REST step raises if it is reached, proving the
    # composite stops for the status failure rather than interpreting the body.
    follow = "{{ missing.child }}"
    config = {
        "type": "composite",
        "sequence": [
            rest_server(status, kind),
            {"type": "template", "value_template": follow},
        ],
    }
    with pytest.raises(HomeAssistantError, match=f"HTTP {status}") as caught:
        await CompositeFunction().execute(hass, config, {}, None, [])
    assert "secret" not in str(caught.value)
    assert "http://" not in str(caught.value)


@pytest.mark.parametrize("status", [200, 204])
async def test_http_success_controls(hass, rest_server, status):
    result = await web.RestFunction().execute(
        hass, rest_server(status, "json"), {}, None, []
    )
    assert result == ('{"answer":42,"private":"secret"}' if status == 200 else "")


async def test_status_failure_closes_request_without_reading_body():
    response = _FakeResponse(b"secret")
    response.status = 500
    exits = []

    class TrackingContext:
        async def __aenter__(self):
            return response

        async def __aexit__(self, *args):
            exits.append(args)

    with pytest.raises(HomeAssistantError, match="HTTP 500"):
        async with web._BoundedRequestContext(TrackingContext(), 10) as bounded:
            await bounded.text()
    assert len(exits) == 1
    assert issubclass(exits[0][0], HomeAssistantError)
    assert response.content.requested == []


async def test_rest_template_failure_stops_composite(hass, rest_server):
    config = {
        "type": "composite",
        "sequence": [
            {
                **rest_server(200, "json"),
                "value_template": "{{ value_json.missing.child }}",
            },
            {"type": "template", "value_template": "{{ later.child }}"},
        ],
    }
    with pytest.raises(HomeAssistantError, match="Template rendering failed"):
        await CompositeFunction().execute(hass, config, {}, None, [])


@pytest.mark.parametrize(
    "kind,template,expected",
    [
        ("json", "{{ value_json.answer + increment }}", "43"),
        ("html", "{{ value }}", "<p>secret</p>"),
    ],
)
async def test_rest_value_variables(hass, rest_server, kind, template, expected):
    result = await web.RestFunction().execute(
        hass,
        {**rest_server(200, kind), "value_template": Template(template, hass)},
        {"increment": 1},
        None,
        [],
    )
    assert result == expected


@pytest.mark.parametrize("scrape", [False, True])
@pytest.mark.parametrize("advertised_charset", ["utf-8", "utf-8mb4"])
async def test_charset_fallback_reuses_bounded_body(
    hass, monkeypatch, scrape, advertised_charset
):
    hass.loop = asyncio.get_running_loop()
    hass.is_stopping = False
    response = _FakeResponse(b"<p>caf\xe9</p>" if scrape else b"caf\xe9")
    response.charset = advertised_charset
    response.headers = {"Content-Type": f"text/html; charset={advertised_charset}"}
    session = _FakeSession(response)
    monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
    config = {**_rest_config(), "encoding": "windows-1252"}
    function = web.RestFunction()
    if scrape:
        function = web.ScrapeFunction()
        config["sensor"] = [{"select": "p"}]
    assert await function.execute(hass, config, {}, None, []) == "café"
    assert len(session.calls) == 1
    assert response.content.requested == [web.MAX_REMOTE_RESPONSE_BYTES + 1]


@pytest.mark.parametrize("media_type", ["application/json", "application/problem+json"])
@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
async def test_rest_json_uses_utf8_despite_wrong_charset(
    hass, monkeypatch, media_type, bom
):
    response = _FakeResponse(bom + '{"label":"Café"}'.encode())
    response.charset = "iso-8859-1"
    response.headers = {"Content-Type": f"{media_type}; charset=iso-8859-1"}
    monkeypatch.setattr(
        web, "async_get_clientsession", lambda *_a, **_kw: _FakeSession(response)
    )
    config = {
        **_rest_config(),
        "value_template": Template("{{ value_json.label }}", hass),
    }
    assert await web.RestFunction().execute(hass, config, {}, None, []) == "Café"
    assert len(response.content.requested) == 1


async def test_unrecoverable_encoding_is_explicit_failure(hass, monkeypatch):
    response = _FakeResponse(b"\xff")
    session = _FakeSession(response)
    monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
    with pytest.raises(HomeAssistantError, match="cannot be decoded"):
        await web.RestFunction().execute(hass, _rest_config(), {}, None, [])
    assert len(response.content.requested) == 1


@pytest.mark.parametrize(
    "encoding,compress",
    [
        ("br", brotli.compress),
        ("zstd", zstd.compress),
        ("gzip", gzip.compress),
        ("deflate", zlib.compress),
    ],
)
def test_compressed_bounds_and_integrity(encoding, compress):
    for size in (0, 63, 64):
        assert (
            web._decode_compressed_body(compress(b"x" * size), encoding, 64)
            == b"x" * size
        )
    with pytest.raises(HomeAssistantError, match="safety limit"):
        web._decode_compressed_body(compress(b"x" * 1_000_000), encoding, 64)
    with pytest.raises(aiohttp.ClientPayloadError, match="compressed response"):
        web._decode_compressed_body(compress(b"near-limit text")[:-1], encoding, 64)


def test_brotli_output_allocations_are_bounded(monkeypatch):
    original = brotli.Decompressor
    outputs = []
    budgets = []

    class TrackingDecoder:
        def __init__(self):
            self.decoder = original()

        def process(self, data, budget):
            budgets.append(budget)
            part = self.decoder.process(data, budget)
            outputs.append(len(part))
            return part

        def is_finished(self):
            return self.decoder.is_finished()

        def can_accept_more_data(self):
            return self.decoder.can_accept_more_data()

    monkeypatch.setattr(brotli, "Decompressor", TrackingDecoder)
    with pytest.raises(HomeAssistantError, match="safety limit"):
        web._decode_compressed_body(brotli.compress(b"x" * 1_000_000), "br", 64)
    assert budgets == [65]
    assert sum(outputs) <= 32 * 1024
    # Valid output spans several bounded drain calls.
    outputs.clear()
    budgets.clear()
    assert (
        web._decode_compressed_body(brotli.compress(b"x" * 100_000), "br", 100_000)
        == b"x" * 100_000
    )
    assert len(outputs) > 1
    assert max(budgets) <= web._DECODE_CHUNK_BYTES


def test_zstd_output_allocations_and_multiple_frames(monkeypatch):
    original = web._StdlibZstdDecompressor
    outputs = []

    class TrackingDecoder:
        def __init__(self):
            self.decoder = original()

        def decompress(self, data, budget):
            part = self.decoder.decompress(data, budget)
            outputs.append(len(part))
            return part

        def __getattr__(self, name):
            return getattr(self.decoder, name)

    monkeypatch.setattr(web, "_StdlibZstdDecompressor", TrackingDecoder)
    with pytest.raises(HomeAssistantError, match="safety limit"):
        web._decode_compressed_body(zstd.compress(b"x" * 1_000_000), "zstd", 64)
    assert outputs == [65]
    body = zstd.compress(b"first") + zstd.compress(b"second")
    assert web._decode_compressed_body(body, "zstd", 11) == b"firstsecond"
    with pytest.raises(aiohttp.ClientPayloadError, match="Incomplete"):
        web._decode_compressed_body(body[:-1], "zstd", 11)


def test_brotli_fails_closed_when_support_or_bounded_codec_is_missing(monkeypatch):
    compression = web.aiohttp.compression_utils
    body = brotli.compress(b"safe")

    monkeypatch.setattr(compression, "HAS_BROTLI", False)
    with pytest.raises(HomeAssistantError, match="decoding is unavailable"):
        web._decode_compressed_body(body, "br", 32)

    monkeypatch.setattr(compression, "HAS_BROTLI", True)
    monkeypatch.setattr(compression.brotli, "Decompressor", object)
    with pytest.raises(HomeAssistantError, match="bounded codec"):
        web._decode_compressed_body(body, "br", 32)


def test_brotli_and_zstd_report_malformed_frames_as_payload_errors():
    with pytest.raises(aiohttp.ClientPayloadError, match="Malformed compressed"):
        web._decode_compressed_body(b"not a brotli frame", "br", 128)
    with pytest.raises(aiohttp.ClientPayloadError, match="Malformed compressed"):
        web._decode_compressed_body(b"not a zstd frame", "zstd", 128)


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "zstd"])
def test_compressed_decoders_reject_empty_and_malformed_streams(encoding):
    with pytest.raises(aiohttp.ClientPayloadError, match="Empty compressed response"):
        web._decode_compressed_body(b"", encoding, 128)

    if encoding in {"gzip", "deflate"}:
        with pytest.raises(aiohttp.ClientPayloadError, match="Malformed compressed"):
            web._decode_compressed_body(b"not a compressed stream", encoding, 128)


async def test_bounded_response_sanitizes_unknown_http_status_and_text_encoding():
    response = _FakeResponse(b"secret")
    response.status = 599
    with pytest.raises(HomeAssistantError, match="HTTP 599 Unsuccessful response"):
        await web._BoundedResponse(response, 32).read()
    assert response.content.requested == []

    response.status = 200
    response.content.body = b"\xff"
    with pytest.raises(HomeAssistantError, match="cannot be decoded"):
        await web._BoundedResponse(response, 32).text(encoding="ascii")


@pytest.mark.parametrize(
    "body,expected",
    [
        ("<root><broken></root>", None),
        ("<root><required>42</required></root>", '{"root":{"required":"42"}}'),
        ('{"required":42}', '{"required":42}'),
    ],
)
async def test_rest_response_xml_parse_boundary(hass, monkeypatch, body, expected):
    from types import SimpleNamespace
    from xml.parsers.expat import ExpatError
    from homeassistant.components.rest.data import RestData

    import threading

    main_thread = threading.get_ident()
    conversion_threads = []
    monkeypatch.setattr(
        hass, "async_add_executor_job", AsyncMock(side_effect=asyncio.to_thread)
    )
    # Execute HA's actual XML decoder, not an injected parsing exception.
    data = SimpleNamespace(
        data=body,
        headers={
            "Content-Type": "application/xml"
            if body.startswith("<")
            else "application/json"
        },
    )

    def decode():
        conversion_threads.append(threading.get_ident())
        return RestData.data_without_xml(data)

    data.data_without_xml = decode
    data.async_update = AsyncMock()
    data.last_exception = None
    monkeypatch.setattr(web, "get_rest_data", lambda *_args: data)
    if expected is None:
        with pytest.raises(
            HomeAssistantError, match="REST response parsing failed: ExpatError"
        ) as caught:
            await web.RestFunction().execute(hass, {}, {}, None, [])
        assert isinstance(caught.value.__cause__, ExpatError)
        assert body not in str(caught.value)
    else:
        import json

        assert json.loads(
            await web.RestFunction().execute(hass, {}, {}, None, [])
        ) == json.loads(expected)
    assert conversion_threads and all(
        thread != main_thread for thread in conversion_threads
    )


@pytest.mark.parametrize(
    "error", [RuntimeError("unexpected"), asyncio.CancelledError()]
)
async def test_rest_parse_boundary_preserves_unexpected_errors(
    hass, monkeypatch, error
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    data = SimpleNamespace(
        async_update=AsyncMock(),
        last_exception=None,
        data_without_xml=Mock(side_effect=error),
    )
    monkeypatch.setattr(web, "get_rest_data", lambda *_args: data)
    with pytest.raises(type(error)):
        await web.RestFunction().execute(hass, {}, {}, None, [])


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Encoding": "gzip"},
        {"Content-Type": "application/xml"},
        {"Content-Encoding": "gzip", "Content-Type": "application/xml"},
    ],
)
@pytest.mark.parametrize("status", [200, 204])
async def test_bodyless_action_headers_preserve_completion_and_composite(
    hass, aiohttp_server, socket_enabled, monkeypatch, headers, status
):
    effects = []

    async def action(request):
        effects.append("remote action")
        return http_web.Response(status=status, body=b"", headers=headers)

    app = http_web.Application()
    app.router.add_post("/action", action)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        function = web.RestFunction()
        config = function.validate_schema(
            {
                "type": "rest",
                "resource": str(server.make_url("/action")),
                "method": "POST",
                "value_template": "{{ 'empty accepted' if value == '' else 'unexpected' }}",
            }
        )
        composite = {
            "type": "composite",
            "sequence": [
                config,
                {"type": "template", "value_template": "{{ 'following step ran' }}"},
            ],
        }
        if status == 204:
            assert (
                await CompositeFunction().execute(hass, composite, {}, None, [])
                == "following step ran"
            )
            assert (
                await function.execute(hass, config, {}, None, []) == "empty accepted"
            )
            assert effects == ["remote action", "remote action"]
        else:
            with pytest.raises(HomeAssistantError):
                await CompositeFunction().execute(hass, composite, {}, None, [])
            assert effects == ["remote action"]


async def test_reused_rest_data_retires_no_content_state_before_xml(
    hass, aiohttp_server, socket_enabled, monkeypatch
):
    effects = []

    async def action(request):
        effects.append("applied")
        if len(effects) == 1:
            return http_web.Response(
                status=204,
                headers={"Content-Encoding": "gzip", "Content-Type": "application/xml"},
            )
        return http_web.Response(
            status=200, body=b"<root>ready</root>", content_type="application/xml"
        )

    app = http_web.Application()
    app.router.add_post("/action", action)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        data = web.get_rest_data(
            hass,
            {
                **_rest_config(),
                "method": "POST",
                "resource": str(server.make_url("/action")),
            },
            {},
        )
        await data.async_update()
        assert data.data_without_xml() == ""
        await data.async_update()
        import json

        assert json.loads(data.data_without_xml()) == {"root": "ready"}
        assert effects == ["applied", "applied"]


@pytest.mark.parametrize("status", [404, 429, 500])
async def test_scrape_preserves_sanitized_http_status(hass, rest_server, status):
    config = {
        **rest_server(status, "html"),
        "type": "scrape",
        "sensor": [{"select": "p"}],
    }
    with pytest.raises(HomeAssistantError, match=f"HTTP {status}") as caught:
        await web.ScrapeFunction().execute(hass, config, {}, None, [])
    assert "secret" not in str(caught.value)
    assert "http://" not in str(caught.value)


async def test_scrape_transport_failure_retains_generic_public_error(hass, monkeypatch):
    from types import SimpleNamespace

    data = SimpleNamespace(
        data=None, headers=None, async_update=AsyncMock(side_effect=TimeoutError())
    )
    monkeypatch.setattr(web, "get_rest_data", lambda *_: data)
    with pytest.raises(HomeAssistantError, match="Remote scrape response is unavailable"):
        await web.ScrapeFunction().execute(
            hass, {"sensor": [{"select": "p"}]}, {}, None, []
        )
@pytest.mark.parametrize("failure", ["disconnect", "status", "truncated", "xml"])
async def test_rest_reports_effect_phase_after_remote_mutation(
    hass, aiohttp_server, socket_enabled, monkeypatch, failure
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.execution_outcomes import (
        execution_attempt,
    )
    from homeassistant.helpers import llm

    remote_effects = []

    async def mutate(request):
        remote_effects.append(await request.text())
        if failure == "status":
            return http_web.Response(status=500)
        if failure == "xml":
            return http_web.Response(text="<unclosed>", content_type="application/xml")
        if failure == "truncated":
            response = http_web.StreamResponse(headers={"Content-Length": "50"})
            await response.prepare(request)
            await response.write(b"incomplete")
        request.transport.close()
        return http_web.Response()

    app = http_web.Application()
    app.router.add_post("/mutate", mutate)
    server = await aiohttp_server(app)
    config = {
        **_rest_config(),
        "type": "rest",
        "method": "POST",
        "resource": str(server.make_url("/mutate")),
        "payload": "once",
    }
    call = llm.ToolInput(id="rest-effect", tool_name="mutate", tool_args={})
    with execution_attempt(SimpleNamespace(), call, {"function": config}) as attempt:
        async with aiohttp.ClientSession() as session:
            monkeypatch.setattr(
                web, "async_get_clientsession", lambda *_a, **_kw: session
            )
            completed = failure in {"truncated", "xml"}
            with pytest.raises(
                HomeAssistantError,
                match="acknowledged the request"
                if completed
                else "may have taken effect",
            ):
                await web.RestFunction().execute(hass, config, {}, None, [])
    assert remote_effects == ["once"]
    assert [receipt.outcome for receipt in attempt.receipts] == [
        "completed" if completed else "uncertain"
    ]


@pytest.mark.parametrize(
    ("stage", "receipt_outcome"),
    [
        ("pre_dispatch", None),
        ("disconnect", "uncertain"),
        ("status", "uncertain"),
        ("truncated", "completed"),
        ("extraction", "completed"),
        ("cancel", "uncertain"),
    ],
)
async def test_scrape_post_owns_one_http_effect_and_blocks_cross_tool_replay(
    hass, aiohttp_server, socket_enabled, monkeypatch, stage, receipt_outcome
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.exceptions import (
        EffectOutcomeUnknown,
        EffectReplayBlocked,
        EffectResultUnavailable,
    )
    from custom_components.extended_openai_conversation_responses.execution_outcomes import (
        execute_backend,
        execution_attempt,
    )
    from custom_components.extended_openai_conversation_responses.tool_replay_guard import (
        bind_effect_replay_scope,
        replay_safety,
    )
    from homeassistant.helpers import llm

    posted = []
    received, release = asyncio.Event(), asyncio.Event()

    async def mutate(request):
        posted.append(await request.text())
        received.set()
        if stage == "cancel":
            await release.wait()
        if stage == "status":
            return http_web.Response(status=500, text="private response")
        if stage == "truncated":
            response = http_web.StreamResponse(headers={"Content-Length": "50"})
            await response.prepare(request)
            await response.write(b"incomplete")
        if stage in {"disconnect", "truncated"}:
            request.transport.close()
        return http_web.Response(text="<p>applied</p>", content_type="text/html")

    app = http_web.Application()
    app.router.add_post("/mutate", mutate)
    server = await aiohttp_server(app)
    url = str(server.make_url("/mutate"))
    function = web.ScrapeFunction()
    config = function.validate_schema(
        {
            "type": "scrape",
            "method": "POST",
            "resource_template": "{{ url }}",
            "payload": "once",
            "sensor": [{"select": "[" if stage == "extraction" else "p"}],
        }
    )
    arguments = {
        "url": url.replace("http://", "ftp://") if stage == "pre_dispatch" else url
    }
    tool = {"function": config}
    entity = SimpleNamespace()
    call = llm.ToolInput(id="first", tool_name="scrape_one", tool_args=arguments)

    async with aiohttp.ClientSession() as session:
        monkeypatch.setattr(web, "async_get_clientsession", lambda *_a, **_kw: session)
        with execution_attempt(entity, call, tool) as attempt:
            if stage == "cancel":
                task = asyncio.create_task(
                    execute_backend(function, hass, config, arguments, None, [])
                )
                try:
                    async with asyncio.timeout(5):
                        await received.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    release.set()
            else:
                expected = {
                    "pre_dispatch": HomeAssistantError,
                    "disconnect": EffectOutcomeUnknown,
                    "status": EffectOutcomeUnknown,
                    "truncated": EffectResultUnavailable,
                    "extraction": EffectResultUnavailable,
                }[stage]
                with pytest.raises(expected) as raised:
                    await execute_backend(function, hass, config, arguments, None, [])
                assert "ftp://" not in str(raised.value)
                if stage == "status":
                    assert "HTTP 500" in str(raised.value)
                    assert "private response" not in str(raised.value)
                if stage == "pre_dispatch":
                    assert not isinstance(
                        raised.value, (EffectOutcomeUnknown, EffectResultUnavailable)
                    )

        dispatched = [receipt for receipt in attempt.receipts if receipt.signature]
        if stage == "pre_dispatch":
            assert not dispatched and not posted
            assert attempt.outcome == "rejected"
            return
        assert [(receipt.kind, receipt.outcome) for receipt in dispatched] == [
            ("rest", receipt_outcome)
        ]
        if stage in {"disconnect", "extraction"}:
            replay_safety(entity).effects["continued"] = {dispatched[0].signature}
            retry = llm.ToolInput(id="retry", tool_name="scrape_two", tool_args=arguments)
            with (
                bind_effect_replay_scope(entity, "continued"),
                execution_attempt(entity, retry, tool) as blocked,
                pytest.raises(EffectReplayBlocked),
            ):
                await execute_backend(function, hass, config, arguments, None, [])
            assert all(not receipt.signature for receipt in blocked.receipts)
        assert posted == ["once"]


def test_zstd_successfully_drains_multiple_output_chunks_at_exact_limit():
    body = b"x" * (3 * web._DECODE_CHUNK_BYTES + 1)
    compressed = zstd.compress(body)
    assert web._decode_compressed_body(compressed, "zstd", len(body)) == body
    with pytest.raises(HomeAssistantError, match="safety limit"):
        web._decode_compressed_body(compressed, "zstd", len(body) - 1)
