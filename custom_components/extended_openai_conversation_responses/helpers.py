"""Helper functions for Extended OpenAI Conversation (Responses) component."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from functools import partial
from inspect import isawaitable
import logging
import os
from typing import Annotated, Any, TypeGuard, cast, get_args, get_origin
from urllib.parse import SplitResult, parse_qsl, urlsplit

import httpx
import openai
from openai import (
    APIConnectionError,
    APIStatusError,
    AsyncAzureOpenAI,
    AsyncClient,
    AsyncOpenAI,
    omit,
)

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.httpx_client import get_async_client
from homeassistant.helpers.template import Template

from .const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_CHAT_MODEL,
    CONF_COMPATIBLE_REPLIES,
    CONF_CONNECTION_HEADERS_ONLY,
    CONF_CONVERSATION_HEADER,
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_CUSTOM_HTTP_HEADERS,
    CONF_EXPLICIT_OPENAI_APIM,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_PROMPT,
    CONF_SETUP_MODEL,
    DEFAULT_API_PROVIDER,
    DEFAULT_CONF_BASE_URL,
)
from .entity_context_cache import (
    get_entity_prompt_metadata,
    normalize_entity_aliases as normalize_entity_aliases,
)
from .ha_permissions import filter_entities_for_active_user
from .model_capabilities import select_api_path
from .model_catalog import compatibility_capabilities, model_metadata
from .provider_errors import (
    ProviderStreamError,
    classify_config_provider_error,
    log_provider_failure,
    provider_transport_error,
    raise_for_provider_error,
)
from .provider_transport_logging import protect_provider_transport_logging

_LOGGER = logging.getLogger(__name__)


AZURE_DOMAINS = ("openai.azure.com", "azure-api.net", "services.ai.azure.com")
_EXPLICIT_OPENAI_APIM = "openai-apim"
_MODEL_LIST_TIMEOUT = 10
DEFAULT_OPENAI_SETUP_MODEL = "gpt-6.1-terra"
_OPENAI_ENDPOINT = urlsplit(DEFAULT_CONF_BASE_URL)
_OPENAI_HOSTED_TOOL_HOSTS = frozenset(
    {
        _OPENAI_ENDPOINT.hostname,
        *(
            f"{region}.api.openai.com"
            for region in ("ae", "au", "ca", "eu", "gb", "in", "jp", "kr", "sg", "us")
        ),
    }
)


def get_api_mode(
    configured_mode: str,
    model: str,
    tools_required: bool = False,
    effort: str | None = None,
    web_search: bool = False,
) -> str:
    """Resolve/validate API mode from authoritative model capability data."""
    return select_api_path(model, configured_mode, tools_required, effort, web_search)


def get_model_config(model: str, *, provider: str | None = None) -> dict[str, Any]:
    """Return legacy-compatible booleans derived from v2 capability data.

    `supports_max_tokens` is deliberately always false. Older call sites that still
    branch on this helper therefore normalize onto max_completion_tokens instead of
    ever emitting the deprecated max_tokens field.
    """
    return compatibility_capabilities(
        model, metadata=model_metadata(model, provider=provider)
    )


def get_reasoning_effort_options(
    model: str, *, provider: str | None = None
) -> list[str]:
    """Return the exact model-specific reasoning enum from the active catalogue."""
    return list(model_metadata(model, provider=provider)["reasoning"]["efforts"])


def get_exposed_entities(
    hass: HomeAssistant, entity_ids: set[str] | None = None
) -> list[dict[str, Any]]:
    """Get readable Assist entities, optionally limited to current action targets."""
    candidates = (
        hass.states.async_all()
        if entity_ids is None
        else [
            state for key in entity_ids if (state := hass.states.get(key)) is not None
        ]
    )
    states = [
        state
        for state in candidates
        if async_should_expose(hass, conversation.DOMAIN, state.entity_id)
    ]
    exposed_entities = []
    for state in states:
        metadata = get_entity_prompt_metadata(hass, state.entity_id)
        exposed_entities.append(
            {
                "entity_id": state.entity_id,
                "name": state.name,
                "state": state.state,
                "aliases": list(metadata.aliases),
            }
        )
    return filter_entities_for_active_user(hass, exposed_entities)


def is_azure_url(base_url: str | None) -> bool:
    """Classify supported Azure hostnames without inspecting other URL fields."""
    if not isinstance(base_url, str) or not base_url:
        return False
    try:
        hostname = urlsplit(base_url).hostname
    except ValueError:
        return False
    if hostname is None:
        return False
    hostname = hostname.lower()
    return any(
        hostname == domain or hostname.endswith(f".{domain}")
        for domain in AZURE_DOMAINS
    )


def effective_api_provider(api_provider: str | None, base_url: str | None) -> str:
    """Use the same Azure hostname inference for clients and capability consumers."""
    if api_provider == "azure":
        return "azure"
    if api_provider == _EXPLICIT_OPENAI_APIM:
        return DEFAULT_API_PROVIDER
    if base_url and is_azure_url(base_url):
        endpoint = urlsplit(base_url)
        hostname = endpoint.hostname or ""
        # API Management exposes an OpenAI-compatible unified model route on
        # the same domain as its legacy Azure deployment routes. Keep hostname
        # inference for older entries without an explicit provider.
        if (
            api_provider == DEFAULT_API_PROVIDER
            and (hostname == "azure-api.net" or hostname.endswith(".azure-api.net"))
            and endpoint.path.rstrip("/").endswith("/llm/v1")
        ):
            return DEFAULT_API_PROVIDER
        return "azure"
    return api_provider or DEFAULT_API_PROVIDER


def _is_apim_endpoint(base_url: str | None) -> bool:
    if not base_url or not is_azure_url(base_url):
        return False
    hostname = urlsplit(base_url).hostname or ""
    return hostname == "azure-api.net" or hostname.endswith(".azure-api.net")


def save_explicit_apim_provider(data: dict[str, Any]) -> None:
    """Record an explicit selection while leaving saved legacy choices readable."""
    if data.get("api_provider") == DEFAULT_API_PROVIDER and _is_apim_endpoint(
        data.get("base_url")
    ):
        data[CONF_EXPLICIT_OPENAI_APIM] = True
    else:
        data.pop(CONF_EXPLICIT_OPENAI_APIM, None)


def configured_api_provider(data: Mapping[str, Any]) -> str | None:
    """Resolve the saved choice passed to SDK construction and route inference."""
    provider = data.get("api_provider")
    if (
        provider == DEFAULT_API_PROVIDER
        and data.get(CONF_EXPLICIT_OPENAI_APIM) is True
        and _is_apim_endpoint(data.get("base_url"))
    ):
        return _EXPLICIT_OPENAI_APIM
    return provider


def api_provider_from_data(data: Mapping[str, Any], *, client: Any = None) -> str:
    """Classify the selected provider against the active SDK endpoint when supplied."""
    base_url = data.get("base_url")
    sdk_url = getattr(client, "base_url", None)
    if isinstance(sdk_url, str) or isinstance(getattr(sdk_url, "host", None), str):
        base_url = str(sdk_url)
    return effective_api_provider(configured_api_provider(data), base_url)


def entry_api_provider(entry: Any) -> str:
    """Resolve capability context from the parent connection, never its model."""
    data = getattr(entry, "data", {})
    return api_provider_from_data(data)


def _is_azure_v1_endpoint(base_url: str | None) -> bool:
    """Recognize the GA path after the endpoint has been validated."""
    return bool(base_url and urlsplit(base_url).path.rstrip("/").endswith("/openai/v1"))


def _absolute_http_endpoint(base_url: str) -> SplitResult:
    # urlsplit strips some leading whitespace and embedded controls that the
    # SDK either rejects or treats as a different, relative URL.
    if (
        not isinstance(base_url, str)
        or base_url.startswith(" ")
        or any(ord(char) < 32 or ord(char) == 127 for char in base_url)
    ):
        raise ValueError
    endpoint = urlsplit(base_url)
    _ = endpoint.port
    if (
        endpoint.scheme not in {"http", "https"}
        or not endpoint.hostname
        or any(char.isspace() for char in endpoint.netloc)
    ):
        raise ValueError
    return endpoint


def supports_openai_hosted_tools(
    api_provider: str | None, base_url: str | None, *, allow_query: bool = False
) -> bool:
    """Return whether the entry uses OpenAI's native hosted tools endpoint."""
    if api_provider not in {None, DEFAULT_API_PROVIDER}:
        return False
    if base_url is None or base_url == "":
        return True
    if not isinstance(base_url, str):
        return False
    try:
        endpoint = _absolute_http_endpoint(base_url)
        return (
            endpoint.scheme == _OPENAI_ENDPOINT.scheme
            and endpoint.hostname in _OPENAI_HOSTED_TOOL_HOSTS
            and endpoint.port in {None, 443}
            and endpoint.path.rstrip("/") == _OPENAI_ENDPOINT.path
            and endpoint.username is None
            and endpoint.password is None
            and (allow_query or not endpoint.query)
            and not endpoint.fragment
        )
    except ValueError:
        return False


