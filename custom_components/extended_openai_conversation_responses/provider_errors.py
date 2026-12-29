"""Safe provider failure classification and diagnostics."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import re
import socket
import ssl
from typing import Any, Literal

import httpx
from openai import APIConnectionError, AuthenticationError, OpenAIError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY

from .const import (
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_CONNECTION_HEADERS_ONLY,
    CONF_CUSTOM_HTTP_HEADERS,
    CONF_EXPLICIT_OPENAI_APIM,
    CONF_ORGANIZATION,
)
from .operational_errors import failure_causes

_MAX_MESSAGE = 1000
_MAX_FIELD = 200
_LOGGER = logging.getLogger(__name__)
_AUTH_FAILURES = f"{__package__}.provider_auth_failures"
PREVIOUS_CONNECTION_FAILURE = "The request failed on the previous provider connection."

type ConfigProviderFailure = Literal[
    "invalid_auth",
    "cannot_connect",
    "provider_forbidden",
    "provider_rate_limited",
    "insufficient_quota",
    "provider_unavailable",
    "provider_error",
]
type ProviderFailure = (
    ConfigProviderFailure
    | Literal[
        "model_unavailable", "context_length", "unsupported_parameter", "invalid_schema"
    ]
)

_PARAMETER_SETTINGS = {
    "temperature": "Response creativity",
    "top_p": "Response diversity",
    "max_tokens": "Maximum response length",
    "max_completion_tokens": "Maximum response length",
    "max_output_tokens": "Maximum response length",
    "reasoning_effort": "Reasoning effort",
    "reasoning.effort": "Reasoning effort",
    "service_tier": "Processing tier",
    "tools": "Function Tools and Web Search",
    "response_format": "Structured Outputs",
    "text.format": "Structured Outputs",
}


def _value(source: object | None, name: str) -> object:
    if source is None:
        return None
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def _text(value: object | None, limit: int = _MAX_FIELD) -> str | None:
    if value is None:
        return None
    if not isinstance(value, (str, bool, int, float)):
        return None
    # Provider message bodies can be larger than the output we retain. Bound
    # normalization work before splitting whitespace or constructing excerpts.
    if isinstance(value, int) and value.bit_length() > 64:
        return None
    normalized = " ".join(str(value)[: limit * 4].split())
    if not normalized:
        return None
    return normalized[:limit]


def _safe_error_message(category: ProviderFailure) -> str:
    """Return a fixed category message, never remote prose or opaque identifiers."""
    return {
        "invalid_auth": "Provider authentication failed",
        "cannot_connect": "Could not connect to provider",
        "provider_forbidden": "Provider access was refused",
        "provider_rate_limited": "Provider rate limit reached",
        "provider_unavailable": "Provider is temporarily unavailable",
        "model_unavailable": "The configured model is unavailable",
        "insufficient_quota": "Provider quota or billing limit reached",
        "context_length": "Provider context limit exceeded",
        "unsupported_parameter": "Provider rejected an unsupported parameter",
    }.get(category, "Provider request failed")


def _integer(value: object | None) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _root_cause_category(error: BaseException) -> tuple[str | None, str | None]:
    findings = []
    for cause in failure_causes(error):
        name = type(cause).__name__[:_MAX_FIELD]
        if isinstance(cause, socket.gaierror):
            category = "dns"
        elif isinstance(cause, ssl.SSLError):
            category = "tls"
        elif isinstance(cause, ConnectionRefusedError) or (
            isinstance(cause, OSError) and cause.errno == errno.ECONNREFUSED
        ):
            category = "connection_refused"
        elif isinstance(cause, httpx.ReadTimeout):
            category = "read_timeout"
        elif isinstance(cause, httpx.ConnectTimeout):
            category = "connect_timeout"
        elif isinstance(cause, (httpx.ReadError, httpx.RemoteProtocolError)):
            category = "interrupted_stream"
        elif isinstance(cause, (TimeoutError, httpx.TimeoutException)):
            category = "timeout"
        elif isinstance(cause, (ConnectionError, httpx.ConnectError)):
            category = "connection"
        elif cause is not error:
            category = {
                "ReadTimeout": "timeout",
                "SSLError": "tls",
                "DNSLookupError": "dns",
                "NetworkError": "connection",
            }.get(name, "other")
        else:
            continue
        findings.append((name, category))
    for finding in reversed(findings):
        if finding[1] not in {"other", "timeout", "connection"}:
            return finding
    return next(
        (item for item in reversed(findings) if item[1] != "other"),
        findings[-1] if findings else (None, None),
    )


def _rejected_parameter_setting(error: BaseException) -> str | None:
    body = getattr(error, "body", None)
    source = body.get("error", body) if isinstance(body, Mapping) else None
    param = getattr(error, "param", None) or _value(source, "param")
    return (
        _PARAMETER_SETTINGS.get(param)
        if isinstance(param, str) and len(param) <= _MAX_FIELD
        else None
    )


class ProviderTransportError(OpenAIError):
    """Raw transport failure normalized into the provider path."""


class ProviderDeadlineExceeded(ProviderTransportError):
    """Local time budget elapsed while generating an answer."""


class _RedactedConnectionError(OpenAIError):
    """Keep only a local recovery decision across a sensitive request boundary."""

    def __init__(self, category: ConfigProviderFailure) -> None:
        self.category = category
        super().__init__(_safe_error_message(category))


def redacted_connection_failure(error: BaseException) -> OpenAIError | None:
    """Discard reflected inputs, HTTP objects, identifiers and remote prose."""
    if isinstance(error, _RedactedConnectionError):
        return error
    if isinstance(error, httpx.RequestError):
        return _RedactedConnectionError("cannot_connect")
    if isinstance(error, OpenAIError):
        category = classify_config_provider_error(error)
        if category != "provider_error":
            return _RedactedConnectionError(category)
    return None


def provider_transport_error(
    error: TimeoutError | ConnectionError | httpx.RequestError,
) -> ProviderTransportError:
    """Normalize a raw timeout/connection failure without exposing its details."""
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return ProviderTransportError("Provider request timed out")
    return ProviderTransportError("Could not connect to provider")


@contextmanager
def normalize_provider_transport() -> Iterator[None]:
    """Keep raw network failures from auxiliary SDK calls on the safe error path."""
    try:
        yield
    except (TimeoutError, ConnectionError, httpx.RequestError) as err:
        raise provider_transport_error(err) from err


class ProviderStreamError(OpenAIError):
    """Structured provider failure reported inside an established response stream."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        error_type: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
        response_id: str | None = None,
    ) -> None:
        super().__init__(_text(message, _MAX_MESSAGE) or "Provider stream failed")
        self.code = _text(code)
        self.type = _text(error_type)
        self.status_code = status_code
        self.request_id = _text(request_id)
        self.response_id = _text(response_id)


