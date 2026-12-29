"""Conversation-scoped on-demand loading for configured function tools."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from heapq import nsmallest
import json
import time
from typing import Any, cast

from .agent_config import function_tool_enabled
from .const import (
    CONF_FUNCTION_GROUPS,
    DEFAULT_CONVERSATION_TIMEOUT_MINUTES,
    DEFAULT_FUNCTION_GROUPS,
    FUNCTION_GROUP_LOADER_TOOL_NAME,
    FUNCTION_GROUP_LOADING_ALWAYS,
    FUNCTION_GROUP_LOADING_ON_DEMAND,
)
from .conversation_requests import ConversationRequests
from .function_tool_policy import is_shortcut_creation_tool
from .model_payload import count_model_function_tools
from .skill_availability import function_group_enabled

_RUNTIMES = "extended_openai_conversation_responses.function_group_runtimes"
_MAX_INACTIVE_SESSIONS = 512
type ToolAvailabilityPredicate = Callable[[dict[str, Any]], bool]


@dataclass(frozen=True, slots=True)
class ToolRuntimeAvailability:
    """Stable primitive runtime support used by configured-tool assembly."""

    function_tools_supported: bool = True
    group_loader_supported: bool = True
    tool_available: ToolAvailabilityPredicate | None = None


_ACTIVE_TOOL_RUNTIME: ContextVar[ToolRuntimeAvailability | None] = ContextVar(
    "extended_openai_function_tool_runtime", default=None
)


@contextmanager
def function_tool_runtime_scope(
    *,
    function_tools_supported: bool = True,
    group_loader_supported: bool = True,
    tool_available: ToolAvailabilityPredicate | None = None,
) -> Iterator[None]:
    """Apply one request/Preview availability snapshot without global mutation."""
    token = _ACTIVE_TOOL_RUNTIME.set(
        ToolRuntimeAvailability(
            function_tools_supported=function_tools_supported,
            group_loader_supported=group_loader_supported,
            tool_available=tool_available,
        )
    )
    try:
        yield
    finally:
        _ACTIVE_TOOL_RUNTIME.reset(token)


@dataclass(slots=True)
class FunctionGroupSession:
    """Ephemeral loaded-group state for one active logical conversation."""

    session_key: str
    last_active: float
    loaded_group_ids: set[str] = field(default_factory=set)
    timeout_minutes: int = DEFAULT_CONVERSATION_TIMEOUT_MINUTES
    # Group and permitted Skill names when load_skill is its only usable member.
    skill_dependency: tuple[str, frozenset[str]] | None = None


@dataclass(slots=True)
class FunctionToolAssembly:
    """Effective configured tools and compact request observability."""

    tools: list[dict[str, Any]]
    configured_count: int
    configured_schemas_sent: int
    available_on_demand_groups: int
    loaded_group_ids: list[str]
    serialized_configured_schema_characters: int


class FunctionGroupRuntime:
    """Bounded in-memory state isolated to one config entry and agent."""

    def __init__(self) -> None:
        self._sessions: dict[str, FunctionGroupSession] = {}
        self._last_request: dict[str, Any] = {}
        self._requests = ConversationRequests[FunctionGroupSession]()

    def begin(self, session_key: str, timeout_minutes: int) -> FunctionGroupSession:
        """Resolve a session and prune inactive conversation state."""
        now = time.monotonic()
        for key, current_session in list(self._sessions.items()):
            cutoff = now - current_session.timeout_minutes * 60
            if current_session.last_active < cutoff and not self._requests.active(
                key, current_session
            ):
                del self._sessions[key]
        session = self._sessions.get(session_key)
        if session is None:
            session = FunctionGroupSession(
                session_key, now, timeout_minutes=max(1, timeout_minutes)
            )
            self._sessions[session_key] = session
        else:
            session.last_active = now
            session.timeout_minutes = max(1, timeout_minutes)
        self._limit_inactive_sessions(protected=session_key)
        return session

    def prune_skill_groups(self, installed: set[str]) -> None:
        """Forget a loaded group even if its conversation is currently idle."""
        for session in self._sessions.values():
            if dependency := session.skill_dependency:
                group_id, permitted = dependency
                if permitted.isdisjoint(installed):
                    session.loaded_group_ids.discard(group_id)

    def begin_request(self, session: FunctionGroupSession) -> object:
        """Protect a resolved session while a conversation request is active."""
        return self._requests.begin(session.session_key, session)

    def finish_request(self, token: object, *, successful: bool) -> None:
        """Refresh activity on success without reviving an ended conversation."""
        session = self._requests.finish(
            token, successful=successful, current_generation=self._sessions.get
        )
        if session is not None:
            session.last_active = time.monotonic()
        self._limit_inactive_sessions()

    def _limit_inactive_sessions(self, *, protected: str | None = None) -> None:
        """Evict the least recently active idle states, without ending requests."""
        if len(self._sessions) <= _MAX_INACTIVE_SESSIONS:
            return
        active = self._requests.owners
        excess = (
            len(self._sessions)
            - len(active & self._sessions.keys())
            - _MAX_INACTIVE_SESSIONS
        )
        if excess <= 0:
            return
        inactive = (
            session
            for key, session in self._sessions.items()
            if key != protected and key not in active
        )
        for session in nsmallest(excess, inactive, key=lambda item: item.last_active):
            self._sessions.pop(session.session_key)

    def record_request(self, assembly: FunctionToolAssembly) -> None:
        """Retain only non-sensitive schema counts for diagnostics."""
        self._last_request = {
            "configured_function_tools": assembly.configured_count,
            "configured_function_schemas_sent": assembly.configured_schemas_sent,
            "available_on_demand_groups": assembly.available_on_demand_groups,
            "loaded_function_groups": assembly.loaded_group_ids,
            "serialized_configured_function_schema_characters": (
                assembly.serialized_configured_schema_characters
            ),
        }

    def end(self, session_key: str) -> bool:
        """Discard loaded groups when one logical conversation ends."""
        session = self._sessions.pop(session_key, None)
        if session is not None:
            self._requests.invalidate(session_key, ended=True)
        return session is not None

    def end_continuity(self, continuity_key: str) -> None:
        """End loaded groups and active requests for every continuity generation."""
        owner = f"continuity:{continuity_key}"
        for session_id in tuple(self._sessions):
            if (
                session_id == owner
                or session_id.rpartition(":conversation:")[0] == owner
            ):
                self.end(session_id)

    def reset_all(self, retain: frozenset[str] = frozenset()) -> None:
        """Discard transient state and invalidate all outstanding completions."""
        self._requests.clear()
        self._sessions = {
            key: session for key, session in self._sessions.items() if key in retain
        }
        self._last_request.clear()

    def stats(self) -> dict[str, Any]:
        """Return non-sensitive runtime diagnostics."""
        return {
            "active_function_group_sessions": len(self._sessions),
            **self._last_request,
        }


def reset_function_group_runtime(
    hass: Any, entry_id: str, subentry_id: str
) -> FunctionGroupRuntime:
    """Create fresh runtime state when an agent is loaded or reconfigured."""
    managers = hass.data.setdefault(_RUNTIMES, {})
    runtime = FunctionGroupRuntime()
    managers[(entry_id, subentry_id)] = runtime
    return runtime


def get_function_group_runtime(
    hass: Any, entry_id: str, subentry_id: str
) -> FunctionGroupRuntime | None:
    """Return existing runtime state without creating a diagnostics side effect."""
    return cast(
        FunctionGroupRuntime | None,
        hass.data.get(_RUNTIMES, {}).get((entry_id, subentry_id)),
    )


def prune_unavailable_skill_groups(hass: Any, installed: set[str]) -> None:
    """Apply one published catalogue change across all agent sessions."""
    for runtime in hass.data.get(_RUNTIMES, {}).values():
        runtime.prune_skill_groups(installed)


def remove_function_group_runtime(hass: Any, entry_id: str, subentry_id: str) -> None:
    """Discard all loaded groups when an agent unloads."""
    managers = hass.data.get(_RUNTIMES, {})
    managers.pop((entry_id, subentry_id), None)


def function_tool_runtime_available(tool: dict[str, Any]) -> bool:
    """Return whether a configured tool is individually executable."""
    if not function_tool_enabled(tool):
        return False
    if tool.get("function", {}).get("type") == "ha_llm":
        return tool.get("ha_available") is True
    function_config = tool.get("function", {})
    if function_config.get("type") == "bash":
        return function_config.get("allow_unsafe_shell") is True
    if function_config.get("type") == "composite":
        from .functions.composite import composite_backends_available

        return composite_backends_available(function_config)
    return True


def safe_function_groups(
    options: Mapping[str, Any], tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Use the runtime quarantine projection for malformed saved group data."""
    from .function_tool_quarantine import _runtime_validate_function_groups

    return _runtime_validate_function_groups(
        options.get(CONF_FUNCTION_GROUPS, list(DEFAULT_FUNCTION_GROUPS)),
        tools,
        options=options,
    )


