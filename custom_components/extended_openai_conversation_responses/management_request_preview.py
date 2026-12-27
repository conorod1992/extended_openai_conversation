"""Lower-level Management request preview ownership."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError

from .action_timing import action_timing_prompt, uses_action_timing
from .agent_config import (
    configured_function_tools_from_data,
    normalized_agent_integer,
    validate_function_groups,
)
from .agent_configuration import optional_manager_ready
from .camera_inspection import CAMERA_TOOL, camera_route_supported, camera_tool
from .const import (
    CONF_ARCHIVE_ENABLED,
    CONF_CAMERA_INSPECTION,
    CONF_CONTINUE_CONVERSATION,
    CONF_FUNCTION_GROUPS,
    CONF_KNOWLEDGE_ENABLED,
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_TEMPORARY_MEMORY,
    CONTINUE_CONVERSATION_CONDITIONAL,
    DEFAULT_ARCHIVE_ENABLED,
    DEFAULT_CONTINUE_CONVERSATION,
    DEFAULT_FUNCTION_GROUPS,
    DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT,
    DEFAULT_TEMPORARY_MEMORY,
    DOMAIN,
    SUBSYSTEM_STATUS_KEY,
    TEMPORARY_MEMORY_OFF,
)
from .function_groups import (
    FunctionGroupSession,
    FunctionToolAdmission,
    assemble_function_tools,
    is_function_group_loader,
    load_function_groups,
    skill_loader_reachable,
)
from .guest_function_tools import filter_guest_tools_and_groups
from .guest_mode import async_get_guest_mode, resolve_guest_policy
from .ha_llm_tools import ToolSnapshot, async_discover, preview_context
from .ha_permissions import bind_active_ha_context, cached_ha_user
from .helpers import get_exposed_entities
from .knowledge import get_loaded_knowledge
from .memory import get_loaded_memory, memory_enabled
from .prompt import (
    admitted_prompt_tools,
    async_prepare_exposed_entity_context,
    render_effective_prompt,
)
from .read_only import read_only_enabled
from .request import (
    assemble_integration_function_tools,
    build_provider_request_snapshot,
    canonical_json,
    format_function_tools,
    function_call_budget_available,
    ha_tool_discovery_references,
    request_function_tools,
    validate_provider_tool_count,
)
from .shortcut_policy import creation_mode
from .simple_request_rules import (
    RULE_SUGGESTION,
    shortcut_creation_tool,
    shortcut_unavailable_reason,
)
from .skill_availability import is_canonical_skill_loader
from .skill_runtime_availability import effective_tool_runtime_scope
from .skills import SkillManager
from .temporary_memory import (
    async_read_temporary_memory_snapshot,
    get_loaded_temporary_memory,
)


def entry_and_agent(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> tuple[ConfigEntry, ConfigSubentry]:
    """Resolve an exact entry and conversation subentry for every management API."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise HomeAssistantError("Integration entry not found")
    subentry = entry.subentries.get(subentry_id)
    if subentry is None or subentry.subentry_type != "conversation":
        raise HomeAssistantError("Conversation agent not found")
    return entry, subentry