def malformed_provider_output(reason: str) -> ProviderStreamError:
    return ProviderStreamError(
        f"Provider returned malformed data: {reason}",
        error_type="invalid_event_sequence",
    )


def provider_stream_error(
    prefix: str,
    source: object | None,
    *,
    response_id: object | None = None,
) -> ProviderStreamError:
    """Build an OpenAIError-compatible failure from a structured stream event."""
    message = _text(_value(source, "message"), _MAX_MESSAGE) or "unknown reason"
    status = _integer(_value(source, "status_code"))
    if status is None:
        status = _integer(_value(source, "status"))
    return ProviderStreamError(
        f"{prefix}: {message}",
        code=_text(_value(source, "code")),
        error_type=_text(_value(source, "type")),
        status_code=status,
        request_id=_text(_value(source, "request_id")),
        response_id=_text(response_id),
    )


def responses_incomplete_reason(response: object | None) -> str | None:
    """Read the reason supplied by a Responses terminal or completed object."""
    return _text(_value(_value(response, "incomplete_details"), "reason"))


def raise_for_provider_error(response: object) -> None:
    """Reject an explicit error even if the SDK returned an HTTP 200 object."""
    error = _value(response, "error")
    if error is not None:
        raise provider_stream_error(
            "OpenAI response failed", error, response_id=_value(response, "id")
        )


