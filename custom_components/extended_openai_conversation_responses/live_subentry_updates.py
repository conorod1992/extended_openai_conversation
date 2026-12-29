"""Mark subentry writes that the live agent can consume without a reload."""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Mapping,
)
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import (
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_CONTEXT_THRESHOLD,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONF_GUEST_MODE_ENABLED,
    CONF_GUEST_POLICY_VERSION,
    CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
    CONF_GUEST_WEB_SEARCH,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    CONF_MAX_TOKENS,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_PROVIDER_TIMEOUT,
    CONF_READ_ONLY,
    CONF_REPEAT_LAST_RESPONSE,
    CONF_SATELLITE_PROVIDER_TIMEOUT,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    DOMAIN,
    USAGE_RETENTION_FIELDS,
)
from .read_only import read_only_enabled, require_read_only_preserved
from .shortcut_policy import SHORTCUT_CONFIG_FIELDS

# These values are read from subentry.data at each provider request boundary.
# Expand only after covering any setup-owned effects for the additional fields.
_LIVE_REQUEST_FIELDS = (
    frozenset(
        {
            CONF_MAX_TOKENS,
            CONF_PROVIDER_TIMEOUT,
            CONF_SATELLITE_PROVIDER_TIMEOUT,
            CONF_TEMPERATURE,
            CONF_TOP_P,
        }
    )
    | SHORTCUT_CONFIG_FIELDS
)
_TYPE_SENSITIVE_FIELDS = _LIVE_REQUEST_FIELDS.union(
    USAGE_RETENTION_FIELDS,
    {
        CONF_ARCHIVE_RETENTION_DAYS,
        CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
        CONF_CONTEXT_THRESHOLD,
        CONF_CONVERSATION_TIMEOUT_MINUTES,
        CONF_GUEST_MODE_ENABLED,
        CONF_GUEST_POLICY_VERSION,
        CONF_GUEST_SEPARATE_CONTROL_RESTRICTIONS,
        CONF_GUEST_WEB_SEARCH,
        CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
        CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
        CONF_READ_ONLY,
        CONF_REPEAT_LAST_RESPONSE,
    },
)

_LIVE_SUBENTRY_UPDATE: ContextVar[bool] = ContextVar(
    "extended_openai_live_subentry_update", default=False
)


@contextmanager
def live_subentry_update() -> Iterator[None]:
    """Identify one persisted update that does not require runtime replacement.

    Home Assistant copies the current context when it schedules config-entry update
    listeners. The listener can therefore distinguish this exact write from entry
    credential/options changes without process-global flags or timing assumptions.
    """
    token = _LIVE_SUBENTRY_UPDATE.set(True)
    try:
        yield
    finally:
        _LIVE_SUBENTRY_UPDATE.reset(token)


def is_live_subentry_update() -> bool:
    """Return whether the current update-listener task belongs to a live write."""
    return _LIVE_SUBENTRY_UPDATE.get()


def track_task_titles(
    entry: ConfigEntry,
    listener: Callable[[HomeAssistant, ConfigEntry], Awaitable[None]],
) -> Callable[[HomeAssistant, ConfigEntry], Coroutine[Any, Any, None]]:
    """Keep title-only AI Task edits local to this loaded generation."""

    def snapshot() -> tuple[tuple[Any, ...], dict[str, str]]:
        # Core edits subentries in place, replacing their data mapping on write.
        # Capture values before the next notification, not the mutable entry.
        titles = {}
        settings = []
        for key, sub in entry.subentries.items():
            task = sub.subentry_type == "ai_task_data"
            if task:
                titles[key] = sub.title
            settings.append(
                (key, id(sub), sub.unique_id, sub.data, None if task else sub.title)
            )
        return (
            entry.data,
            entry.options,
            entry.title,
            entry.unique_id,
            entry.disabled_by,
            entry.pref_disable_new_entities,
            entry.pref_disable_polling,
            settings,
        ), titles

    previous = snapshot()

    async def updated(hass: HomeAssistant, current: ConfigEntry) -> None:
        nonlocal previous
        old_settings, old_titles = previous
        settings, titles = previous = snapshot()
        if settings == old_settings and titles != old_titles:
            registry = dr.async_get(hass)
            devices = {
                identifier: device
                for device in dr.async_entries_for_config_entry(
                    registry, entry.entry_id
                )
                for identifier in device.identifiers
            }
            for key, title in titles.items():
                if old_titles[key] != title:
                    device = devices.get((DOMAIN, key))
                    if device is not None:
                        registry.async_update_device(device.id, name=title)
            with live_subentry_update():
                await listener(hass, current)
            return
        await listener(hass, current)

    return updated