class ProviderEndpointError(HomeAssistantError):
    """A locally invalid provider endpoint."""


class AzureEnvironmentConflict(ProviderEndpointError):
    """A dated Azure client could use an inherited token ahead of the selected key."""


def _endpoint_query(query: str) -> dict[str, str]:
    """Parse the scalar parameters the SDK can send without changing their meaning."""
    try:
        pairs = parse_qsl(query, keep_blank_values=True, errors="strict")
    except UnicodeDecodeError:
        raise ProviderEndpointError(
            "Provider base URL query parameters must use UTF-8."
        ) from None
    parameters = dict(pairs)
    # The SDK rewrites lists as bracketed names and drops empty strings. Reject
    # these inputs at setup and restore rather than silently changing the route.
    if len(parameters) != len(pairs) or any(
        not name or not value for name, value in pairs
    ):
        raise ProviderEndpointError(
            "Provider base URL query parameters require unique names and non-empty values."
        )
    return parameters


def resolve_provider_endpoint(
    api_provider: str | None, base_url: str | None, api_version: str | None
) -> tuple[str, str | None]:
    """Validate and resolve the endpoint before selecting an SDK transport."""
    if base_url == "":
        base_url = None
    if base_url is not None:
        try:
            endpoint = _absolute_http_endpoint(base_url)
        except ValueError:
            raise ProviderEndpointError(
                "Provider field base_url must be an absolute HTTP or HTTPS URL."
            ) from None
        _endpoint_query(endpoint.query)

    provider = effective_api_provider(api_provider, base_url)
    if provider == "azure":
        if not base_url or supports_openai_hosted_tools(DEFAULT_API_PROVIDER, base_url):
            raise ProviderEndpointError("Azure OpenAI requires a custom base URL.")
        if not _is_azure_v1_endpoint(base_url):
            # AsyncAzureOpenAI uses this default for existing entries that omit
            # the field. An explicit version takes precedence over it.
            if api_version is None:
                api_version = os.environ.get("OPENAI_API_VERSION")
            if not isinstance(api_version, str) or not api_version.strip():
                raise ProviderEndpointError(
                    "Azure OpenAI requires provider field api_version."
                )
    elif (
        base_url is None
        and (sdk_base_url := os.environ.get("OPENAI_BASE_URL")) is not None
    ):
        try:
            endpoint = _absolute_http_endpoint(sdk_base_url)
        except ValueError:
            raise ProviderEndpointError(
                "OPENAI_BASE_URL must be an absolute HTTP or HTTPS URL."
            ) from None
        _endpoint_query(endpoint.query)
    return provider, base_url


