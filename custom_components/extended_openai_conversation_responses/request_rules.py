"""Fast local Request Rules for conversation routing."""

from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import suppress
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from heapq import nsmallest
import json
import logging
import re
from time import monotonic
from typing import Any, Literal, NamedTuple, cast
import unicodedata
from urllib.parse import quote
from uuid import uuid4

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Context, Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import condition as ha_condition, config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.script_variables import ScriptVariables
from homeassistant.helpers.storage import get_internal_store_manager
from homeassistant.helpers.template import RenderInfo, Template, is_template_string
from homeassistant.helpers.trace import StopReason, script_execution_cv

from .agent_maintenance import get_agent_maintenance_gate
from .const import (
    CONF_CHAT_MODEL,
    CONF_REASONING_EFFORT,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    DOMAIN,
    SERVICE_CALL_FUNCTION,
)
from .conversation_requests import ConversationRequests, ConversationRequestToken
from .exceptions import EffectOutcomeUnknown, EffectResultUnavailable
from .functions.script import _AuthorizedScriptHass
from .guest_mode import (
    GUEST_MODE_UNAVAILABLE,
    GuestCapabilityPolicy,
    GuestModeDenied,
    guest_arguments_allowed_runtime,
)
from .ha_llm_tools import ToolSnapshot
from .ha_typing_compat import UNDEFINED
from .helpers import (
    api_provider_from_data,
    get_model_config,
    get_reasoning_effort_options,
)
from .model_catalog import all_reasoning_efforts
from .operation_settlement import async_settle_owned_operation
from .operational_errors import log_handled_failure
from .persistence_hardening import (
    StorageRepairRequired,
    _async_repair_private_store_mode,
    _async_settle_transactional_save,
)
from .read_only import READ_ONLY_DENIAL, read_only_enabled
from .request_rule_patterns import (
    MAX_AGENT_PATTERN_STATES,
    RESERVED_CAPTURE_NAMES,
    CompiledSentencePattern,
    MatchBudget,
    PatternMatch,
    PreparedSentenceText,
    SentenceMatchInputLimitError,
    SentenceMatchLimitError,
    SentencePatternError,
    compile_sentence_pattern,
    prepare_match_text,
    sentence_capture_names,
    validate_match_input,
)
from .retrieval_text import word_character_projection
from .script_lifecycle import async_cleanup_script, async_run_script
from .script_payload import effective_service_payload, is_function_service_action
from .script_structure import (
    MAX_SCRIPT_DEPTH as MAX_SCRIPT_DEPTH,
    MAX_SCRIPT_NODES as MAX_SCRIPT_NODES,
    ScriptRewriteKind,
    iter_script_actions,
    normalize_script_containers as _normalize_script_containers,
    rewrite_script_actions,
    script_selector_fields,
)
from .shortcut_actions import (
    SHORTCUT_VERSION,
    SHORTCUT_VERSION_FIELD,
    async_run_shortcut,
    shortcut_records,
)
from .storage_namespaces import REQUEST_RULES_PREFIX as STORAGE_KEY_PREFIX
from .strict_store import PropagatingWriteStore
from .template_diagnostics import private_template_diagnostics

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 7
FUNCTION_RESPONSE_VERSION = 2
FUNCTION_RESPONSE_VERSION_FIELD = "function_response_version"
_RETIRED_FUNCTION_RESULT_FIELDS = frozenset({"result_alias", "step_id"})
REQUEST_RULES_UNAVAILABLE = (
    "Request Rules persistence is unavailable; retry after storage recovery"
)

MAX_RULES = 500
MAX_PHRASES = 25
MAX_ACTIONS = 20
MAX_RULE_NAME_LENGTH = 120
MAX_CUSTOM_AI_INPUT_CHARS = 2048
MAX_EXPANDED_AI_INPUT_CHARS = 4096
_MAX_INACTIVE_ROUTING_SESSIONS = 512
MATCH_TYPES = ("equals", "starts_with", "ends_with", "contains", "sentence_pattern")
ACTION_TYPES = ("local_action", "model_routing")
SLOT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
SLOT_REFERENCE = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]{0,63})\}(?!\})")
RETIRED_RESULT_REFERENCE = re.compile(
    r"(?<!\{)\{[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_0-9][A-Za-z0-9_]*)+\}(?!\})"
)
JINJA_SLOT_REFERENCE = re.compile(
    r"\{\{\s*(?:request\.slots\.([A-Za-z_][A-Za-z0-9_]{0,63})"
    r"|request\.slots\['([A-Za-z_][A-Za-z0-9_]{0,63})'\]"
    r'|request\.slots\["([A-Za-z_][A-Za-z0-9_]{0,63})"\]'
    r"|([A-Za-z_][A-Za-z0-9_]{0,63}))\s*\}\}"
)
DETERMINISTIC_CAPTURE_REFERENCE = re.compile(
    JINJA_SLOT_REFERENCE.pattern
    + "|"
    + SLOT_REFERENCE.pattern
    + r"|(?P<template_marker>\{\{|\{%|\{#)"
)
ROUTING_SCOPES = ("request", "conversation")
_REQUEST_RESET_SENTINEL = "__request_rule_reset__"
DEFAULT_MATCHING = {
    "word_forms": True,
    "wording_alternatives": True,
}

# Phrase mappings are deliberately small and directional. Both sides normalize to
# the same canonical wording, which keeps matching predictable and extensible.
DEFAULT_WORDING_GROUPS: tuple[dict[str, Any], ...] = (
    {"canonical": "turn on", "alternatives": ["switch on"]},
    {"canonical": "turn off", "alternatives": ["switch off"]},
    {"canonical": "close", "alternatives": ["shut"]},
    {"canonical": "tv", "alternatives": ["television"]},
    {"canonical": "increase", "alternatives": ["raise", "turn up"]},
    {"canonical": "decrease", "alternatives": ["lower", "turn down"]},
)
SENSITIVE_DOMAINS = {"lock", "alarm_control_panel"}
SENSITIVE_SERVICES = frozenset(
    {
        "cover.toggle",
        "cover.set_cover_position",
        "cover.set_cover_tilt_position",
        "valve.open_valve",
        "valve.close_valve",
        "valve.toggle",
        "valve.set_valve_position",
        "homeassistant.restart",
        "homeassistant.stop",
    }
)
RequestRuleFunctionExecutor = Callable[[str, dict[str, Any]], Awaitable[Any]]
_GUARD_SERVICE = "request_rule_guard"


class _NativeActionDenied(GuestModeDenied, TemplateError):
    """Fatal authorization failure, never recoverable service/condition failure.

    HA exempts preparation errors from continue_on_error. Unlike ConditionError,
    this category also propagates out of native choose/if condition handlers.
    """


@dataclass(slots=True)
class RuleActionExecution:
    """One native script's callbacks, inherited by its child script tasks."""

    function_executor: RequestRuleFunctionExecutor | None = None
    authorize_action: Callable[[Mapping[str, Any]], None] | None = None
    effect_error: EffectOutcomeUnknown | EffectResultUnavailable | None = None


_NO_RULE_ACTION = RuleActionExecution()
_ACTIVE_RULE_ACTION: ContextVar[RuleActionExecution] = ContextVar(
    "request_rule_action_execution", default=_NO_RULE_ACTION
)


@dataclass(frozen=True, slots=True)
class RuleMatch:
    """The single winning rule and how it matched."""

    rule: dict[str, Any]
    phrase: str
    fuzzy: bool
    score: float
    slots: dict[str, str] = field(default_factory=dict)
    slot_spans: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CompiledPhrase:
    """One normalized phrase or compiled ExtendedOpenAI sentence pattern."""

    original: str
    normalized: str | None = None
    sentence_pattern: CompiledSentencePattern | None = None


type _CompiledMatch = tuple[dict[str, Any], dict[str, Any], CompiledPhrase]


@dataclass(frozen=True, slots=True)
class _MatchingSnapshot:
    """One privately owned generation, published only after compilation finishes."""

    phrases: tuple[_CompiledMatch, ...]
    wording_groups: tuple[dict[str, Any], ...]
    deterministic: tuple[_CompiledMatch, ...] = ()


def _match_compiled_sentence(
    compiled: CompiledPhrase,
    prepared: PreparedSentenceText,
    budget: MatchBudget,
) -> PatternMatch | None:
    """Match one compiled sentence pattern with the shared request budget."""
    if compiled.sentence_pattern is None:
        return None
    return compiled.sentence_pattern.match_prepared(prepared, budget)


@dataclass(frozen=True, slots=True)
class RuleEvaluation:
    """Result of evaluating one utterance."""

    match: RuleMatch
    consume: bool
    response: str | None = None
    request_override: dict[str, str] | None = None
    successful: bool = True
    provider_input: str | None = None
    terminal: bool = False
    accepted_power_key: str | None = field(default=None, repr=False)


class _MatchCursor:
    """Continue one immutable matcher snapshot without revisiting earlier phrases."""

    def __init__(self, snapshot: _MatchingSnapshot, text: str) -> None:
        validate_match_input(text)
        self.snapshot = snapshot
        self.text = text
        self.position = 0
        self.normalized: dict[tuple[bool, bool], str] = {}
        self.sentence_text: PreparedSentenceText | None = None
        self.budget = MatchBudget()
        self.seen: set[str] = set()

    def _candidate(self, settings: dict[str, Any]) -> str:
        key = (
            bool(settings.get("word_forms")),
            bool(settings.get("wording_alternatives")),
        )
        if key not in self.normalized:
            self.normalized[key] = normalize_text(
                self.text, settings, self.snapshot.wording_groups
            )
        return self.normalized[key]

    def next_match(self) -> RuleMatch | None:
        """Return the next deterministic candidate in global rule order."""
        phrases = self.snapshot.deterministic
        while self.position < len(phrases):
            rule, settings, compiled = phrases[self.position]
            self.position += 1
            if rule["id"] in self.seen:
                continue
            if compiled.sentence_pattern is not None:
                if self.sentence_text is None:
                    self.sentence_text = prepare_match_text(self.text)
                match = _match_compiled_sentence(
                    compiled, self.sentence_text, self.budget
                )
                if match is not None:
                    self.seen.add(rule["id"])
                    return RuleMatch(
                        rule,
                        compiled.original,
                        False,
                        100.0,
                        match.captures,
                        match.capture_spans,
                    )
            elif _deterministic_match(
                self._candidate(settings),
                cast(str, compiled.normalized),
                rule["match_type"],
            ):
                self.seen.add(rule["id"])
                return RuleMatch(rule, compiled.original, False, 100.0)
        return None


