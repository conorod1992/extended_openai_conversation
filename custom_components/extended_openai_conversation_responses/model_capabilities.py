"""Central model-capability validation and request normalization."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal, cast

from .model_api_modes import (
    API_MODE_AUTO,
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
)
from .model_catalog import (
    compatibility_capabilities,
    evaluate_tool_rule,
    function_calling_allowed,
    model_metadata,
)


class ModelCapabilityError(ValueError):
    """A configuration is incompatible with the selected model capabilities."""

    def __init__(
        self,
        *args: object,
        setting: Literal["reasoning_effort", "actions", "service_tier", "web_search"]
        | None = None,
    ) -> None:
        super().__init__(*args)
        self.setting = setting


class OutputTokenLimitError(ModelCapabilityError):
    """The configured maximum response length is invalid for the model."""


class APIPathError(ModelCapabilityError):
    """The selected API path conflicts with a Basic setting."""


_ACTIVE_CAPABILITY_SNAPSHOT: ContextVar[tuple[str, Mapping[str, Any]] | None] = (
    ContextVar("extended_openai_model_capability_snapshot", default=None)
)


def _request_capabilities(model_id: str) -> Mapping[str, Any]:
    """Return the request-local snapshot when one is active for this model."""
    snapshot = _ACTIVE_CAPABILITY_SNAPSHOT.get()
    if snapshot is not None and snapshot[0] == model_id:
        return snapshot[1]
    return get_model_capabilities(model_id)


@contextmanager
def model_capability_snapshot(
    model_id: str, capabilities: Mapping[str, Any]
) -> Iterator[None]:
    """Reuse one already-isolated capability snapshot during request preparation."""
    token = _ACTIVE_CAPABILITY_SNAPSHOT.set((model_id, capabilities))
    try:
        yield
    finally:
        _ACTIVE_CAPABILITY_SNAPSHOT.reset(token)


def get_model_capabilities(
    model_id: str, *, provider: str | None = None
) -> dict[str, Any]:
    """Return authoritative v2 capability data for one exact model ID."""
    return model_metadata(model_id, provider=provider)


# Catalogue tiers are shared with compatible gateways and can be refreshed
# independently of the integration. Constrain direct OpenAI at point of use.
_OPENAI_ULTRAFAST_MODELS = frozenset(
    {"gpt-6-astra", "gpt-6.1-sol", "gpt-6.2-astra", "gpt-6.2-sol"}
)


def service_tiers_for_api(
    model: str, api: str, metadata: Mapping[str, Any], *, direct_openai: bool
) -> list[str]:
    """Intersect advertised tiers with the provider's endpoint contract."""
    tiers = list(metadata.get("service_tiers", ()))
    if direct_openai and (
        api != API_MODE_RESPONSES or model not in _OPENAI_ULTRAFAST_MODELS
    ):
        return [tier for tier in tiers if tier != "ultrafast"]
    return tiers


