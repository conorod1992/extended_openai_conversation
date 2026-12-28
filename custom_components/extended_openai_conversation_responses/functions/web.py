"""Web functions for HTTP API calls and HTML scraping."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
from typing import TYPE_CHECKING, Any, cast
from xml.parsers.expat import ExpatError
import zlib

import aiohttp
from bs4 import BeautifulSoup
from multidict import CIMultiDict
from soupsieve import SelectorSyntaxError
import voluptuous as vol
import xmltodict
from yarl import URL

from homeassistant.components import rest, scrape
from homeassistant.const import (
    CONF_ATTRIBUTE,
    CONF_HEADERS,
    CONF_METHOD,
    CONF_NAME,
    CONF_PARAMS,
    CONF_PAYLOAD,
    CONF_RESOURCE,
    CONF_RESOURCE_TEMPLATE,
    CONF_TIMEOUT,
    CONF_VALUE_TEMPLATE,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import json_dumps
from homeassistant.helpers.template import Template, render_complex
from homeassistant.util.json import JSON_DECODE_EXCEPTIONS, json_loads

from ..const import CONF_PAYLOAD_TEMPLATE
from ..delayed_authorization import async_recheck_delayed_origin
from ..exceptions import (
    EffectOutcomeUnknown,
    EffectReplayBlocked,
    EffectResultUnavailable,
    FunctionResponseParseError,
)
from ..execution_outcomes import (
    execution_completed,
    execution_started,
    owns_execution_receipts,
)
from ..public_errors import (
    CrossOriginRedirectBlocked,
    InvalidScrapeSelector,
    SanitizedRequestError,
)
from ..resource_limits import MAX_REMOTE_RESPONSE_BYTES
from ..template_diagnostics import private_template_diagnostics
from .base import Function
from .exact_text import exact_text_template, render_exact_text

if TYPE_CHECKING:
    from ..delayed_tools import FunctionExecutionContext

_ZSTD_COMPAT: Any = None
try:
    from compression.zstd import (
        ZstdDecompressor as _StdlibZstdDecompressor,
        ZstdError as _StdlibZstdError,
    )
except ImportError:  # Python builds can omit the optional stdlib zstd extension.
    import zstandard as _zstandard_backend

    _ZSTD_COMPAT = _zstandard_backend

_LOGGER = logging.getLogger(__name__)
_HA_SCRAPE_COORDINATOR = scrape.coordinator.ScrapeCoordinator

# Brotli rounds its output buffer to allocation blocks. Keeping each request
# below its first 32 KiB block bounds the overflow allocation to one small block.
_DECODE_CHUNK_BYTES = 16 * 1024
_MAX_COMPRESSED_MEMBERS = 1024


def _bounded_brotli_available() -> bool:
    from aiohttp import compression_utils

    return compression_utils.HAS_BROTLI and hasattr(
        compression_utils.brotli.Decompressor, "can_accept_more_data"
    )


def _check_compressed_members(count: int) -> None:
    if count > _MAX_COMPRESSED_MEMBERS:
        raise aiohttp.ClientPayloadError("Too many compressed response members")


class _ResponseBodyError(HomeAssistantError):
    """Fixed diagnostic for bounded response processing."""


def _response_limit_error(max_bytes: int) -> HomeAssistantError:
    return _ResponseBodyError(
        f"Remote response exceeds the configured safety limit of {max_bytes} bytes"
    )


def _decode_brotli(body: bytes, max_bytes: int) -> bytes:
    """Drain bounded output and require a complete Brotli stream."""
    from aiohttp import compression_utils

    if not compression_utils.HAS_BROTLI:
        raise HomeAssistantError("Brotli response decoding is unavailable")
    if not _bounded_brotli_available():
        raise HomeAssistantError("Brotli response decoding requires a bounded codec")
    brotli = compression_utils.brotli
    decoder = brotli.Decompressor()
    decoded = bytearray()
    pending = body
    try:
        while True:
            part = decoder.process(
                pending, min(_DECODE_CHUNK_BYTES, max_bytes + 1 - len(decoded))
            )
            pending = b""
            if len(part) > max_bytes - len(decoded):
                raise _response_limit_error(max_bytes)
            decoded.extend(part)
            if decoder.is_finished():
                return bytes(decoded)
            # Consuming all compressed input does not mean buffered output is
            # exhausted. Drain with empty input until completion or no progress.
            if not part:
                raise aiohttp.ClientPayloadError("Incomplete compressed response")
    except brotli.error as err:
        raise aiohttp.ClientPayloadError("Malformed compressed response") from err


def _decode_zstd(body: bytes, max_bytes: int) -> bytes:
    """Bound each output allocation and validate all concatenated frames."""
    if not body:
        raise aiohttp.ClientPayloadError("Empty compressed response")
    if _ZSTD_COMPAT is not None:
        decoded = bytearray()
        try:
            # The compatibility EOF API cannot cap output. Establish the output
            # bound with its streaming reader before using that API to validate
            # frame completion (the reader alone accepts truncated final frames).
            with _ZSTD_COMPAT.ZstdDecompressor().stream_reader(
                body, read_size=_DECODE_CHUNK_BYTES, read_across_frames=True
            ) as reader:
                while chunk := reader.read(
                    min(_DECODE_CHUNK_BYTES, max_bytes + 1 - len(decoded))
                ):
                    if len(chunk) > max_bytes - len(decoded):
                        raise _response_limit_error(max_bytes)
                    decoded.extend(chunk)
            decoder = _ZSTD_COMPAT.ZstdDecompressor().decompressobj()
            members = 1
            for offset in range(0, len(body), _DECODE_CHUNK_BYTES):
                pending = body[offset : offset + _DECODE_CHUNK_BYTES]
                while pending:
                    if decoder.eof:
                        members += 1
                        _check_compressed_members(members)
                        decoder = _ZSTD_COMPAT.ZstdDecompressor().decompressobj()
                    decoder.decompress(pending)
                    pending = decoder.unused_data
            if not decoder.eof:
                raise aiohttp.ClientPayloadError("Incomplete compressed response")
        except _ZSTD_COMPAT.ZstdError as err:
            message = str(err).lower()
            reason = (
                "Incomplete compressed response"
                if "src size is incorrect" in message or "unexpected eof" in message
                else "Malformed compressed response"
            )
            raise aiohttp.ClientPayloadError(reason) from err
        return bytes(decoded)

    decoded = bytearray()
    try:
        decoder = _StdlibZstdDecompressor()
        members = 1
        for offset in range(0, len(body), _DECODE_CHUNK_BYTES):
            pending = body[offset : offset + _DECODE_CHUNK_BYTES]
            while pending:
                if decoder.eof:
                    members += 1
                    _check_compressed_members(members)
                    decoder = _StdlibZstdDecompressor()
                while True:
                    part = decoder.decompress(
                        pending, min(_DECODE_CHUNK_BYTES, max_bytes + 1 - len(decoded))
                    )
                    pending = b""
                    if len(part) > max_bytes - len(decoded):
                        raise _response_limit_error(max_bytes)
                    decoded.extend(part)
                    if decoder.eof:
                        pending = decoder.unused_data
                        break
                    if decoder.needs_input:
                        break
        if not decoder.eof:
            raise aiohttp.ClientPayloadError("Incomplete compressed response")
    except _StdlibZstdError as err:
        raise aiohttp.ClientPayloadError("Malformed compressed response") from err
    return bytes(decoded)


def _decode_compressed_body(body: bytes, encoding: str, max_bytes: int) -> bytes:
    """Bound accepted decoded content and reject incomplete gzip/deflate streams."""
    if encoding in {"gzip", "deflate"}:
        if not body:
            raise aiohttp.ClientPayloadError("Empty compressed response")
        wbits = 16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS
        # aiohttp also accepts the legacy raw-deflate representation.
        if encoding == "deflate" and not (
            len(body) >= 2
            and body[0] & 0x0F == 8
            and body[0] >> 4 <= 7
            and int.from_bytes(body[:2], "big") % 31 == 0
        ):
            wbits = -zlib.MAX_WBITS

        def decode(window_bits: int) -> bytes:
            decoded = bytearray()
            decoder = zlib.decompressobj(window_bits)
            members = 1
            for offset in range(0, len(body), _DECODE_CHUNK_BYTES):
                pending = body[offset : offset + _DECODE_CHUNK_BYTES]
                while pending:
                    if decoder.eof:
                        members += 1
                        _check_compressed_members(members)
                        decoder = zlib.decompressobj(window_bits)
                    decoded.extend(
                        decoder.decompress(pending, max_bytes + 1 - len(decoded))
                    )
                    if len(decoded) > max_bytes:
                        raise _response_limit_error(max_bytes)
                    pending = decoder.unused_data
            if not decoder.eof:
                raise aiohttp.ClientPayloadError("Incomplete compressed response")
            return bytes(decoded)

        try:
            try:
                return decode(wbits)
            except (zlib.error, aiohttp.ClientPayloadError) as wrapped_error:
                if encoding != "deflate" or wbits < 0:
                    raise
                # A valid raw stored block can coincidentally have a full zlib
                # header. Retry from the original input with the same output cap.
                try:
                    return decode(-zlib.MAX_WBITS)
                except zlib.error, aiohttp.ClientPayloadError:
                    # Keep the wrapped stream's diagnostic if neither format is
                    # valid, including streams missing their final checksum.
                    raise wrapped_error from None
        except zlib.error as err:
            raise aiohttp.ClientPayloadError("Malformed compressed response") from err
    elif encoding == "br":
        return _decode_brotli(body, max_bytes)
    elif encoding == "zstd":
        return _decode_zstd(body, max_bytes)
    else:
        return body


def _decode_content_encodings(body: bytes, encoding: str, max_bytes: int) -> bytes:
    """Undo stacked encodings in reverse order, bounding every intermediate body."""
    encodings = [part.strip().lower() for part in encoding.split(",")]
    if len(encodings) > 8 or any(
        part not in {"identity", "gzip", "deflate", "br", "zstd"} for part in encodings
    ):
        raise aiohttp.ClientPayloadError("Unsupported response content encoding")
    for part in reversed(encodings):
        if part != "identity":
            body = _decode_compressed_body(body, part, max_bytes)
        if len(body) > max_bytes:
            raise HomeAssistantError(
                f"Remote response exceeds the configured safety limit of {max_bytes} bytes"
            )
    return body


class _BoundedResponse:
    """Proxy one aiohttp response while bounding body materialization."""

    def __init__(self, response: aiohttp.ClientResponse, max_bytes: int) -> None:
        self._response = response
        self._max_bytes = max_bytes
        self._body: bytes | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    async def read(self) -> bytes:
        """Read at most the configured response-body limit."""
        if not 200 <= self._response.status < 300:
            status = self._response.status
            # Use only a standard reason, never the URL, headers or remote body.
            # Raising here keeps the underlying request's __aexit__ in charge
            # of cleanup, including when HA catches a transport exception.
            raise SanitizedRequestError(status)
        if self._response.status == 204:
            self._body = b""
            return self._body
        if self._body is not None:
            return self._body

        content_length = self._response.content_length
        if content_length is not None and content_length > self._max_bytes:
            raise _response_limit_error(self._max_bytes)

        try:
            body = await self._response.content.readexactly(self._max_bytes + 1)
        except asyncio.IncompleteReadError as err:
            body = err.partial

        if len(body) > self._max_bytes:
            raise _response_limit_error(self._max_bytes)

        # Multi-valued headers preserve wire order; every field contributes codings.
        encoding = ",".join(
            value
            for name, value in self._response.headers.items()
            if name.lower() == "content-encoding"
        ).strip()
        if encoding:
            body = await asyncio.to_thread(
                _decode_content_encodings, body, encoding, self._max_bytes
            )
        self._body = body
        return body

    async def text(self, encoding: str | None = None, errors: str = "strict") -> str:
        """Decode the same bounded body that aiohttp would expose as text."""
        body = await self.read()
        if self._response.status == 204:
            return ""
        selected_encoding = encoding or self._response.charset or "utf-8"
        try:
            return body.decode(selected_encoding, errors=errors)
        except (UnicodeError, LookupError) as err:
            if encoding is None:
                # RestData retries the same cached body with its configured
                # encoding when the server's advertised charset is incorrect.
                raise
            raise _ResponseBodyError(
                "Remote response cannot be decoded with the configured encoding"
            ) from err


class _BoundedRequestContext:
    """Wrap aiohttp's request context and expose a bounded response proxy."""

    def __init__(self, request_context: Any, max_bytes: int) -> None:
        self._request_context = request_context
        self._max_bytes = max_bytes

    async def __aenter__(self) -> _BoundedResponse:
        response = await self._request_context.__aenter__()
        return _BoundedResponse(response, self._max_bytes)

    async def __aexit__(self, *args: Any) -> Any:
        return await self._request_context.__aexit__(*args)


