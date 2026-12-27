"""Model deprecation and retirement lifecycle handling."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
import json
import logging
from typing import Any, cast

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant, async_get_hass_or_none
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, issue_registry as ir

from .const import CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL, DOMAIN
from .helpers import (
    DEFAULT_OPENAI_SETUP_MODEL,
    inherits_direct_openai_model,
    is_native_openai_connection,
)
from .model_catalog import model_metadata
from .operational_errors import log_handled_failure
from .provider_errors import (
    log_provider_failure,
    provider_authentication_snapshot,
    provider_failure_category,
)

_LOGGER = logging.getLogger(__name__)
_DATA_FAILURES = f"{DOMAIN}.model_lifecycle_failures"
_DATA_LOGGED = f"{DOMAIN}.model_lifecycle_logged"
_DATA_FRESH_DEFAULT = f"{DOMAIN}.model_lifecycle_fresh_default"


def _parse_date(value: object | None) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def lifecycle_snapshot(model: str, *, today: date | None = None) -> dict[str, Any]:
    """Return bounded lifecycle facts for one exact configured model."""
    metadata = model_metadata(model)
    shutdown = _parse_date(metadata.get("shutdown_at"))
    deprecated = _parse_date(metadata.get("deprecated_at"))
    now = today or datetime.now(UTC).date()
    status = str(metadata.get("status", "unknown"))
    return {
        "model": str(model),
        "status": status,
        "deprecated_at": deprecated.isoformat() if deprecated else None,
        "shutdown_at": shutdown.isoformat() if shutdown else None,
        "lifecycle_note": metadata.get("lifecycle_note"),
        "shutdown_reached": bool(shutdown and now >= shutdown),
    }


def configured_lifecycle(
    subentry: Any,
    *,
    today: date | None = None,
    entry_data: Mapping[str, Any] | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Return lifecycle facts for one conversation subentry."""
    model = str(subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)).strip()
    if not is_native_openai_connection(entry_data or {}, client=client):
        return {
            "model": model,
            "status": "unknown",
            "deprecated_at": None,
            "shutdown_at": None,
            "lifecycle_note": None,
            "shutdown_reached": False,
        }
    return lifecycle_snapshot(model, today=today)


