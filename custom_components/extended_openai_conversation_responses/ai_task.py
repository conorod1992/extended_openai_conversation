"""AI Task integration for Extended OpenAI Conversation (Responses)."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
import logging
import math
from typing import TYPE_CHECKING, Any, Protocol

from openai import OpenAIError
import voluptuous as vol

from homeassistant.components import ai_task, conversation
from homeassistant.components.ai_task.const import DEFAULT_SYSTEM_PROMPT
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.json import json_bytes

from .ai_evaluation import async_evaluate_task, supports_evaluation
from .assistant_response import final_assistant_answer
from .debug import record_current_provider_failure, request_debug_trace
from .entity import (
    ExtendedOpenAIBaseLLMEntity,
    _make_schema_nullable,
    _serialize_structured_output,
)
from .exceptions import StructuredOutputsUnavailable
from .ha_llm_tools import ToolSnapshot, caller_api_tools, tool_snapshot_scope
from .ha_schema import SchemaValidator
from .operational_errors import log_handled_failure
from .provider_errors import (
    PREVIOUS_CONNECTION_FAILURE,
    log_provider_failure,
    provider_authentication_snapshot,
    provider_failure_is_current,
    provider_user_message,
    request_reauthentication,
)
from .request_context import conversation_invocation
from .schema_errors import SCHEMA_ERRORS
from .schema_normalization import normalize_exclusive_bounds
from .strict_json import strict_json_loads
from .tool_replay_guard import (
    clear_unacknowledged_calls,
    remember_unacknowledged_calls,
    turn_action_receipt,
)

_LOGGER = logging.getLogger(__name__)


class _PlanValidator(Protocol):
    """Check a candidate against a caller branch without coercing the result."""

    def is_valid(self, value: object, /) -> bool: ...


@dataclass(slots=True)
class _OptionalNullPlan:
    """Retain caller field semantics once, including alternative branches."""

    optional_nonnullable: frozenset[str]
    properties: dict[str, _OptionalNullPlan]
    items: _OptionalNullPlan | None
    alternatives: list[_OptionalNullPlan] = field(default_factory=list)
    validator: _PlanValidator | None = None
    reference: _OptionalNullPlan | None = None

    def apply(self, data: Any) -> tuple[Any, int]:
        """Return cleaned data and a count of removed placeholders."""
        if self.validator is not None and self.validator.is_valid(data):
            return data, 0
        removed = 0
        if self.reference is not None:
            data, removed = self.reference.apply(data)
        if isinstance(data, dict):
            cleaned = {}
            for key, value in data.items():
                if value is None and key in self.optional_nonnullable:
                    removed += 1
                    continue
                if key in self.properties:
                    value, count = self.properties[key].apply(value)
                    removed += count
                cleaned[key] = value
            data = cleaned
        elif isinstance(data, list) and self.items is not None:
            cleaned_items = []
            for item in data:
                value, count = self.items.apply(item)
                cleaned_items.append(value)
                removed += count
            data = cleaned_items

        if self.validator is None or self.validator.is_valid(data):
            return data, removed
        # Try alternatives independently. Applying every branch in succession
        # would erase nulls legitimately accepted by a different branch.
        candidates = []
        for branch in self.alternatives:
            candidate, count = branch.apply(data)
            if self.validator.is_valid(candidate):
                candidates.append((candidate, count))
        if candidates:
            candidate, count = min(candidates, key=lambda item: item[1])
            return candidate, removed + count
        # Leave invalid data for the authoritative caller validator to reject.
        return data, removed


def _caller_object_fields(
    schema: dict[str, Any],
) -> tuple[dict[str, Any], set[str]]:
    """Combine intersected fields without making a required null removable."""
    properties = dict(schema.get("properties", {}))
    required = set(schema.get("required", []))
    for branch in schema.get("allOf", []):
        branch_properties, branch_required = _caller_object_fields(branch)
        required.update(branch_required)
        for key, value in branch_properties.items():
            properties[key] = (
                {"allOf": [properties[key], value]} if key in properties else value
            )
    return properties, required


def _optional_null_plan(
    schema: dict[str, Any],
    *,
    root: dict[str, Any] | None = None,
    memo: dict[int, _OptionalNullPlan] | None = None,
    validator: Any = None,
    resolver: Any = None,
) -> _OptionalNullPlan:
    from jsonschema.validators import validator_for
    from referencing import Resource
    from referencing.jsonschema import DRAFT202012, specification_with

    root = schema if root is None else root
    memo = {} if memo is None else memo
    if id(schema) in memo:
        return memo[id(schema)]
    validator = validator_for(root)(root) if validator is None else validator
    specification = specification_with(root.get("$schema", ""), default=DRAFT202012)
    if resolver is None:
        # Keep the validator's existing registry/retrieval behavior as well as
        # its root resource. jsonschema uses this resolver for descend itself.
        resolver = validator._resolver

    class ScopedValidator:
        """Validate a branch with the same resource scope used by its plan."""

        def is_valid(self, data: object) -> bool:
            return (
                next(validator.descend(data, schema, resolver=resolver), None) is None
            )

    def child(
        value: dict[str, Any], *, resolved_scope: Any = None
    ) -> _OptionalNullPlan:
        child_resolver = (
            resolved_scope
            if resolved_scope is not None
            else resolver.in_subresource(
                Resource.from_contents(value, default_specification=specification)
            )
        )
        return _optional_null_plan(
            value, root=root, memo=memo, validator=validator, resolver=child_resolver
        )

    def allows_null(value: dict[str, Any]) -> bool:
        child_resolver = resolver.in_subresource(
            Resource.from_contents(value, default_specification=specification)
        )
        return (
            next(validator.descend(None, value, resolver=child_resolver), None) is None
        )

    properties, required = _caller_object_fields(schema)
    plan = _OptionalNullPlan(
        optional_nonnullable=frozenset(
            key
            for key, value in properties.items()
            if key not in required and not allows_null(value)
        ),
        properties={},
        items=None,
    )
    memo[id(schema)] = plan

    reference = schema.get("$ref")
    if isinstance(reference, str) and reference.startswith("#"):
        # A local pointer belongs to the nearest resource, which can be a nested
        # $id. lookup also retains that scope when a pointer enters a resource.
        resolved = resolver.lookup(reference)
        if isinstance(resolved.contents, dict):
            plan.reference = child(resolved.contents, resolved_scope=resolved.resolver)
    plan.properties = {key: child(value) for key, value in properties.items()}
    if isinstance(schema.get("items"), dict):
        plan.items = child(schema["items"])
    for keyword in ("anyOf", "oneOf"):
        for branch in schema.get(keyword, []):
            plan.alternatives.append(child(branch))
    if plan.alternatives or "allOf" in schema:
        # Imported only for composed AI Task schemas, never ordinary tool calls.
        plan.validator = ScopedValidator()
    return plan


def _normalize_caller_nullable(schema: dict[str, Any]) -> None:
    """Express OpenAPI nullable for branch validation without adding placeholders."""
    normalize_exclusive_bounds(schema)
    if schema.pop("nullable", False):
        _make_schema_nullable(schema)
    for keyword in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(keyword, []):
            _normalize_caller_nullable(branch)
    for value in schema.get("properties", {}).values():
        _normalize_caller_nullable(value)
    for keyword in ("$defs", "definitions"):
        for value in schema.get(keyword, {}).values():
            if isinstance(value, dict):
                _normalize_caller_nullable(value)
    if isinstance(schema.get("items"), dict):
        _normalize_caller_nullable(schema["items"])


def _caller_null_plan(structure: Any) -> _OptionalNullPlan | None:
    """Use the caller's actual union semantics when its schema is inspectable."""
    # Voluptuous Any stores its containing Schema in .schema after compilation;
    # that is context, rather than the union's own source definition.
    union = isinstance(structure, vol.Any)
    source = structure if union else getattr(structure, "schema", structure)
    required = bool(getattr(structure, "required", False))
    extra = getattr(structure, "extra", vol.PREVENT_EXTRA)
    if union:
        extra = getattr(
            structure,
            "_extra",
            getattr(getattr(structure, "schema", None), "extra", extra),
        )
    if isinstance(source, vol.Schema):
        return _caller_null_plan(source)
    if isinstance(source, vol.Any):
        required = bool(source.required)
    if not isinstance(source, (dict, list, vol.Any)):
        return None

    class CallerValidator:
        def is_valid(self, value: object) -> bool:
            try:
                vol.Schema(source, required=required, extra=extra)(deepcopy(value))
            except SCHEMA_ERRORS:
                return False
            return True

    def child(value: object) -> _OptionalNullPlan | None:
        if isinstance(value, (vol.Schema, vol.Any)):
            return _caller_null_plan(value)
        return _caller_null_plan(vol.Schema(value, required=required, extra=extra))

    properties = {}
    optional = set()
    items = None
    alternatives = []
    if isinstance(source, dict):
        for marker, value in source.items():
            key = getattr(marker, "schema", marker)
            if not isinstance(key, str):
                continue
            try:
                vol.Schema(value)(None)
            except SCHEMA_ERRORS:
                if isinstance(marker, vol.Optional) or (
                    not required and not isinstance(marker, vol.Required)
                ):
                    optional.add(key)
            plan = child(value)
            if plan is not None:
                properties[key] = plan
    elif isinstance(source, list) and source:
        if len(source) == 1:
            items = child(source[0])
        else:

            class ListItemValidator:
                def is_valid(self, value: object) -> bool:
                    # Legacy Voluptuous lists can stop at a deeper branch error;
                    # they do not always have Any's alternative semantics.
                    return CallerValidator().is_valid([value])

            items = _OptionalNullPlan(
                frozenset(),
                {},
                None,
                [plan for value in source if (plan := child(value)) is not None],
                ListItemValidator(),
            )
    elif isinstance(source, vol.Any):
        alternatives = [
            plan for value in source.validators if (plan := child(value)) is not None
        ]
    return _OptionalNullPlan(
        frozenset(optional), properties, items, alternatives, CallerValidator()
    )


