"""Safe management of parent-entry provider credentials."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
import hmac
import logging
import secrets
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
    CONF_COMPATIBLE_REPLIES,
    CONF_CONNECTION_HEADERS_ONLY,
    CONF_CONVERSATION_HEADER,
    CONF_CUSTOM_HTTP_HEADERS,
    CONF_EXPLICIT_OPENAI_APIM,
    CONF_ORGANIZATION,
    CONF_SETUP_CHECK,
    CONF_SETUP_MODEL,
    CONF_SKIP_AUTHENTICATION,
    DEFAULT_API_PROVIDER,
    DEFAULT_SKIP_AUTHENTICATION,
    DOMAIN,
)
from .custom_headers import masks_api_key, require_visible_key
from .ha_schema import websocket_command as ha_websocket_command
from .helpers import (
    configured_api_provider,
    connection_options,
    get_authenticated_client,
    resolve_provider_endpoint,
)
from .operational_errors import log_handled_failure
from .provider_errors import (
    AuthenticationRejection,
    ConfigProviderFailure,
    classify_config_provider_error,
    clear_provider_authentication_rejection,
    current_authentication_rejection,
    forget_provider_authentication_rejection,
    provider_authentication_snapshot,
)

WS_UPDATE_API_KEY = f"{DOMAIN}/management/update_api_key"
PROVIDER_RESTORE_OWNERS = f"{DOMAIN}.provider_restore_owners"
PROVIDER_RESTORE_UNREADABLE = f"{DOMAIN}.provider_restore_unreadable"
_WS_SETUP = f"{DOMAIN}.provider_credentials_ws_setup"
# An admin can compare a connection revision, but cannot use the value as an
# offline key verifier. A panel left open across a restart must refresh too.
_REVISION_KEY = secrets.token_bytes(32)
_VALIDATION_MESSAGES: dict[ConfigProviderFailure, str] = {
    "invalid_auth": "The provider rejected the new API key.",
    "cannot_connect": "Could not connect to the configured provider while validating the new API key.",
    "provider_forbidden": "The provider refused access for the new API key or account permissions.",
    "provider_rate_limited": "The provider rate limit prevented validation of the new API key. Try again later.",
    "insufficient_quota": "The provider reported a quota or billing limit. Check the account balance and project spending limit.",
    "provider_unavailable": "The provider is temporarily unavailable, so the new API key could not be validated.",
    "provider_error": "The provider rejected the credential validation request.",
}


def provider_key_overridden(entry: ConfigEntry) -> bool:
    """Expose only whether the shared key editor can change authentication."""
    return masks_api_key(entry.data)


def provider_revision(entry: ConfigEntry) -> str:
    """Bind the key editor to the exact settings behind the displayed row."""
    data = entry.data
    fields = (
        entry.entry_id,
        data.get(CONF_API_PROVIDER),
        data.get(CONF_API_KEY),
        data.get(CONF_BASE_URL),
        data.get(CONF_ORGANIZATION),
        data.get(CONF_API_VERSION),
        data.get(CONF_SKIP_AUTHENTICATION),
        data.get(CONF_EXPLICIT_OPENAI_APIM),
        data.get(CONF_COMPATIBLE_REPLIES),
        data.get(CONF_CONNECTION_HEADERS_ONLY),
        data.get(CONF_CUSTOM_HTTP_HEADERS),
        data.get(CONF_CONVERSATION_HEADER),
    )
    return hmac.digest(_REVISION_KEY, repr(fields).encode(), "sha256").hex()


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
    if not isinstance(connection.get(CONF_COMPATIBLE_REPLIES, False), bool):
        raise HomeAssistantError("The compatible replies setting must be a boolean.")
    if not isinstance(connection.get(CONF_CONNECTION_HEADERS_ONLY, False), bool):
        raise HomeAssistantError("The connection headers setting must be a boolean.")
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


class ProviderChangeConflict(HomeAssistantError):
    """The reviewed connection or one of its dependants is no longer current."""


class ProviderAgentError(HomeAssistantError):
    """An existing assistant cannot be used with the candidate connection."""

    def __init__(self, title: str, err: HomeAssistantError) -> None:
        self.agent_title = title[:100]
        super().__init__(
            f"Provider change is incompatible with agent {self.agent_title}: {str(err)[:400]}"
        )


class ProviderCommitError(HomeAssistantError):
    """Home Assistant may already have applied the provider settings."""


def incompatible_provider_agent(
    title: str, err: HomeAssistantError
) -> HomeAssistantError:
    """Identify one incompatible agent in a bounded message."""
    return ProviderAgentError(title, err)


def require_provider_restore_complete(hass: HomeAssistant, entry_id: str) -> None:
    """Refuse provider requests while the shared connection is being recovered."""
    data = getattr(hass, "data", {})
    if entry_id in data.get(PROVIDER_RESTORE_OWNERS, {}) or entry_id in data.get(
        PROVIDER_RESTORE_UNREADABLE, {}
    ):
        raise ProviderChangeConflict(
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


def commit_provider_update(
    hass: HomeAssistant,
    entry: ConfigEntry,
    candidate: dict[str, Any],
    *,
    retry_unchanged: bool,
    observed_rejection: AuthenticationRejection | None,
) -> tuple[bool, bool]:
    """Apply a checked update and request a reload without yielding to another writer."""
    state_before = entry.state
    authentication = provider_authentication_snapshot(entry)
    if candidate != entry.data:
        candidate = dict(candidate)
        candidate.pop(CONF_SETUP_CHECK, None)
        if any(
            candidate.get(key) != entry.data.get(key)
            for key in (
                CONF_BASE_URL,
                CONF_API_PROVIDER,
                CONF_EXPLICIT_OPENAI_APIM,
                CONF_API_VERSION,
                CONF_ORGANIZATION,
            )
        ):
            candidate.pop(CONF_SETUP_MODEL, None)
    try:
        changed = hass.config_entries.async_update_entry(entry, data=candidate)
        if changed and authentication != provider_authentication_snapshot(entry):
            forget_provider_authentication_rejection(hass, entry)
        elif not candidate.get(CONF_SKIP_AUTHENTICATION, False):
            clear_provider_authentication_rejection(hass, entry, observed_rejection)
        reload_requested = request_provider_reload_after_update(
            hass, entry, state_before, changed=changed, retry_unchanged=retry_unchanged
        )
    except Exception as err:
        # HA may already have changed entry.data before a listener or reload fails.
        log_handled_failure(
            logging.getLogger(__name__), "Provider update could not be confirmed", err
        )
        raise ProviderCommitError(
            "Provider update could not be confirmed. Check the entry before retrying."
        ) from None
    return changed, reload_requested


def require_current_provider(
    hass: HomeAssistant, entry: ConfigEntry, entry_id: str, expected: Mapping[str, Any]
) -> None:
    """Reject detached entries and settings or restore changes during a flow."""
    require_provider_restore_complete(hass, entry_id)
    if (
        hass.config_entries.async_get_entry(entry_id) is not entry
        or entry.data != expected
    ):
        raise ProviderChangeConflict(
            "Provider settings changed while this configuration was being "
            "validated. No changes were saved by this operation. Try again."
        )
    if getattr(entry, "state", None) in (
        ConfigEntryState.SETUP_IN_PROGRESS,
        ConfigEntryState.UNLOAD_IN_PROGRESS,
    ):
        # There may be no update listener yet, or HA may already be removing
        # it. A writer here could leave the previous client active indefinitely.
        raise ProviderChangeConflict(
            "The provider is loading or unloading. Wait for it to finish and try again."
        )


class ProviderChange:
    """Bind the native review and change_config to the same parent and children."""

    def __init__(self, entry: ConfigEntry, entry_id: str) -> None:
        self.entry = entry
        self.entry_id = entry_id
        self.cancelled = False
        self.original = dict(entry.data)
        self.children = dict(getattr(entry, "subentries", {}))
        self.child_data = {
            key: dict(child.data) for key, child in self.children.items()
        }

    def require_current(self, hass: HomeAssistant) -> None:
        """Check ownership before sending a key and again before publication."""
        if self.cancelled:
            raise ProviderChangeConflict("Provider change cancelled")
        require_current_provider(hass, self.entry, self.entry_id, self.original)
        if dict(getattr(self.entry, "subentries", {})) != self.children or any(
            dict(child.data) != self.child_data[key]
            for key, child in self.children.items()
        ):
            raise ProviderChangeConflict(
                "Agent configuration changed during provider validation; retry with the latest settings"
            )

    async def async_apply(
        self,
        hass: HomeAssistant,
        candidate: dict[str, Any],
        *,
        authenticate: Callable[..., Awaitable[Any]],
        user_id: str | None,
    ) -> None:
        """Probe and validate the shared connection without rewriting assistants."""
        from .request_rules import async_get_request_rules

        self.require_current(hass)
        # Both Reconfigure and change_config must retire the original approval,
        # even if a later change returns to the same gateway.
        if candidate.get(CONF_BASE_URL) != self.original.get(CONF_BASE_URL):
            candidate.pop(CONF_CONVERSATION_HEADER, None)
        if validate_provider_connection(candidate) == "azure":
            candidate[CONF_API_PROVIDER] = "azure"
        skip = candidate.get(CONF_SKIP_AUTHENTICATION, False)
        rejection = current_authentication_rejection(hass, self.entry)
        await authenticate(
            hass=hass,
            api_key=candidate[CONF_API_KEY],
            base_url=candidate.get(CONF_BASE_URL),
            api_version=candidate.get(CONF_API_VERSION),
            organization=candidate.get(CONF_ORGANIZATION),
            skip_authentication=skip,
            api_provider=configured_api_provider(candidate),
            **connection_options(candidate),
        )
        self.require_current(hass)
        endpoint_changed = configured_api_provider(
            self.original
        ) != configured_api_provider(candidate) or any(
            self.original.get(key) != candidate.get(key)
            for key in (CONF_BASE_URL, CONF_API_VERSION)
        )
        rule_revisions = []
        for child_id, child in self.children.items():
            if child.subentry_type not in {"conversation", "ai_task_data"}:
                continue
            try:
                saved_rules = []
                if child.subentry_type == "conversation":
                    rules = await async_get_request_rules(hass, self.entry_id, child_id)
                    if endpoint_changed and not rules.routing_available:
                        raise HomeAssistantError(
                            "Repair Request Rules before changing the endpoint"
                        )
                    snapshot = rules.snapshot()
                    rule_revisions.append((rules, snapshot["revision"]))
                    saved_rules = snapshot["rules"]
                await async_validate_agent_provider_request(
                    hass,
                    child.subentry_type,
                    self.child_data[child_id],
                    candidate,
                    rules=saved_rules,
                    user_id=user_id,
                    discover_ha_tools=endpoint_changed,
                    previous_provider_data=self.original if endpoint_changed else None,
                )
            except HomeAssistantError as err:
                raise incompatible_provider_agent(child.title, err) from err
        # An unreadable first write can invalidate the rules manager while
        # leaving the same digest as the original empty configuration.
        if any(
            (endpoint_changed and not rules.routing_available)
            or rules.revision() != revision
            for rules, revision in rule_revisions
        ):
            raise ProviderChangeConflict(
                "Request Rules changed during provider validation; retry with the latest settings"
            )

        # No await between the last checks and HA's synchronous entry mutation.
        self.require_current(hass)
        commit_provider_update(
            hass,
            self.entry,
            candidate,
            retry_unchanged=not skip,
            observed_rejection=rejection,
        )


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

    original_data = dict(entry.data)
    require_current_provider(hass, entry, entry.entry_id, original_data)
    require_visible_key(original_data)
    candidate = dict(original_data)
    candidate[CONF_API_KEY] = api_key
    skip_authentication = bool(
        candidate.get(CONF_SKIP_AUTHENTICATION, DEFAULT_SKIP_AUTHENTICATION)
    )

    rejection = current_authentication_rejection(hass, entry)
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
            **connection_options(candidate),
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

    require_current_provider(hass, entry, entry.entry_id, original_data)

    changed, reload_requested = commit_provider_update(
        hass,
        entry,
        candidate,
        retry_unchanged=not skip_authentication,
        observed_rejection=rejection,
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
    if message.get("provider_revision") != provider_revision(entry):
        raise HomeAssistantError(
            "The provider settings may have changed. Refresh the page and check the connection before replacing the key."
        )
    result = await async_replace_api_key(hass, entry, message["api_key"])
    return {**result, "provider_revision": provider_revision(entry)}


@ha_websocket_command(
    {
        vol.Required("type"): WS_UPDATE_API_KEY,
        vol.Required("entry_id"): str,
        vol.Required("api_key"): str,
        # A stale frontend without a revision gets the actionable error above.
        vol.Optional("provider_revision"): str,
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
    except ProviderCommitError as err:
        connection.send_error(msg["id"], "eoai_mutation_uncertain", str(err))
        return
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