def effective_configured_function_names(
    options: Mapping[str, Any],
    tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    *,
    assume_ha_available: bool = False,
) -> set[str]:
    """List executable configured members across enabled groups."""
    from .read_only import read_only_enabled, read_only_tool
    from .request import function_call_budget_available

    read_only = read_only_enabled(options)
    if not function_call_budget_available(options):
        return set()
    disabled = {
        name
        for group in groups
        if not function_group_enabled(group)
        for name in group["functions"]
    }
    return {
        tool["spec"]["name"]
        for tool in tools
        if tool["spec"]["name"] not in disabled
        and (not read_only or read_only_tool(tool))
        and function_tool_runtime_available(
            {**tool, "ha_available": True}
            if assume_ha_available and "ha_available" not in tool
            else tool
        )
    }


def _effective_runtime(
    function_tools_supported: bool,
    group_loader_supported: bool,
    tool_available: ToolAvailabilityPredicate | None,
) -> ToolRuntimeAvailability:
    """Combine explicit caller constraints with the active request snapshot."""
    active = _ACTIVE_TOOL_RUNTIME.get()
    if active is None:
        return ToolRuntimeAvailability(
            function_tools_supported=function_tools_supported,
            group_loader_supported=group_loader_supported,
            tool_available=tool_available,
        )

    active_predicate = active.tool_available
    if tool_available is None:
        combined = active_predicate
    elif active_predicate is None:
        combined = tool_available
    else:

        def combined_predicate(tool: dict[str, Any]) -> bool:
            return tool_available(tool) and active_predicate(tool)

        combined = combined_predicate
    return ToolRuntimeAvailability(
        function_tools_supported=(
            function_tools_supported and active.function_tools_supported
        ),
        group_loader_supported=(
            group_loader_supported and active.group_loader_supported
        ),
        tool_available=combined,
    )


