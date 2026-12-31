"""Opt-in, bounded request debugging for conversation agents.

The normal usage subsystem deliberately remains content-free. This module captures
full request material only while an administrator has explicitly enabled debugging
for an agent. Captures are kept in memory and disappear on Home Assistant restart.
"""

from __future__ import annotations

from asyncio import CancelledError, Task, TimerHandle, current_task, get_running_loop
from collections import Counter, deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime
import hashlib
from inspect import isawaitable
from itertools import chain, islice
import json
import math
import re
from sys import getsizeof
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, quote_plus
from uuid import uuid4
from weakref import ReferenceType, ref

from openai import BaseModel as OpenAIModel, OpenAIError
from openai.resources.embeddings import AsyncEmbeddings

from homeassistant.const import CONF_API_KEY
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.intent import IntentResponse
from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from .const import CONF_CUSTOM_HTTP_HEADERS, DOMAIN
from .debug_stream_redaction import StreamCredentialRedactor
from .exceptions import TokenLengthExceededError
from .provider_errors import (
    provider_error_metadata,
    redacted_connection_failure,
    responses_incomplete_reason,
)
from .provider_loop import ProviderDeadline
from .provider_output_budget import MAX_OUTPUT_ITEMS, MAX_OUTPUT_NODES
from .provider_transport_logging import (
    TransportMeasurements,
    protect_provider_transport_logging,
    transport_measurements,
)
from .request_diagnostics import (
    _MODEL_API_SURFACES,
    ModelCacheMeasurements,
    first_text_latency,
    provider_diagnostics,
    record_provider_metrics,
    summary_diagnostics,
    support_capture_status,
    trace_diagnostics,
)
from .secret_redaction import (
    DEBUG_REDACTED_CREDENTIAL,
    MaskedHeaderValue,
    is_debug_credential_key,
    redact_debug_text,
)
from .strict_json import replace_surrogates

if TYPE_CHECKING:
    from .camera_inspection import CameraContinuation, CameraFrame
    from .context_usage_hardening import RequestTokenMeasurements
    from .usage import RequestUsage

DEBUG_DEFAULT_LIMIT = 10
DEBUG_ALLOWED_LIMITS = (5, 10, 25, 50)
DEBUG_MAX_EVENT_BYTES = 2_000_000
DEBUG_MAX_EVENT_CAPTURE_BYTES = 2_000_000
DEBUG_MAX_STRING_CHARACTERS = 1_000_000
DEBUG_MAX_REQUEST_BYTES = 2_000_000
DEBUG_MAX_RUN_BYTES = 12_000_000
DEBUG_MAX_RETAINED_BYTES = 32_000_000
DEBUG_MAX_PROVIDER_REQUESTS = 128
DEBUG_MAX_ACTIVE_RUNS = 8
DEBUG_MAX_ACTIVE_PER_ASSISTANT = 4
DEBUG_MAX_TOTAL_RETAINED_BYTES = 64_000_000
DEBUG_MAX_TOTAL_RETAINED_RUNS = 200
DEBUG_CAMERA_FRAME_TTL = 15 * 60
_MAX_RUN_ANALYSIS = 12_000_000
_MAX_PAYLOAD_ANALYSIS = 4_000_000
_MAX_METRIC_CHARACTERS = 2_000_000
_MAX_SETTINGS_BYTES = 24_000
_MAX_TERMINAL_BYTES = 24_000
_MAX_CONTEXT_BYTES = 8_000
_MAX_EVENT_SIGNAL_SCANS = 256
_MAX_TIMELINE_ENTRIES = 96
_DEBUG_MANAGERS = f"{DOMAIN}.request_debug_managers"
_DEBUG_POOL = f"{DOMAIN}.request_debug_pool"
_UNAVAILABLE = object()
_HTTP_CREDENTIAL_FIELDS = frozenset(
    {"headers", "extra_headers", "extra_query", "cookies"}
)
# Only provider settings designate schemas. Prompts, arguments and event data
# can use the same property names without entering these paths.
_REQUEST_SCHEMA_ROOTS = frozenset(
    ("kwargs", *wrapper, *path)
    for wrapper in ((), ("extra_body",))
    for path in (
        ("tools", "[]", "parameters"),
        ("tools", "[]", "function", "parameters"),
        ("text", "format", "schema"),
        ("response_format", "json_schema", "schema"),
    )
)
_REQUEST_SCHEMA_PREFIXES = frozenset(
    path[:length] for path in _REQUEST_SCHEMA_ROOTS for length in range(len(path))
)
_SCHEMA_MAPS = {
    "properties",
    "patternProperties",
    "$defs",
    "definitions",
    "dependentSchemas",
}
_SCHEMA_CHILDREN = {
    "additionalProperties",
    "unevaluatedProperties",
    "propertyNames",
    "contains",
    "additionalItems",
    "unevaluatedItems",
    "not",
    "if",
    "then",
    "else",
    "contentSchema",
}
_SCHEMA_ARRAYS = {"allOf", "anyOf", "oneOf", "items", "prefixItems"}
_SCHEMA_LITERALS = {"default", "const", "enum", "example", "examples"}
_PROVIDER_CORRELATION = re.compile(
    r"(?:req[_-]|resp_|chatcmpl[-_]|request[_-])[\w-]{6,100}", re.ASCII
)
_DEBUG_PROVIDER_CODES = frozenset(
    {
        "context_length_exceeded",
        "insufficient_quota",
        "invalid_api_key",
        "invalid_request_error",
        "model_not_found",
        "rate_limit_exceeded",
        "server_error",
        "unsupported_parameter",
        "unsupported_value",
        "invalid_json_schema",
    }
)

_ACTIVE_DEBUG_TRACE: ContextVar[DebugTrace | None] = ContextVar(
    "extended_openai_request_debug_trace", default=None
)


@contextmanager
def debug_capture(target: DebugTrace | DebugProviderRequest | None) -> Iterator[None]:
    """Isolate synchronous recorder work from the operation being observed."""
    try:
        yield
    except Exception, CancelledError:
        # Recorder code never awaits. Provider and caller cancellation propagate
        # through the operation's own awaits, outside this guard.
        if target is not None:
            target.capture_incomplete = True


_PROVIDER_SETTINGS = (
    "model",
    "stream",
    "stream_options",
    "temperature",
    "top_p",
    "max_tokens",
    "max_completion_tokens",
    "max_output_tokens",
    "max_tool_calls",
    "parallel_tool_calls",
    "tool_choice",
    "reasoning",
    "verbosity",
    "text",
    "response_format",
    "service_tier",
    "store",
    "truncation",
    "prompt_cache_retention",
    "prompt_cache_options",
    "stop",
    "dimensions",
    "encoding_format",
    "frequency_penalty",
    "presence_penalty",
    "seed",
    "n",
    "include",
)


def _iso_now() -> str:
    return dt_util.utcnow().isoformat()


_CREDENTIAL_PREFIX_LENGTH = 128


@dataclass(slots=True)
class _CaptureBudget:
    remaining: int
    truncated: bool = False
    redacted: bool = False
    credentials: tuple[str, ...] = ()
    string_limit: int | None = None
    omit_embedding_vectors: bool = False
    omitted: int = 0
    possible_credential_prefix: bool = False

    def take(self, amount: int) -> bool:
        if amount > self.remaining:
            self.remaining = 0
            self.truncated = True
            return False
        self.remaining -= amount
        return True


def _capture_placeholder(budget: _CaptureBudget | None, text: str) -> str:
    if budget is not None:
        budget.truncated = True
    return text