def _omit_optional_nulls(data: Any, schema: dict[str, Any]) -> Any:
    """Undo placeholders with a plan reused for every object in array items."""
    normalized = deepcopy(schema)
    _normalize_caller_nullable(normalized)
    return _optional_null_plan(normalized).apply(data)[0]


def parse_ai_task_structured_response(
    text: str,
    structure: SchemaValidator | None = None,
    *,
    original_schema: dict[str, Any] | None = None,
) -> Any:
    """Parse and validate the caller's contract without exposing task contents."""
    try:
        data = strict_json_loads(text, reject_duplicate_keys=True)
    except ValueError, RecursionError:
        _LOGGER.error("Failed to parse structured AI Task JSON response")
        raise HomeAssistantError("Error with structured response") from None
    if original_schema is not None:
        projected = _omit_optional_nulls(data, original_schema)
        if structure is None:
            return projected
        try:
            return _validate_structured_response(projected, structure)
        except HomeAssistantError:
            # The converted schema can select another branch. Revisit the
            # original output so caller-required null values remain available.
            pass
    return _validate_with_caller_cleanup(data, structure)


def _require_serializable_response(data: Any) -> None:
    """Check the final result with Home Assistant's JSON encoder."""

    def require_finite(value: Any) -> None:
        # Caller selectors can coerce strings into numbers after JSON parsing.
        # The HA encoder silently maps nonfinite floats to null.
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Non-finite number in validated AI Task result")
        if isinstance(value, dict):
            for key, item in value.items():
                require_finite(key)
                require_finite(item)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for item in value:
                require_finite(item)

    try:
        json_bytes(data)
        require_finite(data)
    except TypeError, ValueError, RecursionError:
        raise HomeAssistantError(
            "AI Task result cannot be returned as Home Assistant JSON"
        ) from None