def _tool_is_available(
    tool: dict[str, Any],
    *,
    function_tools_supported: bool,
    tool_available: ToolAvailabilityPredicate | None,
) -> bool:
    """Resolve primitive per-tool availability without consulting group state."""
    return bool(
        function_tools_supported
        and function_tool_runtime_available(tool)
        and (tool_available is None or tool_available(tool))
    )


def _available_group_sets(
    configured_tools: list[dict[str, Any]] | None,
    groups: list[dict[str, Any]],
    loaded_group_ids: set[str],
    *,
    function_tools_supported: bool,
    group_loader_supported: bool,
    tool_available: ToolAvailabilityPredicate | None,
    runtime: ToolRuntimeAvailability | None = None,
    request_tool_available: ToolAvailabilityPredicate | None = None,
) -> tuple[set[str], dict[str, dict[str, Any]], set[str]]:
    """Resolve executable members plus reachable on-demand and always groups."""
    runtime = runtime or _effective_runtime(
        function_tools_supported, group_loader_supported, tool_available
    )
    if configured_tools is None:
        available_names = (
            {name for group in groups for name in group.get("functions", [])}
            if runtime.function_tools_supported
            else set()
        )
    else:
        available_names = {
            tool["spec"]["name"]
            for tool in configured_tools
            if _tool_is_available(
                tool,
                function_tools_supported=runtime.function_tools_supported,
                tool_available=runtime.tool_available,
            )
        }

    on_demand = {
        group["id"]: group
        for group in groups
        if runtime.group_loader_supported
        and function_group_enabled(group)
        and group["loading_mode"] == FUNCTION_GROUP_LOADING_ON_DEMAND
        and any(name in available_names for name in group["functions"])
    }
    # Prune permanently unavailable groups before applying turn-specific rules.
    loaded_group_ids.intersection_update(on_demand)
    if request_tool_available is not None and configured_tools is not None:
        available_names.difference_update(
            tool["spec"]["name"]
            for tool in configured_tools
            if tool["spec"]["name"] in available_names
            and not request_tool_available(tool)
        )
        on_demand = {
            group_id: group
            for group_id, group in on_demand.items()
            if any(name in available_names for name in group["functions"])
        }
    always = {
        group["id"]
        for group in groups
        if function_group_enabled(group)
        and group["loading_mode"] == FUNCTION_GROUP_LOADING_ALWAYS
        and any(name in available_names for name in group["functions"])
    }
    return available_names, on_demand, always