class RequestRuleStore(PropagatingWriteStore):
    """Versioned private Home Assistant storage."""

    _null_payload_label = "Request Rules"

    def __init__(self, hass: HomeAssistant, version: int, key: str) -> None:
        """Initialize private, atomic Request Rule storage."""
        super().__init__(hass, version, key, private=True, atomic_writes=True)

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Migrate additive Request Rule storage changes."""
        if old_data is None:
            self._raise_null_payload_repair()
        if old_major_version == 1:
            return {
                "wording_groups": _copy_wording_groups(DEFAULT_WORDING_GROUPS),
                **old_data,
            }
        if old_major_version in {2, 3, 4, 5, 6}:
            return old_data
        raise NotImplementedError


def _normalize_legacy_consumed_request_scope(value: Any) -> tuple[Any, bool]:
    """Preserve complete routing commands saved with now-meaningless request scope."""
    if not isinstance(value, Mapping):
        return value, False
    if value.get("action_type", "local_action") != "model_routing":
        return value, False
    if value.get("match_type", "equals") not in ("equals", "sentence_pattern"):
        return value, False
    action = value.get("action")
    if (
        not isinstance(action, Mapping)
        or "continue_to_ai" in action
        or value.get("continue_matching") is True
        or action.get("scope", "request") != "request"
    ):
        return value, False
    normalized = deepcopy(dict(value))
    normalized["action"] = {**dict(action), "scope": "conversation"}
    return normalized, True


class _NativeConditions:
    """Own HA checkers and their native disabled-condition semantics."""

    def __init__(self, config: list[Any]) -> None:
        self.config = deepcopy(config)
        self._checkers: list[Any] = []

    @classmethod
    async def async_create(
        cls, hass: HomeAssistant, config: list[Any]
    ) -> _NativeConditions:
        conditions = cls(config)
        try:
            for raw in config:
                # Persisted time bounds and templates still need HA normalization.
                checked = cv.CONDITION_SCHEMA(deepcopy(raw))
                checked = await ha_condition.async_validate_condition_config(
                    hass, checked
                )
                conditions._checkers.append(
                    await cls._async_create_checker(hass, checked)
                )
        except BaseException:
            conditions.async_unload()
            raise
        return conditions

    @classmethod
    async def _async_create_checker(
        cls, hass: HomeAssistant, config: dict[str, Any]
    ) -> Any:
        # Core's object-based compound factories don't own their partially
        # initialized children if a later child fails. Older callable-based
        # factories have no checker lifecycle to manage.
        checker_name = {
            "and": "AndConditionChecker",
            "or": "OrConditionChecker",
            "not": "NotConditionChecker",
        }.get(config.get("condition", ""))
        checker_type = (
            getattr(ha_condition, checker_name, None) if checker_name else None
        )
        if checker_type is None:
            return await ha_condition.async_from_config(hass, config)
        enabled = config.get("enabled", True)
        if isinstance(enabled, Template):
            try:
                enabled = enabled.async_render(limited=True)
            except TemplateError as err:
                raise HomeAssistantError(
                    f"Error rendering condition enabled template: {err}"
                ) from err
        if not enabled:
            return await ha_condition.async_from_config(
                hass, {**config, "enabled": False}
            )
        children = cls([])
        try:
            for child in config["conditions"]:
                children._checkers.append(await cls._async_create_checker(hass, child))
            checker = checker_type(hass, children._checkers)
            await checker.async_setup()
        except BaseException:
            children.async_unload()
            raise
        return checker

    def check(self, hass: HomeAssistant, variables: dict[str, Any]) -> bool:
        for checker in self._checkers:
            check = getattr(checker, "async_check", None)
            outcome = (
                check(variables=variables)
                if callable(check)
                else checker(hass, variables)
            )
            # HA returns None for disabled conditions; only False rejects an AND.
            if outcome is False:
                return False
        return True

    def async_unload(self) -> None:
        checkers, self._checkers = self._checkers, []
        for checker in checkers:
            unload = getattr(checker, "async_unload", None)
            if callable(unload):
                try:
                    unload()
                except Exception as err:
                    log_handled_failure(
                        _LOGGER, "Request Rule condition cleanup failed", err
                    )


def _has_tracked_duration(condition: Any) -> bool:
    """Find native duration options, including inside compound conditions."""
    if not isinstance(condition, Mapping) or condition.get("enabled") is False:
        return False
    options = condition.get("options")
    if isinstance(options, Mapping) and options.get("for"):
        return True
    # HA accepts shorthand keys and a list under `condition`, as well as a
    # single child mapping under the compound keys.
    children = condition.get(
        "conditions", condition.get("and", condition.get("or", condition.get("not")))
    )
    if children is None and isinstance(condition.get("condition"), list):
        children = condition["condition"]
    return any(_has_tracked_duration(child) for child in cv.ensure_list(children))


class RequestRules:
    """Concurrency-safe persisted rules with precomputed matcher state."""

    def __init__(
        self,
        store: RequestRuleStore,
        on_change: Callable[[], None] | None = None,
        *,
        hass: HomeAssistant | None = None,
    ) -> None:
        self._hass = hass
        self._store = store
        self._on_change = on_change
        self._rules: list[dict[str, Any]] = []
        self._opaque_fields: dict[str, Any] = {}
        self._committed_opaque_fields: dict[str, Any] = {}
        self._defaults = dict(DEFAULT_MATCHING)
        self._wording_groups = _copy_wording_groups(DEFAULT_WORDING_GROUPS)
        self._groups: list[dict[str, str]] = []
        self._matching_snapshot = _MatchingSnapshot((), ())
        self._committed_matching_snapshot = self._matching_snapshot
        self._condition_checkers: dict[str, _NativeConditions] = {}
        self._condition_lock = asyncio.Lock()
        self._condition_epoch = 0
        self._unsubscribe_stop: Callable[[], None] | None = None
        self._diagnostics: dict[str, str] = {}
        self._wording_diagnostics: dict[str, int] = {}
        self._committed_diagnostics = self._diagnostics
        self._committed_wording_diagnostics = self._wording_diagnostics
        self._lock = asyncio.Lock()
        self._initialized = False
        self._retired = False
        self._repair_required = False
        self._routing_repair_required = False
        self._committed_state: dict[str, Any] | None = None
        self._generation = 0
        self._revision_generation = 0
        self._committed_revision_generation = 0

    def _discard_condition_checkers(self, rule_id: str | None = None) -> None:
        keys = list(self._condition_checkers) if rule_id is None else [rule_id]
        for key in keys:
            if conditions := self._condition_checkers.pop(key, None):
                conditions.async_unload()

    def async_unload(self) -> None:
        """Release native subscriptions when this manager generation retires."""
        self._condition_epoch += 1
        self._discard_condition_checkers()
        if self._unsubscribe_stop is not None:
            self._unsubscribe_stop()
            self._unsubscribe_stop = None

    def _require_current_owner(self) -> None:
        if self._retired:
            raise HomeAssistantError(
                "Request Rules were reloaded; retry with the current assistant"
            )

    async def async_retire(self) -> None:
        """Fence detached users, then drain writes before replacement is possible."""
        self._retired = True
        self._initialized = False
        self._generation += 1
        async with self._lock:
            self.async_unload()

    async def async_initialize(self, *, persist_migrations: bool = True) -> None:
        """Load stored rules while preserving newly unsupported patterns for repair."""
        async with self._lock:
            self._require_current_owner()
            if self._initialized:
                return
            try:
                if persist_migrations:
                    await _async_repair_private_store_mode(self._store)
                stored = await self._store.async_load()
                self._require_current_owner()
                migrated = False
                self._repair_required = False
                self._routing_repair_required = False
                raw_rules: Sequence[Any] = ()
                if stored is None:
                    pass
                elif not isinstance(stored, Mapping):
                    _LOGGER.warning(
                        "Request Rules routing unavailable: malformed storage container; "
                        "original store preserved"
                    )
                    self._repair_required = self._routing_repair_required = True
                else:
                    generation = stored.get("revision_generation", 0)
                    if type(generation) is int and generation >= 0:
                        self._revision_generation = generation
                    else:
                        migrated = True
                        self._repair_required = True
                    self._opaque_fields = {
                        key: deepcopy(value)
                        for key, value in stored.items()
                        if key
                        not in {
                            "defaults",
                            "wording_groups",
                            "groups",
                            "rules",
                            "revision_generation",
                        }
                    }
                    try:
                        self._groups = validate_rule_groups(stored.get("groups", []))
                    except ValueError:
                        _LOGGER.warning("Ignoring invalid stored Request Rule groups")
                        migrated = True
                        self._repair_required = True
                    try:
                        self._defaults = validate_matching_settings(
                            stored.get("defaults", DEFAULT_MATCHING)
                        )
                        migrated = migrated or self._defaults != stored.get(
                            "defaults", DEFAULT_MATCHING
                        )
                    except ValueError:
                        _LOGGER.warning("Stored Request Rule defaults require repair")
                        migrated = True
                        self._repair_required = self._routing_repair_required = True
                    try:
                        self._wording_groups = validate_wording_groups(
                            stored.get("wording_groups", DEFAULT_WORDING_GROUPS),
                            strict=False,
                        )
                    except ValueError:
                        _LOGGER.warning(
                            "Stored Request Rule wording groups require repair"
                        )
                        migrated = True
                        self._repair_required = self._routing_repair_required = True
                    stored_rules = stored.get("rules", [])
                    if not isinstance(stored_rules, Sequence) or isinstance(
                        stored_rules, (str, bytes)
                    ):
                        _LOGGER.warning(
                            "Request Rules routing unavailable: malformed rules list; "
                            "original store preserved"
                        )
                        self._repair_required = self._routing_repair_required = True
                    else:
                        if len(stored_rules) > MAX_RULES:
                            _LOGGER.warning(
                                "Stored Request Rules exceed the supported limit; "
                                "keeping the first %d",
                                MAX_RULES,
                            )
                            migrated = True
                            self._repair_required = True
                        raw_rules = stored_rules[:MAX_RULES]

                seen_ids: set[str] = set()
                known_group_ids = {group["id"] for group in self._groups}
                for raw in raw_rules:
                    try:
                        candidate, scope_migrated = (
                            _normalize_legacy_consumed_request_scope(raw)
                        )
                        if scope_migrated:
                            _LOGGER.warning(
                                "Migrating stored complete Request Rule %s from request "
                                "scope to conversation scope",
                                raw.get("id", "<unknown>")
                                if isinstance(raw, Mapping)
                                else "<unknown>",
                            )
                            migrated = True
                        validated = validate_rule(
                            candidate,
                            validate_sentence_pattern=False,
                            validate_script_schema=False,
                            allow_legacy_matching=True,
                            allow_legacy_routing=True,
                            allow_empty_normalized_phrases=True,
                        )
                        if validated["id"] in seen_ids:
                            _LOGGER.warning(
                                "Ignoring duplicate stored Request Rule id: %s",
                                validated["id"],
                            )
                            migrated = True
                            self._repair_required = True
                            continue
                        seen_ids.add(validated["id"])
                        if (
                            validated.get("group_id") is not None
                            and validated["group_id"] not in known_group_ids
                        ):
                            self._repair_required = True
                        self._rules.append(validated)
                        migrated = migrated or validated != raw
                    except (TypeError, ValueError) as err:
                        log_handled_failure(
                            _LOGGER,
                            f"Ignoring invalid stored Request Rule in store={getattr(self._store, 'key', 'unknown')}",
                            err,
                        )
                        migrated = True
                        self._repair_required = True
                migrated = await self._async_sort_and_compile() or migrated
                if self._repair_required:
                    _LOGGER.warning(
                        "Request Rules store=%s needs repair; %d validated rules kept in memory. Automatic rewrites are suspended",
                        getattr(self._store, "key", "unknown"),
                        len(self._rules),
                    )
                if persist_migrations and migrated and not self._repair_required:
                    await self._async_save_locked(reconcile_failure=False)
                self._require_current_owner()
                self._remember_committed_state()
                self._initialized = True
                await self._async_sync_condition_checkers()
            except BaseException:
                self._discard_condition_checkers()
                self._defaults = dict(DEFAULT_MATCHING)
                self._wording_groups = deepcopy(list(DEFAULT_WORDING_GROUPS))
                self._groups = []
                self._rules = []
                self._opaque_fields = {}
                self._sort_and_compile()
                self._committed_matching_snapshot = self._matching_snapshot
                self._initialized = False
                self._committed_state = None
                self._revision_generation = 0
                self._committed_revision_generation = 0
                raise

    @property
    def initialized(self) -> bool:
        """Whether the retained manager owns an admitted storage generation."""
        return self._initialized

    @property
    def routing_available(self) -> bool:
        """Return whether the saved policy is authoritative for requests."""
        return self._initialized and not self._routing_repair_required

    def revision(self) -> str:
        """Return a revision that also detects a committed A -> B -> A cycle."""
        payload = json.dumps(
            {
                **({"retired": True} if self._retired else {}),
                "generation": self._revision_generation,
                "defaults": self._defaults,
                "wording_groups": self._wording_groups,
                "groups": self._groups,
                "rules": self._rules,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return sha256(payload.encode("utf-8")).hexdigest()

    def _require_revision_locked(self, expected_revision: str | None) -> None:
        """Reject a stale management writer while the mutation lock is held."""
        self._require_current_owner()
        if self._repair_required:
            raise StorageRepairRequired("Request Rules")
        if expected_revision is None:
            return
        if not isinstance(expected_revision, str):
            raise ValueError("revision must be a string")
        if expected_revision != self.revision():
            raise ValueError(
                "Request Rules changed in another tab. Reload the latest rules before saving."
            )

    def _matching_diagnostic_ids(self) -> set[str]:
        """Find diagnosed rules still admitted to the current matcher."""
        if not self._diagnostics:
            return set()
        return {
            rule["id"]
            for rule, _, _ in self._matching_snapshot.deterministic
            if rule["id"] in self._diagnostics
        }

    def _inactive_diagnostic_ids(self) -> set[str]:
        """Give the legacy capacity exemption only to excluded rules."""
        return self._diagnostics.keys() - self._matching_diagnostic_ids()

    def diagnostic_snapshot(self) -> dict[str, Any]:
        """Return safe management status for excluded and repair-blocked rules."""
        return {
            "diagnostics": dict(self._diagnostics),
            "matching_diagnostic_ids": sorted(self._matching_diagnostic_ids()),
        }

    def snapshot(self) -> dict[str, Any]:
        """Return a copy suitable for the management API."""
        return {
            "storage_version": STORAGE_VERSION,
            "revision": self.revision(),
            "defaults": dict(self._defaults),
            "wording_groups": _copy_wording_groups(self._wording_groups),
            "groups": deepcopy(self._groups),
            "rules": [dict(rule) for rule in self._rules],
            **self.diagnostic_snapshot(),
            **(
                {"wording_diagnostics": dict(self._wording_diagnostics)}
                if self._wording_diagnostics
                else {}
            ),
            **({"storage_repair_required": True} if self._repair_required else {}),
            **({"routing_unavailable": True} if self._routing_repair_required else {}),
        }

    def rule_snapshot(self, rule_id: str) -> dict[str, Any]:
        """Detach one exact stored Rule for field-only management validation."""
        return deepcopy(self._rules[self._index(rule_id)])

    def function_references(self, function_name: str) -> list[dict[str, str]]:
        """Return references throughout the native script tree."""
        from .function_dependency_integrity import recursive_function_references

        return recursive_function_references(self, function_name)

    async def async_rename_function_reference(
        self, old_name: str, new_name: str, *, expected_revision: str | None = None
    ) -> int:
        """Persist recursive reference changes with rollback on failure."""
        from .function_dependency_integrity import (
            async_rename_function_reference_recursive,
        )

        return await async_rename_function_reference_recursive(
            self, old_name, new_name, expected_revision=expected_revision
        )

    async def async_backup_data(self) -> dict[str, Any]:
        """Return durable Request Rule state without management-only fields."""
        self._require_current_owner()
        if self._repair_required:
            raise StorageRepairRequired("Request Rules")
        snapshot = self.snapshot()
        snapshot.pop("revision", None)
        snapshot.pop("diagnostics", None)
        snapshot.pop("matching_diagnostic_ids", None)
        snapshot.pop("wording_diagnostics", None)
        return snapshot

    @staticmethod
    def validate_backup_data(value: Any) -> dict[str, Any]:
        """Validate backup state without mutating the live manager."""
        if not isinstance(value, Mapping):
            raise ValueError("request_rules must be an object")
        unknown = set(value) - {
            "storage_version",
            "defaults",
            "wording_groups",
            "groups",
            "rules",
        }
        if unknown:
            raise ValueError("unknown request_rules fields")
        version = value.get("storage_version", 1)
        if type(version) is not int or not 1 <= version <= STORAGE_VERSION:
            raise ValueError("unsupported request_rules.storage_version")
        defaults = validate_matching_settings(value.get("defaults", DEFAULT_MATCHING))
        wording_groups = validate_wording_groups(
            value.get("wording_groups", DEFAULT_WORDING_GROUPS), strict=False
        )
        groups = validate_rule_groups(value.get("groups", []))
        raw_rules = value.get("rules", [])
        if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, str):
            raise ValueError("request_rules.rules must be a list")
        if len(raw_rules) > MAX_RULES:
            raise ValueError("Request Rule limit reached")
        rules = []
        for item in raw_rules:
            candidate, _ = _normalize_legacy_consumed_request_scope(item)
            rules.append(
                validate_rule(
                    candidate,
                    validate_sentence_pattern=False,
                    validate_script_schema=False,
                    allow_legacy_matching=True,
                    allow_legacy_routing=True,
                    allow_empty_normalized_phrases=True,
                )
            )
        if len({rule["id"] for rule in rules}) != len(rules):
            raise ValueError("duplicate Request Rule id")
        if any(
            rule["group_id"]
            and rule["group_id"] not in {group["id"] for group in groups}
            for rule in rules
        ):
            raise ValueError("Request Rule references an unknown group")
        return {
            "defaults": defaults,
            "wording_groups": wording_groups,
            "groups": groups,
            "rules": rules,
        }

    async def async_replace_backup(self, value: Any) -> None:
        """Replace all durable state from a fully validated backup."""
        prepared = self.validate_backup_data(value)
        async with self._lock:
            self._require_current_owner()
            self._defaults = prepared["defaults"]
            self._wording_groups = prepared["wording_groups"]
            self._groups = prepared["groups"]
            self._rules = [
                validate_rule(
                    rule,
                    validate_sentence_pattern=False,
                    validate_script_schema=False,
                    allow_legacy_matching=True,
                    allow_legacy_routing=True,
                    allow_empty_normalized_phrases=True,
                )
                for rule in prepared["rules"]
            ]
            await self._async_sort_and_compile()
            await self._async_save_locked(replacing=True)

    async def async_set_defaults(
        self, value: Any, *, expected_revision: str | None = None
    ) -> dict[str, Any]:
        """Replace global matching defaults."""
        defaults = validate_matching_settings(value)
        async with self._lock:
            self._require_revision_locked(expected_revision)
            self._defaults = defaults
            await self._async_sort_and_compile()
            await self._async_save_locked()
        return dict(defaults)

    async def async_set_wording_groups(
        self, value: Any, *, expected_revision: str | None = None
    ) -> list[dict[str, Any]]:
        """Replace the persisted wording synonym groups."""
        groups = validate_wording_groups(value)
        async with self._lock:
            self._require_revision_locked(expected_revision)
            self._wording_groups = groups
            await self._async_sort_and_compile()
            await self._async_save_locked()
        return _copy_wording_groups(groups)

    async def async_set_settings(
        self,
        defaults_value: Any,
        wording_groups_value: Any,
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Replace Request Rule page settings atomically under one revision."""
        defaults = validate_matching_settings(defaults_value)
        groups = validate_wording_groups(wording_groups_value)
        async with self._lock:
            self._require_revision_locked(expected_revision)
            self._defaults = defaults
            self._wording_groups = groups
            await self._async_sort_and_compile()
            await self._async_save_locked()
            revision = self.revision()
        return {
            "defaults": dict(defaults),
            "wording_groups": _copy_wording_groups(groups),
            "revision": revision,
        }

    async def async_create(
        self,
        value: Any,
        *,
        expected_revision: str | None = None,
        check_configuration: Callable[[], None] | None = None,
        unclaimed_phrase: str | None = None,
        shortcut: bool = False,
        report_save_outcome: bool = False,
    ) -> dict[str, Any]:
        """Create a Rule, checking its prepared configuration under the write lock.

        When reporting the save outcome, return a disk-confirmed creation even
        after a lost acknowledgement and retain explicit evidence on failures.
        """
        if not isinstance(value, Mapping):
            raise ValueError("rule must be an object")
        async with self._lock:
            self._require_revision_locked(expected_revision)
            if check_configuration is not None:
                check_configuration()
            if len(self._rules) >= MAX_RULES:
                raise ValueError("Request Rule limit reached")
            raw = dict(value)
            if SHORTCUT_VERSION_FIELD in raw:
                raise ValueError("Rule provenance is assigned by the assistant")
            if shortcut:
                raw[SHORTCUT_VERSION_FIELD] = SHORTCUT_VERSION
            raw.setdefault("id", uuid4().hex)
            raw.setdefault("order", len(self._rules))
            rule = validate_rule(raw)
            self._require_group(rule)
            if any(item["id"] == rule["id"] for item in self._rules):
                raise ValueError("rule id already exists")
            if unclaimed_phrase is not None:
                # Check the committed matcher while no create, edit or move
                # can change precedence. Conditional matches can intercept a
                # future invocation even if their conditions are false now.
                try:
                    conflict = await asyncio.to_thread(self.match, unclaimed_phrase)
                except SentenceMatchLimitError as err:
                    raise HomeAssistantError(
                        "Could not check the trigger for Request Rule conflicts"
                    ) from err
                if conflict is not None:
                    raise HomeAssistantError(
                        f"Trigger conflicts with Request Rule {conflict.rule['name']!r}"
                    )
            await asyncio.to_thread(
                _validate_total_pattern_states,
                [*self._rules, rule],
                inactive_rule_ids=self._inactive_diagnostic_ids(),
            )
            if check_configuration is not None:
                check_configuration()
            self._rules.append(rule)
            await self._async_sort_and_compile(check_configuration)
            await self._async_save_locked(report_outcome=report_save_outcome)
            return self.rule_snapshot(rule["id"])

    def preserves_inactive_pattern(
        self, rule_id: str, value: Mapping[str, Any]
    ) -> bool:
        """Allow disabling an unchanged rule with retained invalid triggers."""
        if value.get("enabled") is not False:
            return False
        previous = self._rules[self._index(rule_id)]
        if rule_id not in self._diagnostics and (
            previous["match_type"] == "sentence_pattern"
            or all(
                _has_trigger_word(_basic_normalize(phrase))
                for phrase in previous["phrases"]
            )
        ):
            return False
        try:
            action = _validate_action(
                previous["action_type"],
                value.get("action", previous["action"]),
                validate_script_schema=False,
                allow_legacy_routing=True,
            )
        except ValueError:
            return False
        return (
            value.get("phrases") == previous["phrases"]
            and value.get("match_type", "equals") == previous["match_type"]
            and action == previous["action"]
            and all(
                value.get(key, previous.get(key)) == previous.get(key)
                for key in (
                    "action_type",
                    "conditions",
                    "ai_input_mode",
                    "ai_input_capture",
                    "ai_input_custom",
                )
            )
        )

    def prepare_update(
        self,
        rule_id: str,
        value: Any,
        *,
        confirm_function_response_change: bool = False,
    ) -> dict[str, Any]:
        """Prepare an edit using the current stored rule as the provenance owner."""
        if not isinstance(value, Mapping):
            raise ValueError("rule must be an object")
        previous = self._rules[self._index(rule_id)]
        field_only = set(value) == {"enabled"}
        # The enabled switch never round-trips or reviews the action sequence.
        raw = {**previous, **value} if field_only else dict(value)
        raw["id"] = rule_id
        raw.setdefault("order", previous["order"])
        # Ignore caller-supplied provenance. Review at the owning write, using
        # the same rule that supplies field-only edits.
        for field_name in (FUNCTION_RESPONSE_VERSION_FIELD, SHORTCUT_VERSION_FIELD):
            if field_name in previous:
                raw[field_name] = previous[field_name]
            else:
                raw.pop(field_name, None)
        _require_exact_integer_update(previous, raw)
        preserve_inactive = self.preserves_inactive_pattern(rule_id, raw)
        if (
            not preserve_inactive
            and _function_response_needs_review(previous)
            and (field_only or not confirm_function_response_change)
        ):
            raise ValueError(FUNCTION_RESPONSE_REPAIR)
        return validate_rule(
            raw,
            validate_sentence_pattern=not preserve_inactive,
            validate_script_schema=not preserve_inactive,
            allow_legacy_function_responses=field_only
            and not request_rule_repair(previous),
            allow_legacy_matching=preserve_inactive,
            allow_legacy_routing=preserve_inactive,
            allow_empty_normalized_phrases=preserve_inactive,
        )

    async def async_update(
        self,
        rule_id: str,
        value: Any,
        *,
        expected_revision: str | None = None,
        check_configuration: Callable[[], None] | None = None,
        confirm_function_response_change: bool = False,
    ) -> dict[str, Any]:
        """Replace a Rule, checking its prepared configuration under the write lock."""
        async with self._lock:
            self._require_revision_locked(expected_revision)
            if check_configuration is not None:
                check_configuration()
            index = self._index(rule_id)
            previous = self._rules[index]
            rule = self.prepare_update(
                rule_id,
                value,
                confirm_function_response_change=confirm_function_response_change,
            )
            self._require_group(rule)
            prospective = deepcopy(self._rules)
            prospective[index] = rule
            await asyncio.to_thread(
                _validate_total_pattern_states,
                prospective,
                inactive_rule_ids=self._inactive_diagnostic_ids() - {rule_id},
            )
            if check_configuration is not None:
                check_configuration()
            self._rules[index] = rule
            match_fields = (
                "enabled",
                "phrases",
                "match_type",
                "matching_behavior",
                "matching",
                "order",
            )
            if rule_id not in self._diagnostics and all(
                previous[key] == rule[key] for key in match_fields
            ):
                self._refresh_snapshot_rule(rule_id, rule)
            else:
                await self._async_sort_and_compile(check_configuration)
            await self._async_save_locked()
        return self.rule_snapshot(rule_id)

    async def async_delete(
        self, rule_id: str, *, expected_revision: str | None = None
    ) -> bool:
        """Delete one rule."""
        async with self._lock:
            self._require_revision_locked(expected_revision)
            index = self._index(rule_id)
            del self._rules[index]
            await self._async_sort_and_compile()
            await self._async_save_locked()
        return True

    async def async_duplicate(
        self,
        rule_id: str,
        *,
        expected_revision: str | None = None,
        check_configuration: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Duplicate one rule immediately after its source."""
        async with self._lock:
            self._require_revision_locked(expected_revision)
            if check_configuration is not None:
                check_configuration()
            if len(self._rules) >= MAX_RULES:
                raise ValueError("Request Rule limit reached")
            source_index = self._index(rule_id)
            source = deepcopy(self._rules[source_index])
            source.update(
                id=uuid4().hex,
                name=_duplicate_rule_name(source["name"], self._rules),
                order=source_index + 1,
            )
            rule = validate_rule(
                source, allow_legacy_function_responses=True, allow_legacy_routing=True
            )
            prospective = deepcopy(self._rules)
            prospective.insert(source_index + 1, rule)
            for order, item in enumerate(prospective):
                item["order"] = order
            await asyncio.to_thread(
                _validate_total_pattern_states,
                prospective,
                inactive_rule_ids=self._inactive_diagnostic_ids(),
            )
            if check_configuration is not None:
                check_configuration()
            self._rules = prospective
            await self._async_sort_and_compile(check_configuration)
            await self._async_save_locked()
        return self.rule_snapshot(rule["id"])

    async def async_move(
        self,
        rule_id: str,
        direction: str,
        *,
        target_rule_id: str | None = None,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        """Move one rule by one position and update matching priority."""
        if direction not in {"up", "down", "top", "bottom", "before", "after"}:
            raise ValueError("direction must be up, down, top, bottom, before or after")
        async with self._lock:
            self._require_revision_locked(expected_revision)
            index = self._index(rule_id)
            if direction in {"before", "after"}:
                if not target_rule_id:
                    raise ValueError("target rule id is required")
                target = self._index(target_rule_id)
            else:
                target = {
                    "up": index - 1,
                    "down": index + 1,
                    "top": 0,
                    "bottom": len(self._rules) - 1,
                }[direction]
            if target < 0 or target >= len(self._rules):
                return dict(self._rules[index])
            if target == index:
                return dict(self._rules[index])
            moved = self._rules.pop(index)
            if direction in {"before", "after"}:
                if index < target:
                    target -= 1
                if direction == "after":
                    target += 1
            self._rules.insert(target, moved)
            for order, rule in enumerate(self._rules):
                rule["order"] = order
            # When a retained legacy rule was excluded, order changes can
            # change which patterns fit the aggregate state budget. Reapply
            # loader admission and diagnostics instead of sorting only the
            # previously admitted subset. Healthy collections keep the
            # zero-recompile fast path and compiled pattern identities.
            if self._diagnostics:
                await self._async_sort_and_compile()
            else:
                self._reorder_matching_snapshot()
            await self._async_save_locked()
            return dict(self._rules[target])

    def match(
        self, text: str, excluded_ids: frozenset[str] = frozenset()
    ) -> RuleMatch | None:
        """Use list-order deterministic precedence."""
        snapshot = self._committed_matching_snapshot
        validate_match_input(text)
        normalized_candidates: dict[tuple[bool, bool], str] = {}
        sentence_text: PreparedSentenceText | None = None
        sentence_budget = MatchBudget()

        def candidate(settings: dict[str, Any]) -> str:
            key = (
                bool(settings.get("word_forms")),
                bool(settings.get("wording_alternatives")),
            )
            if key not in normalized_candidates:
                normalized_candidates[key] = normalize_text(
                    text, settings, snapshot.wording_groups
                )
            return normalized_candidates[key]

        for rule, settings, compiled in snapshot.deterministic:
            if rule["id"] in excluded_ids:
                continue
            if compiled.sentence_pattern is not None:
                if sentence_text is None:
                    sentence_text = prepare_match_text(text)
                match = _match_compiled_sentence(
                    compiled, sentence_text, sentence_budget
                )
                if match is not None:
                    return RuleMatch(
                        rule,
                        compiled.original,
                        False,
                        100.0,
                        match.captures,
                        match.capture_spans,
                    )
            elif _deterministic_match(
                candidate(settings), cast(str, compiled.normalized), rule["match_type"]
            ):
                return RuleMatch(rule, compiled.original, False, 100.0)

        return None

    async def async_match(self, hass: HomeAssistant, text: str) -> RuleMatch | None:
        match, _ = await self.async_match_with_skipped(hass, text)
        return match

    async def async_match_with_skipped(
        self, hass: HomeAssistant, text: str
    ) -> tuple[RuleMatch | None, list[dict[str, str]]]:
        """Run matching off-loop only when the compiled snapshot has work."""
        if getattr(self.match, "__func__", None) is RequestRules.match:
            skipped: list[dict[str, str]] = []
            async for eligible_match in self.async_eligible_matches(
                hass, text, skipped
            ):
                return eligible_match, skipped
            return None, skipped
        # Preserve the public match seam used by lightweight instrumentation.
        snapshot = self._committed_matching_snapshot
        if not snapshot.deterministic:
            validate_match_input(text)
            return None, []
        executor = getattr(hass, "async_add_executor_job", None)
        excluded: set[str] = set()
        skipped = []
        while True:
            args = (text, frozenset(excluded)) if excluded else (text,)
            match = (
                cast(RuleMatch | None, await executor(self.match, *args))
                if callable(executor)
                else await asyncio.to_thread(self.match, *args)
            )
            if match is None:
                return None, skipped
            if not isinstance(match, RuleMatch):
                # Preserve lightweight matcher instrumentation/test doubles.
                return match, skipped
            if await self._async_conditions_pass(hass, match):
                return match, skipped
            excluded.add(match.rule["id"])
            skipped.append(
                {
                    "id": match.rule["id"],
                    "name": match.rule["name"],
                    "reason": "conditions_false",
                }
            )

    @private_template_diagnostics
    async def _async_conditions_pass(
        self, hass: HomeAssistant, match: RuleMatch
    ) -> bool:
        """Check a text-matched rule, caching native condition checkers."""
        conditions = match.rule.get("conditions", [])
        if not conditions:
            return True
        rule_id = match.rule["id"]
        try:
            variables = {"request": {"slots": match.slots}, **match.slots}
            cached = self._condition_checkers.get(rule_id)
            if cached is not None and cached.config == conditions:
                return cached.check(hass, variables)
            async with self._condition_lock:
                cached = self._condition_checkers.get(rule_id)
                if cached is not None and cached.config == conditions:
                    return cached.check(hass, variables)
                checker = await self._async_create_condition_checker(hass, conditions)
                if self._committed_condition_configs().get(rule_id) == conditions:
                    self._discard_condition_checkers(rule_id)
                    self._condition_checkers[rule_id] = checker
                    return checker.check(hass, variables)
                try:
                    # A request can still be evaluating an older committed snapshot.
                    return checker.check(hass, variables)
                finally:
                    checker.async_unload()
        except Exception as err:
            raise HomeAssistantError(
                "Request Rule condition could not be evaluated"
            ) from err

    def _committed_condition_configs(self) -> dict[str, list[Any]]:
        if not self.routing_available or self._committed_state is None:
            return {}
        return {
            rule["id"]: rule["conditions"]
            for rule in self._committed_state["rules"]
            if rule["enabled"] and rule.get("conditions")
        }

    async def _async_create_condition_checker(
        self, hass: HomeAssistant, config: list[Any]
    ) -> _NativeConditions:
        self._require_current_owner()
        epoch = self._condition_epoch
        checker = await _NativeConditions.async_create(hass, config)
        if self._retired or self._condition_epoch != epoch:
            checker.async_unload()
            raise HomeAssistantError("Request Rule condition tracking stopped")
        return checker

    async def _async_sync_condition_checkers(self) -> None:
        """Retain unchanged trackers and start live duration tracking at commit."""
        async with self._condition_lock:
            configs = self._committed_condition_configs()
            for rule_id, checker in tuple(self._condition_checkers.items()):
                if configs.get(rule_id) != checker.config:
                    self._discard_condition_checkers(rule_id)
            if self._hass is None:
                return
            epoch = self._condition_epoch
            for rule_id, config in configs.items():
                if self._retired or self._condition_epoch != epoch:
                    return
                if rule_id in self._condition_checkers or not any(
                    _has_tracked_duration(condition) for condition in config
                ):
                    continue
                try:
                    self._condition_checkers[
                        rule_id
                    ] = await self._async_create_condition_checker(self._hass, config)
                except Exception as err:
                    # Keep other rules available; a matching request can retry setup.
                    log_handled_failure(
                        _LOGGER, "Request Rule condition setup failed", err
                    )

    async def async_eligible_matches(
        self, hass: HomeAssistant, text: str, skipped: list[dict[str, str]]
    ) -> AsyncIterator[RuleMatch]:
        """Stream matches from one snapshot and a single matcher work budget."""
        cursor = _MatchCursor(self._committed_matching_snapshot, text)
        if not cursor.snapshot.deterministic:
            return
        executor = getattr(hass, "async_add_executor_job", None)
        while True:
            match = (
                cast(RuleMatch | None, await executor(cursor.next_match))
                if callable(executor)
                else await asyncio.to_thread(cursor.next_match)
            )
            if match is None:
                return
            if await self._async_conditions_pass(hass, match):
                yield match
            else:
                skipped.append(
                    {
                        "id": match.rule["id"],
                        "name": match.rule["name"],
                        "reason": "conditions_false",
                    }
                )

    def _require_group(self, rule: Mapping[str, Any]) -> None:
        if rule["group_id"] and rule["group_id"] not in {
            group["id"] for group in self._groups
        }:
            raise ValueError("Request Rule group does not exist")

    def _refresh_snapshot_rule(self, rule_id: str, replacement: dict[str, Any]) -> None:
        """Publish a metadata-only change without recompiling every phrase."""
        self._refresh_snapshot_rules({rule_id: replacement})

    def _refresh_snapshot_rules(
        self, replacements: Mapping[str, dict[str, Any]]
    ) -> None:
        """Update changed rule metadata in one pass over compiled phrases."""
        snapshot = self._matching_snapshot
        published = {rule_id: deepcopy(rule) for rule_id, rule in replacements.items()}

        for rule, _, _ in snapshot.deterministic:
            if rule.get(MATCH_REPAIR) and rule["id"] in published:
                published[rule["id"]][MATCH_REPAIR] = rule[MATCH_REPAIR]

        def replace(items: tuple[_CompiledMatch, ...]) -> tuple[_CompiledMatch, ...]:
            return tuple(
                (published.get(rule["id"], rule), settings, phrase)
                for rule, settings, phrase in items
            )

        self._matching_snapshot = _MatchingSnapshot(
            replace(snapshot.phrases),
            snapshot.wording_groups,
            replace(snapshot.deterministic),
        )

    def _reorder_matching_snapshot(self) -> None:
        """Publish the new priority order while retaining compiled phrases."""
        snapshot = self._matching_snapshot
        current = {rule["id"]: rule for rule in self._rules}
        published = {rule_id: deepcopy(rule) for rule_id, rule in current.items()}

        def ordered(items: tuple[_CompiledMatch, ...]) -> tuple[_CompiledMatch, ...]:
            return tuple(
                sorted(
                    (
                        (published[rule["id"]], settings, phrase)
                        for rule, settings, phrase in items
                    ),
                    key=lambda item: item[0]["order"],
                )
            )

        phrases = ordered(snapshot.phrases)
        self._matching_snapshot = _MatchingSnapshot(
            phrases, snapshot.wording_groups, phrases
        )

    async def async_set_groups(
        self, value: Any, *, expected_revision: str | None = None
    ) -> dict[str, Any]:
        """Update organization without changing the global rule order."""
        if not isinstance(value, list):
            raise ValueError("groups must be a list")
        async with self._lock:
            self._require_revision_locked(expected_revision)
            groups = validate_rule_groups(
                [
                    {**item, "id": item.get("id") or uuid4().hex}
                    if isinstance(item, Mapping)
                    else item
                    for item in value
                ]
            )
            valid_ids = {group["id"] for group in groups}
            changed: dict[str, dict[str, Any]] = {}
            for rule in self._rules:
                if rule["group_id"] and rule["group_id"] not in valid_ids:
                    rule["group_id"] = None
                    changed[rule["id"]] = rule
            self._groups = groups
            if changed:
                self._refresh_snapshot_rules(changed)
            await self._async_save_locked()
            return {
                "groups": deepcopy(groups),
                "rules": deepcopy(self._rules),
                "revision": self.revision(),
            }

    def _index(self, rule_id: str) -> int:
        for index, rule in enumerate(self._rules):
            if rule["id"] == rule_id:
                return index
        raise ValueError("Request Rule not found")

    async def _async_sort_and_compile(
        self, check_configuration: Callable[[], None] | None = None
    ) -> bool:
        """Compile an owned candidate without touching HA state from the worker."""
        candidate = copy(self)
        # Sorting writes order into each rule. Compilation independently copies
        # authored action and match data before building the immutable snapshot.
        candidate._rules = [dict(rule) for rule in self._rules]
        loop = asyncio.get_running_loop()

        def validate_local_action(
            action: Mapping[str, Any], captures: set[str]
        ) -> None:
            async def validate() -> None:
                _validate_action("local_action", action, capture_names=captures)

            # HA template schema validators require the event-loop thread.
            asyncio.run_coroutine_threadsafe(validate(), loop).result()

        try:
            changed = await async_settle_owned_operation(
                asyncio.to_thread(candidate._sort_and_compile, validate_local_action)
            )
            self._require_current_owner()
            if check_configuration is not None:
                check_configuration()
        except BaseException:
            self._restore_committed_state()
            raise
        self._rules = candidate._rules
        self._matching_snapshot = candidate._matching_snapshot
        self._diagnostics = candidate._diagnostics
        self._wording_diagnostics = candidate._wording_diagnostics
        return changed

    def _sort_and_compile(
        self,
        validate_local_action: Callable[[Mapping[str, Any], set[str]], None]
        | None = None,
    ) -> bool:
        """Sort, reindex, compile safe rules, and retain diagnostics for unsafe ones."""
        raw_wording = tuple(
            (g["canonical"], tuple(g["alternatives"])) for g in self._wording_groups
        )
        wording_diagnostics = {
            mode: count
            for mode, forms in (("basic", False), ("word_forms", True))
            if (
                count := len(
                    _wording_conflicts(_normalized_wording_groups(raw_wording, forms))
                )
            )
        }
        if wording_diagnostics and wording_diagnostics != self._wording_diagnostics:
            _LOGGER.warning(
                "Ambiguous stored Request Rule wording terms are inactive; unrelated mappings retained (counts by mode: %s)",
                wording_diagnostics,
            )
        self._wording_diagnostics = wording_diagnostics
        self._rules.sort(
            key=lambda item: (
                item["order"],
                item["name"].casefold(),
                item["id"],
            )
        )
        order_changed = False
        for index, rule in enumerate(self._rules):
            if rule["order"] != index:
                rule["order"] = index
                order_changed = True

        compiled_rules: list[_CompiledMatch] = []
        diagnostics: dict[str, str] = {}
        total_pattern_states = 0
        for stored_rule in self._rules:
            rule = deepcopy(stored_rule)
            settings = (
                self._defaults
                if rule["matching_behavior"] == "defaults"
                else rule["matching"]
            )
            if rule["match_type"] == "sentence_pattern":
                try:
                    phrases = [
                        _compile_sentence_pattern(item) for item in rule["phrases"]
                    ]
                    phrase_slots = [
                        set(
                            cast(
                                CompiledSentencePattern, item.sentence_pattern
                            ).capture_names
                        )
                        for item in phrases
                    ]
                    if any(names != phrase_slots[0] for names in phrase_slots[1:]):
                        raise ValueError(
                            "all sentence variants must capture the same slots"
                        )
                    state_count = sum(
                        cast(CompiledSentencePattern, item.sentence_pattern).state_count
                        for item in phrases
                    )
                    if rule["enabled"] and (
                        total_pattern_states + state_count > MAX_AGENT_PATTERN_STATES
                    ):
                        raise ValueError(
                            "enabled sentence patterns exceed the per-agent compiled "
                            f"state limit of {MAX_AGENT_PATTERN_STATES}"
                        )
                except ValueError as err:
                    diagnostic = f"Sentence pattern is inactive: {err}"
                    diagnostics[rule["id"]] = diagnostic
                    _LOGGER.warning(
                        "Request Rule '%s' is inactive and needs attention in Extended "
                        "OpenAI > Request Rules: %s",
                        rule.get("name") or rule["id"],
                        err,
                    )
                    continue
            else:
                phrases = []
                for item in rule["phrases"]:
                    normalized = normalize_text(item, settings, self._wording_groups)
                    if _has_trigger_word(normalized):
                        phrases.append(CompiledPhrase(item, normalized))
                if not phrases:
                    diagnostics[rule["id"]] = _EMPTY_NORMALIZED_PHRASE
                    continue

            repair_issue = request_rule_repair(rule)
            if repair_issue is not None:
                # Keep enabled triggers in order so an eligible match
                # cannot unexpectedly run a lower rule or go to AI.
                diagnostics[rule["id"]] = repair_issue
                rule[MATCH_REPAIR] = repair_issue
            else:
                try:
                    captures = (
                        phrase_slots[0]
                        if rule["match_type"] == "sentence_pattern"
                        else set()
                    )
                    if (
                        validate_local_action is not None
                        and rule["action_type"] == "local_action"
                    ):
                        validate_local_action(rule["action"], captures)
                    else:
                        _validate_action(
                            rule["action_type"], rule["action"], capture_names=captures
                        )
                except ValueError as err:
                    diagnostics[rule["id"]] = f"Invalid Home Assistant action: {err}"
                    rule[MATCH_REPAIR] = (
                        "Review the Home Assistant action sequence in Extended OpenAI > Capabilities > Request Rules."
                    )
            if rule["enabled"]:
                if rule["match_type"] == "sentence_pattern":
                    total_pattern_states += state_count
                compiled_rules.extend(
                    (rule, dict(settings), phrase) for phrase in phrases
                )
        self._matching_snapshot = _MatchingSnapshot(
            tuple(compiled_rules),
            tuple(_copy_wording_groups(self._wording_groups)),
            tuple(compiled_rules),
        )
        self._diagnostics = diagnostics
        return order_changed

    async def _async_save_locked(
        self,
        *,
        reconcile_failure: bool = True,
        replacing: bool = False,
        report_outcome: bool = False,
    ) -> None:
        """Settle each Store write before propagating failure or cancellation."""
        self._require_current_owner()
        if self._repair_required and not replacing:
            self._restore_committed_state()
            raise StorageRepairRequired("Request Rules")
        # The counter belongs to the persisted transaction, so a manager reload
        # keeps its revision and committed A -> B -> A changes remain detectable.
        self._revision_generation += 1
        outcome: Literal["committed", "rejected", "uncertain"] = "uncertain"

        def commit() -> None:
            nonlocal outcome
            self._remember_committed_state()
            outcome = "committed"
            if replacing:
                self._discard_condition_checkers()
                self._initialized = not self._retired
                self._repair_required = self._routing_repair_required = False
            self._notify_change()

        async def reconcile() -> None:
            nonlocal outcome
            if report_outcome:
                outcome = await self._async_reconcile_failed_save(confirm_on_disk=True)
            else:
                await self._async_reconcile_failed_save()

        try:
            await _async_settle_transactional_save(
                self._store.async_save(
                    {
                        **self._opaque_fields,
                        "revision_generation": self._revision_generation,
                        "defaults": self._defaults,
                        "wording_groups": self._wording_groups,
                        "groups": self._groups,
                        "rules": self._rules,
                    }
                ),
                self._restore_committed_state,
                commit,
                reconcile if reconcile_failure else None,
                self._invalidate_after_unreadable_store,
                failed_save_outcome=(lambda: outcome) if report_outcome else None,
                reconcile_committed_state=(
                    self._async_sync_condition_checkers
                    if self._initialized or replacing
                    else None
                ),
            )
        except Exception:
            if report_outcome and outcome == "committed":
                return
            raise

    def _notify_change(self) -> None:
        if self._on_change is not None:
            try:
                self._on_change()
            except Exception as err:
                _LOGGER.warning(
                    "Request Rule change notification failed (%s)", type(err).__name__
                )

    async def _async_reconcile_failed_save(
        self, *, confirm_on_disk: bool = False
    ) -> Literal["committed", "rejected", "uncertain"]:
        """Adopt the validated Store state when a failed acknowledgement followed rename."""
        if confirm_on_disk:
            # HA Store reads prefer pending writes and cached generations over disk.
            if self._store._data is not None or self._store._load_empty:
                raise RuntimeError("Request Rules disk generation is unavailable")
            get_internal_store_manager(self._store.hass).async_invalidate(
                self._store.key
            )
        disk_state = RequestRules(self._store)
        await disk_state.async_initialize(persist_migrations=False)
        self._repair_required = disk_state._repair_required
        self._routing_repair_required = disk_state._routing_repair_required
        if not disk_state._initialized:
            raise RuntimeError("persisted Request Rules could not be initialized")
        disk_snapshot = {
            "defaults": disk_state._defaults,
            "wording_groups": disk_state._wording_groups,
            "groups": disk_state._groups,
            "rules": disk_state._rules,
        }
        matches_candidate = (
            all(disk_snapshot[key] == getattr(self, f"_{key}") for key in disk_snapshot)
            and disk_state._revision_generation == self._revision_generation
            and disk_state._opaque_fields == self._opaque_fields
        )
        matches_committed = (
            self._committed_state is not None
            and disk_snapshot == self._committed_state
            and disk_state._revision_generation == self._committed_revision_generation
            and disk_state._opaque_fields == self._committed_opaque_fields
        )
        self._defaults = deepcopy(disk_state._defaults)
        self._opaque_fields = deepcopy(disk_state._opaque_fields)
        self._wording_groups = deepcopy(disk_state._wording_groups)
        self._groups = deepcopy(disk_state._groups)
        self._rules = deepcopy(disk_state._rules)
        self._revision_generation = disk_state._revision_generation
        self._matching_snapshot = disk_state._matching_snapshot
        self._diagnostics = disk_state._diagnostics
        self._wording_diagnostics = disk_state._wording_diagnostics
        if matches_committed and not matches_candidate:
            # The failed mutation did not reach disk. Keep its revision unchanged.
            self._committed_state = deepcopy(disk_snapshot)
            self._committed_opaque_fields = deepcopy(disk_state._opaque_fields)
            self._committed_revision_generation = disk_state._revision_generation
        else:
            # The candidate, or another validated Store generation, is now the
            # manager's committed baseline, including its durable revision.
            self._remember_committed_state()
        self._initialized = not self._retired
        if self._initialized:
            if not matches_committed:
                self._notify_change()
            await self._async_sync_condition_checkers()
        if not (self._repair_required or self._routing_repair_required):
            if matches_candidate:
                return "committed"
            if matches_committed:
                return "rejected"
        return "uncertain"

    def _invalidate_after_unreadable_store(self) -> None:
        """Fail closed when the authoritative Request Rules file cannot be read."""
        self._initialized = False
        self._committed_state = None
        self._revision_generation = 0
        self._committed_revision_generation = 0
        self._defaults = dict(DEFAULT_MATCHING)
        self._opaque_fields = {}
        self._committed_opaque_fields = {}
        self._wording_groups = _copy_wording_groups(DEFAULT_WORDING_GROUPS)
        self._groups = []
        self._rules = []
        self._discard_condition_checkers()
        self._sort_and_compile()
        self._committed_matching_snapshot = self._matching_snapshot

    def _remember_committed_state(self) -> None:
        """Capture the exact last committed Request Rule configuration."""
        if self._initialized:
            self._generation += 1
        self._committed_revision_generation = self._revision_generation
        self._committed_state = {
            "defaults": deepcopy(self._defaults),
            "wording_groups": deepcopy(self._wording_groups),
            "groups": deepcopy(self._groups),
            "rules": deepcopy(self._rules),
        }
        self._committed_opaque_fields = deepcopy(self._opaque_fields)
        # Assist reads one immutable committed generation without waiting behind
        # management I/O. Candidate compilation never grants execution authority.
        self._committed_matching_snapshot = self._matching_snapshot
        self._committed_diagnostics = self._diagnostics
        self._committed_wording_diagnostics = self._wording_diagnostics

    def _restore_committed_state(self) -> None:
        snapshot = self._committed_state
        if snapshot is None:
            return
        self._defaults = deepcopy(snapshot["defaults"])
        self._opaque_fields = deepcopy(self._committed_opaque_fields)
        self._wording_groups = deepcopy(snapshot["wording_groups"])
        self._groups = deepcopy(snapshot["groups"])
        self._rules = deepcopy(snapshot["rules"])
        self._revision_generation = self._committed_revision_generation
        self._matching_snapshot = self._committed_matching_snapshot
        self._diagnostics = self._committed_diagnostics
        self._wording_diagnostics = self._committed_wording_diagnostics


class _ConversationRoute(NamedTuple):
    values: dict[str, str]
    last_used: float
    timeout: int
    sources: tuple[tuple[str, str], ...] = ()


class RequestRuleRuntime:
    """Per-agent, in-memory conversation routing overrides."""

    def __init__(self) -> None:
        self._conversation_overrides: dict[str, _ConversationRoute] = {}
        self._requests = ConversationRequests[str]()

    def get(
        self,
        session_id: str,
        timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    ) -> dict[str, str]:
        now = monotonic()
        for key, route in list(self._conversation_overrides.items()):
            if (
                not self._requests.active(key)
                and now - route.last_used >= max(1, route.timeout) * 60
            ):
                self._conversation_overrides.pop(key, None)
        entry = self._conversation_overrides.get(session_id)
        if entry is None:
            return {}
        self._conversation_overrides[session_id] = entry._replace(
            last_used=now, timeout=max(1, timeout_minutes)
        )
        return dict(entry.values)

    def begin_request(self, session_id: str, timeout_minutes: int) -> object:
        """Resolve idle expiration before protecting an active request."""
        self.get(session_id, timeout_minutes)
        return self._requests.begin(session_id, session_id)

    def peek(self, session_id: str) -> dict[str, str]:
        """Read live overrides without refreshing their retention."""
        entry = self._conversation_overrides.get(session_id)
        if entry is None:
            return {}
        if (
            not self._requests.active(session_id)
            and monotonic() - entry.last_used >= entry.timeout * 60
        ):
            return {}
        return dict(entry.values)

    def request_ownership(
        self, session_id: str
    ) -> tuple[ConversationRequestToken[str], ...]:
        """Capture execution ownership independently of permission to refresh."""
        return self._requests.tokens(session_id)

    def finish_request(self, token: object, *, successful: bool) -> None:
        """Refresh surviving overrides after a successful request."""
        session_id = self._requests.finish(token, successful=successful)
        entry = self._conversation_overrides.get(session_id) if session_id else None
        if session_id is not None and entry is not None:
            self._conversation_overrides[session_id] = entry._replace(
                last_used=monotonic()
            )
        self._limit_inactive_routes()

    def set(
        self,
        session_id: str,
        override: Mapping[str, str],
        timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
        *,
        rule_id: str | None = None,
    ) -> None:
        values = {**self.get(session_id, timeout_minutes), **dict(override)}
        previous = self._conversation_overrides.get(session_id)
        sources = {
            key: source
            for key, source in (previous.sources if previous else ())
            if key not in override
        }
        if rule_id:
            sources.update(dict.fromkeys(override, rule_id))
        self._conversation_overrides[session_id] = _ConversationRoute(
            values,
            monotonic(),
            max(1, timeout_minutes),
            tuple(sources.items()),
        )
        self._limit_inactive_routes(protected=session_id)

    def _limit_inactive_routes(self, *, protected: str | None = None) -> None:
        """Evict the least recently used idle routes while retaining active owners."""
        routes = self._conversation_overrides
        if len(routes) <= _MAX_INACTIVE_ROUTING_SESSIONS:
            return
        active = self._requests.owners
        excess = (
            len(routes) - len(active & routes.keys()) - _MAX_INACTIVE_ROUTING_SESSIONS
        )
        if excess <= 0:
            return
        inactive = (key for key in routes if key != protected and key not in active)
        for key in nsmallest(excess, inactive, key=lambda key: routes[key].last_used):
            del routes[key]

    def reset(self, session_id: str) -> None:
        """Clear routing without ending the request that issued the reset."""
        self._conversation_overrides.pop(session_id, None)
        self._requests.invalidate(session_id, ended=False)

    def reset_all(self, retain: frozenset[str] = frozenset()) -> None:
        """Discard overrides and end all outstanding request ownership."""
        self._requests.clear()
        self._conversation_overrides = {
            key: override
            for key, override in self._conversation_overrides.items()
            if key in retain
        }
        self._limit_inactive_routes()

    def reset_continuity(self, continuity_key: str) -> None:
        """Invalidate every conversation generation owned by an ended continuity."""
        owner = f"continuity:{continuity_key}"
        sessions = set(self._conversation_overrides) | self._requests.owners
        for session_id in sessions:
            if (
                session_id == owner
                or session_id.rpartition(":conversation:")[0] == owner
            ):
                self._conversation_overrides.pop(session_id, None)
                self._requests.invalidate(session_id, ended=True)

    def effective_options(
        self,
        defaults: Mapping[str, Any],
        session_id: str,
        request_override: Mapping[str, str] | None = None,
        timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    ) -> dict[str, Any]:
        """Apply documented request > conversation > configured precedence."""
        request_values = dict(request_override or {})
        reset_request = request_values.pop(_REQUEST_RESET_SENTINEL, None) == "1"
        if reset_request:
            return {**defaults, **request_values}
        return {
            **defaults,
            **self.get(session_id, timeout_minutes),
            **request_values,
        }

    def effective_routing_sources(
        self, session_id: str, request_override: Mapping[str, str] | None
    ) -> tuple[str, ...]:
        """Report sources still contributing to the resolved conversation route."""
        if request_override and request_override.get(_REQUEST_RESET_SENTINEL) == "1":
            return ()
        route = self._conversation_overrides.get(session_id)
        if route is None:
            return ()
        overrides = request_override or {}
        return tuple(
            dict.fromkeys(
                source for key, source in route.sources if key not in overrides
            )
        )


def request_rule_session_id(continuity_key: str | None, conversation_id: str) -> str:
    """Use the resolved continuity identity, or Core's actual ChatLog identity."""
    return (
        f"continuity:{continuity_key}:conversation:{quote(conversation_id, safe='')}"
        if continuity_key
        else f"conversation:{conversation_id}"
    )


def validate_matching_settings(value: Any) -> dict[str, Any]:
    """Validate global or custom lightweight matching settings."""
    if not isinstance(value, Mapping):
        raise ValueError("matching settings must be an object")
    unknown = set(value) - set(DEFAULT_MATCHING) - {"fuzzy", "fuzzy_threshold"}
    if unknown:
        raise ValueError("unknown matching settings: " + ", ".join(sorted(unknown)))
    if "fuzzy" in value and not isinstance(value["fuzzy"], bool):
        raise ValueError("fuzzy must be true or false")
    if "fuzzy_threshold" in value:
        threshold = value["fuzzy_threshold"]
        if type(threshold) is not int or not 70 <= threshold <= 100:
            raise ValueError("fuzzy_threshold must be an integer from 70 to 100")
    # 6.8.3 stores and backups may contain these retired optional settings.
    # Accept and discard only the known legacy keys; never discard their rule.
    result = {key: value.get(key, default) for key, default in DEFAULT_MATCHING.items()}
    for key in DEFAULT_MATCHING:
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be true or false")
    return result


def validate_wording_groups(value: Any, *, strict: bool = True) -> list[dict[str, Any]]:
    """Validate an unambiguous, bounded synonym-group catalog."""
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("wording_groups must be a list")
    if len(value) > 100:
        raise ValueError("wording_groups may contain at most 100 groups")
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"canonical", "alternatives"}:
            raise ValueError("each wording group needs canonical and alternatives")
        canonical = _clean(item["canonical"], 100, "canonical wording")
        raw_alternatives = item["alternatives"]
        if not isinstance(raw_alternatives, Sequence) or isinstance(
            raw_alternatives, (str, bytes)
        ):
            raise ValueError("wording alternatives must be a list")
        if not raw_alternatives or len(raw_alternatives) > 25:
            raise ValueError("wording alternatives must contain 1 to 25 items")
        alternatives = list(
            dict.fromkeys(
                _clean(item, 100, "alternative wording") for item in raw_alternatives
            )
        )
        terms = [canonical, *alternatives]
        normalized = [_basic_normalize(term) for term in terms]
        if any(not term for term in normalized):
            raise ValueError("wording phrases must contain searchable text")
        result.append({"canonical": canonical, "alternatives": alternatives})
    if strict:
        catalog = tuple((g["canonical"], tuple(g["alternatives"])) for g in result)
        for forms in (False, True):
            if _wording_conflicts(_normalized_wording_groups(catalog, forms)):
                raise ValueError(
                    "wording groups contain an ambiguous duplicate or normalized phrase"
                )
            for group in result:
                _normalize_wording(group["canonical"], result, word_forms=forms)
    return result


