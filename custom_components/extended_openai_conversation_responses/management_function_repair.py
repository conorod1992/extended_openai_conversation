"""Recovery boundary for invalid persisted Function Tool configuration."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
import logging
from time import perf_counter
from typing import Any, cast
from weakref import ReferenceType, ref

import yaml

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import function_configuration_mutations as function_mutations
from .agent_config import (
    GUEST_V2_FIELDS,
    AgentConfigError,
    agent_config_defaults,
    agent_config_model_repair_snapshot,
    agent_config_snapshot,
    agent_retention_snapshot,
    configured_function_tool_metadata_from_data,
    function_tool_enabled,
    merge_agent_config,
    model_capabilities,
    normalized_function_call_budget,
    parse_configured_function_tools,
    project_agent_config_updates,
    require_persistable_function_yaml,
    tool_validation_state,
    validate_agent_title,
    validate_function_groups,
    validate_function_tools,
)
from .const import (
    CONF_CHAT_MODEL,
    CONF_FUNCTION_GROUPS,
    CONF_FUNCTION_TOOLS,
    CONF_GUEST_ALLOWED_FUNCTION_NAMES,
    CONF_GUEST_ALLOWED_GROUP_IDS,
    CONF_GUEST_MODE_ENABLED,
    CONF_REASONING_EFFORT,
    CONF_SKILLS,
    DEFAULT_FUNCTION_GROUPS,
)
from .function_configuration_repair import (
    EffectiveFunctionConfiguration,
    FunctionConfigurationRepairState,
    _function_tools_cache_key,
    editable_function_tools,
    effective_function_configuration,
    effective_function_configuration_from_state,
    function_configuration_repair_state,
    function_tools_issue,
    has_unavailable_native_tool,
    resolved_function_tool_state,
    safe_function_configuration,
)
from .function_yaml import (
    authored_function_configuration_equal,
    dump_authored_function_configuration,
)
from .functions import FUNCTIONS
from .live_subentry_updates import async_saved_configuration, update_live_subentry
from .model_catalog import catalog_generation
from .mutation_outcomes import mark_mutation_failure
from .request import canonical_json
from .skill_availability import preserves_skill_loader_availability, skill_loader_status
from .yaml_serialization import (
    cacheable_authored_config,
    dump_yaml,
    load_authored_config,
)

_LOGGER = logging.getLogger(__name__)

_STALE_CONFIGURATION_ERROR = (
    "Agent configuration changed in another tab; reload before saving"
)
type _HealthCache = OrderedDict[tuple[str, str], dict[str, Any]]
_HEALTH_CACHE_LIMIT = 128
_PROJECTION_CACHE_LIMIT = 128
_MISSING = object()


@dataclass
class _PersistedProjection:
    subentry: ConfigSubentry
    data: Mapping[str, Any]
    title: str
    snapshot: dict[str, Any] | None
    revision: str
    retention: dict[str, Any]
    preparsed_function_tools: Any = field(default_factory=lambda: _MISSING)
    repair_state: FunctionConfigurationRepairState | None = None
    healthy_repair_key: tuple[object, ...] | None = None
    repair_snapshot: dict[str, Any] | None = None
    repair_issues: dict[str, str] = field(default_factory=dict)
    snapshot_generation: int = field(default_factory=catalog_generation)
    snapshot_provider: str | None = None


def _refresh_provider_snapshot(
    projection: _PersistedProjection, provider: str | None
) -> None:
    if projection.snapshot_provider != provider:
        projection.snapshot = None
        projection.repair_snapshot = None
        projection.snapshot_provider = provider


def _refresh_catalog_snapshots(projection: _PersistedProjection) -> None:
    """Expire derived values without changing persisted revision or repair state."""
    generation = catalog_generation()
    if projection.snapshot_generation != generation:
        projection.snapshot = None
        projection.repair_snapshot = None
        projection.snapshot_generation = generation


_persisted_projections: OrderedDict[int, _PersistedProjection] = OrderedDict()
_revision_lineages: dict[
    int, tuple[ReferenceType[ConfigSubentry], Mapping[str, Any], str, str]
] = {}


def _remember_revision_lineage(
    subentry: ConfigSubentry, data: Mapping[str, Any], title: str, revision: str
) -> None:
    """Retain the last generation while a live HA subentry exists."""
    key = id(subentry)

    def forget(dead: ReferenceType[ConfigSubentry]) -> None:
        current = _revision_lineages.get(key)
        if current is not None and current[0] is dead:
            del _revision_lineages[key]

    try:
        owner = ref(subentry, forget)
    except TypeError:
        # Small unit-test namespaces are not weak-referenceable. Their bounded
        # projection cache still tracks replacement within each test.
        return
    _revision_lineages[key] = (owner, data, title, revision)


def _health_cache() -> _HealthCache:
    """Do not publish an isolated validator's failures to assistant summaries."""
    state = tool_validation_state()
    if state is None:
        return OrderedDict()
    return cast(_HealthCache, state.setdefault("health", OrderedDict()))


def peek_function_tool_health(options: dict[str, Any]) -> dict[str, Any] | None:
    """Read an existing health projection without parsing or validating tools."""
    key = _function_tools_cache_key(options)
    if not cacheable_authored_config(key[1]):
        return None
    cache = _health_cache()
    health = cache.get(key)
    if health is not None:
        cache.move_to_end(key)
    return deepcopy(health) if health is not None else None


def management_function_tool_health(options: dict[str, Any]) -> dict[str, Any]:
    """Resolve health once per persisted Function Tool value."""
    key = _function_tools_cache_key(options)
    if not cacheable_authored_config(key[1]):
        return _uncached_function_tool_health(options)
    cache = _health_cache()
    cached = cache.get(key)
    if cached is not None:
        cache.move_to_end(key)
        return deepcopy(cached)
    health = _uncached_function_tool_health(options)
    cache[key] = deepcopy(health)
    if len(cache) > _HEALTH_CACHE_LIMIT:
        cache.popitem(last=False)
    return health