def ensure_successful_responses_result(response: object) -> None:
    """Reject explicit failed or incomplete Responses API results."""
    raise_for_provider_error(response)
    response_id = _value(response, "id")
    raw_status = _value(response, "status")
    status = _text(raw_status)
    if raw_status is not None and status is None:
        raise ProviderStreamError(
            "OpenAI response status is malformed",
            error_type="response_status",
            response_id=_text(response_id),
        )
    if status == "incomplete":
        reason = responses_incomplete_reason(response) or "unknown reason"
        raise ProviderStreamError(
            f"OpenAI response incomplete: {reason}",
            code=reason,
            error_type="incomplete",
            response_id=_text(response_id),
        )
    if status not in {None, "completed"}:
        raise ProviderStreamError(
            f"OpenAI response ended with status {status}",
            code=status,
            error_type="response_status",
            response_id=_text(response_id),
        )


def provider_error_metadata(error: BaseException) -> dict[str, Any]:
    """Return bounded failure metadata without request/response bodies or credentials."""
    category = provider_failure_category(error)
    metadata: dict[str, Any] = {
        "message": _safe_error_message(category),
        "code": category,
    }
    status = _integer(getattr(error, "status_code", None))
    if status is not None and 100 <= status <= 599:
        metadata["status_code"] = status
    cause_type, cause_category = _root_cause_category(error)
    if cause_type:
        metadata["root_cause_type"] = cause_type
        metadata["root_cause_category"] = cause_category
    if category == "unsupported_parameter" and (
        setting := _rejected_parameter_setting(error)
    ):
        metadata["affected_setting"] = setting
    return metadata


def provider_user_message(error: BaseException) -> str:
    """Return a concise provider error suitable for UI/Assist surfaces."""
    if isinstance(error, ProviderDeadlineExceeded):
        return "The model reply timed out."
    metadata = provider_error_metadata(error)
    message = str(metadata["message"])
    details: list[str] = []
    if status := metadata.get("status_code"):
        details.append(f"HTTP {status}")
    if code := metadata.get("code"):
        details.append(f"code {code}")
    result = f"{message} ({', '.join(details)})" if details else message
    if metadata["code"] in {
        "invalid_auth",
        "provider_rate_limited",
        "model_unavailable",
        "insufficient_quota",
        "context_length",
        "unsupported_parameter",
        "invalid_schema",
    } or metadata.get("status_code") in {400, 404}:
        result += ". " + provider_log_remediation(error)
    return result


def _provider_labels(error: BaseException) -> tuple[str, str]:
    """Read bounded SDK error fields, never infer a category from remote prose."""

    def label(value: object) -> str:
        return (
            value.casefold()
            if isinstance(value, str) and len(value) <= _MAX_FIELD
            else ""
        )

    error_type = label(getattr(error, "type", None)) or label(
        getattr(error, "error_type", None)
    )
    if isinstance(error, ProviderStreamError) and error_type in {
        "incomplete",
        "response_status",
    }:
        # These synthetic codes describe terminal state, not a provider error.
        return "", ""
    code = label(getattr(error, "code", None))
    # SDKs may retain the structured error inside body rather than attributes.
    body = getattr(error, "body", None)
    if isinstance(body, Mapping):
        source = body.get("error", body)
        if isinstance(source, Mapping):
            code = code or label(source.get("code"))
            error_type = error_type or label(source.get("type"))
    return code, error_type