def _jsonable(
    value: Any,
    *,
    _depth: int = 0,
    budget: _CaptureBudget | None = None,
    _parent: str = "",
    _schema_path: tuple[str, ...] | None = None,
    _schema: str = "",
) -> Any:
    """Convert arbitrary SDK/HA values into bounded JSON-safe debug data."""
    if budget is None:
        budget = _CaptureBudget(DEBUG_MAX_RUN_BYTES)
    if not budget.take(128):
        return "<debug capture budget exhausted>"

    if _depth > 20:
        return _capture_placeholder(
            budget, "<maximum debug serialization depth reached>"
        )

    if _schema_path in _REQUEST_SCHEMA_ROOTS:
        _schema = "definition"
    active_schema_path = (
        _schema_path if _schema_path in _REQUEST_SCHEMA_PREFIXES else None
    )

    def child(item: Any, parent: str = "", *, step: str = "", schema: str = "") -> Any:
        return _jsonable(
            item,
            _depth=_depth + 1,
            budget=budget,
            _parent=parent,
            _schema_path=(*active_schema_path, step)
            if active_schema_path is not None and step
            else None,
            _schema=schema,
        )

    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if -(1 << 63) <= value < (1 << 64):
            return value
        return _capture_placeholder(budget, "<integer outside JSON capture range>")
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return _capture_placeholder(budget, "<non-finite number>")
    if isinstance(value, str):
        capacity = budget.remaining // 4
        limit = min(budget.string_limit or DEBUG_MAX_STRING_CHARACTERS, capacity)
        # Look past the retained prefix for credentials straddling the cutoff.
        # Keep the sample and the work charged independently of what redaction removes.
        sample = value[: min(capacity, limit + 512)]
        budget.take(len(sample) * 4)
        if len(sample) < len(value):
            limit = min(limit, max(0, len(sample) - 512))
        sanitized = redact_debug_text(
            sample, budget.credentials, partial=len(sample) < len(value)
        )
        budget.redacted |= sanitized != sample
        if sanitized == DEBUG_REDACTED_CREDENTIAL:
            budget.truncated |= len(sample) < len(value)
            return sanitized
        prefix = sanitized[:limit]
        normalized = prefix if prefix.isascii() else replace_surrogates(prefix)
        budget.truncated |= normalized != prefix
        if len(value) == len(sample) and len(sanitized) <= limit:
            return normalized
        return _capture_placeholder(
            budget,
            normalized + f"\n<truncated {max(0, len(value) - limit)} characters>",
        )
    if isinstance(value, bytes):
        return _capture_placeholder(budget, f"<binary payload: {len(value)} bytes>")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Template):
        return child(value.template)
    if isinstance(value, IntentResponse):
        return child(value.as_dict())
    if isinstance(value, Context):
        return child(
            {"id": value.id, "parent_id": value.parent_id, "user_id": value.user_id}
        )
    sdk_model = isinstance(value, OpenAIModel)
    if isinstance(value, Mapping) or sdk_model:
        items = (
            chain(vars(value).items(), (value.model_extra or {}).items())
            if sdk_model
            else value.items()
        )
        result: dict[str, Any] = {}
        for raw_key, item in items:
            if not isinstance(raw_key, str):
                budget.truncated = True
                if not budget.take(128):
                    break
                continue
            if not budget.take(128 + len(raw_key) * 4):
                result["__debug_truncated__"] = True
                break
            if sdk_model and item is None:
                continue
            if raw_key == "reasoning_content":
                continue
            sanitized = redact_debug_text(raw_key, budget.credentials)
            budget.redacted |= sanitized != raw_key
            key = sanitized if sanitized.isascii() else replace_surrogates(sanitized)
            budget.truncated |= key != sanitized or key in result
            child_schema = ""
            schema_name = False
            if _schema == "named_definitions" and isinstance(item, (Mapping, bool)):
                child_schema = "definition"
                schema_name = True
            elif _schema == "dependencies" and isinstance(item, (tuple, list)):
                schema_name = True
            elif _schema == "definition":
                if raw_key in _SCHEMA_MAPS:
                    child_schema = "named_definitions"
                elif raw_key == "dependentRequired":
                    child_schema = "dependencies"
                elif raw_key in _SCHEMA_CHILDREN or (
                    raw_key == "items" and isinstance(item, Mapping)
                ):
                    child_schema = "definition"
                elif raw_key in _SCHEMA_ARRAYS:
                    child_schema = "definitions_array"
            if (
                sanitized == DEBUG_REDACTED_CREDENTIAL
                or (
                    not schema_name
                    and is_debug_credential_key(
                        raw_key,
                        http=_parent in _HTTP_CREDENTIAL_FIELDS,
                    )
                )
                or (
                    _schema == "definition"
                    and raw_key in _SCHEMA_LITERALS
                    and is_debug_credential_key(_parent)
                )
            ):
                result[key] = DEBUG_REDACTED_CREDENTIAL
                budget.redacted = True
            elif budget.omit_embedding_vectors and raw_key == "embedding":
                result[key] = {
                    "omitted": "embedding_vector",
                    "dimensions": len(item)
                    if isinstance(item, (list, tuple))
                    else None,
                }
                budget.omitted += 1
            else:
                result[key] = child(
                    item,
                    raw_key.casefold(),
                    step=raw_key if raw_key != "[]" else "",
                    schema=child_schema,
                )
        return result
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        if (
            _parent in _HTTP_CREDENTIAL_FIELDS
            and isinstance(value, (list, tuple))
            and len(value) == 2
            and isinstance(value[0], str)
            and len(value[0]) <= 256
            and is_debug_credential_key(value[0], http=True)
        ):
            budget.redacted = True
            return [child(value[0]), DEBUG_REDACTED_CREDENTIAL]
        result_list: list[Any] = []
        for item in value:
            if budget.remaining < 128:
                budget.truncated = True
                result_list.append("<debug capture budget exhausted>")
                break
            result_list.append(
                child(
                    item,
                    _parent,
                    step="[]",
                    schema="definition" if _schema == "definitions_array" else "",
                )
            )
        return result_list
    if is_dataclass(value) and not isinstance(value, type):
        return child({item.name: getattr(value, item.name) for item in fields(value)})
    try:
        attributes = vars(value)
    except TypeError, AttributeError:
        attributes = None
    if attributes:
        return child(attributes, _parent)
    return _capture_placeholder(budget, "<unsupported debug value>")


def _original_payload_metrics(
    value: Any,
    *,
    budget: _CaptureBudget | None = None,
    snapshot: Any = _UNAVAILABLE,
    encoded: str | None = None,
    schema_path: tuple[str, ...] | None = None,
) -> tuple[int | None, str | None]:
    """Hash complete sanitized JSON only when it fits the analysis allowance."""
    if budget is None:
        budget = _CaptureBudget(
            _MAX_PAYLOAD_ANALYSIS, string_limit=_MAX_PAYLOAD_ANALYSIS
        )
    if budget.remaining < 128 or _MAX_METRIC_CHARACTERS < 1:
        return None, None
    if encoded is None:
        if snapshot is _UNAVAILABLE:
            snapshot = _jsonable(value, budget=budget, _schema_path=schema_path)
            if budget.truncated:
                return None, None
        encoded = json.dumps(
            snapshot,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    if snapshot is not _UNAVAILABLE and not budget.take(max(len(encoded) * 4, 128)):
        return None, None
    if len(encoded) > _MAX_METRIC_CHARACTERS:
        return None, None
    return len(encoded), hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _frame_bytes(frame: CameraFrame) -> int:
    return getsizeof(frame) + getsizeof(frame.data)


def _retained_bytes(trace: DebugTrace) -> int:
    """Measure the bounded, retained Python object graph once at settlement."""
    seen: set[int] = set()
    pending: list[Any] = [trace]
    total = _frame_bytes(trace.camera_frame) if trace.camera_frame is not None else 0
    while pending:
        item = pending.pop()
        identity = id(item)
        if identity in seen:
            continue
        seen.add(identity)
        total += getsizeof(item)
        if isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)
        elif isinstance(item, (DebugTrace, DebugProviderRequest)):
            pending.extend(
                getattr(item, definition.name)
                for definition in fields(item)
                if not definition.name.startswith("_")
            )
    return total


def _event_value(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, Mapping) else getattr(value, name, None)


def _debug_usage(usage: RequestUsage) -> dict[str, int]:
    """Project the shared usage snapshot onto the debug export format."""
    return {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "total_tokens": usage.total_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }


def _usage_status(
    headlines: int, usage: dict[str, int], *, embedding: bool = False
) -> str:
    required = 5 if embedding else 3
    if (headlines & required) == required:
        return "reported"
    return "partial" if headlines or any(usage.values()) else "unavailable"


def _debug_provider_metadata(
    value: Any, credentials: tuple[str, ...]
) -> dict[str, str]:
    result: dict[str, str] = {}
    for source, destination in (
        ("request_id", "request_id"),
        ("_request_id", "request_id"),
        ("id", "response_id"),
    ):
        item = _event_value(value, source)
        if (
            isinstance(item, str)
            and len(item) <= 110
            and _PROVIDER_CORRELATION.fullmatch(item)
            and redact_debug_text(item, credentials) == item
        ):
            result[destination] = item
    for source, destination, allowed in (
        ("code", "code", _DEBUG_PROVIDER_CODES),
        ("param", "parameter", _PROVIDER_SETTINGS),
    ):
        item = _event_value(value, source)
        if (
            isinstance(item, str)
            and item in allowed
            and redact_debug_text(item, credentials) == item
        ):
            result[destination] = item
    return result


def _extract_usage(
    event: Any,
    target: RequestTokenMeasurements | None = None,
    *,
    nested: bool = True,
) -> dict[str, int] | None:
    """Fold a raw event using the same cumulative rules as request accounting."""
    from .context_usage_hardening import (
        RequestTokenMeasurements,
        _capture_provider_usage,
    )

    usage = _event_value(_event_value(event, "response"), "usage") if nested else None
    if usage is None:
        usage = _event_value(event, "usage")
    if not isinstance(usage, Mapping) and not hasattr(usage, "__dict__"):
        return None
    if target is None:
        target = RequestTokenMeasurements()
    _capture_provider_usage(target, usage)
    snapshot = _debug_usage(target.reported)
    return (
        snapshot
        if target.reported_headlines or target.reported_cache or any(snapshot.values())
        else None
    )


def _event_sequence(value: Any, limit: int = MAX_OUTPUT_ITEMS) -> Iterator[Any]:
    return islice(value, limit) if isinstance(value, (list, tuple)) else iter(())


def _has_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _event_has_text(event: Any) -> bool:
    """Detect chat or Responses text without copying provider payloads."""
    event_type = _event_value(event, "type")
    if event_type in (
        "response.output_text.delta",
        "response.refusal.delta",
    ) and _has_text(_event_value(event, "delta")):
        return True
    if event_type == "response.output_text.done":
        return _has_text(_event_value(event, "text"))
    if event_type == "response.refusal.done":
        return _has_text(_event_value(event, "refusal"))
    if event_type == "response.content_part.done":
        return _responses_part_has_text(_event_value(event, "part"))
    if event_type == "response.output_item.done":
        item = _event_value(event, "item")
        return _event_value(item, "type") == "message" and any(
            _responses_part_has_text(part)
            for part in _event_sequence(_event_value(item, "content"))
        )
    return any(
        _has_text(_event_value(_event_value(choice, "delta"), "content"))
        or _has_text(_event_value(_event_value(choice, "delta"), "refusal"))
        for choice in _event_sequence(_event_value(event, "choices"))
    )


def _responses_part_has_text(part: Any) -> bool:
    kind = _event_value(part, "type")
    if kind == "output_text":
        return _has_text(_event_value(part, "text"))
    return kind == "refusal" and _has_text(_event_value(part, "refusal"))


def _event_has_action(event: Any) -> bool:
    """Detect chat or Responses tool activity from raw metadata."""
    event_type = _event_value(event, "type")
    if event_type in (
        "response.function_call_arguments.delta",
        "response.function_call_arguments.done",
        "response.web_search_call.in_progress",
        "response.web_search_call.searching",
        "response.web_search_call.completed",
    ):
        return True
    if any(
        _chat_has_tool_signal(_event_value(choice, "delta"))
        for choice in _event_sequence(_event_value(event, "choices"))
    ):
        return True
    return _event_value(_event_value(event, "item"), "type") in (
        "function_call",
        "web_search_call",
    )


def _chat_has_tool_signal(message: Any) -> bool:
    """Recognize tool-call metadata without validating or parsing arguments."""
    calls = _event_value(message, "tool_calls")
    if not isinstance(calls, (list, tuple)) or not calls:
        return False
    call = calls[0]
    index = _event_value(call, "index")
    function = _event_value(call, "function")
    return (
        (type(index) is int and index >= 0)
        or _event_value(call, "type") == "function"
        or _has_text(_event_value(call, "id"))
        or _has_text(_event_value(function, "name"))
        or _has_text(_event_value(function, "arguments"))
    )