async def async_validate_inherited_model[**P, T](
    hass: HomeAssistant, validate: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Keep model migration checks off the loop with the correct template owner."""
    if async_get_hass_or_none() is not hass:
        # Without a running Core, async_validate would run on the calling thread.
        return await asyncio.to_thread(validate, *args, **kwargs)

    @cv.not_async_friendly
    def check(_: None) -> T:
        # Readiness can validate script and template tools even on a cold boot.
        return validate(*args, **kwargs)

    return cast(T, await cv.async_validate(hass, check, None))


async def async_inherited_openai_model_notice(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    client: Any = None,
) -> str | None:
    """Explain a blocked default-model upgrade in assistant diagnostics."""
    from .request import (
        _inherited_model_settings_notice,
        select_inherited_openai_replacement,
    )

    options = subentry.data
    entry_data = getattr(entry, "data", {})
    subentry_type = getattr(subentry, "subentry_type", "conversation")
    if not inherits_direct_openai_model(options, entry_data, client=client):
        return None
    model = await async_validate_inherited_model(
        hass, select_inherited_openai_replacement, options, entry_data, subentry_type
    )
    if model is None:
        return _inherited_model_settings_notice(subentry_type)
    if subentry_type != "conversation" or not isinstance(entry, ConfigEntry):
        return None
    from .request_rules import (
        async_read_committed_request_rules,
        incompatible_inherited_model_rule,
    )

    try:
        rules = await async_read_committed_request_rules(
            hass, entry.entry_id, subentry.subentry_id
        )
    except HomeAssistantError:
        return None
    if await async_validate_inherited_model(
        hass,
        incompatible_inherited_model_rule,
        rules,
        options,
        {**options, CONF_CHAT_MODEL: model},
        entry_data,
    ):
        return (
            f"This assistant still inherits {DEFAULT_CHAT_MODEL}. An enabled "
            "Request Rule is incompatible with the automatic model upgrade. "
            "Review Request Rules and select a compatible current model in Assistant → Model & provider."
        )
    return None


def _failure_key(entry_id: str, subentry_id: str) -> tuple[str, str]:
    return entry_id, subentry_id


def _issue_id(entry_id: str, subentry_id: str) -> str:
    return f"retired_model_{entry_id}_{subentry_id}"


def confirmed_retirement_failure(
    hass: Any, entry_id: str, subentry_id: str, model: str
) -> bool:
    """Return whether this exact configured model has a confirmed retirement failure."""
    failure = hass.data.get(_DATA_FAILURES, {}).get(_failure_key(entry_id, subentry_id))
    return model in _failure_records(failure)


def _failure_records(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        return {}
    if isinstance(data.get("model"), str):
        return {data["model"]: data}  # Original singleton format.
    failures = data.get("failures")
    if isinstance(failures, str):
        try:
            failures = json.loads(failures)
        except ValueError, RecursionError:
            return {}
    if not isinstance(failures, list):
        return {}
    return {
        failure["model"]: failure
        for failure in failures
        if isinstance(failure, dict) and isinstance(failure.get("model"), str)
    }


def _publish_retirement_failures(
    hass: Any,
    entry_id: str,
    subentry_id: str,
    records: dict[str, dict[str, Any]],
    *,
    title: str,
) -> None:
    ordered = [records[model] for model in sorted(records)]
    # Home Assistant's issue registry only accepts scalar data values.
    data: dict[str, str | int | float | None] = (
        ordered[0] if len(ordered) == 1 else {"failures": json.dumps(ordered)}
    )
    hass.data.setdefault(_DATA_FAILURES, {})[_failure_key(entry_id, subentry_id)] = data
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry_id, subentry_id),
        is_fixable=False,
        is_persistent=True,
        data=data,
        severity=ir.IssueSeverity.ERROR,
        translation_key="retired_model",
        translation_placeholders={
            "assistant": title or subentry_id,
            "model": ", ".join(sorted(records)),
            "shutdown_at": ", ".join(
                sorted(
                    {
                        str(record.get("shutdown_at") or "the announced shutdown date")
                        for record in ordered
                    }
                )
            ),
        },
    )


def retirement_provider_error(error: BaseException) -> bool:
    """Recognize provider failures that can plausibly mean a model is unavailable."""
    category = provider_failure_category(error)
    if category != "provider_error":
        return category == "model_unavailable"
    # Keep the legacy wording fallback limited to otherwise unexplained 404s.
    if getattr(error, "status_code", None) != 404:
        return False
    message = str(error).casefold()
    return bool(
        "model" in message
        and any(
            phrase in message
            for phrase in (
                "not found",
                "does not exist",
                "not available",
                "unavailable",
                "deprecated",
                "retired",
            )
        )
    )


def retirement_message(lifecycle: dict[str, Any], *, ai_task: bool = False) -> str:
    """Return the actionable user-facing retirement message."""
    model = lifecycle["model"]
    shutdown = lifecycle.get("shutdown_at")
    when = f" on {shutdown}" if shutdown else ""
    guidance = (
        "Choose Reconfigure on the AI Task agent in Home Assistant and select a different model."
        if ai_task
        else "Select a different model for this assistant in Assistant → Model & provider."
    )
    return f"The configured model {model} appears to have been retired by OpenAI{when}. {guidance}"


def record_retirement_failure(
    hass: Any,
    *,
    entry_id: str,
    subentry_id: str,
    title: str,
    model: str,
    error: BaseException,
    configured_model: str | None = None,
    ai_task: bool = False,
    logger: logging.Logger | None = None,
    entry_data: Mapping[str, Any] | None = None,
    client: Any = None,
) -> str | None:
    """Record a provider-confirmed retirement and create an actionable HA Repair."""
    if not is_native_openai_connection(entry_data or {}, client=client):
        return None
    lifecycle = lifecycle_snapshot(model)
    if (
        lifecycle["status"] != "deprecated"
        or not lifecycle["shutdown_reached"]
        or not retirement_provider_error(error)
    ):
        return None

    failures = hass.data.setdefault(_DATA_FAILURES, {})
    key = _failure_key(entry_id, subentry_id)
    records = _failure_records(failures.get(key))
    failure = {
        "model": model,
        "shutdown_at": lifecycle.get("shutdown_at"),
        "configured_model": configured_model or model,
        "assistant": title,
    }
    first = records.get(model) != failure
    records[model] = failure
    _publish_retirement_failures(hass, entry_id, subentry_id, records, title=title)

    message = retirement_message(lifecycle, ai_task=ai_task)
    if not ai_task and configured_model is not None and configured_model != model:
        message = f"Request Rule selected retired model {model}. Update or disable the rule's model override in Request Rules."
    if first:
        log_provider_failure(
            logger or _LOGGER,
            f"{message} entry={entry_id} assistant={subentry_id} configured_model={model}",
            error,
        )
    return message


def clear_retirement_failure(
    hass: Any, *, entry_id: str, subentry_id: str, model: str | None = None
) -> None:
    """Resolve a retirement Repair after success or a model configuration change."""
    failures = hass.data.get(_DATA_FAILURES, {})
    records = _failure_records(failures.get(_failure_key(entry_id, subentry_id)))
    if model is None:
        if records:
            remove_retirement_issue(hass, entry_id=entry_id, subentry_id=subentry_id)
        return
    removed = records.pop(model, None)
    if removed is None:
        return
    if not records:
        remove_retirement_issue(hass, entry_id=entry_id, subentry_id=subentry_id)
    else:
        _publish_retirement_failures(
            hass, entry_id, subentry_id, records, title=removed.get("assistant", "")
        )


def remove_retirement_issue(hass: Any, *, entry_id: str, subentry_id: str) -> None:
    """Remove this exact assistant's Repair, including an unloaded registry issue."""
    hass.data.get(_DATA_FAILURES, {}).pop(_failure_key(entry_id, subentry_id), None)
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id, subentry_id))


