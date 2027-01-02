"""Execution receipts survive result processing and failed provider continuations."""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import logging
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from homeassistant.exceptions import HomeAssistantError

from .effect_summary import summarize_effects
from .template_diagnostics import private_template_diagnostics

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .delayed_tools import FunctionExecutionContext
    from .functions.base import Function

_MAX_EFFECT_RECEIPTS = 4096
_MAX_RETAINED_EFFECT_RECEIPTS = 4096
_RECEIPT_OWNER_ATTRIBUTE = "_eoai_owns_execution_receipts"
_READ_ONLY_OWNER_ATTRIBUTE = "_eoai_read_only_receipt_owner"
_BACKEND_GUIDANCE = {
    "native": "Check service availability, entity exposure and Home Assistant permissions.",
    "script": "Review the failed Home Assistant script action and its trace.",
    "composite": "Review the child Function Tools and any actions that already completed.",
    "rest": "Check endpoint connectivity, HTTP status and response format.",
    "scrape": "Check page availability and the extraction selector.",
    "sqlite": "Check the query deadline, database availability and result limits.",
    "read_file": "Check the permitted directory, file permissions and file size.",
    "bash": "Check the command's configured deadline and exit status.",
    "template": "Check the template and argument types.",
}


type ReceiptOutcome = Literal["uncertain", "completed", "rejected"]
type ExecutionOutcome = ReceiptOutcome | Literal["partial"]


@dataclass(slots=True)
class EffectReceipt:
    """Compact invocation-owned occurrence; prepared payloads are not retained."""

    invocation_id: str
    ordinal: int
    child_path: tuple[int, ...]
    kind: str
    signature: str
    outcome: ReceiptOutcome = "uncertain"
    recovery_alias: str = ""
    lookup: bool = False  # Presentation only. Never changes dispatch or replay policy.


@dataclass
class EffectOperation:
    """Task-local provenance and the precise dispatch handle it owns."""

    kind: str
    prepared: Any
    receipt: EffectReceipt | None = None


@dataclass
class ExecutionAttempt:
    """One invocation lifetime; outcomes come exclusively from its receipts."""

    entity: Any
    call: Any
    tool: dict[str, Any]
    arguments: Mapping[str, Any] | None = None
    ha_parameters: Any = None
    active: bool = True
    invocation_id: str = field(default_factory=lambda: uuid4().hex)
    receipts: list[EffectReceipt] = field(default_factory=list)
    dispatch_recorded: bool = False
    # Opt-in observation for scheduled execution, including a composite child
    # whose result is replaced by a later child.
    producer_failed: bool | None = None

    @property
    def outcome(self) -> ExecutionOutcome:
        # No owned effect means there is no dispatch to guard on this path.
        return summarize_effects(self.receipts).outcome or "rejected"


_ATTEMPT: ContextVar[ExecutionAttempt | None] = ContextVar(
    "eoai_execution_attempt", default=None
)
_CHILD_PATH: ContextVar[tuple[int, ...]] = ContextVar("eoai_effect_path", default=())
_OPERATION: ContextVar[EffectOperation | None] = ContextVar(
    "eoai_effect_operation", default=None
)
_DETACHED: ContextVar[bool] = ContextVar("eoai_detached_execution", default=False)


def execution_is_detached() -> bool:
    """Whether this independent job has no provider continuation to recover."""
    return _DETACHED.get()


def native_service_effect_pending() -> bool:
    """Return whether the next dispatch belongs to the active native service tool."""
    operation = _OPERATION.get()
    return (
        operation is not None
        and operation.kind == "ha_service"
        and operation.receipt is None
    )


@contextmanager
def execution_child(index: int) -> Iterator[None]:
    """Retain ordered nesting without changing execution arguments."""
    token = _CHILD_PATH.set((*_CHILD_PATH.get(), index))
    try:
        yield
    finally:
        _CHILD_PATH.reset(token)


@contextmanager
def execution_operation(kind: str, prepared: Any) -> Iterator[EffectOperation]:
    """Supply provenance to a nested transactional boundary."""
    operation = EffectOperation(kind, prepared)
    token = _OPERATION.set(operation)
    try:
        yield operation
    finally:
        _OPERATION.reset(token)