def _completed_output_signals(event: Any) -> tuple[bool, bool]:
    """Identify visible text and tool activity when a whole reply arrives."""
    choices = _event_value(event, "choices")
    text = action = False
    if isinstance(choices, (list, tuple)):
        for choice in _event_sequence(choices):
            message = _event_value(choice, "message")
            text |= _has_text(_event_value(message, "content")) or _has_text(
                _event_value(message, "refusal")
            )
            action |= _chat_has_tool_signal(message)
        return text, action
    remaining = MAX_OUTPUT_NODES
    for item in _event_sequence(_event_value(event, "output")):
        kind = _event_value(item, "type")
        if kind in ("function_call", "web_search_call"):
            action = True
        if kind == "message" and not text:
            for part in _event_sequence(_event_value(item, "content"), remaining):
                remaining -= 1
                if _responses_part_has_text(part):
                    text = True
                    break
    return text, action


@dataclass(slots=True)
class DebugProviderRequest:
    """A bounded record of one provider invocation during a debug run."""

    request_id: str
    api_surface: str
    started_at: str
    started_offset_ms: int
    request: dict[str, Any]
    metrics: dict[str, Any]
    stream_open_ms: int | None = None
    dispatch_offset_ms: int | None = None
    diagnostic_preparation_ms: int | None = None
    sdk_submissions: int | None = None
    remaining_reply_ms: int | None = None
    after_tool: bool = False
    response_received_ms: int | None = None
    response_consumed_ms: int | None = None
    response_validated_ms: int | None = None
    first_event_ms: int | None = None
    first_text_ms: int | None = None
    first_text_estimate_ms: int | None = None
    first_action_ms: int | None = None
    first_action_estimate_ms: int | None = None
    duration_ms: int | None = None
    successful: bool | None = None
    error_type: str | None = None
    error: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    usage_headlines: int = 0
    usage_cache_reported: bool = False
    provider_correlation: dict[str, str] = field(default_factory=dict)
    response_events: list[Any] = field(default_factory=list)
    response_events_truncated: bool = False
    response_events_redacted: bool = False
    response_events_omitted: int = 0
    embedding_vectors_omitted: int = 0
    terminal_event: dict[str, Any] | None = None
    purpose: str | None = None
    capture_incomplete: bool = False
    _started_monotonic: float = field(default=0.0, repr=False)
    _event_bytes: int = field(default=0, repr=False)
    _event_characters: int = field(default=0, repr=False)
    _event_capture_stopped: bool = field(default=False, repr=False)
    _event_signal_scans: int = field(default=0, repr=False)
    _event_scan_limited: bool = field(default=False, repr=False)
    _terminal_signal_scanned: bool = field(default=False, repr=False)
    _invalidated: bool = field(default=False, repr=False)
    _budget: _CaptureBudget | None = field(default=None, repr=False)
    _usage_measurements: RequestTokenMeasurements | None = field(
        default=None, repr=False
    )
    _usage_authoritative: bool = field(default=False, repr=False)
    _finalized_by_owner: bool = field(default=False, repr=False)
    _stream_redaction: StreamCredentialRedactor | None = field(default=None, repr=False)

    def add_event(self, event: Any, *, completed: bool = False) -> None:
        """Retain provider events up to a hard per-request byte ceiling."""
        if self._finalized_by_owner or self._invalidated:
            return
        if not self._usage_authoritative:
            with debug_capture(self):
                from .context_usage_hardening import RequestTokenMeasurements

                if self._usage_measurements is None:
                    self._usage_measurements = RequestTokenMeasurements()
                if usage := _extract_usage(
                    event,
                    self._usage_measurements,
                    nested=self.api_surface == "responses" and not completed,
                ):
                    self.usage = usage
                    self.usage_headlines = self._usage_measurements.reported_headlines
                    self.usage_cache_reported = self._usage_measurements.reported_cache
        with debug_capture(self):
            self._record_event_signals(event, completed=completed)
        with debug_capture(self):
            try:
                self._retain_event(event)
            except Exception, CancelledError:
                self.response_events_truncated = True
                raise

    def _record_event_signals(self, event: Any, *, completed: bool) -> None:
        now_ms = int((time.monotonic() - self._started_monotonic) * 1000)
        if self.first_event_ms is None:
            self.first_event_ms = now_ms
        # Diagnostics are bounded field reads from the wire object. The
        # retention serializer can omit any key once its budget is exhausted.
        kind = _event_value(event, "type")
        terminal = (
            _event_value(event, "response")
            if kind in ("response.completed", "response.incomplete", "response.failed")
            else event
            if completed
            else None
        )
        if terminal is not None:
            text = action = False
            if not self._terminal_signal_scanned:
                self._terminal_signal_scanned = True
                if self.first_text_ms is None or self.first_action_ms is None:
                    text, action = _completed_output_signals(terminal)
            if text and self.first_text_ms is None:
                if self._event_scan_limited:
                    self.first_text_estimate_ms = now_ms
                else:
                    self.first_text_ms = now_ms
            if action and self.first_action_ms is None:
                if self._event_scan_limited:
                    self.first_action_estimate_ms = now_ms
                else:
                    self.first_action_ms = now_ms
        if self.terminal_event is None and (
            terminal is not None or kind in ("response.failed", "error")
        ):
            status = _event_value(terminal, "status")
            self.terminal_event = {
                "type": kind
                if kind
                in (
                    "response.completed",
                    "response.incomplete",
                    "response.failed",
                    "error",
                )
                else "completed_response",
                "status": status
                if status in ("completed", "incomplete", "failed")
                else None,
                "at_ms": now_ms,
            }
            credentials = self._budget.credentials if self._budget is not None else ()
            for source in (
                terminal,
                _event_value(terminal, "error"),
                event if kind == "error" else None,
            ):
                self.provider_correlation.update(
                    _debug_provider_metadata(source, credentials)
                )
        elif terminal is None and (
            self.first_text_ms is None or self.first_action_ms is None
        ):
            if self._event_signal_scans >= _MAX_EVENT_SIGNAL_SCANS:
                self._event_scan_limited = True
            else:
                self._event_signal_scans += 1
                if self.first_text_ms is None and _event_has_text(event):
                    self.first_text_ms = now_ms
                if self.first_action_ms is None and _event_has_action(event):
                    self.first_action_ms = now_ms
        if (
            self.api_surface == "responses"
            and (
                kind == "response.incomplete"
                or _event_value(event, "status") == "incomplete"
            )
            and responses_incomplete_reason(
                terminal if kind == "response.incomplete" else event
            )
            == "max_output_tokens"
        ):
            self.finish(successful=False, error=TokenLengthExceededError(None))

    def _retain_event(self, event: Any) -> None:
        budget = self._budget
        if self._event_capture_stopped or (
            budget is not None and budget.remaining < 128
        ):
            self._stop_event_capture()
            return
        limit = DEBUG_MAX_EVENT_CAPTURE_BYTES
        if budget is not None:
            limit = min(budget.remaining, limit)
        event_budget = _CaptureBudget(
            limit,
            credentials=budget.credentials if budget is not None else (),
            omit_embedding_vectors=self.api_surface == "embeddings",
        )
        try:
            serialized = _jsonable(event, budget=event_budget)
        finally:
            if budget is not None:
                budget.take(limit - event_budget.remaining)
        try:
            event_json = json.dumps(
                serialized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            event_size = len(event_json.encode("utf-8"))
        except UnicodeEncodeError:
            self._stop_event_capture()
            return
        if self._event_bytes + event_size > DEBUG_MAX_EVENT_BYTES:
            self._stop_event_capture()
            return
        redactor = self._stream_redaction
        if redactor is not None:
            try:
                redacted, removed_chars, removed_bytes = redactor.redact(serialized)
            except Exception, CancelledError:
                self._stop_event_capture()
                raise
            self._event_bytes -= removed_bytes
            self._event_characters -= removed_chars
            self.response_events_redacted |= redacted
        self.response_events.append(serialized)
        self._event_bytes += event_size
        self._event_characters += len(event_json)
        self.response_events_truncated |= event_budget.truncated
        self.response_events_redacted |= event_budget.redacted
        if (
            redactor is not None
            and self.response_events_redacted
            and budget is not None
            and budget.possible_credential_prefix
        ):
            # A bounded match can end before the credential does. Later deltas
            # have no reliable end marker. Stop only private event retention,
            # counting omissions when they arrive, and keep processing signals.
            self._event_capture_stopped = True
            self._stream_redaction = None
        self.embedding_vectors_omitted += event_budget.omitted

    def _stop_event_capture(self) -> None:
        self._event_capture_stopped = True
        self._stream_redaction = None
        self.response_events_truncated = True
        self.response_events_omitted += 1

    @property
    def is_capture_incomplete(self) -> bool:
        return (
            self.capture_incomplete
            or self.response_events_truncated
            or bool(self.metrics.get("request_capture_truncated"))
            or bool(self.metrics.get("payload_metrics_partial"))
            or bool(self.metrics.get("effective_settings_truncated"))
            or bool(self.metrics.get("available_tools_truncated"))
        )

    def set_accounted_usage(
        self,
        usage: RequestUsage,
        headlines: int | None = None,
        cache_reported: bool | None = None,
    ) -> None:
        """Publish the request owner's settled usage, including trailing recovery."""
        if self._invalidated:
            return
        self._usage_authoritative = True
        self._usage_measurements = None
        snapshot = _debug_usage(usage)
        if headlines is not None:
            self.usage_headlines = headlines
        if cache_reported is not None:
            self.usage_cache_reported = cache_reported
        if self.usage or headlines or cache_reported or any(snapshot.values()):
            self.usage = snapshot

    @property
    def first_text_status(self) -> str:
        return self._signal_status(self.first_text_ms, self.first_text_estimate_ms)

    @property
    def first_action_status(self) -> str:
        return self._signal_status(self.first_action_ms, self.first_action_estimate_ms)

    def _signal_status(self, observed: int | None, estimate: int | None) -> str:
        if observed is not None:
            return "observed"
        if estimate is not None:
            return "terminal_estimate"
        return "scan_limited" if self._event_scan_limited else "unavailable"

    @property
    def usage_status(self) -> str:
        return _usage_status(
            self.usage_headlines, self.usage, embedding=self.api_surface == "embeddings"
        )

    def finish(
        self,
        *,
        successful: bool,
        error: BaseException | None = None,
        authoritative: bool = False,
    ) -> None:
        if self._invalidated or (self._finalized_by_owner and not authoritative):
            return
        if authoritative:
            self._finalized_by_owner = True
            self._stream_redaction = None
            self.response_validated_ms = int(
                (time.monotonic() - self._started_monotonic) * 1000
            )
        # A normal EOF/close cannot undo a token-limit terminal event. A response
        # consumer may accept it, such as Test assistant's cap warning probe.
        if (
            successful
            and not authoritative
            and self.error_type == TokenLengthExceededError.__name__
        ):
            return
        if self.duration_ms is None:
            self.duration_ms = int((time.monotonic() - self._started_monotonic) * 1000)
        self.successful = successful
        self.error_type = type(error).__name__ if error is not None else None
        self.error = provider_error_metadata(error) if error is not None else {}
        if error is not None:
            self.provider_correlation.update(
                _debug_provider_metadata(
                    error, self._budget.credentials if self._budget is not None else ()
                )
            )

    def as_dict(self) -> dict[str, Any]:
        data = {
            item.name: getattr(self, item.name)
            for item in fields(self)
            if not item.name.startswith("_")
        }
        data["capture_incomplete"] = self.is_capture_incomplete
        data["usage_status"] = self.usage_status
        data["first_text_status"] = self.first_text_status
        data["first_action_status"] = self.first_action_status
        return provider_diagnostics(self, data)


@dataclass(slots=True)
class DebugTrace:
    """Bounded local troubleshooting capture for one Home Assistant turn."""

    debug_id: str
    entry_id: str
    subentry_id: str
    started_at: str
    user_input: dict[str, Any]
    incoming_conversation_id: str | None
    completed_at: str | None = None
    duration_ms: int = 0
    successful: bool | None = None
    error_type: str | None = None
    error: dict[str, Any] = field(default_factory=dict)
    usage_run_id: str | None = None
    continuity: dict[str, Any] = field(default_factory=dict)
    phases_ms: dict[str, int] = field(default_factory=dict)
    system_prompt: str | None = None
    prompt_metrics: dict[str, Any] = field(default_factory=dict)
    memory: dict[str, Any] = field(default_factory=dict)
    provider_requests: list[DebugProviderRequest] = field(default_factory=list)
    result: Any = None
    notes: list[str] = field(default_factory=list)
    capture_incomplete: bool = False
    capture_fields: dict[str, dict[str, bool]] = field(default_factory=dict)
    provider_requests_omitted: int = 0
    timeline: list[dict[str, Any]] = field(default_factory=list)
    phase: str = "admitted"
    timeline_omitted: int = 0
    first_answer_ms: int | None = None
    first_answer_source: str | None = None
    omitted_usage: dict[str, int] = field(default_factory=dict)
    omitted_usage_reported: int = 0
    omitted_usage_partial: int = 0
    provider_counts: dict[str, int] = field(default_factory=dict)
    _closed: bool = field(default=False, repr=False)
    _invalidated: bool = field(default=False, repr=False)
    _retained_size: int = field(default=0, repr=False)
    _started_monotonic: float = field(default=0.0, repr=False)
    _capture_camera: bool = field(default=False, repr=False)
    _camera_frame: CameraFrame | None = field(default=None, repr=False)
    _camera_pool: ReferenceType[_DebugPool] | None = field(default=None, repr=False)
    _camera_expiry: TimerHandle | None = field(default=None, repr=False)
    _budget: _CaptureBudget = field(
        default_factory=lambda: _CaptureBudget(DEBUG_MAX_RUN_BYTES), repr=False
    )
    _analysis: _CaptureBudget = field(
        default_factory=lambda: _CaptureBudget(_MAX_RUN_ANALYSIS), repr=False
    )
    _omitted_model_cache: ModelCacheMeasurements = field(
        default_factory=ModelCacheMeasurements, repr=False
    )

    @property
    def camera_frame(self) -> CameraFrame | None:
        """Return the separate volatile attachment, outside every JSON projection."""
        return self._camera_frame

    def retain_camera_frame(self, frame: CameraFrame) -> None:
        """Keep the exact submitted JPEG only with explicit opt-in and budget."""
        if (
            self._capture_camera
            and not self._closed
            and self._camera_frame is None
            and self._budget.take(_frame_bytes(frame))
        ):
            self._camera_frame = frame
            self._camera_expiry = get_running_loop().call_later(
                DEBUG_CAMERA_FRAME_TTL, self.clear_camera_frame
            )

    def clear_camera_frame(self) -> None:
        self._capture_camera = False
        if self._camera_pool is not None and (pool := self._camera_pool()) is not None:
            pool.release_frame(self)
        self._camera_pool = None
        self._camera_frame = None
        if self._camera_expiry is not None:
            self._camera_expiry.cancel()
            self._camera_expiry = None

    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self._started_monotonic) * 1000))

    def record_phase(self, phase: str, details: dict[str, Any] | None = None) -> None:
        if self._invalidated:
            return
        self.phase = phase
        if len(self.timeline) >= _MAX_TIMELINE_ENTRIES:
            self.timeline_omitted += 1
            return
        event: dict[str, Any] = {"phase": phase, "at_ms": self.elapsed_ms()}
        if details is not None:
            detail_limit = (
                4_096
                if phase in {"camera_acquisition", "camera_continuation"}
                else 2_048
            )
            budget = _CaptureBudget(detail_limit, credentials=self._budget.credentials)
            event["details"] = _jsonable(details, budget=budget)
            if budget.truncated or budget.redacted:
                event["details_truncated"] = budget.truncated
                event["details_redacted"] = budget.redacted
                self.capture_incomplete |= budget.truncated
        self.timeline.append(event)

    def settle_omitted_usage(
        self,
        usage: dict[str, int],
        headlines: int,
        surface: str,
        *,
        cache_reported: bool = False,
    ) -> None:
        from .usage import add_usage_counts

        status = _usage_status(headlines, usage, embedding=surface == "embeddings")
        self.omitted_usage_reported += status == "reported"
        self.omitted_usage_partial += status == "partial"
        for key, value in usage.items():
            self.omitted_usage[key] = add_usage_counts(
                self.omitted_usage.get(key, 0), value
            )
        if surface in _MODEL_API_SURFACES:
            self._omitted_model_cache.add(usage, headlines, cache_reported)

    def payload_metrics(
        self,
        value: Any,
        *,
        snapshot: Any = _UNAVAILABLE,
        encoded: str | None = None,
        schema_path: tuple[str, ...] | None = None,
    ) -> tuple[int | None, str | None]:
        limit = min(self._analysis.remaining, _MAX_PAYLOAD_ANALYSIS)
        if limit < 128:
            return None, None
        budget = _CaptureBudget(
            limit,
            credentials=self._budget.credentials,
            string_limit=_MAX_PAYLOAD_ANALYSIS,
        )
        try:
            return _original_payload_metrics(
                value,
                budget=budget,
                snapshot=snapshot,
                encoded=encoded,
                schema_path=schema_path,
            )
        finally:
            self._analysis.take(limit - budget.remaining)

    def capture_value(self, name: str, value: Any) -> Any:
        """Charge an individual field to the run budget and record its capture state."""
        if self._invalidated:
            return None
        fixed_limit = {
            "user_input": _MAX_CONTEXT_BYTES,
            "incoming_conversation_id": 2_048,
            "continuity.admitted_conversation_id": 2_048,
            "continuity": _MAX_CONTEXT_BYTES,
            "continuity.scope": _MAX_CONTEXT_BYTES,
            "result": _MAX_TERMINAL_BYTES,
        }.get(name)
        limit = fixed_limit if fixed_limit is not None else self._budget.remaining
        budget = _CaptureBudget(limit, credentials=self._budget.credentials)
        state = {"captured": False, "truncated": True, "redacted": False}
        self.capture_fields[name] = state
        try:
            captured = _jsonable(value, budget=budget)
            state.update(
                captured=limit >= 128,
                truncated=budget.truncated,
                redacted=budget.redacted,
            )
            return captured
        finally:
            if fixed_limit is None:
                self._budget.take(limit - budget.remaining)
            self.capture_incomplete |= state["truncated"]

    def start_provider_request(
        self,
        api_surface: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        purpose: str | None = None,
        prompt_lengths: tuple[int, int] | None = None,
    ) -> DebugProviderRequest | None:
        if self._invalidated:
            return None
        self.provider_counts[api_surface] = self.provider_counts.get(api_surface, 0) + 1
        if len(self.provider_requests) >= DEBUG_MAX_PROVIDER_REQUESTS:
            note = "Additional provider calls were omitted from capture."
            if note not in self.notes:
                self.notes.append(note)
            self.provider_requests_omitted += 1
            self.capture_incomplete = True
            return None
        capture_limit = min(DEBUG_MAX_REQUEST_BYTES, self._budget.remaining)
        capture_budget = _CaptureBudget(
            capture_limit, credentials=self._budget.credentials
        )
        request_data = {"args": args, "kwargs": kwargs}
        try:
            request_payload = _jsonable(
                request_data, budget=capture_budget, _schema_path=()
            )
        finally:
            self._budget.take(capture_limit - capture_budget.remaining)
        if not isinstance(request_payload, dict):
            request_payload = {"__debug_truncated__": True}
        input_value = kwargs.get("input", kwargs.get("messages"))
        tools = kwargs.get("tools")
        encoded = json.dumps(
            request_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        safe_kwargs = request_payload.get("kwargs")
        if capture_budget.truncated or not isinstance(safe_kwargs, dict):
            safe_kwargs = None
        if capture_limit >= 128:
            request_chars, request_hash = self.payload_metrics(
                request_data,
                schema_path=(),
                snapshot=request_payload if safe_kwargs is not None else _UNAVAILABLE,
                encoded=encoded if safe_kwargs is not None else None,
            )
            input_chars, input_hash = self.payload_metrics(
                input_value,
                snapshot=(
                    safe_kwargs.get("input", safe_kwargs.get("messages"))
                    if safe_kwargs is not None
                    else _UNAVAILABLE
                ),
            )
            tool_chars, tool_hash = self.payload_metrics(
                tools,
                schema_path=("kwargs", "tools"),
                snapshot=safe_kwargs.get("tools")
                if safe_kwargs is not None
                else _UNAVAILABLE,
            )
        else:
            request_chars = request_hash = input_chars = input_hash = tool_chars = (
                tool_hash
            ) = None
        captured_chars = len(encoded)
        tool_count = len(tools) if isinstance(tools, list) else 0
        metrics: dict[str, Any] = {
            "request_characters": request_chars,
            "request_sha256": request_hash,
            "captured_request_characters": captured_chars,
            "request_captured": "args" in request_payload
            or "kwargs" in request_payload,
            "request_capture_truncated": capture_budget.truncated,
            "request_capture_redacted": capture_budget.redacted,
            "payload_metric_basis": "credential_redacted_json",
            "payload_metrics_partial": None in (request_chars, input_chars, tool_chars),
            "payload_breakdown_partial": True,
            "input_characters": input_chars,
            "input_sha256": input_hash,
            "tool_count": tool_count,
            "tool_characters": tool_chars,
            "tools_sha256": tool_hash,
        }
        settings = {}
        settings_truncated = False
        settings_redacted = False
        extra_settings = kwargs.get("extra_body")
        for key in _PROVIDER_SETTINGS:
            if isinstance(extra_settings, dict) and key in extra_settings:
                value = extra_settings[key]
            elif key in kwargs:
                value = kwargs[key]
            else:
                continue
            settings_budget = _CaptureBudget(
                _MAX_SETTINGS_BYTES // len(_PROVIDER_SETTINGS),
                credentials=self._budget.credentials,
            )
            settings[key] = _jsonable(
                value, budget=settings_budget, _schema_path=("kwargs", key)
            )
            settings_truncated |= settings_budget.truncated
            settings_redacted |= settings_budget.redacted
        tool_availability = _CaptureBudget(
            _MAX_SETTINGS_BYTES, credentials=self._budget.credentials
        )
        names = []
        if isinstance(tools, list):
            for tool in islice(tools, 128):
                if isinstance(tool, dict):
                    function = tool.get("function")
                    spec = function if isinstance(function, dict) else tool
                    names.append(spec.get("name", tool.get("type")))
        tool_names = _jsonable(names, budget=tool_availability)
        metrics.update(
            effective_settings=settings,
            effective_settings_truncated=settings_truncated,
            effective_settings_redacted=settings_redacted,
            available_tools=tool_names,
            available_tools_truncated=(
                tool_availability.truncated or tool_count > len(tool_names)
            ),
            available_tools_redacted=tool_availability.redacted,
        )
        provider_request = DebugProviderRequest(
            request_id=uuid4().hex,
            api_surface=api_surface,
            started_at=_iso_now(),
            started_offset_ms=int((time.monotonic() - self._started_monotonic) * 1000),
            request=request_payload,
            metrics=metrics,
            purpose=purpose,
            _started_monotonic=time.monotonic(),
            _budget=self._budget,
        )
        self.provider_requests.append(provider_request)
        with debug_capture(provider_request):
            record_provider_metrics(
                self,
                provider_request,
                api_surface,
                kwargs,
                prompt_lengths=prompt_lengths,
            )
        return provider_request

    @property
    def is_capture_incomplete(self) -> bool:
        return (
            self.capture_incomplete
            or self.provider_requests_omitted > 0
            or self.timeline_omitted > 0
            or any(request.is_capture_incomplete for request in self.provider_requests)
        )

    def run_dict(self, *, normalize: bool = False) -> dict[str, Any]:
        try:
            data = {
                "debug_id": self.debug_id,
                "entry_id": self.entry_id,
                "subentry_id": self.subentry_id,
                "started_at": self.started_at,
                "completed_at": self.completed_at,
                "duration_ms": self.duration_ms,
                "successful": self.successful,
                "error_type": self.error_type,
                "error": self.error,
                "usage_run_id": self.usage_run_id,
                "user_input": self.user_input,
                "incoming_conversation_id": self.incoming_conversation_id,
                "continuity": self.continuity,
                "phases_ms": self.phases_ms,
                "system_prompt": self.system_prompt,
                "prompt_metrics": self.prompt_metrics,
                "memory": self.memory,
                "result": self.result,
                "notes": list(self.notes),
                "capture_incomplete": self.is_capture_incomplete,
                "capture_fields": self.capture_fields.copy(),
                "provider_requests_omitted": self.provider_requests_omitted,
                "provider_request_count": len(self.provider_requests)
                + self.provider_requests_omitted,
                "timeline": self.timeline,
                "timeline_omitted": self.timeline_omitted,
                **first_text_latency(self.provider_requests),
                "first_answer_ms": self.first_answer_ms,
                "first_answer_source": self.first_answer_source,
                **self.usage_summary(),
            }
            if normalize:
                budget = _CaptureBudget(
                    DEBUG_MAX_RUN_BYTES, credentials=self._budget.credentials
                )
                data = _jsonable(data, budget=budget)
                if budget.truncated:
                    data["capture_incomplete"] = True
            return trace_diagnostics(self, data)
        except Exception:
            return {
                "debug_id": str(getattr(self, "debug_id", "")),
                "diagnostics_error": "trace_serialization_failed",
                "capture_incomplete": True,
            }

    def as_dict(self) -> dict[str, Any]:
        data = self.run_dict(normalize=True)
        if data.get("diagnostics_error") == "trace_serialization_failed":
            return data
        providers = []
        for request in self.provider_requests:
            try:
                providers.append(request.as_dict())
            except Exception:
                providers.append({"diagnostics_error": "provider_capture_unreadable"})
        data["provider_requests"] = providers
        return data

    def usage_summary(self) -> dict[str, Any]:
        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
        }
        from .usage import add_usage_counts

        usage.update(self.omitted_usage)
        for request in self.provider_requests:
            for key in usage:
                usage[key] = add_usage_counts(
                    usage[key], int(request.usage.get(key, 0))
                )
        total = len(self.provider_requests) + self.provider_requests_omitted
        full = self.omitted_usage_reported + sum(
            r.usage_status == "reported" for r in self.provider_requests
        )
        partial = self.omitted_usage_partial + sum(
            r.usage_status == "partial" for r in self.provider_requests
        )
        return {
            **usage,
            "usage_status": (
                "no_provider_calls"
                if not total
                else "reported"
                if full == total
                else "partial"
                if full or partial
                else "unavailable"
            ),
            "usage_requests_reported": full,
            "usage_requests_partial": partial,
            "usage_requests_unavailable": max(0, total - full - partial),
        }

    def summary(self) -> dict[str, Any]:
        data = {
            "debug_id": self.debug_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "successful": self.successful,
            "error_type": self.error_type,
            "error": self.error,
            "usage_run_id": self.usage_run_id,
            "incoming_conversation_id": self.incoming_conversation_id,
            "resolved_conversation_id": self.continuity.get("resolved_conversation_id"),
            "continuity_resumed": self.continuity.get("resumed"),
            "continuity_mode": self.continuity.get("mode"),
            "continuity_history_source": self.continuity.get("history_source"),
            "admitted_conversation_id": self.continuity.get("admitted_conversation_id"),
            "restored_history_items": int(
                self.continuity.get("restored_history_items") or 0
            ),
            "provider_request_count": len(self.provider_requests)
            + self.provider_requests_omitted,
            "provider_requests_omitted": self.provider_requests_omitted,
            **first_text_latency(self.provider_requests),
            "first_answer_ms": self.first_answer_ms,
            "first_answer_source": self.first_answer_source,
            "capture_incomplete": self.is_capture_incomplete,
            **self.usage_summary(),
        }
        return summary_diagnostics(self, data)