def log_deprecation_once(
    hass: Any,
    *,
    entry_id: str,
    subentry_id: str,
    title: str,
    lifecycle: dict[str, Any],
    rule_id: str | None = None,
    ai_task: bool = False,
) -> None:
    """Log once when a configured route enters a deprecation state."""
    logged = hass.data.setdefault(_DATA_LOGGED, {}).setdefault(entry_id, {})
    route = (subentry_id, rule_id)
    if lifecycle.get("status") != "deprecated":
        logged.pop(route, None)
        return
    state = (
        lifecycle.get("model"),
        lifecycle.get("shutdown_at"),
        lifecycle.get("shutdown_reached", False),
    )
    if logged.get(route) == state:
        return
    logged[route] = state
    shutdown = lifecycle.get("shutdown_at")
    suffix = f"; scheduled API shutdown {shutdown}" if shutdown else ""
    replacement = "Select a replacement before shutdown."
    if lifecycle.get("shutdown_reached"):
        suffix = f"; the announced API shutdown date was {shutdown}"
        replacement = (
            "Choose Reconfigure on the AI Task agent and select a current model."
            if ai_task
            else "Select a current model in Assistant → Model & provider."
        )
    if rule_id is not None:
        _LOGGER.warning(
            'Request Rule %s for assistant "%s" routes to deprecated model %s%s. Update or disable the model override in Request Rules.',
            rule_id,
            title or subentry_id,
            lifecycle.get("model"),
            suffix,
        )
        return
    _LOGGER.warning(
        'Assistant "%s" uses deprecated model %s%s. %s',
        title or subentry_id,
        lifecycle.get("model"),
        suffix,
        replacement,
    )