class _BoundedClientSession:
    """Delegate to HA's shared aiohttp session with bounded response reads."""

    def __init__(self, session: aiohttp.ClientSession, max_bytes: int) -> None:
        self._session = session
        self._max_bytes = max_bytes

    def request(self, method: str, url: str, **kwargs: Any) -> _BoundedRequestContext:
        # Read encoded bytes ourselves: aiohttp accepts a truncated gzip stream
        # as partial success, preventing an effective body-integrity check.
        kwargs["auto_decompress"] = False
        if not _bounded_brotli_available():
            encoding = aiohttp.hdrs.ACCEPT_ENCODING
            headers = CIMultiDict(kwargs.get("headers") or {})
            session_headers = getattr(self._session, "headers", {})
            skipped = {
                name.lower()
                for names in (
                    getattr(self._session, "skip_auto_headers", ()),
                    kwargs.get("skip_auto_headers") or (),
                )
                for name in names
            }
            if (
                encoding not in headers
                and encoding not in session_headers
                and encoding.lower() not in skipped
            ):
                default = aiohttp.ClientRequest.DEFAULT_HEADERS.get(encoding, "")
                encodings = [
                    part.strip() for part in default.split(",") if part.strip()
                ]
                supported = [part for part in encodings if part.lower() != "br"]
                if supported != encodings:
                    headers[encoding] = ", ".join(supported) or "identity"
                    kwargs["headers"] = headers
        origin = URL(url).origin()

        async def restrict_origin(
            request: aiohttp.ClientRequest, send: aiohttp.ClientHandlerType
        ) -> aiohttp.ClientResponse:
            # Every hop goes through middleware before aiohttp sends its headers
            # or replays its body. Keep native same-origin redirect semantics.
            if request.url.origin() != origin:
                raise CrossOriginRedirectBlocked()
            return await send(request)

        middlewares: tuple[aiohttp.ClientMiddlewareType, ...] | None = kwargs.get(
            "middlewares"
        )
        if middlewares is None:
            middlewares = getattr(self._session, "_middlewares", ())
        kwargs["middlewares"] = (restrict_origin, *middlewares)
        return _BoundedRequestContext(
            self._session.request(method, url, **kwargs), self._max_bytes
        )