@contextmanager
def execution_attempt(
    entity: Any,
    call: Any,
    tool: dict[str, Any],
    *,
    observe_producer_failures: bool = False,
) -> Iterator[ExecutionAttempt]:
    current = _ATTEMPT.get()
    if (
        current is not None
        and current.active
        and current.entity is entity
        and current.call is call
    ):
        # Conversation and shared entity seams may wrap the same invocation.
        yield current
        return
    attempt = ExecutionAttempt(
        entity, call, tool, producer_failed=False if observe_producer_failures else None
    )
    token = _ATTEMPT.set(attempt)
    path_token = _CHILD_PATH.set(())
    operation_token = _OPERATION.set(None)
    try:
        yield attempt
    finally:
        attempt.active = False
        _retain_execution_attempt(entity, call, attempt)
        _OPERATION.reset(operation_token)
        _CHILD_PATH.reset(path_token)
        _ATTEMPT.reset(token)


def _retain_execution_attempt(
    entity: Any, call: Any, attempt: ExecutionAttempt
) -> None:
    """Retain provider/unknown ownership only; independent work has no continuation."""
    from .tool_replay_guard import (
        _forget_dispatch,
        dispatch_conversation_id,
        dispatch_inputs,
    )

    # Match dispatch recording: a provider scope overrides inherited detachment.
    owner = dispatch_conversation_id(entity)
    if owner == "":
        return
    outcomes = getattr(entity, "_execution_tool_outcomes", None)
    if not isinstance(outcomes, dict):
        outcomes = entity._execution_tool_outcomes = {}
    receipts = getattr(entity, "_execution_effect_receipts", None)
    if not isinstance(receipts, dict):
        receipts = entity._execution_effect_receipts = {}
    owners = getattr(entity, "_dispatched_tool_conversations", None)
    if not isinstance(owners, dict):
        owners = entity._dispatched_tool_conversations = {}
    retained = tuple(attempt.receipts)
    for item in dispatch_inputs(call):
        owners.setdefault(id(item), owner)
        outcomes[id(item)] = attempt.outcome
        receipts[id(item)] = retained
    while len(outcomes) > 4096:
        _forget_dispatch(entity, next(iter(outcomes)), retire=True)
    # Bound records across invocations too, counting validated-call aliases
    # once. Missing precision must retire its owner, never permit a replay.
    groups: dict[int, tuple[tuple[EffectReceipt, ...], list[int]]] = {}
    for key, group in receipts.items():
        if (entry := groups.get(id(group))) is None:
            groups[id(group)] = (group, [key])
        else:
            entry[1].append(key)
    count = sum(len(group) for group, _keys in groups.values())
    for group, keys in groups.values():
        if count <= _MAX_RETAINED_EFFECT_RECEIPTS:
            break
        for key in keys:
            _forget_dispatch(entity, key, retire=True)
        count -= len(group)


def with_execution_receipt[ResultT](
    function: Callable[..., Coroutine[Any, Any, ResultT]],
) -> Callable[..., Coroutine[Any, Any, ResultT]]:
    """Own receipts at the shared seam, including AI Task and direct callers."""

    @wraps(function)
    async def tracked(
        entity: Any,
        function_tool: dict[str, Any],
        tool_input: Any,
        *args: Any,
        **kwargs: Any,
    ) -> ResultT:
        with execution_attempt(entity, tool_input, function_tool):
            return await function(entity, function_tool, tool_input, *args, **kwargs)

    return tracked


@contextmanager
def detached_execution() -> Iterator[None]:
    """Independent work has no provider continuation to recover."""
    from .function_tool_recovery import bind_tool_recovery_state
    from .tool_replay_guard import bind_effect_replay_scope

    attempt_token = _ATTEMPT.set(None)
    operation_token = _OPERATION.set(None)
    path_token = _CHILD_PATH.set(())
    detached_token = _DETACHED.set(True)
    try:
        with bind_effect_replay_scope(None, None), bind_tool_recovery_state(None):
            yield
    finally:
        _DETACHED.reset(detached_token)
        _CHILD_PATH.reset(path_token)
        _OPERATION.reset(operation_token)
        _ATTEMPT.reset(attempt_token)


def execution_prepared(
    arguments: Mapping[str, Any], *, ha_parameters: Any = None
) -> None:
    if (attempt := _ATTEMPT.get()) and attempt.active:
        attempt.arguments = arguments
        attempt.ha_parameters = ha_parameters
        attempt.dispatch_recorded = False