def _configured_rule_routes(
    hass: Any, entry: Any, subentry: Any
) -> dict[str, str] | None:
    """Use committed routing data without opening a Request Rules store."""
    from .request_rules import _MANAGERS, request_rule_repair

    manager = hass.data.get(_MANAGERS, {}).get((entry.entry_id, subentry.subentry_id))
    if manager is None or not getattr(
        manager, "routing_available", getattr(manager, "_initialized", False)
    ):
        return None  # Preserve existing evidence until rules can be inspected.
    committed = getattr(manager, "_committed_state", None) or manager.snapshot()
    return {
        rule.get("id", model): model
        for rule in committed["rules"]
        if rule.get("enabled", True)
        and rule.get("action_type") == "model_routing"
        and not request_rule_repair(rule)
        and not (action := rule["action"]).get("reset")
        and isinstance(model := action.get("model"), str)
        and model
    }


def sync_fresh_model_default(hass: Any) -> None:
    """Warn when the integration's direct OpenAI creation default is deprecated."""
    lifecycle = lifecycle_snapshot(DEFAULT_OPENAI_SETUP_MODEL)
    if lifecycle["status"] != "deprecated":
        hass.data.pop(_DATA_FRESH_DEFAULT, None)
        return
    state = (
        lifecycle["model"],
        lifecycle["shutdown_at"],
        lifecycle["shutdown_reached"],
    )
    if hass.data.get(_DATA_FRESH_DEFAULT) == state:
        return
    hass.data[_DATA_FRESH_DEFAULT] = state
    _LOGGER.warning(
        "New direct OpenAI assistants default to deprecated model %s%s. Select a current model when creating an assistant.",
        state[0],
        f" (announced API shutdown {state[1]})" if state[1] else "",
    )


def sync_entry_model_lifecycle(hass: Any, entry: Any) -> None:
    """Refresh one entry's deprecation logging and stale retirement Repairs."""
    active_subentries: set[str] = set()
    active_routes: set[tuple[str, str | None]] = set()
    unresolved_rules: set[str] = set()
    entry_data = getattr(entry, "data", {})
    client = getattr(entry, "runtime_data", None)
    native_openai = is_native_openai_connection(entry_data, client=client)
    for subentry in entry.subentries.values():
        if subentry.subentry_type not in {"conversation", "ai_task_data"}:
            continue
        active_subentries.add(subentry.subentry_id)
        if not native_openai:
            key = _failure_key(entry.entry_id, subentry.subentry_id)
            failures = hass.data.setdefault(_DATA_FAILURES, {})
            issue_id = _issue_id(entry.entry_id, subentry.subentry_id)
            failures.pop(key, None)
            if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None:
                ir.async_delete_issue(hass, DOMAIN, issue_id)
            continue
        lifecycle = configured_lifecycle(subentry, entry_data=entry_data, client=client)
        active_routes.add((subentry.subentry_id, None))
        log_deprecation_once(
            hass,
            entry_id=entry.entry_id,
            subentry_id=subentry.subentry_id,
            title=subentry.title,
            lifecycle=lifecycle,
            ai_task=subentry.subentry_type == "ai_task_data",
        )
        routes: dict[str, str] | None = {}
        if subentry.subentry_type == "conversation":
            routes = _configured_rule_routes(hass, entry, subentry)
            if routes is None:
                unresolved_rules.add(subentry.subentry_id)
        for rule_id, model in (routes or {}).items():
            active_routes.add((subentry.subentry_id, rule_id))
            log_deprecation_once(
                hass,
                entry_id=entry.entry_id,
                subentry_id=subentry.subentry_id,
                title=subentry.title,
                lifecycle=lifecycle_snapshot(model),
                rule_id=rule_id,
            )
        key = _failure_key(entry.entry_id, subentry.subentry_id)
        failures = hass.data.setdefault(_DATA_FAILURES, {})
        failure = failures.get(key)
        stored_issue = None
        if failure is None:
            stored_issue = ir.async_get(hass).async_get_issue(
                DOMAIN, _issue_id(entry.entry_id, subentry.subentry_id)
            )
            if stored_issue is not None and isinstance(stored_issue.data, dict):
                failure = dict(stored_issue.data)
                failures[key] = failure
        records = _failure_records(failure)
        remaining = {}
        selected = set(routes.values()) if routes is not None else None
        for model, record in records.items():
            retired = lifecycle_snapshot(model)
            if (
                retired["status"] == "deprecated"
                and retired["shutdown_reached"]
                and (
                    model == lifecycle["model"] or selected is None or model in selected
                )
            ):
                shutdown = retired.get("shutdown_at")
                remaining[model] = (
                    {**record, "shutdown_at": shutdown}
                    if shutdown and record.get("shutdown_at")
                    else record
                )
        if records and not remaining:
            clear_retirement_failure(
                hass, entry_id=entry.entry_id, subentry_id=subentry.subentry_id
            )
        elif remaining and (
            remaining != records
            or (stored_issue is not None and not stored_issue.active)
        ):
            _publish_retirement_failures(
                hass,
                entry.entry_id,
                subentry.subentry_id,
                remaining,
                title=subentry.title,
            )

    failures = hass.data.setdefault(_DATA_FAILURES, {})
    for stored_entry_id, stored_subentry_id in list(failures):
        if (
            stored_entry_id == entry.entry_id
            and stored_subentry_id not in active_subentries
        ):
            clear_retirement_failure(
                hass, entry_id=stored_entry_id, subentry_id=stored_subentry_id
            )
    warnings = hass.data.get(_DATA_LOGGED, {})
    if (logged := warnings.get(entry.entry_id)) is not None:
        for route in logged.keys() - active_routes:
            if route[1] is None or route[0] not in unresolved_rules:
                del logged[route]
        if not logged:
            warnings.pop(entry.entry_id, None)