def build_loader_tool(groups: list[dict[str, Any]]) -> dict[str, Any]:
    """Build the compact integration-owned group catalogue tool."""
    group_ids = [group["id"] for group in groups]
    catalogue = "\n".join(
        f"- {group['id']}: {group['name']} — {group['description']}" for group in groups
    )
    return {
        "spec": {
            "name": FUNCTION_GROUP_LOADER_TOOL_NAME,
            "description": (
                "Load detailed definitions for only the function groups relevant to "
                "the user's current task. You may load several groups in one call. "
                "Loading exposes configured tools but performs no user-visible action. "
                "Available groups:\n" + catalogue
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "groups": {
                        "type": "array",
                        "items": {"type": "string", "enum": group_ids},
                    }
                },
                "required": ["groups"],
                "additionalProperties": False,
            },
        },
        "function": {"type": "function_group_loader"},
    }


def _select_function_tools(
    configured_tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    loaded_group_ids: set[str],
    available_names: set[str],
    on_demand: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], int]:
    """Assemble a tool list from one availability snapshot and selected groups."""
    membership = {
        function_name: group for group in groups for function_name in group["functions"]
    }
    effective: list[dict[str, Any]] = []
    for tool in configured_tools:
        tool_name = tool["spec"]["name"]
        if tool_name not in available_names:
            continue
        group = membership.get(tool_name)
        if group is not None and not function_group_enabled(group):
            continue
        if (
            group is None
            or group["loading_mode"] == FUNCTION_GROUP_LOADING_ALWAYS
            or group["id"] in loaded_group_ids
        ):
            effective.append(tool)

    unloaded = [
        group
        for group in groups
        if group["id"] in on_demand and group["id"] not in loaded_group_ids
    ]
    if unloaded:
        effective.append(build_loader_tool(unloaded))
    return effective, len(unloaded)