def execution_started(
    *,
    kind: str | None = None,
    prepared: Any = None,
    recovery_alias: str = "",
    check_alias: str = "",
) -> EffectReceipt | None:
    if (attempt := _ATTEMPT.get()) and attempt.active:
        from .tool_replay_guard import (
            UnidentifiableEffect,
            check_effect_replay,
            effect_signature,
            record_dispatch,
        )

        if len(attempt.receipts) >= _MAX_EFFECT_RECEIPTS:
            raise HomeAssistantError(
                "Tool execution exceeds the effect receipt safety limit"
            )
        operation = _OPERATION.get()
        kind = kind or (operation.kind if operation else "tool")
        if prepared is None:
            prepared = (
                operation.prepared
                if operation
                else {
                    "function": attempt.tool.get("function", {}),
                    "arguments": attempt.arguments
                    if attempt.arguments is not None
                    else attempt.call.tool_args,
                }
            )
        # Opaque dispatches may depend on unobservable API/script context. Their
        # receipts stay owned by the selected tool; only precise effect contracts
        # can match across wrappers. Generic persistence lacks a prepared payload.
        opaque = kind in {"backend", "ha_tool"} or (
            kind == "persistence"
            and (operation is None or operation.kind != "delayed_job")
        )
        try:
            signature = effect_signature(
                kind,
                {"owner": attempt.call.tool_name, "operation": prepared}
                if opaque
                else prepared,
            )
        except UnidentifiableEffect:
            # An opaque value has no reliable textual identity. After a failed
            # continuation, require acknowledgment rather than guessing equality.
            signature = "*"
        # A local rule handoff can match its own command during this turn.
        # Ordinary live repetitions never enter the recovery ledger here.
        check_effect_replay(
            attempt.entity,
            signature,
            service=prepared if kind == "ha_service" else None,
        )
        if check_alias:
            check_effect_replay(attempt.entity, check_alias)
        if (
            kind == "ha_service"
            and native_service_effect_pending()
            and not execution_is_detached()
        ):
            from .repeat_protection import check_repeat

            check_repeat(attempt.entity, prepared, signature)
        receipt = EffectReceipt(
            attempt.invocation_id,
            len(attempt.receipts),
            _CHILD_PATH.get(),
            kind,
            signature,
            recovery_alias=recovery_alias,
        )
        if not attempt.dispatch_recorded:
            record_dispatch(
                attempt.entity,
                attempt.call,
                attempt.tool,
                prepared_arguments=attempt.arguments,
                ha_parameters=attempt.ha_parameters,
            )
            attempt.dispatch_recorded = True
        attempt.receipts.append(receipt)
        if operation is not None:
            operation.receipt = receipt
        return receipt
    return None


def execution_completed(
    receipt: EffectReceipt | None, *, producer_failed: bool = False
) -> None:
    if (
        (attempt := _ATTEMPT.get())
        and attempt.active
        and receipt is not None
        and receipt.invocation_id == attempt.invocation_id
        and receipt.outcome == "uncertain"
    ):
        receipt.outcome = "completed"
        if producer_failed and attempt.producer_failed is not None:
            attempt.producer_failed = True


def execution_rejected(receipt: EffectReceipt | None) -> None:
    """Settle only the explicitly supplied uncertain receipt."""
    if (
        receipt is not None
        and (attempt := _ATTEMPT.get())
        and attempt.active
        and receipt.invocation_id == attempt.invocation_id
        and receipt.outcome == "uncertain"
    ):
        receipt.outcome = "rejected"


def execution_refused() -> None:
    """Record an authoritative refusal before dispatch without settling an effect."""
    if (attempt := _ATTEMPT.get()) and attempt.active:
        operation = _OPERATION.get()
        # Reserve one terminal rejection beyond the dispatch budget so reaching
        # the ceiling remains partial, without growing on every later refusal.
        if len(attempt.receipts) >= _MAX_EFFECT_RECEIPTS + 1:
            return
        attempt.receipts.append(
            EffectReceipt(
                attempt.invocation_id,
                len(attempt.receipts),
                _CHILD_PATH.get(),
                operation.kind if operation else "validation",
                "",
                "rejected",
            )
        )