def _uncached_function_tool_health(options: dict[str, Any]) -> dict[str, Any]:
    """Compute metadata, including tolerant failure state."""
    try:
        metadata = configured_function_tool_metadata_from_data(options)
    except HomeAssistantError, yaml.YAMLError, TypeError, ValueError:
        valid, invalid, issue, total_count = resolved_function_tool_state(options)
        return {
            "usable_count": len(valid),
            "enabled_count": sum(function_tool_enabled(tool) for tool in valid),
            "invalid_count": len(invalid),
            "total_count": total_count,
            "isolatable": bool(invalid),
            "validation_error": issue,
            "invalid_names": [
                str(
                    item.get("name") or f"Function Tool {int(item.get('index', 0)) + 1}"
                )
                for item in invalid
            ],
        }
    return {
        **metadata,
        "invalid_count": 0,
        "isolatable": False,
        "validation_error": None,
        "invalid_names": [],
    }


def repair_state_for_projection(
    projection: _PersistedProjection,
) -> tuple[FunctionConfigurationRepairState | None, bool]:
    """Resolve quarantine once for the current persisted Function fields."""
    if projection.repair_state is not None:
        return projection.repair_state, True
    from . import function_configuration_repair

    # A worker has no authoritative HA validation context. Never let a clean
    # worker read certify a later loop-side read, or retain the Core itself.
    validation = tool_validation_state()
    key = None
    if validation is not None:
        key = (
            validation.setdefault("repair_owner", object()),
            catalog_generation(),
            function_configuration_repair.NATIVE_FUNCTION_IMPLEMENTATIONS,
            agent_config_revision_from_snapshot(
                {
                    field: projection.data[field]
                    for field in (CONF_FUNCTION_TOOLS, CONF_FUNCTION_GROUPS)
                    if field in projection.data
                },
                projection.title,
            ),
        )
        if projection.healthy_repair_key == key:
            return None, True
    state = function_configuration_repair_state(dict(projection.data))
    projection.healthy_repair_key = key if state is None else None
    projection.repair_state = state
    return state, False


def agent_config_revision_from_snapshot(config: dict[str, Any], title: str) -> str:
    """Hash authoritative persisted configuration and title for all writers."""
    tools = config.get(CONF_FUNCTION_TOOLS)
    if tools is not None and not isinstance(tools, str):
        config = {
            **config,
            CONF_FUNCTION_TOOLS: {
                "authored": dump_authored_function_configuration(tools)
            },
        }
    document = canonical_json({"title": title, "config": config})
    return sha256(document.encode("utf-8")).hexdigest()


def agent_config_revision(data: Mapping[str, Any], title: str) -> str:
    """Hash persisted state without validating or normalizing unrelated fields."""
    return agent_config_revision_from_snapshot(dict(data), title)


def _same_persisted_function_fields(
    left: Mapping[str, Any], right: Mapping[str, Any]
) -> bool:
    return authored_function_configuration_equal(
        left.get(CONF_FUNCTION_TOOLS, _MISSING),
        right.get(CONF_FUNCTION_TOOLS, _MISSING),
    ) and left.get(CONF_FUNCTION_GROUPS, _MISSING) == right.get(
        CONF_FUNCTION_GROUPS, _MISSING
    )


def persisted_config_projection(
    subentry: ConfigSubentry, diagnostics: dict[str, Any] | None = None
) -> _PersistedProjection:
    """Reuse lightweight persisted reads while authoritative state is unchanged.

    Home Assistant replaces subentry data through async_update_subentry. Identity,
    owner, and title together cover updates, deletion/recreation, and title edits
    without serializing the whole configuration to look up a cache entry.
    """
    key = id(subentry)
    cached = _persisted_projections.get(key)
    if (
        cached is not None
        and cached.subentry is subentry
        and cached.data is subentry.data
        and cached.title == subentry.title
    ):
        if diagnostics is not None:
            diagnostics["projection_cache_hit"] = True
        _refresh_catalog_snapshots(cached)
        _persisted_projections.move_to_end(key)
        return cached

    if diagnostics is not None:
        diagnostics["projection_cache_hit"] = False
    data, title = subentry.data, subentry.title
    content_revision = agent_config_revision(data, title)
    # Content alone misses A -> B -> A. Keep the previous projection alive so
    # replacement of HA's authoritative data mapping is a new generation even
    # when the restored bytes equal the original bytes.
    lineage = _revision_lineages.get(key)
    previous = (
        lineage[3]
        if lineage is not None and lineage[0]() is subentry
        else cached.revision
        if cached is not None and cached.subentry is subentry
        else None
    )
    if (
        lineage is not None
        and lineage[0]() is subentry
        and lineage[1] is data
        and lineage[2] == title
    ):
        revision = lineage[3]
    else:
        revision = (
            sha256(f"{previous}:{content_revision}".encode()).hexdigest()
            if previous is not None
            else content_revision
        )
    retention = agent_retention_snapshot(subentry.data)
    projection = _PersistedProjection(
        subentry, subentry.data, subentry.title, None, revision, retention
    )
    if (
        cached is not None
        and cached.subentry is subentry
        and cached.repair_state is not None
        and _same_persisted_function_fields(cached.data, data)
    ):
        projection.repair_state = cached.repair_state
    _persisted_projections[key] = projection
    _remember_revision_lineage(subentry, subentry.data, subentry.title, revision)
    _persisted_projections.move_to_end(key)
    if len(_persisted_projections) > _PROJECTION_CACHE_LIMIT:
        _persisted_projections.popitem(last=False)
    return projection


def saved_agent_config_revision(
    subentry: ConfigSubentry, data: Mapping[str, Any], title: str
) -> str:
    """Return the authoritative post-save revision after HA replaces its data."""
    if (
        subentry.title == title
        and dict(subentry.data) == dict(data)
        and _same_persisted_function_fields(subentry.data, data)
    ):
        return persisted_config_projection(subentry).revision
    # Lightweight test doubles may record a save without applying it.
    return agent_config_revision(data, title)


