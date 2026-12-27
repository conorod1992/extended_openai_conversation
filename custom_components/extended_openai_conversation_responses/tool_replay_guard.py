"""Prevent a lost provider continuation from replaying completed side effects."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import json
from typing import Any

import voluptuous as vol

from homeassistant.components import conversation
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

from .action_timing import model_timing_spec, parse_action_timing
from .const import DOMAIN
from .exceptions import (
    EffectReplayBlocked,
    FunctionValidationInfrastructureError,
    RepeatedRuleCommand,
)
from .execution_arguments import _ResponseIdentity, execution_identity
from .function_execution import (
    _schema_contains_pattern,
    _schema_without_patterns,
    async_validate_function_arguments,
    prepared_action_timing,
    retained_function_input,
    validate_function_arguments,
)
from .function_tool_policy import is_integration_owned_read_only_tool
from .function_tool_recovery import MalformedToolArguments
from .ha_tool_result_compat import is_tool_result_content
from .request_context import current_rule_handoff
from .schema_errors import SCHEMA_ERRORS

_MAX_AMBIGUOUS_CONVERSATIONS = 32
_MAX_RETIRED_CONVERSATIONS = 4096
_MAX_DISPATCH_RECORDS = 4096
_PRECISE_EFFECT_KINDS = {
    "ha_service",
    "automation_update",
    "broadcast",
    "file_write",
    "file_edit",
}


def _ha_schema_preserves_values(schema: Any, depth: int = 0) -> bool:
    """Recognize plain validation without re-running possibly stateful schemas."""
    if depth > 32:
        return False
    if any(schema is kind for kind in (str, int, float, bool, type(None))):
        return True
    if schema is None or type(schema) in (str, int, float, bool):
        return True
    if type(schema) is vol.Schema:
        return _ha_schema_preserves_values(schema.schema, depth + 1)
    if type(schema) is dict:
        return all(
            (
                type(key) is str
                or (
                    type(key) in (vol.Optional, vol.Required)
                    and type(key.schema) is str
                )
            )
            and _ha_schema_preserves_values(value, depth + 1)
            for key, value in schema.items()
        )
    if type(schema) is list:
        return all(_ha_schema_preserves_values(value, depth + 1) for value in schema)
    # Custom validators/coercions may happen to return an unchanged preview,
    # then change the actual native invocation. Equality alone proves nothing.
    return False


@dataclass
class ReplaySafetyState:
    """Bounded unresolved evidence; no live calls or invocation ownership."""

    effects: dict[str, set[str]] = field(default_factory=dict)
    schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    uncertain_tools: dict[str, set[str]] = field(default_factory=dict)
    retired_conversations: set[bytes] = field(default_factory=set)
    history_incomplete: bool = False
    acknowledged_conversations: dict[bytes, None] = field(default_factory=dict)


def get_agent_replay_safety(
    hass: Any, entry_id: str, subentry_id: str
) -> ReplaySafetyState:
    """Retain safety across ordinary reload; deletion owns final disposal."""
    owners: dict[tuple[str, str], ReplaySafetyState] = hass.data.setdefault(
        f"{DOMAIN}.replay_safety_states", {}
    )
    key = (entry_id, subentry_id)
    if key not in owners:
        owners[key] = ReplaySafetyState()
    return owners[key]


def replay_safety(entity: Any) -> ReplaySafetyState:
    """Use the bound agent owner, or local state for standalone/AI Task work."""
    state = getattr(entity, "_replay_safety", None)
    if not isinstance(state, ReplaySafetyState):
        state = entity._replay_safety = ReplaySafetyState()
    return state


def has_unacknowledged_calls(entity: Any, conversation_id: str) -> bool:
    return bool(replay_safety(entity).schemas.get(conversation_id))


def _retire_replay_history(entity: Any, conversation_id: str | None) -> None:
    """Keep bounded conservative evidence when precise history is discarded."""
    if conversation_id == "":
        return  # Independent deferred jobs have no failed provider continuation.
    state = replay_safety(entity)
    retired = state.retired_conversations
    digest = (
        hashlib.sha256(conversation_id.encode()).digest()
        if conversation_id is not None
        else None
    )
    if digest is not None:
        state.acknowledged_conversations.pop(digest, None)
    if digest is None or (
        digest not in retired and len(retired) >= _MAX_RETIRED_CONVERSATIONS
    ):
        state.history_incomplete = True
        if conversation_id is None:
            state.acknowledged_conversations.clear()
    else:
        retired.add(digest)


def _replay_history_incomplete(entity: Any, conversation_id: str) -> bool:
    state = replay_safety(entity)
    digest = hashlib.sha256(conversation_id.encode()).digest()
    return digest in state.retired_conversations or (
        state.history_incomplete and digest not in state.acknowledged_conversations
    )


def _forget_dispatch(entity: Any, key: int, *, retire: bool = False) -> None:
    """Dispose one call's bookkeeping together; unknown losses remain unsafe."""
    if (
        retire
        and key not in getattr(entity, "_read_only_tool_inputs", {})
        and getattr(entity, "_execution_tool_outcomes", {}).get(key) != "rejected"
    ):
        _retire_replay_history(
            entity, getattr(entity, "_dispatched_tool_conversations", {}).get(key)
        )
    for name in (
        "_dispatched_tool_inputs",
        "_dispatched_tool_signatures",
        "_dispatched_tool_conversations",
        "_read_only_tool_inputs",
        "_execution_tool_outcomes",
        "_execution_effect_receipts",
    ):
        getattr(entity, name, {}).pop(key, None)