def provider_failure_category(error: BaseException) -> ProviderFailure:
    """Prefer a connection failure to conflicting model or parameter details."""
    code, error_type = _provider_labels(error)
    connection = _connection_failure(error, code, error_type)
    if connection != "provider_error":
        return connection
    if code in {
        "model_not_found",
        "deploymentnotfound",
        "deployment_not_found",
        "model_not_available",
        "model_unavailable",
        "model_deprecated",
        "unsupported_model",
    } or error_type in {"model_not_found", "model_unavailable", "model_deprecated"}:
        return "model_unavailable"
    if code in {"context_length_exceeded", "max_context_length_exceeded"}:
        return "context_length"
    if code in {"unsupported_parameter", "unsupported_value"}:
        return "unsupported_parameter"
    if code in {"invalid_json_schema", "invalid_response_format_schema"}:
        return "invalid_schema"
    return "provider_error"


def classify_config_provider_error(error: BaseException) -> ConfigProviderFailure:
    """Map provider failures to stable Home Assistant config-flow categories."""
    return _connection_failure(error, *_provider_labels(error))


def _connection_failure(
    error: BaseException, code: str, error_type: str
) -> ConfigProviderFailure:
    if isinstance(error, _RedactedConnectionError):
        return error.category
    status = _integer(getattr(error, "status_code", None))
    if isinstance(error, AuthenticationError) or status == 401:
        return "invalid_auth"
    if isinstance(error, (APIConnectionError, ProviderTransportError)):
        return "cannot_connect"
    if status == 403:
        return "provider_forbidden"
    if status is not None and status >= 500:
        return "provider_unavailable"
    if (
        code
        in {"insufficient_quota", "billing_hard_limit_reached", "billing_limit_reached"}
        or error_type == "insufficient_quota"
    ):
        return "insufficient_quota"
    if status == 429:
        return "provider_rate_limited"
    # A successful HTTP handshake can be followed by an SDK stream error
    # without a status. Only a specific key rejection can open a reauth flow.
    if status is None and isinstance(error, OpenAIError):
        if code == "invalid_api_key":
            return "invalid_auth"
        if code == "rate_limit_exceeded" or error_type == "rate_limit_error":
            return "provider_rate_limited"
    return "provider_error"


def provider_authentication_snapshot(entry: Any) -> tuple[str, str]:
    """Identify a client's authentication configuration without retaining secrets."""
    data = getattr(entry, "data", {})
    authentication = [
        data.get(CONF_API_KEY),
        data.get(CONF_BASE_URL),
        data.get(CONF_API_VERSION),
        data.get(CONF_ORGANIZATION),
        data.get(CONF_API_PROVIDER),
        data.get(CONF_EXPLICIT_OPENAI_APIM) is True,
        data.get(CONF_CONNECTION_HEADERS_ONLY) is True,
        data.get(CONF_CUSTOM_HTTP_HEADERS),
    ]
    fingerprint = hashlib.sha256(json.dumps(authentication).encode()).hexdigest()
    return str(getattr(entry, "entry_id", "")), fingerprint


@dataclass(frozen=True, slots=True, eq=False)
class AuthenticationRejection:
    """One observed rejection. Another rejection of the same key is distinct."""

    authentication: tuple[str, str]
    header_auth: bool = False


def provider_failure_is_current(
    entry: Any,
    error: BaseException,
    *,
    authentication: tuple[str, str] | None = None,
) -> bool:
    """Only apply recovery to the connection that received the failure."""
    origin = getattr(error, "_eoai_authentication_snapshot", None)
    if origin is None and authentication is None:
        return True
    current = provider_authentication_snapshot(entry)
    return (origin is None or origin == current) and (
        authentication is None or authentication == current
    )


