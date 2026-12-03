"""Safe management of parent-entry provider credentials."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import logging
from typing import Any

from openai import OpenAIError
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_API_KEY
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import (
    API_PROVIDERS,
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_ORGANIZATION,
    CONF_SKIP_AUTHENTICATION,
    DEFAULT_API_PROVIDER,
    DEFAULT_SKIP_AUTHENTICATION,
    DOMAIN,
)
from .ha_schema import websocket_command as ha_websocket_command
from .helpers import (
    CONF_EXPLICIT_OPENAI_APIM,
    configured_api_provider,
    get_authenticated_client,
    resolve_provider_endpoint,
)
from .operational_errors import log_handled_failure
from .provider_errors import classify_config_provider_error

WS_UPDATE_API_KEY = f"{DOMAIN}/management/update_api_key"
PROVIDER_RESTORE_OWNERS = f"{DOMAIN}.provider_restore_owners"
PROVIDER_RESTORE_UNREADABLE = f"{DOMAIN}.provider_restore_unreadable"
_WS_SETUP = f"{DOMAIN}.provider_credentials_ws_setup"
_VALIDATION_MESSAGES = {
    "invalid_auth": "The provider rejected the new API key.",
    "cannot_connect": "Could not connect to the configured provider while validating the new API key.",
    "provider_forbidden": "The provider refused access for the new API key or account permissions.",
    "provider_rate_limited": "The provider rate limit prevented validation of the new API key. Try again later.",
    "provider_unavailable": "The provider is temporarily unavailable, so the new API key could not be validated.",
    "provider_error": "The provider rejected the credential validation request.",
}


def validate_provider_connection(connection: Any) -> str:
    """Validate persisted client settings locally and return the effective provider."""
    if not isinstance(connection, Mapping):
        raise HomeAssistantError("The provider connection must be an object.")
    api_key = connection.get(CONF_API_KEY)
    if not isinstance(api_key, str) or not api_key.strip():
        raise HomeAssistantError("Provider field api_key must be a non-empty string.")
    if not isinstance(connection.get(CONF_SKIP_AUTHENTICATION, False), bool):
        raise HomeAssistantError(
            "Provider field skip_authentication must be a boolean."
        )
    for field in (CONF_BASE_URL, CONF_API_VERSION, CONF_ORGANIZATION):
        if (value := connection.get(field)) is not None and not isinstance(value, str):
            raise HomeAssistantError(f"Provider field {field} must be a string.")

    provider = connection.get(CONF_API_PROVIDER)
    if provider is not None and provider not in (
        option["key"] for option in API_PROVIDERS
    ):
        raise HomeAssistantError(
            "Unsupported API provider (api_provider). Choose 'openai' or 'azure'."
        )
    if not isinstance(connection.get(CONF_EXPLICIT_OPENAI_APIM, False), bool):
        raise HomeAssistantError("The explicit OpenAI APIM choice must be a boolean.")
    return resolve_provider_endpoint(
        configured_api_provider(connection),
        connection.get(CONF_BASE_URL),
        connection.get(CONF_API_VERSION),
    )[0]


async def async_validate_agent_provider_request(
    hass: HomeAssistant,
    subentry_type: str,
    options: Mapping[str, Any],
    provider_data: Mapping[str, Any],
    *,
    rules: Sequence[Mapping[str, Any]] = (),
    user_id: str | None = None,
    discover_ha_tools: bool = True,
    previous_provider_data: Mapping[str, Any] | None = None,
) -> None:
    """Validate an affected assistant's defaults and enabled static routes."""
    from .request import (
        async_capacity_ha_snapshot,
        build_provider_request_snapshot,
        has_chat_completions_tool_limit,
    )
    from .request_rules import (
        validate_routed_request_options,
        validate_saved_model_routes,
    )

    if subentry_type == "ai_task_data":
        build_provider_request_snapshot(options, provider_data, tools_required=False)
        return

    ha_snapshot = (
        await async_capacity_ha_snapshot(hass, options, user_id)
        if discover_ha_tools
        else None
    )
    # The validating caller's HA catalogue cannot establish what every future
    # caller can use. A new cap must also fit eligible saved HA references.
    reserve_ha_tools = (
        previous_provider_data is not None
        and has_chat_completions_tool_limit(provider_data)
        and not has_chat_completions_tool_limit(previous_provider_data)
    )
    validate_routed_request_options(
        options,
        provider_data,
        ha_snapshot=ha_snapshot,
        reserve_ha_tools=reserve_ha_tools,
    )
    validate_saved_model_routes(
        rules,
        options,
        provider_data,
        ha_snapshot=ha_snapshot,
        reserve_ha_tools=reserve_ha_tools,
    )


def incompatible_provider_agent(
    title: str, err: HomeAssistantError
) -> HomeAssistantError:
    """Identify one incompatible agent in a bounded message."""
    return HomeAssistantError(
        f"Provider change is incompatible with agent {title[:100]}: {str(err)[:400]}"
    )


def require_provider_restore_complete(hass: HomeAssistant, entry_id: str) -> None:
    """Refuse provider requests while the shared connection is being recovered."""
    data = getattr(hass, "data", {})
    if entry_id in data.get(PROVIDER_RESTORE_OWNERS, {}) or entry_id in data.get(
        PROVIDER_RESTORE_UNREADABLE, {}
    ):
        raise HomeAssistantError(
            "The shared provider connection is unavailable until backup restore recovery completes."
        )