@dataclass
class _EffectReplayScope:
    """A lease that expires even in task contexts inherited from the exchange."""

    entity: Any
    conversation_id: str
    active: bool = True


_effect_replay_scope: ContextVar[_EffectReplayScope | None] = ContextVar(
    "effect_replay_scope", default=None
)


@contextmanager
def bind_effect_replay_scope(
    entity: Any, conversation_id: str | None
) -> Iterator[None]:
    """Keep effect recovery local to one entity and conversation, including tasks."""
    scope = (
        _EffectReplayScope(entity, conversation_id)
        if isinstance(conversation_id, str) and conversation_id
        else None
    )
    token = _effect_replay_scope.set(scope)
    try:
        yield
    finally:
        if scope is not None:
            scope.active = False
        _effect_replay_scope.reset(token)


def with_effect_replay_scope(
    function: Callable[..., Awaitable[None]],
) -> Callable[..., Awaitable[None]]:
    @wraps(function)
    async def scoped(entity: Any, chat_log: Any, *args: Any, **kwargs: Any) -> None:
        with bind_effect_replay_scope(
            entity, getattr(chat_log, "conversation_id", None)
        ):
            await function(entity, chat_log, *args, **kwargs)

    return scoped


class UnidentifiableEffect(ValueError):
    """Prepared values cannot establish a reliable operation identity."""


