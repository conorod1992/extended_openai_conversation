"""Extended OpenAI Conversation (Responses) agent entity."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import nullcontext, suppress
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from itertools import islice
import logging
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Literal, cast

import httpx
from openai import OpenAIError

from homeassistant.components import conversation
from homeassistant.components.conversation import (
    ChatLog,
    ConversationEntity,
    ConversationEntityFeature,
    ConversationInput,
    ConversationResult,
    async_get_chat_log,
)
from homeassistant.components.conversation.chat_log import current_chat_log
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import ExtendedOpenAIConfigEntry, ha_actions
from .agent_config import (
    AgentConfigError,
    async_prepare_runtime_function_tools,
    normalized_agent_integer,
)
from .agent_configuration import (
    AgentRegistration,
    AgentRegistrationRetired,
    _archive_runtime_required,
    agent_registration_scope,
    async_ensure_knowledge_manager,
    async_ensure_optional_manager,
    async_load_optional,
    async_reconcile_runtime_configuration,
    current_agent_registration,
    optional_manager_ready,
    owns_agent_registration,
    require_current_registration,
    sync_memory_embedding_provider,
)
from .agent_maintenance import conversation_request_lease, get_agent_maintenance_gate
from .assistant_response import final_assistant_text
from .broadcast_command import (
    async_try_broadcast_command,
    broadcast_guest_scope,
    broadcast_message,
)
from .camera_inspection import CameraMenu, camera_tool
from .completion_events import (
    CompletionMetadata,
    completion_event_scope,
    queue_completion_event,
)
from .const import (
    CONF_ARCHIVE_ENABLED,
    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
    CONF_ARCHIVE_RETENTION_DAYS,
    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    CONF_CAMERA_INSPECTION,
    CONF_CHAT_MODEL,
    CONF_CONTINUE_CONVERSATION,
    CONF_CONVERSATION_CONTINUITY,
    CONF_CONVERSATION_HEADER,
    CONF_CONVERSATION_TIMEOUT_MINUTES,
    CONF_EXPOSED_ENTITIES_ENABLED,
    CONF_FUNCTION_GROUPS,
    CONF_GUEST_MODE_ENABLED,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_EMBEDDING_MODEL,
    CONF_MEMORY_RETRIEVAL_MODE,
    CONF_READ_ONLY,
    CONF_REPEAT_LAST_RESPONSE,
    CONF_SHARED_ARCHIVE_ENABLED,
    CONF_SHARED_MEMORY_MODE,
    CONF_SKILLS,
    CONF_TEMPORARY_MEMORY,
    CONTINUE_CONVERSATION_ALWAYS,
    CONTINUE_CONVERSATION_CONDITIONAL,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONTINUE_CONVERSATION,
    DEFAULT_CONVERSATION_CONTINUITY,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_KNOWLEDGE_ENABLED,
    DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
    DEFAULT_MEMORY_EMBEDDING_MODEL,
    DEFAULT_MEMORY_RETRIEVAL_MODE,
    DEFAULT_PERSISTED_GUEST_MODE_ENABLED,
    DEFAULT_SHARED_ARCHIVE_ENABLED,
    DEFAULT_SHARED_MEMORY_MODE,
    DEFAULT_TEMPORARY_MEMORY,
    DEFAULT_WORKING_DIRECTORY,
    DOMAIN,
    MEMORY_RETRIEVAL_HYBRID,
    SHARED_MEMORY_AUTOMATIC,
    SHARED_MEMORY_DISABLED,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_OFF,
)
from .context import (
    discard_chat_log_history,
    replace_chat_log_content,
    trim_local_turn_history,
)
from .context_usage_hardening import RequestTokenMeasurements, _capture_provider_usage
from .continuity import (
    ConversationContinuity,
    async_get_continuity,
    chat_log_admission_scope,
    forward_chat_log_deltas,
    processing_conversation_scope,
)
from .conversation_archive import ArchiveSession, ConversationArchive, async_get_archive
from .conversation_id_ownership import (
    ProvisionalConversationIDClaim,
    bind_parent_conversation_id,
    claim_conversation_id,
    has_live_conversation_owner,
    record_default_memory_use,
    register_conversation_id_cleanup,
    resolve_parent_conversation_id,
    take_default_history_reset,
)
from .conversation_lifecycle import (
    ConversationLifecycleToken,
    async_reset_conversation_context,
    begin_conversation_lifecycle,
    end_conversation_lifecycle,
    request_fresh_conversation,
    requested_conversation_reset,
)
from .debug import (
    DebugProviderAttempt,
    conversation_debug_trace,
    current_debug_trace,
    debug_capture,
    model_path_timing,
    record_continuity_admission,
    record_current_run_failure,
    record_debug_answer,
    record_debug_phase,
    record_memory_retrieval,
    record_system_prompt,
)
from .delayed_tools import FunctionExecutionContext, require_live_tool_context
from .entity import ExtendedOpenAIBaseLLMEntity
from .exceptions import (
    EffectOutcomeUnknown,
    FunctionLoadFailed,
    FunctionNotFound,
    InvalidFunction,
    ReadOnlyDenied,
)
from .function_execution import (
    function_execution_errors_propagate,
    propagate_function_execution_errors,
)
from .function_groups import (
    FunctionGroupRuntime,
    FunctionToolAdmission,
    assemble_function_tools,
    load_function_groups,
    remove_function_group_runtime,
    reset_function_group_runtime,
)
from .function_tool_quarantine import (
    _runtime_configured_function_tools as configured_function_tools_from_data,
    _runtime_validate_function_groups as validate_function_groups,
)
from .function_tool_recovery import should_report_uncertain_effects
from .function_tool_resolution import (
    configured_function_tool_for_execution,
    current_configuration_data,
    latest_function_tool_for_execution,
)
from .functions.security import (
    FunctionSecurity,
    classify_tool,
    contains_indirect_service_call,
)
from .guest_function_tools import filter_guest_tools_and_groups
from .guest_mode import (
    EXECUTION_FAILED,
    GUEST_MODE_UNAVAILABLE,
    GuestCapabilityPolicy,
    GuestModeDenied,
    GuestModeManager,
    async_get_guest_mode,
    can_reuse_request_policy,
    execution_failure_result,
    get_loaded_guest_mode,
    guest_arguments_allowed_runtime,
    guest_mode_denial_result,
    resolve_guest_policy,
    validate_guest_activation_arguments,
)
from .ha_chat_session_compat import async_get_chat_session
from .ha_llm_tools import (
    ToolSnapshot,
    async_discover,
    current_snapshot,
    tool_snapshot_scope,
)
from .ha_permissions import bind_active_ha_context, get_active_ha_context
from .ha_tool_result_compat import (
    ExecutionFailure,
    ScheduledExecution,
    ToolResultPayload,
    make_tool_result_content,
    tool_result_data,
)
from .helpers import get_exposed_entities
from .knowledge import (
    MAX_KNOWLEDGE_QUERY_CHARACTERS,
    MAX_SOURCES_PER_AGENT,
    KnowledgeLibrary,
    async_get_knowledge,
    search_result_as_dict,
    validate_source_id,
)
from .legacy_agent_alias import register_legacy_agent, unregister_legacy_agent
from .local_intents import (
    CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI,
    CONF_LOCAL_INTENTS_ENABLED,
    LocalIntentResult,
    async_try_handle_local_intent,
)
from .memory import (
    MEMORY_OPTIONAL_ARGUMENTS,
    EmbeddingBatch,
    MemoryRankingRevision,
    MemoryRecord,
    PersistentMemory,
    async_get_memory,
    automatic_memory_enabled,
    clean_embedding_vectors,
    memory_enabled,
    memory_user_id,
)
from .memory_explanation import MemoryUse, prompt_memories
from .memory_tool_arguments import normalise_memory_tool_arguments
from .model_lifecycle import clear_entity_retirement_failure
from .model_search_hardening import (
    MAX_MEMORY_SEARCH_QUERY_CHARACTERS,
    _require_nonblank_query,
)
from .model_tool_results import (
    _compact_memory_result,
    bounded_record_page,
    knowledge_search_payload,
    model_memory_as_dict,
    omit_null_paging_cursor,
)
from .mutation_outcomes import mutation_failure
from .native_read_scope import (
    collect_history_reads,
    native_read_scope,
    withhold_hidden_history,
)
from .operation_settlement import async_settle_owned_operation, async_wait_owned_cleanup
from .operational_errors import log_handled_failure, log_recovery
from .persistence_hardening import StorageRepairRequired
from .prompt import (
    admitted_prompt_tools,
    async_prepare_exposed_entity_context,
    render_effective_prompt,
)
from .prompt_cache import _PROMPT_CACHE_CONTEXT, prompt_cache_context
from .provider_errors import provider_authentication_snapshot
from .read_only import READ_ONLY_DENIAL, read_only_enabled, read_only_tool
from .regex_execution import async_process_speech_text
from .request import assemble_integration_function_tools, ha_tool_discovery_references
from .request_context import (
    _ACTIVE_INVOCATION,
    _ACTIVE_TURN,
    ConversationTurnContext,
    RuleHandoff,
    conversation_invocation,
    set_invocation_routing_rule,
    set_temporary_memory_prefetch,
)
from .request_diagnostics import (
    record_exposed_entities,
    record_prompt_render,
    record_tool_assembly,
    record_tool_execution,
)
from .request_origin import (
    bind_request_satellite,
    get_request_satellite,
    request_satellite_changed,
)
from .request_rules import (
    REQUEST_RULES_UNAVAILABLE,
    RequestRuleRuntime,
    RequestRules,
    async_evaluate_rule,
    async_get_request_rules,
    get_request_rule_runtime,
    request_rule_changes_routing,
    request_rule_session_id,
)
from .request_static_cache import formatted_tool_cache, tools_for_available_skills
from .runtime_failure_hardening import _conversation_error_result
from .satellite_repeat import SatelliteReplies, SatelliteTurn
from .scheduled_action_tools import (
    SCHEDULED_ACTION_TOOL_TYPE,
    async_execute_scheduled_action_tool,
    conversation_scheduled_action_owner,
)
from .scope import (
    SHARED_HOUSEHOLD_SCOPE_ID,
    ResolvedDataScope,
    memory_scope_id,
    resolve_data_scope,
)
from .simple_request_rules import (
    SHORTCUT_TOOL_TYPE,
    async_create_simple_request_rule,
    shortcut_creation_tool,
    shortcut_unavailable_reason,
)
from .skill_availability import is_canonical_skill_loader
from .skill_runtime_availability import effective_tool_runtime_scope
from .skills import Skill, SkillManager
from .speech import (
    defer_assistant_presentation,
    has_custom_speech_replacements,
    needs_async_speech_cleanup,
    process_speech_text,
)
from .temporary_memory import (
    _ACTIVE_OWNER_SCOPE_ID,
    TEMPORARY_MEMORY_OPTIONAL_ARGUMENTS,
    TemporaryMemory,
    TemporaryMemoryRecord,
    _owner_from_resolved_scope,
    async_expire_existing_temporary_memory,
    async_get_temporary_memory,
    temporary_memory_as_dict,
)
from .tool_replay_guard import (
    clear_unacknowledged_calls,
    get_agent_replay_safety,
    has_unacknowledged_calls,
    remember_unacknowledged_calls,
    turn_action_receipt,
)
from .usage import async_get_usage, usage_retention_policy
from .voice_identity_runtime import (
    canonical_voice_device_id,
    voice_identity_scope,
    voice_mapping_source_id,
    voice_source_device_id,
)

_LOGGER = logging.getLogger(__name__)


# Live changes may tighten this policy; nested requests resolve their own policy.
_ACTIVE_GUEST_POLICY: ContextVar[GuestCapabilityPolicy | None] = ContextVar(
    "extended_openai_active_guest_policy", default=None
)
_ACTIVE_GUEST_CONTINUITY_ACCESS: ContextVar[object] = ContextVar(
    "extended_openai_guest_continuity_access", default=None
)
_ACTIVE_FUNCTION_CONFIG: ContextVar[
    tuple[list[dict[str, Any]], list[dict[str, Any]] | None] | None
] = ContextVar("extended_openai_active_function_config", default=None)
_ACTIVE_LLM_CONTEXT: ContextVar[Any | None] = ContextVar(
    "extended_openai_active_llm_context", default=None
)
_ACTIVE_RUNTIME_RECONCILED: ContextVar[bool] = ContextVar(
    "extended_openai_active_runtime_reconciled", default=False
)
_ACTIVE_REQUEST_CONFIG_DATA: ContextVar[Any | None] = ContextVar(
    "extended_openai_active_request_config_data", default=None
)
_ACTIVE_CAMERA_ROUTE: ContextVar[Callable[[], bool] | None] = ContextVar(
    "extended_openai_active_camera_route", default=None
)


def _read_only_turn(agent: Any) -> bool:
    """Keep the stricter of the admitted, entity and current HA policies."""
    return (
        read_only_enabled(_ACTIVE_REQUEST_CONFIG_DATA.get())
        or read_only_enabled(getattr(getattr(agent, "subentry", None), "data", None))
        or read_only_enabled(current_configuration_data(agent))
    )


def _request_llm_context(user_input: ConversationInput) -> Any:
    """Reuse the request-scoped LLM context, with a direct-call fallback."""
    return _ACTIVE_LLM_CONTEXT.get() or user_input.as_llm_context(DOMAIN)


def _request_function_groups(
    entity: Any, configured_tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Validate Function Groups once for the request-stable config revision."""
    request_config = _ACTIVE_FUNCTION_CONFIG.get()
    if request_config is not None and request_config[0] is configured_tools:
        cached_groups = request_config[1]
        if cached_groups is not None:
            return cached_groups
    options = entity.subentry.data
    groups = validate_function_groups(
        options.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)),
        configured_tools,
        options=options,
    )
    if request_config is not None and request_config[0] is configured_tools:
        _ACTIVE_FUNCTION_CONFIG.set((configured_tools, groups))
    return groups