class _DebugPool:
    """Shared admission and oldest-first retention across configured assistants."""

    def __init__(self) -> None:
        self.active: dict[str, DebugTrace] = {}
        self.retained: dict[str, tuple[DebugManager, DebugTrace]] = {}
        self.retained_bytes = 0
        self.evictions: Counter[str] = Counter()
        self.omissions: Counter[str] = Counter()

    def release_frame(self, trace: DebugTrace) -> None:
        """Refund just the attachment if the rest of the run is still retained."""
        item = self.retained.get(trace.debug_id)
        if item is not None and trace.camera_frame is not None:
            manager, _ = item
            size = _frame_bytes(trace.camera_frame)
            trace._retained_size -= size
            manager._retained_bytes -= size
            self.retained_bytes -= size

    def discard(self, trace: DebugTrace, reason: str) -> None:
        item = self.retained.pop(trace.debug_id, None)
        if item is not None:
            manager, _ = item
            manager._runs.remove(trace)
            manager._retained_bytes -= trace._retained_size
            self.retained_bytes -= trace._retained_size
            trace.clear_camera_frame()
            self.evictions[reason] += 1


class DebugManager:
    """Per-agent in-memory, bounded debug state."""

    def __init__(self, pool: _DebugPool | None = None) -> None:
        self.enabled = False
        self.capture_camera_frames = False
        self.limit = DEBUG_DEFAULT_LIMIT
        self._runs: deque[DebugTrace] = deque()
        self._pool = pool if pool is not None else _DebugPool()
        self._active: dict[str, DebugTrace] = {}
        self._retained_bytes = 0
        self._omissions: Counter[str] = Counter()

    def _omit(self, reason: str, count: int = 1) -> None:
        if count:
            self._omissions[reason] += count
            self._pool.omissions[reason] += count

    def configure(
        self,
        *,
        enabled: bool | None = None,
        limit: int | None = None,
        capture_camera_frames: bool | None = None,
    ) -> None:
        if limit is not None:
            if limit not in DEBUG_ALLOWED_LIMITS:
                raise ValueError(
                    "Debug run limit must be one of "
                    + ", ".join(str(item) for item in DEBUG_ALLOWED_LIMITS)
                )
            if limit != self.limit:
                self.limit = limit
                while len(self._runs) > self.limit:
                    self._pool.discard(self._runs[0], "assistant_count")
        if enabled is not None:
            self.enabled = enabled
        if capture_camera_frames is not None:
            self.capture_camera_frames = capture_camera_frames
            if not capture_camera_frames:
                for trace in chain(self._runs, self._active.values()):
                    trace.clear_camera_frame()

    def begin(
        self,
        *,
        entry_id: str,
        subentry_id: str,
        user_input: Any,
        incoming_conversation_id: str | None,
        credential: str | None = None,
        header_secrets: tuple[str, ...] | None = (),
    ) -> DebugTrace | None:
        if header_secrets is None:
            self._omit("header_redaction_limit")
            return None
        if len(self._active) >= DEBUG_MAX_ACTIVE_PER_ASSISTANT:
            self._omit("assistant_active_limit")
            return None
        if len(self._pool.active) >= DEBUG_MAX_ACTIVE_RUNS:
            self._omit("integration_active_limit")
            return None
        secret = credential[:_CREDENTIAL_PREFIX_LENGTH] if credential else ""
        credentials = (
            tuple(
                dict.fromkeys(
                    (
                        secret,
                        quote(secret, safe="", errors="surrogatepass"),
                        quote_plus(secret, errors="surrogatepass"),
                    )
                )
            )
            if secret
            else ()
        )
        credentials += header_secrets
        budget = _CaptureBudget(
            DEBUG_MAX_RUN_BYTES,
            credentials=credentials,
            possible_credential_prefix=(
                len(credential or "") > _CREDENTIAL_PREFIX_LENGTH
                or any(
                    len(value) >= _CREDENTIAL_PREFIX_LENGTH for value in header_secrets
                )
            ),
        )
        trace = DebugTrace(
            debug_id=uuid4().hex,
            entry_id=entry_id,
            subentry_id=subentry_id,
            started_at=_iso_now(),
            user_input={},
            incoming_conversation_id=None,
            _started_monotonic=time.monotonic(),
            _budget=budget,
            _capture_camera=self.capture_camera_frames,
        )
        with debug_capture(trace):
            trace.user_input = trace.capture_value("user_input", user_input)
        with debug_capture(trace):
            trace.incoming_conversation_id = trace.capture_value(
                "incoming_conversation_id", incoming_conversation_id
            )
        self._active[trace.debug_id] = self._pool.active[trace.debug_id] = trace
        return trace

    def finish(
        self,
        trace: DebugTrace,
        *,
        successful: bool,
        result: Any = None,
        error: BaseException | None = None,
    ) -> None:
        if self._active.pop(trace.debug_id, None) is None:
            return
        self._pool.active.pop(trace.debug_id, None)
        trace._closed = True
        if not trace._invalidated:
            with debug_capture(trace):
                trace.record_phase(
                    "cancelled" if isinstance(error, CancelledError) else "completed"
                )
                response = getattr(result, "response", None)
                if error is None and isinstance(response, IntentResponse):
                    successful = response.error_code is None
                    if successful:
                        trace.error_type = None
                        trace.error = {}
                    elif trace.error_type is None:
                        trace.error_type = "IntentError"
        trace.successful = successful
        with debug_capture(trace):
            trace.completed_at = _iso_now()
            trace.duration_ms = int(
                (time.monotonic() - trace._started_monotonic) * 1000
            )
        if error is not None:
            trace.error_type = type(error).__name__
            with debug_capture(trace):
                trace.error = provider_error_metadata(error)
        if result is not None:
            with debug_capture(trace):
                trace.result = trace.capture_value("result", result)
        trace._budget.credentials = ()
        for request in trace.provider_requests:
            request._invalidated = True
            request._budget = None
            request._usage_measurements = None
            request._stream_redaction = None
        self._omit("incomplete_runs", int(trace.is_capture_incomplete))
        self._omit("provider_requests", trace.provider_requests_omitted)
        self._omit(
            "provider_events",
            sum(r.response_events_omitted for r in trace.provider_requests),
        )
        self._omit(
            "embedding_vectors",
            sum(r.embedding_vectors_omitted for r in trace.provider_requests),
        )
        trace._retained_size = _retained_bytes(trace)
        if trace._retained_size > min(
            DEBUG_MAX_RETAINED_BYTES, DEBUG_MAX_TOTAL_RETAINED_BYTES
        ):
            trace.clear_camera_frame()
            self._omit("run_too_large_to_retain")
            return
        self._runs.append(trace)
        self._retained_bytes += trace._retained_size
        self._pool.retained[trace.debug_id] = (self, trace)
        self._pool.retained_bytes += trace._retained_size
        if trace.camera_frame is not None:
            trace._camera_pool = ref(self._pool)
        while len(self._runs) > self.limit:
            self._pool.discard(self._runs[0], "assistant_count")
        while self._retained_bytes > DEBUG_MAX_RETAINED_BYTES:
            self._pool.discard(self._runs[0], "assistant_bytes")
        while len(self._pool.retained) > DEBUG_MAX_TOTAL_RETAINED_RUNS:
            _, oldest = next(iter(self._pool.retained.values()))
            self._pool.discard(oldest, "integration_count")
        while self._pool.retained_bytes > DEBUG_MAX_TOTAL_RETAINED_BYTES:
            _, oldest = next(iter(self._pool.retained.values()))
            self._pool.discard(oldest, "integration_bytes")

    def clear(self) -> int:
        count = len(self._runs)
        while self._runs:
            self._pool.discard(self._runs[0], "cleared")
        for trace in self._active.values():
            self._pool.active.pop(trace.debug_id, None)
            trace._invalidated = trace._closed = True
            trace.clear_camera_frame()
            trace._budget.credentials = ()
            trace.user_input = {}
            trace.continuity.clear()
            trace.timeline.clear()
            trace.memory.clear()
            trace.system_prompt = trace.result = None
            for request in trace.provider_requests:
                request._invalidated = True
                request._budget = None
                request._usage_measurements = None
                request._stream_redaction = None
                request.request.clear()
                request.metrics.clear()
                request.response_events.clear()
            trace.provider_requests.clear()
        self._omit("active_runs_cleared", len(self._active))
        self._active.clear()
        return count

    def summaries(self) -> list[dict[str, Any]]:
        return [trace.summary() for trace in reversed(self._runs)]

    def get(self, debug_id: str) -> dict[str, Any] | None:
        trace = self.get_capture(debug_id)
        return trace.as_dict() if trace is not None else None

    def get_capture(self, debug_id: str) -> DebugTrace | None:
        retained = self._pool.retained.get(debug_id)
        if retained is not None and retained[0] is self:
            return retained[1]
        return None

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "capture_camera_frames": self.capture_camera_frames,
            "limit": self.limit,
            "count": len(self._runs),
            "allowed_limits": list(DEBUG_ALLOWED_LIMITS),
            "volatile": True,
            "active_runs": [
                {
                    "debug_id": trace.debug_id,
                    "elapsed_ms": trace.elapsed_ms(),
                    "phase": trace.phase,
                }
                for trace in self._active.values()
            ],
            "resources": {
                "active_runs": len(self._active),
                "active_run_limit": DEBUG_MAX_ACTIVE_PER_ASSISTANT,
                "retained_bytes": self._retained_bytes,
                "retained_byte_limit": DEBUG_MAX_RETAINED_BYTES,
                "omissions": dict(self._omissions),
                "integration_active_runs": len(self._pool.active),
                "integration_active_run_limit": DEBUG_MAX_ACTIVE_RUNS,
                "integration_retained_runs": len(self._pool.retained),
                "integration_retained_run_limit": DEBUG_MAX_TOTAL_RETAINED_RUNS,
                "integration_retained_bytes": self._pool.retained_bytes,
                "integration_retained_byte_limit": DEBUG_MAX_TOTAL_RETAINED_BYTES,
                "integration_active_payload_budget_used": sum(
                    DEBUG_MAX_RUN_BYTES - trace._budget.remaining
                    for trace in self._pool.active.values()
                ),
                "integration_active_analysis_budget_used": sum(
                    _MAX_RUN_ANALYSIS - trace._analysis.remaining
                    for trace in self._pool.active.values()
                ),
                "integration_evictions": dict(self._pool.evictions),
                "integration_omissions": dict(self._pool.omissions),
            },
        }