def _install_bounded_session(
    hass: HomeAssistant, rest_data: rest.data.RestData
) -> None:
    """Make HA RestData use a bounded proxy around its normal shared session."""
    session = async_get_clientsession(
        hass,
        verify_ssl=rest_data._verify_ssl,
        ssl_cipher=rest_data._ssl_cipher_list,
    )
    rest_data._session = cast(
        Any, _BoundedClientSession(session, MAX_REMOTE_RESPONSE_BYTES)
    )


async def _private_rest_update(
    data: rest.data.RestData, *, hass: HomeAssistant | None = None
) -> None:
    """Use HA's parsed request and bounded session without URL-bearing HA logs.

    The request URL is unchanged. No process-global logger state is modified.
    Keep this narrow adapter covered against supported HA dependency versions.
    """
    data.last_exception = None
    cast(Any, data)._eoai_no_content = False
    cast(Any, data)._eoai_request_phase = "pre_dispatch"
    headers = render_complex(data._headers, parse_result=False)
    params = render_complex(data._params)
    if params:
        params = {
            key: str(value).lower()
            if isinstance(value, bool)
            else (
                value
                if isinstance(value, (str, int, float, type(None)))
                else str(value)
            )
            for key, value in params.items()
        }
    kwargs: dict[str, Any] = {
        "headers": headers,
        "params": params,
        "timeout": data._timeout,
    }
    # HA moved from _auth to separate basic/digest fields. Preserve its
    # case-insensitive explicit Authorization precedence on newer releases.
    if not hasattr(data, "_auth") and not (
        hasattr(data, "_basic_auth") and hasattr(data, "_digest_auth")
    ):
        raise HomeAssistantError(
            "Unsupported Home Assistant REST authentication layout"
        )
    basic_auth = getattr(data, "_basic_auth", None)
    digest_auth = getattr(data, "_digest_auth", None)
    legacy_auth = getattr(data, "_auth", None)
    if basic_auth is not None:
        auth_headers = CIMultiDict(headers or {})
        auth_headers.setdefault("Authorization", basic_auth)
        kwargs["headers"] = auth_headers
    elif digest_auth is not None:
        kwargs["middlewares"] = (digest_auth,)
    elif legacy_auth is not None:
        # Current Core supplies an encoded header. Only older RestData needs
        # aiohttp's deprecated class, which may no longer be present.
        if isinstance(legacy_auth, getattr(aiohttp, "BasicAuth", ())):
            kwargs["auth"] = legacy_auth
        elif isinstance(legacy_auth, getattr(aiohttp, "DigestAuthMiddleware", ())):
            kwargs["middlewares"] = (legacy_auth,)
        else:
            raise HomeAssistantError("Unsupported Home Assistant REST authentication")
    if data._request_data:
        kwargs["data"] = data._request_data
    session = data._session
    if session is None:
        raise HomeAssistantError("REST session is unavailable")
    # Match the operation HA will dispatch, rather than the model arguments that
    # produced it. Only the digest enters the continuation-recovery ledger.
    headers = CIMultiDict(kwargs.get("headers") or {})
    if "auth" in kwargs:
        headers["Authorization"] = kwargs["auth"].encode()
    normalized_headers: dict[str, list[str]] = {}
    for name, value in headers.items():
        normalized_headers.setdefault(name.casefold(), []).append(value)
    resource = URL(data._resource)
    if resource.scheme not in {"http", "https"} or not resource.host:
        raise HomeAssistantError("REST requires a valid HTTP or HTTPS endpoint")
    if hass is not None:
        await async_recheck_delayed_origin(hass)
    receipt = execution_started(
        kind="rest",
        prepared={
            "method": data._method.upper(),
            "resource": str(resource.extend_query(params or {}).with_fragment(None)),
            "headers": sorted(normalized_headers.items()),
            "payload": kwargs.get("data", ""),
            # An opaque authentication middleware deliberately produces a
            # conservative receipt, never an identity based on object repr().
            "authentication": kwargs.get("middlewares"),
        },
    )
    # The server may apply a request before it sends headers or an error status.
    cast(Any, data)._eoai_request_phase = "dispatched"
    try:
        async with session.request(data._method, data._resource, **kwargs) as response:
            if 200 <= response.status < 300:
                cast(Any, data)._eoai_request_phase = "acknowledged"
                execution_completed(receipt)
            cast(Any, data)._eoai_no_content = response.status == 204
            content_type = response.headers.get("Content-Type", "")
            media_type = content_type.partition(";")[0].strip().lower()
            if media_type == "application/json" or media_type.endswith("+json"):
                # JSON exchanged over HTTP uses UTF-8. Tolerate a leading BOM
                # and ignore charset parameters on JSON media types.
                data.data = await response.text(encoding="utf-8-sig")
            else:
                if not data._force_use_set_encoding and response.charset:
                    try:
                        data.data = await response.text()
                    except UnicodeError, LookupError:
                        data._force_use_set_encoding = True
                if data._force_use_set_encoding or not response.charset:
                    data.data = await response.text(encoding=data._encoding)
            data.headers = response.headers
            _LOGGER.debug(
                "REST Function response received; status=%d characters=%d",
                response.status,
                len(data.data or ""),
            )
    except (aiohttp.ClientError, TimeoutError) as error:
        data.last_exception = error
        data.data = None
        data.headers = None