def effect_signature(kind: str, prepared: Any) -> str:
    """Identify the actual prepared operation, independently of its wrapper."""

    from homeassistant.helpers.template import Template

    from .functions.base import _RuntimeFunctionConfig

    def canonical(value: Any) -> Any:
        if isinstance(value, _RuntimeFunctionConfig):
            # Match the source config, without copying hydrated HA objects or
            # retaining the shared arguments in every effect receipt.
            return canonical(value._persisted_config)
        if isinstance(value, Template):
            return {
                "template": [
                    type(value).__module__,
                    type(value).__qualname__,
                    value.template,
                ]
            }
        if isinstance(value, _ResponseIdentity):
            return {"response_path": value.path}
        if isinstance(value, MalformedToolArguments):
            return {
                "malformed_arguments": hashlib.sha256(
                    value.raw.encode("utf-8", "surrogatepass")
                ).hexdigest()
            }
        # HA/template preparation can produce mappings with non-string keys.
        # Preserve their types rather than failing sort_keys or conflating 1 and
        # "1". All mappings get a tagged representation, avoiding marker clashes.
        if type(value) is dict:
            pairs = [
                [
                    json.dumps(
                        [type(key).__module__, type(key).__qualname__, canonical(key)],
                        sort_keys=True,
                        ensure_ascii=False,
                        allow_nan=False,
                    ),
                    canonical(item),
                ]
                for key, item in value.items()
            ]
            return {"mapping": sorted(pairs, key=lambda pair: pair[0])}
        # A handler can observe container subclasses and their extra state.
        if type(value) is tuple:
            return {"tuple": [canonical(item) for item in value]}
        if type(value) is list:
            return [canonical(item) for item in value]
        if type(value) in (set, frozenset):
            items = [canonical(item) for item in value]
            return {
                type(value).__name__: sorted(
                    items,
                    key=lambda item: json.dumps(
                        item, sort_keys=True, separators=(",", ":")
                    ),
                )
            }
        if value is None or type(value) in (str, int, float, bool):
            # Handler-visible Python scalar types can be meaningful even when
            # JSON Schema considers two numeric representations equivalent.
            return [type(value).__name__, value]
        raise UnidentifiableEffect(type(value).__qualname__)

    try:
        encoded = json.dumps(
            [kind, canonical(prepared)],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError) as err:
        raise UnidentifiableEffect(
            "Prepared operation has no reliable identity"
        ) from err
    return hashlib.sha256(encoded).hexdigest()


def rule_power_key(effect: dict[str, Any]) -> str | None:
    """Compare single power commands without weakening the recovery ledger.

    Core may use TargetKey.ENTITY_ID and wrap light fields in params. Match
    only a bare power request across generic and domain-specific commands.
    Keep all other prepared data and the caller in the comparison.
    """
    data = effect["data"]
    if (
        effect["service"] not in {"toggle", "turn_on", "turn_off"}
        or effect["return_response"]
        or type(data) is not dict
    ):
        return None
    parameters = data.copy()
    target = parameters.pop("entity_id", None)
    if type(target) is list and len(target) == 1:
        target = target[0]
    if not isinstance(target, str) or "." not in target:
        return None
    domain = effect["domain"]
    if (
        domain == "light"
        and type(params := parameters.get("params")) is dict
        and not params
    ):
        del parameters["params"]
    if domain == "homeassistant" and not parameters:
        domain = target.split(".", 1)[0]
    try:
        return effect_signature(
            "rule_power",
            {**effect, "domain": domain, "data": {**parameters, "entity_id": target}},
        )
    except UnidentifiableEffect:
        return None


def check_effect_replay(
    entity: Any, signature: str, *, service: dict[str, Any] | None = None
) -> None:
    scope = _effect_replay_scope.get()
    if scope is None or not scope.active or scope.entity is not entity:
        return
    if (
        service is not None
        and (handoff := current_rule_handoff(entity)) is not None
        and handoff.power_key is not None
        and rule_power_key(service) == handoff.power_key
    ):
        raise RepeatedRuleCommand()
    signatures = replay_safety(entity).effects.get(scope.conversation_id, ())
    if (
        signature in signatures
        or (signature == "*" and bool(signatures))
        or "*" in signatures
        or _replay_history_incomplete(entity, scope.conversation_id)
    ):
        raise EffectReplayBlocked(
            "I blocked a similar action because its prior result was not acknowledged. "
            "Check the result before repeating the command."
        )