def sync_all_model_lifecycles(hass: Any) -> None:
    """Refresh lifecycle state after catalogue activation."""
    sync_fresh_model_default(hass)
    for entry in hass.config_entries.async_entries(DOMAIN):
        try:
            sync_entry_model_lifecycle(hass, entry)
        except Exception as err:
            log_handled_failure(
                _LOGGER, "Unable to refresh model lifecycle for a provider entry", err
            )


def _entity_request_model(entity: Any) -> str:
    """Use the recorded request model, including overrides and in-flight edits."""
    usage = getattr(entity, "_usage", None)
    primary_model = getattr(usage, "current_primary_request_model", None)
    model = primary_model() if callable(primary_model) else None
    if isinstance(model, str) and model:
        return model
    return str(entity.subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)).strip()


def record_entity_retirement_failure(
    entity: Any, error: BaseException, *, logger: logging.Logger | None = None
) -> str | None:
    """Record a retirement failure using a conversation entity's ownership data."""
    hass = getattr(entity, "hass", None)
    entry = getattr(entity, "entry", None)
    subentry = getattr(entity, "subentry", None)
    if hass is None or entry is None or subentry is None:
        return None
    model = _entity_request_model(entity)
    return record_retirement_failure(
        hass,
        entry_id=entry.entry_id,
        subentry_id=subentry.subentry_id,
        title=getattr(subentry, "title", subentry.subentry_id),
        model=model,
        error=error,
        ai_task=getattr(subentry, "subentry_type", None) == "ai_task_data",
        configured_model=str(
            subentry.data.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)
        ).strip(),
        logger=logger,
        entry_data=getattr(entry, "data", {}),
        client=getattr(entity, "_client", None),
    )


def clear_entity_retirement_failure(
    entity: Any, *, authentication: tuple[str, str] | None = None
) -> None:
    """A successful turn can only resolve a Repair for its own connection."""
    hass = getattr(entity, "hass", None)
    entry = getattr(entity, "entry", None)
    subentry = getattr(entity, "subentry", None)
    if hass is None or entry is None or subentry is None:
        return
    if (
        authentication is not None
        and authentication != provider_authentication_snapshot(entry)
    ):
        return
    model = _entity_request_model(entity)
    clear_retirement_failure(
        hass,
        entry_id=entry.entry_id,
        subentry_id=subentry.subentry_id,
        model=model,
    )