def latest_capture_status(
    hass: Any, entry_id: str, subentry_id: str
) -> dict[str, Any] | None:
    """Read only the last retained, finished run. Never start or enable capture."""
    manager: DebugManager | None = hass.data.get(_DEBUG_MANAGERS, {}).get(
        (entry_id, subentry_id)
    )
    if manager is None or not manager._runs:
        return None
    trace = manager._runs[-1]
    if (
        trace._invalidated
        or not trace._closed
        or trace.entry_id != entry_id
        or trace.subentry_id != subentry_id
    ):
        return None
    return support_capture_status(trace)


def get_debug_manager(hass: Any, entry_id: str, subentry_id: str) -> DebugManager:
    managers = hass.data.setdefault(_DEBUG_MANAGERS, {})
    key = (entry_id, subentry_id)
    if key not in managers:
        pool = hass.data.get(_DEBUG_POOL)
        if pool is None:
            pool = hass.data[_DEBUG_POOL] = _DebugPool()
        managers[key] = DebugManager(pool)
    return cast(DebugManager, managers[key])


def current_debug_trace() -> DebugTrace | None:
    trace = _ACTIVE_DEBUG_TRACE.get()
    if trace is not None and (getattr(trace, "_closed", False) or trace.completed_at):
        return None
    return trace