def assemble_function_tools(
    configured_tools: list[dict[str, Any]],
    groups: list[dict[str, Any]],
    loaded_group_ids: set[str],
    *,
    function_tools_supported: bool = True,
    group_loader_supported: bool = True,
    tool_available: ToolAvailabilityPredicate | None = None,
    runtime: ToolRuntimeAvailability | None = None,
    request_tool_available: ToolAvailabilityPredicate | None = None,
) -> FunctionToolAssembly:
    """Centralize the effective configured tool set for one provider request."""
    available_names, on_demand, _always = _available_group_sets(
        configured_tools,
        groups,
        loaded_group_ids,
        function_tools_supported=function_tools_supported,
        group_loader_supported=group_loader_supported,
        tool_available=tool_available,
        runtime=runtime,
        request_tool_available=request_tool_available,
    )
    effective, unloaded_count = _select_function_tools(
        configured_tools, groups, loaded_group_ids, available_names, on_demand
    )
    serialized_characters = sum(
        len(json.dumps(tool["spec"], ensure_ascii=False, separators=(",", ":")))
        for tool in effective
        if tool["spec"]["name"] != FUNCTION_GROUP_LOADER_TOOL_NAME
    )
    sent_configured = sum(
        tool["spec"]["name"] != FUNCTION_GROUP_LOADER_TOOL_NAME for tool in effective
    )
    return FunctionToolAssembly(
        tools=effective,
        configured_count=len(configured_tools),
        configured_schemas_sent=sent_configured,
        available_on_demand_groups=unloaded_count,
        loaded_group_ids=sorted(loaded_group_ids),
        serialized_configured_schema_characters=serialized_characters,
    )


def is_function_group_loader(tool: dict[str, Any]) -> bool:
    """Identify the synthesized loader independently of configured tool names."""
    return bool(tool.get("function", {}).get("type") == "function_group_loader")


