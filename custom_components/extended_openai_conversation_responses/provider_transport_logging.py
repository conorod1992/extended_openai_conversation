"""Keep credential-bearing SDK and HTTP transport records out of routine logs."""

from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
import logging
from typing import Any


@dataclass(slots=True)
class TransportMeasurements:
    """Local SDK request entries, excluding redirects and proxy internals."""

    submissions: int = 0


transport_measurements: ContextVar[TransportMeasurements | None] = ContextVar(
    "eoai_provider_transport_measurements", default=None
)


@dataclass(slots=True)
class _ProviderRequest:
    active: bool = True


_PROVIDER_REQUEST: ContextVar[_ProviderRequest | None] = ContextVar(
    "eoai_provider_transport_request", default=None
)


def _include_transport_record(_record: logging.LogRecord) -> bool:
    scope = _PROVIDER_REQUEST.get()
    return scope is None or not scope.active


def protect_provider_transport_logging(client: Any) -> None:
    """Scope suppression to the SDK request, including send, retries and errors."""
    request = getattr(client, "request", None)
    if not callable(request) or getattr(request, "_eoai_transport", False) is True:
        return
    # Filters on ancestor loggers are skipped for propagated records. Install
    # only on transport emitters, with unchanged handling in every other task.
    names = ["openai._base_client", "openai._response", "hpack.hpack"]
    for suffix in ("", "2"):
        names.append(f"httpx{suffix}")
        names.extend(
            f"httpcore{suffix}.{module}"
            for module in ("connection", "http11", "http2", "proxy", "socks")
        )
    for name in names:
        logging.getLogger(name).addFilter(_include_transport_record)

    @wraps(request)
    async def private_request(*args: Any, **kwargs: Any) -> Any:
        if (measurements := transport_measurements.get()) is not None:
            measurements.submissions += 1
        scope = _ProviderRequest()
        with _PROVIDER_REQUEST.set(scope):
            try:
                return await request(*args, **kwargs)
            finally:
                scope.active = False

    private_request.__dict__["_eoai_transport"] = True
    client.request = private_request