def _validate_with_caller_cleanup(data: Any, structure: SchemaValidator | None) -> Any:
    """Resolve projection ambiguities against the caller on the HA event loop."""
    try:
        return _validate_structured_response(data, structure)
    except HomeAssistantError:
        plan = _caller_null_plan(structure)
        if plan is None:
            raise
        return _validate_structured_response(plan.apply(data)[0], structure)


def _validate_structured_response(data: Any, structure: SchemaValidator | None) -> Any:
    """Keep the caller's authoritative HA validation on the event loop."""
    if structure is not None:
        try:
            return structure(data)
        except SCHEMA_ERRORS:
            # Selector errors may include model output. Expose a stable task
            # failure and keep validation details out of logs and public errors.
            raise HomeAssistantError(
                "AI Task result does not match the requested structure"
            ) from None
    return data


if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigSubentry

    from . import ExtendedOpenAIConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up AI Task entities."""
    for subentry in config_entry.subentries.values():
        if subentry.subentry_type != "ai_task_data":
            continue

        async_add_entities(
            [ExtendedOpenAITaskEntity(config_entry, subentry)],
            config_subentry_id=subentry.subentry_id,
        )


class ExtendedOpenAITaskEntity(
    ai_task.AITaskEntity,
    ExtendedOpenAIBaseLLMEntity,
):
    """Extended OpenAI AI Task entity."""

    def __init__(
        self, entry: ExtendedOpenAIConfigEntry, subentry: ConfigSubentry
    ) -> None:
        """Initialize the entity."""
        super().__init__(entry, subentry)
        self._attr_supported_features = (
            ai_task.AITaskEntityFeature.GENERATE_DATA
            | ai_task.AITaskEntityFeature.SUPPORT_ATTACHMENTS
        )

        if supports_evaluation(entry, subentry):
            self._attr_supported_features |= ai_task.AITaskEntityFeature.EVALUATE

    async def _async_evaluate(
        self, task: ai_task.EvaluationTask
    ) -> ai_task.EvaluationTaskResult:
        """Evaluate only the caller's state and images, outside the tool loop."""
        async with conversation_invocation():
            return await async_evaluate_task(self, task)

    async def _async_generate_data(
        self,
        task: ai_task.GenDataTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenDataTaskResult:
        """Own the invocation and opt-in diagnostics for one AI Task."""
        async with conversation_invocation():
            with request_debug_trace(self, task, chat_log.conversation_id) as trace:
                result = await ExtendedOpenAITaskEntity._async_generate_task_data(
                    self, task, chat_log
                )
                if trace is not None and not getattr(trace, "_invalidated", False):
                    trace.result = result
                return result

    async def _async_generate_task_data(
        self,
        task: ai_task.GenDataTask,
        chat_log: conversation.ChatLog,
    ) -> ai_task.GenDataTaskResult:
        # Core has already assembled a caller-supplied API with the task context.
        # Reuse our exchange/budget; never import this agent's custom Functions.
        snapshot, tools = (
            caller_api_tools(chat_log.llm_api)
            if chat_log.llm_api is not None
            else (ToolSnapshot(), [])
        )
        # Core prompt preparation and history pruning may replace these objects.
        existing_content = tuple(chat_log.content)
        existing_content_ids = {id(content) for content in existing_content}
        continuation_accepted = False
        provider_failure = None
        try:
            if chat_log.llm_api is not None:
                caller_instance = chat_log.llm_api
                # Ask Core to render its normal task baseline without source
                # prompts. Our per-round exposure now owns those intact fragments.
                # Retain the caller serializer for structured output conversion.
                await chat_log.async_provide_llm_data(
                    llm_context=caller_instance.llm_context,
                    user_llm_prompt=DEFAULT_SYSTEM_PROMPT,
                )
                chat_log.llm_api = caller_instance
            original_schema = (
                _serialize_structured_output(task.structure, chat_log.llm_api)
                if task.structure is not None
                else None
            )
            with tool_snapshot_scope(snapshot):
                authentication = provider_authentication_snapshot(
                    getattr(self, "entry", None)
                )
                await self._async_handle_chat_log(
                    chat_log,
                    function_tools=tools,
                    exposed_entities=[],
                    llm_context=chat_log.llm_api.llm_context
                    if chat_log.llm_api
                    else None,
                    structure_name=task.name,
                    structure=task.structure,
                    structure_schema=original_schema,
                    request_purpose="ai_task",
                )
            continuation_accepted = True
        except StructuredOutputsUnavailable:
            _LOGGER.warning(
                "AI Task entity=%s requires a model with native Structured Outputs. "
                "Review the Home Assistant automation trace.",
                self.entity_id,
            )
            raise
        except OpenAIError as err:
            from .model_lifecycle import record_entity_retirement_failure

            entry = getattr(self, "entry", None)
            request_reauthentication(self.hass, entry, err)
            record_current_provider_failure(err)
            message = (
                record_entity_retirement_failure(self, err, logger=_LOGGER)
                if provider_failure_is_current(entry, err)
                else PREVIOUS_CONNECTION_FAILURE
            )
            if message is None:
                log_provider_failure(
                    _LOGGER,
                    f"OpenAI AI Task request failed entity={self.entity_id}. Review the Home Assistant automation trace",
                    err,
                )
                message = provider_user_message(err)
            receipt = turn_action_receipt(self, chat_log, existing_content_ids)
            provider_failure = HomeAssistantError(
                f"{receipt} AI Task provider request failed: {message}".lstrip()
            )
        finally:
            if not continuation_accepted:
                remember_unacknowledged_calls(self, chat_log, existing_content_ids)
        if provider_failure is not None:
            raise provider_failure from None

        # The provider accepted the tool results. Output parsing below cannot
        # turn this completed continuation back into ambiguous execution history.
        clear_unacknowledged_calls(self, chat_log.conversation_id)

        from .model_lifecycle import clear_entity_retirement_failure

        clear_entity_retirement_failure(self, authentication=authentication)

        text = final_assistant_answer(
            chat_log.content, separator="" if task.structure else "\n\n"
        )
        if text is None:
            raise HomeAssistantError("AI Task completed without assistant output")

        # Handle structured output
        if not task.structure:
            return ai_task.GenDataTaskResult(
                conversation_id=chat_log.conversation_id,
                data=text,
            )

        # JSON parsing and schema branch matching touch only this response and
        # its schema snapshot. Large arrays must not stall HA's event loop.
        phase = "decode model JSON"
        try:
            raw = await asyncio.to_thread(parse_ai_task_structured_response, text)
            projected = (
                await asyncio.to_thread(_omit_optional_nulls, raw, original_schema)
                if original_schema is not None
                else raw
            )
            phase = "validate the requested structure"
            try:
                data = _validate_structured_response(projected, task.structure)
            except HomeAssistantError:
                data = _validate_with_caller_cleanup(raw, task.structure)
            phase = "encode the validated result"
            await asyncio.to_thread(_require_serializable_response, data)
        except HomeAssistantError as err:
            log_handled_failure(
                _LOGGER,
                f"AI Task entity={self.entity_id} could not {phase}. Review the Home Assistant automation trace",
                err,
            )
            raise

        return ai_task.GenDataTaskResult(
            conversation_id=chat_log.conversation_id,
            data=data,
        )