def _function_group_execution_signature(group: Any) -> Any:
    """Return execution fields, excluding presentation-only name and description."""
    if group is None:
        return None
    return (
        group.get("id"),
        frozenset(group.get("functions", ())),
        group.get("loading_mode"),
        group.get("enabled", True),
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ExtendedOpenAIConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the OpenAI Conversation entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "conversation":
            continue

        gate = get_agent_maintenance_gate(
            hass, config_entry.entry_id, subentry.subentry_id
        )
        await gate.async_wait_idle()
        try:
            async with gate.shared():
                async_add_entities(
                    [ExtendedOpenAIAgentEntity(config_entry, subentry)],
                    config_subentry_id=subentry.subentry_id,
                )
        except HomeAssistantError:
            if not gate.recovery_required:
                raise
            _LOGGER.error(
                "Assistant %s remains unavailable pending restore recovery",
                subentry.subentry_id,
            )


class ExtendedOpenAIAgentEntity(
    ConversationEntity,
    conversation.AbstractConversationAgent,
    ExtendedOpenAIBaseLLMEntity,
):
    """Extended OpenAI conversation agent."""

    _attr_supports_streaming = True
    _attr_supported_features = ConversationEntityFeature.CONTROL
    skill_manager: SkillManager | None = None
    _memory: PersistentMemory | None = None
    _temporary_memory: TemporaryMemory | None = None
    _continuity: ConversationContinuity | None = None
    _knowledge: KnowledgeLibrary | None = None
    _archive: ConversationArchive | None = None
    _function_groups_runtime: FunctionGroupRuntime | None = None
    _guest_mode: GuestModeManager | None = None
    _request_rules: RequestRules | None = None
    _request_rules_load_pending = False
    _request_rule_runtime: RequestRuleRuntime | None = None
    _agent_registration: AgentRegistration | None = None
    _satellite_replies: SatelliteReplies | None = None

    def __init__(self, entry: ExtendedOpenAIConfigEntry, subentry: Any) -> None:
        """Initialize the conversation agent and its streaming capability."""
        super().__init__(entry, subentry)
        # Arbitrary regex can depend on future text. Advertise the capability to
        # clients and guard the shared Assist callback when processing a turn.
        self._attr_supports_streaming = not has_custom_speech_replacements(
            subentry.data
        )
        if not self._attr_supports_streaming:
            _LOGGER.debug(
                "Progressive TTS disabled because custom speech regex rules are configured"
            )

    @property
    def supports_streaming(self) -> bool:
        """Expose whether this assistant can present text progressively."""
        return not has_custom_speech_replacements(self.subentry.data)

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return a list of supported languages."""
        return MATCH_ALL

    @property
    def skills(self) -> list[str]:
        """Get the enabled skills list for this entity."""
        return self.subentry.data.get(CONF_SKILLS, []) or []

    async def async_added_to_hass(self) -> None:
        """When entity is added to Home Assistant."""
        ready = asyncio.Event()
        registration = self._agent_registration = AgentRegistration(ready=ready)
        self._satellite_replies = SatelliteReplies()

        try:
            # Rename can re-add this object while entry unload removes it. Bind
            # retirement before waiting, so an obsolete add cannot publish later.
            self.async_on_remove(registration.retire)
            with agent_registration_scope(self, registration):
                async with conversation_request_lease(self):
                    require_current_registration(self)
                    await super().async_added_to_hass()
                    require_current_registration(self)
                    self._replay_safety = get_agent_replay_safety(
                        self.hass, self.entry.entry_id, self.subentry.subentry_id
                    )
                    await self._async_initialize_agent_state()
                    require_current_registration(self)
                    await self._async_initialize_optional_managers()
                    require_current_registration(self)
                    # A shared manager can retain the previous embedding provider.
                    sync_memory_embedding_provider(self)
                    register_legacy_agent(self.hass, self.entry, self)
        except AgentRegistrationRetired:
            pass
        except BaseException:
            registration.failed = True
            raise
        finally:
            ready.set()

    @property
    def ready_for_scheduled_actions(self) -> bool:
        """Expose the current registration and Guest policy admission boundary."""
        registration = self._agent_registration
        return (
            registration is not None
            and registration.ready is not None
            and registration.ready.is_set()
            and not registration.failed
            and not registration.retired
            and self._guest_mode is not None
            and self._guest_mode.authoritative_available
        )

    async def _async_initialize_agent_state(self) -> None:
        """Load required shared state and reset per-registration request state."""
        # Calculate skills directory based on working directory
        working_dir = DEFAULT_WORKING_DIRECTORY
        if Path(working_dir).is_absolute():
            skills_dir = Path(working_dir) / "skills"
        else:
            skills_dir = Path(self.hass.config.config_dir) / working_dir / "skills"

        try:
            skills = await SkillManager.async_get_instance(
                self.hass, user_skills_dir=str(skills_dir)
            )
        except Exception as err:
            skills = None
            log_handled_failure(
                _LOGGER,
                "Skills could not be initialized. Check the Skills recovery files "
                "and reload Skills after resolving the problem. The assistant will "
                "continue without Skills.",
                err,
            )

        require_current_registration(self)
        self.skill_manager = skills
        usage = await async_get_usage(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )
        require_current_registration(self)
        self._usage = usage
        try:
            guest_mode = await async_get_guest_mode(
                self.hass, self.entry.entry_id, self.subentry.subentry_id
            )
        except (StorageRepairRequired, OSError, HomeAssistantError) as err:
            manager = get_loaded_guest_mode(
                self.hass, self.entry.entry_id, self.subentry.subentry_id
            )
            if manager is None or manager.authoritative_available:
                raise
            # An unavailable manager denies requests and lets reconciliation retry.
            # None would represent an unrestricted assistant.
            guest_mode = manager
            log_recovery(
                _LOGGER,
                "Guest Mode could not be initialized. Requests remain blocked",
                err,
                advice="Check Guest Mode storage and review Repairs.",
            )
        require_current_registration(self)
        self._guest_mode = guest_mode
        retention = usage_retention_policy(self.subentry.data)
        self._usage.request_retention_days = retention["request_retention_days"]
        self._usage.run_retention_days = retention["run_retention_days"]
        try:
            await self._usage.async_prune_details()
        except Exception as err:
            log_recovery(
                _LOGGER,
                "Usage retention maintenance failed. Setup will continue",
                err,
                advice="Review the retention settings and check Home Assistant storage.",
            )
        require_current_registration(self)
        self._continuity = async_get_continuity(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )
        self._function_groups_runtime = reset_function_group_runtime(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )
        self._request_rules = None
        self._request_rules_load_pending = True
        try:
            rules = await async_get_request_rules(
                self.hass, self.entry.entry_id, self.subentry.subentry_id
            )
        except Exception as err:
            log_handled_failure(
                _LOGGER,
                "Request Rules could not be initialized. The assistant remains "
                "registered and will retry loading rules before routing requests.",
                err,
            )
        else:
            require_current_registration(self)
            self._request_rules = rules
            self._request_rules_load_pending = False
        require_current_registration(self)
        self._request_rule_runtime = get_request_rule_runtime(
            self.hass, self.entry.entry_id, self.subentry.subentry_id
        )

    async def _async_initialize_optional_managers(self) -> None:
        """Load independent optional capabilities concurrently."""
        temporary_configured = (
            self.subentry.data.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
            != TEMPORARY_MEMORY_OFF
        )
        archive_configured = bool(
            self.subentry.data.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        )
        knowledge_configured = bool(
            self.subentry.data.get(CONF_KNOWLEDGE_ENABLED, DEFAULT_KNOWLEDGE_ENABLED)
        )
        memory_configured = memory_enabled(self.subentry.data)

        self._set_subsystem_status("temporary_memory", temporary_configured)
        self._set_subsystem_status("knowledge", knowledge_configured)
        self._set_subsystem_status("persistent_memory", memory_configured)

        async def initialize_temporary_memory() -> None:
            if not temporary_configured:
                try:
                    await async_load_optional(
                        self,
                        "temporary_memory_expiry",
                        lambda: async_expire_existing_temporary_memory(
                            self.hass, self.entry.entry_id, self.subentry.subentry_id
                        ),
                    )
                except Exception:
                    _LOGGER.exception("Unable to expire stored Temporary Memory")
                return
            await async_ensure_optional_manager(
                self,
                attribute="_temporary_memory",
                subsystem="temporary_memory",
                loader=async_get_temporary_memory,
                failure_message="Unable to initialize temporary memory",
            )

        async def initialize_knowledge() -> None:
            if knowledge_configured:
                await async_ensure_knowledge_manager(
                    self, async_get_knowledge, force_load=True
                )

        async def initialize_persistent_memory() -> None:
            if not memory_configured:
                return
            initialized = await async_ensure_optional_manager(
                self,
                attribute="_memory",
                subsystem="persistent_memory",
                loader=async_get_memory,
                failure_message="Unable to initialize persistent memory",
            )
            if (
                initialized
                and self._memory is not None
                and (
                    self.subentry.data.get(
                        CONF_MEMORY_RETRIEVAL_MODE, DEFAULT_MEMORY_RETRIEVAL_MODE
                    )
                    == MEMORY_RETRIEVAL_HYBRID
                )
            ):
                sync_memory_embedding_provider(self)

        tasks = [
            asyncio.create_task(initializer)
            for initializer in (
                initialize_temporary_memory(),
                self._async_initialize_archive(archive_configured),
                initialize_knowledge(),
                initialize_persistent_memory(),
            )
        ]
        group = asyncio.gather(*tasks)
        try:
            # Observe completion without forwarding repeated caller cancellation
            # into a sibling's cleanup. The registration still owns every child.
            await asyncio.wait({group})
            group.result()
        except BaseException:
            for task in tasks:
                # Another owner may already have cancelled this child. Do not
                # interrupt the finalizer whose completion we are about to drain.
                if not task.done() and not task.cancelling():
                    task.cancel()
            cleanup = asyncio.gather(*tasks, return_exceptions=True)
            await async_wait_owned_cleanup(cleanup)
            cleanup.result()
            with suppress(BaseException):
                group.result()
            raise

    async def _async_prune_archive_retention(
        self, _now: datetime | None = None
    ) -> None:
        """Apply live retention settings independently of conversation traffic."""
        try:
            async with conversation_request_lease(self):
                require_current_registration(self)
                archive = self._archive or await async_get_archive(
                    self.hass, self.entry.entry_id, self.subentry.subentry_id
                )
                require_current_registration(self)
                await archive.async_prune(
                    normalized_agent_integer(
                        self.subentry.data,
                        CONF_ARCHIVE_RETENTION_DAYS,
                        DEFAULT_ARCHIVE_RETENTION_DAYS,
                    )
                )
        except Exception:
            _LOGGER.exception(
                "Background conversation archive retention maintenance failed"
            )

    async def _async_initialize_archive(self, configured: bool) -> None:
        """Initialize archive storage without taking down the conversation agent."""
        if not configured and not self.subentry.data.get(
            CONF_ARCHIVE_MODEL_SEARCH_ENABLED, DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED
        ):
            self._archive = None
            self._set_subsystem_status("archive", False)
            with suppress(TimeoutError):
                await async_load_optional(
                    self, "archive_retention", self._async_prune_archive_retention
                )
            return
        self._set_subsystem_status("archive", configured)
        try:
            self._archive = await async_load_optional(
                self,
                "_archive",
                lambda: async_get_archive(
                    self.hass, self.entry.entry_id, self.subentry.subentry_id
                ),
            )
        except Exception as err:
            self._archive = None
            self._set_subsystem_status("archive", configured, err)
            _LOGGER.exception(
                "Unable to initialize conversation archive; archive features are unavailable"
            )
            return
        try:
            archive = self._archive
            retention = normalized_agent_integer(
                self.subentry.data,
                CONF_ARCHIVE_RETENTION_DAYS,
                DEFAULT_ARCHIVE_RETENTION_DAYS,
            )
            await async_load_optional(
                self, "archive_retention", lambda: archive.async_prune(retention)
            )
        except Exception as err:
            self._set_subsystem_status("archive", configured, err)
            _LOGGER.exception("Unable to prune the conversation archive at startup")
        else:
            if self._archive.needs_storage_repair is True:
                self._set_subsystem_status(
                    "archive", configured, StorageRepairRequired("Conversation Archive")
                )
            else:
                self._set_subsystem_status("archive", configured, healthy=True)

    def _set_subsystem_status(
        self,
        subsystem: str,
        configured: bool,
        error: Exception | None = None,
        *,
        healthy: bool = False,
    ) -> None:
        """Publish a non-sensitive runtime status for diagnostics."""
        statuses = self.hass.data.setdefault(SUBSYSTEM_STATUS_KEY, {})
        agent = statuses.setdefault(
            (self.entry.entry_id, self.subentry.subentry_id), {}
        )
        state = "disabled" if not configured else "healthy" if healthy else "failed"
        agent[subsystem] = {
            "configured": configured,
            "status": state,
            **({"error_type": type(error).__name__} if error is not None else {}),
        }
        if subsystem == "archive" and error is not None and self._archive is not None:
            agent[subsystem]["read_available"] = self._archive_reads_available
            if self._archive_can_write:
                agent[subsystem]["write_available"] = True

    @property
    def _archive_reads_available(self) -> bool:
        return self._archive is not None and self._archive.read_available

    @property
    def _archive_can_write(self) -> bool:
        archive = self._archive
        return bool(
            archive is not None
            and archive.read_available
            and getattr(archive, "needs_storage_repair", False) is not True
        )

    @property
    def _archive_session_available(self) -> bool:
        # A transient failure does not close a live session. Give the user the
        # same opportunity to retry privacy controls that turn recording has.
        return _ACTIVE_TURN.get().archive is not None and self._archive_can_write

    async def _async_begin_archive_session(
        self,
        session_key: str,
        scope: ResolvedDataScope,
        home_assistant_conversation_id: str | None,
        request_policy: GuestCapabilityPolicy,
        *,
        live_logical_conversation: bool = False,
    ) -> ArchiveSession | None:
        """Begin optional archive retention without taking down the conversation."""
        if self._archive is None or not request_policy.archive_retention:
            return None
        configured = bool(
            self.subentry.data.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        )
        try:
            session = await self._archive.async_begin_session(
                session_key,
                scope,
                home_assistant_conversation_id,
                archive_enabled=configured,
                **(
                    {"live_logical_conversation": True}
                    if live_logical_conversation
                    else {}
                ),
                shared_archive_enabled=bool(
                    self.subentry.data.get(
                        CONF_SHARED_ARCHIVE_ENABLED, DEFAULT_SHARED_ARCHIVE_ENABLED
                    )
                ),
                inactivity_minutes=normalized_agent_integer(
                    self.subentry.data,
                    CONF_ARCHIVE_SESSION_TIMEOUT_MINUTES,
                    DEFAULT_ARCHIVE_SESSION_TIMEOUT_MINUTES,
                ),
                on_durable_write=lambda: self._set_subsystem_status(
                    "archive", configured, healthy=True
                ),
            )
        except Exception as err:
            self._set_subsystem_status("archive", configured, err)
            _LOGGER.exception(
                "Unable to begin conversation archive session; continuing without "
                "archiving this turn"
            )
            return None
        return session

    async def async_will_remove_from_hass(self) -> None:
        """When entity will be removed from Home Assistant."""
        if self._satellite_replies is not None:
            self._satellite_replies.clear()
            self._satellite_replies = None
        registration = self._agent_registration
        ready = registration.ready if registration is not None else None
        if registration is not None:
            registration.retire()
        try:
            if ready is not None and not ready.is_set():
                # HA finishes an in-flight add after this hook returns. Keep
                # removal open until that add settles, so its final state write
                # cannot resurrect the removed registration or block a reload.
                await async_settle_owned_operation(ready.wait())
        finally:
            tasks: tuple[asyncio.Task[Any], ...] = ()
            if registration is not None:
                tasks = tuple(registration.optional_loads.values())
                registration.optional_loads.clear()
            for task in tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            try:
                if tasks:
                    await async_settle_owned_operation(
                        asyncio.gather(*tasks, return_exceptions=True)
                    )
            finally:
                if self._agent_registration is registration:
                    detach_embeddings = getattr(
                        self._memory, "detach_embedding_provider", None
                    )
                    if callable(detach_embeddings):
                        detach_embeddings(self)
                    unregister_legacy_agent(self.hass, self.entry, self)
                    remove_function_group_runtime(
                        self.hass, self.entry.entry_id, self.subentry.subentry_id
                    )
                    await super().async_will_remove_from_hass()

    async def async_process(self, user_input: ConversationInput) -> ConversationResult:
        """Process a sentence without inheriting an enclosing invocation's metadata."""
        async with conversation_invocation(), completion_event_scope():
            return await self._async_process(user_input)

    async def async_process_direct(
        self, user_input: ConversationInput
    ) -> tuple[ConversationResult, dict[str, Any]]:
        """Process through the identical pipeline while collecting safe metadata."""
        metadata: dict[str, Any] = {"handled_locally": False}
        async with conversation_invocation(metadata), completion_event_scope():
            result = await self._async_process(user_input)
        return result, dict(metadata)

    async def _async_process(self, user_input: ConversationInput) -> ConversationResult:
        """Own the complete request boundary shared by Assist and direct processing.

        Order is intentional: authenticated HA context and maintenance admission
        surround debug capture, request caches, Voice Identity and reconciliation.
        No installer may replace this method or any of its request-entry owners.
        """
        with (
            bind_request_satellite(
                self.hass, getattr(user_input, "satellite_id", None)
            ),
            chat_log_admission_scope(
                current_chat_log.get(), user_input.conversation_id, user_input.text
            ),
        ):
            registration = current_agent_registration(self)
            ready = registration.ready if registration is not None else None
            if ready is not None:
                await ready.wait()
            if not owns_agent_registration(self, registration) or (
                registration is not None and registration.failed
            ):
                return self._agent_not_ready_result(user_input)
            if not user_input.text.strip():
                response = intent.IntentResponse(language=user_input.language)
                response.async_set_speech("")
                return ConversationResult(
                    response=response,
                    conversation_id=user_input.conversation_id,
                    continue_conversation=False,
                )

            with (
                bind_active_ha_context(user_input.context),
                tool_snapshot_scope(ToolSnapshot()),
                agent_registration_scope(self, registration),
            ):
                async with conversation_request_lease(self):
                    if not owns_agent_registration(self, registration):
                        return self._agent_not_ready_result(user_input)
                    with conversation_debug_trace(self, user_input) as trace:
                        with formatted_tool_cache():
                            config_token = _ACTIVE_REQUEST_CONFIG_DATA.set(
                                self.subentry.data
                            )
                            try:
                                record_debug_phase("identity_resolution")
                                async with voice_identity_scope(self, user_input):
                                    await async_reconcile_runtime_configuration(self)
                                    reconciled_token = _ACTIVE_RUNTIME_RECONCILED.set(
                                        True
                                    )
                                    try:
                                        await async_prepare_runtime_function_tools(
                                            self.hass, self.subentry.data
                                        )
                                        require_current_registration(self)
                                        result = (
                                            await self._async_process_with_continuity(
                                                user_input
                                            )
                                        )
                                    finally:
                                        _ACTIVE_RUNTIME_RECONCILED.reset(
                                            reconciled_token
                                        )
                            except AgentRegistrationRetired:
                                record_current_run_failure("AgentNotReady")
                                return self._agent_not_ready_result(user_input)
                            finally:
                                _ACTIVE_REQUEST_CONFIG_DATA.reset(config_token)
                        if trace is not None and not getattr(
                            trace, "_invalidated", False
                        ):
                            record_debug_answer(result)
                            trace.result = result
                        return result

    async def _async_process_with_continuity(
        self, user_input: ConversationInput
    ) -> ConversationResult:
        """Resolve the request policy/scope and release any claimed continuity turn."""
        if get_request_satellite() and (
            failure := self._changed_origin_result(user_input)
        ):
            return failure
        cache_token = _PROMPT_CACHE_CONTEXT.set(None)
        # Nested Assist/direct calls inherit ContextVars. The initial Guest
        # policy must resolve against this invocation's catalogue, before the
        # later HA-tool bridge installs its provider projection.
        function_config_token = _ACTIVE_FUNCTION_CONFIG.set(None)
        llm_context_token = None
        try:
            llm_context = user_input.as_llm_context(DOMAIN)
            llm_context_token = _ACTIVE_LLM_CONTEXT.set(llm_context)
            request_policy = self._resolve_live_guest_policy()
            record_debug_phase(
                "guest_policy", {"guest_active": request_policy.guest_active}
            )
            guest_access = self._guest_continuity_access(request_policy)
            guest_policy_token = _ACTIVE_GUEST_POLICY.set(request_policy)
            guest_access_token = _ACTIVE_GUEST_CONTINUITY_ACCESS.set(guest_access)
            try:
                source_device_id = voice_source_device_id(user_input)
                scope = resolve_data_scope(
                    SimpleNamespace(
                        context=llm_context.context,
                        device_id=voice_mapping_source_id(
                            user_input, self.subentry.data, hass=self.hass
                        ),
                    ),
                    self.subentry.data,
                )
                continuity_mode = self.subentry.data.get(
                    CONF_CONVERSATION_CONTINUITY, DEFAULT_CONVERSATION_CONTINUITY
                )
                timeout_minutes = normalized_agent_integer(
                    self.subentry.data,
                    CONF_CONVERSATION_TIMEOUT_MINUTES,
                    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
                )
                source_device_id = source_device_id or scope.device_id
                if self._continuity is None:
                    record_current_run_failure("AgentNotReady")
                    return self._agent_not_ready_result(user_input)
                guest_namespace = self._continuity.guest_namespace(guest_access)
                continuity_device_id = (
                    canonical_voice_device_id(user_input, hass=self.hass)
                    or scope.device_id
                )
                record_debug_phase("continuity_resolution")
                resolution = await self._continuity.async_resolve(
                    continuity_mode,
                    scope,
                    continuity_device_id,
                    resolve_parent_conversation_id(
                        getattr(self, "hass", None),
                        getattr(getattr(self, "subentry", None), "subentry_id", None),
                        scope,
                        user_input.conversation_id,
                        guest_active=request_policy.guest_active,
                        context=user_input.context,
                    ),
                    timeout_minutes,
                    namespace=guest_namespace,
                    native_authenticated=user_input.context.user_id is not None,
                )
                provisional_claim = ProvisionalConversationIDClaim(
                    getattr(self, "hass", None)
                )
                try:
                    resolved_conversation_id = getattr(
                        resolution, "conversation_id", user_input.conversation_id
                    )
                    claimed_conversation_id = claim_conversation_id(
                        getattr(self, "hass", None),
                        getattr(getattr(self, "subentry", None), "subentry_id", None),
                        scope,
                        resolved_conversation_id,
                        guest_active=request_policy.guest_active,
                        guest_namespace=guest_namespace,
                        provisional_claim=provisional_claim,
                    )
                    if claimed_conversation_id != resolved_conversation_id:
                        resolution = (
                            await self._continuity.async_replace_conversation_id(
                                resolution, claimed_conversation_id
                            )
                        )
                    return await self._async_process_claimed(
                        user_input,
                        llm_context,
                        request_policy,
                        scope,
                        source_device_id,
                        timeout_minutes,
                        resolution,
                        continuity_device_id=continuity_device_id,
                    )
                finally:
                    provisional_claim.release_unused()
                    await asyncio.shield(
                        self._continuity.async_release(
                            resolution.key, resolution.claim_token
                        )
                    )
            finally:
                _ACTIVE_GUEST_CONTINUITY_ACCESS.reset(guest_access_token)
                _ACTIVE_GUEST_POLICY.reset(guest_policy_token)
        finally:
            if llm_context_token is not None:
                _ACTIVE_LLM_CONTEXT.reset(llm_context_token)
            _ACTIVE_FUNCTION_CONFIG.reset(function_config_token)
            _PROMPT_CACHE_CONTEXT.reset(cache_token)

    def _changed_origin_result(
        self, user_input: ConversationInput
    ) -> ConversationResult | None:
        """Keep an unsigned request from adopting another satellite's data."""
        if user_input.context.user_id is not None or not request_satellite_changed(
            self.hass
        ):
            return None
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(
            intent.IntentResponseErrorCode.UNKNOWN,
            "The Assist satellite changed during this request. Please try again.",
        )
        return ConversationResult(
            response=response, conversation_id=user_input.conversation_id
        )

    def _agent_not_ready_result(
        self, user_input: ConversationInput
    ) -> ConversationResult:
        """Handle an unavailable initialization state at the request boundary."""
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(
            intent.IntentResponseErrorCode.UNKNOWN,
            "The assistant is not ready to process requests. Please try again after it finishes initializing.",
        )
        return ConversationResult(
            response=response, conversation_id=user_input.conversation_id
        )

    async def _async_process_claimed(
        self,
        user_input: ConversationInput,
        llm_context: Any,
        request_policy: GuestCapabilityPolicy,
        scope: ResolvedDataScope,
        source_device_id: str | None,
        timeout_minutes: int,
        resolution: Any,
        *,
        continuity_device_id: str | None = None,
    ) -> ConversationResult:
        """Process a request after continuity ownership has been claimed."""
        continuity = self._continuity
        assert continuity is not None
        # Continuity admission can wait after the voice owner was resolved.
        if get_request_satellite() and (
            failure := self._changed_origin_result(user_input)
        ):
            return failure
        # Direct process callers can set satellite_id themselves. Their turns
        # must neither consume nor replace a room's conversation answer.
        replies = self._satellite_replies
        origin = (
            SatelliteTurn.resolve(
                self.hass, user_input, scope.scope_id, self._guest_mode
            )
            if replies is not None
            and _ACTIVE_INVOCATION.get().metadata is None
            and not request_policy.guest_active
            and self.subentry.data.get(CONF_REPEAT_LAST_RESPONSE, True) is True
            else None
        )
        assist_chat_log = current_chat_log.get()
        incoming_conversation_id = user_input.conversation_id
        user_input.conversation_id = resolution.conversation_id
        subentry_id = getattr(getattr(self, "subentry", None), "subentry_id", None)
        live_managed = resolution.key is not None and resolution.resumed
        live_native = (
            resolution.key is None
            and not request_policy.guest_active
            and isinstance(subentry_id, str)
            and isinstance(resolution.conversation_id, str)
            and has_live_conversation_owner(
                self.hass,
                subentry_id,
                resolution.conversation_id,
                scope.scope_id,
                # Core reuses the chat until its cleanup sweep actually removes it.
                require_recent_activity=False,
            )
        )
        with async_get_chat_session(
            self.hass, resolution.conversation_id, context=user_input.context
        ) as session:
            # Native admission has authorized this session. Protect its actual
            # ID before ChatLog admission or later context entry can fail.
            claimed_id = session.conversation_id
            if claimed_id is not None and isinstance(subentry_id, str):
                claim_conversation_id(
                    self.hass,
                    subentry_id,
                    scope,
                    claimed_id,
                    guest_active=request_policy.guest_active,
                )
                claim_owner = (
                    subentry_id,
                    f"guest:{scope.scope_id}"
                    if request_policy.guest_active
                    else scope.scope_id,
                )
                register_conversation_id_cleanup(
                    session,
                    self.hass,
                    claimed_id,
                    claim_owner,
                    ha_default=resolution.key is None,
                )
                bind_parent_conversation_id(
                    self.hass, incoming_conversation_id, claimed_id, claim_owner
                )
            with (
                async_get_chat_log(self.hass, session, user_input) as chat_log,
                forward_chat_log_deltas(
                    assist_chat_log,
                    chat_log,
                    user_input.text,
                    rerouted_input=(
                        assist_chat_log is not None
                        and assist_chat_log.conversation_id == incoming_conversation_id
                    ),
                ),
                defer_assistant_presentation(chat_log, self.subentry.data),
                processing_conversation_scope(
                    continuity, chat_log.conversation_id, resolution.conversation_id
                ),
            ):
                record_continuity_admission(
                    chat_log.conversation_id, resumed=False, restored_history_items=0
                )
                if resolution.discard_history or take_default_history_reset(
                    self.hass, session, chat_log
                ):
                    # A restore preserves only the private Archive identity. Core may
                    # still hold its old log; discard that context before this turn.
                    discard_chat_log_history(chat_log)
                    chat_log.extra_system_prompt = None
                    chat_log.llm_api = None
                # HA consumes satellite context on its first pipeline invocation.
                # Keep only that raw background for this owned logical conversation;
                # current-turn input still overrides it, including an explicit empty value.
                if user_input.extra_system_prompt is None:
                    user_input.extra_system_prompt = (
                        resolution.extra_system_prompt
                        if resolution.resumed
                        else chat_log.extra_system_prompt
                    )
                chat_log.extra_system_prompt = user_input.extra_system_prompt
                context_id = getattr(getattr(llm_context, "context", None), "id", None)
                session_key = (
                    f"continuity:{resolution.key}"
                    if resolution.key
                    else f"conversation:{chat_log.conversation_id}"
                    if chat_log.conversation_id
                    else f"context:{context_id or scope.device_id or 'unidentified'}"
                )
                archive_scope = (
                    replace(scope, device_id=continuity_device_id)
                    if resolution.key and continuity_device_id
                    else scope
                )
                archive_session = await self._async_begin_archive_session(
                    session_key,
                    archive_scope,
                    chat_log.conversation_id,
                    request_policy,
                    live_logical_conversation=(live_managed or live_native)
                    and chat_log.conversation_id == resolution.conversation_id,
                )
                if (
                    origin is not None
                    and archive_session is not None
                    and archive_session.is_private
                ):
                    assert replies is not None
                    replies.forget(origin)
                    origin = None

                def replay_allowed() -> bool:
                    return (
                        origin is not None
                        and self._satellite_replies is replies
                        and self.subentry.data.get(CONF_REPEAT_LAST_RESPONSE, True)
                        is True
                        and origin
                        == SatelliteTurn.resolve(
                            self.hass, user_input, scope.scope_id, self._guest_mode
                        )
                    )

                rule_session_key = request_rule_session_id(
                    resolution.key, chat_log.conversation_id
                )
                temporary_scope = (
                    None
                    if request_policy.guest_active or not scope.allows_retention
                    else resolution.key or f"conversation:{chat_log.conversation_id}"
                )
                group_runtime = self._function_groups_runtime
                rule_runtime = self._request_rule_runtime
                function_group_session = (
                    group_runtime.begin(
                        rule_session_key, timeout_minutes if resolution.key else 5
                    )
                    if group_runtime is not None
                    else None
                )
                group_request: object | None = None
                rule_request: object | None = None
                lifecycle_token: ConversationLifecycleToken | None = None
                request_successful = False
                result: ConversationResult | None = None
                camera_route_token = _ACTIVE_CAMERA_ROUTE.set(None)
                # HA may replace the supplied ID during ownership and session
                # admission. Only the final ChatLog can identify this conversation.
                tag = None
                entry_data = getattr(getattr(self, "entry", None), "data", {})
                if (
                    CONF_CONVERSATION_HEADER in entry_data
                    and chat_log.conversation_id
                    and subentry_id
                ):
                    from .conversation_header import configured_name, conversation_tag

                    if configured_name(entry_data):
                        tag = conversation_tag(
                            self.hass,
                            self.entry.entry_id,
                            entry_data[CONF_CONVERSATION_HEADER]["endpoint"],
                            subentry_id,
                            scope.scope_id,
                            request_policy.guest_active,
                            chat_log.conversation_id,
                        )
                turn_token = _ACTIVE_TURN.set(
                    ConversationTurnContext(
                        scope=scope,
                        conversation_tag=tag,
                        archive_scope=archive_scope,
                        archive=(session_key, archive_session.session_id)
                        if archive_session
                        else None,
                        memory_session=(
                            session_key,
                            timeout_minutes if resolution.key else 5,
                        ),
                        temporary_scope=temporary_scope,
                        function_group_session=function_group_session,
                    )
                )

                def memory_use() -> MemoryUse | None:
                    turn = _ACTIVE_TURN.get()
                    if (
                        turn.prompt_memories is None
                        or request_policy.guest_active
                        or not scope.allows_retention
                        or turn.archive_turn_private
                        or (archive_session is not None and archive_session.is_private)
                        or requested_conversation_reset() is not None
                    ):
                        return None
                    return MemoryUse(
                        self.entry.entry_id,
                        scope.scope_id,
                        scope.source,
                        resolution.effective_mode,
                        turn.prompt_memories,
                    )

                try:
                    group_request = (
                        group_runtime.begin_request(function_group_session)
                        if group_runtime is not None
                        and function_group_session is not None
                        else None
                    )
                    rule_request = (
                        rule_runtime.begin_request(rule_session_key, timeout_minutes)
                        if rule_runtime is not None
                        else None
                    )
                    lifecycle_token = begin_conversation_lifecycle()
                    restored_history_items = 0
                    admitted_history = False
                    if (debug_trace := current_debug_trace()) is not None:
                        with debug_capture(debug_trace):
                            admitted_history = len(chat_log.content) > 2 and any(
                                item.role != "system"
                                for item in islice(
                                    chat_log.content, 1, len(chat_log.content) - 1
                                )
                            )
                    if resolution.history and len(chat_log.content) <= 2:
                        # Core history can expire before the integration's session.
                        current_user = chat_log.content[-1]
                        replace_chat_log_content(
                            chat_log, [*resolution.history, current_user]
                        )
                        restored_history_items = len(resolution.history)
                    record_continuity_admission(
                        chat_log.conversation_id,
                        resumed=admitted_history or bool(restored_history_items),
                        history_source=(
                            "restored"
                            if restored_history_items
                            else "home_assistant"
                            if admitted_history
                            else "none"
                        ),
                        restored_history_items=restored_history_items,
                    )
                    async with (
                        self._usage.async_run(
                            home_assistant_conversation_id=chat_log.conversation_id,
                            source_device_id=source_device_id,
                        )
                        if self._usage is not None
                        else nullcontext(None)
                    ) as run:
                        if (
                            run is not None
                            and (trace := current_debug_trace()) is not None
                        ):
                            with debug_capture(trace):
                                trace.usage_run_id = run.run_id
                        record_debug_phase("request_rules")
                        try:
                            if self._request_rules_load_pending or (
                                isinstance(self._request_rules, RequestRules)
                                and not self._request_rules.initialized
                            ):
                                try:
                                    self._request_rules = await async_get_request_rules(
                                        self.hass,
                                        self.entry.entry_id,
                                        self.subentry.subentry_id,
                                    )
                                except Exception:
                                    raise HomeAssistantError(
                                        REQUEST_RULES_UNAVAILABLE
                                    ) from None
                                self._request_rules_load_pending = False
                            evaluation = (
                                await async_evaluate_rule(
                                    self.hass,
                                    self._request_rules,
                                    self._request_rule_runtime,
                                    user_input.text,
                                    rule_session_key,
                                    str(
                                        self.subentry.data.get(
                                            CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL
                                        )
                                    ),
                                    request_policy,
                                    timeout_minutes,
                                    lambda name, arguments: (
                                        self._async_execute_request_rule_function(
                                            name, arguments, llm_context
                                        )
                                    ),
                                    context=user_input.context,
                                    live_guest_policy=self._effective_guest_policy,
                                    request_options=(
                                        {**self.subentry.data, CONF_READ_ONLY: True}
                                        if _read_only_turn(self)
                                        else self.subentry.data
                                    ),
                                    entry_data=self.entry.data,
                                )
                                if self._request_rules is not None
                                and self._request_rule_runtime is not None
                                else None
                            )
                        except HomeAssistantError as err:
                            _LOGGER.warning("Request Rule routing rejected: %s", err)
                            return await self._async_complete_local_rule(
                                user_input,
                                chat_log,
                                f"Sorry, this Request Rule cannot be used: {err}",
                                archive_session,
                                resolution.key,
                                resolution.claim_token,
                                source_device_id,
                                successful=False,
                            )
                        if (
                            evaluation is not None
                            and (debug_trace := current_debug_trace()) is not None
                        ):
                            with debug_capture(debug_trace):
                                debug_trace.record_phase(
                                    "request_rule_matched",
                                    {
                                        "id": evaluation.match.rule["id"],
                                        "name": evaluation.match.rule["name"],
                                        "action_type": evaluation.match.rule.get(
                                            "action_type"
                                        ),
                                        "slots": evaluation.match.slots,
                                        "consumed_locally": evaluation.consume,
                                        "successful": evaluation.successful,
                                    },
                                )
                        metadata = _ACTIVE_INVOCATION.get().metadata
                        if metadata is not None and evaluation is not None:
                            metadata["matched_rule"] = {
                                "id": evaluation.match.rule["id"],
                                "name": evaluation.match.rule["name"],
                            }
                            metadata["captured_values"] = dict(evaluation.match.slots)
                        if (
                            evaluation is None
                            and replies is not None
                            and origin is not None
                            and replay_allowed()
                            and (speech := replies.lookup(origin, user_input.text))
                            is not None
                        ):
                            record_debug_phase("local_repeat")
                            result = await self._async_complete_local_rule(
                                user_input,
                                chat_log,
                                speech,
                                archive_session,
                                resolution.key,
                                resolution.claim_token,
                                source_device_id,
                                speech_processed=True,
                            )
                            # A replay does not extend the original deadline.
                            origin = None
                            request_successful = True
                            return result
                        if evaluation is not None and evaluation.consume:
                            result = await self._async_complete_local_rule(
                                user_input,
                                chat_log,
                                evaluation.response
                                if evaluation.response is not None
                                else "Done",
                                archive_session,
                                resolution.key,
                                resolution.claim_token,
                                source_device_id,
                                successful=evaluation.successful,
                            )
                            request_successful = evaluation.successful
                            return result
                        # This handoff only, independent of any retained routing choice.
                        if evaluation is not None:
                            _ACTIVE_TURN.set(
                                replace(
                                    _ACTIVE_TURN.get(),
                                    request_skips=frozenset(
                                        evaluation.match.rule.get("request_skips", ())
                                    ),
                                    rule_handoff=RuleHandoff(
                                        self, evaluation.accepted_power_key
                                    )
                                    if evaluation.match.rule.get("action_type")
                                    == "local_action"
                                    else None,
                                )
                            )
                        model_input = user_input
                        routing_rule = None
                        if (
                            evaluation is not None
                            and evaluation.provider_input is not None
                        ):
                            current_user = chat_log.content[-1]
                            if not isinstance(current_user, conversation.UserContent):
                                raise HomeAssistantError(
                                    "Current request is unavailable for AI handoff"
                                )
                            chat_log.content[-1] = replace(
                                current_user, content=evaluation.provider_input
                            )
                            model_input = replace(
                                user_input, text=evaluation.provider_input
                            )
                        request_options = (
                            self._request_rule_runtime.effective_options(
                                self.subentry.data,
                                rule_session_key,
                                evaluation.request_override if evaluation else None,
                                timeout_minutes,
                            )
                            if self._request_rule_runtime is not None
                            else dict(self.subentry.data)
                        )
                        read_only = _read_only_turn(self)
                        if read_only:
                            request_options = {**request_options, CONF_READ_ONLY: True}
                        guest = self._guest_mode
                        if (
                            not read_only
                            and request_options.get(CONF_CAMERA_INSPECTION) is True
                            and guest is not None
                            and guest.authoritative_available
                        ):
                            guest_epoch = guest.access_epoch
                            config_data = self.subentry.data
                            rules = self._request_rules
                            revision = rules.revision() if rules is not None else None
                            override = (
                                evaluation.request_override if evaluation else None
                            )

                            def camera_route_is_current() -> bool:
                                return bool(
                                    self.subentry.data is config_data
                                    and self._guest_mode is guest
                                    and guest.authoritative_available
                                    and guest.access_epoch is guest_epoch
                                    and self._request_rules is rules
                                    and (rules is None or rules.revision() == revision)
                                    and self._request_rule_runtime is rule_runtime
                                    and (
                                        rule_runtime is None
                                        or rule_runtime.effective_options(
                                            config_data,
                                            rule_session_key,
                                            override,
                                            timeout_minutes,
                                        )
                                        == request_options
                                    )
                                    and not _read_only_turn(self)
                                    and not self._effective_guest_policy().guest_active
                                )

                            _ACTIVE_CAMERA_ROUTE.set(camera_route_is_current)
                        if evaluation is not None and request_rule_changes_routing(
                            evaluation.match.rule
                        ):
                            routing_rule = evaluation.match.rule["id"]
                        if isinstance(self._request_rule_runtime, RequestRuleRuntime):
                            retained_rules = (
                                self._request_rule_runtime.effective_routing_sources(
                                    rule_session_key,
                                    evaluation.request_override if evaluation else None,
                                )
                            )
                        else:
                            retained_rules = ()
                        if routing_rule or retained_rules:
                            set_invocation_routing_rule(routing_rule, retained_rules)
                        original_user_input = (
                            user_input if model_input is not user_input else None
                        )
                        if self._usage is None:
                            result = await self._async_dispatch_message(
                                model_input,
                                chat_log,
                                request_options,
                                try_locally=evaluation is None,
                                guest_active=request_policy.guest_active,
                                original_user_input=original_user_input,
                            )
                            if (
                                result.response.error_code is None
                                and chat_log.content
                                and isinstance(
                                    chat_log.content[-1], conversation.AssistantContent
                                )
                            ):
                                await continuity.async_record_success(
                                    resolution.key,
                                    resolution.claim_token,
                                    chat_log.content,
                                    extra_system_prompt=chat_log.extra_system_prompt,
                                    memory_use=memory_use(),
                                )
                            request_successful = result.response.error_code is None
                            return result
                        assert run is not None
                        result = await self._async_dispatch_message(
                            model_input,
                            chat_log,
                            request_options,
                            try_locally=evaluation is None,
                            guest_active=request_policy.guest_active,
                            original_user_input=original_user_input,
                        )
                        await self._async_archive_turn(
                            archive_session,
                            run.run_id,
                            user_input,
                            chat_log,
                            successful=run.successful,
                            public_reply=(
                                result.response.speech.get("plain", {}).get(
                                    "speech", ""
                                )
                                if result.response.error_code is not None
                                else ""
                            ),
                        )
                        if run.successful:
                            await continuity.async_record_success(
                                resolution.key,
                                resolution.claim_token,
                                chat_log.content,
                                extra_system_prompt=chat_log.extra_system_prompt,
                                memory_use=memory_use(),
                            )
                        request_successful = run.successful
                        return result
                finally:
                    try:
                        try:
                            # A failed admission must never consume its caller's reset.
                            reset_request = (
                                requested_conversation_reset()
                                if lifecycle_token is not None
                                else None
                            )
                            if (
                                resolution.key is None
                                and isinstance(subentry_id, str)
                                and request_successful
                            ):
                                record_default_memory_use(
                                    self.hass,
                                    session,
                                    subentry_id,
                                    scope.scope_id,
                                    memory_use(),
                                )
                            if replies is not None and origin is not None:
                                if (
                                    not request_successful
                                    or result is None
                                    or _ACTIVE_TURN.get().archive_turn_private
                                    or reset_request is not None
                                ):
                                    replies.forget(origin)
                                elif replay_allowed():
                                    replies.remember(origin, result)
                            if reset_request is not None:
                                await asyncio.shield(
                                    async_reset_conversation_context(
                                        self.hass,
                                        continuity,
                                        self.entry.entry_id,
                                        self.subentry.subentry_id,
                                        continuity_key=resolution.key,
                                        state_session_id=reset_request.state_session_id,
                                        memory_session_id=reset_request.memory_session_id,
                                        chat_session=session,
                                    )
                                )
                        finally:
                            try:
                                if (
                                    group_runtime is not None
                                    and group_request is not None
                                ):
                                    group_runtime.finish_request(
                                        group_request, successful=request_successful
                                    )
                            finally:
                                try:
                                    if (
                                        rule_runtime is not None
                                        and rule_request is not None
                                    ):
                                        rule_runtime.finish_request(
                                            rule_request, successful=request_successful
                                        )
                                finally:
                                    if lifecycle_token is not None:
                                        end_conversation_lifecycle(lifecycle_token)
                    finally:
                        _ACTIVE_CAMERA_ROUTE.reset(camera_route_token)
                        _ACTIVE_TURN.reset(turn_token)

    async def _async_dispatch_message(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        request_options: Mapping[str, Any],
        *,
        try_locally: bool,
        guest_active: bool,
        original_user_input: ConversationInput | None = None,
    ) -> ConversationResult:
        """Dispatch within the caller's run; a local failure never retries via AI."""
        record_debug_phase("local_routing")
        recognized_delayed = False

        def require_delay() -> None:
            nonlocal recognized_delayed
            recognized_delayed = True

        if read_only_enabled(request_options) or _read_only_turn(self):
            # Never run HA intent handlers to find out what they would do.
            # Keep recognized Broadcast messages out of provider requests.
            if broadcast_message(getattr(user_input, "text", None)) is not None:
                metadata = _ACTIVE_INVOCATION.get().metadata
                if metadata is not None:
                    metadata["handled_locally"] = True
                return _conversation_error_result(
                    self,
                    user_input,
                    chat_log,
                    ReadOnlyDenied(READ_ONLY_DENIAL),
                    handled_locally=True,
                )
            return await self._async_handle_message_with_ha_tools(
                user_input, chat_log, {**request_options, CONF_READ_ONLY: True}
            )
        use_eoai_delay = request_options.get(CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI)
        if try_locally or use_eoai_delay:
            try:
                local_intent = None
                if try_locally:
                    local_intent = await async_try_broadcast_command(
                        self.hass,
                        user_input,
                        request_options,
                        guest_active=guest_active,
                        live_guest_active=lambda: (
                            self._effective_guest_policy().guest_active
                        ),
                    )
                if use_eoai_delay and original_user_input is not None:
                    await async_try_handle_local_intent(
                        self.hass,
                        original_user_input,
                        chat_log,
                        {**request_options, CONF_LOCAL_INTENTS_ENABLED: False},
                        guest_active=guest_active,
                        on_delayed_action=require_delay,
                    )
                if local_intent is None and (not recognized_delayed or try_locally):
                    local_intent = await async_try_handle_local_intent(
                        self.hass,
                        user_input,
                        chat_log,
                        request_options
                        if try_locally
                        else {**request_options, CONF_LOCAL_INTENTS_ENABLED: False},
                        guest_active=guest_active,
                        **(
                            {"on_delayed_action": require_delay}
                            if use_eoai_delay
                            else {}
                        ),
                    )
            except HomeAssistantError as err:
                metadata = _ACTIVE_INVOCATION.get().metadata
                if metadata is not None:
                    metadata["handled_locally"] = True
                return _conversation_error_result(
                    self, user_input, chat_log, err, handled_locally=True
                )
            if local_intent is not None:
                return self._local_intent_result(user_input, chat_log, local_intent)
        return await self._async_handle_message_with_ha_tools(
            user_input,
            chat_log,
            request_options,
            **({"recognized_delayed": True} if recognized_delayed else {}),
        )

    async def _async_handle_message_with_ha_tools(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        request_options: Mapping[str, Any] | None = None,
        *,
        recognized_delayed: bool = False,
    ) -> ConversationResult:
        """Resolve HA references and cache one validated config revision per request."""
        llm_context = _request_llm_context(user_input)
        config_data = self.subentry.data
        configured = self._configured_function_tools_from_data(config_data)
        groups = validate_function_groups(
            config_data.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)),
            configured,
            options=config_data,
        )
        options = {**config_data, **(request_options or {})}
        discovery_tools = configured
        if recognized_delayed:
            # Discovery is needed only to distinguish temporarily withheld
            # tools from unavailable members of already-loaded groups.
            session = _ACTIVE_TURN.get().function_group_session
            loaded_ids = session.loaded_group_ids if session is not None else set()
            loaded_members = {
                name
                for group in groups
                if group["id"] in loaded_ids
                for name in group["functions"]
            }
            discovery_tools = [
                tool for tool in configured if tool["spec"]["name"] in loaded_members
            ]
        references = ha_tool_discovery_references(discovery_tools, groups, options)
        snapshot = ToolSnapshot(require_positive_delay=recognized_delayed)
        if (
            references
            and "function_tools" not in _ACTIVE_TURN.get().request_skips
            and not self._effective_guest_policy().guest_active
        ):
            snapshot = replace(
                await async_discover(self.hass, llm_context, references),
                require_positive_delay=recognized_delayed,
            )
        if self.subentry.data is not config_data:
            raise HomeAssistantError(
                "Agent configuration changed during this request; please retry"
            )
        snapshot = snapshot.with_delayed_action_preference(options)
        with tool_snapshot_scope(snapshot):
            function_config_token = _ACTIVE_FUNCTION_CONFIG.set(
                (snapshot.project(configured), groups)
            )
            try:
                return await self._async_handle_message(
                    user_input, chat_log, request_options
                )
            finally:
                _ACTIVE_FUNCTION_CONFIG.reset(function_config_token)

    async def _async_handle_message(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        request_options: Mapping[str, Any] | None = None,
    ) -> ConversationResult:
        """Own model timings and completed-response isolated speech processing."""
        try:
            deferred_speech: list[tuple[str, Mapping[str, Any]]] = []
            with model_path_timing(self):
                result = await ExtendedOpenAIAgentEntity._async_generate_message(
                    self,
                    user_input,
                    chat_log,
                    request_options,
                    deferred_speech=deferred_speech,
                )
            if deferred_speech:
                record_debug_phase("speech_processing")
                try:
                    result.response.async_set_speech(
                        await async_process_speech_text(
                            self.hass,
                            *deferred_speech[0],
                            assistant=getattr(self, "entity_id", None),
                        )
                    )
                except Exception as err:
                    _LOGGER.warning(
                        "Spoken-text cleanup failed; preserving original reply (%s)",
                        type(err).__name__,
                    )
            record_debug_answer(result)
            return result
        except (OpenAIError, HomeAssistantError, httpx.RequestError) as err:
            return _conversation_error_result(self, user_input, chat_log, err)

    async def _async_generate_message(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        request_options: Mapping[str, Any] | None = None,
        *,
        deferred_speech: list[tuple[str, Mapping[str, Any]]],
    ) -> ConversationResult:
        """Call the API."""
        llm_context = _request_llm_context(user_input)

        # Get exposed entities for function tools
        skips = _ACTIVE_TURN.get().request_skips
        exposed_entities = (
            [] if "exposed_states" in skips else self._get_exposed_entities()
        )
        camera_route = (
            None
            if skips.intersection({"function_tools", "exposed_states"})
            else _ACTIVE_CAMERA_ROUTE.get()
        )
        # Do not resolve an old prompt name against a new camera after
        # memory retrieval, translation loading or request preparation.
        camera_menu = (
            CameraMenu(
                camera_tool(self.hass, exposed_entities), self._get_exposed_entities
            )
            if camera_route is not None and camera_route()
            else None
        )

        record_debug_phase("memory_retrieval")
        retrieved_memories = (
            []
            if "saved_memories" in skips
            else await self._async_retrieve_memories(
                llm_context,
                user_input.text,
                runtime_reconciled=_ACTIVE_RUNTIME_RECONCILED.get(),
            )
        )
        temporary_memories = await self._async_retrieve_temporary_memories()
        retrieved_memories = (
            await ExtendedOpenAIAgentEntity._async_revalidate_retrieved_memories(
                self, llm_context, retrieved_memories
            )
        )
        temporary_memories = (
            ExtendedOpenAIAgentEntity._revalidate_temporary_memory_expiry(
                self, temporary_memories
            )
        )

        record_debug_phase("prompt_preparation")
        if "exposed_states" not in skips:
            await async_prepare_exposed_entity_context(
                self.hass, self.subentry.data, exposed_entities
            )
        system_prompt = ""
        last_prompt_variant: tuple[frozenset[str], bool, bool, bool] | None = None

        def prompt_for_admitted_tools(
            tools: list[dict[str, Any]],
            admission: FunctionToolAdmission,
            finalizer_only: bool,
        ) -> str:
            nonlocal last_prompt_variant, system_prompt
            has_skills = bool(getattr(self, "skills", None))
            has_direct_skill_loader = has_skills and any(
                map(is_canonical_skill_loader, tools)
            )
            includes_skills = has_skills and (
                has_direct_skill_loader
                or self._skill_loader_reachable(tools, admission)
            )
            tool_names = admitted_prompt_tools(tools)
            skills_via_group = includes_skills and not has_direct_skill_loader
            key = (tool_names, includes_skills, skills_via_group, finalizer_only)
            if key != last_prompt_variant:
                system_prompt = self._build_system_prompt(
                    exposed_entities,
                    llm_context,
                    user_input,
                    retrieved_memories,
                    temporary_memories,
                    include_skills=includes_skills,
                    admitted_tool_names=tool_names,
                    skills_via_group=skills_via_group,
                    finalizer_only=finalizer_only,
                )
                last_prompt_variant = key
            return system_prompt

        def require_provider_access() -> None:
            self._require_guest_continuity_access()
            # Tool projection, other calls and request assembly can all yield.
            # The prepared request already contains the old data, so abort it.
            if withhold_hidden_history(chat_log, self._get_exposed_entities):
                raise HomeAssistantError(
                    "History access changed during this request. The result was withheld."
                )

        # Keep originals alive through recovery even if preparation/pruning replaces them.
        existing_content = tuple(chat_log.content)
        existing_content_ids = {id(content) for content in existing_content}
        continuation_accepted = False
        continue_mode = _get_continue_conversation_mode(self.subentry.data)
        try:
            check_aba = getattr(self, "_assert_no_aba_configuration", None)
            if callable(check_aba):
                check_aba()
            group_session_active = (
                "function_tools" not in skips
                and _ACTIVE_TURN.get().function_group_session is not None
            )
            # Also remove evidence withdrawn between turns before serializing it.
            withhold_hidden_history(chat_log, self._get_exposed_entities)
            authentication = provider_authentication_snapshot(
                getattr(self, "entry", None)
            )
            conditional_decision = await self._async_handle_chat_log(
                chat_log,
                function_tools=[],
                exposed_entities=exposed_entities,
                llm_context=llm_context,
                conditional_continue=(
                    continue_mode == CONTINUE_CONVERSATION_CONDITIONAL
                ),
                function_tools_factory=self._get_function_tools,
                before_provider_request=require_provider_access,
                conversation_tag=_ACTIVE_TURN.get().conversation_tag,
                function_group_loader=(
                    self._load_function_groups if group_session_active else None
                ),
                function_group_catalogue=(
                    self._preview_function_group_catalogue
                    if group_session_active
                    else None
                ),
                reset_loaded_function_groups=(
                    self._reset_loaded_function_groups if group_session_active else None
                ),
                request_options=request_options,
                prompt_for_admitted_tools=prompt_for_admitted_tools,
                camera_route_is_current=camera_route,
                camera_menu=camera_menu,
                cutoff_turn_start_ids=existing_content_ids,
            )
            continuation_accepted = True
        except asyncio.CancelledError:
            # A completed effect remains ambiguous even when Assist cancels the
            # provider continuation. Preserve replay protection and cancellation.
            remember_unacknowledged_calls(self, chat_log, existing_content_ids)
            raise
        except (OpenAIError, HomeAssistantError, httpx.RequestError) as err:
            remember_unacknowledged_calls(self, chat_log, existing_content_ids)
            return _conversation_error_result(
                self,
                user_input,
                chat_log,
                err,
                logger=_LOGGER,
                provider_log_message="OpenAI conversation request failed",
                clarification_continues=(
                    _resolve_continue_conversation(continue_mode, True, True)
                    if requested_conversation_reset() is None
                    and not has_unacknowledged_calls(self, chat_log.conversation_id)
                    else None
                ),
                action_receipt=turn_action_receipt(
                    self,
                    chat_log,
                    existing_content_ids,
                    uncertainty_reported=isinstance(err, EffectOutcomeUnknown),
                ),
                conversation_id=(
                    None
                    if requested_conversation_reset() is not None
                    else chat_log.conversation_id
                    if has_unacknowledged_calls(self, chat_log.conversation_id)
                    else user_input.conversation_id
                ),
            )
        finally:
            if not continuation_accepted:
                remember_unacknowledged_calls(self, chat_log, existing_content_ids)

        if conditional_decision == "output_limit":
            remember_unacknowledged_calls(self, chat_log, existing_content_ids)
        else:
            clear_unacknowledged_calls(self, chat_log.conversation_id)
        clear_entity_retirement_failure(self, authentication=authentication)

        # Fire conversation finished event
        self._fire_conversation_finished(user_input, chat_log, status="success")

        # Build response from chat log
        intent_response = intent.IntentResponse(language=user_input.language)

        record_debug_phase("speech_processing")
        original_text = final_assistant_text(chat_log.content)
        speech_text = original_text
        try:
            if needs_async_speech_cleanup(original_text, self.subentry.data):
                deferred_speech.append((original_text, self.subentry.data))
            else:
                speech_text = process_speech_text(original_text, self.subentry.data)
        except Exception as err:
            _LOGGER.warning(
                "Spoken-text cleanup failed; preserving original reply (%s)",
                type(err).__name__,
            )
        intent_response.async_set_speech(speech_text)

        return ConversationResult(
            response=intent_response,
            conversation_id=(
                None
                if requested_conversation_reset() is not None
                else chat_log.conversation_id
            ),
            continue_conversation=False
            if conditional_decision == "output_limit"
            else _resolve_continue_conversation(
                continue_mode,
                original_text.strip().endswith(("?", ";", "\uff1f")),
                conditional_decision,
            ),
        )

    def _local_rule_result(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        response: str,
        *,
        successful: bool,
    ) -> ConversationResult:
        """Return a local rule response without invoking the provider."""
        metadata = _ACTIVE_INVOCATION.get().metadata
        if metadata is not None:
            metadata["handled_locally"] = True
        chat_log.content.append(
            conversation.AssistantContent(agent_id=self.entity_id, content=response)
        )
        trim_local_turn_history(chat_log)
        self._fire_conversation_finished(
            user_input,
            chat_log,
            status="local" if successful else "error",
            handled_locally=True,
        )
        intent_response = intent.IntentResponse(language=user_input.language)
        if successful:
            intent_response.async_set_speech(response)
        else:
            intent_response.async_set_error(
                intent.IntentResponseErrorCode.UNKNOWN, response
            )
        return ConversationResult(
            response=intent_response,
            conversation_id=chat_log.conversation_id,
            continue_conversation=successful
            and _resolve_continue_conversation(
                _get_continue_conversation_mode(self.subentry.data), False, None
            ),
        )

    def _local_intent_result(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        local_intent: LocalIntentResult,
    ) -> ConversationResult:
        """Return Home Assistant's original local intent response without a provider call."""
        metadata = _ACTIVE_INVOCATION.get().metadata
        if metadata is not None:
            metadata["handled_locally"] = True
            metadata["matched_intent"] = local_intent.intent_name
        failed = local_intent.response.error_code is not None
        if failed:
            record_current_run_failure("LocalIntentError")
            if self._usage is not None:
                self._usage.mark_current_run_failed("LocalIntentError")
        speech = local_intent.response.speech.get("plain", {}).get("speech", "")
        if failed and not speech:
            speech = local_intent.response.as_dict().get("error", {}).get("message", "")
        chat_log.content.append(
            conversation.AssistantContent(
                agent_id=conversation.HOME_ASSISTANT_AGENT,
                content=speech,
            )
        )
        trim_local_turn_history(chat_log)
        self._fire_conversation_finished(
            user_input,
            chat_log,
            status="error" if failed else "local",
            handled_locally=True,
            error_type="LocalIntentError" if failed else None,
        )
        return ConversationResult(
            response=local_intent.response,
            conversation_id=chat_log.conversation_id,
            continue_conversation=local_intent.response.error_code is None
            and local_intent.intent_name != intent.INTENT_NEVERMIND
            and _resolve_continue_conversation(
                _get_continue_conversation_mode(self.subentry.data), False, None
            ),
        )

    def _fire_conversation_finished(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        *,
        status: Literal["success", "local", "error"],
        handled_locally: bool = False,
        error_type: str | None = None,
    ) -> None:
        """Emit metadata only: HA Recorder can persist every custom bus event."""
        queue_completion_event(
            self.hass,
            CompletionMetadata(
                conversation_id=getattr(chat_log, "conversation_id", None),
                agent_id=self.subentry.subentry_id,
                status=status,
                handled_locally=handled_locally,
                error_type=error_type,
            ),
        )

    async def _async_archive_turn(
        self,
        archive_session: ArchiveSession | None,
        run_id: str | None,
        user_input: ConversationInput,
        chat_log: ChatLog,
        *,
        successful: bool,
        public_reply: str = "",
    ) -> None:
        """Archive a completed turn without changing its user-facing outcome."""
        if (
            self._archive is None
            or archive_session is None
            or _ACTIVE_TURN.get().archive_turn_private
            or not self._effective_guest_policy().archive_retention
        ):
            return
        assistant_text = (
            public_reply
            if not successful and public_reply
            else final_assistant_text(chat_log.content)
        )
        configured = bool(
            self.subentry.data.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        )
        try:
            turn = await self._archive.async_record_turn(
                archive_session.session_id,
                run_id=run_id,
                user_text=user_input.text,
                assistant_text=assistant_text,
                successful=successful,
            )
        except Exception as err:
            self._set_subsystem_status("archive", configured, err)
            _LOGGER.exception(
                "Unable to persist completed conversation turn to the archive"
            )
        else:
            if turn is not None:
                self._set_subsystem_status("archive", configured, healthy=True)

    async def _async_complete_local_rule(
        self,
        user_input: ConversationInput,
        chat_log: ChatLog,
        response: str,
        archive_session: ArchiveSession | None,
        continuity_key: str | None,
        continuity_claim_token: str | None,
        source_device_id: str | None,
        *,
        successful: bool = True,
        speech_processed: bool = False,
    ) -> ConversationResult:
        """Finalize a local rule or replay as a zero-provider-request run."""
        if not successful:
            record_current_run_failure("RequestRuleExecutionFailed")
        if self._usage is not None:
            active_run = self._usage.current_run()
            async with (
                nullcontext(active_run)
                if active_run is not None
                else self._usage.async_run(
                    home_assistant_conversation_id=chat_log.conversation_id,
                    source_device_id=source_device_id,
                )
            ) as run:
                if (trace := current_debug_trace()) is not None:
                    with debug_capture(trace):
                        trace.usage_run_id = run.run_id
                result = self._local_rule_result(
                    user_input, chat_log, response, successful=successful
                )
                if not successful:
                    self._usage.mark_current_run_failed("RequestRuleExecutionFailed")
                await self._async_archive_turn(
                    archive_session,
                    run.run_id,
                    user_input,
                    chat_log,
                    successful=successful,
                )
        else:
            result = self._local_rule_result(
                user_input, chat_log, response, successful=successful
            )
            await self._async_archive_turn(
                archive_session,
                None,
                user_input,
                chat_log,
                successful=successful,
            )
        assert self._continuity is not None
        if successful:
            await self._continuity.async_record_success(
                continuity_key,
                continuity_claim_token,
                chat_log.content,
                extra_system_prompt=chat_log.extra_system_prompt,
            )
            if speech_processed:
                return result
            # Preserve the original reply in ChatLog, Archive and continuity.
            # A local action has already executed: speech cleanup must not
            # turn that committed action into a reported failure or a retry.
            try:
                record_debug_phase("speech_processing")
                speech_config = self.subentry.data
                if needs_async_speech_cleanup(response, speech_config):
                    spoken = await async_process_speech_text(
                        self.hass,
                        response,
                        speech_config,
                        assistant=getattr(self, "entity_id", None),
                    )
                else:
                    spoken = process_speech_text(response, speech_config)
                result.response.async_set_speech(spoken)
            except Exception as err:
                _LOGGER.warning(
                    "Request Rule spoken-text cleanup failed; preserving original reply (%s)",
                    type(err).__name__,
                )
        return result

    async def _async_execute_request_rule_function(
        self,
        function_name: str,
        arguments: dict[str, Any],
        llm_context: llm.LLMContext | None,
    ) -> Any:
        """Execute a configured function through the model-tool security seam."""
        own_data = current_configuration_data(self)
        own_tools = self._configured_function_tools_from_data(own_data)
        own_groups = validate_function_groups(
            own_data.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)),
            own_tools,
            options=own_data,
        )
        function_config_token = _ACTIVE_FUNCTION_CONFIG.set((own_tools, own_groups))
        from .execution_outcomes import detached_execution
        from .model_tool_results import local_function_results

        try:
            function_tool = configured_function_tool_for_execution(self, function_name)
            with (
                detached_execution(),
                propagate_function_execution_errors(),
                local_function_results(),
            ):
                content = await self._execute_function_tool(
                    function_tool,
                    llm.ToolInput(
                        id="request_rule",
                        tool_name=function_name,
                        tool_args=arguments,
                        external=True,
                    ),
                    llm_context,
                    self._get_exposed_entities(),
                )
                # This local producer always wraps the complete Function value
                # once. Read that envelope here, before HA adds its service result.
                result = tool_result_data(content)
                return (
                    result
                    if isinstance(result, ScheduledExecution)
                    else result["result"]
                )
        finally:
            _ACTIVE_FUNCTION_CONFIG.reset(function_config_token)

    def _build_system_prompt(
        self,
        exposed_entities: list[dict[str, Any]],
        llm_context: llm.LLMContext,
        user_input: ConversationInput,
        memories: list[MemoryRecord] | None = None,
        temporary_memories: list[TemporaryMemoryRecord] | None = None,
        *,
        include_skills: bool = True,
        function_calls_available: bool = True,
        admitted_tool_names: frozenset[str] | None = None,
        skills_via_group: bool = False,
        finalizer_only: bool = False,
    ) -> str:
        """Build system prompt with exposed entities and skills."""
        started = time.monotonic()
        policy = self._effective_guest_policy()
        scope = _ACTIVE_TURN.get().scope
        render_started = time.monotonic()
        skips = _ACTIVE_TURN.get().request_skips
        effective = render_effective_prompt(
            self.hass,
            {**self.subentry.data, CONF_EXPOSED_ENTITIES_ENABLED: False}
            if "exposed_states" in skips
            else self.subentry.data,
            exposed_entities=exposed_entities,
            current_device_id=(
                None
                if policy.guest_active
                else llm_context.device_id or getattr(user_input, "satellite_id", None)
            ),
            user_input=user_input,
            skills=self._get_enabled_skills() if include_skills else [],
            memories=memories,
            temporary_memories=temporary_memories,
            knowledge_available="knowledge" not in skips and self._knowledge_available,
            guest_policy=policy,
            memory_scope_available=(
                None
                if "saved_memories" not in skips
                and optional_manager_ready(getattr(self, "_memory", None))
                else False
            ),
            temporary_scope_available=(
                optional_manager_ready(getattr(self, "_temporary_memory", None))
                and _ACTIVE_TURN.get().temporary_scope is not None
            ),
            archive_available=self._archive_reads_available
            and (scope is None or scope.allows_retention),
            archive_session_available=self._archive_session_available,
            function_calls_available=function_calls_available,
            admitted_tool_names=admitted_tool_names,
            skills_via_group=skills_via_group,
            finalizer_only=finalizer_only,
        )
        if (
            scope is not None
            and scope.allows_retention
            and not policy.guest_active
            and (
                memory_enabled(self.subentry.data)
                or self.subentry.data.get(
                    CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY
                )
                != TEMPORARY_MEMORY_OFF
            )
        ):
            _ACTIVE_TURN.set(
                replace(
                    _ACTIVE_TURN.get(),
                    prompt_memories=prompt_memories(
                        scope, effective, memories, temporary_memories
                    ),
                )
            )
        record_prompt_render(effective, render_started)
        _PROMPT_CACHE_CONTEXT.set(prompt_cache_context(effective, self.subentry.data))
        record_system_prompt(self, effective.text, started)
        return effective.text

    async def _async_retrieve_memories(
        self,
        llm_context: llm.LLMContext,
        query: str,
        *,
        runtime_reconciled: bool = False,
    ) -> list[MemoryRecord]:
        """Retrieve live-enabled memory while overlapping temporary retrieval."""
        existing = _ACTIVE_INVOCATION.get().temporary_memory_prefetch
        task = existing
        if task is None and optional_manager_ready(self._temporary_memory):
            task = asyncio.create_task(self._async_load_temporary_memories())
            set_temporary_memory_prefetch(task)
        try:
            if not memory_enabled(self.subentry.data):
                return []
            if not runtime_reconciled:
                sync_memory_embedding_provider(self)
            started = time.monotonic()
            records = await self._async_select_memories(llm_context, query)
            record_memory_retrieval("persistent", started, records)
            return records
        except BaseException:
            if existing is None and task is not None:
                task.cancel()
                with suppress(BaseException):
                    await task
                set_temporary_memory_prefetch(None)
            raise

    async def _async_select_memories(
        self, llm_context: llm.LLMContext, query: str
    ) -> list[MemoryRecord]:
        """Select once, then resolve the same bundle without automatic reranking."""
        if not optional_manager_ready(self._memory):
            return []
        readable_scope_ids = self._current_readable_memory_scope_ids(llm_context)
        if not readable_scope_ids:
            return []
        try:
            retrieve_limit = normalized_agent_integer(
                self.subentry.data,
                CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
                DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
            )
            if retrieve_limit <= 0:
                return []
            active_session = _ACTIVE_TURN.get().memory_session
            if active_session is None or self._continuity is None:
                return await self._async_rank_memories(
                    readable_scope_ids, query, retrieve_limit
                )
            session_key, timeout_minutes = active_session
            references = await self._continuity.async_get_memory_bundle(
                session_key, timeout_minutes
            )
            if references is None:
                selected = await self._async_rank_memories(
                    readable_scope_ids, query, retrieve_limit
                )
                references = await self._continuity.async_set_memory_bundle(
                    session_key,
                    [(memory.user_id, memory.memory_id) for memory in selected],
                    timeout_minutes,
                )
            resolved = await self._memory.async_get_many(references, readable_scope_ids)
            return resolved[:retrieve_limit]
        except Exception:
            _LOGGER.exception("Automatic memory retrieval failed; continuing")
            return []

    async def _async_rank_memories(
        self, readable_scope_ids: list[str], query: str, limit: int
    ) -> list[MemoryRecord]:
        if not query.strip():
            return []
        memories, _ = await self._async_search_memories(
            readable_scope_ids,
            query,
            limit,
            allow_fuzzy_only=False,
            automatic_recall=True,
        )
        return memories

    async def _async_search_memories(
        self,
        readable_scope_ids: list[str],
        query: str,
        limit: int,
        category: str | None = None,
        *,
        offset: int = 0,
        allow_fuzzy_only: bool = True,
        automatic_recall: bool = False,
        ranking: str | None = None,
        revision: MemoryRankingRevision | None = None,
    ) -> tuple[list[MemoryRecord], str]:
        """Search and report the ranking used for subsequent pages."""
        assert self._memory is not None
        if not readable_scope_ids:
            return [], "lexical"
        hybrid = (
            self.subentry.data.get(
                CONF_MEMORY_RETRIEVAL_MODE, DEFAULT_MEMORY_RETRIEVAL_MODE
            )
            == MEMORY_RETRIEVAL_HYBRID
        )
        if hybrid and offset and ranking is None:
            raise ValueError(
                "Continue memory_search with the previous page's ranking, or restart at offset 0"
            )
        query_embedding = (
            await self._memory.async_prepare_hybrid(
                readable_scope_ids,
                query,
                category=category,
                automatic_recall=automatic_recall,
            )
            if hybrid and ranking != "lexical"
            else None
        )
        if ranking == "hybrid" and query_embedding is None:
            raise ValueError(
                "Hybrid ranking is unavailable; restart memory_search at offset 0"
            )
        search_scope: str | list[str] = (
            readable_scope_ids[0]
            if not hybrid and len(readable_scope_ids) == 1
            else readable_scope_ids
        )
        search_options: dict[str, Any] = {}
        if revision is not None and query_embedding is not None:
            search_options["revision"] = revision
        if offset:
            search_options["offset"] = offset
        if not allow_fuzzy_only:
            search_options["allow_fuzzy_only"] = False
        if automatic_recall:
            search_options["automatic_recall"] = True
        memories = await self._memory.async_search(
            search_scope,
            query,
            category,
            limit,
            query_embedding=query_embedding,
            hybrid=query_embedding is not None,
            **search_options,
        )
        return memories, "hybrid" if query_embedding is not None else "lexical"

    async def _async_create_embeddings(
        self, inputs: list[str], *, model: str | None = None
    ) -> EmbeddingBatch:
        """Create embedding vectors without an LLM/classifier retrieval call."""
        selected_model = (
            model
            if model is not None
            else self.subentry.data.get(
                CONF_MEMORY_EMBEDDING_MODEL, DEFAULT_MEMORY_EMBEDDING_MODEL
            )
        )
        endpoint = self._client.embeddings
        usage_manager = self._usage
        provider = (
            getattr(self.entry, "data", {}).get("api_provider", "openai")
            if usage_manager is not None
            else None
        )
        measurements = (
            RequestTokenMeasurements()
            if usage_manager is not None or current_debug_trace() is not None
            else None
        )
        request_error: BaseException | None = None
        debug_attempt = DebugProviderAttempt(purpose="memory_embedding")
        started = time.monotonic()
        try:
            response = await debug_attempt.create(
                endpoint, model=selected_model, input=inputs
            )
            if measurements is not None:
                _capture_provider_usage(measurements, getattr(response, "usage", None))
            entries = getattr(response, "data", None)
            if not isinstance(entries, list) or len(entries) != len(inputs):
                raise ValueError(
                    "embedding response returned the wrong number of entries"
                )
            ordered: dict[int, list[float] | tuple[float, ...]] = {}
            for item in entries:
                index = getattr(item, "index", None)
                if (
                    type(index) is not int
                    or not 0 <= index < len(inputs)
                    or index in ordered
                ):
                    raise ValueError(
                        "embedding response returned an invalid or duplicate index"
                    )
                embedding = getattr(item, "embedding", None)
                if not isinstance(embedding, (list, tuple)):
                    raise ValueError("embedding response returned an invalid vector")
                ordered[index] = embedding
            returned_model = getattr(response, "model", None)
            if returned_model is not None and not isinstance(returned_model, str):
                raise ValueError(
                    "embedding response returned an invalid model identity"
                )
            return EmbeddingBatch(
                clean_embedding_vectors(ordered[index] for index in range(len(inputs))),
                returned_model.strip() or None
                if isinstance(returned_model, str)
                else None,
            )
        except BaseException as err:
            request_error = err
            _capture_provider_usage(measurements, debug_attempt.raw_embedding_usage)
            raise
        finally:
            duration_ms = int((time.monotonic() - started) * 1000)
            request_usage = measurements.reported if measurements is not None else None
            debug_attempt.finish(request_error, measurements=measurements)
            if usage_manager is not None:
                with (
                    suppress(Exception)
                    if isinstance(request_error, asyncio.CancelledError)
                    else nullcontext()
                ):
                    await usage_manager.async_record_request(
                        successful=request_error is None,
                        usage=request_usage,
                        provider=provider or "openai",
                        model=selected_model,
                        api_mode="embeddings",
                        request_stage="embeddings",
                        duration_ms=duration_ms,
                        error_type=type(request_error).__name__
                        if request_error is not None
                        else None,
                    )

    async def _async_revalidate_retrieved_memories(
        self,
        llm_context: llm.LLMContext,
        records: list[MemoryRecord],
    ) -> list[MemoryRecord]:
        """Resolve selected Memory IDs against the current committed generation."""
        if not records or not optional_manager_ready(self._memory):
            return []
        scope_ids = self._current_readable_memory_scope_ids(llm_context)
        if not scope_ids:
            return []
        return await self._memory.async_get_many(
            [(record.user_id, record.memory_id) for record in records],
            scope_ids,
        )

    def _revalidate_temporary_memory_expiry(
        self, records: list[TemporaryMemoryRecord]
    ) -> list[TemporaryMemoryRecord]:
        """Remove prefetched records that expired before prompt construction."""
        if not records:
            return records
        scope_id = _ACTIVE_TURN.get().temporary_scope
        owner = _owner_from_resolved_scope(_ACTIVE_TURN.get().scope)
        if scope_id is None or owner is None:
            return []
        return TemporaryMemory.select_active_snapshot(records, scope_id, owner)

    async def _async_retrieve_temporary_memories(self) -> list[TemporaryMemoryRecord]:
        """Consume one prefetch, checking live capability before exposing records."""
        task = _ACTIVE_INVOCATION.get().temporary_memory_prefetch
        set_temporary_memory_prefetch(None)
        try:
            if (
                self.subentry.data.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
                == TEMPORARY_MEMORY_OFF
                or not optional_manager_ready(self._temporary_memory)
                or _ACTIVE_TURN.get().temporary_scope is None
                or _owner_from_resolved_scope(_ACTIVE_TURN.get().scope) is None
                or not self._effective_guest_policy().temporary_memory
            ):
                if task is not None:
                    task.cancel()
                    # A cancelled child is expected; cancellation of this request is not.
                    await asyncio.gather(task, return_exceptions=True)
                return []
            if task is not None:
                return cast(list[TemporaryMemoryRecord], await task)
            return await self._async_load_temporary_memories()
        except BaseException:
            if task is not None:
                task.cancel()
                with suppress(BaseException):
                    await task
            raise

    async def _async_load_temporary_memories(self) -> list[TemporaryMemoryRecord]:
        """Load active facts under the resolved retained owner, including prefetch."""
        if (
            self.subentry.data.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
            == TEMPORARY_MEMORY_OFF
            or not self._effective_guest_policy().temporary_memory
        ):
            return []
        scope_id = _ACTIVE_TURN.get().temporary_scope
        owner = _owner_from_resolved_scope(_ACTIVE_TURN.get().scope)
        if (
            not optional_manager_ready(self._temporary_memory)
            or scope_id is None
            or owner is None
        ):
            return []
        token = _ACTIVE_OWNER_SCOPE_ID.set(owner)
        started = time.monotonic()
        try:
            try:
                records = await self._temporary_memory.async_active(scope_id)
            except Exception:
                _LOGGER.exception("Temporary-memory retrieval failed; continuing")
                records = []
            record_memory_retrieval("temporary", started, records)
            return records
        finally:
            _ACTIVE_OWNER_SCOPE_ID.reset(token)

    def _get_enabled_skills(self) -> list[Skill]:
        """Advertise only installed Skills reachable by this request's loader."""
        if (
            current_snapshot().require_positive_delay
            or not self._effective_guest_policy().skills
            or not self.skills
        ):
            return []
        manager = self.skill_manager or SkillManager.get_loaded_instance()
        if manager is None:
            return []
        tools = self._get_configured_function_tools()
        groups = _request_function_groups(self, tools)
        with effective_tool_runtime_scope(
            self.subentry.data, tools, manager, groups
        ) as skills:
            return skills

    def _skill_loader_reachable(
        self, admitted: list[dict[str, Any]], admission: FunctionToolAdmission
    ) -> bool:
        from .function_groups import skill_loader_reachable

        return skill_loader_reachable(
            admitted,
            admission,
            lambda: _request_function_groups(
                self, self._get_configured_function_tools()
            ),
            lambda group_id: (
                self._load_function_groups([group_id], admission, preview=True).get(
                    "status"
                )
                == "success"
            ),
        )

    def _get_exposed_entities(self) -> list[dict[str, Any]]:
        started = time.monotonic()
        result = self._filter_guest_entities(get_exposed_entities(self.hass))
        record_exposed_entities(result, started)
        return result

    def _resolve_live_guest_policy(self) -> GuestCapabilityPolicy:
        """Resolve policy from current state without expanding a request policy."""
        try:
            configured = self._get_configured_function_tools()
        except Exception:
            configured = []
        return resolve_guest_policy(
            self.hass, self.subentry.data, self._guest_mode, configured
        )

    def _require_guest_continuity_access(self) -> None:
        admitted = _ACTIVE_GUEST_CONTINUITY_ACCESS.get()
        if admitted is not None and admitted != self._guest_continuity_access(
            self._effective_guest_policy()
        ):
            raise HomeAssistantError(
                "Guest access changed during this request; please start a new turn"
            )

    def _guest_continuity_access(self, policy: GuestCapabilityPolicy) -> object:
        if not policy.guest_active:
            return None
        # Source IDs cover the otherwise unbounded "all sources" policy.
        knowledge = getattr(self, "_knowledge", None)
        options = self.subentry.data
        allowed_sources = (
            knowledge.enabled_source_ids(policy.knowledge_source_ids)
            if policy.knowledge_access
            and options.get(CONF_KNOWLEDGE_ENABLED)
            and optional_manager_ready(knowledge)
            else frozenset()
        )
        activation = getattr(
            getattr(self, "_guest_mode", None), "continuity_activation", None
        )
        return policy, allowed_sources, options.get(CONF_SHARED_MEMORY_MODE), activation

    def _effective_guest_policy(self) -> GuestCapabilityPolicy:
        """Hold request permissions stable while allowing mid-request tightening."""
        request_policy = _ACTIVE_GUEST_POLICY.get()
        if request_policy is not None and can_reuse_request_policy(
            request_policy, getattr(self, "_guest_mode", None)
        ):
            return request_policy
        live_policy = self._resolve_live_guest_policy()
        if request_policy is not None:
            live_policy = request_policy.restricted_by(live_policy)
        if live_policy.guest_active:
            # Pin a mid-request activation so a later trusted disable cannot
            # expand this in-flight request. The next user turn resolves afresh.
            _ACTIVE_GUEST_POLICY.set(live_policy)
            return live_policy
        return request_policy or GuestCapabilityPolicy.unrestricted()

    def _filter_guest_entities(
        self, entities: list[dict[str, Any]], *, control: bool = False
    ) -> list[dict[str, Any]]:
        policy = self._effective_guest_policy()
        if not policy.guest_active:
            return entities
        allows = policy.allows_entity_control if control else policy.allows_entity_read
        return [
            entity
            for entity in entities
            if isinstance(entity.get("entity_id"), str)
            and allows(str(entity["entity_id"]))
        ]

    def _require_current_action_targets(
        self, hass: HomeAssistant, entity_ids: set[str]
    ) -> None:
        """Require each pending native target to remain in the live tool scope."""
        if _read_only_turn(self):
            raise ReadOnlyDenied(READ_ONLY_DENIAL)
        if hass is not self.hass:
            raise HomeAssistantError("Home Assistant action context changed; retry")
        live_entities = self._filter_guest_entities(
            get_exposed_entities(hass, entity_ids), control=True
        )
        live_ids = {
            str(entity["entity_id"])
            for entity in live_entities
            if isinstance(entity.get("entity_id"), str)
        }
        if missing := entity_ids - live_ids:
            entity_id = sorted(missing)[0]
            if hass.states.get(entity_id) is None:
                raise HomeAssistantError(f"Target entity {entity_id} no longer exists")
            policy = self._effective_guest_policy()
            if policy.guest_active and not policy.allows_entity_control(entity_id):
                raise GuestModeDenied(GUEST_MODE_UNAVAILABLE)
            from .ha_permissions import entity_access_error

            raise entity_access_error(hass, missing)

    def _get_function_tools(self) -> list[dict[str, Any]]:
        """Get the effective configured and integration-owned function tools."""
        if "function_tools" in _ACTIVE_TURN.get().request_skips:
            return []
        assembly_started = time.monotonic()
        try:
            configured_tools = catalogue = self._get_configured_function_tools()
            policy = self._effective_guest_policy()
            groups = _request_function_groups(self, configured_tools)
            manager = getattr(self, "skill_manager", None)
            if not isinstance(manager, SkillManager):
                manager = SkillManager.get_loaded_instance()
            session = _ACTIVE_TURN.get().function_group_session
            with effective_tool_runtime_scope(
                self.subentry.data, configured_tools, manager, groups, session=session
            ):
                configured_tools, groups = self._filter_guest_tools_and_groups(
                    configured_tools, groups, policy
                )
                snapshot = current_snapshot()
                assembly = assemble_function_tools(
                    tools_for_available_skills(
                        configured_tools,
                        policy.skills,
                    ),
                    groups,
                    session.loaded_group_ids if session is not None else set(),
                    request_tool_available=(
                        snapshot.delayed_action_tool_available
                        if snapshot.require_positive_delay
                        else None
                    ),
                )
                if self._function_groups_runtime is not None:
                    self._function_groups_runtime.record_request(assembly)
                result = list(assembly.tools)
                result.extend(
                    ExtendedOpenAIAgentEntity._get_integration_function_tools(
                        self, configured_tools, policy, catalogue=catalogue
                    )
                )
                record_tool_assembly(self, result, assembly_started)
                return result
        except (InvalidFunction, FunctionNotFound, AgentConfigError) as e:
            raise e
        except Exception as e:
            log_handled_failure(
                _LOGGER,
                f"Function Tool assembly failed entry={getattr(getattr(self, 'entry', None), 'entry_id', 'unknown')} "
                f"assistant={getattr(self.subentry, 'subentry_id', 'unknown')}",
                e,
            )
            raise FunctionLoadFailed() from e

    def _get_integration_function_tools(
        self,
        configured_tools: list[dict[str, Any]],
        policy: GuestCapabilityPolicy,
        *,
        catalogue: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Assemble the integration tools for the active request and owner."""
        scope = _ACTIVE_TURN.get().scope
        skips = _ACTIVE_TURN.get().request_skips
        result = assemble_integration_function_tools(
            self.subentry.data,
            {
                tool.get("spec", {}).get("name")
                for tool in configured_tools
                if isinstance(tool, dict)
            },
            memory_scope_available=(
                "saved_memories" not in skips
                and optional_manager_ready(getattr(self, "_memory", None))
                and self._current_memory_scope_id() is not None
            ),
            temporary_scope_available=(
                optional_manager_ready(self._temporary_memory)
                and _ACTIVE_TURN.get().temporary_scope is not None
            ),
            knowledge_available="knowledge" not in skips and self._knowledge_available,
            archive_available=self._archive_reads_available
            and (scope is None or scope.allows_retention),
            archive_session_available=self._archive_session_available,
            guest_policy=policy,
            scheduled_action_owner_available=(
                conversation_scheduled_action_owner(self, _ACTIVE_LLM_CONTEXT.get())
                is not None
            ),
        )
        if (
            shortcut_unavailable_reason(
                self.hass,
                self.subentry.data,
                get_active_ha_context(),
                guest_available=getattr(
                    getattr(self, "_guest_mode", None), "authoritative_available", False
                ),
                policy=policy,
                configured_tools=configured_tools,
                catalogue=catalogue if catalogue is not None else configured_tools,
            )
            is None
        ):
            result.append(shortcut_creation_tool())
        return result

    def _get_configured_function_tools(self) -> list[dict[str, Any]]:
        """Return this request's projected tools, or build them for direct callers."""
        request_config = _ACTIVE_FUNCTION_CONFIG.get()
        if request_config is not None:
            return request_config[0]
        return current_snapshot().project(
            self._configured_function_tools_from_data(self.subentry.data)
        )

    def _configured_function_tools_from_data(self, data: Any) -> list[dict[str, Any]]:
        """Parse configured tools from one current or persisted data mapping."""
        return configured_function_tools_from_data(data)

    def _load_function_groups(
        self,
        requested: Any,
        admission: FunctionToolAdmission,
        *,
        preview: bool = False,
        catalogue_only: bool = False,
    ) -> dict[str, Any]:
        """Resolve the loader against the active conversation's current tools."""
        session = _ACTIVE_TURN.get().function_group_session
        if session is None:
            return {
                "status": "error",
                "error": "No active conversation is available for group loading",
            }
        if preview:
            session = replace(session, loaded_group_ids=session.loaded_group_ids.copy())
        configured_tools = catalogue = self._get_configured_function_tools()
        policy = self._effective_guest_policy()
        groups = _request_function_groups(self, configured_tools)
        manager = getattr(self, "skill_manager", None)
        if not isinstance(manager, SkillManager):
            manager = SkillManager.get_loaded_instance()
        with effective_tool_runtime_scope(
            self.subentry.data, configured_tools, manager, groups, session=session
        ):
            configured_tools, groups = self._filter_guest_tools_and_groups(
                configured_tools, groups, policy
            )
            available_tools = tools_for_available_skills(
                configured_tools, policy.skills
            )
            return load_function_groups(
                session,
                requested,
                groups,
                available_tools,
                admission=admission,
                catalogue_only=catalogue_only,
                integration_tools=(
                    ExtendedOpenAIAgentEntity._get_integration_function_tools(
                        self, configured_tools, policy, catalogue=catalogue
                    )
                    if admission.max_tools is not None
                    else None
                ),
            )

    def _preview_function_group_catalogue(
        self, admission: FunctionToolAdmission
    ) -> dict[str, Any] | None:
        catalogue: dict[str, Any] | None = self._load_function_groups(
            None, admission, preview=True, catalogue_only=True
        ).get("catalogue")
        return catalogue

    @staticmethod
    def _reset_loaded_function_groups() -> bool:
        session = _ACTIVE_TURN.get().function_group_session
        if session is None or not session.loaded_group_ids:
            return False
        session.loaded_group_ids.clear()
        return True

    @staticmethod
    def _filter_guest_tools_and_groups(
        configured_tools: list[dict[str, Any]],
        groups: list[dict[str, Any]],
        policy: GuestCapabilityPolicy,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return filter_guest_tools_and_groups(configured_tools, groups, policy)

    async def _execute_function_tool(
        self,
        function_tool: dict[str, Any],
        tool_input: llm.ToolInput,
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> conversation.ToolResultContent:
        """Own tool dispatch, bounded model projection, and attempt diagnostics."""
        trace = current_debug_trace()
        started = time.monotonic()
        successful = False
        handler_returned = False
        debug_reason = None
        content: Any = None
        result_characters = None
        execution = None
        original_result = None
        try:
            record_debug_phase("function_tool_execution")
            from .execution_outcomes import execution_attempt

            # A provider response may arrive after HA exposure changes. Native
            # actions must use the current Assist-visible set at dispatch.
            if function_tool.get("function", {}).get("type") == "native" and isinstance(
                getattr(self, "hass", None), HomeAssistant
            ):
                exposed_entities = self._get_exposed_entities()
            from .skill_runtime_availability import selected_skill_scope

            with (
                selected_skill_scope(
                    getattr(getattr(self, "subentry", None), "data", {})
                ),
                execution_attempt(self, tool_input, function_tool) as execution,
                collect_history_reads() as history_reads,
            ):
                content = await self._async_dispatch_function_tool(
                    function_tool, tool_input, llm_context, exposed_entities
                )
                original_result = content
                handler_returned = True
            from .model_tool_results import (
                local_results_requested,
                project_tool_result_with_size,
            )

            if not local_results_requested():
                if history_reads:
                    content, result_characters = await project_tool_result_with_size(
                        content, prepare_wire=True
                    )
                    payload = tool_result_data(content)
                    if not isinstance(payload, ToolResultPayload):
                        raise HomeAssistantError(
                            "Could not verify history result scope"
                        )
                    payload.history_entities = frozenset(history_reads)
                else:
                    content, result_characters = await project_tool_result_with_size(
                        content
                    )
            successful = True
            return cast(conversation.ToolResultContent, content)
        except BaseException as err:
            if handler_returned:
                debug_reason = (
                    "result_preparation_cancelled"
                    if isinstance(err, asyncio.CancelledError)
                    else "result_preparation_failed"
                )
            raise
        finally:
            if trace is not None:
                with debug_capture(trace):
                    record_tool_execution(
                        trace,
                        function_tool,
                        tool_input,
                        started,
                        successful,
                        original_result,
                        result_characters=result_characters,
                        execution=execution,
                        handler_returned=handler_returned,
                        reason=debug_reason,
                    )

    def _assert_no_aba_configuration(self) -> None:
        """Reject a request whose HA config mapping left and returned to A."""
        started_with = _ACTIVE_REQUEST_CONFIG_DATA.get()
        if started_with is None:
            return
        current = self.subentry.data
        if current is not started_with and current == started_with:
            raise HomeAssistantError(
                "Agent configuration changed during this request; please retry"
            )

    async def _async_dispatch_function_tool(
        self,
        function_tool: dict[str, Any],
        tool_input: llm.ToolInput,
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> conversation.ToolResultContent:
        """Execute an integration-owned tool or a configured tool."""
        if _read_only_turn(self) and not read_only_tool(function_tool):
            raise ReadOnlyDenied(READ_ONLY_DENIAL)
        check_aba = getattr(self, "_assert_no_aba_configuration", None)
        if callable(check_aba):
            check_aba()
        function_type = function_tool.get("function", {}).get("type")
        policy = self._effective_guest_policy()
        if function_type == SHORTCUT_TOOL_TYPE:
            args = tool_input.tool_args
            try:
                if not isinstance(args, Mapping) or args.keys() != {
                    "phrase",
                    "actions",
                }:
                    raise HomeAssistantError(
                        "Provide the literal phrase and its concrete actions"
                    )
                shortcut_result = await async_create_simple_request_rule(
                    self.hass,
                    self.entry.entry_id,
                    self.subentry.subentry_id,
                    context=get_active_ha_context(),
                    phrase=args["phrase"],
                    actions=args["actions"],
                    live_guest_policy=self._effective_guest_policy,
                )
            except (HomeAssistantError, ValueError) as err:
                shortcut_result = {"status": "not_saved", "description": str(err)}
            return make_tool_result_content(
                agent_id=self.entity_id,
                tool_call_id=tool_input.id,
                tool_name=tool_input.tool_name,
                tool_result={"result": dict(shortcut_result)},
            )
        if function_type == "ha_llm" and policy.guest_active:
            return self._tool_result(tool_input, guest_mode_denial_result())
        if function_type == SCHEDULED_ACTION_TOOL_TYPE:
            result = await async_execute_scheduled_action_tool(
                self,
                conversation_scheduled_action_owner(self, _ACTIVE_LLM_CONTEXT.get()),
                function_tool["function"]["operation"],
                tool_input.tool_args,
            )
            return self._tool_result(tool_input, result)
        if function_type == "guest_mode":
            try:
                result = await self._async_execute_guest_mode_tool(tool_input.tool_args)
            except (RuntimeError, ValueError) as err:
                result = {"status": "error", "error": str(err)}
            return self._tool_result(tool_input, result)
        if function_type not in {
            "memory",
            "temporary_memory",
            "knowledge",
            "archive",
            "conversation_lifecycle",
        }:
            tool_name = function_tool.get("spec", {}).get("name")
            try:
                request_config = _ACTIVE_FUNCTION_CONFIG.get()
                if request_config is not None and request_config[1] is not None:
                    live_data = current_configuration_data(self)
                    live_tools = self._configured_function_tools_from_data(live_data)
                    live_groups = validate_function_groups(
                        live_data.get(
                            CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)
                        ),
                        live_tools,
                        options=live_data,
                    )

                    def owning_group(groups: list[dict[str, Any]]) -> Any:
                        return next(
                            (
                                group
                                for group in groups
                                if tool_name in group["functions"]
                            ),
                            None,
                        )

                    if _function_group_execution_signature(
                        owning_group(request_config[1])
                    ) != _function_group_execution_signature(owning_group(live_groups)):
                        raise FunctionNotFound(str(tool_name))
                resolved_tool = latest_function_tool_for_execution(self, function_tool)
            except FunctionNotFound:
                if policy.guest_active:
                    return self._tool_result(
                        tool_input,
                        guest_mode_denial_result(),
                    )
                raise
            guest_entities = exposed_entities
            # Explicit functions can still need Assist exposure at execution.
            # Native calls already refresh this above, Guest Mode narrows it below.
            if (
                not policy.guest_active
                and function_type != "native"
                and "exposed_states" in _ACTIVE_TURN.get().request_skips
            ):
                guest_entities = self._get_exposed_entities()
            if policy.guest_active:
                latest_entry = self.hass.config_entries.async_get_entry(
                    self.entry.entry_id
                )
                latest_subentry = (
                    latest_entry.subentries.get(self.subentry.subentry_id)
                    if latest_entry is not None
                    else None
                )
                latest_data = (
                    latest_subentry.data
                    if latest_subentry is not None
                    else self.subentry.data
                )
                current_configured = self._configured_function_tools_from_data(
                    latest_data
                )
                current_tool = next(
                    (
                        tool
                        for tool in current_configured
                        if tool.get("spec", {}).get("name") == tool_name
                    ),
                    None,
                )
                if current_tool is None:
                    return self._tool_result(tool_input, guest_mode_denial_result())
                if (
                    (
                        policy.legacy_function_flags
                        and current_tool.get("guest_allowed") is not True
                    )
                    or not policy.allows_configured_tool(str(tool_name))
                    or self._is_guest_unscopable_tool(current_tool)
                ):
                    return self._tool_result(tool_input, guest_mode_denial_result())
                current_groups = validate_function_groups(
                    latest_data.get(
                        CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)
                    ),
                    current_configured,
                    options=latest_data,
                )
                allowed_tools, _allowed_groups = self._filter_guest_tools_and_groups(
                    current_configured, current_groups, policy
                )
                if str(tool_name) not in {
                    tool["spec"]["name"] for tool in allowed_tools
                }:
                    return self._tool_result(tool_input, guest_mode_denial_result())
                control = self._is_control_tool(current_tool)
                if control and contains_indirect_service_call(
                    tool_input.tool_args, self.hass
                ):
                    return self._tool_result(tool_input, guest_mode_denial_result())
                if control and contains_indirect_service_call(
                    current_tool.get("function", {}), self.hass
                ):
                    return self._tool_result(tool_input, guest_mode_denial_result())
                if not self._guest_arguments_allowed_runtime(
                    tool_input.tool_args, policy, control=control
                ):
                    return self._tool_result(tool_input, guest_mode_denial_result())
                if control and not self._guest_arguments_allowed_runtime(
                    current_tool.get("function", {}), policy, control=True
                ):
                    return self._tool_result(tool_input, guest_mode_denial_result())
                guest_entities = self._filter_guest_entities(
                    get_exposed_entities(self.hass), control=control
                )
            try:
                with (
                    ha_actions.action_target_revalidation(
                        self._require_current_action_targets
                    ),
                    native_read_scope(self._get_exposed_entities),
                    broadcast_guest_scope(
                        lambda: self._effective_guest_policy().guest_active
                    ),
                ):
                    return await super()._execute_function_tool(
                        resolved_tool, tool_input, llm_context, guest_entities
                    )
            except EffectOutcomeUnknown:
                raise
            except Exception:
                if policy.guest_active:
                    _LOGGER.warning("Guest-permitted tool execution failed")
                    from .function_execution import function_execution_errors_propagate
                    from .function_tool_recovery import (
                        strict_execution_failures_enabled,
                    )

                    if (
                        strict_execution_failures_enabled()
                        or function_execution_errors_propagate()
                    ):
                        # Keep the terminal execution boundary without exposing
                        # private backend details or the original exception chain.
                        raise HomeAssistantError(
                            "Guest-permitted tool execution failed"
                        ) from None
                    return self._tool_result(
                        tool_input,
                        execution_failure_result(),
                    )
                raise

        # A claimed job must have gone through configured Function dispatch above.
        live_context = require_live_tool_context(llm_context)
        try:
            if policy.guest_active and not self._guest_integration_allowed(
                function_type, function_tool.get("function", {}).get("operation", "")
            ):
                raise RuntimeError(GUEST_MODE_UNAVAILABLE)
            if function_type == "conversation_lifecycle":
                result = self._execute_conversation_lifecycle_tool(
                    function_tool["function"]["operation"]
                )
            elif function_type == "archive":
                result = await self._async_execute_archive_tool(
                    function_tool["function"]["operation"], tool_input.tool_args
                )
            elif function_type == "knowledge":
                result = await self._async_execute_knowledge_tool(
                    function_tool["function"]["operation"], tool_input.tool_args
                )
            elif function_type == "memory":
                result = await self._async_execute_memory_tool(
                    function_tool["function"]["operation"],
                    tool_input.tool_args,
                    live_context,
                )
            else:
                result = await self._async_execute_temporary_memory_tool(
                    function_tool["function"]["operation"], tool_input.tool_args
                )
        except Exception as err:
            memory_tool = function_type in {"memory", "temporary_memory"}
            if (
                memory_tool
                and should_report_uncertain_effects()
                and (failure := mutation_failure(err)) is not None
                and failure.outcome == "uncertain"
            ):
                log_handled_failure(_LOGGER, "Memory write acknowledgement failed", err)
                raise EffectOutcomeUnknown() from None
            if isinstance(err, (RuntimeError, ValueError)):
                result = {"status": "error", "error": str(err)}
            elif memory_tool:
                _LOGGER.exception("Memory tool failed")
                result = {
                    "status": "unavailable",
                    "error": "Memory is temporarily unavailable",
                }
            elif function_type == "archive":
                _LOGGER.exception("Conversation Archive tool failed")
                result = {
                    "status": "unavailable",
                    "error": "Conversation Archive is temporarily unavailable",
                }
            else:
                _LOGGER.exception("Knowledge Library tool failed")
                result = {
                    "status": "unavailable",
                    "error": "Knowledge Library is temporarily unavailable",
                }

        return self._tool_result(tool_input, result)

    def _tool_result(
        self, tool_input: llm.ToolInput, result: dict[str, Any]
    ) -> conversation.ToolResultContent:
        # Only integration-owned outcomes use this helper. Configured Function
        # return values remain business data, regardless of their field names.
        failed = result.get("status") in {"error", "denied", "unavailable"}
        if function_execution_errors_propagate():
            if (
                result.get("status") == "denied"
                and result.get("reason") == "guest_mode"
            ):
                raise GuestModeDenied(GUEST_MODE_UNAVAILABLE)
            if failed:
                raise HomeAssistantError(EXECUTION_FAILED)
        from .model_tool_results import OwnedJSONPayload, local_results_requested

        return make_tool_result_content(
            agent_id=self.entity_id,
            tool_call_id=tool_input.id,
            tool_name=tool_input.tool_name,
            tool_result={"result": ExecutionFailure(result) if failed else result}
            if local_results_requested()
            else OwnedJSONPayload(result),
        )

    def _execute_conversation_lifecycle_tool(self, operation: str) -> dict[str, Any]:
        """Schedule a lifecycle change for the exact active conversation."""
        if operation != "start_fresh":
            raise ValueError("unknown conversation lifecycle operation")
        state_session = _ACTIVE_TURN.get().function_group_session
        memory_session = _ACTIVE_TURN.get().memory_session
        request_fresh_conversation(
            state_session.session_key if state_session is not None else None,
            memory_session[0] if memory_session is not None else None,
        )
        return {
            "status": "scheduled",
            "message": "The next Assist request will start with fresh conversation context.",
        }

    async def _async_execute_guest_mode_tool(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if (
            self._guest_mode is None
            or self.subentry.data.get(
                CONF_GUEST_MODE_ENABLED, DEFAULT_PERSISTED_GUEST_MODE_ENABLED
            )
            is not True
        ):
            raise RuntimeError("Guest Mode is unavailable")
        validate_guest_activation_arguments(arguments)
        return await self._guest_mode.async_restrict(**arguments)

    def _guest_integration_allowed(self, function_type: str, operation: str) -> bool:
        policy = self._effective_guest_policy()
        if function_type == "conversation_lifecycle":
            return operation == "start_fresh"
        if function_type == "memory":
            return (
                policy.shared_memory_read
                if operation in {"search", "list"}
                else policy.shared_memory_write
            )
        if function_type == "knowledge":
            return policy.knowledge_access
        if function_type == "archive":
            return policy.archive_access
        if function_type == "temporary_memory":
            return policy.temporary_memory
        return False

    @staticmethod
    def _is_control_tool(tool: Mapping[str, Any]) -> bool:
        return classify_tool(tool) == FunctionSecurity.CONTROL

    @staticmethod
    def _is_guest_unscopable_tool(tool: Mapping[str, Any]) -> bool:
        """Deny configured operations that cannot be entity-scoped reliably."""
        return classify_tool(tool) > FunctionSecurity.CONTROL

    @staticmethod
    def _guest_arguments_allowed(
        value: Any, policy: GuestCapabilityPolicy, *, control: bool
    ) -> bool:
        """Fail closed for explicit entity and broad target selectors."""
        allows = policy.allows_entity_control if control else policy.allows_entity_read

        def inspect(item: Any, key: str | None = None) -> bool:
            if isinstance(item, Mapping):
                for child_key, child in item.items():
                    normalized = str(child_key).lower()
                    if normalized in {"area_id", "area_ids", "device_id", "device_ids"}:
                        return False
                    if not inspect(child, normalized):
                        return False
                return True
            if isinstance(item, list):
                return all(inspect(child, key) for child in item)
            if key in {"entity_id", "entity_ids", "statistic_id", "statistic_ids"}:
                values = (
                    [part.strip() for part in item.split(",")]
                    if isinstance(item, str)
                    else []
                )
                return bool(values) and all(allows(entity_id) for entity_id in values)
            return True

        return inspect(value)

    def _guest_arguments_allowed_runtime(
        self, value: Any, policy: GuestCapabilityPolicy, *, control: bool
    ) -> bool:
        """Resolve broad HA selectors and require every matched entity to pass."""
        return guest_arguments_allowed_runtime(
            self.hass, value, policy, control=control
        )

    def _provider_tool_allowed(self, tool_type: str) -> bool:
        policy = self._effective_guest_policy()
        return not _read_only_turn(self) and (
            tool_type != "web_search" or policy.web_search
        )

    @property
    def _knowledge_available(self) -> bool:
        """Return whether an enabled, populated library is ready."""
        policy = self._effective_guest_policy()
        return bool(
            policy.knowledge_access
            and self.subentry.data.get(CONF_KNOWLEDGE_ENABLED, False)
            and optional_manager_ready(self._knowledge)
            and (
                self._knowledge.source_count > 0
                if policy.knowledge_source_ids is None
                else self._knowledge.has_enabled_sources(policy.knowledge_source_ids)
            )
        )

    async def _async_execute_knowledge_tool(
        self, operation: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a read-only Knowledge Library operation."""
        query = (
            _require_nonblank_query(
                arguments, max_length=MAX_KNOWLEDGE_QUERY_CHARACTERS
            )
            if operation == "search"
            else None
        )
        policy = self._effective_guest_policy()
        if (
            not policy.knowledge_access
            or not self.subentry.data.get(CONF_KNOWLEDGE_ENABLED, False)
            or not optional_manager_ready(self._knowledge)
        ):
            raise RuntimeError("Knowledge Library is unavailable")
        if query is not None:
            source_ids = arguments.get("source_ids")
            limit = arguments.get("limit", 5)
            if source_ids is not None:
                if not isinstance(source_ids, list):
                    raise ValueError("source_ids has an invalid type. Supply an array.")
                if len(source_ids) > MAX_SOURCES_PER_AGENT:
                    raise ValueError(
                        f"source_ids must contain at most {MAX_SOURCES_PER_AGENT} items"
                    )
                for source_id in source_ids:
                    validate_source_id(source_id, allow_empty=True)
            if not isinstance(limit, int) or isinstance(limit, bool):
                raise ValueError("limit has an invalid type. Supply an integer.")
            # At the model-tool boundary an empty optional selection means no
            # requested filter. Library/policy empty sets still mean deny-all.
            if source_ids == []:
                source_ids = None
            allowed_ids, ignored_ids = self._knowledge.resolve_source_filter(source_ids)
            policy_ids = policy.knowledge_source_ids
            if policy_ids is not None:
                valid_policy_ids, _private_ignored = (
                    self._knowledge.resolve_source_filter(list(policy_ids))
                )
                requested = (
                    valid_policy_ids
                    if allowed_ids is None
                    else allowed_ids & (valid_policy_ids or set())
                )
                allowed_ids = set(requested or ())
                # Never reveal whether a supplied ID exists but is forbidden.
                ignored_ids = []
                if not allowed_ids:
                    return {
                        "results": [],
                        "source_filter": {
                            "applied_source_ids": [],
                            "ignored_source_ids": [],
                            "fell_back_to_all_sources": False,
                        },
                    }
            offset = arguments.get("offset", 0)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ValueError("offset must be a nonnegative integer")
            limit = max(1, min(limit, 10))
            results = await self._knowledge.async_search(
                query,
                sorted(allowed_ids) if allowed_ids is not None else None,
                limit,
                lookahead=True,
                **({"offset": offset} if offset else {}),
            )
            results = await KnowledgeLibrary.async_revalidate_search_results(
                self._knowledge, results
            )
            filter_requested = bool(source_ids)
            page = knowledge_search_payload(
                {
                    "results": [
                        search_result_as_dict(result) for result in results[:limit]
                    ],
                    "offset": offset,
                    "has_more": len(results) > limit,
                    "source_filter": {
                        "applied_source_ids": sorted(allowed_ids or []),
                        "ignored_source_ids": ignored_ids,
                        "fell_back_to_all_sources": filter_requested
                        and allowed_ids is None,
                    },
                },
                filter_requested=filter_requested,
                policy_filter_applied=policy_ids is not None,
            )
            return bounded_record_page(page, "results")
        if operation == "list":
            query = arguments.get("query")
            limit = arguments.get("limit", 20)
            offset = arguments.get("offset", 0)
            if (
                (query is not None and not isinstance(query, str))
                or not isinstance(limit, int)
                or isinstance(limit, bool)
                or not isinstance(offset, int)
                or isinstance(offset, bool)
            ):
                raise ValueError("query, limit, or offset has an invalid type")
            if query is not None and len(query) > MAX_KNOWLEDGE_QUERY_CHARACTERS:
                raise ValueError(
                    f"query must be at most {MAX_KNOWLEDGE_QUERY_CHARACTERS} characters"
                )
            page = await self._knowledge.async_catalog(
                query,
                limit,
                offset,
                policy.knowledge_source_ids,
            )
            return omit_null_paging_cursor(
                bounded_record_page(page, "sources"), "next_offset"
            )
        if operation == "get":
            source_id = arguments.get("source_id")
            start = arguments.get("start_character", 0)
            maximum = arguments.get("max_characters", 6_000)
            if (
                not isinstance(source_id, str)
                or not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(maximum, int)
                or isinstance(maximum, bool)
            ):
                raise ValueError(
                    "source_id, start_character, or max_characters has an invalid type"
                )
            source_id = validate_source_id(source_id)
            allowed_sources = policy.knowledge_source_ids
            if allowed_sources is not None and source_id not in allowed_sources:
                raise RuntimeError(GUEST_MODE_UNAVAILABLE)
            return omit_null_paging_cursor(
                await self._knowledge.async_get_section(source_id, start, maximum),
                "next_start_character",
            )
        raise ValueError("unknown knowledge operation")

    async def _async_execute_memory_tool(
        self,
        operation: str,
        arguments: dict[str, Any],
        llm_context: llm.LLMContext | None,
    ) -> dict[str, Any]:
        """Execute a scoped persistent-memory operation."""
        arguments = normalise_memory_tool_arguments(
            arguments, MEMORY_OPTIONAL_ARGUMENTS.get(operation, frozenset())
        )
        if operation == "search":
            _require_nonblank_query(
                arguments, max_length=MAX_MEMORY_SEARCH_QUERY_CHARACTERS
            )
        if not memory_enabled(self.subentry.data):
            raise RuntimeError("persistent memory is disabled")
        if not optional_manager_ready(self._memory):
            raise RuntimeError("persistent memory is unavailable")
        readable_scope_ids = self._current_readable_memory_scope_ids(llm_context)
        if operation in {"search", "list"} and not readable_scope_ids:
            raise RuntimeError("persistent memory is disabled for this data scope")

        if operation in {"add", "upsert"}:
            source = arguments.get("source")
            content = arguments.get("content")
            category = arguments.get("category")
            if (
                not isinstance(content, str)
                or not isinstance(category, str)
                or not isinstance(source, str)
            ):
                raise ValueError("content, category, and source must be strings")
            write_scope_id = self._current_write_memory_scope_id(
                arguments.get("scope"),
                llm_context,
                intent=arguments.get("intent", "automatic"),
            )
            metadata = {
                name: arguments[name]
                for name in ("subject", "key", "valid_from")
                if name in arguments
            }
            result = await self._memory.async_propose(
                write_scope_id, content, category, source, **metadata
            )
            # Write permission does not grant access to existing candidate records,
            # including duplicate/conflict metadata returned by the memory store.
            if write_scope_id not in readable_scope_ids:
                return {"status": result["status"]}
            return _compact_memory_result(
                result,
                scope="household"
                if write_scope_id == SHARED_HOUSEHOLD_SCOPE_ID
                else "personal",
            )
        if operation == "search":
            query = arguments.get("query")
            category = arguments.get("category")
            limit = arguments.get("limit", 5)
            if (
                not isinstance(query, str)
                or (category is not None and not isinstance(category, str))
                or not isinstance(limit, int)
                or isinstance(limit, bool)
            ):
                raise ValueError("query, category, or limit has an invalid type")
            requested_scope = arguments.get("scope")
            search_scopes = self._filter_read_scopes(
                readable_scope_ids, requested_scope
            )
            offset = arguments.get("offset", 0)
            if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                raise ValueError("offset must be a nonnegative integer")
            ranking = arguments.get("ranking")
            if ranking is not None and ranking not in ("lexical", "hybrid"):
                raise ValueError("ranking must be lexical or hybrid")
            ranking_revision = arguments.get("ranking_revision")
            if ranking_revision is not None and (
                not isinstance(ranking_revision, str)
                or len(ranking_revision) != 64
                or ranking != "hybrid"
            ):
                raise ValueError("Invalid Hybrid Memory ranking revision")
            if offset and ranking == "hybrid" and ranking_revision is None:
                raise ValueError(
                    "Continue Hybrid Memory search with its ranking_revision or restart at offset 0"
                )
            revision = MemoryRankingRevision(expected=ranking_revision)
            limit = max(1, min(limit, 50))
            search_options: dict[str, Any] = (
                {"revision": revision}
                if self.subentry.data.get(
                    CONF_MEMORY_RETRIEVAL_MODE, DEFAULT_MEMORY_RETRIEVAL_MODE
                )
                == MEMORY_RETRIEVAL_HYBRID
                else {}
            )
            memories, ranking = await self._async_search_memories(
                search_scopes,
                query,
                limit + 1,
                category,
                offset=offset,
                ranking=ranking,
                **search_options,
            )
            page = bounded_record_page(
                {
                    "memories": [
                        model_memory_as_dict(memory, include_scope=True)
                        for memory in memories[:limit]
                    ],
                    "offset": offset,
                    "ranking": ranking,
                    "has_more": len(memories) > limit,
                },
                "memories",
            )
            if not page["has_more"]:
                page.pop("ranking")
            elif revision.actual is not None:
                page["ranking_revision"] = revision.actual
            return page
        if operation == "list":
            category = arguments.get("category")
            limit = arguments.get("limit", 50)
            offset = arguments.get("offset", 0)
            if (
                (category is not None and not isinstance(category, str))
                or not isinstance(limit, int)
                or isinstance(limit, bool)
                or not isinstance(offset, int)
                or isinstance(offset, bool)
            ):
                raise ValueError("category, limit, or offset has an invalid type")
            list_scopes = self._filter_read_scopes(
                readable_scope_ids, arguments.get("scope")
            )
            memories, has_more = await self._memory.async_list_page(
                list_scopes, category, limit, offset
            )
            page = {
                "memories": [
                    model_memory_as_dict(memory, include_scope=True)
                    for memory in memories
                ],
                "offset": max(0, offset),
                "has_more": has_more,
            }
            return omit_null_paging_cursor(
                bounded_record_page(page, "memories"), "next_offset"
            )
        if operation == "update":
            memory_id = arguments.get("memory_id")
            expected_revision = arguments.get("expected_revision")
            content = arguments.get("content")
            category = arguments.get("category")
            metadata = {
                key: arguments[key]
                for key in ("subject", "key", "valid_from")
                if arguments.get(key) is not None
            }
            clear_fields = arguments.get("clear_fields")
            if clear_fields is not None and (
                not isinstance(clear_fields, list)
                or not all(isinstance(field, str) for field in clear_fields)
            ):
                raise ValueError("clear_fields must be a list of metadata field names")
            if (
                not isinstance(memory_id, str)
                or not isinstance(expected_revision, str)
                or (content is not None and not isinstance(content, str))
                or (category is not None and not isinstance(category, str))
                or (
                    content is None
                    and category is None
                    and not metadata
                    and not clear_fields
                )
            ):
                raise ValueError("memory_id and at least one valid update are required")
            requested = arguments.get("intent", "automatic") == "user_request"
            source = arguments.get("source")
            if source is not None and source not in ("explicit", "implicit"):
                raise ValueError("source must be explicit or implicit")
            write_scope_id = self._current_write_memory_scope_id(
                await self._async_memory_mutation_scope(
                    arguments.get("scope"), [memory_id], readable_scope_ids
                ),
                llm_context,
                intent=arguments.get("intent", "automatic"),
            )
            memory = await self._memory.async_update(
                write_scope_id,
                memory_id,
                content,
                category,
                **metadata,
                clear_fields=clear_fields,
                expected_revision=expected_revision,
                # Admission above permits requested edits or Automatic corrections,
                # including explicit facts; the store still preserves provenance.
                allow_explicit_edit=requested
                or automatic_memory_enabled(self.subentry.data),
                model_origin=True,
            )
            if write_scope_id not in readable_scope_ids:
                return {"status": "updated"}
            return {
                "status": "updated",
                "memory": model_memory_as_dict(memory, include_scope=True),
            }
        if operation == "delete":
            targets = arguments.get("targets")
            if (
                not isinstance(targets, list)
                or not targets
                or len(targets) > 50
                or not all(
                    isinstance(target, dict)
                    and set(target) == {"memory_id", "expected_revision"}
                    and isinstance(target["memory_id"], str)
                    and isinstance(target["expected_revision"], str)
                    for target in targets
                )
            ):
                raise ValueError(
                    "deletion requires exact IDs and revisions for every target"
                )
            ids = [target["memory_id"] for target in targets]
            if len(set(ids)) != len(ids):
                raise ValueError("deletion targets must be unique")
            if "memory_ids" in arguments:
                # Old generated tool calls never bypass the revision gate.
                raise ValueError("legacy memory_ids cannot authorize model deletion")
            requested = arguments.get("intent", "automatic") == "user_request"
            write_scope_id = self._current_write_memory_scope_id(
                await self._async_memory_mutation_scope(
                    arguments.get("scope"), ids, readable_scope_ids
                ),
                llm_context,
                intent=arguments.get("intent", "automatic"),
            )
            deleted = await self._memory.async_delete(
                write_scope_id,
                ids,
                expected_revisions={
                    target["memory_id"]: target["expected_revision"]
                    for target in targets
                },
                allow_explicit_delete=requested
                or automatic_memory_enabled(self.subentry.data),
            )
            return {"status": "deleted", "deleted": deleted}
        raise ValueError("unknown memory operation")

    async def _async_memory_mutation_scope(
        self, selector: Any, ids: list[str], readable_scope_ids: list[str]
    ) -> Any:
        """Infer scope from exact readable targets; leave admission to the writer."""
        if len(readable_scope_ids) < 2 or (selector is not None and len(ids) == 1):
            return selector
        assert self._memory is not None
        records = await self._memory.async_get_many(
            [
                (scope_id, memory_id)
                for scope_id in readable_scope_ids
                for memory_id in ids
            ],
            readable_scope_ids,
        )
        owners = {record.user_id for record in records}
        if len(owners) > 1:
            raise ValueError(
                "Use separate scope-specific calls to delete personal and household memories"
            )
        if selector is not None:
            return selector
        if len(records) != len(ids):
            raise ValueError("memory not found or changed; search again")
        return "household" if SHARED_HOUSEHOLD_SCOPE_ID in owners else "personal"

    def _current_memory_scope_id(
        self, llm_context: llm.LLMContext | None = None
    ) -> str | None:
        """Use the session-stable resolver for all memory operations."""
        scope = _ACTIVE_TURN.get().scope
        if scope is None:
            # Compatibility for direct service/test invocations outside the
            # conversation lifecycle. Live conversations always set a resolved
            # scope before tools are assembled.
            return memory_user_id(llm_context)
        if (
            scope.scope_type == "shared"
            and self.subentry.data.get(
                CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE
            )
            == SHARED_MEMORY_DISABLED
        ):
            return None
        return memory_scope_id(scope)

    def _personal_memory_scope_id(
        self, llm_context: llm.LLMContext | None = None
    ) -> str | None:
        scope = _ACTIVE_TURN.get().scope
        if scope is not None:
            return scope.user_id if scope.scope_type == "user" else None
        fallback = memory_user_id(llm_context)
        return fallback if fallback != "__anonymous__" else None

    def _current_readable_memory_scope_ids(
        self, llm_context: llm.LLMContext | None = None
    ) -> list[str]:
        """Compose personal and enabled household scopes without crossing users."""
        scope = _ACTIVE_TURN.get().scope
        if scope is not None and not scope.allows_retention:
            return []
        policy = self._effective_guest_policy()
        if policy.guest_active:
            return (
                [SHARED_HOUSEHOLD_SCOPE_ID]
                if policy.shared_memory_read
                and self.subentry.data.get(
                    CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE
                )
                != SHARED_MEMORY_DISABLED
                else []
            )
        scope = _ACTIVE_TURN.get().scope
        shared_enabled = (
            self.subentry.data.get(CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE)
            != SHARED_MEMORY_DISABLED
        )
        if scope is None:
            fallback = memory_user_id(llm_context)
            return [fallback] if fallback else []
        if scope.scope_type == "user" and scope.user_id:
            result = [scope.user_id]
            if shared_enabled:
                result.append(SHARED_HOUSEHOLD_SCOPE_ID)
            return result
        if scope.scope_type == "shared" and shared_enabled:
            return [SHARED_HOUSEHOLD_SCOPE_ID]
        return []

    @staticmethod
    def _filter_read_scopes(readable_scope_ids: list[str], selector: Any) -> list[str]:
        if selector is None:
            return readable_scope_ids
        if selector not in {"personal", "household"}:
            raise ValueError("scope must be personal or household")
        if selector == "household":
            return [
                scope_id
                for scope_id in readable_scope_ids
                if scope_id == SHARED_HOUSEHOLD_SCOPE_ID
            ]
        return [
            scope_id
            for scope_id in readable_scope_ids
            if scope_id != SHARED_HOUSEHOLD_SCOPE_ID
        ]

    def _current_write_memory_scope_id(
        self,
        selector: Any,
        llm_context: llm.LLMContext | None,
        *,
        intent: Any,
    ) -> str:
        """Resolve a deliberate write target; never infer another user's owner."""
        # Intent is the conversation LLM's semantic decision, not independent
        # evidence of consent. Enforce only objective mode/scope permissions here.
        # Legacy calls default to automatic at the dispatcher, never to requested.
        if intent not in ("automatic", "user_request"):
            raise ValueError("intent must be automatic or user_request")
        requested = intent == "user_request"
        policy = self._effective_guest_policy()
        if policy.guest_active:
            if not policy.shared_memory_write:
                raise RuntimeError(GUEST_MODE_UNAVAILABLE)
            if selector not in {None, "household"}:
                raise RuntimeError(GUEST_MODE_UNAVAILABLE)
            selector = "household"
        if selector is not None and selector not in {"personal", "household"}:
            raise ValueError("scope must be personal or household")
        scope = _ACTIVE_TURN.get().scope
        if scope is None:
            if selector == "household":
                raise ValueError("household scope requires a resolved conversation")
            if not requested and not automatic_memory_enabled(self.subentry.data):
                raise ValueError("automatic memory mutations are disabled")
            return memory_user_id(llm_context)
        if scope.scope_type == "shared":
            if selector == "personal":
                raise ValueError(
                    "shared household conversations cannot write personal memory"
                )
            target = SHARED_HOUSEHOLD_SCOPE_ID
        elif scope.scope_type == "user" and scope.user_id:
            target = (
                SHARED_HOUSEHOLD_SCOPE_ID if selector == "household" else scope.user_id
            )
        else:
            raise RuntimeError("persistent memory is disabled for this data scope")
        if target == SHARED_HOUSEHOLD_SCOPE_ID:
            shared_mode = self.subentry.data.get(
                CONF_SHARED_MEMORY_MODE, DEFAULT_SHARED_MEMORY_MODE
            )
            if shared_mode == SHARED_MEMORY_DISABLED:
                raise ValueError("shared household memory is disabled")
            if not requested:
                if shared_mode != SHARED_MEMORY_AUTOMATIC:
                    raise ValueError("automatic shared memory mutations are disabled")
                if scope.scope_type != "shared":
                    raise ValueError(
                        "personal-to-household writes require a user request"
                    )
        if not requested and not automatic_memory_enabled(self.subentry.data):
            raise ValueError("automatic memory mutations are disabled")
        return target

    async def _async_execute_temporary_memory_tool(
        self, operation: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a narrow operation within the request-derived scope."""
        arguments = normalise_memory_tool_arguments(
            arguments, TEMPORARY_MEMORY_OPTIONAL_ARGUMENTS.get(operation, frozenset())
        )
        owner = (
            _owner_from_resolved_scope(_ACTIVE_TURN.get().scope)
            if _ACTIVE_TURN.get().temporary_scope is not None
            else None
        )
        if owner is None:
            raise RuntimeError(
                "temporary memory is unavailable for this retained-data scope"
            )
        if (
            self.subentry.data.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
            == TEMPORARY_MEMORY_OFF
        ):
            raise RuntimeError("temporary memory is disabled")
        token = _ACTIVE_OWNER_SCOPE_ID.set(owner)
        try:
            if not self._effective_guest_policy().temporary_memory:
                raise RuntimeError(GUEST_MODE_UNAVAILABLE)
            if not optional_manager_ready(self._temporary_memory):
                raise RuntimeError("temporary memory is unavailable")
            scope_id = _ACTIVE_TURN.get().temporary_scope
            if scope_id is None:
                raise RuntimeError("temporary memory is unavailable for this request")
            if operation == "search":
                records = await self._temporary_memory.async_search(
                    arguments.get("query"), limit=arguments.get("limit", 5)
                )
                return {
                    "memories": [temporary_memory_as_dict(record) for record in records]
                }
            if operation == "add":
                content = arguments.get("content")
                expires_at = arguments.get("expires_at")
                category = arguments.get("category", "general")
                if (
                    not isinstance(content, str)
                    or not isinstance(expires_at, str)
                    or not isinstance(category, str)
                ):
                    raise ValueError(
                        "content, expires_at, and category must be strings"
                    )
                return await self._temporary_memory.async_add(
                    scope_id, content, expires_at, category
                )
            if operation == "update":
                memory_id = arguments.get("memory_id")
                if not isinstance(memory_id, str):
                    raise ValueError("memory_id is required")
                revision = arguments.get("expected_revision")
                if revision is not None and (
                    not isinstance(revision, str) or not revision
                ):
                    raise ValueError("expected_revision must be a non-empty string")
                record = await self._temporary_memory.async_update(
                    scope_id,
                    memory_id,
                    arguments.get("content"),
                    arguments.get("expires_at"),
                    arguments.get("category"),
                    source="automatic",
                    expected_revision=revision,
                )
                return {
                    "status": "updated",
                    "memory": temporary_memory_as_dict(record),
                }
            if operation == "delete":
                memory_ids = arguments.get("memory_ids")
                if not isinstance(memory_ids, list) or not all(
                    isinstance(memory_id, str) for memory_id in memory_ids
                ):
                    raise ValueError("memory_ids must be a list of strings")
                return {
                    "status": "deleted",
                    "deleted": await self._temporary_memory.async_delete(
                        scope_id, memory_ids
                    ),
                }
            raise ValueError("unknown temporary-memory operation")
        finally:
            _ACTIVE_OWNER_SCOPE_ID.reset(token)

    async def _async_execute_archive_tool(
        self, operation: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute scoped archive, privacy, and exact-session deletion actions."""
        if operation == "search":
            _require_nonblank_query(arguments)
        try:
            if not _archive_runtime_required(self.subentry.data):
                raise RuntimeError("conversation archive is disabled")
            if self._archive is None:
                raise RuntimeError("conversation archive is unavailable")
            turn = _ACTIVE_TURN.get()
            scope = turn.scope
            if scope is None:
                raise RuntimeError("active conversation session is unavailable")
            if operation in {"search", "get"} and not scope.allows_retention:
                raise RuntimeError(
                    "archive reads require a retained conversation scope"
                )
            if operation == "search":
                if not self.subentry.data.get(
                    CONF_ARCHIVE_MODEL_SEARCH_ENABLED,
                    DEFAULT_ARCHIVE_MODEL_SEARCH_ENABLED,
                ):
                    raise RuntimeError("model archive search is disabled")
                query = arguments["query"]
                return await self._archive.async_search(
                    scope.scope_id,
                    query,
                    start_date=arguments.get("start_date"),
                    end_date=arguments.get("end_date"),
                    limit=int(arguments.get("limit", 5)),
                    offset=int(arguments.get("offset", 0)),
                )
            if operation == "get":
                requested = arguments.get("session_id")
                if not isinstance(requested, str):
                    raise ValueError("session_id is required")
                page = await self._archive.async_get(
                    scope.scope_id,
                    requested,
                    int(arguments.get("start_turn", 0)),
                    int(arguments.get("limit", 6)),
                    text_offset=int(arguments.get("text_offset", 0)),
                )
                if isinstance(session := page.get("session"), dict):
                    page = {
                        **page,
                        "session": {
                            key: session[key]
                            for key in (
                                "session_id",
                                "title",
                                "started_at",
                                "last_message_at",
                                "turn_count",
                                "scope_type",
                                "retention_state",
                            )
                            if key in session
                        },
                    }
                return page
            if turn.archive is None:
                raise RuntimeError("active conversation session is unavailable")
            session_key, session_id = turn.archive
            if operation == "private":
                # Do this before awaiting persistence: a failed privacy write must
                # not cause finalization to save the current private request.
                _ACTIVE_TURN.set(replace(_ACTIVE_TURN.get(), archive_turn_private=True))
                return await self._archive.async_make_private(session_id)
            if operation == "resume":
                session = await self._archive.async_resume_saving(
                    session_key,
                    session_id,
                    turn.archive_scope or scope,
                    shared_archive_enabled=bool(
                        self.subentry.data.get(
                            CONF_SHARED_ARCHIVE_ENABLED, DEFAULT_SHARED_ARCHIVE_ENABLED
                        )
                    ),
                )
                _ACTIVE_TURN.set(
                    replace(
                        _ACTIVE_TURN.get(), archive=(session_key, session.session_id)
                    )
                )
                return {
                    "private_mode_enabled": False,
                    "session_id": session.session_id,
                    "future_turns_retained": session.retention_state == "retained",
                    "private_content_restored": False,
                }
            if operation == "delete_current":
                result = await self._archive.async_delete_session(
                    scope.scope_id, session_id
                )
                return {"session_id": session_id, **result}
            if operation == "delete_selected":
                session_ids = arguments.get("session_ids")
                if not isinstance(session_ids, list) or not all(
                    isinstance(value, str) for value in session_ids
                ):
                    raise ValueError("session_ids must be a list of strings")
                return await self._archive.async_delete_selected(
                    scope.scope_id,
                    session_ids,
                    confirm=arguments.get("confirm") is True,
                )
            if operation == "delete_range":
                start_date = arguments.get("start_date")
                end_date = arguments.get("end_date")
                if not isinstance(start_date, str) or not isinstance(end_date, str):
                    raise ValueError("start_date and end_date are required")
                if arguments.get("confirm") is False:
                    return await self._archive.async_preview_delete_date_range(
                        scope.scope_id, start_date, end_date
                    )
                return await self._archive.async_delete_date_range(
                    scope.scope_id,
                    start_date,
                    end_date,
                    confirm=arguments.get("confirm") is True,
                    allow_outside_range=False,
                )
            raise ValueError("unknown archive operation")
        except RuntimeError, ValueError:
            raise
        except Exception:
            _LOGGER.exception("Conversation Archive tool failed")
            return {
                "status": "unavailable",
                "error": "Conversation Archive is temporarily unavailable",
            }


def _resolve_continue_conversation(
    mode: str,
    ha_default: bool,
    conditional_decision: bool | None,
) -> bool:
    """Resolve the configured continuation behavior for a successful response."""
    if mode == CONTINUE_CONVERSATION_ALWAYS:
        return True
    if mode == CONTINUE_CONVERSATION_CONDITIONAL:
        return conditional_decision is True
    return ha_default


def _get_continue_conversation_mode(options: Mapping[str, Any]) -> str:
    """Return the mode, preserving HA Default for existing config entries."""
    return str(options.get(CONF_CONTINUE_CONVERSATION, DEFAULT_CONTINUE_CONVERSATION))