def _requires_patterned_key_classification(schema: Any) -> bool:
    """Whether local schema normalisation may invoke a regex-key worker.

    Inspect schema applicator positions, not annotations or arbitrary input
    values. Match the production membership rule precisely.
    """
    if not isinstance(schema, Mapping):
        return False
    additional = schema.get("additionalProperties", True)
    if schema.get("patternProperties") and (
        additional is False or (isinstance(additional, Mapping) and bool(additional))
    ):
        return True
    properties = schema.get("properties")
    if isinstance(properties, Mapping) and any(
        _requires_patterned_key_classification(child) for child in properties.values()
    ):
        return True
    items = schema.get("items")
    if _requires_patterned_key_classification(items):
        return True
    return _requires_patterned_key_classification(additional)


def _replay_spec_needs_executor(spec: Mapping[str, Any]) -> bool:
    """Detect JSON checks that must use bounded asynchronous validation."""
    schema = spec.get("parameters")
    return (
        "_ha_parameters" not in spec
        and isinstance(schema, Mapping)
        and (
            _schema_contains_pattern(schema)
            or _requires_patterned_key_classification(schema)
        )
    )


def record_dispatch(
    entity: Any,
    tool_input: llm.ToolInput,
    function_tool: Mapping[str, Any] | None = None,
    *,
    prepared_arguments: Mapping[str, Any] | None = None,
    ha_parameters: Any = None,
) -> None:
    """Keep trusted dispatch provenance separately from model-facing outcomes."""
    conversation_id = dispatch_conversation_id(entity)
    if conversation_id == "":
        return  # Explicitly independent work must not evict provider provenance.
    dispatched = getattr(entity, "_dispatched_tool_inputs", None)
    if not isinstance(dispatched, dict):
        dispatched = entity._dispatched_tool_inputs = {}
    read_only = getattr(entity, "_read_only_tool_inputs", None)
    if not isinstance(read_only, dict):
        read_only = entity._read_only_tool_inputs = {}
    verified_read = (
        function_tool is not None
        and is_integration_owned_read_only_tool(function_tool)
        # Scheduling even a read creates a durable side effect.
        and "delay" not in tool_input.tool_args
        and prepared_action_timing(tool_input) is None
    )
    retained = dispatch_inputs(tool_input)
    owners = getattr(entity, "_dispatched_tool_conversations", None)
    if not isinstance(owners, dict):
        owners = entity._dispatched_tool_conversations = {}
    canonical = getattr(entity, "_dispatched_tool_signatures", None)
    if not isinstance(canonical, dict):
        canonical = entity._dispatched_tool_signatures = {}
    spec = deepcopy(function_tool.get("spec", {})) if function_tool is not None else {}
    if timing := prepared_action_timing(tool_input):
        spec = model_timing_spec(spec)
        spec["_timing_time_zone"] = timing.time_zone
        # Preserve the actual envelope only for call comparison. The executor,
        # its authorization, and the persisted job receive authored arguments.
        if prepared_arguments is not None and (
            origin := retained_function_input(tool_input)
        ):
            prepared_arguments = {
                **prepared_arguments,
                "timing": origin.tool_args["timing"],
            }
    # Regex validation already belongs to the bounded execution validator. Only
    # repeat its context-free canonicalization here, never configured regex work.
    spec["parameters"] = _schema_without_patterns(spec.get("parameters", {}))
    spec["_execution_config"] = (
        deepcopy(function_tool.get("function", {})) if function_tool is not None else {}
    )
    if ha_parameters is not None:
        spec["_ha_parameters"] = ha_parameters
    # Capture model-call identity before any future schema/default evaluation.
    spec["_original_call_signatures"] = frozenset(_signature(item) for item in retained)
    prepared_call = (
        llm.ToolInput(
            tool_name=tool_input.tool_name,
            tool_args=dict(prepared_arguments),
            id=tool_input.id,
        )
        if prepared_arguments is not None
        else tool_input
    )
    # HA dispatches the original input and its tool owns normalization. If our
    # preview changes that input, another application (e.g. a callable default)
    # need not describe the effect's actual arguments. Do not claim precision
    # after a failed continuation, or apply a non-idempotent schema twice.
    missing_pattern_preparation = (
        prepared_arguments is None and _replay_spec_needs_executor(spec)
    )
    spec["_effective_arguments_unknown"] = missing_pattern_preparation or (
        ha_parameters is not None
        and (
            _signature(prepared_call) != _signature(tool_input)
            or not _ha_schema_preserves_values(ha_parameters)
        )
    )
    signature = None
    if isinstance(getattr(tool_input, "tool_name", None), str) and isinstance(
        getattr(tool_input, "tool_args", None), Mapping
    ):
        # Direct/unprepared calls cannot launch a regex subprocess while an
        # effect receipt is recorded. Retain exact input conservatively.
        signature = (
            _signature(tool_input)
            if missing_pattern_preparation
            else _signature(
                prepared_call, spec, prepared=prepared_arguments is not None
            )
        )
    for item in retained:
        dispatched[id(item)] = item
        owners[id(item)] = conversation_id
        if signature is not None:
            canonical[id(item)] = (signature, spec)
        if verified_read:
            read_only[id(item)] = item
        else:
            read_only.pop(id(item), None)
    while len(dispatched) > _MAX_DISPATCH_RECORDS:
        _forget_dispatch(entity, next(iter(dispatched)), retire=True)