def _copy_wording_groups(value: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "canonical": str(group["canonical"]),
            "alternatives": list(group["alternatives"]),
        }
        for group in value
    ]


def validate_rule_groups(value: Any) -> list[dict[str, str]]:
    """Validate organization metadata independently of precedence."""
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError("groups must be a list of at most 100 items")
    groups: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"id", "name"}:
            raise ValueError("each group needs an id and name")
        groups.append(
            {
                "id": _clean(item["id"], 64, "group id"),
                "name": _clean(item["name"], 100, "group name"),
            }
        )
    if len({group["id"] for group in groups}) != len(groups):
        raise ValueError("group ids must be unique")
    return groups


def validate_rule(
    value: Any,
    *,
    validate_sentence_pattern: bool = True,
    validate_script_schema: bool = True,
    allow_legacy_function_responses: bool = False,
    allow_legacy_matching: bool = False,
    allow_legacy_routing: bool = False,
    allow_empty_normalized_phrases: bool = False,
) -> dict[str, Any]:
    """Validate and normalize the persisted rule contract."""
    if not isinstance(value, Mapping):
        raise ValueError("rule must be an object")
    allowed = {
        "id",
        "name",
        "enabled",
        "phrases",
        "match_type",
        "action_type",
        "action",
        "matching_behavior",
        "matching",
        "order",
        "slots",
        "conditions",
        "group_id",
        "continue_matching",
        "request_skips",
        "ai_input_mode",
        "ai_input_capture",
        "ai_input_custom",
        FUNCTION_RESPONSE_VERSION_FIELD,
        SHORTCUT_VERSION_FIELD,
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("unknown rule fields: " + ", ".join(sorted(unknown)))
    rule_id = _clean(value.get("id"), 64, "id")
    name = _clean(value.get("name"), MAX_RULE_NAME_LENGTH, "name")
    phrases_value = value.get("phrases")
    if not isinstance(phrases_value, Sequence) or isinstance(phrases_value, str):
        raise ValueError("phrases must be a list")
    phrases = list(dict.fromkeys(_clean(item, 200, "phrase") for item in phrases_value))
    if not phrases or len(phrases) > MAX_PHRASES:
        raise ValueError(f"phrases must contain 1 to {MAX_PHRASES} items")
    match_type = value.get("match_type", "equals")
    if match_type not in MATCH_TYPES:
        raise ValueError("unsupported match type")

    sentence_valid = True
    if match_type == "sentence_pattern":
        if validate_sentence_pattern:
            compiled_phrases = [_compile_sentence_pattern(phrase) for phrase in phrases]
            phrase_slots = [
                set(cast(CompiledSentencePattern, item.sentence_pattern).capture_names)
                for item in compiled_phrases
            ]
        else:
            try:
                phrase_slots = [
                    set(sentence_capture_names(phrase)) for phrase in phrases
                ]
            except SentencePatternError:
                sentence_valid = False
                phrase_slots = []
        if phrase_slots and any(names != phrase_slots[0] for names in phrase_slots[1:]):
            if validate_sentence_pattern:
                raise ValueError("all sentence variants must capture the same slots")
            sentence_valid = False
        if sentence_valid and phrase_slots:
            slot_names = sorted(phrase_slots[0])
        else:
            slot_names = _stored_slot_names(value)
    else:
        slot_names = []
        if any(SLOT_REFERENCE.search(phrase) for phrase in phrases):
            raise ValueError("variable values require Sentence pattern matching")
        if not allow_empty_normalized_phrases and any(
            not _has_trigger_word(_basic_normalize(phrase)) for phrase in phrases
        ):
            raise ValueError(_EMPTY_NORMALIZED_PHRASE)

    action_type = value.get("action_type", "local_action")
    if action_type not in ACTION_TYPES:
        raise ValueError("unsupported action type")
    raw_action = value.get("action", {})
    if (
        action_type == "model_routing"
        and isinstance(raw_action, Mapping)
        and "continue_to_ai" not in raw_action
    ):
        # Preserve historical routing behaviour once for legacy rules. New and
        # edited rules store this choice explicitly, so matching no longer decides
        # whether the provider is called.
        raw_action = {
            **raw_action,
            "continue_to_ai": match_type not in {"equals", "sentence_pattern"},
        }
    action = _validate_action(
        action_type,
        raw_action,
        validate_script_schema=validate_script_schema,
        capture_names=set(slot_names),
        allow_legacy_routing=allow_legacy_routing,
    )
    continue_matching = value.get("continue_matching", False)
    if not isinstance(continue_matching, bool):
        raise ValueError("continue_matching must be true or false")
    needs_matching_repair = continue_matching and not action["continue_to_ai"]
    if needs_matching_repair and not allow_legacy_matching:
        raise ValueError(CONTINUE_MATCHING_REPAIR)
    ai_input_mode = value.get("ai_input_mode", "original")
    if not isinstance(ai_input_mode, str) or ai_input_mode not in {
        "original",
        "capture",
        "custom",
    }:
        raise ValueError(
            "AI input must be Original request, Captured value or Custom input"
        )
    ai_input_capture = value.get("ai_input_capture")
    ai_input_custom = value.get("ai_input_custom")
    input_references: set[str] = set()
    if ai_input_mode == "capture":
        if match_type != "sentence_pattern" or not isinstance(ai_input_capture, str):
            raise ValueError("Captured AI input requires a Sentence Pattern capture")
        input_references = {ai_input_capture}
    elif ai_input_capture is not None:
        raise ValueError(
            f"{'Original' if ai_input_mode == 'original' else 'Custom'} AI input cannot select a capture"
        )
    if ai_input_mode == "custom":
        ai_input_custom = _validate_ai_input_text(
            ai_input_custom, MAX_CUSTOM_AI_INPUT_CHARS, "Custom AI input"
        )
        input_references = set(SLOT_REFERENCE.findall(ai_input_custom))
    elif ai_input_custom is not None:
        raise ValueError("Only Custom input can include a custom request")
    input_label = (
        "Captured AI input" if ai_input_mode == "capture" else "Custom AI input"
    )
    if input_references and sentence_valid:
        if input_references - set(slot_names):
            raise ValueError(f"{input_label} must exist in every trigger")
        required_phrases = (
            compiled_phrases
            if validate_sentence_pattern
            else [_compile_sentence_pattern(phrase) for phrase in phrases]
        )
        if any(
            input_references.difference(
                cast(
                    CompiledSentencePattern, item.sentence_pattern
                ).required_capture_names
            )
            for item in required_phrases
        ):
            raise ValueError(f"{input_label} must be present on every match")
    if ai_input_mode != "original" and not action["continue_to_ai"]:
        raise ValueError(f"{input_label} requires Continue to AI")
    skips = value.get("request_skips", [])
    if not isinstance(skips, list) or any(
        item not in ("exposed_states", "function_tools", "saved_memories", "knowledge")
        for item in skips
    ):
        raise ValueError(
            "Invalid request_skips. Choose only supported AI context and tools."
        )
    if skips and not action["continue_to_ai"]:
        raise ValueError("Skipping context or tools requires Continue to AI")
    conditions = value.get("conditions", [])
    if not isinstance(conditions, list) or len(conditions) > MAX_ACTIONS:
        raise ValueError("Only when conditions must be a list of at most 20 conditions")
    _validate_script_complexity(conditions)
    try:
        cv.CONDITIONS_SCHEMA(deepcopy(conditions))
    except Exception as err:
        raise ValueError(f"Invalid Only when condition: {err}") from err
    group_id = value.get("group_id")
    if group_id is not None:
        group_id = _clean(group_id, 64, "group id")
    if action_type == "model_routing":
        referenced_slots = (
            set()
            if action["continue_to_ai"]
            else _referenced_slots(action["success_response"])
        )
    else:
        referenced_slots = _referenced_slots(action) | _legacy_action_slots(raw_action)
    shortcut = SHORTCUT_VERSION_FIELD in value
    if shortcut:
        version = value[SHORTCUT_VERSION_FIELD]
        if type(version) is not int or version != SHORTCUT_VERSION:
            raise ValueError("Unsupported conversational Request Rule version")
        if action_type != "local_action" or action["continue_to_ai"]:
            raise ValueError(
                "Rules created in conversation must stay local. Create a separate Request Rule for AI routing."
            )
        try:
            shortcut_records(action["actions"], stored=True)
        except ValueError as err:
            raise ValueError(
                f"{err}. Create a separate Request Rule for other actions."
            ) from err
    response_version = value.get(FUNCTION_RESPONSE_VERSION_FIELD)
    if FUNCTION_RESPONSE_VERSION_FIELD in value and type(response_version) is not int:
        raise ValueError("Function response version must be an integer")
    preserve_legacy = not validate_script_schema or allow_legacy_function_responses
    if not preserve_legacy:
        response_version = None
    if action_type == "local_action":
        response_capture, alias_fields, alias_names = _function_response_usage(action)
        if alias_fields and preserve_legacy:
            # Historical static placeholders can refer to a retired alias. Keep
            # their authored text for repair instead of rejecting on load.
            referenced_slots -= alias_names
        elif not preserve_legacy:
            if alias_fields or _has_retired_result_placeholder(action):
                raise ValueError(FUNCTION_RESULT_ALIAS_REPAIR)
            if response_capture:
                response_version = FUNCTION_RESPONSE_VERSION
    unknown_slots = referenced_slots - set(slot_names)
    if unknown_slots and (validate_sentence_pattern or sentence_valid):
        raise ValueError("unknown captured value: " + ", ".join(sorted(unknown_slots)))
    if (
        action_type == "model_routing"
        and not action["continue_to_ai"]
        and not needs_matching_repair
        and action["scope"] == "request"
    ):
        raise ValueError(
            "Request-only routing requires Continue to AI; enable it or use "
            "the rest of the conversation scope"
        )
    behavior = value.get("matching_behavior", "defaults")
    if not isinstance(behavior, str) or behavior not in {"defaults", "custom"}:
        raise ValueError("matching_behavior must be defaults or custom")
    matching = validate_matching_settings(value.get("matching", DEFAULT_MATCHING))
    order = value.get("order", 0)
    if isinstance(order, bool) or not isinstance(order, int) or order < 0:
        raise ValueError("order must be a non-negative integer")
    enabled = value.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    return {
        "id": rule_id,
        "name": name,
        "enabled": enabled,
        **({SHORTCUT_VERSION_FIELD: SHORTCUT_VERSION} if shortcut else {}),
        "phrases": phrases,
        "match_type": match_type,
        "action_type": action_type,
        "action": action,
        "matching_behavior": behavior,
        "matching": matching,
        "order": order,
        "slots": [{"name": item} for item in slot_names],
        "conditions": deepcopy(conditions),
        "group_id": group_id,
        **({"continue_matching": True} if needs_matching_repair else {}),
        **({"request_skips": sorted(set(skips))} if skips else {}),
        "ai_input_mode": ai_input_mode,
        "ai_input_capture": ai_input_capture,
        **({"ai_input_custom": ai_input_custom} if ai_input_mode == "custom" else {}),
        **(
            {FUNCTION_RESPONSE_VERSION_FIELD: response_version}
            if response_version is not None
            else {}
        ),
    }


def _stored_slot_names(value: Mapping[str, Any]) -> list[str]:
    """Recover prior capture metadata when a stored legacy pattern cannot parse."""
    result: list[str] = []
    raw_slots = value.get("slots", [])
    if not isinstance(raw_slots, Sequence) or isinstance(raw_slots, (str, bytes)):
        return result
    for slot in raw_slots:
        if (
            isinstance(slot, Mapping)
            and isinstance(slot.get("name"), str)
            and SLOT_NAME.fullmatch(str(slot["name"]))
            and slot["name"] not in RESERVED_CAPTURE_NAMES
        ):
            result.append(str(slot["name"]))
    return sorted(set(result))


def _validate_total_pattern_states(
    rules: Sequence[Mapping[str, Any]], *, inactive_rule_ids: Collection[str] = ()
) -> None:
    """Account in loader order, retaining unchanged inactive rules for repair."""
    total = 0
    for rule in sorted(
        rules, key=lambda item: (item["order"], item["name"].casefold(), item["id"])
    ):
        if not rule.get("enabled") or rule.get("match_type") != "sentence_pattern":
            continue
        phrases = rule.get("phrases", [])
        if not isinstance(phrases, Sequence) or isinstance(phrases, str):
            continue
        try:
            compiled = [compile_sentence_pattern(str(phrase)) for phrase in phrases]
            if any(
                set(item.capture_names) != set(compiled[0].capture_names)
                for item in compiled[1:]
            ):
                raise ValueError("all sentence variants must capture the same slots")
            state_count = sum(item.state_count for item in compiled)
            if total + state_count > MAX_AGENT_PATTERN_STATES:
                raise ValueError(
                    "enabled sentence patterns exceed the per-agent compiled "
                    f"state limit of {MAX_AGENT_PATTERN_STATES}"
                )
        except ValueError:
            if rule.get("id") in inactive_rule_ids:
                continue
            raise
        total += state_count


def _validate_action(
    action_type: str,
    value: Any,
    *,
    validate_script_schema: bool = True,
    capture_names: set[str] | None = None,
    allow_legacy_routing: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("action must be an object")
    if action_type == "local_action":
        allowed = {
            "actions",
            "success_response",
            "failure_response",
            "canonical_signature",
            "continue_to_ai",
        }
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(
                "unknown local action fields: " + ", ".join(sorted(unknown))
            )
        actions_value = value.get("actions")
        if not isinstance(actions_value, Sequence) or isinstance(actions_value, str):
            raise ValueError("actions must be a list")
        if not actions_value or len(actions_value) > MAX_ACTIONS:
            raise ValueError(f"actions must contain 1 to {MAX_ACTIONS} items")
        actions = _validate_script_sequence(
            actions_value,
            validate_schema=validate_script_schema,
            capture_names=capture_names,
        )
        continue_to_ai = value.get("continue_to_ai", False)
        if not isinstance(continue_to_ai, bool):
            raise ValueError("continue_to_ai must be true or false")
        return {
            "actions": actions,
            "success_response": _clean(
                value.get("success_response", "Done"), 500, "success_response"
            ),
            "failure_response": _clean(
                value.get("failure_response", "Sorry, that did not work"),
                500,
                "failure_response",
            ),
            "canonical_signature": canonical_action_signature(actions),
            "continue_to_ai": continue_to_ai,
        }
    allowed = {
        "model",
        "azure_model",
        "reasoning_effort",
        "scope",
        "reset",
        "success_response",
        "continue_to_ai",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ValueError("unknown model routing fields: " + ", ".join(sorted(unknown)))
    reset = value.get("reset", False)
    if not isinstance(reset, bool):
        raise ValueError("reset must be true or false")
    continue_to_ai = value.get("continue_to_ai", True)
    if not isinstance(continue_to_ai, bool):
        raise ValueError("continue_to_ai must be true or false")
    scope = value.get("scope", "request")
    if scope not in ROUTING_SCOPES:
        raise ValueError("unsupported routing scope")
    model = str(value.get("model") or "").strip()
    underlying_model = str(value.get("azure_model") or "").strip()
    effort = str(value.get("reasoning_effort") or "").strip()
    dynamic = _routing_uses_captures(value)
    if dynamic and not allow_legacy_routing:
        raise ValueError(DYNAMIC_ROUTING_REPAIR)
    if reset and not dynamic:
        model = ""
        underlying_model = ""
        effort = ""
    if (
        not reset
        and not model
        and not effort
        and (value.get("continue_to_ai") is not True or underlying_model)
    ):
        raise ValueError("model routing must set a model or reasoning effort")
    if effort and not dynamic and effort not in all_reasoning_efforts():
        raise ValueError("unsupported reasoning effort")
    return {
        "model": model or None,
        **({"azure_model": underlying_model} if underlying_model else {}),
        "reasoning_effort": effort or None,
        "scope": scope,
        "reset": reset,
        "continue_to_ai": continue_to_ai,
        "success_response": _clean(
            value.get(
                "success_response",
                "Using the configured defaults" if reset else "Updated",
            ),
            500,
            "success_response",
        ),
    }


def _validate_ha_action(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("each Home Assistant action must be an object")
    unknown = set(value) - {"domain", "service", "target", "data"}
    if unknown:
        raise ValueError(
            "unknown Home Assistant action fields: " + ", ".join(sorted(unknown))
        )
    domain = _clean(value.get("domain"), 64, "domain")
    service = _clean(value.get("service"), 64, "service")
    if not re.fullmatch(r"[a-z0-9_]+", domain) or not re.fullmatch(
        r"[a-z0-9_]+", service
    ):
        raise ValueError("action domain and service must use lowercase slugs")
    if not isinstance(value.get("target", {}), Mapping) or not isinstance(
        value.get("data", {}), Mapping
    ):
        raise ValueError("action target and data must be objects")
    return {
        "action": f"{domain}.{service}",
        "target": _migrate_slot_templates(dict(value.get("target", {}))),
        "data": _migrate_slot_templates(dict(value.get("data", {}))),
    }


def _validate_local_action(value: Any) -> dict[str, Any]:
    """Migrate one legacy HA or configured-function action to native syntax."""
    if isinstance(value, Mapping) and value.get("type") == "function":
        unknown = set(value) - {
            "type",
            "function",
            "arguments",
            "result_alias",
            "step_id",
        }
        if unknown:
            raise ValueError(
                "unknown function action fields: " + ", ".join(sorted(unknown))
            )
        function_name = _clean(value.get("function"), 120, "function")
        arguments = value.get("arguments", {})
        if not isinstance(arguments, Mapping):
            raise ValueError("function arguments must be an object")
        normalized_arguments: dict[str, Any] = {}
        for name, binding in arguments.items():
            if not isinstance(name, str) or not SLOT_NAME.fullmatch(name):
                raise ValueError("function argument names must be simple identifiers")
            if not isinstance(binding, Mapping):
                normalized_arguments[name] = _migrate_slot_templates(binding)
                continue
            source = binding.get("source", "fixed")
            if source == "slot":
                if set(binding) != {"source", "slot"}:
                    raise ValueError("slot arguments need only source and slot")
                slot = binding.get("slot")
                if not isinstance(slot, str) or not SLOT_NAME.fullmatch(slot):
                    raise ValueError("slot argument must name a captured value")
                normalized_arguments[name] = "{" + slot + "}"
            elif source == "fixed":
                if set(binding) - {"source", "value"}:
                    raise ValueError("fixed arguments need only source and value")
                normalized_arguments[name] = _migrate_slot_templates(
                    binding.get("value")
                )
            else:
                raise ValueError("function argument source must be fixed or slot")
        return {
            "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
            "data": {
                "function": function_name,
                "arguments": normalized_arguments,
                **(
                    {"result_alias": value["result_alias"]}
                    if "result_alias" in value
                    else {}
                ),
                **({"step_id": value["step_id"]} if "step_id" in value else {}),
            },
        }
    if isinstance(value, Mapping) and value.get("type") == "home_assistant":
        value = {key: item for key, item in value.items() if key != "type"}
    return _validate_ha_action(value)


def _migrate_slot_templates(value: Any) -> Any:
    """Preserve captured strings in legacy native script bindings."""
    if isinstance(value, str):
        # Native execution protects brace captures with _SlotReferenceTemplate.
        # Preserve authored Jinja: prior migrations have no provenance that can
        # distinguish generated Jinja from an intentionally authored template.
        return value
    if isinstance(value, Mapping):
        if set(value) == {"value_from", "slot"} and value.get("value_from") == "slot":
            return "{" + str(value["slot"]) + "}"
        return {key: _migrate_slot_templates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_migrate_slot_templates(item) for item in value]
    return value


def _legacy_action_slots(value: Any) -> set[str]:
    """Collect slot references only from recognizably legacy local actions."""
    if not isinstance(value, Mapping):
        return set()
    actions = value.get("actions", [])
    if not isinstance(actions, Sequence) or isinstance(actions, str):
        return set()
    result: set[str] = set()
    for action in actions:
        if not isinstance(action, Mapping) or not (
            ("domain" in action and "service" in action)
            or action.get("type") in {"function", "home_assistant"}
        ):
            continue
        result.update(_referenced_slots(action))
    return result


def _validate_script_sequence(
    value: Sequence[Any],
    *,
    validate_schema: bool = True,
    capture_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate native HA script syntax and enforce conservative size bounds."""
    migrated: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError("each Home Assistant action must be an object")
        if ("domain" in item and "service" in item) or item.get("type") in {
            "function",
            "home_assistant",
        }:
            migrated.append(_validate_local_action(item))
        else:
            migrated.append(dict(deepcopy(item)))
    migrated = _normalize_script_containers(migrated)
    _validate_script_complexity(migrated)
    if not validate_schema:
        return migrated
    try:
        cv.SCRIPT_SCHEMA(
            _prepare_concrete_captures(
                migrated,
                {name: "request_rule_template" for name in capture_names}
                if capture_names is not None
                else None,
                validation=True,
            )
        )
    except Exception as err:
        raise ValueError(f"invalid Home Assistant action sequence: {err}") from err
    return migrated


MATCH_REPAIR = "_match_repair"
ROUTING_CHOICE_FIELDS = ("model", "azure_model", "reasoning_effort")
DYNAMIC_ROUTING_REPAIR = (
    "Captured routing choices were removed. Replace captures in Model, Underlying "
    "Azure model, and Reasoning effort with fixed choices, then save the rule."
)
CONTINUE_MATCHING_REPAIR = (
    "Continue matching was removed. Combine the required steps in one Request Rule, "
    "or enable Continue to AI if it should hand off after those steps."
)
FUNCTION_RESPONSE_REPAIR_PREFIX = "Function response format changed."
FUNCTION_RESPONSE_REPAIR = (
    f"{FUNCTION_RESPONSE_REPAIR_PREFIX} Review templates that read Function response "
    "variables, remove the old extra result layer where used, then confirm and save "
    "the rule."
)
FUNCTION_RESULT_ALIAS_REPAIR = (
    "Function result aliases were removed. Remove the result_alias and step_id fields "
    "and replace alias references with a Home Assistant response variable and a "
    "Set conversation response action."
)


def _could_call_function(step: Mapping[str, Any]) -> bool:
    """Find direct or potentially dynamic EOAI service selectors."""
    if is_function_service_action(step):
        return True
    service = step.get("action", step.get("service", step.get("service_template")))
    if not isinstance(service, str):
        return False
    capture = SLOT_REFERENCE.search(service)
    if not (capture or is_template_string(service)):
        return False
    marker_starts = [
        index for marker in ("{{", "{%", "{#") if (index := service.find(marker)) >= 0
    ]
    if capture:
        marker_starts.append(capture.start())
    prefix = service[: min(marker_starts)].strip().lower()
    return f"{DOMAIN}.{SERVICE_CALL_FUNCTION}".startswith(prefix)


def _function_response_usage(action: Mapping[str, Any]) -> tuple[bool, bool, set[str]]:
    """Detect affected native actions without rendering or rewriting templates."""
    response_capture = False
    alias_fields = False
    alias_names: set[str] = set()
    for step in _iter_script_actions(action["actions"]):
        if not _could_call_function(step):
            continue
        response_capture |= "response_variable" in step
        # Examine only service data at its own level. An arguments object or an
        # unrelated service may legitimately use either of these field names.
        for data_field in ("data", "data_template"):
            payload = step.get(data_field)
            if not isinstance(payload, Mapping):
                continue
            alias_fields = alias_fields or bool(
                _RETIRED_FUNCTION_RESULT_FIELDS.intersection(payload)
            )
            if isinstance(alias := payload.get("result_alias"), str):
                alias_names.add(alias)
    return response_capture, alias_fields, alias_names


def _has_retired_result_placeholder(action: Mapping[str, Any]) -> bool:
    """Keep single-brace dotted aliases blocked without interpreting Jinja."""

    def contains(value: Any) -> bool:
        if isinstance(value, str):
            return RETIRED_RESULT_REFERENCE.search(value) is not None
        if isinstance(value, Mapping):
            return any(contains(item) for item in value.values())
        if isinstance(value, list):
            return any(contains(item) for item in value)
        return False

    return contains(action["actions"]) or contains(action.get("success_response"))


def _function_response_needs_review(rule: Mapping[str, Any]) -> bool:
    return (
        rule.get("action_type") == "local_action"
        and rule.get(FUNCTION_RESPONSE_VERSION_FIELD) != FUNCTION_RESPONSE_VERSION
        and _function_response_usage(rule["action"])[0]
    )


def _routing_uses_captures(action: Mapping[str, Any]) -> bool:
    """Identify retired route substitutions without rendering or rewriting them."""
    return any(
        SLOT_REFERENCE.search(value) or is_template_string(value)
        for field in ROUTING_CHOICE_FIELDS
        if (value := str(action.get(field) or ""))
    )


def request_rule_repair(rule: Mapping[str, Any]) -> str | None:
    """Describe rules that must block before executing their saved actions."""
    if rule.get("action_type") == "local_action":
        action = rule["action"]
        capture, alias_fields, _ = _function_response_usage(action)
        retired_alias = alias_fields or _has_retired_result_placeholder(action)
        if (
            capture
            and rule.get(FUNCTION_RESPONSE_VERSION_FIELD) != FUNCTION_RESPONSE_VERSION
        ):
            return (
                f"{FUNCTION_RESPONSE_REPAIR} {FUNCTION_RESULT_ALIAS_REPAIR}"
                if retired_alias
                else FUNCTION_RESPONSE_REPAIR
            )
        if retired_alias:
            return FUNCTION_RESULT_ALIAS_REPAIR
    if rule.get("action_type") == "model_routing" and _routing_uses_captures(
        rule["action"]
    ):
        return DYNAMIC_ROUTING_REPAIR
    if rule.get("continue_matching") and not rule.get("action", {}).get(
        "continue_to_ai"
    ):
        return CONTINUE_MATCHING_REPAIR
    return None


def _mask_script_templates(
    value: Any, *, key: str | None = None, parent_key: str | None = None
) -> Any:
    """Validate the same native structure used at runtime, with sample captures."""
    return _prepare_concrete_captures(value, None, validation=True)


def _prepare_concrete_captures(
    value: Any,
    slots: Mapping[str, str] | None,
    *,
    validation: bool = False,
    concrete: bool = False,
    key: str | None = None,
    lazy_capture: Callable[[re.Match[str]], str] | None = None,
    _selectors: dict[int, frozenset[str]] | None = None,
) -> Any:
    """Resolve concrete HA selectors; leave native lazy fields to HA templates."""
    if _selectors is None:
        _selectors = script_selector_fields(value)
    if isinstance(value, Mapping):
        selector_fields = _selectors.get(id(value), frozenset())
        return {
            name: _prepare_concrete_captures(
                item,
                slots,
                validation=validation,
                key=str(name),
                concrete=name in selector_fields,
                lazy_capture=lazy_capture,
                _selectors=_selectors,
            )
            for name, item in value.items()
        }
    if isinstance(value, list):
        return [
            _prepare_concrete_captures(
                item,
                slots,
                validation=validation,
                concrete=concrete,
                key=key,
                lazy_capture=lazy_capture,
                _selectors=_selectors,
            )
            for item in value
        ]
    if not isinstance(value, str):
        return value
    if concrete:

        def capture(match: re.Match[str]) -> str:
            name = next((name for name in match.groups()[:5] if name is not None), None)
            if name is None or (
                match.group(4) is not None and (slots is None or name not in slots)
            ):
                raise ValueError(
                    f"Home Assistant {key} requires a concrete selector; use a capture"
                )
            if validation:
                if slots is not None and name not in slots:
                    raise ValueError(
                        f"Home Assistant {key} requires a capture available before execution"
                    )
                return "request_rule_template"
            if slots is None or name not in slots:
                raise ValueError(f"Captured selector {name} is unavailable")
            return slots[name]

        rendered = DETERMINISTIC_CAPTURE_REFERENCE.sub(capture, value)
        if (
            validation
            and key in {"entity_id", "scene", "zone"}
            and rendered == "request_rule_template"
        ):
            domain = {"zone": "zone", "scene": "scene"}.get(key, "light")
            rendered = f"{domain}.request_rule_template"
        return rendered
    if validation:
        # Native HA accepts templates only in its supported lazy fields. Do not
        # hide unsupported placements behind arbitrary field-name substitutes.
        return SLOT_REFERENCE.sub(
            lambda match: "{{ request.slots[" + repr(match.group(1)) + "] }}", value
        )
    return SLOT_REFERENCE.sub(lazy_capture, value) if lazy_capture else value


def _validate_script_complexity(value: Any, *, depth: int = 0) -> int:
    if depth > MAX_SCRIPT_DEPTH:
        raise ValueError(f"action sequence exceeds maximum depth {MAX_SCRIPT_DEPTH}")
    if isinstance(value, Mapping):
        total = 1 + sum(
            _validate_script_complexity(item, depth=depth + 1)
            for item in value.values()
        )
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        total = 1 + sum(
            _validate_script_complexity(item, depth=depth + 1) for item in value
        )
    else:
        total = 1
    if total > MAX_SCRIPT_NODES:
        raise ValueError(f"action sequence exceeds {MAX_SCRIPT_NODES} nodes")
    return total


def _referenced_slots(value: Any) -> set[str]:
    """Collect deterministic slot references from a persisted rule value."""
    if isinstance(value, str):
        return set(SLOT_REFERENCE.findall(value))
    if isinstance(value, Mapping):
        if value.get("source") == "slot" and isinstance(value.get("slot"), str):
            return {str(value["slot"])}
        if value.get("value_from") == "slot" and isinstance(value.get("slot"), str):
            return {str(value["slot"])}
        result: set[str] = set()
        for item in value.values():
            result.update(_referenced_slots(item))
        return result
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        result = set()
        for item in value:
            result.update(_referenced_slots(item))
        return result
    return set()


def resolve_slot_values(value: Any, slots: Mapping[str, str]) -> Any:
    """Resolve safe slot references recursively without evaluating templates."""
    if isinstance(value, str):
        return SLOT_REFERENCE.sub(lambda match: slots[match.group(1)], value)
    if isinstance(value, Mapping):
        if set(value) == {"value_from", "slot"} and value.get("value_from") == "slot":
            return slots[str(value["slot"])]
        return {key: resolve_slot_values(item, slots) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve_slot_values(item, slots) for item in value]
    return value


def resolve_function_arguments(
    arguments: Mapping[str, Mapping[str, Any]], slots: Mapping[str, str]
) -> dict[str, Any]:
    """Resolve fixed and request-backed function arguments."""
    return {
        name: (
            slots[str(binding["slot"])]
            if binding.get("source") == "slot"
            else binding.get("value")
        )
        for name, binding in arguments.items()
    }


def canonical_action_signature(actions: Sequence[Mapping[str, Any]]) -> str:
    """Stable action identity for future Suggested Local Commands comparisons."""
    import json

    return json.dumps(actions, sort_keys=True, separators=(",", ":"))


def _iter_script_actions(
    sequence: Sequence[Mapping[str, Any]],
    *,
    depth: int = 0,
    budget: list[int] | None = None,
) -> Iterator[Mapping[str, Any]]:
    """Inspect shared canonical structure using this caller's existing limits."""
    return iter_script_actions(
        sequence,
        depth=depth,
        budget=budget,
        max_depth=MAX_SCRIPT_DEPTH,
        max_nodes=MAX_SCRIPT_NODES,
    )


def rule_has_sensitive_actions(rule: Mapping[str, Any]) -> bool:
    """Flag tolerant matching for sensitive actions anywhere in a script tree."""
    if rule.get("action_type") != "local_action":
        return False
    actions = cast(Mapping[str, Any], rule.get("action", {})).get("actions", [])
    for action in _iter_script_actions(cast(Sequence[Mapping[str, Any]], actions)):
        service_name = str(action.get("action", action.get("service", ""))).casefold()
        domain, _, service = service_name.partition(".")
        if (
            domain in SENSITIVE_DOMAINS
            or service_name in SENSITIVE_SERVICES
            or (domain == "cover" and service.startswith(("open_", "close_")))
        ):
            return True
    return False


def request_rule_function_active() -> bool:
    """Identify execution that belongs to a configured Request Rule."""
    return _ACTIVE_RULE_ACTION.get().function_executor is not None


async def async_call_active_function(function: str, arguments: Any) -> Any:
    """Execute an integration function in the active Request Rule context."""
    execution = _ACTIVE_RULE_ACTION.get()
    executor = execution.function_executor
    if executor is None:
        raise HomeAssistantError(
            "This action is only available while a Request Rule is running"
        )
    if not isinstance(arguments, Mapping):
        raise HomeAssistantError("Function arguments must be an object")
    try:
        return await executor(function, dict(arguments))
    except (EffectOutcomeUnknown, EffectResultUnavailable) as err:
        # HA may consume a recoverable service failure. Retain the producer's
        # outcome in the owning rule even if native execution goes on.
        if execution.effect_error is None or (
            isinstance(err, EffectOutcomeUnknown)
            and not isinstance(execution.effect_error, EffectOutcomeUnknown)
        ):
            execution.effect_error = err
        raise


def _require_exact_integer_update(previous: Any, updated: Any) -> None:
    """Reject lossy whole-rule edits without changing private restoration data.

    Browser JSON numbers cannot represent every stored integer. A native caller
    can retain an exact value, but a rounded/removed/retyped value must not silently
    replace it. Field-only toggles hydrate their full candidate on the server.
    """
    pending = [(previous, updated)]
    while pending:
        before, after = pending.pop()
        if type(before) is int and abs(before) > 2**53 - 1:
            if type(after) is not int or after != before:
                raise ValueError(
                    "This edit would change an integer outside the browser's exact "
                    "range. Reload the Rule; enable/disable remains available. "
                    "Use a lossless private import to change those values."
                )
        elif isinstance(before, Mapping):
            mapping = after if isinstance(after, Mapping) else {}
            pending.extend((item, mapping.get(key)) for key, item in before.items())
        elif isinstance(before, list):
            items = after if isinstance(after, list) else []
            pending.extend(
                (item, items[index] if index < len(items) else None)
                for index, item in enumerate(before)
            )


def _native_action_sequence(
    actions: Sequence[Mapping[str, Any]], slots: Mapping[str, str]
) -> list[dict[str, Any]]:
    """Resolve selectors and pass exact request captures to native templates."""
    slot_lookup_name = f"__eoai_slot_text_{uuid4().hex}"

    def lazy_capture(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in slots:
            return "{{ " + slot_lookup_name + "(" + repr(name) + ") }}"
        return match.group(0)

    return [
        _prepare_concrete_captures(step, slots, lazy_capture=lazy_capture)
        for step in actions
    ]


def _outcome_probes(
    actions: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], str, str]:
    """Observe normal completion and successful stops via HA script variables.

    Initialize markers in the outer script scope so native nested sequences can
    update them too. Parallel branches retain HA's own variable write ordering.
    """
    completed = f"__eoai_completed_{uuid4().hex}"
    stopped = f"__eoai_stopped_{uuid4().hex}"

    def instrument(
        action: Mapping[str, Any],
        kind: ScriptRewriteKind,
        descend: Callable[[], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if kind != "sequence" or "stop" not in action:
            return [descend()]
        marker = {"variables": {stopped: not cv.boolean(action.get("error", False))}}
        if "enabled" in action:
            # Let HA evaluate enabled once for the probe and its Stop. Do not
            # revisit this generated sequence or instrument its Stop again.
            stop = dict(action)
            enabled = stop.pop("enabled")
            return [
                {
                    "sequence": [marker, stop],
                    "enabled": enabled,
                    **{
                        name: action[name]
                        for name in ("alias", "continue_on_error")
                        if name in action
                    },
                }
            ]
        return [marker, descend()]

    sequence = [{"variables": {completed: False, stopped: False}}]
    sequence.extend(rewrite_script_actions(actions, instrument))
    sequence.append({"variables": {completed: True}})
    return sequence, completed, stopped


def _resolve_guest_slot_templates(
    value: Any, slots: Mapping[str, str], *, include_legacy: bool = False
) -> Any:
    """Resolve only deterministic captured-value templates for Guest preflight."""

    def replace_slot(match: re.Match[str]) -> str:
        if match.group(5) is not None and not include_legacy:
            return match.group(0)
        name = next((name for name in match.groups()[:5] if name is not None), None)
        if name is None or name not in slots:
            raise GuestModeDenied(GUEST_MODE_UNAVAILABLE)
        return slots[name]

    if isinstance(value, str):
        return DETERMINISTIC_CAPTURE_REFERENCE.sub(replace_slot, value)
    if isinstance(value, Mapping):
        if (
            include_legacy
            and set(value) == {"value_from", "slot"}
            and value.get("value_from") == "slot"
        ):
            return slots[str(value["slot"])]
        return {
            key: _resolve_guest_slot_templates(
                item, slots, include_legacy=include_legacy
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _resolve_guest_slot_templates(item, slots, include_legacy=include_legacy)
            for item in value
        ]
    return value


def _map_script_effect_templates(
    sequence: Sequence[Mapping[str, Any]], transform: Callable[[Any], Any]
) -> list[dict[str, Any]]:
    """Transform effect inputs while retaining trusted native conditions.

    Walk only native action containers. A similarly named key in service data
    is still an effect input and must not bypass Guest read checks.
    """

    def preserve_conditions(
        action: Mapping[str, Any],
        kind: ScriptRewriteKind,
        descend: Callable[[], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if kind != "choose" and "condition" in action:
            return [dict(action)]
        return [descend()]

    return rewrite_script_actions(
        sequence, preserve_conditions, transform_input=transform
    )


def _guest_script_allowed(
    hass: HomeAssistant,
    sequence: Sequence[Mapping[str, Any]],
    policy: GuestCapabilityPolicy,
    *,
    slots: Mapping[str, str] | None = None,
) -> bool:
    """Authorize effects without interpreting native wait/condition templates."""

    def check_effect_templates(value: Any) -> Any:
        if not _guest_template_reads_allowed(hass, value, policy, slots or {}):
            raise GuestModeDenied(GUEST_MODE_UNAVAILABLE)
        return value

    try:
        _map_script_effect_templates(sequence, check_effect_templates)
    except GuestModeDenied:
        return False
    for item in _iter_script_actions(sequence):
        if "condition" in item:
            continue
        if slots is not None and any(
            key in item for key in ("action", "service", "scene")
        ):
            item = _resolve_guest_slot_templates(item, slots)
        if "scene" in item:
            item = {"action": "scene.turn_on", "target": {"entity_id": item["scene"]}}
        action_name = item.get("action", item.get("service"))
        if action_name is not None:
            if not isinstance(action_name, str):
                return False
            if is_function_service_action(item):
                data = effective_service_payload(item)
                if not isinstance(data, Mapping):
                    return False
                function_name = data.get("function")
                if not isinstance(
                    function_name, str
                ) or not policy.allows_configured_tool(function_name):
                    return False
                continue
            if not guest_arguments_allowed_runtime(
                hass,
                item,
                policy,
                control=True,
                require_entity_selector=True,
            ):
                return False
        elif any(key in item for key in ("device_id", "event", "event_type")):
            return False
    return True


async def _async_guest_functions_allowed(
    hass: HomeAssistant,
    sequence: Sequence[Mapping[str, Any]],
    policy: GuestCapabilityPolicy,
    slots: Mapping[str, str],
    request_options: Mapping[str, Any] | None,
) -> bool:
    """Validate every requested Function before any sequence effect starts."""
    from .agent_config import function_tool_enabled
    from .function_execution import async_validate_function_arguments
    from .function_tool_quarantine import (
        _runtime_configured_function_tools,
        _runtime_validate_function_groups,
    )
    from .functions.security import (
        FunctionSecurity,
        classify_tool,
        contains_indirect_service_call,
    )

    tools = None
    for step in _iter_script_actions(sequence):
        if not is_function_service_action(step):
            continue
        if tools is None:
            options = request_options or {}
            tools = _runtime_configured_function_tools(options)
            groups = _runtime_validate_function_groups(
                options.get("function_groups", []), tools, options=options
            )
            disabled = {
                name
                for group in groups
                if group.get("enabled", True) is not True
                for name in group["functions"]
            }
            tools = [
                tool
                for tool in tools
                if function_tool_enabled(tool) and tool["spec"]["name"] not in disabled
            ]
        data = _resolve_guest_slot_templates(
            effective_service_payload(step), slots, include_legacy=True
        )
        if not isinstance(data, Mapping):
            return False
        tool = next(
            (tool for tool in tools if tool["spec"]["name"] == data.get("function")),
            None,
        )
        if tool is None or (
            policy.legacy_function_flags and tool.get("guest_allowed") is not True
        ):
            return False
        level = classify_tool(tool)
        if level > FunctionSecurity.CONTROL:
            return False
        arguments = data.get("arguments", {})
        # Never guess a Guest target from an unresolved legacy result reference.
        if RETIRED_RESULT_REFERENCE.search(json.dumps(arguments, ensure_ascii=False)):
            return False
        await async_validate_function_arguments(hass, tool["spec"], arguments)
        control = level == FunctionSecurity.CONTROL
        if control and contains_indirect_service_call(arguments, hass):
            return False
        if control and contains_indirect_service_call(tool["function"], hass):
            return False
        if not guest_arguments_allowed_runtime(
            hass, arguments, policy, control=control
        ):
            return False
        if control and not guest_arguments_allowed_runtime(
            hass, tool["function"], policy, control=True
        ):
            return False
    return True


def _guest_effect_template(
    hass: HomeAssistant, source: str, policy: GuestCapabilityPolicy
) -> Template:
    """Bind the effect to the Guest policy of this particular render."""
    from .template import EOAITemplate, template_helpers

    return EOAITemplate(source, hass, template_helpers(hass, guest_policy=policy))


def _guest_template_reads_allowed(
    hass: HomeAssistant,
    value: Any,
    policy: GuestCapabilityPolicy,
    slots: Mapping[str, str],
) -> bool:
    """Authorize the state dependencies of every local-rule template."""
    from jinja2 import meta

    if isinstance(value, Mapping):
        return all(
            _guest_template_reads_allowed(hass, item, policy, slots)
            for item in value.values()
        )
    if isinstance(value, (list, tuple)):
        return all(
            _guest_template_reads_allowed(hass, item, policy, slots) for item in value
        )
    source = value.template if isinstance(value, Template) else value
    if not isinstance(source, str) or ("{{" not in source and "{%" not in source):
        return True
    template = _guest_effect_template(hass, source, policy)
    environment = template._env
    unknown = (
        meta.find_undeclared_variables(environment.parse(source))
        - set(slots)
        - {"request"}
    )
    if unknown:
        # Native-local variables/results may select a different entity at runtime.
        # Do not certify reads that cannot be resolved in this preflight scope.
        return False
    info = template.async_render_to_info({**slots, "request": {"slots": dict(slots)}})
    if info.exception is not None:
        return False
    return _guest_render_info_allowed(hass, info, policy)


def _guest_render_info_allowed(
    hass: HomeAssistant, info: Any, policy: GuestCapabilityPolicy
) -> bool:
    """Check the dependencies observed in one actual template evaluation."""
    if not all(policy.allows_entity_read(entity_id) for entity_id in info.entities):
        return False
    return not (
        (info.all_states or info.domains)
        and any(
            not policy.allows_entity_read(state.entity_id)
            for state in hass.states.async_all()
            if info.all_states or state.domain in info.domains
        )
    )


class _GuestTemplateDenied(ValueError):
    """A fatal privacy violation, including inside recoverable native actions."""


class _RuleTemplate(Template):
    """Render through the wrapped template while preserving HA's call signatures."""

    def __init__(self, source: Template) -> None:
        super().__init__(source.template, source.hass)
        self._source = source

    def async_render(
        self,
        variables: Mapping[str, Any] | None = None,
        parse_result: bool = True,
        limited: bool = False,
        strict: bool = False,
        log_fn: Callable[[int, str], None] | None = None,
        **kwargs: Any,
    ) -> Any:
        # HA's worker-thread render() passes parse_result and limited by
        # position. Those positions mean strict and log_fn on render_to_info.
        return self.async_render_to_info(
            variables,
            parse_result=parse_result,
            limited=limited,
            strict=strict,
            log_fn=log_fn,
            **kwargs,
        ).result()

    def async_render_to_info(self, *args: Any, **kwargs: Any) -> RenderInfo:
        return self._source.async_render_to_info(*args, **kwargs)


class _GuestReadTemplate(_RuleTemplate):
    """Authorize rendered reads before HA can consume the template's result."""

    def __init__(
        self, source: Template, policy: Callable[[], GuestCapabilityPolicy]
    ) -> None:
        super().__init__(source)
        self._policy = policy

    def async_render_to_info(self, *args: Any, **kwargs: Any) -> RenderInfo:
        policy = self._policy()
        if not policy.guest_active:
            return super().async_render_to_info(*args, **kwargs)
        source = _guest_effect_template(self.hass, self._source.template, policy)
        info = source.async_render_to_info(*args, **kwargs)
        if not _guest_render_info_allowed(self.hass, info, policy):
            # ValueError deliberately bypasses HA's ConditionError fallback and
            # continue_on_error handling for ordinary HomeAssistantError values.
            raise _GuestTemplateDenied(GUEST_MODE_UNAVAILABLE)
        return info


def _guard_template_reads(
    value: Any, policy: Callable[[], GuestCapabilityPolicy]
) -> Any:
    """Wrap validated templates, including native-local variable containers."""
    if isinstance(value, Template):
        return _GuestReadTemplate(value, policy)
    if isinstance(value, ScriptVariables):
        return ScriptVariables(_guard_template_reads(value.as_dict(), policy))
    if isinstance(value, Mapping):
        return {
            _guard_template_reads(key, policy): _guard_template_reads(item, policy)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_guard_template_reads(item, policy) for item in value]
    return value


class _SlotReferenceTemplate(_RuleTemplate):
    """Keep captured sentence text as text through native Script rendering."""

    def __init__(self, source: Template, helper: str) -> None:
        super().__init__(source)
        self._helper = helper

    def async_render_to_info(
        self, variables: Mapping[str, Any] | None = None, *args: Any, **kwargs: Any
    ) -> RenderInfo:
        scope = dict(variables or {})
        scope[self._helper] = lambda name: scope["request"]["slots"][name]
        kwargs["parse_result"] = False
        return super().async_render_to_info(scope, *args, **kwargs)


def _preserve_slot_text(value: Any) -> Any:
    if isinstance(value, Template):
        helper = re.search(r"\b__eoai_slot_text_[0-9a-f]{32}\b", value.template)
        return _SlotReferenceTemplate(value, helper.group()) if helper else value
    if isinstance(value, ScriptVariables):
        return ScriptVariables(_preserve_slot_text(value.as_dict()))
    if isinstance(value, Mapping):
        return {key: _preserve_slot_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_preserve_slot_text(item) for item in value]
    return value


def _guard_native_actions(actions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Place live authorization beside effects while preserving HA script scopes."""

    def instrument(
        action: Mapping[str, Any],
        _kind: ScriptRewriteKind,
        descend: Callable[[], dict[str, Any]],
    ) -> list[dict[str, Any]]:
        guarded = []
        if any(name in action for name in ("device_id", "event", "event_type")):
            guard = {
                "action": f"{DOMAIN}.{_GUARD_SERVICE}",
                # These actions bypass the service boundary. Guest policy denies
                # their category; never render their payload or literal metadata.
                "data": {
                    "pending_action": {
                        key: True
                        for key in ("device_id", "event", "event_type")
                        if key in action
                    }
                },
            }
            if "enabled" in action:
                guard["enabled"] = action["enabled"]
            guarded.append(guard)
        guarded.append(descend())
        return guarded

    return rewrite_script_actions(actions, instrument)


def _ensure_action_guard_service(hass: HomeAssistant) -> None:
    """Register an internal guard usable only inside its owning rule execution."""
    if hass.services.has_service(DOMAIN, _GUARD_SERVICE):
        return

    async def guard(call: ServiceCall) -> None:
        authorize = _ACTIVE_RULE_ACTION.get().authorize_action
        if authorize is None:
            raise HomeAssistantError("No active Request Rule action authorization")
        authorize(call.data["pending_action"])

    hass.services.async_register(DOMAIN, _GUARD_SERVICE, guard)


def validate_routed_request_options(
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    ha_snapshot: ToolSnapshot | None = None,
    reserve_ha_tools: bool = False,
    rule: Mapping[str, Any] | None = None,
) -> None:
    """Validate the complete Conversation request selected by a route."""
    from .request import validate_runtime_readiness

    # A retained route must also work on later turns without this rule's skips.
    skip_function_tools = (
        rule is not None
        and rule.get("action", {}).get("scope", "request") == "request"
        and "function_tools" in rule.get("request_skips", ())
    )
    validate_runtime_readiness(
        options,
        entry_data,
        ha_snapshot=ha_snapshot,
        reserve_ha_tools=reserve_ha_tools,
        skip_function_tools=skip_function_tools,
    )


def request_rule_changes_routing(rule: Mapping[str, Any]) -> bool:
    """Whether the rule applies or resets an AI setting."""
    action = rule.get("action", {})
    return rule.get("action_type") == "model_routing" and any(
        action.get(key) for key in ("reset", *ROUTING_CHOICE_FIELDS)
    )


def saved_inherited_reasoning_effort(rule: Mapping[str, Any]) -> str | None:
    """Return the effort from an enabled route that inherits its model."""
    if (
        not rule.get("enabled", True)
        or rule.get("action_type") != "model_routing"
        or request_rule_repair(rule)
    ):
        return None
    action = rule.get("action", {})
    if action.get("reset") or action.get("model") or action.get("azure_model"):
        return None
    effort = action.get("reasoning_effort")
    return effort if isinstance(effort, str) and effort else None


def incompatible_inherited_model_rule(
    rules: Sequence[Mapping[str, Any]],
    current: Mapping[str, Any],
    candidate: Mapping[str, Any],
    entry_data: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    """Find a working saved route that the proposed default would break."""
    from .request import capability_model_identity

    provider = api_provider_from_data(entry_data)

    def validate(
        options: Mapping[str, Any], effort: str, rule: Mapping[str, Any]
    ) -> None:
        _validate_effective_reasoning(
            capability_model_identity(options, entry_data), effort, provider=provider
        )
        validate_routed_request_options(
            {**options, CONF_REASONING_EFFORT: effort},
            entry_data,
            reserve_ha_tools=True,
            rule=rule,
        )

    for rule in rules:
        if (effort := saved_inherited_reasoning_effort(rule)) is None:
            continue
        try:
            validate(current, effort, rule)
        except HomeAssistantError:
            continue
        try:
            validate(candidate, effort, rule)
        except HomeAssistantError:
            return rule
    return None


def validate_rule_model_request(
    rule: Mapping[str, Any],
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    ha_snapshot: ToolSnapshot | None = None,
    reserve_ha_tools: bool = False,
) -> None:
    """Reject statically invalid routes at every Request Rule write boundary."""
    if not request_rule_changes_routing(rule) or request_rule_repair(rule):
        return
    action = rule["action"]
    if action.get("reset"):
        return
    from .model_routing import routed_model_override

    model = action.get("model")
    underlying_model = action.get("azure_model")
    values = routed_model_override(options, model, underlying_model, entry_data)
    effort = action.get("reasoning_effort")
    if effort and not model and not underlying_model:
        # Effort syntax has already been validated. A conversation override
        # can supply a different model, so validate the pair at execution.
        return
    candidate = {
        **options,
        **values,
        **({CONF_REASONING_EFFORT: effort} if effort else {}),
    }
    if effort:
        from .request import capability_model_identity

        _validate_effective_reasoning(
            capability_model_identity(candidate, entry_data),
            effort,
            provider=api_provider_from_data(entry_data),
        )
    validate_routed_request_options(
        candidate,
        entry_data,
        ha_snapshot=ha_snapshot,
        reserve_ha_tools=reserve_ha_tools,
        rule=rule,
    )


def validate_saved_model_routes(
    rules: Sequence[Mapping[str, Any]],
    options: Mapping[str, Any],
    entry_data: Mapping[str, Any],
    *,
    ha_snapshot: ToolSnapshot | None = None,
    reserve_ha_tools: bool = False,
) -> None:
    """Validate enabled static routes against the proposed destination settings."""
    for rule in rules:
        if rule.get("enabled", True):
            try:
                validate_rule_model_request(
                    rule,
                    options,
                    entry_data,
                    ha_snapshot=ha_snapshot,
                    reserve_ha_tools=reserve_ha_tools,
                )
            except HomeAssistantError as err:
                label = rule.get("name", rule.get("id", "unnamed"))
                raise HomeAssistantError(f"Request Rule `{label}`: {err}") from err


def _validate_effective_reasoning(
    model: str, effort: str, *, provider: str | None = None
) -> None:
    """Validate a resolved reasoning value against the model that will receive it."""
    if not get_model_config(model, provider=provider).get("supports_reasoning_effort"):
        raise HomeAssistantError(f"Model {model} does not support reasoning effort")
    if effort not in get_reasoning_effort_options(model, provider=provider):
        raise HomeAssistantError(
            f"Reasoning effort {effort} is not supported by model {model}"
        )


def _validate_ai_input_text(value: Any, maximum: int, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    if len(value) > maximum:
        raise ValueError(f"{field} is too long (maximum {maximum} characters)")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as err:
        raise ValueError(f"{field} contains invalid Unicode") from err
    return value


def rule_provider_input(match: RuleMatch, original_text: str) -> str | None:
    """Resolve selected captures once, before local actions or routing changes."""
    rule = match.rule
    mode = rule.get("ai_input_mode", "original")
    if mode == "custom":
        try:
            authored = _validate_ai_input_text(
                rule.get("ai_input_custom"),
                MAX_CUSTOM_AI_INPUT_CHARS,
                "Custom AI input",
            )
            expanded = resolve_slot_values(authored, match.slots)
            return _validate_ai_input_text(
                expanded, MAX_EXPANDED_AI_INPUT_CHARS, "Expanded custom AI input"
            )
        except KeyError as err:
            raise HomeAssistantError(
                "A capture used in the custom AI input is unavailable"
            ) from err
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
    if mode != "capture":
        return None
    capture = rule.get("ai_input_capture")
    if not isinstance(capture, str):
        raise HomeAssistantError("Captured AI input is unavailable for this request")
    value = match.slots.get(capture)
    if not isinstance(value, str) or not value.strip():
        raise HomeAssistantError("Captured AI input is unavailable for this request")
    # Sentence-ending punctuation is optional matcher syntax, so the capture
    # omits it. Keep it in the provider text when the capture ends the request.
    span = match.slot_spans.get(capture)
    if span is None:
        return value
    tail = original_text.rstrip()
    end = len(tail)
    while end and all(
        char in ".!?。؟" for char in unicodedata.normalize("NFKC", tail[end - 1])
    ):
        end -= 1
        while end and tail[end - 1].isspace():
            end -= 1
    if end < len(tail) and span[1] == len(prepare_match_text(tail[:end]).display):
        return value + original_text[end:]
    return value


async def async_evaluate_rule(
    hass: HomeAssistant,
    rules: RequestRules,
    runtime: RequestRuleRuntime,
    text: str,
    session_id: str,
    configured_model: str = DEFAULT_CHAT_MODEL,
    guest_policy: GuestCapabilityPolicy | None = None,
    timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    function_executor: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
    context: Context | None = None,
    live_guest_policy: Callable[[], GuestCapabilityPolicy] | None = None,
    request_options: Mapping[str, Any] | None = None,
    entry_data: Mapping[str, Any] | None = None,
) -> RuleEvaluation | None:
    """Apply the first eligible rule, which owns local handling or AI handoff."""
    if isinstance(rules, RequestRules) and not rules.routing_available:
        raise HomeAssistantError(REQUEST_RULES_UNAVAILABLE)
    matching_generation = rules._generation if isinstance(rules, RequestRules) else None
    matching_snapshot = (
        rules._committed_matching_snapshot if isinstance(rules, RequestRules) else None
    )

    ownership = (
        runtime.request_ownership(session_id)
        if isinstance(runtime, RequestRuleRuntime)
        else ()
    )

    def can_retain_conversation_route() -> bool:
        return not any(token.ended for token in ownership)

    execution_started = False

    def commit_execution_snapshot() -> None:
        nonlocal execution_started
        require_matching_revision()
        execution_started = True

    def require_matching_revision() -> None:
        if (
            not execution_started
            and matching_generation is not None
            and (
                rules._generation != matching_generation
                or rules._committed_matching_snapshot is not matching_snapshot
            )
        ):
            raise HomeAssistantError(
                "Request Rules changed during matching; please retry"
            )

    try:
        match = await rules.async_match(hass, text)
    except SentenceMatchInputLimitError as err:
        require_matching_revision()
        _LOGGER.debug("Skipping Request Rules for unsupported input: %s", err)
        return None
    except SentenceMatchLimitError as err:
        require_matching_revision()
        raise HomeAssistantError(str(err)) from err
    require_matching_revision()
    if match is None:
        return None
    evaluation = await _async_evaluate_matched_rule(
        hass,
        match,
        text,
        runtime,
        session_id,
        configured_model,
        guest_policy,
        timeout_minutes,
        function_executor,
        context,
        require_matching_revision=require_matching_revision,
        commit_execution_snapshot=commit_execution_snapshot,
        live_guest_policy=live_guest_policy,
        request_options=request_options,
        entry_data=entry_data,
        can_retain_conversation_route=can_retain_conversation_route,
    )
    require_matching_revision()
    return evaluation


@private_template_diagnostics
async def _async_evaluate_matched_rule(
    hass: HomeAssistant,
    match: RuleMatch,
    original_text: str,
    runtime: RequestRuleRuntime,
    session_id: str,
    configured_model: str,
    guest_policy: GuestCapabilityPolicy | None,
    timeout_minutes: int,
    function_executor: Callable[[str, dict[str, Any]], Awaitable[Any]] | None,
    context: Context | None,
    require_matching_revision: Callable[[], None] | None = None,
    commit_execution_snapshot: Callable[[], None] | None = None,
    live_guest_policy: Callable[[], GuestCapabilityPolicy] | None = None,
    request_options: Mapping[str, Any] | None = None,
    entry_data: Mapping[str, Any] | None = None,
    can_retain_conversation_route: Callable[[], bool] | None = None,
) -> RuleEvaluation:
    """Execute one already matched and condition-eligible rule."""
    rule = match.rule
    action = rule["action"]
    if require_matching_revision is not None:
        require_matching_revision()
    repair = rule.get(MATCH_REPAIR)
    if repair is None and rule["action_type"] == "model_routing":
        repair = request_rule_repair(rule)
    if repair:
        return RuleEvaluation(
            match,
            True,
            f"This Request Rule needs repair. {repair}",
            successful=False,
            terminal=True,
        )
    continue_to_ai = action.get("continue_to_ai") is True
    provider_input = (
        rule_provider_input(match, original_text) if continue_to_ai else None
    )
    if rule["action_type"] == "local_action":
        policy = guest_policy or GuestCapabilityPolicy.unrestricted()
        executable_actions = action["actions"]
        if read_only_enabled(request_options):
            # Consume the match here. A local command (even one with a handoff)
            # must neither perform a partial action nor be retried by the model.
            return RuleEvaluation(
                match, True, READ_ONLY_DENIAL, successful=False, terminal=True
            )
        if policy.guest_active:
            try:
                allowed = _guest_script_allowed(
                    hass,
                    cast(Sequence[Mapping[str, Any]], executable_actions),
                    policy,
                    slots=match.slots,
                )
                if allowed:
                    allowed = await _async_guest_functions_allowed(
                        hass, executable_actions, policy, match.slots, request_options
                    )
            except GuestModeDenied:
                allowed = False
            except Exception as err:
                _LOGGER.error(
                    "Guest authorization failed for Request Rule %s (%s)",
                    rule["id"],
                    type(err).__name__,
                )
                allowed = False
            if not allowed:
                return RuleEvaluation(
                    match, True, GUEST_MODE_UNAVAILABLE, successful=False
                )
        if SHORTCUT_VERSION_FIELD in rule:
            # Resolve both responses before an effect can become irreversible.
            success = resolve_slot_values(action["success_response"], match.slots)
            failure = await async_run_shortcut(
                hass,
                executable_actions,
                context,
                policy,
                resolve_slot_values(action["failure_response"], match.slots),
                live_guest_policy,
                commit_execution_snapshot,
            )
            if failure is not None:
                return RuleEvaluation(
                    match, True, failure, successful=False, terminal=True
                )
            return RuleEvaluation(match, True, success)
        try:
            script_actions = _native_action_sequence(executable_actions, match.slots)
            if live_guest_policy is not None:
                _ensure_action_guard_service(hass)
                script_actions = _guard_native_actions(script_actions)
            script_actions, completion_marker, stop_marker = _outcome_probes(
                script_actions
            )
            schema_actions = cv.SCRIPT_SCHEMA(script_actions)
            validated_actions = await async_validate_actions_config(
                hass, schema_actions
            )

            def current_policy() -> GuestCapabilityPolicy:
                nonlocal policy
                if live_guest_policy is not None:
                    policy = policy.restricted_by(live_guest_policy())
                return policy

            if policy.guest_active or live_guest_policy is not None:
                validated_actions = _map_script_effect_templates(
                    validated_actions,
                    lambda value: _guard_template_reads(value, current_policy),
                )
            if require_matching_revision is not None:
                require_matching_revision()
            if match.slots:
                validated_actions = _preserve_slot_text(validated_actions)
            # Once the validated native script starts, its frozen actions may
            # produce external effects. Later edits apply to future requests;
            # they must never invite a retry of an already executed action.
            if commit_execution_snapshot is not None:
                commit_execution_snapshot()

            def authorize_pending(pending: Mapping[str, Any]) -> None:
                nonlocal policy
                if live_guest_policy is not None:
                    policy = policy.restricted_by(live_guest_policy())
                if not policy.guest_active:
                    return
                # Scene activation is native service execution too.
                if "scene" in pending:
                    pending = {
                        "action": "scene.turn_on",
                        "target": {"entity_id": pending["scene"]},
                    }
                if not _guest_script_allowed(hass, [pending], policy):
                    raise GuestModeDenied()

            def authorize_prepared(pending: Mapping[str, Any]) -> None:
                if pending.get("action") == f"{DOMAIN}.{_GUARD_SERVICE}":
                    return  # The internal guard authorizes non-service effects.
                try:
                    authorize_pending(pending)
                except GuestModeDenied as err:
                    # Authorization is not an authored recoverable HA failure.
                    # Native continue_on_error must never continue past denial.
                    raise _NativeActionDenied(GUEST_MODE_UNAVAILABLE) from err

            # Only guard a single direct command forwarded unchanged. Sequences,
            # templated AI instructions and later turns can repeat work intentionally.
            accepted_power_key: str | None = None

            def accepted(signature: str | None) -> None:
                nonlocal accepted_power_key
                accepted_power_key = signature

            watch_command = (
                continue_to_ai
                and provider_input is None
                and rule.get("match_type") == "equals"
                and not match.fuzzy
                and len(executable_actions) == 1
                and (
                    "action" in executable_actions[0]
                    or "service" in executable_actions[0]
                )
            )
            script = Script(
                cast(
                    HomeAssistant,
                    _AuthorizedScriptHass(
                        hass,
                        None,
                        [],
                        frozenset(
                            {(DOMAIN, _GUARD_SERVICE), (DOMAIN, SERVICE_CALL_FUNCTION)}
                        ),
                        authorize_prepared if live_guest_policy is not None else None,
                        accepted_power_command=accepted if watch_command else None,
                    ),
                )
                if live_guest_policy is not None
                or (context is not None and context.user_id)
                else hass,
                validated_actions,
                f"Request Rule {rule['id']}",
                DOMAIN,
                log_exceptions=False,
            )

            action_execution = RuleActionExecution(
                function_executor, authorize_prepared
            )
            action_token = _ACTIVE_RULE_ACTION.set(action_execution)
            execution = StopReason()
            execution_token = script_execution_cv.set(execution)
            cancelled = failed = completed = False
            try:
                run_result = await async_run_script(
                    script,
                    {**match.slots, "request": {"slots": dict(match.slots)}},
                    context,
                )
                if action_execution.effect_error is not None:
                    raise action_execution.effect_error
                variables = run_result.variables if run_result is not None else {}
                if (
                    execution.script_execution in {"aborted", "error", "cancelled"}
                    or run_result is None
                    or not (
                        variables.get(completion_marker) or variables.get(stop_marker)
                    )
                ):
                    failed = True
                    return RuleEvaluation(
                        match,
                        True,
                        resolve_slot_values(action["failure_response"], match.slots),
                        successful=False,
                    )
                completed = True
                conversation_response = run_result.conversation_response
                if (
                    conversation_response is not UNDEFINED
                    and conversation_response is not None
                ):
                    return RuleEvaluation(
                        match, True, str(conversation_response), terminal=True
                    )
                stopped = not variables.get(completion_marker) and bool(
                    variables.get(stop_marker)
                )
            except asyncio.CancelledError:
                cancelled = True
                raise
            except BaseException as error:
                failed = True
                if (
                    isinstance(error, Exception)
                    and action_execution.effect_error is not None
                    and error is not action_execution.effect_error
                ):
                    raise action_execution.effect_error from None
                raise
            finally:
                script_execution_cv.reset(execution_token)
                _ACTIVE_RULE_ACTION.reset(action_token)
                # Script.async_unload was added after our minimum supported HA.
                # Older Script releases expose async_stop for the same final
                # run cleanup; keep using async_unload where it is available.
                await async_cleanup_script(
                    script, cancelled=cancelled, failed=failed, completed=completed
                )
        except (EffectOutcomeUnknown, EffectResultUnavailable) as err:
            return RuleEvaluation(
                match, True, str(err), successful=False, terminal=True
            )
        except GuestModeDenied, _GuestTemplateDenied:
            return RuleEvaluation(match, True, GUEST_MODE_UNAVAILABLE, successful=False)
        except Exception as err:
            if require_matching_revision is not None:
                require_matching_revision()
            log_handled_failure(
                _LOGGER,
                f"Request Rule {rule['id']} failed while running local actions. Review the action sequence in Extended OpenAI > Capabilities > Request Rules and the Home Assistant script trace",
                err,
                level=logging.ERROR,
            )
            return RuleEvaluation(
                match,
                True,
                resolve_slot_values(action["failure_response"], match.slots),
                successful=False,
            )
        if continue_to_ai and not stopped:
            return RuleEvaluation(
                match,
                False,
                provider_input=provider_input,
                accepted_power_key=accepted_power_key,
            )
        try:
            response = resolve_slot_values(action["success_response"], match.slots)
        except (ValueError, KeyError, TypeError) as err:
            # These actions have already occurred. Never rerun the script or
            # misrepresent this as an action failure to the user.
            if (
                isinstance(err, KeyError)
                and err.args
                and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", str(err.args[0]))
            ):
                issue = f"missing variable {err.args[0]}"
            else:
                issue = f"invalid response formatting ({type(err).__name__})"
                log_handled_failure(
                    _LOGGER,
                    f"Request Rule response construction failed rule_id={rule['id']} actions=completed",
                    err,
                    level=logging.DEBUG,
                )
            message = (
                f"Request Rule '{rule.get('name') or rule['id']}': action execution "
                f"succeeded, but response construction failed ({issue}). "
                "Review the rule's Success response/template in Extended OpenAI > Capabilities > Request Rules. "
                "Actions were not retried."
            )
            log_handled_failure(
                _LOGGER,
                f"Request Rule '{rule.get('name') or rule['id']}': action execution "
                "succeeded, but response construction failed. Review the rule's "
                "Success response/template in Extended OpenAI > Capabilities > Request Rules. "
                "Actions were not retried.",
                err,
            )
            return RuleEvaluation(
                match,
                True,
                message,
                successful=False,
            )
        return RuleEvaluation(match, True, response, terminal=stopped)

    consume = not action["continue_to_ai"]
    response = (
        resolve_slot_values(action["success_response"], match.slots)
        if consume
        else None
    )
    if action["reset"]:
        if action["scope"] == "conversation" and (
            can_retain_conversation_route is None or can_retain_conversation_route()
        ):
            runtime.reset(session_id)
            request_override = None
        else:
            request_override = {_REQUEST_RESET_SENTINEL: "1"}
        return RuleEvaluation(
            match,
            consume,
            response,
            request_override,
            provider_input=provider_input,
        )

    if not request_rule_changes_routing(rule):
        return RuleEvaluation(match, False, provider_input=provider_input)

    model = action.get("model")
    effort = action.get("reasoning_effort")
    conversation_override = runtime.peek(session_id)
    selected_model = (
        model or conversation_override.get(CONF_CHAT_MODEL) or configured_model
    )
    from .model_routing import routed_model_override
    from .request import capability_model_identity

    underlying_model = action.get("azure_model")
    override = routed_model_override(
        request_options or {CONF_CHAT_MODEL: configured_model},
        model,
        underlying_model,
        entry_data or {},
        conversation_override,
    )
    candidate = {**(request_options or {}), **conversation_override, **override}
    candidate.setdefault(CONF_CHAT_MODEL, selected_model)
    capability_model = capability_model_identity(candidate, entry_data or {})
    if effort:
        _validate_effective_reasoning(
            capability_model,
            effort,
            provider=api_provider_from_data(entry_data or {}),
        )

    if effort:
        override[CONF_REASONING_EFFORT] = effort
    combined_override = {**conversation_override, **override}
    combined_model = combined_override.get(CONF_CHAT_MODEL, configured_model)
    combined_effort = combined_override.get(CONF_REASONING_EFFORT)
    if combined_effort and (not effort or combined_model != selected_model):
        _validate_effective_reasoning(
            capability_model,
            combined_effort,
            provider=api_provider_from_data(entry_data or {}),
        )
    if request_options is not None:
        validate_routed_request_options(
            {**request_options, **combined_override}, entry_data or {}, rule=rule
        )
    if action["scope"] == "conversation" and (
        can_retain_conversation_route is None or can_retain_conversation_route()
    ):
        if isinstance(runtime, RequestRuleRuntime):
            runtime.set(session_id, override, timeout_minutes, rule_id=rule["id"])
        else:
            runtime.set(session_id, override, timeout_minutes)
        request_override = None
    else:
        request_override = override
    return RuleEvaluation(
        match,
        consume,
        response,
        request_override,
        provider_input=provider_input,
    )


# Keep signed numbers and decimal fractions together, including attached units.
# A hyphen after a word character is still a separator.
_TEXT_PUNCTUATION = re.compile(
    r"(?<!\w)([\u2212-]?(?:\d+\.\d+|\.\d+)|[\u2212-]\d+)|[^\w\s']"
)
_EMPTY_NORMALIZED_PHRASE = (
    "Enter a trigger with words or numbers, or use Sentence pattern matching "
    "for literal symbols."
)


def _has_trigger_word(normalized: str) -> bool:
    """Require a letter or number in a non-literal trigger."""
    return any(char.isalnum() for char in normalized)


def _basic_normalize(text: str) -> str:
    """Normalize punctuation and spacing while preserving words and numbers."""
    value = unicodedata.normalize("NFKC", str(text)).casefold().replace("\u2019", "'")
    parts = []
    start = 0
    for match in _TEXT_PUNCTUATION.finditer(word_character_projection(value)):
        parts.append(value[start : match.start()])
        parts.append(match[1].replace("\u2212", "-") if match[1] else " ")
        start = match.end()
    parts.append(value[start:])
    return " ".join("".join(parts).split())


@lru_cache(maxsize=16)
def _normalized_wording_groups(
    groups: tuple[tuple[str, tuple[str, ...]], ...],
    word_forms: bool,
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Cache term normalization separately from effective-pattern compilation."""

    def normalize(term: str) -> str:
        value = _basic_normalize(term)
        return (
            " ".join(_singularize(token) for token in value.split())
            if word_forms
            else value
        )

    return tuple(
        (normalize(canonical), tuple(normalize(term) for term in alternatives))
        for canonical, alternatives in groups
    )


@lru_cache(maxsize=16)
def _wording_conflicts(
    groups: tuple[tuple[str, tuple[str, ...]], ...],
) -> frozenset[str]:
    """Identify ambiguous terms without choosing a catalog-order winner."""
    claims: dict[str, str] = {}
    blocked: set[str] = set()
    for canonical, alternatives in groups:
        for term in (canonical, *alternatives):
            if term in claims and claims[term] != canonical:
                blocked.add(term)
            claims[term] = canonical
    return frozenset(blocked)


@lru_cache(maxsize=16)
def _compiled_wording_replacements(
    groups: tuple[tuple[str, tuple[str, ...]], ...],
) -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile identical effective catalogs once across matching options/reloads."""
    blocked = _wording_conflicts(groups)
    replacements = sorted(
        {
            (alternative, canonical)
            for canonical, alternatives in groups
            for alternative in alternatives
            if alternative != canonical and alternative not in blocked
        },
        key=lambda item: (-len(item[0]), item[0], item[1]),
    )
    return tuple(
        (re.compile(rf"(?<= ){re.escape(alternative)}(?= )"), canonical)
        for alternative, canonical in replacements
    )


def _normalize_wording(
    text: str, wording_groups: Sequence[Mapping[str, Any]], *, word_forms: bool = False
) -> str:
    """Reach a bounded fixed point, rejecting cycles and expanding rewrites."""
    value = _basic_normalize(text)
    if word_forms:
        value = " ".join(_singularize(token) for token in value.split())
    replacements = _compiled_wording_replacements(
        _normalized_wording_groups(
            tuple(
                (group["canonical"], tuple(group["alternatives"]))
                for group in wording_groups
            ),
            word_forms,
        )
    )
    seen = {value}
    limit = max(32_000, len(value) * 4)
    for _ in range(128):
        padded = f" {value} "
        for pattern, canonical in replacements:
            # Lookarounds keep a shared word boundary available to the next
            # adjacent occurrence, unlike consuming both surrounding spaces.
            padded = pattern.sub(canonical, padded)
            if len(padded) > limit + 2:
                raise ValueError(
                    "wording alternatives expand beyond the normalization limit"
                )
        updated = padded.strip()
        if updated == value:
            return updated
        if updated in seen:
            raise ValueError("wording alternatives contain a replacement cycle")
        seen.add(updated)
        value = updated
    raise ValueError("wording alternatives exceed the normalization pass limit")


def normalize_text(
    text: str,
    settings: Mapping[str, Any],
    wording_groups: Sequence[Mapping[str, Any]] = DEFAULT_WORDING_GROUPS,
) -> str:
    """Apply deterministic, conservative speech-text normalization."""
    value = _basic_normalize(text)
    word_forms = bool(settings.get("word_forms"))
    if word_forms:
        value = " ".join(_singularize(token) for token in value.split())
    if settings.get("wording_alternatives"):
        # Individually safe phrases can interact across input boundaries.
        # If those rewrites do not converge, keep the original words rather
        # than aborting the request or matching a partially rewritten phrase.
        with suppress(ValueError):
            value = _normalize_wording(text, wording_groups, word_forms=word_forms)
    return value


def _compile_sentence_pattern(pattern: str) -> CompiledPhrase:
    """Compile the documented ExtendedOpenAI sentence-pattern syntax."""
    try:
        sentence_pattern = compile_sentence_pattern(pattern)
    except SentencePatternError as err:
        raise ValueError(f"invalid sentence pattern: {err}") from err
    return CompiledPhrase(pattern, sentence_pattern=sentence_pattern)


# Plurals of common -us nouns are ambiguous with -use + s words.
# Treat only verified -us roots specially; otherwise keep the conservative
# -se + s fallback used by house/houses and excuse/excuses.
_US_ES_PLURAL_ROOTS = frozenset(
    {
        "apparatus",
        "bonus",
        "cactus",
        "campus",
        "caucus",
        "census",
        "chorus",
        "circus",
        "coronavirus",
        "corpus",
        "crocus",
        "fetus",
        "focus",
        "fungus",
        "genius",
        "genus",
        "hibiscus",
        "hippopotamus",
        "lotus",
        "meniscus",
        "minibus",
        "minus",
        "nexus",
        "nucleus",
        "octopus",
        "omnibus",
        "plus",
        "prospectus",
        "radius",
        "refocus",
        "retrovirus",
        "rhinovirus",
        "sinus",
        "status",
        "stylus",
        "surplus",
        "syllabus",
        "thesaurus",
        "virus",
        "walrus",
    }
)


def _singularize(token: str) -> str:
    if (
        token in {"news", "series", "species"}
        or len(token) <= 3
        or token.endswith(("ss", "us", "is"))
    ):
        return token
    # Common -ie + s plurals must keep the final e; do not apply the
    # otherwise useful party -> parties transformation indiscriminately.
    if token in {
        "movies",
        "cookies",
        "brownies",
        "zombies",
        "smoothies",
        "selfies",
    }:
        return token[:-1]
    if token == "quizzes":
        return "quiz"
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    # "houses", "sizes" and "noises" are -se + s, not -s + es.
    if token.endswith(("sses", "ches", "shes", "xes", "zzes")):
        return token[:-2]
    if token in {"buses", "gases"}:
        return token[:-2]
    if token.endswith("es") and token[:-2] in _US_ES_PLURAL_ROOTS:
        return token[:-2]
    if token.endswith("s"):
        return token[:-1]
    return token


def _deterministic_match(text: str, phrase: str, match_type: str) -> bool:
    if match_type == "equals":
        return text == phrase
    if match_type == "starts_with":
        return text == phrase or text.startswith(phrase + " ")
    if match_type == "ends_with":
        return text == phrase or text.endswith(" " + phrase)
    return text == phrase or f" {phrase} " in f" {text} "


def _duplicate_rule_name(source_name: str, rules: Sequence[Mapping[str, Any]]) -> str:
    """Return a unique duplicate name without exceeding the persisted limit."""
    existing = {str(rule.get("name", "")).casefold() for rule in rules}
    number = 1
    while True:
        suffix = " copy" if number == 1 else f" copy {number}"
        base = source_name[: MAX_RULE_NAME_LENGTH - len(suffix)].rstrip()
        candidate = f"{base}{suffix}"
        if candidate.casefold() not in existing:
            return candidate
        number += 1


def _clean(value: Any, limit: int, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise ValueError(f"{field} is too long")
    return cleaned


_MANAGERS = "extended_openai_conversation_responses.request_rule_managers"
_RUNTIMES = "extended_openai_conversation_responses.request_rule_runtimes"


def _request_rule_store(
    hass: HomeAssistant, entry_id: str, subentry_id: str, *, read_only: bool = False
) -> RequestRuleStore:
    """Construct the native rule store for load, validation or recovery."""
    store = RequestRuleStore(
        hass,
        STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.{entry_id}.{subentry_id}",
    )
    if read_only:
        store.make_read_only()
        return store
    return store.bind_agent(entry_id, subentry_id)


def request_rule_counts(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> dict[str, str | int]:
    """Count only loaded, committed rules without opening or migrating storage."""
    managers: dict[tuple[str, str], RequestRules] = hass.data.get(_MANAGERS, {})
    manager = managers.get((entry_id, subentry_id))
    if manager is None or manager._retired:
        return {"status": "not_loaded"}
    committed = manager._committed_state
    if not manager.routing_available or committed is None:
        return {"status": "unavailable"}
    rules = committed["rules"]
    enabled = sum(rule.get("enabled") is True for rule in rules)
    return {
        "status": "loaded",
        "enabled": enabled,
        "disabled": len(rules) - enabled,
        # A diagnostic need not exclude the rule from matching.
        "diagnosed": len(manager._committed_diagnostics),
    }


async def async_read_committed_request_rules(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> list[dict[str, Any]]:
    """Read a sibling's saved rules while the destination owns maintenance."""
    # A second agent lease could deadlock two restores on the same connection.
    get_agent_maintenance_gate(hass, entry_id, subentry_id).require_available()
    managers: dict[tuple[str, str], RequestRules] = hass.data.get(_MANAGERS, {})
    manager = managers.get((entry_id, subentry_id))
    if manager is None or not manager._initialized:
        manager = RequestRules(
            _request_rule_store(hass, entry_id, subentry_id, read_only=True)
        )
        await manager.async_initialize(persist_migrations=False)
    if not manager.routing_available:
        raise HomeAssistantError(REQUEST_RULES_UNAVAILABLE)
    committed = manager._committed_state
    assert committed is not None
    return cast(list[dict[str, Any]], deepcopy(committed["rules"]))


async def async_stage_request_rules_journal_recovery(
    hass: HomeAssistant, entry_id: str, subentry_id: str, value: Any
) -> None:
    """Bootstrap rejected storage while retaining unsupported rules for repair."""
    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    if not gate.owns_exclusive() or not gate.recovery_required:
        raise RuntimeError(
            "Request Rules recovery requires exclusive quarantined maintenance"
        )
    gate.require_available()
    prepared = await asyncio.to_thread(RequestRules.validate_backup_data, value)
    await _request_rule_store(hass, entry_id, subentry_id).async_save(prepared)


async def async_get_request_rules(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> RequestRules:
    """Return the initialized per-agent manager for this config-entry load.

    The manager is shared across platforms while its entry is loaded and evicted
    when that entry unloads, so a later load always validates the persisted Store.
    """
    async with get_agent_maintenance_gate(hass, entry_id, subentry_id).shared(
        maintenance=True
    ):
        managers = hass.data.setdefault(_MANAGERS, {})
        key = (entry_id, subentry_id)

        def reconcile_lifecycle() -> None:
            from .model_lifecycle import sync_entry_model_lifecycle

            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is not None:
                sync_entry_model_lifecycle(hass, entry)

        if key not in managers:
            managers[key] = RequestRules(
                _request_rule_store(hass, entry_id, subentry_id),
                on_change=reconcile_lifecycle,
                hass=hass,
            )
        manager = cast(RequestRules, managers[key])
        if manager._unsubscribe_stop is None:

            @callback
            def unload_conditions(_event: Event) -> None:
                # HA removes a one-shot listener before invoking it. Cleanup must
                # stay on the event loop and must not unsubscribe that listener again.
                manager._unsubscribe_stop = None
                manager.async_unload()

            manager._unsubscribe_stop = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, unload_conditions
            )
        await manager.async_initialize()
        if manager._initialized:
            reconcile_lifecycle()
        return manager


def get_request_rule_runtime(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> RequestRuleRuntime:
    """Return per-agent transient conversation overrides."""
    runtimes = hass.data.setdefault(_RUNTIMES, {})
    return cast(
        RequestRuleRuntime,
        runtimes.setdefault((entry_id, subentry_id), RequestRuleRuntime()),
    )