@dataclass(frozen=True, slots=True)
class FunctionToolAdmission:
    """Admission rules and reservations for one provider round."""

    max_tools: int | None = None
    extra_tool_count: int = 0
    loader_available: bool = True
    function_calls_available: bool = True
    request_tool_available: ToolAvailabilityPredicate | None = None
    shortcut_creation_available: bool = True

    def admit(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Apply runtime eligibility, then fit the optional tools."""
        from .scheduled_action_tools import fit_scheduled_action_tools

        if not self.loader_available:
            tools = [tool for tool in tools if not is_function_group_loader(tool)]
        if not self.function_calls_available:
            # Loading schemas and finalizing do not consume execution slots.
            tools = [tool for tool in tools if is_function_group_loader(tool)]
        if self.request_tool_available is not None:
            tools = [tool for tool in tools if self.request_tool_available(tool)]
        # Creation is optional and first-round only. Never displace an
        # existing configured function, group loader or scheduled tool pair.
        if not self.shortcut_creation_available or (
            self.max_tools is not None
            and count_model_function_tools(tools) + self.extra_tool_count
            > self.max_tools
        ):
            tools = [tool for tool in tools if not is_shortcut_creation_tool(tool)]
        tools = fit_scheduled_action_tools(
            tools, self.max_tools, extra_tool_count=self.extra_tool_count
        )
        if self.max_tools is not None and (
            count_model_function_tools(tools) + self.extra_tool_count
            == self.max_tools + 1
        ):
            tools = [tool for tool in tools if not is_function_group_loader(tool)]
        return tools

    def admit_with_group_catalogue(
        self,
        tools: list[dict[str, Any]],
        catalogue: Callable[[FunctionToolAdmission], dict[str, Any] | None] | None,
    ) -> list[dict[str, Any]]:
        """Advertise only reachable groups, reclaiming an unused loader slot."""
        admitted = self.admit(tools)
        if self.max_tools is None or catalogue is None:
            return admitted
        loader = next(
            (tool for tool in admitted if is_function_group_loader(tool)), None
        )
        if loader is None:
            return admitted
        projected = catalogue(self)
        if projected is None:
            return self.admit([tool for tool in tools if tool is not loader])
        return [projected if tool is loader else tool for tool in admitted]

    def fits(self, tools: list[dict[str, Any]]) -> bool:
        """Check the admitted schemas and reserved provider slots."""
        return (
            self.max_tools is None
            or count_model_function_tools(tools) + self.extra_tool_count
            <= self.max_tools
        )


def skill_loader_reachable(
    admitted: list[dict[str, Any]],
    admission: FunctionToolAdmission,
    groups: Callable[[], list[dict[str, Any]]],
    can_load_group: Callable[[str], bool],
) -> bool:
    """Resolve reachability after the provider's tool slots have been allocated."""
    from .skill_availability import (
        SKILL_LOADER_TOOL_NAME,
        function_group_for_tool,
        is_canonical_skill_loader,
    )

    if not admission.function_calls_available:
        return False
    if any(map(is_canonical_skill_loader, admitted)):
        return True
    loader = next((tool for tool in admitted if is_function_group_loader(tool)), None)
    if loader is None:
        return False
    group = function_group_for_tool(SKILL_LOADER_TOOL_NAME, groups())
    return (
        group is not None
        and group["id"]
        in loader["spec"]["parameters"]["properties"]["groups"]["items"]["enum"]
        and (admission.max_tools is None or can_load_group(group["id"]))
    )


def load_function_groups(
    session: FunctionGroupSession,
    requested: Any,
    groups: list[dict[str, Any]],
    configured_tools: list[dict[str, Any]] | None = None,
    *,
    function_tools_supported: bool = True,
    group_loader_supported: bool = True,
    tool_available: ToolAvailabilityPredicate | None = None,
    admission: FunctionToolAdmission = FunctionToolAdmission(),
    integration_tools: list[dict[str, Any]] | None = None,
    catalogue_only: bool = False,
) -> dict[str, Any]:
    """Validate a group load or build a capacity-aware catalogue without loading."""
    available_names, on_demand, always = _available_group_sets(
        configured_tools,
        groups,
        session.loaded_group_ids,
        function_tools_supported=function_tools_supported,
        group_loader_supported=group_loader_supported,
        tool_available=tool_available,
        request_tool_available=admission.request_tool_available,
    )

    def prospective_tools(loaded_ids: set[str]) -> list[dict[str, Any]]:
        if admission.max_tools is None or configured_tools is None:
            return []
        effective, _ = _select_function_tools(
            configured_tools, groups, loaded_ids, available_names, on_demand
        )
        return admission.admit([*effective, *(integration_tools or ())])

    def loadable_groups(
        loaded_ids: set[str], admitted: list[dict[str, Any]]
    ) -> list[str]:
        remaining = on_demand.keys() - loaded_ids
        if not admission.loader_available or not remaining:
            return []
        if admission.max_tools is None or configured_tools is None:
            return sorted(remaining)
        if not any(map(is_function_group_loader, admitted)):
            return []
        return sorted(
            group_id
            for group_id in remaining
            if admission.fits(prospective_tools(loaded_ids | {group_id}))
        )

    if catalogue_only:
        current_ids = session.loaded_group_ids
        eligible = set(loadable_groups(current_ids, prospective_tools(current_ids)))
        return {
            "catalogue": build_loader_tool(
                [group for group in groups if group["id"] in eligible]
            )
            if eligible
            else None
        }

    if (
        not isinstance(requested, list)
        or not requested
        or not all(isinstance(item, str) for item in requested)
    ):
        return {
            "status": "error",
            "error": "groups must be a non-empty array of group IDs",
            "loadable_groups": loadable_groups(
                session.loaded_group_ids, prospective_tools(session.loaded_group_ids)
            ),
        }

    loaded: list[str] = []
    prospective = session.loaded_group_ids.copy()
    already_loaded: list[str] = []
    already_available: list[str] = []
    unknown: list[str] = []
    for group_id in dict.fromkeys(requested):
        if group_id in prospective and group_id in on_demand:
            already_loaded.append(group_id)
        elif group_id in on_demand:
            prospective.add(group_id)
            loaded.append(group_id)
        elif group_id in always:
            already_available.append(group_id)
        else:
            unknown.append(group_id)
    session.last_active = time.monotonic()
    admitted = prospective_tools(prospective)
    if configured_tools is not None and not admission.fits(admitted):
        return {
            "status": "error",
            "error": (
                "Loading these groups exceeds the provider's "
                f"{admission.max_tools}-tool limit"
            ),
        }
    session.loaded_group_ids.update(loaded)
    return {
        "status": "success" if not unknown else "partial" if loaded else "error",
        "loaded": loaded,
        "already_loaded": already_loaded,
        "already_available": already_available,
        "unknown": unknown,
        "loadable_groups": loadable_groups(prospective, admitted),
    }