def owns_execution_receipts[**P, ResultT](
    function: Callable[P, Coroutine[Any, Any, ResultT]],
) -> Callable[P, Coroutine[Any, Any, ResultT]]:
    """Declare that this implementation records every effect at its I/O boundary.

    This marker does not wrap execution. Bind it to this exact implementation so
    copying attributes with functools.wraps cannot grant an override ownership.
    An inherited, unchanged method retains its contract.
    """
    setattr(function, _RECEIPT_OWNER_ATTRIBUTE, function)
    return function


def owns_read_only_execution_receipts[**P, ResultT](
    function: Callable[P, Coroutine[Any, Any, ResultT]],
) -> Callable[P, Coroutine[Any, Any, ResultT]]:
    """Declare effect-free I/O and identify failures within partial invocations."""
    owns_execution_receipts(function)
    setattr(function, _READ_ONLY_OWNER_ATTRIBUTE, function)
    return function


@private_template_diagnostics
async def execute_backend(
    function: Function,
    hass: HomeAssistant,
    config: dict[str, Any],
    arguments: dict[str, Any],
    context: FunctionExecutionContext | None,
    exposed: list[dict[str, Any]],
) -> Any:
    """Native effects/composite children own precise boundaries; opaque backends are conservative."""
    with execution_operation("backend", {"function": config, "arguments": arguments}):
        execute = function.execute
        execute_owner = getattr(execute, "__func__", execute)
        receipt_owner = getattr(execute, _RECEIPT_OWNER_ATTRIBUTE, None)
        owns_receipts = receipt_owner is not None and receipt_owner is execute_owner
        before = len(attempt.receipts) if (attempt := _ATTEMPT.get()) else 0
        receipt = None if owns_receipts else execution_started()
        try:
            result = await execute(hass, config, arguments, context, exposed)
        except BaseException as error:
            if attempt is not None and (
                len(attempt.receipts) == before
                or all(
                    item.outcome == "completed" for item in attempt.receipts[before:]
                )
            ):
                if (
                    owns_receipts
                    and getattr(execute, _READ_ONLY_OWNER_ATTRIBUTE, None)
                    is execute_owner
                ):
                    with execution_operation("read_failure", None):
                        execution_refused()
                else:
                    execution_refused()
            from .public_errors import SanitizedBackendError, sanitize_backend_error

            public_error = sanitize_backend_error(error)
            if public_error is not error:
                from .operational_errors import log_handled_failure

                diagnostic = "Function backend failed"
                impact = "A Function Tool failed."
                advice = "Check the tool configuration and permissions."
                if attempt is not None:
                    spec = attempt.tool.get("spec", {})
                    backend = str(config.get("type") or "unknown")
                    entity = attempt.entity
                    assistant = getattr(
                        getattr(entity, "subentry", None), "subentry_id", "unknown"
                    )
                    current_run = getattr(
                        getattr(entity, "_usage", None), "current_run", None
                    )
                    run = current_run() if callable(current_run) else None
                    run_id = getattr(run, "run_id", None)
                    if not isinstance(run_id, str) or not run_id:
                        run_id = attempt.invocation_id
                    operation = hashlib.sha256(
                        run_id.encode(errors="surrogatepass")
                    ).hexdigest()[:12]
                    diagnostic += (
                        f" assistant={assistant} tool={spec.get('name', 'unknown')} "
                        f"backend={backend} operation={operation} outcome={attempt.outcome}"
                    )
                    if attempt.outcome in {"uncertain", "partial", "completed"}:
                        impact += " An action may already have taken effect. Check the actual result before retrying."
                    advice = _BACKEND_GUIDANCE.get(backend, advice)
                logger = logging.getLogger(__name__)
                logger.warning("%s %s", impact, advice)
                if isinstance(public_error, SanitizedBackendError):
                    public_error.reported = True
                    # Only the owning native dispatch can attest to refusal.
                    # Never infer this from backend prose or a failed child.
                    public_error.native_action_refused = (
                        attempt is not None
                        and owns_receipts
                        and config.get("type") == "native"
                        and config.get("name") == "execute_service"
                        and attempt.outcome == "rejected"
                    )
                log_handled_failure(logger, diagnostic, error, level=logging.DEBUG)
                raise public_error from None
            raise
        if not owns_receipts:
            execution_completed(receipt)
        if attempt is not None and attempt.producer_failed is False:
            from .ha_tool_result_compat import is_execution_failure

            attempt.producer_failed = is_execution_failure(result)
        return result
