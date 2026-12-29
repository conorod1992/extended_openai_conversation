"""Live, request-owned adapters for Home Assistant LLM capabilities.

Platform identity is (API surface, contributor domain, native name). Opaque API
identity additionally pins the tool implementation class: HA exposes no contributor
registry for those APIs. Ambiguous native names are unavailable, never first-wins.
No API, tool, context or schema is persisted by this module.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
from types import ModuleType
from typing import Any

from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers import entity_registry as er, intent, llm
from homeassistant.helpers.importlib import async_import_module

from .const import DOMAIN
from .exceptions import EffectOutcomeUnknown, EffectReplayBlocked
from .function_execution import validate_provider_spec
from .function_tool_recovery import should_report_uncertain_effects
from .ha_mcp_compat import MCPSource, core_mcp_source, still_bound
from .ha_tool_result_compat import HAToolResultError, execution_tool_result
from .local_intents import CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI
from .operational_errors import log_handled_failure
from .read_only import read_only_enabled
from .schema_errors import SCHEMA_ERRORS
from .strict_json import has_surrogate
from .template_diagnostics import private_template_diagnostics

_LOGGER = logging.getLogger(__name__)
TOOL_TYPE = "ha_llm"
_TIMER_COMMAND_ARGUMENT = "conversation_command"
_TIMER_ONLY_DESCRIPTION = "Start an ordinary Home Assistant timer."
_NATIVE_COMMAND_TOOL = "homeassistant.components.intent.llm.ScheduleCommandTool"
_DELAYED_ROUTING = (
    "The assistant preference Send delayed actions to Function Tools is enabled. "
    "This rule takes precedence over Home Assistant tool instructions for "
    "delayed actions. "
    "For a new delayed action, including in a follow-up, use "
    "a suitable EOAI Function Tool with timing.mode delay or at, or with a positive "
    "legacy delay, or load its Function Group "
    "if available. If a requested delayed action has not already been scheduled "
    "and no suitable tool is available for it, explain that it cannot be scheduled. "
    "For a delayed action, never execute immediately, substitute a timer, create an "
    "automation, or use Home Assistant's delayed conversation commands. "
    "Only confirm scheduling when the Function Tool reports a saved action ID for that action. "
    "Use that receipt even if scheduling tools are no longer available. "
    "Use the normal tools for immediate actions and other requests. "
    "Continue to use Home Assistant timer tools for ordinary timers and timer management."
)
_REFERENCE_FIELDS = frozenset(
    {"type", "source_type", "source_id", "api_id", "tool_name"}
)


def compatible_to_openapi(
    schema: Any,
    *args: Any,
    custom_serializer: Callable[[Any], Any] | None = None,
    **kwargs: Any,
) -> Any:
    """Bridge HA schema converters and serializer sentinels without patching HA."""
    from voluptuous_openapi import (
        UNSUPPORTED as voluptuous_unsupported,
        convert as voluptuous_convert,
    )

    existing = getattr(llm, "to_openapi", None)
    try:
        import probatio
    except ImportError:
        converter = existing or voluptuous_convert
        return converter(schema, *args, custom_serializer=custom_serializer, **kwargs)

    if existing is not None:
        converter = existing
        target_unsupported = probatio.UNSUPPORTED
        foreign_unsupported = voluptuous_unsupported
    elif isinstance(schema, probatio.Schema):
        converter = probatio.to_openapi
        target_unsupported = probatio.UNSUPPORTED
        foreign_unsupported = voluptuous_unsupported
    else:
        converter = voluptuous_convert
        target_unsupported = voluptuous_unsupported
        foreign_unsupported = probatio.UNSUPPORTED

    if custom_serializer is None:
        return converter(schema, *args, custom_serializer=None, **kwargs)

    def compatible_serializer(value: Any) -> Any:
        result = custom_serializer(value)
        if result is foreign_unsupported:
            return target_unsupported
        return result

    return converter(schema, *args, custom_serializer=compatible_serializer, **kwargs)


def is_ha_tool(tool: Mapping[str, Any]) -> bool:
    """Identify externally owned references without interpreting their names."""
    function = tool.get("function")
    return isinstance(function, Mapping) and function.get("type") == TOOL_TYPE


def validate_reference(value: Any) -> dict[str, str]:
    """Validate an explicit reference, including references currently unavailable."""
    if not isinstance(value, dict) or set(value) != _REFERENCE_FIELDS:
        raise ValueError(
            "HA tool references require type, source_type, source_id, api_id and tool_name"
        )
    for key, item in value.items():
        if (
            not isinstance(item, str)
            or not item.strip()
            or len(item) > 512
            or "*" in item
            or has_surrogate(item)
        ):
            raise ValueError(f"Invalid HA tool reference {key}")
    if value["type"] != TOOL_TYPE or value["source_type"] not in {"platform", "api"}:
        raise ValueError("Unsupported HA tool reference type")
    return dict(value)


def reference_key(reference: Mapping[str, str]) -> str:
    """Encode identity independently of display labels or provider aliases."""
    return json.dumps(
        dict(reference), sort_keys=True, ensure_ascii=True, separators=(",", ":")
    )


def new_reference_tool(reference: dict[str, str], occupied: set[str]) -> dict[str, Any]:
    """Allocate a deterministic local catalogue ID, never a source wildcard."""
    reference = validate_reference(reference)
    identity = reference_key(reference)
    salt = 0
    while True:
        digest = hashlib.sha256(f"{identity}:{salt}".encode()).hexdigest()[:48]
        name = f"ha_{digest}"
        if name not in occupied:
            break
        salt += 1
    occupied.add(name)
    return {"spec": {"name": name}, "function": reference, "enabled": True}


def _implementation(tool: llm.Tool) -> str:
    cls = type(tool)
    return f"{cls.__module__}.{cls.__qualname__}"


def _validate_schema_structure(schema: Any) -> None:
    """Check schema positions without interpreting HA-owned constraints or annotations."""
    if isinstance(schema, bool):
        return
    if not isinstance(schema, Mapping):
        raise ValueError("HA tool schema nodes must be objects or booleans")

    if "type" in schema:
        types = schema["type"]
        types = types if isinstance(types, list) else [types]
        if not types or any(
            item
            not in ("array", "boolean", "integer", "null", "number", "object", "string")
            for item in types
        ):
            raise ValueError("HA tool schema must declare valid JSON types")
    if "required" in schema:
        required = schema["required"]
        if not isinstance(required, list) or not all(
            isinstance(name, str) for name in required
        ):
            raise ValueError("HA tool required properties must be a list of names")

    for key in (
        "properties",
        "patternProperties",
        "$defs",
        "definitions",
        "dependentSchemas",
    ):
        if key in schema:
            children = schema[key]
            if not isinstance(children, dict):
                raise ValueError(f"HA tool schema {key} must map names to schemas")
            for child in children.values():
                _validate_schema_structure(child)

    for key in ("allOf", "anyOf", "oneOf", "prefixItems", "items"):
        if key in schema:
            children = schema[key]
            if key == "items" and not isinstance(children, list):
                # Accept both the current schema form and legacy tuple schemas.
                _validate_schema_structure(children)
                continue
            if not isinstance(children, list) or not children:
                raise ValueError(
                    f"HA tool schema {key} must be a nonempty schema array"
                )
            for child in children:
                _validate_schema_structure(child)

    for key in (
        "additionalItems",
        "additionalProperties",
        "contains",
        "else",
        "if",
        "not",
        "propertyNames",
        "then",
        "unevaluatedItems",
        "unevaluatedProperties",
    ):
        if key in schema:
            _validate_schema_structure(schema[key])


def _schema(tool: llm.Tool, serializer: Callable[[Any], Any] | None) -> dict[str, Any]:
    # Core migrated from voluptuous-openapi to probatio in 2026. Both converters
    # must receive the source serializer (not a separately reconstructed schema).
    parameters = compatible_to_openapi(tool.parameters, custom_serializer=serializer)
    if not isinstance(parameters, Mapping) or parameters.get("type") != "object":
        raise ValueError("HA tool parameters must describe an object")
    return dict(parameters)


def preview_context(
    hass: HomeAssistant,
    user_id: str | None,
    *,
    device_id: str | None = None,
    subentry_id: str | None = None,
) -> llm.LLMContext:
    """Describe a conversation for tool discovery, never for tool dispatch."""
    agent_id = None
    if subentry_id is not None and (registry := hass.data.get(er.DATA_REGISTRY)):
        agent_id = registry.async_get_entity_id(
            conversation.DOMAIN, DOMAIN, subentry_id
        )
    return conversation.ConversationInput(
        text="",
        context=Context(user_id=user_id),
        conversation_id=None,
        language=hass.config.language,
        device_id=device_id,
        satellite_id=None,
        agent_id=agent_id or conversation.HOME_ASSISTANT_AGENT,
    ).as_llm_context(DOMAIN)


@dataclass(slots=True)
class LiveTool:
    """One capability owned exclusively by the current request."""

    reference: dict[str, str]
    tool: llm.Tool
    instance: llm.APIInstance
    source_label: str
    prompt: str
    spec: dict[str, Any]
    timer_only: bool = False
    delayed_command_blocked: bool = False
    mcp_original: llm.Tool | None = None

    @property
    def is_native_delayed_command(self) -> bool:
        """Identify HA's dedicated scheduling capability by its native implementation."""
        return (
            self.reference["api_id"] == llm.LLM_API_ASSIST
            and _implementation(self.tool) == _NATIVE_COMMAND_TOOL
        )

    def restrict_delayed_commands(self) -> LiveTool:
        """Restrict the native HA scheduling paths for this request."""
        if self.is_native_delayed_command:
            return replace(self, delayed_command_blocked=True)
        native_name = getattr(self.tool, "intent_type", self.reference["tool_name"])
        # Older IntentTool dispatches by its native name. Newer HA stores the
        # intent_type separately and can prefix the tool name by integration.
        if not isinstance(self.tool, llm.IntentTool) or native_name not in {
            intent.INTENT_START_TIMER,
            f"intent__{intent.INTENT_START_TIMER}",
        }:
            return self
        spec = deepcopy(self.spec)
        spec["description"] = _TIMER_ONLY_DESCRIPTION
        parameters = spec.get("parameters", {})
        properties = parameters.get("properties")
        if isinstance(properties, dict):
            properties.pop(_TIMER_COMMAND_ARGUMENT, None)
        if isinstance(required := parameters.get("required"), list):
            parameters["required"] = [
                name for name in required if name != _TIMER_COMMAND_ARGUMENT
            ]
        return replace(self, spec=spec, timer_only=True)

    @private_template_diagnostics
    async def async_call(self, tool_input: llm.ToolInput) -> Any:
        """Validate with HA's authoritative schema, then dispatch exactly once."""
        matches = [tool for tool in self.instance.tools if tool.name == self.tool.name]
        if (
            len(matches) != 1
            or matches[0] is not self.tool
            or (
                self.mcp_original is not None
                and not still_bound(
                    self.instance, self.tool, self.mcp_original, self.reference
                )
            )
        ):
            raise HomeAssistantError("HA tool changed before dispatch")
        if self.delayed_command_blocked:
            raise HomeAssistantError("Use an EOAI Function Tool for delayed actions")
        raw_args = tool_input.tool_args
        if not isinstance(raw_args, Mapping):
            raise HomeAssistantError(
                "Home Assistant tool arguments do not match the requested schema"
            )
        if self.timer_only and _TIMER_COMMAND_ARGUMENT in raw_args:
            raise HomeAssistantError(
                "Use an EOAI Function Tool for delayed actions. This Home Assistant tool starts ordinary timers."
            )
        original_args = deepcopy(dict(raw_args))
        try:
            args = self.tool.parameters(deepcopy(original_args))
        except SCHEMA_ERRORS:
            raise HomeAssistantError(
                "Home Assistant tool arguments do not match the requested schema"
            ) from None
        from .execution_outcomes import (
            execution_completed,
            execution_prepared,
            execution_started,
        )

        execution_prepared(args, ha_parameters=self.tool.parameters)
        receipt = execution_started(
            kind="ha_tool", prepared={"reference": self.reference, "arguments": args}
        )
        try:
            result = await self.instance.async_call_tool(
                # Schema transformations need not be idempotent (named colours
                # become RGBColor). HA owns validation of the dispatched input.
                llm.ToolInput(
                    tool_name=self.tool.name, tool_args=original_args, id=tool_input.id
                )
            )
            # An error envelope can follow partial effects too.
            result = execution_tool_result(result)
        except EffectOutcomeUnknown, EffectReplayBlocked:
            raise
        except Exception as error:
            if (
                receipt is not None
                and receipt.outcome == "uncertain"
                and should_report_uncertain_effects()
            ):
                log_handled_failure(_LOGGER, "HA tool acknowledgement failed", error)
                raise EffectOutcomeUnknown() from None
            # HA-owned implementations can echo private configuration too.
            # Keep flagged data private until the shared model-result boundary.
            if isinstance(error, HAToolResultError):
                raise
            from .public_errors import sanitize_backend_error

            public = sanitize_backend_error(error)
            if public is not error:
                log_handled_failure(_LOGGER, "HA tool backend failed", error)
                raise public from None
            raise
        execution_completed(receipt)
        return result