async def async_restore_private_provider_connection(
    hass: HomeAssistant,
    entry: Any,
    connection: dict[str, Any],
    expected_data: dict[str, Any],
    *,
    confirmed: bool,
) -> None:
    """Restore credentials as a standalone, confirmed shared connection update."""
    if not confirmed:
        raise HomeAssistantError(
            "Confirm restoring the provider connection shared by other agents"
        )
    if not isinstance(connection, dict) or not connection:
        raise HomeAssistantError("This private backup has no provider connection")
    if dict(entry.data) != expected_data:
        raise HomeAssistantError(
            "The provider connection changed after preview; import and preview again"
        )
    from .restore_recovery import async_persist_config_entries

    def matches(persisted: Any) -> bool:
        entries = persisted.get("entries") if isinstance(persisted, Mapping) else None
        return isinstance(entries, list) and any(
            isinstance(item, Mapping)
            and item.get("entry_id") == entry.entry_id
            and item.get("data") == connection
            for item in entries
        )

    state_before = entry.state
    changed = hass.config_entries.async_update_entry(entry, data=deepcopy(connection))
    await async_persist_config_entries(
        hass, matches, "Restored provider connection could not be durably verified"
    )
    request_provider_reload_after_update(
        hass, entry, state_before, changed=changed, retry_unchanged=True
    )


def _validation_error(error: OpenAIError) -> HomeAssistantError:
    """Return a bounded credential error that never includes provider response text."""
    category = classify_config_provider_error(error)
    message = _VALIDATION_MESSAGES.get(
        category, "The new API key could not be validated."
    )
    return HomeAssistantError(f"{message} The existing API key was not changed.")


def request_provider_reload_after_update(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    state_before: ConfigEntryState,
    *,
    changed: bool,
    retry_unchanged: bool,
) -> bool:
    """Share post-save recovery without duplicating the loaded update listener."""
    if entry.disabled_by is not None:
        return False
    if state_before is ConfigEntryState.LOADED:
        if changed:
            return True  # The normal update listener owns this reload.
        if not retry_unchanged:
            return False
    elif not state_before.recoverable:
        return False
    # Failed startup has no update listener. Successful validation of an unchanged
    # key can also repair provider-side access and warrants a fresh setup attempt.
    hass.config_entries.async_schedule_reload(entry.entry_id)
    return True


async def async_replace_api_key(
    hass: HomeAssistant,
    entry: ConfigEntry[Any],
    api_key: Any,
) -> dict[str, Any]:
    """Validate and replace only the parent config entry API key.

    Conversation and AI Task subentries share the parent entry's provider credentials.
    The candidate key is never written until validation succeeds, and it is never
    returned to the management client.
    """
    if not isinstance(api_key, str) or not api_key.strip():
        raise HomeAssistantError("Enter a new API key.")

    require_provider_restore_complete(hass, entry.entry_id)
    original_data = dict(entry.data)
    candidate = dict(original_data)
    candidate[CONF_API_KEY] = api_key
    skip_authentication = bool(
        candidate.get(CONF_SKIP_AUTHENTICATION, DEFAULT_SKIP_AUTHENTICATION)
    )

    validation_error = None
    try:
        await get_authenticated_client(
            hass=hass,
            api_key=api_key,
            base_url=candidate.get(CONF_BASE_URL),
            api_version=candidate.get(CONF_API_VERSION),
            organization=candidate.get(CONF_ORGANIZATION),
            skip_authentication=skip_authentication,
            api_provider=configured_api_provider(candidate),
        )
    except OpenAIError as err:
        log_handled_failure(
            logging.getLogger(__name__),
            f"API-key validation rejected entry={entry.entry_id} category={classify_config_provider_error(err)}; existing credential retained",
            err,
            level=logging.DEBUG,
        )
        validation_error = _validation_error(err)
    except Exception as err:
        log_handled_failure(
            logging.getLogger(__name__),
            f"API-key validation failed entry={entry.entry_id}; existing credential retained",
            err,
        )
        validation_error = HomeAssistantError(
            "The new API key could not be validated. The existing API key was not changed."
        )
    if validation_error is not None:
        raise validation_error from None

    if dict(entry.data) != original_data:
        raise HomeAssistantError(
            "Provider settings changed while the new API key was being validated. "
            "The API key was not changed by this operation. Try again."
        )

    state_before = entry.state
    changed = hass.config_entries.async_update_entry(entry, data=candidate)
    reload_requested = request_provider_reload_after_update(
        hass,
        entry,
        state_before,
        changed=changed,
        retry_unchanged=not skip_authentication,
    )

    return {
        "updated": changed,
        "validation_performed": not skip_authentication,
        "reload_requested": reload_requested,
        "provider": str(candidate.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER)),
    }


async def _async_update_api_key_command(
    hass: HomeAssistant, message: dict[str, Any]
) -> dict[str, Any]:
    """Resolve and update the exact parent integration entry."""
    entry = hass.config_entries.async_get_entry(message["entry_id"])
    if entry is None or entry.domain != DOMAIN:
        raise HomeAssistantError("Integration entry not found")
    return await async_replace_api_key(hass, entry, message["api_key"])


@ha_websocket_command(
    {
        vol.Required("type"): WS_UPDATE_API_KEY,
        vol.Required("entry_id"): str,
        vol.Required("api_key"): str,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_update_api_key(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Validate and rotate a parent provider credential for an administrator."""
    try:
        result = await _async_update_api_key_command(hass, msg)
    except (HomeAssistantError, RuntimeError, ValueError) as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    connection.send_result(msg["id"], result)


def setup_provider_credentials_websocket(hass: HomeAssistant) -> bool:
    """Register the narrow admin-only credential command exactly once."""
    if hass.data.get(_WS_SETUP):
        return False
    websocket_api.async_register_command(hass, websocket_update_api_key)
    hass.data[_WS_SETUP] = True
    return True