def frontend_capabilities(
    model: str, metadata: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Send evaluated choices to the UI without browser-side provider rules."""
    metadata = metadata or model_metadata(model)
    result = compatibility_capabilities(model, metadata=metadata)
    result["openai_service_tiers"] = {
        api: service_tiers_for_api(model, api, metadata, direct_openai=True)
        for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS)
    }
    with model_capability_snapshot(model, metadata):
        result["auto_paths"] = {}
        for effort in (None, *metadata["reasoning"]["efforts"]):
            for functions in (False, True):
                for web_search in (False, True):
                    key = f"{effort if effort is not None else 'null'}:{int(functions)}:{int(web_search)}"
                    try:
                        result["auto_paths"][key] = select_api_path(
                            model, API_MODE_AUTO, functions, effort, web_search
                        )
                    except ModelCapabilityError:
                        result["auto_paths"][key] = None
    return result


def reasoning_efforts_for_api(model: str, api: str) -> list[str]:
    return list(_request_capabilities(model)["reasoning"]["by_api"][api]["efforts"])


def capability_allowed(
    model: str,
    tool: str,
    api: str,
    *,
    effort: str | None = None,
    service_tier: str | None = None,
    streaming: bool | None = None,
) -> bool:
    """Evaluate the catalog's bounded, explicit condition dimensions."""
    capabilities = _request_capabilities(model)
    if not capabilities["api"].get(api):
        return False
    if "tools" not in capabilities:
        if tool == "web_search":
            return api == API_MODE_RESPONSES and bool(
                capabilities.get("responses_web_search")
            )
        return function_calling_allowed(capabilities["function_calling"][api], effort)
    return evaluate_tool_rule(
        capabilities["tools"][tool][api],
        effort=effort,
        service_tier=service_tier,
        streaming=streaming,
    )


def validate_reasoning_effort(
    model: str, effort: str | None, api: str | None = None
) -> str | None:
    """Validate an exact model reasoning enum without family-name heuristics."""
    reasoning = _request_capabilities(model)["reasoning"]
    if not reasoning["supported"]:
        if effort is not None:
            raise ModelCapabilityError(
                f"{model} does not support reasoning_effort; omit the setting.",
                setting="reasoning_effort",
            )
        return None
    if effort is None:
        return None
    choices = (
        reasoning["efforts"] if api is None else reasoning["by_api"][api]["efforts"]
    )
    if effort not in choices:
        allowed = ", ".join(choices)
        raise ModelCapabilityError(
            f"Invalid reasoning_effort {effort!r} for {model}{' through ' + api if api else ''}; allowed: {allowed}.",
            setting="reasoning_effort",
        )
    return effort


def parameter_is_allowed(model: str, parameter: str, effort: str | None) -> bool:
    """Return whether temperature/top_p may be sent for this exact request."""
    if parameter not in {"temperature", "top_p"}:
        raise ModelCapabilityError(f"Unknown sampling parameter: {parameter}")
    capability = _request_capabilities(model)[parameter]
    support = capability["support"]
    if support == "always":
        return True
    if support == "conditional":
        return effort in (capability["allowed_reasoning_efforts"] or [])
    return False


def reasoning_effort_context(effort: str | None) -> str:
    """Describe a known effort, including the explicit setting 'none'."""
    return "" if effort is None else f" with reasoning effort '{effort}'"


def _web_search_capability_error(
    model: str, api: str, effort: str | None
) -> ModelCapabilityError:
    """Classify a Web Search failure by whether Advanced can repair it."""
    message = (
        f"{model} does not support Web Search through the Responses API"
        f"{reasoning_effort_context(effort)}."
    )
    if any(
        capability_allowed(model, "web_search", api, effort=choice)
        for choice in reasoning_efforts_for_api(model, api) or (None,)
    ):
        return ModelCapabilityError(
            f"{message} Choose a compatible reasoning effort or disable Web Search.",
            setting="web_search",
        )
    return APIPathError(
        f"{message} Disable Web Search or choose a compatible model.",
        setting="web_search",
    )


def validate_api_path(
    model: str,
    api: str,
    tools_required: bool = False,
    effort: str | None = None,
    web_search: bool = False,
) -> str:
    """Validate API and function-calling support for one selected path."""
    if api not in {API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS}:
        raise APIPathError(f"Unknown API path: {api}")
    capabilities = _request_capabilities(model)
    if not capabilities["api"][api]:
        raise APIPathError(f"{model} does not support {api}.")
    validate_reasoning_effort(model, effort, api)
    if tools_required and not capability_allowed(model, "function", api, effort=effort):
        route = "Responses" if api == API_MODE_RESPONSES else "Chat Completions"
        raise ModelCapabilityError(
            f"{model} does not support function/tool calling through the {route} API"
            f"{reasoning_effort_context(effort)}. Choose a compatible model or API.",
            setting="actions",
        )
    if web_search and not capability_allowed(model, "web_search", api, effort=effort):
        if api == API_MODE_CHAT_COMPLETIONS:
            raise APIPathError(
                "Web Search requires the Responses API. Select Responses API mode "
                "or use a model for which Auto resolves to Responses.",
                setting="web_search",
            )
        raise _web_search_capability_error(model, api, effort)
    return api


def select_api_path(
    model: str,
    configured_api: str,
    tools_required: bool = False,
    effort: str | None = None,
    web_search: bool = False,
) -> str:
    """Resolve Auto entirely from exact model capability metadata."""
    capabilities = _request_capabilities(model)
    if configured_api != API_MODE_AUTO:
        return validate_api_path(
            model, configured_api, tools_required, effort, web_search
        )

    def compatible(api: str, *, search: bool = web_search) -> bool:
        try:
            validate_api_path(model, api, tools_required, effort, search)
            return True
        except ModelCapabilityError:
            return False

    if tools_required:
        preferred = cast(str, capabilities["function_calling"]["preferred_api"])
        if compatible(preferred):
            return preferred
        for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS):
            if compatible(api):
                return api
        raise ModelCapabilityError(
            f"{model} has no supported API path for function/tool calling.",
            # Explain a Web Search conflict only if actions would otherwise work.
            setting="web_search"
            if web_search
            and any(
                compatible(api, search=False)
                for api in (API_MODE_RESPONSES, API_MODE_CHAT_COMPLETIONS)
            )
            else "actions",
        )

    # Unknown/custom models remain conservative and use Responses. Known models
    # may opt into a different no-tool Auto path through explicit catalog data;
    # otherwise preserve the longstanding Chat-first fallback.
    if capabilities["status"] == "unknown":
        preferred = API_MODE_RESPONSES
    else:
        preferred = (
            cast(str | None, capabilities.get("auto_api")) or API_MODE_CHAT_COMPLETIONS
        )
    if compatible(preferred):
        return preferred
    for api in (API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES):
        if compatible(api):
            return api
    if web_search:
        raise _web_search_capability_error(model, API_MODE_RESPONSES, effort)
    raise ModelCapabilityError(f"{model} has no supported conversational API path.")