@contextmanager
def detached_debug_trace() -> Iterator[None]:
    token = _ACTIVE_DEBUG_TRACE.set(None)
    attempt_token = _ACTIVE_DEBUG_ATTEMPT.set(None)
    try:
        yield
    finally:
        _ACTIVE_DEBUG_ATTEMPT.reset(attempt_token)
        _ACTIVE_DEBUG_TRACE.reset(token)


def record_current_run_failure(error_type: str) -> None:
    """Observe the same handled terminal failure signal used by Usage."""
    trace = current_debug_trace()
    if trace is not None and trace.error_type is None:
        with debug_capture(trace):
            trace.error_type = error_type[:128]


def record_current_provider_failure(error: BaseException) -> None:
    """Attach a provider failure to the active opt-in debug trace, if any."""
    trace = current_debug_trace()
    if trace is None:
        return
    trace.error_type = type(error).__name__
    with debug_capture(trace):
        trace.error = provider_error_metadata(error)


def record_debug_phase(phase: str, details: dict[str, Any] | None = None) -> None:
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            trace.record_phase(phase, details)


def record_debug_answer(result: Any) -> None:
    """Measure completed speech where no earlier final answer was observed."""
    trace = current_debug_trace()
    if trace is None or trace.first_answer_ms is not None:
        return
    with debug_capture(trace):
        response = getattr(result, "response", None)
        if isinstance(response, IntentResponse) and response.error_code is None:
            speech = response.speech.get("plain", {}).get("speech")
            if isinstance(speech, str) and speech:
                trace.first_answer_ms = trace.elapsed_ms()
                trace.first_answer_source = "final_reply_ready"