def request_reauthentication(hass: Any, entry: Any, error: BaseException) -> bool:
    """Start Home Assistant reauthentication for runtime authentication failures."""
    if classify_config_provider_error(error) != "invalid_auth":
        return False
    # A late 401 must not reopen a Repair or flow after connection cleanup.
    if isinstance(entry, ConfigEntry) and (
        entry.disabled_by is not None
        or hass.config_entries.async_get_entry(entry.entry_id) is not entry
    ):
        return False
    if entry is None or not provider_failure_is_current(entry, error):
        return False
    from .custom_headers import masks_api_key

    header_auth = masks_api_key(getattr(entry, "data", {}) or {})
    if isinstance(getattr(hass, "data", None), dict) and getattr(
        entry, "entry_id", None
    ):
        hass.data.setdefault(_AUTH_FAILURES, {})[entry.entry_id] = (
            AuthenticationRejection(
                provider_authentication_snapshot(entry), header_auth
            )
        )
    try:
        if header_auth:
            error.__dict__["_eoai_header_auth"] = True
            from homeassistant.helpers import issue_registry as ir

            from .const import DOMAIN
            from .migration_repairs import issue_owner

            ir.async_create_issue(
                hass,
                DOMAIN,
                f"header_auth_{entry.entry_id}",
                **issue_owner(entry),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="header_auth",
                translation_placeholders={"connection": entry.title},
            )
            return True
        entry.async_start_reauth(hass)
    except Exception:
        _LOGGER.exception("Unable to start Extended OpenAI reauthentication flow")
        return False
    return True


def current_authentication_rejection(
    hass: Any, entry: Any
) -> AuthenticationRejection | None:
    """Snapshot the current warning before a request or credential validation."""
    data = getattr(hass, "data", None)
    if not isinstance(data, dict):
        return None
    failure = data.get(_AUTH_FAILURES, {}).get(getattr(entry, "entry_id", None))
    if isinstance(
        failure, AuthenticationRejection
    ) and failure.authentication == provider_authentication_snapshot(entry):
        return failure
    return None


def forget_superseded_rejection(hass: Any, entry: Any) -> None:
    """Retire an obsolete Repair after restoring or recovering a connection."""
    if current_authentication_rejection(hass, entry) is None:
        forget_provider_authentication_rejection(hass, entry)


def provider_authentication_rejected(hass: Any, entry: Any) -> bool:
    """Return whether this connection's current credentials were rejected."""
    return current_authentication_rejection(hass, entry) is not None


def clear_provider_authentication_rejection(
    hass: Any, entry: Any, observed: AuthenticationRejection | None
) -> None:
    """An earlier success must never erase a rejection received while awaiting it."""
    if (
        observed is not None
        and current_authentication_rejection(hass, entry) is observed
    ):
        forget_provider_authentication_rejection(hass, entry)


def forget_provider_authentication_rejection(hass: Any, entry: Any) -> None:
    """Drop the entry's runtime warning on removal or credential replacement."""
    data = getattr(hass, "data", None)
    if isinstance(data, dict):
        failure = data.get(_AUTH_FAILURES, {}).pop(
            getattr(entry, "entry_id", None), None
        )
        if failure is not None and failure.header_auth:
            from homeassistant.helpers import issue_registry as ir

            from .const import DOMAIN

            ir.async_delete_issue(hass, DOMAIN, f"header_auth_{entry.entry_id}")