def dispatch_conversation_id(entity: Any) -> str | None:
    """Use the active ownership lease, including the detached-job sentinel."""
    scope = _effect_replay_scope.get()
    conversation_id = (
        scope.conversation_id
        if scope is not None and scope.active and scope.entity is entity
        else None
    )
    if conversation_id is None:
        from .execution_outcomes import execution_is_detached

        if execution_is_detached():
            conversation_id = ""
    return conversation_id


def dispatch_inputs(tool_input: llm.ToolInput) -> list[llm.ToolInput]:
    retained = [tool_input]
    origin = retained_function_input(tool_input)
    if origin is not None:
        retained.append(origin)
    return retained


def _call_signature_text(name: str, identity: str | None) -> str:
    return json.dumps([name, identity], separators=(",", ":"))


def _signature(
    tool_input: llm.ToolInput,
    spec: Mapping[str, Any] | None = None,
    *,
    prepared: bool = False,
) -> str:
    arguments = tool_input.tool_args
    if spec is not None and not isinstance(arguments, MalformedToolArguments):
        # Invalid/externally owned arguments retain exact replay checks.
        with suppress(
            HomeAssistantError, TypeError, ValueError, RecursionError, *SCHEMA_ERRORS
        ):
            normalized = arguments
            timing = (
                parse_action_timing(arguments, spec, spec["_timing_time_zone"])
                if "_timing_time_zone" in spec
                else None
            )
            if not prepared:
                normalized = (
                    spec["_ha_parameters"](deepcopy(arguments))
                    if "_ha_parameters" in spec
                    else validate_function_arguments(spec, arguments)
                )
            from .delayed_tools import _delay_as_timedelta
            from .function_execution import split_legacy_execution_delay

            delay_seconds = None
            if timing is not None:
                normalized = {
                    key: value for key, value in normalized.items() if key != "timing"
                }
                if timing.delay is not None:
                    delay_seconds = timing.delay.total_seconds()
            elif "_ha_parameters" not in spec:
                normalized, delay = split_legacy_execution_delay(spec, normalized)
                if delay is not None:
                    delay_seconds = _delay_as_timedelta(delay).total_seconds()
            config = spec.get("_execution_config", {})
            if config.get("type") == "composite":
                try:
                    normalized = execution_identity(
                        config,
                        normalized,
                        identify_leaf=lambda value: effect_signature(
                            "composite_input", value
                        ),
                    )
                except UnidentifiableEffect:
                    return _call_signature_text(tool_input.tool_name, None)
            else:
                normalized = execution_identity(config, normalized)
            if timing is not None and timing.due_at is not None:
                normalized = {
                    "execution": normalized,
                    "due_at": timing.due_at.isoformat(),
                }
            elif delay_seconds is not None:
                normalized = {
                    "execution": normalized,
                    "delay_seconds": delay_seconds,
                }
            arguments = normalized
    try:
        identity = effect_signature("call_arguments", arguments)
    except UnidentifiableEffect:
        identity = None
    return _call_signature_text(tool_input.tool_name, identity)


