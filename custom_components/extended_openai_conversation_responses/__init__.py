"""The Extended OpenAI Conversation (Responses) integration."""

from __future__ import annotations

from contextlib import suppress
import logging
from types import MappingProxyType
from typing import Any

from openai import AsyncClient
from openai._exceptions import OpenAIError

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.const import CONF_API_KEY, Platform
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.typing import ConfigType
from homeassistant.setup import async_when_setup

from .backup_transfer import setup_backup_transfer_websocket
from .const import (
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_CONTEXT_TRUNCATE_STRATEGY,
    CONF_CURRENT_DATETIME_ENABLED,
    CONF_CURRENT_DATETIME_TEMPLATE,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_CONTROLLABLE_AREAS,
    CONF_GUEST_CONTROLLABLE_DOMAINS,
    CONF_GUEST_CONTROLLABLE_ENTITIES,
    CONF_GUEST_CONTROLLABLE_LABELS,
    CONF_GUEST_KNOWLEDGE_ENABLED,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_READABLE_AREAS,
    CONF_GUEST_READABLE_DOMAINS,
    CONF_GUEST_READABLE_ENTITIES,
    CONF_GUEST_READABLE_LABELS,
    CONF_GUEST_SHARED_MEMORY_READ,
    CONF_GUEST_SHARED_MEMORY_WRITE,
    CONF_MEMORY_AUTO_CREATE,
    CONF_MEMORY_ENABLED,
    CONF_MEMORY_MODE,
    CONF_ORGANIZATION,
    CONF_PROMPT,
    CONF_SERVICE_TIER,
    CONF_SHARED_ARCHIVE_ENABLED,
    CONF_SHARED_MEMORY_MODE,
    CONF_SKIP_AUTHENTICATION,
    CONF_SPEECH_PROCESSING_ENABLED,
    CONF_SPEECH_REGEX_REPLACEMENTS,
    CONF_SPEECH_SKIP_STRUCK,
    CONF_SPEECH_STRIP_MARKDOWN,
    CONF_SPEECH_STRIP_URLS,
    CONF_USAGE_REQUEST_RETENTION_DAYS,
    CONF_USAGE_RUN_RETENTION_DAYS,
    CONF_VOICE_DEVICE_MAPPINGS,
    CONF_VOICE_SCOPE_POLICY,
    CONF_VOICE_UNMAPPED_POLICY,
    CONFIG_ENTRY_VERSION,
    DEFAULT_AI_TASK_NAME,
    DEFAULT_AI_TASK_OPTIONS,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CURRENT_DATETIME_TEMPLATE,
    DEFAULT_EXPOSED_ENTITIES_TEMPLATE,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_PROMPT,
    DEFAULT_SERVICE_TIER,
    DEFAULT_SHARED_ARCHIVE_ENABLED,
    DEFAULT_SHARED_MEMORY_MODE,
    DEFAULT_SKIP_AUTHENTICATION,
    DEFAULT_SPEECH_PROCESSING_ENABLED,
    DEFAULT_SPEECH_REGEX_REPLACEMENTS,
    DEFAULT_SPEECH_SKIP_STRUCK,
    DEFAULT_SPEECH_STRIP_MARKDOWN,
    DEFAULT_SPEECH_STRIP_URLS,
    DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
    DEFAULT_USAGE_RUN_RETENTION_DAYS,
    DEFAULT_VOICE_SCOPE_POLICY,
    DEFAULT_VOICE_UNMAPPED_POLICY,
    DOMAIN,
    LEGACY_CONTEXT_TRUNCATE_STRATEGY,
    LEGACY_DEFAULT_PROMPTS,
    MEMORY_MODE_AUTOMATIC,
    MEMORY_MODE_OFF,
)
from .debug import DebugOpenAIClientProxy
from .debug_ui import async_setup_debug_ui
from .delayed_tools import async_setup_delayed_tools
from .global_runtime import global_runtime_lock, initialize_global_runtime
from .ha_permissions import async_setup_ha_permissions
from .helpers import (
    ProviderEndpointError,
    api_provider_from_data,
    configured_api_provider,
    connection_options,
    entry_api_provider,
    get_authenticated_client,
    get_model_config,
    inherits_direct_openai_model,
    is_native_openai_connection,
    new_agent_options,
)
from .intercom_services import async_setup_intercom_services
from .live_subentry_updates import is_live_subentry_update, track_task_titles
from .management_function_repair import async_prewarm_persisted_config_projection
from .management_ui import async_setup_management_ui
from .memory import get_memory_mode
from .model_catalog_manager import (
    async_setup_model_catalog,
    async_start_model_catalog_refresh,
    async_stop_model_catalog_refresh,
)
from .model_lifecycle import async_validate_inherited_model, sync_entry_model_lifecycle
from .native_function_schema_migration import (
    migrate_legacy_stock_native_function_tools_yaml,
)
from .openai_compat import apply_openai_compatibility
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure
from .prompt_cache import PerformanceOpenAIClientProxy
from .provider_credentials import setup_provider_credentials_websocket
from .quiet_hours import (
    async_cancel_quiet_hours_restoration_retry,
    async_get_quiet_hours,
    async_restore_saved_quiet_hours,
)
from .restore_recovery import (
    RESTORE_RELOAD_PENDING,
    async_recover_pending_provider_restore,
    async_recover_pending_restores,
)
from .services import async_setup_services
from .template import async_setup_templates, async_unload_templates