def is_native_openai_connection(
    data: Mapping[str, Any], *, client: Any = None, allow_query: bool = False
) -> bool:
    """Classify the configured endpoint or the SDK's effective default."""
    base_url = data.get("base_url")
    if base_url is None or base_url == "":
        # The SDK stores an environment endpoint's query independently of
        # its base URL. Keep the same native-endpoint check in that case.
        query = getattr(client, "default_query", None)
        if not allow_query and isinstance(query, Mapping) and query:
            return False
        sdk_url = getattr(client, "base_url", None)
        # SDK versions expose their own HTTPX URL types. Both have a string host.
        if isinstance(sdk_url, str) or isinstance(getattr(sdk_url, "host", None), str):
            base_url = str(sdk_url)
        else:
            base_url = os.environ.get("OPENAI_BASE_URL")
        if base_url == "":
            return False
    # An inferred Azure connection necessarily has a different endpoint.
    return supports_openai_hosted_tools(
        data.get("api_provider"), base_url, allow_query=allow_query
    )


def inherits_direct_openai_model(
    options: Mapping[str, Any], entry_data: Mapping[str, Any], *, client: Any = None
) -> bool:
    """Identify a saved assistant still using the historical OpenAI default."""
    return (
        CONF_CHAT_MODEL not in options
        and not options.get("azure_model")
        and is_native_openai_connection(entry_data, client=client)
    )