def _needs_tool_wide_guard(entity: Any, call: llm.ToolInput) -> bool:
    """Precise identities protect themselves even when their outcome is unknown."""
    receipts = getattr(entity, "_execution_effect_receipts", {}).get(id(call), ())
    return not receipts or any(
        # A failed read after an earlier effect must preserve the composite's
        # conservative changed-argument guard. Standalone read failures have
        # outcome "rejected" and are not retained as unresolved calls.
        (item.outcome != "rejected" or item.kind == "read_failure")
        and (item.kind not in _PRECISE_EFFECT_KINDS or item.signature == "*")
        for item in receipts
    )


def turn_action_receipt(
    entity: Any,
    chat_log: conversation.ChatLog,
    existing_content_ids: set[int],
    *,
    uncertainty_reported: bool = False,
) -> str:
    """Report only this turn's owned effects, without arguments or device details.

    A model can repeat an ID or invent a successful result. Require the exact
    dispatched input and count trusted occurrences once across validated aliases.
    A returned service handler establishes acceptance, never physical state.
    """
    dispatched = getattr(entity, "_dispatched_tool_inputs", {})
    read_only = getattr(entity, "_read_only_tool_inputs", {})
    ledger = getattr(entity, "_execution_effect_receipts", {})
    accepted: set[tuple[str, int]] = set()
    uncertain: set[tuple[str, int]] = set()
    completed_lookup = uncertain_lookup = False
    other = False
    for content in chat_log.content:
        if id(content) in existing_content_ids or not isinstance(
            content, conversation.AssistantContent
        ):
            continue
        for call in content.tool_calls or ():
            key = id(call)
            if dispatched.get(key) is not call or read_only.get(key) is call:
                continue
            for receipt in ledger.get(key, ()):
                if receipt.outcome == "rejected":
                    continue
                if receipt.kind != "ha_service":
                    # Completion of a custom tool does not prove its business result.
                    other = True
                    continue
                if receipt.lookup:
                    if receipt.outcome == "completed":
                        completed_lookup = True
                    else:
                        uncertain_lookup = True
                    continue
                group = accepted if receipt.outcome == "completed" else uncertain
                group.add((receipt.invocation_id, receipt.ordinal))
    parts = []
    if accepted:
        parts.append(
            "Home Assistant accepted one command."
            if len(accepted) == 1 and (completed_lookup or uncertain_lookup)
            else "Home Assistant accepted the command."
            if len(accepted) == 1
            else f"Home Assistant accepted {len(accepted)} commands."
        )
    # An execution error may already include specific recovery instructions.
    # Keep that detail and add only separately confirmed commands.
    if uncertainty_reported:
        return " ".join(parts)
    if uncertain:
        parts.append(
            "I couldn't confirm whether another command ran."
            if accepted and len(uncertain) == 1
            else "The command may have run."
            if len(uncertain) == 1
            else f"I couldn't confirm {len(uncertain)} commands."
        )
    if other:
        parts.append(
            "Another action may have run." if parts else "An action may have run."
        )
    if uncertain_lookup:
        parts.append("I couldn't confirm a lookup.")
    elif completed_lookup and not parts:
        parts.append("Home Assistant completed a lookup.")
    if accepted or uncertain or other:
        parts.append("Check the result before repeating the request.")
    return " ".join(parts)