class DebugProviderAttempt:
    """Bind the provider request to the consumer that validates its response."""

    def __init__(
        self,
        *,
        purpose: str | None = None,
        prompt_lengths: tuple[int, int] | None = None,
        deadline: ProviderDeadline | None = None,
        after_tool: bool = False,
        conversation_tag: str | None = None,
    ) -> None:
        self.conversation_tag = conversation_tag
        self.dispatch_task: Task[Any] | None = None
        self.request: DebugProviderRequest | None = None
        self.deadline = deadline
        self.after_tool = after_tool
        self.purpose = purpose
        self.prompt_lengths = prompt_lengths
        self.raw_embedding_usage: Any = None
        self._omitted_trace: DebugTrace | None = None
        self._surface = ""
        self._settled = False
        self.camera: CameraContinuation | None = None

    async def create(
        self, endpoint: Any, *, camera: CameraContinuation | None = None, **kwargs: Any
    ) -> Any:
        if self.conversation_tag:
            trace = current_debug_trace()
            if trace and self.conversation_tag not in trace._budget.credentials:
                # A gateway can echo the identifier in an error or streamed reply.
                trace._budget.credentials += (self.conversation_tag,)
            self.dispatch_task = current_task()
        token = _ACTIVE_DEBUG_ATTEMPT.set(self)
        self.camera = camera
        measurements = TransportMeasurements()
        try:
            with transport_measurements.set(measurements):
                return await endpoint.create(**kwargs)
        finally:
            if self.request is not None:
                self.request.sdk_submissions = measurements.submissions
            self.camera = None
            self.dispatch_task = None
            _ACTIVE_DEBUG_ATTEMPT.reset(token)

    def finish(
        self,
        error: BaseException | None = None,
        *,
        usage: RequestUsage | None = None,
        measurements: RequestTokenMeasurements | None = None,
    ) -> None:
        if measurements is not None:
            usage = measurements.reported
        headlines = (
            measurements.reported_headlines if measurements is not None else None
        )
        cache_reported = (
            measurements.reported_cache if measurements is not None else None
        )
        request = self.request
        if request is None:
            trace = self._omitted_trace
            if (
                not self._settled
                and trace is not None
                and not trace._closed
                and usage is not None
            ):
                with debug_capture(trace):
                    trace.settle_omitted_usage(
                        _debug_usage(usage),
                        headlines or 0,
                        self._surface,
                        cache_reported=bool(cache_reported),
                    )
            self._settled = True
            return
        if usage is not None:
            with debug_capture(request):
                request.set_accounted_usage(usage, headlines, cache_reported)
        with debug_capture(request):
            request.finish(successful=error is None, error=error, authoritative=True)

    def consumed(self) -> None:
        request = self.request
        if request is not None and not request._invalidated:
            with debug_capture(request):
                if request.response_consumed_ms is None:
                    request.response_consumed_ms = int(
                        (time.monotonic() - request._started_monotonic) * 1000
                    )


_ACTIVE_DEBUG_ATTEMPT: ContextVar[DebugProviderAttempt | None] = ContextVar(
    "extended_openai_debug_provider_attempt", default=None
)


def active_conversation_tag() -> str | None:
    """Only the live SDK submission owns this tag, never an inherited child task."""
    attempt = _ACTIVE_DEBUG_ATTEMPT.get()
    if attempt is not None and attempt.dispatch_task is current_task():
        return attempt.conversation_tag
    return None


class _DebugAsyncStream:
    """Transparent async-stream wrapper that records provider timing/events."""

    def __init__(
        self,
        delegate: Any,
        request: DebugProviderRequest,
        *,
        validated_by_caller: bool = False,
        owner: _DebugAsyncStream | None = None,
    ) -> None:
        self._delegate = delegate
        self._validated_by_caller = validated_by_caller
        self._request = request
        self._finished = False
        self._owner = self if owner is None else owner

    def __aiter__(self) -> _DebugAsyncStream:
        try:
            iterator = aiter(self._delegate)
        except BaseException as err:
            self._owner._finish(False, err)
            raise
        return cast("_DebugAsyncStream", self._wrap(iterator))

    def _wrap(self, delegate: Any) -> Any:
        if delegate is self._delegate:
            return self
        with debug_capture(self._request):
            return _DebugAsyncStream(delegate, self._request, owner=self._owner)
        return delegate

    async def __anext__(self) -> Any:
        try:
            event = await anext(self._delegate)
        except StopAsyncIteration:
            self._owner._finish(True)
            raise
        except BaseException as err:
            self._owner._finish(False, err)
            raise
        if getattr(self._request, "_invalidated", False) is not True:
            with debug_capture(self._request):
                self._request.add_event(event)
        return event

    async def __aenter__(self) -> Any:
        try:
            enter = getattr(self._delegate, "__aenter__", None)
            if enter is None:
                return self
            entered = await enter()
        except BaseException as err:
            self._owner._finish(False, err)
            raise
        with debug_capture(self._request):
            if getattr(type(entered), "__aiter__", None) is not None:
                return self._wrap(entered)
        return entered

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
        try:
            exit_context = getattr(self._delegate, "__aexit__", None)
            suppressed = (
                await exit_context(exc_type, exc, tb)
                if exit_context is not None
                else None
            )
        except BaseException as err:
            self._owner._finish(False, err)
            raise
        self._owner._finish(exc is None, exc)
        return suppressed

    async def close(self) -> Any:
        try:
            close = getattr(self._delegate, "close", None)
            result = close() if close is not None else None
            if isawaitable(result):
                result = await result
        except BaseException as err:
            self._owner._finish(False, err)
            raise
        self._owner._finish(True)
        return result

    def _finish(self, successful: bool, error: BaseException | None = None) -> None:
        if self._finished:
            return
        self._finished = True
        with debug_capture(self._request):
            if (
                getattr(self._request, "_invalidated", False) is not True
                and getattr(self._request, "response_consumed_ms", False) is None
            ):
                self._request.response_consumed_ms = int(
                    (time.monotonic() - self._request._started_monotonic) * 1000
                )
        if not successful or not self._validated_by_caller:
            with debug_capture(self._request):
                self._request.finish(successful=successful, error=error)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


class _DebugEndpointProxy:
    def __init__(
        self,
        delegate: Any,
        api_surface: str,
        authentication_snapshot: tuple[str, str] | None = None,
        *,
        client: Any = None,
    ) -> None:
        self._delegate = delegate
        self._api_surface = api_surface
        self._authentication_snapshot = authentication_snapshot
        self._client = client

    async def _send_camera(
        self,
        kwargs: dict[str, Any],
        capture: CameraContinuation,
        trace: DebugTrace | None,
    ) -> Any:
        # Prompt caching and input diagnostics have already seen the text receipt.
        # Only the SDK request sees the image. Never retry this request in the SDK.
        client = self._client.with_options(max_retries=0)
        protect_provider_transport_logging(client)
        wire = await capture.wire_input(kwargs["input"])
        try:
            result = await client.responses.create(**{**kwargs, "input": wire})
        except CancelledError:
            capture.inspection.diagnostics["outcome"] = "send_cancelled"
            raise
        except Exception as err:
            capture.inspection.diagnostics["outcome"] = "send_unconfirmed"
            # Never propagate a provider exception containing the submitted JPEG.
            failure = redacted_connection_failure(err) or HomeAssistantError(
                "OpenAI could not process the camera still"
            )
        else:
            capture.inspection.diagnostics["outcome"] = "sent"
            if trace is not None:
                trace.retain_camera_frame(capture.frame)
            return result
        raise failure from None

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        trace = current_debug_trace()
        attempt = _ACTIVE_DEBUG_ATTEMPT.get()
        camera = attempt.camera if attempt is not None else None
        request = None
        started = None
        if trace is not None:
            with debug_capture(trace):
                preparing = time.monotonic()
                trace.record_phase(
                    "provider_dispatch", {"api_surface": self._api_surface}
                )
                try:
                    request = trace.start_provider_request(
                        self._api_surface,
                        args,
                        kwargs,
                        purpose=(
                            attempt.purpose
                            if attempt is not None
                            else "embedding"
                            if self._api_surface == "embeddings"
                            else None
                        ),
                        prompt_lengths=attempt.prompt_lengths
                        if attempt is not None
                        else None,
                    )
                except Exception, CancelledError:
                    trace.provider_requests_omitted += 1
                    raise
                started = time.monotonic()
                if request is not None:
                    request.diagnostic_preparation_ms = int(
                        (started - preparing) * 1000
                    )
                    request.dispatch_offset_ms = trace.elapsed_ms()
                    request.started_offset_ms = max(
                        0, int((preparing - trace._started_monotonic) * 1000)
                    )
                    request._started_monotonic = started
        if attempt is not None:
            attempt.request = request
            attempt._omitted_trace = trace if request is None else None
            attempt._surface = self._api_surface
        try:
            if attempt is not None and attempt.deadline is not None:
                # This is an SDK transport option, never model input or prompt data.
                kwargs["timeout"] = attempt.deadline.http_timeout()
                if request is not None:
                    request.remaining_reply_ms = int(kwargs["timeout"].read * 1000)
                    request.after_tool = attempt.after_tool
            if camera is not None:
                result = await self._send_camera(kwargs, camera, trace)
            elif self._api_surface == "embeddings" and isinstance(
                self._delegate, AsyncEmbeddings
            ):
                # The SDK converts booleans to floats in a JSON numeric array.
                # Inspect it before parsing, while retaining SDK base64 support.
                raw = await self._delegate.with_raw_response.create(*args, **kwargs)
                payload = raw.http_response.json()
                if attempt is not None and isinstance(payload, dict):
                    attempt.raw_embedding_usage = payload.get("usage")
                entries = payload.get("data") if isinstance(payload, dict) else None
                if not isinstance(entries, list):
                    raise ValueError("embedding response returned invalid entries")
                for entry in entries:
                    if (
                        not isinstance(entry, dict)
                        or type(entry.get("index")) is not int
                    ):
                        raise ValueError("embedding response returned an invalid index")
                    vector = entry.get("embedding")
                    if isinstance(vector, list) and not all(
                        type(item) in (int, float) for item in vector
                    ):
                        raise ValueError("embedding components must be real numbers")
                result = raw.parse()
            else:
                result = await self._delegate.create(*args, **kwargs)
        except BaseException as err:
            if (
                isinstance(err, OpenAIError)
                and self._authentication_snapshot is not None
            ):
                # This belongs to the client selected for the actual SDK call,
                # even if the config entry is repaired while that call awaits.
                cast(
                    Any, err
                )._eoai_authentication_snapshot = self._authentication_snapshot
            if request is not None:
                with debug_capture(request):
                    request.finish(successful=False, error=err)
            raise
        if request is not None and not request._invalidated:
            with debug_capture(request):
                assert started is not None
                request.response_received_ms = int((time.monotonic() - started) * 1000)
                if trace is not None:
                    trace.record_phase("provider_response")
                if camera is not None:
                    # Do not let reflected input reach generic event capture.
                    return result
                if getattr(type(result), "__aiter__", None) is not None:
                    request.stream_open_ms = request.response_received_ms
                    if request._budget is not None and request._budget.credentials:
                        with debug_capture(request):
                            try:
                                request._stream_redaction = StreamCredentialRedactor(
                                    request._budget.credentials
                                )
                            except Exception, CancelledError:
                                request._event_capture_stopped = True
                                raise
                    return _DebugAsyncStream(
                        result, request, validated_by_caller=attempt is not None
                    )
                request.response_consumed_ms = request.response_received_ms
                request.add_event(result, completed=True)
            if attempt is None:
                with debug_capture(request):
                    request.finish(successful=True)
        elif (
            trace is not None
            and request is None
            and not trace._closed
            and attempt is None
            and getattr(type(result), "__aiter__", None) is None
        ):
            with debug_capture(trace):
                from .context_usage_hardening import RequestTokenMeasurements

                measurements = RequestTokenMeasurements()
                usage = _extract_usage(result, measurements)
                if usage is not None:
                    trace.settle_omitted_usage(
                        usage,
                        measurements.reported_headlines,
                        self._api_surface,
                        cache_reported=measurements.reported_cache,
                    )
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