_LOGGER = logging.getLogger(__name__)

_REQUEST_RULE_RUNTIMES = "extended_openai_conversation_responses.request_rule_runtimes"
_REQUEST_RULE_MANAGERS = "extended_openai_conversation_responses.request_rule_managers"

_PENDING_SETUP_ROLLBACK = f"{DOMAIN}.pending_setup_rollback"

PLATFORMS = [Platform.AI_TASK, Platform.CONVERSATION, Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type ExtendedOpenAIConfigEntry = ConfigEntry[PerformanceOpenAIClientProxy]


def _sole_conversation_agent(
    hass: HomeAssistant, entry: ConfigEntry
) -> ConfigSubentry | None:
    """Choose an agent only when the whole EOAI installation has exactly one."""
    agents = [
        (owner, subentry)
        for owner in hass.config_entries.async_entries(DOMAIN)
        for subentry in owner.subentries.values()
        if subentry.subentry_type == "conversation"
    ]
    if len(agents) != 1 or agents[0][0] is not entry:
        return None
    return agents[0][1]


async def _async_prewarm_sole_agent(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Prime optional Management state after setup, using current entry data."""
    if entry.state is not ConfigEntryState.LOADED:
        return
    subentry = _sole_conversation_agent(hass, entry)
    if subentry is None:
        return
    try:
        await async_prewarm_persisted_config_projection(hass, entry, subentry)
    except Exception:
        # The normal Management read remains authoritative on a warm failure.
        return


def _schedule_sole_agent_prewarm(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if _sole_conversation_agent(hass, entry) is None:
        return

    removed = False

    def remove_once() -> None:
        nonlocal removed
        if not removed:
            removed = True
            remove_listener()

    def on_state_change() -> None:
        if entry.state is not ConfigEntryState.LOADED:
            return
        remove_once()
        warm = _async_prewarm_sole_agent(hass, entry)
        try:
            _ = entry.async_create_background_task(
                hass, warm, "EOAI single-agent Management prewarm", eager_start=False
            )
        except Exception:
            warm.close()

    remove_listener = entry.async_on_state_change(on_state_change)
    entry.async_on_unload(remove_once)
    on_state_change()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Extended OpenAI Conversation (Responses)."""
    initialize_global_runtime(hass)
    has_enabled_entries = bool(
        hass.config_entries.async_entries(
            DOMAIN, include_ignore=False, include_disabled=False
        )
    )
    if not has_enabled_entries:
        await async_restore_saved_quiet_hours(hass)
    try:
        await async_setup_model_catalog(hass)
        await _async_setup_integration(hass, config)
    except BaseException:
        if has_enabled_entries:
            await async_restore_saved_quiet_hours(hass)
        raise
    if has_enabled_entries:
        # Core fires component_loaded after its config-entry setup attempts.
        # An active owner takes over the saved effects through reconciliation.
        async def restore_if_unowned(hass: HomeAssistant, _component: str) -> None:
            await async_restore_saved_quiet_hours(hass)

        async_when_setup(hass, DOMAIN, restore_if_unowned)
    return True


async def _async_setup_integration(hass: HomeAssistant, config: ConfigType) -> None:
    """Initialize integration-wide dependencies and public entry points."""
    apply_openai_compatibility()
    await async_migrate_integration(hass, settle_provider_restores=True)
    from .agent_deletion import async_reconcile_with_retry, async_setup_agent_deletion
    from .migration_repairs import setup_legacy_issue_cleanup

    setup_legacy_issue_cleanup(hass)
    async_setup_agent_deletion(hass)
    await async_reconcile_with_retry(hass)
    await async_setup_delayed_tools(hass)
    # Resolve any interrupted cross-store restore before conversation agents load.
    await async_recover_pending_restores(hass)
    if hass.config_entries.async_entries(DOMAIN):
        from .conversation_archive import async_start_archive_retention

        async_start_archive_retention(hass)
    await async_setup_ha_permissions(hass)
    from .guest_mode import async_setup_guest_entity_renames
    from .recorder_state_history import async_setup_recorder_pauses

    async_setup_guest_entity_renames(hass)
    await async_setup_recorder_pauses(hass)
    await async_setup_services(hass, config)
    await async_setup_intercom_services(hass)
    # Register narrow admin-only commands separately from the broad management
    # command before exposing the management panel.
    setup_provider_credentials_websocket(hass)
    from .transfer_staging import async_get_transfer_staging

    try:
        await async_get_transfer_staging(hass)
    except OSError as err:
        _LOGGER.warning(
            "Unable to prepare backup staging (%s). "
            "Backup transfers will retry when requested",
            type(err).__name__,
        )
    setup_backup_transfer_websocket(hass)
    # Request Debug loads lazily from Management; register its asset routes
    # before exposing the panel itself.
    for name, setup_ui in (
        ("Request Debug", async_setup_debug_ui),
        ("Management", async_setup_management_ui),
    ):
        try:
            await setup_ui(hass)
        except Exception as err:
            log_handled_failure(
                _LOGGER,
                f"Unable to set up {name}. Check for an incomplete frontend update. "
                "Finish installing Extended OpenAI and restart Home Assistant. "
                "Reinstall if the bundled frontend files are missing or invalid.",
                err,
            )


def _wrap_provider_client(
    client: AsyncClient,
    entry: ExtendedOpenAIConfigEntry,
    authentication: tuple[str, str],
) -> PerformanceOpenAIClientProxy:
    """Use the same provider instrumentation on initial setup and restore."""
    return PerformanceOpenAIClientProxy(
        DebugOpenAIClientProxy(client, authentication_snapshot=authentication),
        direct_openai=is_native_openai_connection(entry.data, client=client),
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ExtendedOpenAIConfigEntry
) -> bool:
    """Set up Extended OpenAI Conversation (Responses) from a config entry."""

    from .agent_deletion import KNOWN_AGENTS, async_reconcile_with_retry
    from .conversation_archive import async_start_archive_retention
    from .provider_errors import (
        clear_provider_authentication_rejection,
        current_authentication_rejection,
        forget_superseded_rejection,
        provider_authentication_snapshot,
    )
    from .usage import async_retry_unused_volatile_usage

    pending_rollback = hass.data.setdefault(_PENDING_SETUP_ROLLBACK, set())
    if entry.entry_id in pending_rollback and not await async_settle_owned_operation(
        _async_finish_setup_rollback(hass, entry)
    ):
        raise ConfigEntryNotReady("Previous setup could not unload its platforms")

    initialize_global_runtime(hass)
    async_start_archive_retention(hass)
    async_start_model_catalog_refresh(hass)
    # Re-enable can follow subentry deletion while the parent was unloaded.
    # Cleanup must not depend on successful provider authentication.
    await async_reconcile_with_retry(hass, entry)
    # The integration-wide recovery pass runs on cold setup. A reload must
    # settle its own shared transaction before clients or entities initialize.
    recovery_error = None
    try:
        await async_recover_pending_provider_restore(hass, entry)
    except Exception as err:
        log_handled_failure(_LOGGER, "Shared provider restore recovery is pending", err)
        recovery_error = ConfigEntryNotReady(
            "Shared provider restore recovery is pending"
        )
    if recovery_error is not None:
        raise recovery_error from None

    forget_superseded_rejection(hass, entry)
    authentication_snapshot = provider_authentication_snapshot(entry)
    skip_authentication = entry.data.get(
        CONF_SKIP_AUTHENTICATION, DEFAULT_SKIP_AUTHENTICATION
    )
    options = connection_options(entry.data)
    rejection = current_authentication_rejection(hass, entry)
    if rejection is not None and not skip_authentication:
        options["on_probe_success"] = lambda: clear_provider_authentication_rejection(
            hass, entry, rejection
        )
    setup_error: (
        ConfigEntryAuthFailed | ConfigEntryError | ConfigEntryNotReady | None
    ) = None
    try:
        client = await get_authenticated_client(
            hass=hass,
            api_key=entry.data[CONF_API_KEY],
            base_url=entry.data.get(CONF_BASE_URL),
            api_version=entry.data.get(CONF_API_VERSION),
            organization=entry.data.get(CONF_ORGANIZATION),
            skip_authentication=skip_authentication,
            api_provider=configured_api_provider(entry.data),
            allow_transient_probe_failure=True,
            **options,
        )
    except ProviderEndpointError as err:
        setup_error = ConfigEntryError(str(err))
    except OpenAIError as err:
        from .provider_errors import (
            classify_config_provider_error,
            log_provider_failure,
            provider_log_remediation,
        )

        if classify_config_provider_error(err) == "invalid_auth":
            from .custom_headers import masks_api_key
            from .provider_errors import request_reauthentication

            if masks_api_key(entry.data):
                if authentication_snapshot == provider_authentication_snapshot(entry):
                    request_reauthentication(hass, entry, err)
                setup_error = ConfigEntryError(
                    "Provider authentication failed. Check Configure → Custom HTTP headers."
                )
            else:
                setup_error = ConfigEntryAuthFailed(
                    "API credentials are invalid or expired"
                )
        else:
            log_provider_failure(
                _LOGGER,
                "Provider setup failed",
                err,
            )
            setup_error = ConfigEntryNotReady(provider_log_remediation(err))
    if setup_error is not None:
        raise setup_error from None

    hass.data.setdefault(KNOWN_AGENTS, {}).setdefault(entry.entry_id, set()).update(
        entry.subentries
    )

    await async_retry_unused_volatile_usage(hass, entry.entry_id)
    entry.runtime_data = _wrap_provider_client(client, entry, authentication_snapshot)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        sync_entry_model_lifecycle(hass, entry)
        from .migration_repairs import watch_references

        watch_references(hass, entry)
        await async_setup_templates(hass, entry.entry_id)
        listener = (
            track_task_titles(entry, update_listener)
            if isinstance(entry, ConfigEntry)
            else update_listener
        )
        entry.async_on_unload(entry.add_update_listener(listener))
        await _async_activate_global_effects(hass, entry.entry_id)
    except BaseException:
        pending_rollback.add(entry.entry_id)
        try:
            unloaded = await async_settle_owned_operation(
                _async_finish_setup_rollback(hass, entry)
            )
            if not unloaded:
                _LOGGER.error("Setup rollback left one or more EOAI platforms loaded")
        except Exception:
            _LOGGER.exception("Unable to complete EOAI setup rollback")
        raise
    with suppress(Exception):
        # Optional cache preparation must never affect integration setup.
        _schedule_sole_agent_prewarm(hass, entry)
    hass.data.get(RESTORE_RELOAD_PENDING, set()).discard(entry.entry_id)
    return True


async def _async_finish_setup_rollback(
    hass: HomeAssistant, entry: ExtendedOpenAIConfigEntry
) -> bool:
    """Release failed setup owners only after all forwarded platforms unload."""
    if not await async_unload_entry(hass, entry):
        return False
    del entry.runtime_data
    hass.data[_PENDING_SETUP_ROLLBACK].discard(entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload OpenAI and discard transient per-conversation routing state."""
    platforms = [
        platform
        for platform in entity_platform.async_get_platforms(hass, DOMAIN)
        if platform.config_entry is entry
    ]
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unloaded:
        return False
    from .repeat_protection import forget

    forget(hass, entry.entry_id)
    # Core's reset returns early for an already-empty platform, before stopping
    # its poller, and destroy then removes it from the platform registry. Retire
    # only this successfully unloaded generation, using its captured owners.
    for platform in platforms:
        platform.async_unsub_polling()

    # Platforms have unloaded. Cancellation must not abandon a retired manager
    # in the cache or allow its pending write to race a replacement generation.
    async def retire_all_owners() -> None:
        try:
            await _async_release_global_effects(hass, entry.entry_id)
        finally:
            await _async_retire_runtime_owners(hass, entry)

    async def restore_after_unload() -> None:
        # HA holds this lock across both halves of a reload, including
        # reloads initiated by Core rather than by this integration.
        async with entry.setup_lock:
            pass
        await async_restore_saved_quiet_hours(hass)

    try:
        await async_settle_owned_operation(retire_all_owners())
    finally:
        if (
            isinstance(entry, ConfigEntry)
            and not initialize_global_runtime(hass)
            and not hass.is_stopping
            and hass.state is not CoreState.stopped
        ):
            # Home Assistant must drain this one-shot recovery after unload.
            _ = hass.async_create_task(
                restore_after_unload(), name="EOAI Quiet Hours recovery after unload"
            )
    return True


async def _async_retire_runtime_owners(hass: HomeAssistant, entry: ConfigEntry) -> None:
    from .agent_maintenance import get_agent_maintenance_gate

    hass_data = getattr(hass, "data", None)
    subentries = getattr(entry, "subentries", None)
    if isinstance(hass_data, dict) and subentries is not None:
        from .management_function_repair import discard_persisted_config_projection

        runtimes = hass_data.get(_REQUEST_RULE_RUNTIMES, {})
        managers = hass_data.get(_REQUEST_RULE_MANAGERS, {})
        owners = [
            (
                key := (entry.entry_id, subentry.subentry_id),
                managers.get(key),
                runtimes.get(key),
                subentry,
            )
            for subentry in subentries.values()
        ]
        for key, manager, runtime, subentry in owners:
            # Existing restore/rollback owns its participant until the
            # exclusive lease settles. This does not upgrade a caller's
            # ordinary shared lease, as a native reload action may hold one.
            await get_agent_maintenance_gate(hass, *key).async_wait_idle()
            if manager is not None:
                try:
                    # Fence delayed validation and drain physical writes before
                    # a replacement Store/manager can publish the next generation.
                    await manager.async_retire()
                finally:
                    if managers.get(key) is manager:
                        managers.pop(key)
            if runtime is not None and runtimes.get(key) is runtime:
                runtimes.pop(key)
            discard_persisted_config_projection(subentry)
    await async_unload_templates(hass, entry.entry_id)


async def _async_suspend_global_effects(hass: HomeAssistant) -> None:
    """Retire volatile work; managers retain their durable recovery/settings stores."""
    from .intercom import DATA_KEY

    try:
        await _async_suspend_quiet_hours(hass)
    finally:
        broadcast = hass.data.get(DATA_KEY)
        if broadcast is not None:
            try:
                # Pending announcements do not survive the last-entry reload.
                await broadcast.async_shutdown()
            finally:
                hass.data.pop(DATA_KEY, None)


async def _async_suspend_quiet_hours(
    hass: HomeAssistant, *, restore: bool = False
) -> bool:
    domain_data = hass.data.get(DOMAIN, {})
    quiet = domain_data.get("quiet_hours_manager")
    if quiet is None:
        return False
    try:
        if restore:
            await quiet.async_shutdown()
        else:
            await quiet.async_suspend()
    except Exception as err:
        log_handled_failure(_LOGGER, "Quiet Hours shutdown deferred", err)
    finally:
        if domain_data.get("quiet_hours_manager") is quiet:
            domain_data.pop("quiet_hours_manager")
    return True


async def _async_activate_global_effects(hass: HomeAssistant, entry_id: str) -> None:
    async with global_runtime_lock(hass):
        owners = initialize_global_runtime(hass)
        owners.add(entry_id)
        async_cancel_quiet_hours_restoration_retry(hass)
        hass.data.pop(f"{DOMAIN}.removed", None)
        try:
            try:
                await async_get_quiet_hours(hass)
            except Exception as err:
                log_handled_failure(_LOGGER, "Quiet Hours initialization deferred", err)
            await async_setup_intercom_services(hass)
        except BaseException:
            owners.discard(entry_id)
            if not owners:
                await async_settle_owned_operation(_async_suspend_global_effects(hass))
            raise


async def _async_release_global_effects(hass: HomeAssistant, entry_id: str) -> None:
    async with global_runtime_lock(hass):
        owners = initialize_global_runtime(hass)
        owners.discard(entry_id)
        if not owners:
            await _async_suspend_global_effects(hass)


async def update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle options update."""
    from .agent_deletion import async_reconcile_with_retry

    sync_entry_model_lifecycle(hass, entry)
    from .migration_repairs import review_references

    review_references(hass, entry)
    if is_live_subentry_update():
        # Live management writes replace subentry.data in place. Conversation,
        # AI Task and sensor runtimes already consume that live object, while each
        # request boundary reconciles optional managers. Reloading here needlessly
        # reauthenticates the provider and rebuilds every platform.
        await async_reconcile_with_retry(hass, entry)
        return

    async def reload_and_cleanup() -> None:
        await hass.config_entries.async_reload(entry.entry_id)
        await async_reconcile_with_retry(hass, entry)

    # A reload outlives the entry being replaced. Keep it tracked by HA rather
    # than that unloading entry, including its normal eager dispatch behavior.
    await async_settle_owned_operation(
        hass.async_create_task(reload_and_cleanup(), name="EOAI reload and cleanup")
    )


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Erase private agent data and stop global effects after the final removal."""
    from .agent_deletion import async_delete_entry_data
    from .migration_repairs import clear_reviews
    from .provider_errors import forget_provider_authentication_rejection

    clear_reviews(hass, entry)
    try:
        await async_delete_entry_data(hass, entry)
    finally:
        forget_provider_authentication_rejection(hass, entry)
        if not hass.config_entries.async_entries(DOMAIN):
            await _async_remove_global_effects(hass)


async def _async_remove_global_effects(hass: HomeAssistant) -> None:
    """Release integration-global effects even when private erasure must retry."""
    from .conversation_archive import async_stop_archive_retention
    from .intercom import DATA_KEY
    from .intercom_services import SERVICE_BROADCAST
    from .quiet_hours import (
        SERVICE_DISABLE_QUIET_HOURS,
        SERVICE_ENABLE_QUIET_HOURS,
        async_remove_quiet_hours_entity,
    )

    hass.data[f"{DOMAIN}.removed"] = True
    async_stop_archive_retention(hass)
    async_stop_model_catalog_refresh(hass)
    try:
        async_cancel_quiet_hours_restoration_retry(hass)
        async with global_runtime_lock(hass):
            restored = await _async_suspend_quiet_hours(hass, restore=True)
        if not restored:
            await async_restore_saved_quiet_hours(hass, final=True)
    finally:
        try:
            intercom = hass.data.get(DATA_KEY)
            if intercom is not None:
                try:
                    await intercom.async_shutdown()
                finally:
                    hass.data.pop(DATA_KEY, None)
        finally:
            async_remove_quiet_hours_entity(hass)
            for service in (
                SERVICE_BROADCAST,
                SERVICE_ENABLE_QUIET_HOURS,
                SERVICE_DISABLE_QUIET_HOURS,
            ):
                hass.services.async_remove(DOMAIN, service)


def _migrate_saved_default_prompt(data: dict[str, Any]) -> bool:
    """Advance only exact historical stock prompts; preserve every custom prompt."""
    if data.get(CONF_PROMPT) not in LEGACY_DEFAULT_PROMPTS:
        return False
    data[CONF_PROMPT] = DEFAULT_PROMPT
    return True


def _migrate_saved_service_tier(
    data: dict[str, Any], provider: str | None = None
) -> bool:
    """Repair known historical stock or unused processing tiers.

    Releases through 6.7.0 persisted this pair on agent creation. The current
    catalogue rejects Flex for that model, including on configuration reads.
    Keep this compatibility repair separate from strict validation of new edits.
    """
    model = data.get("azure_model") or data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
    from .agent_config import legacy_processing_tier_was_omitted

    if (
        not data.get("azure_model")
        and legacy_processing_tier_was_omitted(model)
        and data.get(CONF_SERVICE_TIER) in ("auto", "flex", "priority")
        and data[CONF_SERVICE_TIER]
        not in get_model_config(model, provider=provider).get(
            "service_tier_options", []
        )
    ):
        data.pop(CONF_SERVICE_TIER)
        _LOGGER.warning(
            "Removing a legacy processing tier previously ignored for %s", model
        )
        return True
    if (
        model != "gpt-5-mini"
        or data.get(CONF_SERVICE_TIER) != "flex"
        or "flex" in get_model_config(model).get("service_tier_options", [])
    ):
        return False
    data[CONF_SERVICE_TIER] = DEFAULT_SERVICE_TIER
    _LOGGER.warning(
        "Migrating saved gpt-5-mini processing tier from historical Flex default to %s",
        DEFAULT_SERVICE_TIER,
    )
    return True


def _migrate_saved_native_function_schemas(data: dict[str, Any]) -> bool:
    """Persist exact-stock native schema upgrades in one agent data mapping."""
    migrated_yaml, changed = migrate_legacy_stock_native_function_tools_yaml(
        data.get(CONF_FUNCTION_TOOLS)
    )
    if changed:
        data[CONF_FUNCTION_TOOLS] = migrated_yaml
    return changed


def _migrate_saved_agent_defaults(
    data: dict[str, Any], subentry_type: str, provider: str | None = None
) -> bool:
    """Repair shared model defaults without adding conversation fields to tasks."""
    changed = _migrate_saved_service_tier(data, provider)
    if subentry_type == "conversation":
        changed = _migrate_saved_native_function_schemas(data) or changed
        changed = _migrate_saved_default_prompt(data) or changed
    return changed


def _normalize_inferred_provider(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if (
        entry.data.get(CONF_API_PROVIDER) != "azure"
        and api_provider_from_data(entry.data) == "azure"
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_API_PROVIDER: "azure"}
        )


async def async_migrate_integration(
    hass: HomeAssistant, *, settle_provider_restores: bool = False
) -> None:
    """Migrate entry structure and historical stock configuration defaults."""

    entries = sorted(
        (
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.version <= CONFIG_ENTRY_VERSION
        ),
        key=lambda e: e.disabled_by is not None,
    )

    ready = []
    for entry in entries:
        if (
            settle_provider_restores
            and api_provider_from_data(entry.data) == "azure"
            and entry.data.get(CONF_API_PROVIDER) != "azure"
        ):
            try:
                # The exact provider generation in the journal predates startup
                # normalization. Discover deleted owners before changing it too.
                await async_recover_pending_provider_restore(hass, entry)
            except Exception as err:
                log_handled_failure(
                    _LOGGER,
                    "Provider normalization deferred pending restore recovery",
                    err,
                )
                continue
        _normalize_inferred_provider(hass, entry)
        ready.append(entry)

    for entry in ready:
        legacy = entry.version < CONFIG_ENTRY_VERSION
        if legacy:
            _LOGGER.warning(
                "Migrating Extended OpenAI Conversation (Responses) config entry %s from version %s to version %s",
                entry.entry_id,
                entry.version,
                CONFIG_ENTRY_VERSION,
            )
        if entry.version == 1:
            existing_types = {
                subentry.subentry_type for subentry in entry.subentries.values()
            }
            if "conversation" not in existing_types:
                conversation_subentry = ConfigSubentry(
                    data=entry.options,
                    subentry_type="conversation",
                    title=entry.title,
                    unique_id=None,
                )
                hass.config_entries.async_add_subentry(entry, conversation_subentry)
            if "ai_task_data" not in existing_types:
                ai_task_subentry = ConfigSubentry(
                    data=MappingProxyType(
                        new_agent_options(DEFAULT_AI_TASK_OPTIONS, entry.data)
                    ),
                    subentry_type="ai_task_data",
                    title=DEFAULT_AI_TASK_NAME,
                    unique_id=None,
                )
                hass.config_entries.async_add_subentry(entry, ai_task_subentry)
            hass.config_entries.async_update_entry(
                entry, title=entry.title, options={}, version=2
            )

        complete = True
        for subentry in tuple(entry.subentries.values()):
            if subentry.subentry_type not in {"conversation", "ai_task_data"}:
                continue
            try:
                complete = (
                    await _async_migrate_saved_assistant(
                        hass, entry, subentry, legacy=legacy
                    )
                    and complete
                )
            except Exception as err:
                complete = False
                log_handled_failure(
                    _LOGGER,
                    f"Assistant configuration migration deferred entry={entry.entry_id} assistant={subentry.subentry_id}",
                    err,
                )
        if (
            legacy
            and complete
            and any(
                current is entry
                for current in hass.config_entries.async_entries(DOMAIN)
            )
        ):
            hass.config_entries.async_update_entry(entry, version=CONFIG_ENTRY_VERSION)


async def _async_migrate_saved_assistant(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, *, legacy: bool
) -> bool:
    """Migrate one assistant and preserve any concurrent edit."""
    provider_data = entry.data
    source = subentry.data
    data = dict(source)
    kind = subentry.subentry_type
    provider = entry_api_provider(entry)

    def migrate() -> tuple[bool, str | None]:
        from .request import select_inherited_openai_replacement

        changed = _migrate_saved_agent_defaults(data, kind, provider)
        model = (
            select_inherited_openai_replacement(data, provider_data, kind)
            if inherits_direct_openai_model(data, provider_data)
            else None
        )
        return changed, model

    changed, model = await async_validate_inherited_model(hass, migrate)
    if model is not None and kind == "conversation":
        from .request_rules import (
            async_read_committed_request_rules,
            incompatible_inherited_model_rule,
        )

        rules = await async_read_committed_request_rules(
            hass, entry.entry_id, subentry.subentry_id
        )
        rule = await async_validate_inherited_model(
            hass,
            incompatible_inherited_model_rule,
            rules,
            data,
            {**data, CONF_CHAT_MODEL: model},
            provider_data,
        )
        if rule is not None:
            _LOGGER.warning(
                "Assistant model upgrade to %s deferred for %s/%s. "
                "Review Request Rule %s (%s) before upgrading",
                model,
                entry.entry_id,
                subentry.subentry_id,
                rule.get("name"),
                rule.get("id"),
            )
            model = None
    if (
        entry.data is not provider_data
        or subentry.data is not source
        or not any(current is subentry for current in entry.subentries.values())
        or not any(
            current is entry for current in hass.config_entries.async_entries(DOMAIN)
        )
    ):
        return False
    if model is not None:
        data[CONF_CHAT_MODEL] = model
        changed = True
    if legacy and subentry.subentry_type == "conversation":
        _migrate_legacy_conversation_fields(data)
        changed = True
    if changed:
        hass.config_entries.async_update_subentry(entry, subentry, data=data)
    return True


def _migrate_legacy_conversation_fields(data: dict[str, Any]) -> None:
    mode = get_memory_mode(data)
    data[CONF_MEMORY_MODE] = mode
    data[CONF_MEMORY_ENABLED] = mode != MEMORY_MODE_OFF
    data[CONF_MEMORY_AUTO_CREATE] = mode == MEMORY_MODE_AUTOMATIC
    data.setdefault(
        CONF_CONTEXT_TRUNCATE_STRATEGY,
        LEGACY_CONTEXT_TRUNCATE_STRATEGY,
    )
    data.setdefault(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
    data.setdefault(CONF_ARCHIVE_RETENTION_DAYS, DEFAULT_ARCHIVE_RETENTION_DAYS)
    data.setdefault(
        CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
        DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    )
    data.setdefault(CONF_SHARED_ARCHIVE_ENABLED, DEFAULT_SHARED_ARCHIVE_ENABLED)
    data.setdefault(
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
        DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    )
    data.setdefault(CONF_VOICE_SCOPE_POLICY, DEFAULT_VOICE_SCOPE_POLICY)
    data.setdefault(CONF_VOICE_UNMAPPED_POLICY, DEFAULT_VOICE_UNMAPPED_POLICY)
    data.setdefault(CONF_VOICE_DEVICE_MAPPINGS, {})
    data.setdefault(CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE)
    data.setdefault(
        CONF_USAGE_REQUEST_RETENTION_DAYS,
        DEFAULT_USAGE_REQUEST_RETENTION_DAYS,
    )
    data.setdefault(
        CONF_USAGE_RUN_RETENTION_DAYS,
        DEFAULT_USAGE_RUN_RETENTION_DAYS,
    )
    data.setdefault(
        CONF_SPEECH_PROCESSING_ENABLED,
        DEFAULT_SPEECH_PROCESSING_ENABLED,
    )
    data.setdefault(CONF_SPEECH_SKIP_STRUCK, DEFAULT_SPEECH_SKIP_STRUCK)
    data.setdefault(CONF_SPEECH_STRIP_MARKDOWN, DEFAULT_SPEECH_STRIP_MARKDOWN)
    data.setdefault(CONF_SPEECH_STRIP_URLS, DEFAULT_SPEECH_STRIP_URLS)
    data.setdefault(
        CONF_SPEECH_REGEX_REPLACEMENTS,
        list(DEFAULT_SPEECH_REGEX_REPLACEMENTS),
    )
    data.setdefault(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS))
    data.setdefault(CONF_GUEST_MODE_ENABLED, False)
    data.setdefault(CONF_GUEST_SHARED_MEMORY_READ, False)
    data.setdefault(CONF_GUEST_SHARED_MEMORY_WRITE, False)
    data.setdefault(CONF_GUEST_KNOWLEDGE_ENABLED, False)
    for guest_selector in (
        CONF_GUEST_READABLE_ENTITIES,
        CONF_GUEST_CONTROLLABLE_ENTITIES,
        CONF_GUEST_READABLE_DOMAINS,
        CONF_GUEST_CONTROLLABLE_DOMAINS,
        CONF_GUEST_READABLE_AREAS,
        CONF_GUEST_CONTROLLABLE_AREAS,
        CONF_GUEST_READABLE_LABELS,
        CONF_GUEST_CONTROLLABLE_LABELS,
    ):
        data.setdefault(guest_selector, [])
    data.setdefault(CONF_CURRENT_DATETIME_ENABLED, False)
    data.setdefault(CONF_CURRENT_DATETIME_TEMPLATE, DEFAULT_CURRENT_DATETIME_TEMPLATE)
    data.setdefault(CONF_EXPOSED_ENTITIES_ENABLED, False)
    data.setdefault(CONF_EXPOSED_ENTITIES_TEMPLATE, DEFAULT_EXPOSED_ENTITIES_TEMPLATE)