async def async_preview_effective_request(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    options: dict[str, Any],
    user_id: str,
) -> dict[str, Any]:
    """Assemble a side-effect-free snapshot of a fresh provider request."""
    context = Context(user_id=user_id) if user_id else None
    configured_tools = configured_function_tools_from_data(options)
    source = getattr(subentry, "data", None)
    client = getattr(entry, "runtime_data", None)
    entry_data = getattr(entry, "data", None)
    guest_manager = await async_get_guest_mode(
        hass, entry.entry_id, subentry.subentry_id
    )
    guest_policy = resolve_guest_policy(hass, options, guest_manager, configured_tools)
    guest_epoch = getattr(guest_manager, "access_epoch", None)
    temporary_memories = []
    notes = [
        "User input and conversation history are excluded.",
        "Query-derived persistent memories are excluded because there is no user query.",
    ]
    subsystem_status = hass.data.get(SUBSYSTEM_STATUS_KEY, {}).get(
        (entry.entry_id, subentry.subentry_id), {}
    )
    memory = get_loaded_memory(hass, entry.entry_id, subentry.subentry_id)
    memory_available = subsystem_status.get("persistent_memory", {}).get(
        "status"
    ) != "failed" and (memory is None or optional_manager_ready(memory))
    archive_status = subsystem_status.get("archive", {})
    archive_session_available = (
        archive_status.get("status") != "failed"
        or archive_status.get("write_available") is True
    )
    archive_available = (
        archive_session_available or archive_status.get("read_available") is True
    )
    if not memory_available and memory_enabled(options):
        notes.append(
            "Persistent Memory is unavailable in the running assistant; its tools and instructions are excluded."
        )
    if (
        not archive_session_available
        and options.get(CONF_ARCHIVE_ENABLED, DEFAULT_ARCHIVE_ENABLED)
        and guest_policy.archive_access
    ):
        notes.append(
            "Conversation Archive cannot currently write sessions; the preview includes any enabled Archive read tools."
            if archive_available
            else "Conversation Archive is unavailable in the running assistant; its tools and instructions are excluded."
        )
    temporary = get_loaded_temporary_memory(hass, entry.entry_id, subentry.subentry_id)
    temporary_mode = options.get(CONF_TEMPORARY_MEMORY, DEFAULT_TEMPORARY_MEMORY)
    # Temporary Memory is authorized by its retained owner, independently of
    # Assist continuity. A preview has no conversation/device ID, but does know
    # the authenticated Personal owner whose context a fresh request can use.
    temporary_scope = f"user:{user_id}"
    temporary_available = temporary_mode != TEMPORARY_MEMORY_OFF
    if temporary_available and not guest_policy.temporary_memory:
        temporary_available = False
        notes.append(
            "Active temporary memories are excluded by the current Guest Mode policy."
        )
    elif temporary_available:
        temporary_available = subsystem_status.get("temporary_memory", {}).get(
            "status"
        ) != "failed" and (temporary is None or optional_manager_ready(temporary))
        if temporary_available:
            try:
                temporary_memories = (
                    await temporary.async_active_snapshot(
                        temporary_scope, owner_scope_id=temporary_scope
                    )
                    if temporary is not None
                    else await async_read_temporary_memory_snapshot(
                        hass,
                        entry.entry_id,
                        subentry.subentry_id,
                        temporary_scope,
                        owner_scope_id=temporary_scope,
                    )
                )
            except (
                UnsupportedStorageVersionError,
                HomeAssistantError,
                OSError,
                ValueError,
            ):
                temporary_available = False
        if not temporary_available:
            notes.append(
                "Temporary Memory is unavailable; its context, tools and instructions are excluded."
            )

    skill_manager = SkillManager.get_loaded_instance()
    knowledge = get_loaded_knowledge(hass, entry.entry_id, subentry.subentry_id)
    knowledge_available = bool(
        guest_policy.knowledge_access
        and options.get(CONF_KNOWLEDGE_ENABLED)
        and optional_manager_ready(knowledge)
        and (
            knowledge.source_count > 0
            if guest_policy.knowledge_source_ids is None
            else knowledge.has_enabled_sources(guest_policy.knowledge_source_ids)
        )
    )
    if (
        guest_policy.knowledge_access
        and options.get(CONF_KNOWLEDGE_ENABLED)
        and knowledge is not None
        and not optional_manager_ready(knowledge)
    ):
        notes.append(
            "Knowledge Library is unavailable; its tools and instructions are excluded until storage recovery."
        )
    try:
        groups = validate_function_groups(
            options.get(CONF_FUNCTION_GROUPS, DEFAULT_FUNCTION_GROUPS),
            configured_tools,
        )
        references = ha_tool_discovery_references(configured_tools, groups, options)
        ha_snapshot = ToolSnapshot()
        if references and not guest_policy.guest_active:
            ha_snapshot = await async_discover(
                hass,
                preview_context(hass, user_id, subentry_id=subentry.subentry_id),
                references,
            )
        ha_snapshot = ha_snapshot.with_delayed_action_preference(options)
        configured_tools = ha_snapshot.project(configured_tools)

        def preview_entities() -> list[dict[str, Any]]:
            if context is None:
                return []
            with bind_active_ha_context(context):
                entities = get_exposed_entities(hass)
            if not guest_policy.guest_active:
                return entities
            return [
                entity
                for entity in entities
                if guest_policy.allows_entity_read(str(entity.get("entity_id", "")))
            ]

        await async_prepare_exposed_entity_context(hass, options, preview_entities())
        # Discovery and translation loading can yield. Only assemble the tool
        # list after checking the original policy and re-reading exposure.
        if (
            getattr(guest_manager, "access_epoch", None) is not guest_epoch
            or getattr(subentry, "data", None) is not source
            or getattr(entry, "data", None) is not entry_data
            or getattr(entry, "runtime_data", None) is not client
        ):
            raise HomeAssistantError(
                "The assistant or Guest Mode changed. Refresh the preview."
            )
        exposed_entities = preview_entities()
        guest_available = getattr(guest_manager, "authoritative_available", False)
        availability_groups = groups
        availability_tools = configured_tools
        configured_tools, groups = filter_guest_tools_and_groups(
            configured_tools, groups, guest_policy
        )
        with effective_tool_runtime_scope(
            options, availability_tools, skill_manager, availability_groups
        ) as skills:
            grouped = assemble_function_tools(configured_tools, groups, set())
            # Change only when on-demand schemas are sent. Keep all availability
            # checks, including disabled groups, identical in both assemblies.
            all_available_tools = (
                assemble_function_tools(
                    configured_tools, groups, {group["id"] for group in groups}
                ).tools
                if grouped.available_on_demand_groups
                else grouped.tools
            )
        configured_names = {
            tool.get("spec", {}).get("name")
            for tool in configured_tools
            if isinstance(tool, dict)
        }
        integration_tools = assemble_integration_function_tools(
            options,
            configured_names,
            memory_scope_available=memory_available,
            temporary_scope_available=temporary_available,
            knowledge_available=knowledge_available,
            archive_available=archive_available,
            archive_session_available=archive_session_available,
            guest_policy=guest_policy,
            lifecycle_active=True,
            scheduled_action_owner_available=bool(user_id),
        )
        shortcut = None
        read_only = read_only_enabled(options)
        if read_only:
            notes.append(
                "Read-only assistant. Only built-in lookups are available. "
                "Actions, external tools, cameras and web search are blocked."
            )
        elif (
            creation_mode(options) != "disabled"
            or options.get(CONF_CAMERA_INSPECTION) is True
        ):
            notes.append(
                "Camera and Request Rule creation tools reflect a fresh request by the signed-in user. "
                "Shared voice devices, Guest Mode and Request Rules can change availability."
            )
        if not read_only and creation_mode(options) != "disabled":
            reason = shortcut_unavailable_reason(
                hass,
                options,
                context,
                guest_available=guest_available,
                policy=guest_policy,
                configured_tools=configured_tools,
                catalogue=availability_tools,
            )
            if reason:
                notes.append(reason)
            else:
                shortcut = shortcut_creation_tool()
                integration_tools.append(shortcut)
        conditional_continue = (
            options.get(CONF_CONTINUE_CONVERSATION, DEFAULT_CONTINUE_CONVERSATION)
            == CONTINUE_CONVERSATION_CONDITIONAL
        )
        budget_available = function_call_budget_available(options)
        if not budget_available:
            integration_tools = []

        provider = build_provider_request_snapshot(
            options,
            getattr(entry, "data", {}),
            tools_required=bool(
                grouped.tools or integration_tools or conditional_continue
            ),
            client=client,
        )
        formatted_provider = (
            list(provider.provider_tools) if guest_policy.web_search else []
        )
        admission = FunctionToolAdmission(
            max_tools=provider.tool_limit,
            extra_tool_count=int(conditional_continue) + len(formatted_provider),
            function_calls_available=budget_available,
        )

        def preview_group_load(
            requested: list[str] | None,
            admission: FunctionToolAdmission,
            *,
            catalogue_only: bool = False,
        ) -> dict[str, Any]:
            with effective_tool_runtime_scope(
                options, availability_tools, skill_manager, availability_groups
            ):
                return load_function_groups(
                    FunctionGroupSession("preview", 0),
                    requested,
                    groups,
                    configured_tools,
                    admission=admission,
                    integration_tools=integration_tools,
                    catalogue_only=catalogue_only,
                )

        admitted_tools = admission.admit_with_group_catalogue(
            [*grouped.tools, *integration_tools],
            lambda admission: preview_group_load(
                None, admission, catalogue_only=True
            ).get("catalogue"),
        )

        def can_load_skill_group(group_id: str) -> bool:
            return preview_group_load([group_id], admission).get("status") == "success"

        reachable = bool(
            skills
            and guest_policy.skills
            and skill_loader_reachable(
                admitted_tools,
                admission,
                lambda: groups,
                can_load_skill_group,
            )
        )
        preview = render_effective_prompt(
            hass,
            options,
            exposed_entities=exposed_entities,
            current_device_id=None,
            user_input=None,
            skills=skills if reachable else [],
            memories=None,
            temporary_memories=temporary_memories,
            knowledge_available=knowledge_available,
            guest_policy=guest_policy,
            memory_scope_available=memory_available,
            temporary_scope_available=temporary_available,
            archive_available=archive_available,
            archive_session_available=archive_session_available,
            admitted_tool_names=admitted_prompt_tools(admitted_tools),
            skills_via_group=reachable
            and not any(map(is_canonical_skill_loader, admitted_tools)),
        )
        admitted_ids = {id(tool) for tool in admitted_tools}
        if shortcut is not None and id(shortcut) not in admitted_ids:
            notes.append(
                "The tool or function call limit leaves no room for Request Rule creation."
            )
        if any(
            tool is not shortcut and id(tool) not in admitted_ids
            for tool in integration_tools
        ):
            notes.append(
                "The provider tool limit leaves no room for the Scheduled Actions tools."
            )
        grouped_ids = {id(tool) for tool in grouped.tools}
        admitted_grouped_tools = [
            tool
            for tool in admitted_tools
            if id(tool) in grouped_ids or is_function_group_loader(tool)
        ]
        if len(admitted_grouped_tools) < len(grouped.tools):
            notes.append(
                "The provider tool limit leaves no slot for a loadable Function Group."
            )
        custom_tools = [
            tool
            for tool in admitted_grouped_tools
            if not is_function_group_loader(tool)
        ]
        loader_tools = [
            tool for tool in admitted_grouped_tools if is_function_group_loader(tool)
        ]
        request_tools = request_function_tools(
            admitted_tools,
            conditional_continue=conditional_continue,
        )
        formatted_custom = format_function_tools(custom_tools, provider.api_mode)
        formatted_loader = format_function_tools(loader_tools, provider.api_mode)
        formatted_integration = format_function_tools(
            request_tools[len(admitted_grouped_tools) :], provider.api_mode
        )
        tool_count = sum(
            map(
                len,
                (
                    formatted_custom,
                    formatted_loader,
                    formatted_integration,
                    formatted_provider,
                ),
            )
        )
        if not read_only and options.get(CONF_CAMERA_INSPECTION) is True:
            if not context or not cached_ha_user(hass, user_id):
                notes.append(
                    "Camera inspection requires a known viewer in this preview."
                )
            elif not guest_available or guest_policy.guest_active:
                notes.append(
                    "Camera inspection is unavailable under the current Guest Mode policy."
                )
            elif not camera_route_supported(
                entry_data or {},
                client,
                provider.api_mode,
                str(provider.api_kwargs.get("model", "")),
            ):
                notes.append(
                    "Camera inspection requires direct OpenAI Responses and a supported model."
                )
            elif any(tool["spec"]["name"] == CAMERA_TOOL for tool in grouped.tools):
                notes.append(f"A configured function already uses {CAMERA_TOOL}.")
            elif not budget_available or (
                provider.tool_limit is not None and tool_count >= provider.tool_limit
            ):
                notes.append(
                    "The tool or function call limit leaves no room for camera inspection."
                )
            elif offered := camera_tool(hass, exposed_entities):
                # This schema is already in Responses format. Never acquire a
                # frame, run a tool or contact the provider during a preview.
                formatted_integration.append(offered[0])
                tool_count += 1
            else:
                notes.append("No available Assist camera is visible to this user.")
        validate_provider_tool_count(tool_count, provider.tool_limit)
        request_settings = {"api_mode": provider.api_mode, **provider.api_kwargs}
        if (
            formatted_custom
            or formatted_loader
            or formatted_integration
            or formatted_provider
        ):
            request_settings["tool_choice"] = (
                "required" if conditional_continue else "auto"
            )

        effective_prompt = "\n".join(
            filter(
                None,
                (
                    preview.text,
                    RULE_SUGGESTION
                    if shortcut is not None
                    and id(shortcut) in admitted_ids
                    and creation_mode(options) == "proactive"
                    else "",
                    ha_snapshot.prompt_for(admitted_grouped_tools),
                    action_timing_prompt(hass.config.time_zone, future_only=False)
                    if any(map(uses_action_timing, admitted_grouped_tools))
                    else "",
                ),
            )
        )
        section_values = (
            (
                "system_context",
                "System / context",
                effective_prompt,
                "text",
            ),
            (
                "function_tools",
                "Function tools",
                canonical_json(formatted_custom),
                "json",
            ),
            (
                "function_group_loader",
                "Function Group catalogue / loader",
                canonical_json(formatted_loader),
                "json",
            ),
            (
                "integration_tools",
                "Integration tools",
                canonical_json(formatted_integration),
                "json",
            ),
            (
                "provider_tools",
                "Provider tools",
                canonical_json(formatted_provider),
                "json",
            ),
            (
                "request_settings",
                "Request settings",
                canonical_json(request_settings),
                "json",
            ),
        )
        sections = [
            {
                "key": key,
                "label": label,
                "content": content,
                "format": output_format,
                "character_count": len(content),
            }
            for key, label, content, output_format in section_values
        ]

        grouped_payload = canonical_json(
            format_function_tools(admitted_grouped_tools, provider.api_mode)
        )
        ungrouped_payload = canonical_json(
            format_function_tools(all_available_tools, provider.api_mode)
        )
        raw_savings = len(ungrouped_payload) - len(grouped_payload)
        savings = max(0, raw_savings)
        savings_percent = (
            round((savings / len(ungrouped_payload)) * 100)
            if savings and ungrouped_payload
            else 0
        )
    except Exception as err:
        concise = " ".join(str(err).split())[:500] or type(err).__name__
        raise HomeAssistantError(
            f"The effective request could not be assembled: {concise}"
        ) from err

    if (
        normalized_agent_integer(
            options, CONF_MEMORY_AUTO_RETRIEVE_LIMIT, DEFAULT_MEMORY_AUTO_RETRIEVE_LIMIT
        )
        <= 0
    ):
        notes = [
            note
            for note in notes
            if not note.startswith("Query-derived persistent memories")
        ]
    return {
        "prompt": effective_prompt,
        "prompt_sections": [
            {
                "key": section.key,
                "label": section.label,
                "volatility": section.volatility,
            }
            for section in preview.sections
        ],
        "guest_mode": {
            "status": guest_manager.status(),
            "policy": guest_policy.as_diagnostics(),
        },
        "sections": sections,
        "total_character_count": sum(
            section["character_count"] for section in sections
        ),
        "function_group_savings": {
            "characters": savings,
            "percent": savings_percent,
            "grouped_characters": len(grouped_payload),
            "without_on_demand_grouping_characters": len(ungrouped_payload),
        },
        "notes": notes,
    }