def provider_label(data: Mapping[str, Any]) -> str:
    """Keep gateways distinct from direct OpenAI on HA device pages."""
    if api_provider_from_data(data) == "azure":
        return "Azure OpenAI"
    return "OpenAI" if is_native_openai_connection(data) else "OpenAI-compatible"


def uses_compatible_replies(data: Mapping[str, Any], *, client: Any = None) -> bool:
    """Keep the minimal wire format specific to selected compatible servers."""
    return (
        data.get(CONF_COMPATIBLE_REPLIES) is True
        and api_provider_from_data(data) != "azure"
        and not is_native_openai_connection(data, client=client)
    )


def valid_model_id(value: Any) -> TypeGuard[str]:
    """Accept opaque deployment and model IDs, including slashes and tags."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= 256
        and value.isprintable()
        and "`" not in value
        and value.strip() == value
    )


def new_agent_options(
    defaults: Mapping[str, Any], entry_data: Mapping[str, Any], *, client: Any = None
) -> dict[str, Any]:
    """Start guided connections with the chosen model and no home controls."""
    options = dict(defaults)
    if is_native_openai_connection(entry_data, client=client):
        options[CONF_CHAT_MODEL] = DEFAULT_OPENAI_SETUP_MODEL
    elif (
        isinstance(model := entry_data.get(CONF_SETUP_MODEL), Mapping)
        and valid_model_id(model.get(CONF_CHAT_MODEL))
        and model.get(CONF_API_MODE) in (API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES)
    ):
        for key in (CONF_CHAT_MODEL, CONF_API_MODE):
            options[key] = model[key]
        if api_provider_from_data(entry_data) == "azure" and valid_model_id(
            model.get("azure_model")
        ):
            options["azure_model"] = model["azure_model"]
        if CONF_PROMPT in defaults:
            options.update(
                {
                    CONF_FUNCTION_TOOLS: "[]",
                    CONF_FUNCTION_GROUPS: [],
                    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0,
                    CONF_EXPOSED_ENTITIES_ENABLED: False,
                    CONF_CURRENT_DATETIME_ENABLED: False,
                    CONF_PROMPT: (
                        "Give a concise plain text answer. Only claim to have performed "
                        "an action after a tool confirms it."
                    ),
                }
            )
    return options


def get_token_param_for_model(model: str) -> str:
    """Return the modern Chat Completions output-token field.

    This compatibility helper intentionally never returns deprecated `max_tokens`.
    Responses requests use max_output_tokens through the request builder instead.
    """
    del model
    return "max_completion_tokens"


def convert_to_template(
    settings: Any,
    template_keys: list[str] | None = None,
    hass: HomeAssistant | None = None,
) -> None:
    if template_keys is None:
        template_keys = ["data", "event_data", "target", "service"]
    _convert_to_template(settings, template_keys, hass, [])


def _convert_to_template(
    settings: Any,
    template_keys: list[str],
    hass: HomeAssistant | None,
    parents: list[str],
) -> None:
    if isinstance(settings, dict):
        for key, value in settings.items():
            if isinstance(value, str) and (
                key in template_keys or set(parents).intersection(template_keys)
            ):
                settings[key] = Template(value, cast(HomeAssistant, hass))
            if isinstance(value, dict):
                parents.append(key)
                _convert_to_template(value, template_keys, hass, parents)
                parents.pop()
            if isinstance(value, list):
                parents.append(key)
                for item in value:
                    _convert_to_template(item, template_keys, hass, parents)
                parents.pop()
    if isinstance(settings, list):
        for setting in settings:
            _convert_to_template(setting, template_keys, hass, parents)


def _warm_response_stream_adapter() -> None:
    """Best-effort compatibility shim for the SDK's cached union validator."""
    try:
        from openai import _models
        from openai._models import TypeAdapter
        from openai.types.responses import ResponseStreamEvent

        # construct_type strips Annotated before looking up its cached validator.
        if get_origin(ResponseStreamEvent) is not Annotated or not callable(
            getattr(TypeAdapter, "cache_info", None)
        ):
            return
        union, metadata = get_args(ResponseStreamEvent)
        field = getattr(metadata, "discriminator", None)
        variants = getattr(_models, "_tagged_variants", None)
        adapter = getattr(_models, "_tagged_adapter", None)
        # Newer SDKs dispatch flat events by tag and use a separate cached
        # validator for events with nested objects. Warm both on the worker.
        if (
            field
            and callable(variants)
            and callable(adapter)
            and callable(getattr(variants, "cache_info", None))
            and callable(getattr(adapter, "cache_info", None))
            and variants(union, field)
        ):
            adapter(union, field)
            return
        TypeAdapter(union)
    except Exception:
        # Private imports, type shapes and adapter construction may change.
        # Only this optional optimization may fail without affecting setup.
        pass