def remember_unacknowledged_calls(
    entity: Any,
    chat_log: conversation.ChatLog,
    existing_content_ids: set[int],
) -> None:
    """Remember completed calls if the provider failed before accepting results."""
    conversation_id = getattr(chat_log, "conversation_id", None)
    if not isinstance(conversation_id, str) or not conversation_id:
        return
    new_content = [
        content
        for content in chat_log.content
        if id(content) not in existing_content_ids
    ]
    completed_ids = {
        call_id
        for content in new_content
        if is_tool_result_content(content)
        and isinstance((call_id := getattr(content, "tool_call_id", None)), str)
    }
    records = [
        getattr(entity, "_dispatched_tool_signatures", {}).get(
            id(tool_input), (_signature(tool_input), {})
        )
        for content in new_content
        if isinstance(content, conversation.AssistantContent) and content.tool_calls
        for tool_input in content.tool_calls
        if (
            tool_input.id in completed_ids
            or getattr(entity, "_execution_tool_outcomes", {}).get(id(tool_input))
            in {"completed", "partial", "uncertain"}
        )
        and getattr(entity, "_execution_tool_outcomes", {}).get(id(tool_input))
        != "rejected"
        and getattr(entity, "_dispatched_tool_inputs", {}).get(id(tool_input))
        is tool_input
        and getattr(entity, "_read_only_tool_inputs", {}).get(id(tool_input))
        is not tool_input
    ]
    if not records:
        return
    state = replay_safety(entity)
    effects = state.effects
    retained_effects = effects.setdefault(conversation_id, set())
    for content in new_content:
        if (
            not isinstance(content, conversation.AssistantContent)
            or not content.tool_calls
        ):
            continue
        for call in content.tool_calls:
            if getattr(entity, "_dispatched_tool_inputs", {}).get(id(call)) is not call:
                continue
            if getattr(entity, "_read_only_tool_inputs", {}).get(id(call)) is call:
                continue
            retained_effects.update(
                signature
                for receipt in getattr(entity, "_execution_effect_receipts", {}).get(
                    id(call), ()
                )
                if receipt.outcome in {"completed", "uncertain"}
                for signature in (
                    receipt.signature,
                    getattr(receipt, "recovery_alias", ""),
                )
                if signature
            )
    if len(retained_effects) > 4096:
        # Never evict an unresolved effect and silently permit its replay.
        effects[conversation_id] = {"*"}
    schemas = state.schemas
    retained_records = schemas.setdefault(conversation_id, {})
    for signature, spec in records:
        previous = retained_records.get(signature, {})
        retained_records[signature] = {
            **spec,
            "_original_call_signatures": frozenset(
                spec.get("_original_call_signatures", ())
            )
            | frozenset(previous.get("_original_call_signatures", ())),
        }
    uncertain = state.uncertain_tools
    uncertain.setdefault(conversation_id, set()).update(
        call.tool_name
        for content in new_content
        if isinstance(content, conversation.AssistantContent) and content.tool_calls
        for call in content.tool_calls
        if (
            getattr(entity, "_execution_tool_outcomes", {}).get(id(call))
            in {"partial", "uncertain"}
            or getattr(entity, "_dispatched_tool_signatures", {})
            .get(id(call), (None, {}))[1]
            .get("_effective_arguments_unknown", False)
        )
        and _needs_tool_wide_guard(entity, call)
    )
    while len(schemas) > _MAX_AMBIGUOUS_CONVERSATIONS:
        oldest = next(iter(schemas))
        _retire_replay_history(entity, oldest)
        effects.pop(oldest, None)
        uncertain.pop(oldest, None)
        schemas.pop(oldest)