def _same_numeric_types(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return all(
        type(left.get(key)) is type(right.get(key)) for key in _TYPE_SENSITIVE_FIELDS
    )


def persisted_configuration_matches(
    current: object, expected: Mapping[str, Any]
) -> bool:
    """Distinguish equal-valued numeric types during write verification."""
    return (
        isinstance(current, Mapping)
        and current == expected
        and _same_numeric_types(current, expected)
    )


class _TypeAwareConfiguration(dict[str, Any]):
    """Give Core a type-aware equality check for an otherwise equal config write."""

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        return _same_numeric_types(self, other) and super().__eq__(dict(other))

    def __ne__(self, other: object) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        return not self == other


def write_configuration_subentry(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, **changes: Any
) -> None:
    """Write through Core, including repairs to equal-valued numeric fields."""
    if (
        (data := changes.get("data")) is not None
        and subentry.data == data
        and not _same_numeric_types(subentry.data, data)
    ):
        changes["data"] = _TypeAwareConfiguration(data)
    hass.config_entries.async_update_subentry(entry, subentry, **changes)


def update_live_subentry(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry, **changes: Any
) -> None:
    """Persist one subentry change consumed by the live request boundary."""
    with live_subentry_update():
        write_configuration_subentry(hass, entry, subentry, **changes)


def configuration_supports_live_update(
    previous: Mapping[str, Any], candidate: Mapping[str, Any], *, title_changed: bool
) -> bool:
    """Allow only reviewed effective changes, including normalization side effects."""
    from .agent_config import agent_config_defaults

    if title_changed:
        return False
    defaults = agent_config_defaults()
    missing = object()
    for key in (previous.keys() | candidate.keys()) - _LIVE_REQUEST_FIELDS:
        default = defaults.get(key, missing)
        old, new = previous.get(key, default), candidate.get(key, default)
        if old != new or (key in USAGE_RETENTION_FIELDS and type(old) is not type(new)):
            return False
    return True


def update_configuration_subentry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    data: Mapping[str, Any],
    title: str | None = None,
) -> bool:
    """Persist configuration with the same reload contract for every save route."""
    live = configuration_supports_live_update(
        subentry.data, data, title_changed=title is not None and title != subentry.title
    )
    changes: dict[str, Any] = {"data": data}
    if title is not None:
        changes["title"] = title
    if live:
        update_live_subentry(hass, entry, subentry, **changes)
    else:
        write_configuration_subentry(hass, entry, subentry, **changes)
    return live