def get_rest_data(
    hass: HomeAssistant, rest_config: dict[str, Any], arguments: dict[str, Any]
) -> rest.data.RestData:
    """Create RestData from config with template rendering and bounded reads."""
    # Runtime function configs contain Home Assistant Template objects, which are not
    # deepcopy-safe. A shallow copy is sufficient because this helper only replaces
    # top-level REST keys and must never mutate the reusable function configuration.
    rendered_config = dict(rest_config)
    rendered_config.setdefault(CONF_METHOD, rest.const.DEFAULT_METHOD)
    rendered_config.setdefault(CONF_VERIFY_SSL, rest.const.DEFAULT_VERIFY_SSL)
    rendered_config.setdefault(CONF_TIMEOUT, rest.data.DEFAULT_TIMEOUT)
    rendered_config.setdefault(rest.const.CONF_ENCODING, rest.const.DEFAULT_ENCODING)

    resource_template: Template | None = rendered_config.get(CONF_RESOURCE_TEMPLATE)
    if resource_template is not None:
        rendered_config.pop(CONF_RESOURCE_TEMPLATE)
        rendered_config[CONF_RESOURCE] = resource_template.async_render(
            arguments, parse_result=False
        )

    payload_template: Template | None = rendered_config.get(CONF_PAYLOAD_TEMPLATE)
    if payload_template is not None:
        rendered_config.pop(CONF_PAYLOAD_TEMPLATE)
        rendered_config[CONF_PAYLOAD] = render_exact_text(
            payload_template, arguments, hass=hass
        )

    for key in (CONF_HEADERS, CONF_PARAMS):
        if key in rendered_config:
            rendered_config[key] = render_complex(
                rendered_config[key], arguments, parse_result=key == CONF_PARAMS
            )

    rest_data = rest.create_rest_data_from_config(hass, rendered_config)
    if isinstance(rest_data, rest.data.RestData):
        _install_bounded_session(hass, rest_data)

        async def sanitized_update(log_errors: bool = False) -> None:
            # ScrapeCoordinator also calls this entry point without arguments.
            # HA's ordinary error logger includes the credential-bearing URL.
            await _private_rest_update(rest_data, hass=hass)

        cast(Any, rest_data).async_update = sanitized_update

        # HA's data_without_xml logs the complete response even on success.
        # Keep conversion semantics without passing private content to its logger.
        def private_data_without_xml() -> str | None:
            value = rest_data.data
            content_type = (
                rest_data.headers.get("Content-Type", "") if rest_data.headers else ""
            )
            if getattr(rest_data, "_eoai_no_content", False):
                return value
            if value is not None and content_type.startswith(rest.const.XML_MIME_TYPES):
                return json_dumps(xmltodict.parse(value))
            return value

        cast(Any, rest_data).data_without_xml = private_data_without_xml
    return rest_data