async def _async_patterned_replay_signature(
    hass: HomeAssistant, tool_input: llm.ToolInput, spec: Mapping[str, Any]
) -> str:
    """Calculate the canonical identity with bounded regex validation.

    Pass normalized arguments to _signature and propagate regex worker failures
    so the caller can block a replay whose equivalence could not be verified.
    """
    if isinstance(tool_input.tool_args, MalformedToolArguments):
        return _signature(tool_input)
    try:
        arguments = await async_validate_function_arguments(
            hass, spec, tool_input.tool_args, distinguish_infrastructure=True
        )
    except FunctionValidationInfrastructureError:
        raise
    except Exception as err:
        if isinstance(err, (HomeAssistantError, TypeError, ValueError)) or any(
            isinstance(err, category) for category in SCHEMA_ERRORS
        ):
            return _signature(tool_input)
        raise

    prepared = llm.ToolInput(
        id=tool_input.id,
        tool_name=tool_input.tool_name,
        tool_args=arguments,
        external=tool_input.external,
    )
    return _signature(prepared, spec, prepared=True)


async def async_was_unacknowledged_equivalent(
    entity: Any, chat_log: conversation.ChatLog, tool_input: llm.ToolInput
) -> bool:
    """Check replay equivalence without running configured regex on HA's loop."""
    conversation_id = getattr(chat_log, "conversation_id", None)
    if not isinstance(conversation_id, str) or not conversation_id:
        return False
    if _replay_history_incomplete(entity, conversation_id):
        return True
    state = replay_safety(entity)
    if tool_input.tool_name in state.uncertain_tools.get(conversation_id, ()):
        return True
    records = state.schemas.get(conversation_id, {})
    raw_signature = _signature(tool_input)
    if raw_signature in records or any(
        raw_signature in spec.get("_original_call_signatures", ())
        for spec in records.values()
    ):
        return True
    # Every retained signature is produced by _signature(), which serializes
    # [tool_name, arguments] with compact JSON separators. Checking this
    # deterministic prefix avoids introducing another JSON parser boundary.
    name_prefix = "[" + json.dumps(tool_input.tool_name) + ","
    unknown_signature = _call_signature_text(tool_input.tool_name, None)
    for recorded, spec in records.items():
        # A different tool can never be an equivalent replay; do not start
        # patterned-key validation for an unrelated retained schema.
        if not recorded.startswith(name_prefix):
            continue
        if unknown_signature in (recorded, raw_signature):
            return True
        if _replay_spec_needs_executor(spec):
            # Copy only plain integration-owned JSON data. A live HA validator
            # is never executed in the worker; the caller's arguments and the
            # retained dispatch schema remain authoritative.
            candidate = llm.ToolInput(
                id=tool_input.id,
                tool_name=tool_input.tool_name,
                tool_args=deepcopy(tool_input.tool_args),
                external=tool_input.external,
            )
            try:
                actual = await _async_patterned_replay_signature(
                    entity.hass, candidate, deepcopy(spec)
                )
            except FunctionValidationInfrastructureError as err:
                raise HomeAssistantError(
                    "Unable to verify pending tool-call replay safety"
                ) from err
        else:
            actual = _signature(tool_input, spec)
        if actual in (recorded, unknown_signature):
            return True
    return False


def clear_unacknowledged_calls(entity: Any, conversation_id: str | None) -> None:
    """A successful provider turn resolves ambiguity for this conversation."""
    if isinstance(conversation_id, str):
        state = replay_safety(entity)
        for ledger in (state.schemas, state.effects, state.uncertain_tools):
            ledger.pop(conversation_id, None)
        digest = hashlib.sha256(conversation_id.encode()).digest()
        state.retired_conversations.discard(digest)
        if state.history_incomplete:
            acknowledged = state.acknowledged_conversations
            acknowledged[digest] = None
            while len(acknowledged) > _MAX_AMBIGUOUS_CONVERSATIONS:
                acknowledged.pop(next(iter(acknowledged)))
        owners = getattr(entity, "_dispatched_tool_conversations", {})
        for key in [key for key, owner in owners.items() if owner == conversation_id]:
            _forget_dispatch(entity, key)