@dataclass(slots=True)
class ToolSnapshot:
    """A bounded discovery result, never stored on a shared entity."""

    tools: dict[str, LiveTool] = field(default_factory=dict)
    unavailable_sources: list[str] = field(default_factory=list)
    caller_provided: bool = False
    caller_prompt: str = ""
    use_eoai_delayed_actions: bool = False
    require_positive_delay: bool = False
    registered_apis: int = 0
    denied_sources: int = 0
    invalid_tools: int = 0
    ambiguous_tools: int = 0

    def source_failed(self, source: str, error: Exception) -> None:
        """Distinguish explicit HA authorization failures without exporting errors."""
        self.unavailable_sources.append(source)
        if isinstance(error, Unauthorized):
            self.denied_sources += 1

    def with_delayed_action_preference(
        self, options: Mapping[str, Any]
    ) -> ToolSnapshot:
        """Apply the selected assistant's policy to a request-owned snapshot."""
        if (
            self.caller_provided
            or read_only_enabled(options)
            or not options.get(CONF_LOCAL_INTENT_DELAYED_COMMANDS_TO_AI)
        ):
            return self
        return replace(
            self,
            tools={
                key: live.restrict_delayed_commands()
                for key, live in self.tools.items()
                if not live.is_native_delayed_command
            },
            use_eoai_delayed_actions=True,
        )

    @staticmethod
    def delayed_action_tool_available(tool: dict[str, Any]) -> bool:
        """Return whether a tool is available during a recognised delayed command."""
        from .action_timing import uses_action_timing
        from .function_execution import supports_function_tool_delay
        from .function_tool_policy import is_integration_owned_read_only_tool

        return (
            tool.get("function", {}).get("type") == "function_group_loader"
            or is_integration_owned_read_only_tool(tool)
            or (
                not is_ha_tool(tool)
                and (
                    uses_action_timing(tool)
                    or supports_function_tool_delay(tool.get("spec", {}))
                )
            )
        )

    def project(self, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Keep saved references intact while replacing only live runtime specs."""
        result = []
        for configured in tools:
            if not is_ha_tool(configured):
                result.append(configured)
                continue
            live = self.tools.get(reference_key(configured["function"]))
            result.append(
                {
                    **configured,
                    "spec": {
                        **(live.spec if live else {}),
                        "name": configured["spec"]["name"],
                    },
                    "ha_available": live is not None,
                }
            )
        return result

    def prompt_for(self, tools: list[dict[str, Any]]) -> str:
        """Include intact source prompts only for effectively visible tools."""
        prompts: dict[str, None] = (
            {self.caller_prompt: None} if self.caller_prompt else {}
        )
        aliases = []
        for tool in tools:
            if is_ha_tool(tool) and (
                live := self.tools.get(reference_key(tool["function"]))
            ):
                aliases.append(
                    f"{live.source_label}: {live.reference['tool_name']} = {tool['spec']['name']}"
                )
                if live.prompt:
                    prompts[live.prompt] = None
        if aliases:
            prompts[
                "HA tool names in this request (source name = callable name):\n"
                + "\n".join(aliases)
            ] = None
        if self.use_eoai_delayed_actions:
            from .action_timing import uses_action_timing
            from .function_execution import supports_function_tool_delay

            prompts[_DELAYED_ROUTING] = None
            if self.require_positive_delay:
                prompts[
                    "Home Assistant recognised the current request as a delayed action. "
                    "Any Function Tool used to perform that action must include a positive delay "
                    "or use timing.mode delay or at."
                ] = None
            if not any(
                tool.get("function", {}).get("type") == "function_group_loader"
                or (
                    not is_ha_tool(tool)
                    and (
                        uses_action_timing(tool)
                        or supports_function_tool_delay(tool.get("spec", {}))
                    )
                )
                for tool in tools
            ):
                prompts[
                    "No delay-capable EOAI Function Tool is available in this request."
                ] = None
        return "\n".join(prompts)


_ACTIVE: ContextVar[ToolSnapshot | None] = ContextVar(
    "extended_openai_ha_tools", default=None
)


@contextmanager
def tool_snapshot_scope(snapshot: ToolSnapshot) -> Iterator[None]:
    """Isolate discovery/requests, including exception and cancellation cleanup."""
    token = _ACTIVE.set(snapshot)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def current_snapshot() -> ToolSnapshot:
    return _ACTIVE.get() or ToolSnapshot()


def caller_api_tools(
    instance: llm.APIInstance,
) -> tuple[ToolSnapshot, list[dict[str, Any]]]:
    """Adapt an AI Task caller's already assembled API without registering it."""
    snapshot = ToolSnapshot(
        caller_provided=True,
        caller_prompt=(instance.api_prompt or "") if not instance.tools else "",
    )
    _add_tools(
        snapshot,
        instance,
        source_type="api",
        source_id=None,
        source_label=instance.api.name,
        prompt=instance.api_prompt,
    )
    occupied: set[str] = set()
    tools = [
        new_reference_tool(live.reference, occupied) for live in snapshot.tools.values()
    ]
    return snapshot, snapshot.project(tools)


def _add_tools(
    snapshot: ToolSnapshot,
    instance: llm.APIInstance,
    *,
    source_type: str,
    source_id: str | None,
    source_label: str,
    prompt: str,
    api_id: str | None = None,
    mcp: MCPSource | None = None,
) -> None:
    tools = [
        (tool, getattr(tool, "name", None), mcp.original(tool) if mcp else None)
        for tool in instance.tools
    ]
    names = Counter(name for _, name, _ in tools if isinstance(name, str))
    # Distinct wrapper names can still map to the same saved MCP reference.
    originals = Counter(item.name for _, _, item in tools if item is not None)
    for tool, name, original in tools:
        if original is None and (
            mcp is not None
            or (not snapshot.caller_provided and isinstance(tool, llm.NamespacedTool))
        ):
            # Core's merged names use display labels. They are useful within an
            # AI Task exchange but must never become saved external identities.
            snapshot.ambiguous_tools += 1
            continue
        if not isinstance(name, str):
            snapshot.invalid_tools += 1
            continue
        if names[name] != 1 or (original is not None and originals[original.name] != 1):
            snapshot.ambiguous_tools += 1
            continue
        reference = {
            "type": TOOL_TYPE,
            "source_type": source_type,
            "source_id": mcp.source_id if mcp else source_id or _implementation(tool),
            "api_id": api_id if api_id is not None else instance.api.id,
            "tool_name": original.name if original is not None else name,
        }
        try:
            validate_reference(reference)
            description = tool.description
            if description is not None and not isinstance(description, str):
                raise ValueError("HA tool description must be text")
            spec = {
                "description": description if description is not None else "",
                "parameters": _schema(tool, instance.custom_serializer),
                "strict": False,
            }
            validate_provider_spec(spec)
            _validate_schema_structure(spec["parameters"])
        except Exception:
            snapshot.invalid_tools += 1
            _LOGGER.warning("HA LLM tool schema unavailable from %s", source_label)
            continue
        snapshot.tools[reference_key(reference)] = LiveTool(
            reference, tool, instance, source_label, prompt, spec, mcp_original=original
        )


async def async_discover(
    hass: HomeAssistant,
    context: llm.LLMContext,
    references: list[dict[str, str]] | None = None,
) -> ToolSnapshot:
    """Resolve selected sources with real context; None means management preview.

    The platform registry is intentionally isolated here. Core's public assembled
    result loses source attribution and prompt boundaries. If its registry contract
    changes, platform references remain unavailable instead of remapping to APIs.
    """
    snapshot = ToolSnapshot()
    selected = (
        None if references is None else {reference_key(ref) for ref in references}
    )
    api_ids = None if references is None else {ref["api_id"] for ref in references}
    if api_ids == set():
        return snapshot
    llm_component: ModuleType | None
    try:
        # Core's component only exists from HA 2026.8. The helper API above is
        # older and remains available without registering a manifest dependency.
        llm_component = await async_import_module(hass, "homeassistant.components.llm")
    except ImportError:
        llm_component = None
    apis = llm.async_get_apis(hass)
    for api in apis:
        if isinstance(api, llm.MergedAPI):
            continue
        if api_ids is not None and api.id not in api_ids:
            continue
        snapshot.registered_apis += 1
        # Only Core's exact Assist implementation is assembled directly from
        # contributor platforms. Opaque custom APIs keep their own assembly path.
        if llm_component is not None and type(api) is getattr(
            llm_component, "AssistAPI", None
        ):
            try:
                if getattr(api, "requires_admin", False):
                    # Platform attribution must not bypass an API-level gate.
                    async with asyncio.timeout(15):
                        await llm.async_get_api(hass, api.id, context)
                registry = hass.data.get(llm_component.DATA_PLATFORMS)
                if registry is None:
                    raise HomeAssistantError("LLM platform registry unavailable")
                async with asyncio.timeout(15):
                    platforms = await registry.async_get_platforms()
                contributors = sorted(platforms.items())
            except Exception as err:
                snapshot.source_failed(api.id, err)
                continue
            for domain, platform in contributors:
                if references is not None and not any(
                    ref["source_type"] == "platform"
                    and ref["source_id"] == domain
                    and ref["api_id"] == api.id
                    for ref in references
                ):
                    continue
                try:
                    result = platform.async_get_tools(hass, context, api.id)
                    if result is None:
                        continue
                    instance = llm.APIInstance(
                        api=api,
                        api_prompt=result.prompt or "",
                        llm_context=context,
                        tools=list(result.tools),
                        custom_serializer=llm.selector_serializer,
                    )
                    _add_tools(
                        snapshot,
                        instance,
                        source_type="platform",
                        source_id=domain,
                        source_label=f"{domain} · {api.name}",
                        prompt=result.prompt or "",
                    )
                except Exception as err:
                    snapshot.source_failed(f"{api.id}/{domain}", err)
            continue
        try:
            async with asyncio.timeout(15):
                # The public entry point enforces API-level authorization on
                # newer HA, and is also available on our oldest supported HA.
                instance = await llm.async_get_api(hass, api.id, context)
            mcp = core_mcp_source(api)
            if mcp is not None and instance.api is not api:
                raise HomeAssistantError("MCP source changed during discovery")
            # Some third-party APIs reuse an instance. Never mutate it or accept a
            # cached administrator context as the authority for this request.
            instance = replace(
                instance, llm_context=context, tools=list(instance.tools)
            )
            _add_tools(
                snapshot,
                instance,
                source_type="api",
                source_id=None,
                source_label=f"{api.name} ({api.id})",
                prompt=instance.api_prompt,
                api_id=api.id,
                mcp=mcp,
            )
        except Exception as err:
            snapshot.source_failed(api.id, err)
    if selected is not None:
        snapshot.tools = {
            key: live for key, live in snapshot.tools.items() if key in selected
        }
    return snapshot