def _render_value(
    value_template: Template, value: Any, arguments: dict[str, Any]
) -> Any:
    """Expose value/value_json while propagating HA template errors."""
    variables = {
        key: item
        for key, item in arguments.items()
        if key not in {"value", "value_json"}
    }
    variables["value"] = value
    with suppress(*JSON_DECODE_EXCEPTIONS):
        variables["value_json"] = json_loads(value)
    # HA's async_render_with_possible_json_value silently returns a fallback
    # on Jinja errors. Tools must surface them through the normal executor.
    return value_template.async_render(variables, parse_result=False)


def _http_effect_failure(
    rest_data: rest.data.RestData, error: Exception, *, backend: str = "REST"
) -> EffectOutcomeUnknown | EffectResultUnavailable | None:
    """Classify a failure using the shared HTTP adapter's dispatch evidence."""
    phase = getattr(rest_data, "_eoai_request_phase", None)
    if phase == "dispatched":
        detail = (
            str(error).removesuffix(".")
            if isinstance(error, (SanitizedRequestError, CrossOriginRedirectBlocked))
            else f"{backend} request completion could not be confirmed"
        )
        return EffectOutcomeUnknown(detail)
    if phase == "acknowledged":
        if isinstance(error, ExpatError):
            detail = f"{backend} response parsing failed: ExpatError"
        elif isinstance(error, TemplateError):
            detail = "Template rendering failed"
        elif isinstance(error, (_ResponseBodyError, InvalidScrapeSelector)):
            detail = str(error).removesuffix(".")
        else:
            detail = f"{backend} response processing failed"
        return EffectResultUnavailable(f"{detail}. The server acknowledged the request")
    return None