def provider_log_remediation(error: BaseException) -> str:
    """Return concise user-actionable guidance for common provider failures."""
    category = provider_failure_category(error)
    if category == "model_unavailable":
        return (
            "Check the selected model or Azure deployment name and this provider "
            "account's access to it in the assistant configuration"
        )
    if category == "insufficient_quota":
        return "Check the provider account's billing balance, project quota and spending limit"
    if category == "context_length":
        return (
            "The provider's context limit was exceeded; shorten the conversation "
            "or reduce prompt/tool content, or select a model with a larger context window"
        )
    if category == "unsupported_parameter":
        if setting := _rejected_parameter_setting(error):
            return f"Review {setting} and the selected model's supported settings"
        return (
            "The provider rejected a parameter or value; review the selected model's "
            "API mode and advanced settings in the assistant configuration"
        )
    if category == "invalid_schema":
        return "The provider rejected the requested output schema. Check the structure and the model's supported schema features"
    if category == "invalid_auth":
        if getattr(error, "_eoai_header_auth", False) is True:
            return (
                "A custom header overrides the API key. Check the destination "
                "and edit or remove the header under Configure → Custom HTTP headers"
            )
        return (
            "Check the API key or reauthenticate this Extended OpenAI provider "
            "in Settings > Devices & services"
        )
    if category == "cannot_connect":
        _, transport = _root_cause_category(error)
        guidance = {
            "dns": "Check the provider hostname in Base URL and Home Assistant DNS",
            "tls": "Check the provider certificate, Base URL and Home Assistant TLS trust",
            "connection_refused": "Check that the provider is listening on the host and port in Base URL",
            "connect_timeout": "The connection timed out; check the Base URL and network reachability",
            "read_timeout": "The provider stopped responding; check service health and proxy timeouts",
            "interrupted_stream": "The connection closed during the reply; check provider and proxy streaming support",
        }
        if transport in guidance:
            return guidance[transport]
        return (
            "Check the configured provider Base URL and Home Assistant network "
            "connectivity"
        )
    if category == "provider_forbidden":
        return (
            "Check the provider account/project permissions and access to the "
            "configured model"
        )
    if category == "provider_rate_limited":
        return "Wait until the limit clears. If it persists, check provider quota or rate limits"
    if category == "provider_unavailable":
        return (
            "The provider is currently unavailable; check provider status and the "
            "configured endpoint"
        )
    if _integer(getattr(error, "status_code", None)) in {400, 404}:
        return (
            "Check provider and model settings, including Base URL and its API path, the selected model or deployment, "
            "and whether the provider supports the selected API format and parameters"
        )
    return "Review the provider and model settings in Extended OpenAI"


def log_provider_failure(
    logger: logging.Logger, context: str, error: BaseException
) -> None:
    """Log safe diagnostics with remediation for user-fixable provider failures."""
    metadata = provider_error_metadata(error)
    # A provider may echo prompts, request bodies or arbitrary credentials in its
    # message. Deep provider text belongs in opt-in Request debugging, not HA logs.
    metadata.pop("message", None)
    metadata["error_type"] = type(error).__name__
    metadata["classification"] = metadata["code"]
    if request := getattr(error, "_eoai_provider_request", None):
        metadata["effective_request"] = request
    logger.error(
        "%s. %s. Technical details: %s",
        context,
        provider_log_remediation(error),
        json.dumps(metadata, sort_keys=True),
    )


def annotate_provider_request(
    error: BaseException,
    model: str,
    api_mode: str,
    stage: str,
    run_id: str | None,
    *,
    routing_rule: str | None = None,
    retained_routing_rules: tuple[str, ...] = (),
) -> None:
    """Attach identifiers from the actual failing provider round."""
    safe_model = (
        model
        if re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", model)
        and not model.startswith(("sk-", "sess-"))
        else "<custom model>"
    )
    request: dict[str, str | list[str]] = {
        "model": safe_model,
        "api_mode": api_mode,
        "stage": stage,
    }
    if isinstance(run_id, str) and run_id:
        request["operation"] = hashlib.sha256(
            run_id.encode(errors="surrogatepass")
        ).hexdigest()[:12]
    if isinstance(routing_rule, str) and re.fullmatch(
        r"[A-Za-z0-9_-]{1,80}", routing_rule
    ):
        request["routing_rule"] = routing_rule
    retained = [
        rule
        for rule in retained_routing_rules
        if rule != routing_rule and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", rule)
    ]
    if retained:
        request["retained_routing_rules"] = retained
    error.__dict__["_eoai_provider_request"] = request