def debug_stream_for_usage_recovery(
    stream: Any,
) -> tuple[Any, DebugProviderRequest | None]:
    """Let the accounting owner read under its deadline without serializing events."""
    if isinstance(stream, _DebugAsyncStream):
        return (
            stream._delegate,
            None if stream._request._invalidated else stream._request,
        )
    return stream, None


class _DebugChatProxy:
    def __init__(
        self, delegate: Any, authentication_snapshot: tuple[str, str] | None = None
    ) -> None:
        self._delegate = delegate
        self.completions = _DebugEndpointProxy(
            delegate.completions, "chat.completions", authentication_snapshot
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


class DebugOpenAIClientProxy:
    """Transparent OpenAI client proxy that captures exact non-secret call kwargs."""

    def __init__(
        self, delegate: Any, *, authentication_snapshot: tuple[str, str] | None = None
    ) -> None:
        self._delegate = delegate
        self._eoai_authentication_snapshot = authentication_snapshot
        self.responses = _DebugEndpointProxy(
            delegate.responses, "responses", authentication_snapshot, client=delegate
        )
        self.chat = _DebugChatProxy(delegate.chat, authentication_snapshot)
        self.embeddings = _DebugEndpointProxy(
            delegate.embeddings, "embeddings", authentication_snapshot
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


@contextmanager
def conversation_debug_trace(
    agent: Any, user_input: Any
) -> Iterator[DebugTrace | None]:
    """Capture one opt-in request, preserving caller trace state on every exit.

    The conversation owner assigns the completed result to the yielded trace.
    Finalization happens after the inner request scopes have been restored.
    """
    with request_debug_trace(agent, user_input, None) as trace:
        yield trace


@contextmanager
def request_debug_trace(
    agent: Any, user_input: Any, conversation_id: str | None
) -> Iterator[DebugTrace | None]:
    """Bind diagnostics to the current invocation, including disabled children."""
    with detached_debug_trace():
        manager = None
        trace = None
        with debug_capture(None):
            hass = getattr(agent, "hass", None)
            entry = getattr(agent, "entry", None)
            subentry = getattr(agent, "subentry", None)
            if hass is not None and entry is not None and subentry is not None:
                manager = get_debug_manager(hass, entry.entry_id, subentry.subentry_id)
                if manager.enabled:
                    entry_data = getattr(entry, "data", None)
                    credential = (
                        entry_data.get(CONF_API_KEY)
                        if isinstance(entry_data, Mapping)
                        else None
                    )
                    trace = manager.begin(
                        entry_id=entry.entry_id,
                        subentry_id=subentry.subentry_id,
                        user_input=user_input,
                        incoming_conversation_id=(
                            conversation_id
                            if conversation_id is not None
                            else getattr(user_input, "conversation_id", None)
                        ),
                        credential=credential if isinstance(credential, str) else None,
                        header_secrets=_header_secrets(entry_data),
                    )
        if trace is None or manager is None:
            yield None
            return
        with _ACTIVE_DEBUG_TRACE.set(trace):
            error = None
            try:
                yield trace
            except BaseException as err:
                error = err
                raise
            finally:
                trace._closed = True
                result, trace.result = trace.result, None
                with debug_capture(trace):
                    manager.finish(
                        trace,
                        successful=error is None and trace.error_type is None,
                        result=result if error is None else None,
                        error=error,
                    )
                # A recorder failure can occur before the manager releases the slot.
                with debug_capture(trace):
                    manager._active.pop(trace.debug_id, None)
                    manager._pool.active.pop(trace.debug_id, None)
                    trace._budget.credentials = ()


def record_memory_retrieval(kind: str, started: float, records: list[Any]) -> None:
    """Record the completed retrieval at its explicit runtime boundary."""
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            trace.phases_ms[f"{kind}_memory_retrieval"] = int(
                (time.monotonic() - started) * 1000
            )
            trace.memory[f"{kind}_count"] = len(records)
            key = f"{kind}_records"
            trace.memory[key] = trace.capture_value(f"memory.{key}", records)


@contextmanager
def model_path_timing(entity: Any) -> Iterator[None]:
    """Measure the owning model operation, excluding deferred speech regex."""
    trace = current_debug_trace()
    started = None
    if trace is not None:
        with debug_capture(trace):
            started = time.monotonic()
            if trace.usage_run_id is None and entity._usage is not None:
                run = entity._usage.current_run()
                if run is not None:
                    trace.usage_run_id = run.run_id
    try:
        yield
    finally:
        if (
            trace is not None
            and started is not None
            and not getattr(trace, "_invalidated", False)
        ):
            with debug_capture(trace):
                trace.phases_ms["model_path_total"] = int(
                    (time.monotonic() - started) * 1000
                )


def record_system_prompt(agent: Any, prompt: str, started: float) -> None:
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            if (trace.entry_id, trace.subentry_id) != (
                agent.entry.entry_id,
                agent.subentry.subentry_id,
            ):
                return
            trace.phases_ms["system_prompt_render"] = int(
                (time.monotonic() - started) * 1000
            )
            trace.system_prompt = trace.capture_value("system_prompt", prompt)
            budget = min(len(prompt) * 4 + 128, _MAX_PAYLOAD_ANALYSIS)
            digest = None
            if budget >= len(prompt) * 4 + 128 and trace._analysis.take(budget):
                sanitized = redact_debug_text(prompt, trace._budget.credentials)
                digest = hashlib.sha256(
                    replace_surrogates(sanitized).encode()
                ).hexdigest()
            trace.prompt_metrics = {
                "characters": len(prompt),
                "sha256": digest,
            }


def record_continuity_resolution(
    result: Any,
    started: float,
    mode: str,
    scope: Any,
    device_id: str | None,
    incoming_conversation_id: str | None,
    timeout_minutes: int,
    namespace: str | None,
) -> None:
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            trace.phases_ms["continuity_resolution"] = int(
                (time.monotonic() - started) * 1000
            )
            trace.continuity = trace.capture_value(
                "continuity",
                {
                    "requested_mode": mode,
                    "mode": getattr(result, "effective_mode", mode),
                    "incoming_conversation_id": incoming_conversation_id,
                    "resolved_conversation_id": result.conversation_id,
                    "key": result.key,
                    "resumed": result.resumed,
                    "restored_history_items": len(result.history),
                    "timeout_minutes": timeout_minutes,
                    "namespace": namespace,
                    "device_id": device_id,
                },
            )
            trace.continuity["scope"] = trace.capture_value("continuity.scope", scope)


def record_continuity_admission(
    conversation_id: str,
    *,
    resumed: bool,
    restored_history_items: int,
    history_source: str = "none",
) -> None:
    """Publish the identity and history accepted by the native ChatLog."""
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            admitted_id = trace.capture_value(
                "continuity.admitted_conversation_id", conversation_id
            )
            trace.continuity.update(
                admitted_conversation_id=admitted_id,
                resolved_conversation_id=admitted_id,
                resumed=resumed,
                restored_history_items=restored_history_items,
                history_source=history_source,
            )


def _header_secrets(data: Any) -> tuple[str, ...] | None:
    """Reuse the bounded SDK credential redactor, including split stream deltas."""
    record = data.get(CONF_CUSTOM_HTTP_HEADERS) if isinstance(data, Mapping) else None
    headers = record.get("headers") if isinstance(record, Mapping) else None
    if not isinstance(headers, Mapping):
        return ()
    secrets: set[str] = set()
    for key, value in headers.items():
        if isinstance(value, str) and value:
            tokens = [value]
            if str(key).lower() == "authorization" and " " in value:
                tokens.append(value.split(" ", 1)[1].strip())
            if str(key).lower() == "cookie":
                # A gateway can echo just one session token, even the last.
                for pair in value.split(";"):
                    _, _, cookie = pair.partition("=")
                    tokens.append(cookie.strip().strip('"'))
            for token in tokens:
                if token:
                    prefix = token[:_CREDENTIAL_PREFIX_LENGTH]
                    secrets.add(prefix)
                    secrets.add(json.dumps(prefix)[1:-1])
                    encoded = quote(prefix, safe="")
                    # Change only escape digits. Token text is case sensitive.
                    for variant in (
                        encoded,
                        re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), encoded),
                    ):
                        secrets.update((variant, variant.replace("%20", "+")))
                    # Bound work per debug field and stream delta. Omit the
                    # trace instead of retaining a partial credential list.
                    if len(secrets) > 256:
                        return None
    # Only mask complete, simple metadata inline. Never classify a cookie,
    # auth token, escaped spelling or truncated credential as metadata.
    metadata = {
        value
        for key, value in headers.items()
        if isinstance(value, str)
        and (
            str(key).lower() == "x-title"
            or (str(key).lower() == "x-region" and re.fullmatch(r"[a-zA-Z]{2}", value))
            or value.isdecimal()
        )
        and str(key).lower() not in {"authorization", "cookie", "api-key"}
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 -]{0,31}", value)
        and not value.lower().startswith("sk-")
        and not any(other != key and text == value for other, text in headers.items())
        and not any(value.startswith(value[i:]) for i in range(1, len(value)))
        and not any(value in other for other in secrets if other != value)
    }
    return tuple(
        MaskedHeaderValue(secret) if secret in metadata else secret
        for secret in secrets
    )