class RestFunction(Function):
    """REST tool for HTTP API calls."""

    def __init__(self) -> None:
        """Initialize Rest tool."""
        super().__init__(
            vol.Schema(rest.RESOURCE_SCHEMA).extend(
                {
                    vol.Optional("value_template"): cv.template,
                    vol.Optional("payload_template"): exact_text_template,
                }
            )
        )

    @owns_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        """Execute REST API call."""
        rest_data = get_rest_data(hass, function_config, arguments)

        try:
            await rest_data.async_update(log_errors=False)
            if (error := getattr(rest_data, "last_exception", None)) is not None:
                raise error
            value = await hass.async_add_executor_job(rest_data.data_without_xml)
            value_template = function_config.get(CONF_VALUE_TEMPLATE)
            if value is not None and value_template is not None:
                value = _render_value(value_template, value, arguments)
            return value
        except Exception as error:
            if outcome := _http_effect_failure(rest_data, error):
                raise outcome from None
            if isinstance(error, (aiohttp.ClientError, TimeoutError)):
                raise HomeAssistantError(
                    f"REST request failed: {type(error).__name__}"
                ) from error
            if isinstance(error, ExpatError):
                raise FunctionResponseParseError(
                    "REST response parsing failed: ExpatError"
                ) from error
            raise