@asynccontextmanager
async def async_saved_configuration(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    data: Mapping[str, Any],
    updated_fields: Collection[str] | None,
    title: str | None = None,
) -> AsyncIterator[bool]:
    """Own retention after a successful save, even if building its receipt fails."""
    from homeassistant.exceptions import HomeAssistantError

    from .mutation_outcomes import mark_mutation_failure
    from .shortcut_policy import shortcut_configuration_key
    from .usage import async_finish_usage_retention_write

    async def write() -> tuple[bool, Mapping[str, Any], str]:
        live = update_configuration_subentry(
            hass, entry, subentry, data=data, title=title
        )
        return live, subentry.data, subentry.title

    if updated_fields is None or CONF_READ_ONLY not in updated_fields:
        require_read_only_preserved(subentry.data, data)
    mode_changed = read_only_enabled(subentry.data) != read_only_enabled(data)
    if mode_changed and read_only_enabled(data):
        from .delayed_tools import require_empty_queue_for_read_only

        require_empty_queue_for_read_only(hass, entry.entry_id, subentry.subentry_id)
    if not mode_changed and shortcut_configuration_key(
        subentry.data
    ) == shortcut_configuration_key(data):
        saved, cancellation = await write(), None
    else:
        saved, cancellation = await _observe_verified_write(
            hass, entry, subentry, write, requested_title=title
        )

    # Core can rename an entity or the assistant after verification. Never
    # cache an old response and revision against a newer HA configuration.
    live_update, saved_data, saved_title = saved
    try:
        if subentry.data is not saved_data or subentry.title != saved_title:
            raise mark_mutation_failure(
                HomeAssistantError(
                    "Configuration was saved, but changed again. Reload the latest "
                    "settings before editing."
                ),
                "committed",
            )
        yield live_update
    finally:
        await async_finish_usage_retention_write(
            hass, entry.entry_id, subentry.subentry_id, updated_fields=updated_fields
        )
    if cancellation is not None:
        raise cancellation


async def async_verify_subentry_write[T](
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    write: Callable[[], Awaitable[T]],
    *,
    requested_title: str | None = None,
) -> T:
    """Settle an exclusive config update through Core's verified storage path."""
    result, cancellation = await _observe_verified_write(
        hass, entry, subentry, write, requested_title=requested_title
    )
    if cancellation is not None:
        raise cancellation
    return result


async def _observe_verified_write[T](
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    write: Callable[[], Awaitable[T]],
    *,
    requested_title: str | None,
) -> tuple[T, asyncio.CancelledError | None]:
    """Distinguish caller cancellation after a verified save from a failed write."""
    from homeassistant.exceptions import HomeAssistantError

    from .agent_maintenance import get_agent_maintenance_gate
    from .guest_mode import follow_guest_renames_for_rollback
    from .mutation_outcomes import mark_mutation_failure
    from .operation_settlement import async_observe_owned_operation
    from .restore_recovery import (
        async_persist_config_entries,
        persisted_subentry_matches,
    )

    previous, previous_title = subentry.data, subentry.title
    gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
    if not gate.owns_exclusive():
        raise HomeAssistantError("This configuration change requires an exclusive save")

    async def verify(config: Mapping[str, Any], expected_title: str) -> None:
        await async_persist_config_entries(
            hass,
            lambda stored: persisted_subentry_matches(
                stored, entry.entry_id, subentry.subentry_id, expected_title, config
            ),
            "The assistant configuration could not be durably verified",
        )

    async def settle() -> T:
        # Core's native rename can run while the owned task waits to start.
        if subentry.data is not previous or subentry.title != previous_title:
            raise HomeAssistantError(
                "The assistant changed before saving. Reload the latest settings."
            )
        rollback = dict(previous)
        try:
            with follow_guest_renames_for_rollback(hass, rollback):
                result = await write()
                await verify(subentry.data, subentry.title)
                return result
        except Exception, asyncio.CancelledError:
            # Neither native title changes nor entity renames take our lease.
            # Restore only our changes, including when Core cancels its own write.
            rollback_title = (
                previous_title if subentry.title == requested_title else subentry.title
            )
            if subentry.data is not previous or subentry.title != rollback_title:
                try:
                    update_configuration_subentry(
                        hass, entry, subentry, data=rollback, title=rollback_title
                    )
                    await verify(rollback, rollback_title)
                except (Exception, asyncio.CancelledError) as err:
                    raise mark_mutation_failure(
                        HomeAssistantError(
                            "Could not verify the saved configuration or its rollback. "
                            "Check the assistant's settings and permissions before retrying "
                            "and again after restarting Home Assistant."
                        ),
                        "uncertain",
                    ) from err
            raise

    outcome, cancellation = await async_observe_owned_operation(settle())
    return outcome.result(), cancellation