def normalized_persisted_config_snapshot(
    projection: _PersistedProjection,
    diagnostics: dict[str, Any] | None = None,
    *,
    default_snapshot: dict[str, Any] | None = None,
    preparsed_function_tools: Any = _MISSING,
    provider: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Lazily normalize a full read and isolate the returned frontend data."""
    started = perf_counter()
    _refresh_catalog_snapshots(projection)
    if provider is None:
        provider = projection.snapshot_provider
    _refresh_provider_snapshot(projection, provider)
    hit = projection.snapshot is not None
    if preparsed_function_tools is _MISSING:
        preparsed_function_tools = projection.preparsed_function_tools
    reused_defaults = False
    if projection.snapshot is None:
        # An exact default persisted mapping has already passed the same
        # normalization and Function Tool validation used to build defaults.
        # Keep every non-default or malformed mapping on the strict path.
        if (
            default_snapshot is not None
            and dict(projection.data) == agent_config_defaults()
        ):
            projection.snapshot = deepcopy(default_snapshot)
            reused_defaults = True
        else:
            source = dict(projection.data)
            if source.get(CONF_REASONING_EFFORT) is None:
                # The runtime inherits the model's recommendation for saved null.
                source.pop(CONF_REASONING_EFFORT, None)
            if preparsed_function_tools is not _MISSING:
                source[CONF_FUNCTION_TOOLS] = preparsed_function_tools
                projection.snapshot = agent_config_snapshot(
                    source, preparsed_function_tools=True, provider=provider
                )
            else:
                projection.snapshot = agent_config_snapshot(source, provider=provider)
    if diagnostics is not None:
        diagnostics["default_snapshot_reused"] = reused_defaults
        diagnostics["snapshot_build_ms"] = round((perf_counter() - started) * 1000, 2)
    started = perf_counter()
    snapshot = deepcopy(projection.snapshot)
    if diagnostics is not None:
        diagnostics["snapshot_copy_ms"] = round((perf_counter() - started) * 1000, 2)
    return snapshot, hit


async def async_prepare_persisted_function_tools(
    hass: HomeAssistant, projection: _PersistedProjection
) -> dict[str, Any]:
    """Decode cold persisted YAML once in a worker; validate HA objects on-loop."""
    options = dict(projection.data)
    configured = options.get(CONF_FUNCTION_TOOLS)
    if (
        projection.snapshot is None
        and projection.repair_state is None
        and projection.preparsed_function_tools is _MISSING
        and isinstance(configured, str)
    ):
        try:
            parsed = await hass.async_add_executor_job(
                parse_configured_function_tools, options
            )
        except yaml.YAMLError:
            # Retain the authoritative repair validator's malformed-YAML report.
            parsed = configured
        if (
            projection.subentry.data is not projection.data
            or projection.subentry.title != projection.title
            or _persisted_projections.get(id(projection.subentry)) is not projection
        ):
            raise HomeAssistantError(_STALE_CONFIGURATION_ERROR)
        projection.preparsed_function_tools = parsed
    if projection.preparsed_function_tools is not _MISSING:
        options[CONF_FUNCTION_TOOLS] = projection.preparsed_function_tools
    return options


async def async_prewarm_persisted_config_projection(
    hass: HomeAssistant, entry: ConfigEntry, subentry: ConfigSubentry
) -> None:
    """Prime normal reads using the same worker preparation as a cold GET."""
    projection = persisted_config_projection(subentry)
    if projection.snapshot is not None or projection.repair_state is not None:
        return
    try:
        options = await async_prepare_persisted_function_tools(hass, projection)
    except HomeAssistantError:
        if subentry.data is not projection.data or subentry.title != projection.title:
            return
        raise
    if (
        entry.state is not ConfigEntryState.LOADED
        or entry.subentries.get(subentry.subentry_id) is not subentry
    ):
        return
    health = peek_function_tool_health(dict(projection.data))
    if bool(health and health.get("validation_error")) or has_unavailable_native_tool(
        options
    ):
        state, _ = repair_state_for_projection(projection)
        if state is not None:
            return
    try:
        from .helpers import entry_api_provider

        normalized_persisted_config_snapshot(
            projection, provider=entry_api_provider(entry)
        )
    except AgentConfigError:
        state, _ = repair_state_for_projection(projection)
        if state is None:
            raise


def seed_persisted_config_projection(
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    snapshot: dict[str, Any],
    revision: str,
) -> None:
    """Seed a successful save from its authoritative normalized response."""
    from .helpers import entry_api_provider

    current = getattr(entry, "subentries", {}).get(subentry.subentry_id, subentry)
    key = id(current)
    previous = _persisted_projections.get(key)
    repair_state = None
    if (
        previous is not None
        and previous.subentry is current
        and previous.repair_state is not None
        and _same_persisted_function_fields(previous.data, current.data)
    ):
        repair_state = previous.repair_state
    projection = _PersistedProjection(
        current,
        current.data,
        current.title,
        None if repair_state is not None else deepcopy(snapshot),
        revision,
        agent_retention_snapshot(current.data),
        repair_state=repair_state,
        repair_snapshot=deepcopy(snapshot) if repair_state is not None else None,
        snapshot_provider=entry_api_provider(entry),
    )
    _persisted_projections[key] = projection
    _remember_revision_lineage(current, current.data, current.title, revision)
    _persisted_projections.move_to_end(key)
    if len(_persisted_projections) > _PROJECTION_CACHE_LIMIT:
        _persisted_projections.popitem(last=False)


def discard_persisted_config_projection(subentry: ConfigSubentry) -> None:
    """Drop one agent projection when its integration entry unloads."""
    key = id(subentry)
    cached = _persisted_projections.get(key)
    if cached is not None and cached.subentry is subentry:
        del _persisted_projections[key]


def repair_revision(subentry: ConfigSubentry) -> str:
    """Return the optimistic-concurrency revision for a broken agent config."""
    return persisted_config_projection(subentry).revision


def require_agent_config_revision(
    subentry: ConfigSubentry, expected_revision: Any
) -> None:
    """Reject a stale normal management writer before persistence."""
    if expected_revision is None:
        return
    if not isinstance(expected_revision, str):
        raise HomeAssistantError("revision must be a string")
    if expected_revision != persisted_config_projection(subentry).revision:
        raise HomeAssistantError(
            "Configuration changed in another tab. Reload the latest saved settings before saving."
        )


def require_repair_revision(subentry: ConfigSubentry, revision: Any) -> None:
    """Reject stale repair writes without validating the broken configuration."""
    if not isinstance(revision, str) or revision != repair_revision(subentry):
        raise HomeAssistantError(_STALE_CONFIGURATION_ERROR)


def persist_valid_function_configuration(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    extra_updates: dict[str, Any] | None = None,
    expected_revision: str | None = None,
    prepared: function_mutations.PreparedFunctionConfiguration | None = None,
) -> dict[str, Any]:
    """Persist a fully valid Function Tool transition behind one revision boundary."""
    started = perf_counter()
    require_agent_config_revision(subentry, expected_revision)
    revision_check_ms = (perf_counter() - started) * 1000
    phase = perf_counter()
    from .helpers import entry_api_provider

    prepared = prepared or function_mutations.prepare_valid_function_configuration(
        subentry.data,
        tools,
        groups,
        extra_updates=extra_updates,
        validated_snapshot=persisted_config_projection(subentry).snapshot,
        provider=entry_api_provider(entry),
    )
    normalized = prepared.persisted
    normalization_ms = (perf_counter() - phase) * 1000
    from .management_ui import _validated_model_request

    _validated_model_request(normalized, entry.data)
    phase = perf_counter()
    from .management_loading_performance import _snapshot_normalized_configuration

    response_data = dict(normalized)
    response_data[CONF_FUNCTION_TOOLS] = prepared.tools
    response_data[CONF_FUNCTION_GROUPS] = prepared.groups
    from .helpers import entry_api_provider

    snapshot = _snapshot_normalized_configuration(
        response_data, validated=True, provider=entry_api_provider(entry)
    )
    response_tools, response_groups = (
        snapshot[CONF_FUNCTION_TOOLS],
        snapshot[CONF_FUNCTION_GROUPS],
    )
    projection_ms = (perf_counter() - phase) * 1000
    phase = perf_counter()
    update_live_subentry(hass, entry, subentry, data=normalized)
    subentry_update_ms = (perf_counter() - phase) * 1000
    phase = perf_counter()
    revision = saved_agent_config_revision(subentry, normalized, subentry.title)
    try:
        seed_persisted_config_projection(entry, subentry, snapshot, revision)
    except Exception:
        _LOGGER.debug(
            "Committed Function configuration could not seed its optional cache"
        )
    projection_ms += (perf_counter() - phase) * 1000
    return {
        "functions": response_tools,
        "function_groups": response_groups,
        "revision": revision,
        "_performance": {
            "revision_check_ms": round(revision_check_ms, 3),
            "normalization_ms": round(normalization_ms, 3),
            "subentry_update_ms": round(subentry_update_ms, 3),
            "post_save_projection_ms": round(projection_ms, 3),
            "live_runtime_update": True,
            "persistence_total_ms": round((perf_counter() - started) * 1000, 3),
        },
    }


def _saved_agent_metadata(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    config: dict[str, Any],
    title: str | None = None,
) -> dict[str, Any]:
    """Optional catalogue status cannot reject an already committed repair."""
    from .management_loading_performance import _agent_snapshot

    try:
        return {
            "agent": _agent_snapshot(hass, entry, subentry, config=config, title=title)
        }
    except Exception as err:
        _LOGGER.warning(
            "Committed Function repair omitted optional agent metadata (%s)",
            type(err).__name__,
        )
        return {}


def _safe_configuration_payload(
    hass: HomeAssistant,
    management_ui: Any,
    management_loading_performance: Any,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    data: dict[str, Any] | None = None,
    title: str | None = None,
    effective: EffectiveFunctionConfiguration | None = None,
) -> dict[str, Any]:
    """Return normal management data plus quarantined Function Tool metadata."""
    from .helpers import entry_api_provider

    provider = entry_api_provider(entry)
    persisted = dict(subentry.data if data is None else data)
    safe, invalid, group_issues, raw_groups, issue = (
        effective
        if effective is not None
        else effective_function_configuration(persisted)
    )
    config = management_loading_performance._snapshot_normalized_configuration(
        safe, provider=provider
    )
    defaults = management_loading_performance._snapshot_normalized_configuration(
        agent_config_defaults()
    )
    return {
        "title": subentry.title if title is None else title,
        "revision": repair_revision(subentry),
        "config": config,
        "defaults": defaults,
        "options": management_ui.agent_config_options(),
        "model_capabilities": management_ui.model_capabilities(
            config.get("azure_model") or config[CONF_CHAT_MODEL],
            provider=provider,
        ),
        "function_types": sorted(FUNCTIONS),
        "function_repair": {
            "invalid_tools": invalid,
            "invalid_count": len(invalid),
            "group_issues": group_issues,
            "persisted_groups": raw_groups,
            "validation_error": issue,
            "isolatable": bool(invalid),
            "tools_valid": not invalid and function_tools_issue(persisted)[1] is None,
            "tools": editable_function_tools(persisted) if not invalid else None,
            **group_collection_repair_metadata(persisted),
        },
    }


def adopt_saved_configuration_revision(
    subentry: ConfigSubentry, persisted: dict[str, Any], response: dict[str, Any]
) -> None:
    """Stamp a prepared baseline, preserving commit evidence if adoption fails."""
    try:
        response["revision"] = saved_agent_config_revision(
            subentry, persisted, response["title"]
        )
    except Exception as err:
        # Function queues require a complete baseline before dependent writes.
        # Keep their existing uncertainty/read-recovery protocol rather than
        # presenting this known write as a definite rejection.
        raise mark_mutation_failure(
            HomeAssistantError(
                "Configuration was saved, but its revision could not be confirmed. "
                "Reload the latest saved settings before continuing."
            ),
            "uncertain",
        ) from err


def seed_saved_repair_state(
    subentry: ConfigSubentry,
    persisted: dict[str, Any],
    state: FunctionConfigurationRepairState | None,
) -> None:
    """Reuse the candidate quarantine analysis only for its committed fields."""
    if state is not None and _same_persisted_function_fields(subentry.data, persisted):
        persisted_config_projection(subentry).repair_state = deepcopy(state)


def safe_configuration_payload(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    *,
    projection: _PersistedProjection | None = None,
) -> dict[str, Any]:
    """Share the existing quarantine read with normal configuration callers."""
    from . import management_loading_performance, management_ui
    from .helpers import entry_api_provider

    provider = entry_api_provider(entry)

    if projection is not None:
        _refresh_catalog_snapshots(projection)
        _refresh_provider_snapshot(projection, provider)
        state, _cache_hit = repair_state_for_projection(projection)
        if state is None:
            raise HomeAssistantError("Function Tools do not require repair")
        if projection.repair_snapshot is None:
            safe = dict(projection.data)
            safe[CONF_FUNCTION_TOOLS] = state.valid
            safe[CONF_FUNCTION_GROUPS] = state.groups
            projection.repair_issues.clear()
            try:
                projection.repair_snapshot = agent_config_model_repair_snapshot(
                    safe,
                    preparsed_function_tools=True,
                    provider=provider,
                    issues=projection.repair_issues,
                )
            except AgentConfigError:
                # Keep the existing Function repair route when another field
                # falls outside the General and Voice Identity repair scope.
                projection.repair_issues.clear()
                projection.repair_snapshot = (
                    management_loading_performance._snapshot_normalized_configuration(
                        safe, validated=True, provider=provider
                    )
                )
        config = deepcopy(projection.repair_snapshot)
        return {
            "title": projection.title,
            "revision": projection.revision,
            "config": config,
            "configuration_repair": dict(projection.repair_issues),
            "defaults": deepcopy(_cached_repair_defaults(catalog_generation())),
            "options": management_ui.agent_config_options(),
            "model_capabilities": management_ui._configuration_model_capabilities(
                config.get("azure_model") or config[CONF_CHAT_MODEL],
                provider=provider,
            ),
            "function_types": sorted(FUNCTIONS),
            "function_repair": {
                "invalid_tools": deepcopy(state.invalid),
                "invalid_count": len(state.invalid),
                "group_issues": deepcopy(state.group_issues),
                "persisted_groups": deepcopy(state.raw_groups),
                "validation_error": state.issue,
                "isolatable": bool(state.invalid),
                "tools_valid": not state.invalid and state.field_updates_allowed,
                "tools": editable_function_tools(dict(subentry.data))
                if not state.invalid
                else None,
                **group_collection_repair_metadata(dict(projection.data)),
            },
        }
    return _safe_configuration_payload(
        hass, management_ui, management_loading_performance, entry, subentry
    )


@lru_cache(maxsize=1)
def _cached_repair_defaults(generation: int = 0) -> dict[str, Any]:
    """Build the unchanged legacy repair defaults projection once."""
    from .management_loading_performance import _snapshot_normalized_configuration

    return _snapshot_normalized_configuration(agent_config_defaults())


def _function_fields_unchanged(
    updates: dict[str, Any], safe_config: dict[str, Any]
) -> bool:
    """Return whether a normal config save left repair-owned fields untouched."""
    tools = updates.get(CONF_FUNCTION_TOOLS, _MISSING)
    if isinstance(tools, str):
        tools = editable_function_tools(updates)
    return (
        tools is _MISSING
        or authored_function_configuration_equal(
            tools, safe_config.get(CONF_FUNCTION_TOOLS)
        )
    ) and (
        CONF_FUNCTION_GROUPS not in updates
        or updates[CONF_FUNCTION_GROUPS] == safe_config.get(CONF_FUNCTION_GROUPS)
    )


def group_collection_is_addressable(raw: Any) -> bool:
    """Share the cheap identity boundary used by repair and catalogue counts."""
    ids = (
        [group.get("id") if isinstance(group, dict) else None for group in raw]
        if isinstance(raw, list)
        else []
    )
    addressable = isinstance(raw, list) and all(
        isinstance(value, str) and value for value in ids
    )
    if addressable:
        addressable = len(ids) == len(set(ids))
    return addressable


def group_collection_repair_metadata(options: dict[str, Any]) -> dict[str, Any]:
    """Expose the complete source when Group identities cannot address each row."""
    raw = options.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS))
    return {
        "group_collection_repair": not group_collection_is_addressable(raw),
        "groups_yaml": dump_yaml(raw, sort_keys=False),
        "guest_allowed_group_ids": deepcopy(
            options.get(CONF_GUEST_ALLOWED_GROUP_IDS, [])
        ),
    }


def _healthy_function_configuration_state(
    options: Any,
) -> FunctionConfigurationRepairState:
    """Keep a recovery editor usable after its first repair becomes healthy."""
    tools = validate_function_tools(parse_configured_function_tools(options))
    raw_groups = options.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS))
    return FunctionConfigurationRepairState(
        tools, [], "", validate_function_groups(raw_groups, tools), [], raw_groups
    )


async def _async_save_group_collection(
    hass: HomeAssistant,
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    state: FunctionConfigurationRepairState | None,
    message: dict[str, Any],
) -> dict[str, Any]:
    """Replace a reviewed Group collection without rewriting Functions or guessing references."""
    from . import management_loading_performance, management_ui

    require_repair_revision(subentry, message.get("revision"))
    operation_revision = repair_revision(subentry)
    if state is None:
        # An acknowledgement may leave newer collection edits in this editor
        # after the first repair made the persisted configuration healthy.
        state = _healthy_function_configuration_state(subentry.data)
    if not state.field_updates_allowed:
        raise HomeAssistantError(
            "Repair the malformed Function Tool collection before replacing Function Groups"
        )
    candidate = message.get("groups")
    if isinstance(candidate, str):
        try:
            candidate = load_authored_config(candidate)
        except yaml.YAMLError as err:
            raise HomeAssistantError("Function Groups must be valid YAML/JSON") from err
    if not isinstance(candidate, list):
        raise HomeAssistantError("Function Groups must be a complete list")
    # Invalid Functions remain repair-owned, but a uniquely named retained
    # Function may keep its Group membership while its implementation is repaired.
    references = [
        *state.valid,
        *(
            {"spec": {"name": item["name"]}}
            for item in state.invalid
            if isinstance(item.get("name"), str) and item["name"]
        ),
    ]
    groups = validate_function_groups(candidate, references)
    raw = dict(subentry.data)
    persisted = {**raw, CONF_FUNCTION_GROUPS: groups}
    existing_references = raw.get(CONF_GUEST_ALLOWED_GROUP_IDS, [])
    if not isinstance(existing_references, list) or not all(
        isinstance(value, str) for value in existing_references
    ):
        if CONF_GUEST_ALLOWED_GROUP_IDS not in message:
            raise HomeAssistantError(
                "Explicit Guest Group references are required to repair malformed saved references"
            )
        existing_references = []
    previous = raw.get(CONF_FUNCTION_GROUPS, [])
    counts: dict[str, int] = {}
    for group in previous if isinstance(previous, list) else []:
        if isinstance(group, dict) and isinstance(group.get("id"), str):
            counts[group["id"]] = counts.get(group["id"], 0) + 1
    group_ids = {group["id"] for group in groups}
    unresolved = any(
        counts.get(value) != 1 or value not in group_ids
        for value in existing_references
    )
    if unresolved and CONF_GUEST_ALLOWED_GROUP_IDS not in message:
        raise HomeAssistantError(
            "Explicit Guest Group references are required to resolve removed or ambiguous Group identifiers"
        )
    if CONF_GUEST_ALLOWED_GROUP_IDS in message:
        selected = message[CONF_GUEST_ALLOWED_GROUP_IDS]
        if (
            not isinstance(selected, list)
            or not all(isinstance(value, str) and value for value in selected)
            or len(selected) != len(set(selected))
        ):
            raise HomeAssistantError(
                "Guest Group references must be a list of unique Group identifiers"
            )
        if set(selected) - group_ids:
            raise HomeAssistantError(
                "Guest Group references contain an unknown Function Group"
            )
        persisted[CONF_GUEST_ALLOWED_GROUP_IDS] = deepcopy(selected)
    after = function_configuration_repair_state(persisted)
    after_groups = after.groups if after is not None else groups
    skills = raw.get(CONF_SKILLS, []) or []
    budget = normalized_function_call_budget(raw) if skills else None
    before_loader = skill_loader_status(
        skills, state.valid, state.groups, max_function_calls=budget
    )
    after_loader = skill_loader_status(
        skills, state.valid, after_groups, max_function_calls=budget
    )
    if not preserves_skill_loader_availability(
        before_loader, after_loader, skills, skills
    ):
        raise HomeAssistantError(
            after_loader.reason or "Selected Skills are not loadable"
        )
    await management_ui._async_validate_configuration_request(
        hass, entry, subentry, safe_function_configuration(persisted)
    )
    await management_ui._async_validate_configuration_dependencies(
        hass, entry, subentry, persisted
    )
    require_repair_revision(subentry, operation_revision)
    payload = _safe_configuration_payload(
        hass,
        management_ui,
        management_loading_performance,
        entry,
        subentry,
        data=persisted,
    )
    payload.update({"valid": True, "errors": {}, "function_groups": deepcopy(groups)})
    update_live_subentry(hass, entry, subentry, data=persisted)
    adopt_saved_configuration_revision(subentry, persisted, payload)
    payload.update(_saved_agent_metadata(hass, entry, subentry, config=persisted))
    return payload


def _prepare_raw_tools(
    entry: ConfigEntry,
    subentry: ConfigSubentry,
    tools: list[Any],
    groups: Any,
    extra_updates: dict[str, Any] | None = None,
) -> tuple[
    dict[str, Any],
    EffectiveFunctionConfiguration,
    FunctionConfigurationRepairState | None,
]:
    """Validate raw replacement data without normalizing untouched siblings."""
    persisted = dict(subentry.data)
    persisted[CONF_FUNCTION_TOOLS] = require_persistable_function_yaml(
        dump_yaml(tools, sort_keys=False)
    )
    persisted[CONF_FUNCTION_GROUPS] = deepcopy(groups)
    if extra_updates:
        persisted.update(deepcopy(extra_updates))
    from .management_ui import _validated_model_request

    candidate_state = function_configuration_repair_state(persisted)
    if candidate_state is not None and not candidate_state.field_updates_allowed:
        # Recovery can retain individually invalid siblings, but must not commit
        # new collection conflicts that hide every usable Tool in the fallback.
        raise AgentConfigError(CONF_FUNCTION_TOOLS, candidate_state.issue)
    effective = effective_function_configuration_from_state(persisted, candidate_state)
    _validated_model_request(effective.config, entry.data)
    return persisted, effective, candidate_state


def _replace_group_function_name(
    groups: Any, old_name: str | None, new_name: str
) -> Any:
    """Retain group assignment when a repaired Function Tool is renamed."""
    updated = deepcopy(groups)
    if old_name is None or old_name == new_name or not isinstance(updated, list):
        return updated
    for group in updated:
        if not isinstance(group, dict) or not isinstance(group.get("functions"), list):
            continue
        group["functions"] = [
            new_name if name == old_name else name for name in group["functions"]
        ]
    return updated


def _remove_group_function_name(groups: Any, name: str | None) -> Any:
    """Remove references when a quarantined Function Tool is explicitly deleted."""
    updated = deepcopy(groups)
    if name is None or not isinstance(updated, list):
        return updated
    for group in updated:
        if not isinstance(group, dict) or not isinstance(group.get("functions"), list):
            continue
        group["functions"] = [item for item in group["functions"] if item != name]
    return updated


async def async_function_repair(
    hass: HomeAssistant,
    user_id: str,
    is_admin: bool,
    message: dict[str, Any],
) -> dict[str, Any]:
    """Expose repair plus a tolerant management seam for invalid Function Tools."""
    from . import management_loading_performance, management_ui

    management_ui._require_admin(is_admin)
    entry_id = message.get("entry_id")
    subentry_id = message.get("subentry_id")
    if not isinstance(entry_id, str) or not isinstance(subentry_id, str):
        raise HomeAssistantError("entry_id and subentry_id are required")
    entry, subentry = management_ui.entry_and_agent(hass, entry_id, subentry_id)
    action = message.get("action")
    if action == "delete_one":
        state, _ = repair_state_for_projection(persisted_config_projection(subentry))
    else:
        state = function_configuration_repair_state(dict(subentry.data))
    if action == "save_groups":
        return await _async_save_group_collection(hass, entry, subentry, state, message)
    if state is None:
        if action != "save":
            raise HomeAssistantError("Function Tools do not require repair")
        state = _healthy_function_configuration_state(subentry.data)
    issue = state.issue

    if action == "configuration_get":
        return _safe_configuration_payload(
            hass, management_ui, management_loading_performance, entry, subentry
        )

    if action in {"configuration_validate", "configuration_save"}:
        # Both routes admit the same field-only candidate. This is a display/
        # validation projection; the save branch still projects owned fields
        # onto the raw source after its awaited checks and revision guard.
        if action == "configuration_save":
            if message.get("revision") is not None:
                require_repair_revision(subentry, message["revision"])
            operation_revision = repair_revision(subentry)
        updates = message.get("config", {})
        if not isinstance(updates, dict):
            raise HomeAssistantError("config must be an object")
        if not state.field_updates_allowed:
            return {
                "valid": False,
                "errors": {
                    CONF_FUNCTION_TOOLS: "Repair the whole Function Tool collection before changing unrelated settings"
                },
            }
        # Compare only the quarantined fields. Projecting the entire old
        # configuration here can prevent explicit repair of a damaged policy.
        if updates.keys() & {
            CONF_FUNCTION_TOOLS,
            CONF_FUNCTION_GROUPS,
        } and not _function_fields_unchanged(
            updates,
            {CONF_FUNCTION_TOOLS: state.valid, CONF_FUNCTION_GROUPS: state.groups},
        ):
            return {
                "valid": False,
                "errors": {
                    CONF_FUNCTION_TOOLS: "Repair invalid Function Tools before editing Function Tools or Function Groups"
                },
            }
        safe_base = safe_function_configuration(dict(subentry.data))
        filtered = {
            key: value
            for key, value in updates.items()
            if key not in {CONF_FUNCTION_TOOLS, CONF_FUNCTION_GROUPS}
        }

    from .helpers import entry_api_provider

    if action == "configuration_validate":
        result = management_ui._validation_result(
            lambda: agent_config_snapshot(
                merge_agent_config(
                    safe_base, filtered, provider=entry_api_provider(entry)
                ),
                provider=entry_api_provider(entry),
            )
        )
        if result["valid"]:
            try:
                await management_ui._async_validate_configuration_users(
                    hass, subentry, filtered, result["config"]
                )
                await management_ui._async_validate_configuration_request(
                    hass, entry, subentry, result["config"], user_id
                )
            except AgentConfigError as err:
                return {
                    "valid": False,
                    "errors": {err.field: str(err).split(": ", 1)[-1]},
                }
            except HomeAssistantError as err:
                return {"valid": False, "errors": {"api_mode": str(err)}}
            result["model_capabilities"] = model_capabilities(
                str(
                    result["config"].get("azure_model")
                    or result["config"][CONF_CHAT_MODEL]
                ),
                provider=entry_api_provider(entry),
            )
        return result

    if action == "configuration_save":
        from .model_catalog_manager import require_current_configuration_catalogue

        model_generation = catalog_generation()
        if filtered.keys() & (GUEST_V2_FIELDS | {CONF_GUEST_MODE_ENABLED}):
            management_ui._require_guest_policy_repair(
                subentry, filtered, confirm=message.get("confirm")
            )
        provider = entry_api_provider(entry)
        validation = management_ui._validation_result(
            lambda: merge_agent_config(safe_base, filtered, provider=provider)
        )
        if not validation.get("valid"):
            return validation
        normalized = validation["config"]
        await management_ui._async_validate_configuration_request(
            hass, entry, subentry, normalized, user_id
        )
        try:
            await management_ui._async_validate_configuration_users(
                hass, subentry, filtered, normalized
            )
        except AgentConfigError as err:
            return {"valid": False, "errors": {err.field: str(err).split(": ", 1)[-1]}}
        require_repair_revision(subentry, operation_revision)
        require_current_configuration_catalogue(hass, model_generation)
        persisted = project_agent_config_updates(
            subentry.data, filtered, normalized, provider=provider
        )

        requested_title = message.get("title")
        if requested_title is not None:
            if not isinstance(requested_title, str) or not requested_title.strip():
                return {"valid": False, "errors": {"title": "must not be empty"}}
            try:
                requested_title = validate_agent_title(requested_title)
            except HomeAssistantError as err:
                return {"valid": False, "errors": {"title": str(err)}}
        saved_title = (
            requested_title.strip()
            if isinstance(requested_title, str)
            else subentry.title
        )
        response = _safe_configuration_payload(
            hass,
            management_ui,
            management_loading_performance,
            entry,
            subentry,
            data=persisted,
            title=saved_title,
        )
        response.update(
            {
                "valid": True,
                "errors": {},
            }
        )
        async with async_saved_configuration(
            hass,
            entry,
            subentry,
            data=persisted,
            title=requested_title,
            updated_fields=filtered,
        ):
            adopt_saved_configuration_revision(subentry, persisted, response)
            response.update(
                _saved_agent_metadata(
                    hass, entry, subentry, config=persisted, title=saved_title
                )
            )
        return response

    if action == "get":
        payload = _safe_configuration_payload(
            hass, management_ui, management_loading_performance, entry, subentry
        )
        repair = payload["function_repair"]
        return {
            "tools": editable_function_tools(dict(subentry.data)),
            "invalid_tools": repair["invalid_tools"],
            "group_issues": repair["group_issues"],
            "validation_error": issue,
            "revision": payload["revision"],
            **group_collection_repair_metadata(dict(subentry.data)),
        }

    if action in {"save_one", "delete_one"}:
        require_repair_revision(subentry, message.get("revision"))
        operation_revision = repair_revision(subentry)
        editable = editable_function_tools(dict(subentry.data))
        index = message.get("index")
        if not isinstance(editable, list) or type(index) is not int:
            raise HomeAssistantError("A valid Function Tool index is required")
        if index < 0 or index >= len(editable):
            raise HomeAssistantError(
                "The Function Tool changed position; reload and try again"
            )
        if not state.field_updates_allowed:
            raise HomeAssistantError(
                "Saved Function Tools cannot be isolated safely; repair the whole collection first"
            )
        current = editable[index]
        old_name = None
        if isinstance(current, dict) and isinstance(current.get("spec"), dict):
            candidate_name = current["spec"].get("name")
            if isinstance(candidate_name, str):
                old_name = candidate_name
        groups = subentry.data.get(CONF_FUNCTION_GROUPS, DEFAULT_FUNCTION_GROUPS)

        if action == "delete_one":
            deletion = (
                await management_ui._function_delete_dependencies(
                    hass, entry, subentry, old_name
                )
                if old_name
                else None
            )
            editable.pop(index)
            require_repair_revision(subentry, operation_revision)
            persisted, effective, candidate_state = _prepare_raw_tools(
                entry,
                subentry,
                editable,
                _remove_group_function_name(groups, old_name),
            )
            if deletion is not None:
                deletion.require_current()
            payload = _safe_configuration_payload(
                hass,
                management_ui,
                management_loading_performance,
                entry,
                subentry,
                data=persisted,
                effective=effective,
            )
            update_live_subentry(hass, entry, subentry, data=persisted)
            adopt_saved_configuration_revision(subentry, persisted, payload)
            try:
                seed_saved_repair_state(subentry, persisted, candidate_state)
            except Exception:
                _LOGGER.debug(
                    "Committed Function repair could not seed its optional cache"
                )
        else:
            candidate = message.get("tool")
            if not isinstance(candidate, dict):
                raise HomeAssistantError("tool must be an object")
            validated_tool = validate_function_tools([candidate])[0]
            new_name = validated_tool["spec"]["name"]
            for sibling_index, sibling in enumerate(editable):
                if sibling_index == index or not isinstance(sibling, dict):
                    continue
                spec = sibling.get("spec")
                if isinstance(spec, dict) and spec.get("name") == new_name:
                    raise HomeAssistantError(f"Function Tool {new_name} already exists")
            editable[index] = validated_tool
            original_data = deepcopy(dict(subentry.data))
            rules = None
            rule_references = []
            extra_updates = {}
            if old_name and old_name != new_name:
                rules, _references = await management_ui._function_reference_state(
                    hass, entry_id, subentry_id, subentry.data, old_name
                )
                rule_references = _references.get("request_rules", [])
                rules_revision = rules.revision()
                extra_updates[CONF_GUEST_ALLOWED_FUNCTION_NAMES] = [
                    new_name if name == old_name else name
                    for name in subentry.data.get(CONF_GUEST_ALLOWED_FUNCTION_NAMES, [])
                ]
            require_repair_revision(subentry, operation_revision)
            await management_ui._async_validate_configuration_dependencies(
                hass,
                entry,
                subentry,
                {**subentry.data, CONF_FUNCTION_TOOLS: editable},
                renamed_function=(old_name, new_name)
                if old_name and old_name != new_name
                else None,
                rules_manager=rules,
            )
            require_repair_revision(subentry, operation_revision)
            persisted, effective, _candidate_state = _prepare_raw_tools(
                entry,
                subentry,
                editable,
                _replace_group_function_name(groups, old_name, new_name),
                extra_updates,
            )
            payload = _safe_configuration_payload(
                hass,
                management_ui,
                management_loading_performance,
                entry,
                subentry,
                data=persisted,
                effective=effective,
            )
            update_live_subentry(hass, entry, subentry, data=persisted)
            adopt_saved_configuration_revision(subentry, persisted, payload)
            persisted_revision = payload["revision"]
            if rules is not None:
                assert old_name is not None
                from .function_dependency_integrity import async_finish_function_rename

                def rollback_configuration() -> None:
                    require_repair_revision(subentry, persisted_revision)
                    update_live_subentry(hass, entry, subentry, data=original_data)

                await async_finish_function_rename(
                    rules,
                    old_name,
                    new_name,
                    expected_rules_revision=rules_revision,
                    original_references=rule_references,
                    rollback_configuration=rollback_configuration,
                )

        payload.update(
            _saved_agent_metadata(
                hass, entry, subentry, config=persisted, title=payload["title"]
            )
        )
        return payload

    if action != "save":
        raise HomeAssistantError(f"Unknown Function Tool repair action: {action}")

    require_repair_revision(subentry, message.get("revision"))
    operation_revision = repair_revision(subentry)
    candidate = message.get("tools")
    if not isinstance(candidate, (str, list)):
        raise HomeAssistantError("tools must be a list or YAML/JSON text")
    validated_tools = validate_function_tools(candidate)
    # Bulk Tool repair owns Tools only. Validate surviving usable Groups against
    # the proposed Tools while retaining unrelated raw Group damage for repair.
    validate_function_groups(state.groups, validated_tools)

    persisted = dict(subentry.data)
    persisted[CONF_FUNCTION_TOOLS] = require_persistable_function_yaml(
        dump_yaml(validated_tools, sort_keys=False)
    )
    after = function_configuration_repair_state(persisted)
    after_groups = (
        after.groups
        if after is not None
        else validate_function_groups(
            persisted.get(CONF_FUNCTION_GROUPS, DEFAULT_FUNCTION_GROUPS),
            validated_tools,
        )
    )
    skills = persisted.get(CONF_SKILLS, []) or []
    budget = normalized_function_call_budget(persisted) if skills else None
    before_loader = skill_loader_status(
        skills, state.valid, state.groups, max_function_calls=budget
    )
    after_loader = skill_loader_status(
        skills, validated_tools, after_groups, max_function_calls=budget
    )
    # A collection-wide failure exposes no usable Tools. Its explicit repair
    # may retain an inactive selection without forcing a loader to be enabled.
    # Healthy/isolatable baselines still cannot lose a working dependency.
    if state.field_updates_allowed and not preserves_skill_loader_availability(
        before_loader, after_loader, skills, skills
    ):
        raise HomeAssistantError(
            after_loader.reason or "Selected Skills are not loadable"
        )
    await management_ui._async_validate_configuration_request(
        hass, entry, subentry, safe_function_configuration(persisted)
    )
    await management_ui._async_validate_configuration_dependencies(
        hass, entry, subentry, persisted
    )
    require_repair_revision(subentry, operation_revision)
    payload = _safe_configuration_payload(
        hass,
        management_ui,
        management_loading_performance,
        entry,
        subentry,
        data=persisted,
    )
    payload.update(
        {
            "valid": True,
            "tools": deepcopy(validated_tools),
        }
    )
    update_live_subentry(hass, entry, subentry, data=persisted)
    adopt_saved_configuration_revision(subentry, persisted, payload)
    payload.update(
        _saved_agent_metadata(
            hass, entry, subentry, config=persisted, title=payload["title"]
        )
    )
    return payload