def _check_scrape_names(names: list[str]) -> None:
    seen = {"value_json"}
    for index, name in enumerate(names, start=1):
        if not name:
            continue
        # The final extraction already owns value, so its legacy alias is
        # unambiguous. An earlier extraction named value would be overwritten.
        if name in seen or (name == "value" and index != len(names)):
            raise vol.Invalid(
                f"Scrape extraction name at position {index} is duplicate or reserved"
            )
        seen.add(name)


class ScrapeFunction(Function):
    """Scrape tool for HTML content extraction."""

    def validate_schema(self, function_config: dict[str, Any]) -> dict[str, Any]:
        """Require an extraction without changing the shared REST schema."""
        from ..exceptions import InvalidFunction

        validated = super().validate_schema(function_config)
        if not isinstance(validated.get("sensor"), list) or not validated["sensor"]:
            raise InvalidFunction("scrape")
        try:
            _check_scrape_names(
                [
                    name.template
                    if (name := sensor.get(CONF_NAME)) and name.is_static
                    else ""
                    for sensor in validated["sensor"]
                ]
            )
        except vol.Invalid as err:
            raise InvalidFunction("scrape") from err
        return validated

    def __init__(self) -> None:
        """Initialize Scrape tool."""
        super().__init__(
            scrape.COMBINED_SCHEMA.extend(
                {
                    vol.Optional("value_template"): cv.template,
                    vol.Optional("payload_template"): exact_text_template,
                }
            )
        )

    @owns_execution_receipts
    @private_template_diagnostics
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        """Execute web scraping."""
        sensors = function_config["sensor"]
        names = []
        for sensor in sensors:
            name = sensor.get(CONF_NAME)
            if isinstance(name, str):
                name = Template(name, hass)
            names.append(
                name.async_render(arguments, parse_result=False) if name else ""
            )
        try:
            _check_scrape_names(names)
        except vol.Invalid as err:
            raise HomeAssistantError(str(err)) from None
        rest_data = get_rest_data(hass, function_config, arguments)
        coordinator_type = scrape.coordinator.ScrapeCoordinator
        # The stock coordinator fetches only through our RestData adapter.
        # A replacement coordinator may perform effects outside that seam.
        opaque_receipt = None
        if coordinator_type is not _HA_SCRAPE_COORDINATOR:
            await async_recheck_delayed_origin(hass)
            opaque_receipt = execution_started()
        coordinator = coordinator_type(
            hass,
            None,
            rest_data,
            # get_rest_data already resolved resource_template/payload_template.
            # The coordinator owns fetching/parsing, not a second render without
            # Function Tool arguments. Never pass source templates to it again.
            {},
            scrape.const.DEFAULT_SCAN_INTERVAL,
        )
        try:
            await coordinator.async_refresh()
            # A failed first refresh can leave the coordinator without a document.
            data: BeautifulSoup | None = coordinator.data
            if data is None:
                # The coordinator absorbs refresh errors. Recover only known safe
                # errors; transport details are used for classification below.
                if isinstance(
                    (last_error := getattr(coordinator, "last_exception", None)),
                    (
                        SanitizedRequestError,
                        CrossOriginRedirectBlocked,
                        EffectReplayBlocked,
                    ),
                ):
                    raise last_error
                raise HomeAssistantError("Remote scrape response is unavailable")

            new_arguments = dict(arguments)
            for extraction_index, (sensor_config, name) in enumerate(
                zip(sensors, names, strict=True)
            ):
                value = await self._async_update_from_rest_data(
                    hass, data, sensor_config, arguments, extraction_index
                )
                new_arguments["value"] = value
                if name:
                    new_arguments[name] = value

            result = new_arguments["value"]
            value_template = function_config.get(CONF_VALUE_TEMPLATE)
            if value_template is not None:
                result = _render_value(value_template, result, new_arguments)
            execution_completed(opaque_receipt)
            return result
        except EffectReplayBlocked:
            raise
        except Exception as error:
            method = function_config.get(CONF_METHOD, rest.const.DEFAULT_METHOD)
            if method != rest.const.DEFAULT_METHOD and (
                outcome := _http_effect_failure(
                    rest_data,
                    getattr(rest_data, "last_exception", None) or error,
                    backend="Scrape",
                )
            ):
                raise outcome from None
            raise

    async def _async_update_from_rest_data(
        self,
        hass: HomeAssistant,
        data: BeautifulSoup,
        sensor_config: dict[str, Any],
        arguments: dict[str, Any],
        extraction_index: int = 0,
    ) -> Any:
        """Extract one sensor value without blocking Home Assistant's event loop."""
        value = await hass.async_add_executor_job(
            self._extract_value, data, sensor_config, extraction_index
        )
        value_template = sensor_config.get(CONF_VALUE_TEMPLATE)

        if value_template is not None:
            value = _render_value(value_template, value, arguments)

        return value

    def _extract_value(
        self,
        data: BeautifulSoup,
        sensor_config: dict[str, Any],
        extraction_index: int = 0,
    ) -> Any:
        """Parse HTML and extract one configured value."""
        value: str | list[str] | None
        select = sensor_config[scrape.const.CONF_SELECT]
        index = sensor_config.get(scrape.const.CONF_INDEX, 0)
        attr = sensor_config.get(CONF_ATTRIBUTE)
        from ..operational_errors import current_function_tool_name

        try:
            matches = data.select(select)
        except SelectorSyntaxError:
            raise InvalidScrapeSelector() from None
        try:
            if attr is not None:
                value = matches[index][attr]
            else:
                tag = matches[index]
                if tag.name in ("style", "script", "template"):
                    value = tag.string
                else:
                    value = tag.text
        except IndexError:
            _LOGGER.warning(
                "Scraper Function Tool %s extraction=%d: index=%s unavailable; matches=%d. "
                "Review this extraction's selector and index in Capabilities > Function Tools",
                current_function_tool_name(),
                extraction_index,
                index,
                len(matches),
            )
            value = None
        except KeyError:
            _LOGGER.warning(
                "Scraper Function Tool %s extraction=%d: attribute=%s missing at index=%s; matches=%d. "
                "Review this extraction's attribute and selector in Capabilities > Function Tools",
                current_function_tool_name(),
                extraction_index,
                attr,
                index,
                len(matches),
            )
            value = None
        _LOGGER.debug(
            "Scraper Function Tool %s extraction=%d matches=%d value_available=%s",
            current_function_tool_name(),
            extraction_index,
            len(matches),
            value is not None,
        )
        return value