def _prepare_openai_client(client: AsyncClient) -> None:
    """Resolve synchronous SDK metadata/resources before loop-side wrappers."""
    client.platform_headers()
    # These cached resources are also accessed by the debug/performance proxies.
    # Access only: no requests, transports or additional clients are created.
    _ = client.responses, client.chat.completions, client.embeddings, client.models
    # AI Task capability discovery runs on the event loop. Newer SDKs lazily
    # import this resource on first access, while older SDKs lack it entirely.
    _ = getattr(client, "decisions", None)
    _warm_response_stream_adapter()


def connection_options(data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the saved connection boundary through checks, startup and restore."""
    options: dict[str, Any] = {}
    if data.get(CONF_CONNECTION_HEADERS_ONLY) is True:
        options["connection_headers_only"] = True
    if CONF_CUSTOM_HTTP_HEADERS in data:
        options["custom_headers"] = data[CONF_CUSTOM_HTTP_HEADERS] or {}
    if CONF_CONVERSATION_HEADER in data:
        from .conversation_header import configured_name

        if name := configured_name(data):
            options["conversation_header"] = name
    return options


def _connection_headers(
    api_key: str, organization: str | None, legacy_azure: bool
) -> dict[str, Any]:
    """Override SDK account defaults locally, never modifying the HA environment."""
    # SDK 2.45 and 3 also fold custom headers into client copies.
    # Use the SDK omission sentinel, never empty secret values.
    headers: dict[str, Any] = {
        "OpenAI-Organization": organization or omit,
        "OpenAI-Project": omit,
    }
    for line in os.getenv("OPENAI_CUSTOM_HEADERS", "").splitlines():
        name, separator, _ = line.partition(":")
        name = name.strip()
        if not separator:
            continue
        if name.lower() == "authorization":
            # An inherited Authorization value can supersede an explicit
            # API key. The dated Azure route authenticates via api-key.
            # SDK 2.45 merges custom fields by exact spelling before HTTP
            # normalization. SDK 3 handles all casing when given an explicit
            # Authorization field and expects a single string for bearer auth.
            if openai.__version__.startswith("2."):
                headers[name] = omit
            headers["Authorization"] = omit if legacy_azure else f"Bearer {api_key}"
        elif name.lower() == "api-key" and legacy_azure:
            headers[name] = omit
            headers["api-key"] = api_key
        else:
            headers.setdefault(name, omit)
    return headers


async def _async_model_list(response: Any, *, check_rows: bool) -> list[str]:
    """Read one SDK page. A successful HTML response is not a model list."""
    invalid = "The provider did not return a usable model list"
    try:
        # SDK 2 returns an async paginator immediately. SDK 3 returns a
        # coroutine. Materialize either awaitable exactly once.
        page = await response if isawaitable(response) else response
        raise_for_provider_error(page)
        if not check_rows:
            # Keep supporting providers that only expose an async iterator.
            async for _ in page:
                break
            return []
    except (AttributeError, TypeError, ValueError) as err:
        # Some SDKs fail while attaching pagination to a non-JSON response.
        raise ProviderStreamError(invalid) from err
    rows = getattr(page, "data", None)
    if not isinstance(rows, list):
        raise ProviderStreamError(invalid)
    # Never request more pages. An empty list still permits manual entry.
    candidates: list[str] = []
    for row in rows[:200]:
        name = getattr(row, "id", None)
        if valid_model_id(name) and name not in candidates:
            candidates.append(name)
    if rows and not candidates:
        raise ProviderStreamError(invalid)
    return candidates


async def get_authenticated_client(
    hass: HomeAssistant,
    api_key: str,
    base_url: str | None,
    api_version: str | None,
    organization: str | None,
    api_provider: str | None,
    skip_authentication: bool = False,
    *,
    allow_transient_probe_failure: bool = False,
    on_probe_success: Callable[[], None] | None = None,
    listed_models: list[str] | None = None,
    connection_headers_only: bool = False,
    custom_headers: Mapping[str, Any] | None = None,
    conversation_header: str | None = None,
) -> AsyncClient:
    """Build the provider client and validate credentials with a model probe."""

    provider, base_url = resolve_provider_endpoint(api_provider, base_url, api_version)
    if base_url is None:
        base_url = os.environ.get("OPENAI_BASE_URL")
    legacy_azure = provider == "azure" and not _is_azure_v1_endpoint(base_url)
    query_options: dict[str, Any] = {}
    if connection_headers_only:
        if legacy_azure and os.getenv("AZURE_OPENAI_AD_TOKEN") is not None:
            raise AzureEnvironmentConflict(
                "The dated Azure client could use AZURE_OPENAI_AD_TOKEN. "
                "Use the Azure v1 endpoint when available or review that environment setting."
            )
        query_options["default_headers"] = _connection_headers(
            api_key, organization, legacy_azure
        )
    if base_url is not None:
        endpoint = urlsplit(base_url)
        # The SDK appends resource paths to its base URL. Keep query parameters
        # out of that join, including the probe and every subsequent request.
        if endpoint.query:
            query_options["default_query"] = _endpoint_query(endpoint.query)
        path = endpoint.path
        if legacy_azure:
            # AsyncAzureOpenAI appends /openai itself.
            path = path.rstrip("/").removesuffix("/openai")
        base_url = endpoint._replace(path=path, query="").geturl()

    # Match HA core: retain its shared HTTPX client and TLS/connection policy.
    # SDK 3 supports this client at runtime, while typing targets HTTPX2.
    # One SDK submission per operation. Hidden retries can consume the whole
    # turn budget and send a post-action prompt again without a new receipt.
    client: AsyncClient
    transport: Any
    if custom_headers is None and conversation_header is None:
        transport = get_async_client(hass)
    else:
        from .custom_headers import scoped_client

        try:
            transport = scoped_client(
                hass, custom_headers, base_url, conversation_header
            )
        except (ValueError, HomeAssistantError) as _err:
            raise ProviderEndpointError(
                "Review or remove Custom HTTP headers in Configure before changing destination."
            ) from None
    if legacy_azure:
        assert base_url is not None  # Required by resolve_provider_endpoint.
        client = AsyncAzureOpenAI(
            api_key=api_key,
            azure_endpoint=base_url,
            api_version=api_version,
            organization=organization,
            max_retries=0,
            http_client=cast(Any, transport),
            **query_options,
        )
    else:
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            organization=organization,
            max_retries=0,
            http_client=cast(Any, transport),
            **query_options,
        )

    protect_provider_transport_logging(client)

    # Prime SDK metadata and lazy resource imports in the existing executor job,
    # including when authentication is skipped, before wrappers access them.
    await hass.async_add_executor_job(partial(_prepare_openai_client, client))

    if skip_authentication:
        return client

    try:
        response = await hass.async_add_executor_job(
            partial(client.models.list, timeout=_MODEL_LIST_TIMEOUT)
        )
        # The SDK's read timeout resets on every chunk. Bound the whole
        # response even when the gateway delivers a few bytes at a time.
        async with asyncio.timeout(_MODEL_LIST_TIMEOUT) as deadline:
            candidates = await _async_model_list(
                response,
                check_rows=listed_models is not None or connection_headers_only,
            )
        if deadline.expired():
            # A transport may have caught cancellation and returned late data.
            raise TimeoutError
        if listed_models is not None:
            listed_models.extend(candidates)
    except ProviderStreamError as err:
        # Never validate a candidate on a failed probe. Existing connections
        # can still answer when a gateway only rejects the model-list feature.
        if (
            not allow_transient_probe_failure
            or classify_config_provider_error(err) == "invalid_auth"
        ):
            raise
        probe_failure: BaseException = err
    except (TimeoutError, ConnectionError, httpx.RequestError) as err:
        if not allow_transient_probe_failure:
            raise provider_transport_error(err) from err
        probe_failure = provider_transport_error(err)
        probe_failure.__cause__ = err
    except APIConnectionError as err:
        if not allow_transient_probe_failure:
            raise
        probe_failure = err
    except APIStatusError as err:
        if not allow_transient_probe_failure or err.status_code not in (
            429,
            500,
            502,
            503,
            504,
        ):
            raise
        probe_failure = err
    else:
        # Returning a client alone is not evidence that authentication passed.
        if on_probe_success is not None:
            on_probe_success()
        return client
    log_provider_failure(
        _LOGGER,
        "Setup continued without verifying the provider model list",
        probe_failure,
        degraded=True,
    )
    return client