def recommended_reasoning_effort(model: str) -> str | None:
    """Return the HA/application default, separately from the provider default."""
    capabilities = _request_capabilities(model)
    return cast(str | None, capabilities["recommended_profile"]["reasoning_effort"])


def normalize_output_token_limit(
    model: str, api: str, configured_limit: int | str | None
) -> tuple[str, int] | None:
    """Validate the model ceiling and return the modern path-specific field/value."""
    validate_api_path(model, api, False)
    if configured_limit is None or configured_limit == "":
        return None
    try:
        value = int(configured_limit)
    except (TypeError, ValueError) as err:
        raise OutputTokenLimitError("Output token limit must be an integer.") from err
    if value <= 0:
        raise OutputTokenLimitError("Output token limit must be greater than zero.")
    if api == API_MODE_RESPONSES and value < 16:
        raise OutputTokenLimitError("Responses output token limit must be at least 16.")
    capabilities = _request_capabilities(model)
    ceiling = capabilities["limits"]["max_output_tokens"]
    if value > ceiling:
        raise OutputTokenLimitError(
            f"Output token limit {value} exceeds {model}'s maximum of {ceiling}."
        )
    field = cast(str, capabilities["output_tokens"][api])
    if field == "max_tokens" and api != API_MODE_CHAT_COMPLETIONS:
        raise ModelCapabilityError(
            "Legacy max_tokens is only supported for Chat Completions."
        )
    return field, value


def sampling_value_is_configured(
    parameter: str, value: Any, legacy_default: Any
) -> bool:
    """Respect supplied sampling values, including former application defaults."""
    if parameter not in {"temperature", "top_p"}:
        raise ModelCapabilityError(f"Unknown sampling parameter: {parameter}")
    return value is not None
