"""Opt-in, bounded request debugging for conversation agents.

The normal usage subsystem deliberately remains content-free. This module captures
full request material only while an administrator has explicitly enabled debugging
for an agent. Captures are kept in memory and disappear on Home Assistant restart.
"""

from __future__ import annotations

from asyncio import CancelledError
from collections import deque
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
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from openai import BaseModel as OpenAIModel, OpenAIError

from homeassistant.helpers.template import Template
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .exceptions import TokenLengthExceededError
from .provider_errors import provider_error_metadata, responses_incomplete_reason
from .provider_output_budget import MAX_OUTPUT_ITEMS, MAX_OUTPUT_NODES
from .request_diagnostics import (
    first_text_latency,
    provider_diagnostics,
    record_provider_metrics,
    summary_diagnostics,
    trace_diagnostics,
)
from .strict_json import replace_surrogates

if TYPE_CHECKING:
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
_MAX_METRIC_CHARACTERS = 32_000_000
_DEBUG_MANAGERS = f"{DOMAIN}.request_debug_managers"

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


_SENSITIVE_KEYS = {
    "api_key",
    "authorization",
    "proxy_authorization",
    "x_api_key",
    "x-api-key",
}


def _iso_now() -> str:
    return dt_util.utcnow().isoformat()


@dataclass(slots=True)
class _CaptureBudget:
    remaining: int
    truncated: bool = False
    redacted: bool = False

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
    value: Any, *, _depth: int = 0, budget: _CaptureBudget | None = None
) -> Any:
    """Convert arbitrary SDK/HA values into bounded JSON-safe debug data."""
    if budget is not None and not budget.take(128):
        return "<debug capture budget exhausted>"

    if _depth > 20:
        return _capture_placeholder(
            budget, "<maximum debug serialization depth reached>"
        )

    def child(item: Any) -> Any:
        return _jsonable(item, _depth=_depth + 1, budget=budget)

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
        limit = DEBUG_MAX_STRING_CHARACTERS
        if budget is not None:
            limit = min(limit, budget.remaining // 4)
            budget.take(min(len(value), limit) * 4)
        if len(value) <= limit:
            normalized = replace_surrogates(value)
            if budget is not None and normalized != value:
                budget.truncated = True
            return normalized
        return _capture_placeholder(
            budget,
            replace_surrogates(value[:limit])
            + f"\n<truncated {len(value) - limit} characters>",
        )
    if isinstance(value, bytes):
        return _capture_placeholder(budget, f"<binary payload: {len(value)} bytes>")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Template):
        return child(value.template)
    sdk_model = isinstance(value, OpenAIModel)
    if isinstance(value, Mapping) or sdk_model:
        items = (
            chain(vars(value).items(), (value.model_extra or {}).items())
            if sdk_model
            else value.items()
        )
        result: dict[str, Any] = {}
        for raw_key, item in items:
            key_length = len(raw_key) if isinstance(raw_key, str) else 0
            if budget is not None and not budget.take(128 + key_length * 4):
                result["__debug_truncated__"] = True
                break
            if sdk_model and item is None:
                continue
            key = (
                "<integer outside JSON capture range>"
                if isinstance(raw_key, int) and raw_key.bit_length() > 64
                else replace_surrogates(str(raw_key))
            )
            if budget is not None and (key != raw_key or key in result):
                budget.truncated = True
            if budget is not None and not budget.take(
                max(0, len(key) - key_length) * 4
            ):
                result["__debug_truncated__"] = True
                break
            if key.casefold().replace("-", "_") in _SENSITIVE_KEYS:
                result[key] = "<redacted credential>"
                if budget is not None:
                    budget.redacted = True
            else:
                result[key] = child(item)
        return result
    if isinstance(value, (list, tuple, set, frozenset, deque)):
        result_list: list[Any] = []
        for item in value:
            if budget is not None and budget.remaining < 128:
                budget.truncated = True
                result_list.append("<debug capture budget exhausted>")
                break
            result_list.append(child(item))
        return result_list
    if is_dataclass(value) and not isinstance(value, type):
        return child({item.name: getattr(value, item.name) for item in fields(value)})
    if hasattr(value, "model_dump"):
        try:
            return child(value.model_dump(exclude_none=True))
        except Exception:
            if budget is not None:
                budget.truncated = True
    if hasattr(value, "as_dict"):
        try:
            return child(value.as_dict())
        except Exception:
            if budget is not None:
                budget.truncated = True
    if hasattr(value, "to_dict"):
        try:
            return child(value.to_dict())
        except Exception:
            if budget is not None:
                budget.truncated = True
    if hasattr(value, "__dict__"):
        try:
            return child(vars(value))
        except Exception:
            if budget is not None:
                budget.truncated = True
    if budget is not None:
        budget.truncated = True
    representation = repr(value)
    return child(representation)


def _original_payload_metrics(value: Any) -> tuple[int | None, str | None]:
    """Hash credential-redacted JSON incrementally, including large strings."""
    digest = hashlib.sha256()
    size = 0
    structure = _CaptureBudget(400_000)

    def write(text: str) -> bool:
        nonlocal size
        size += len(text)
        if size > _MAX_METRIC_CHARACTERS:
            return False
        digest.update(text.encode("utf-8"))
        return True

    def visit(item: Any, depth: int) -> bool:
        if depth > 20 or not structure.take(1):
            return False
        if isinstance(item, str):
            return (
                write('"')
                and all(
                    write(
                        json.dumps(item[offset : offset + 16_384], ensure_ascii=False)[
                            1:-1
                        ]
                    )
                    for offset in range(0, len(item), 16_384)
                )
                and write('"')
            )
        if isinstance(item, Mapping):
            if len(item) > structure.remaining or not write("{"):
                return False
            for index, key in enumerate(sorted(item)):
                if not isinstance(key, str):
                    return False
                child = (
                    "<redacted credential>"
                    if key.casefold().replace("-", "_") in _SENSITIVE_KEYS
                    else item[key]
                )
                if (index and not write(",")) or not (
                    visit(key, depth + 1) and write(":") and visit(child, depth + 1)
                ):
                    return False
            return write("}")
        if isinstance(item, (list, tuple)):
            if len(item) > structure.remaining or not write("["):
                return False
            return all(
                (not index or write(",")) and visit(child, depth + 1)
                for index, child in enumerate(item)
            ) and write("]")
        if item is None or isinstance(item, (bool, int, float)):
            return write(json.dumps(item, ensure_ascii=False, allow_nan=False))
        budget = _CaptureBudget(DEBUG_MAX_REQUEST_BYTES)
        normalized = _jsonable(item, budget=budget)
        return not budget.truncated and visit(normalized, depth + 1)

    try:
        if visit(value, 0):
            return size, digest.hexdigest()
    except Exception, CancelledError:
        pass
    return None, None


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
    return _debug_usage(target.reported)


def _event_sequence(value: Any, limit: int = MAX_OUTPUT_ITEMS) -> Iterator[Any]:
    return islice(value, limit) if isinstance(value, (list, tuple)) else iter(())


def _event_has_text(event: Any) -> bool:
    """Detect chat or Responses text without copying provider payloads."""
    event_type = _event_value(event, "type")
    if event_type in {
        "response.output_text.delta",
        "response.refusal.delta",
    } and _event_value(event, "delta"):
        return True
    if event_type == "response.output_text.done":
        return bool(_event_value(event, "text"))
    if event_type == "response.refusal.done":
        return bool(_event_value(event, "refusal"))
    if event_type == "response.content_part.done":
        return _responses_part_has_text(_event_value(event, "part"))
    if event_type == "response.output_item.done":
        item = _event_value(event, "item")
        return _event_value(item, "type") == "message" and any(
            _responses_part_has_text(part)
            for part in _event_sequence(_event_value(item, "content"))
        )
    return any(
        _event_value(_event_value(choice, "delta"), "content")
        or _event_value(_event_value(choice, "delta"), "refusal")
        for choice in _event_sequence(_event_value(event, "choices"))
    )


def _responses_part_has_text(part: Any) -> bool:
    kind = _event_value(part, "type")
    if kind == "output_text":
        return bool(_event_value(part, "text"))
    return kind == "refusal" and bool(_event_value(part, "refusal"))


def _event_has_action(event: Any) -> bool:
    """Detect chat or Responses tool activity from raw metadata."""
    event_type = _event_value(event, "type")
    if isinstance(event_type, str) and (
        "function_call" in event_type or "web_search_call" in event_type
    ):
        return True
    if any(
        _event_value(_event_value(choice, "delta"), "tool_calls")
        for choice in _event_sequence(_event_value(event, "choices"))
    ):
        return True
    return _event_value(_event_value(event, "item"), "type") in (
        "function_call",
        "web_search_call",
    )


def _completed_output_signals(event: Any) -> tuple[bool, bool]:
    """Identify visible text and tool activity when a whole reply arrives."""
    choices = _event_value(event, "choices")
    text = action = False
    if isinstance(choices, (list, tuple)):
        for choice in _event_sequence(choices):
            message = _event_value(choice, "message")
            text |= bool(
                _event_value(message, "content") or _event_value(message, "refusal")
            )
            action |= bool(_event_value(message, "tool_calls"))
        return text, action
    remaining = MAX_OUTPUT_NODES
    for item in _event_sequence(_event_value(event, "output")):
        kind = _event_value(item, "type")
        if kind in ("function_call", "web_search_call"):
            action = True
        if kind == "message" and not text:
            for part in _event_sequence(_event_value(item, "content"), remaining):
                remaining -= 1
                part_type = _event_value(part, "type")
                if (part_type == "output_text" and _event_value(part, "text")) or (
                    part_type == "refusal" and _event_value(part, "refusal")
                ):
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
    first_event_ms: int | None = None
    first_text_ms: int | None = None
    first_action_ms: int | None = None
    duration_ms: int | None = None
    successful: bool | None = None
    error_type: str | None = None
    error: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    response_events: list[Any] = field(default_factory=list)
    response_events_truncated: bool = False
    response_events_redacted: bool = False
    purpose: str | None = None
    capture_incomplete: bool = False
    _started_monotonic: float = field(default=0.0, repr=False)
    _event_bytes: int = field(default=0, repr=False)
    _event_characters: int = field(default=0, repr=False)
    _event_capture_stopped: bool = field(default=False, repr=False)
    _budget: _CaptureBudget | None = field(default=None, repr=False)
    _usage_measurements: RequestTokenMeasurements | None = field(
        default=None, repr=False
    )
    _usage_authoritative: bool = field(default=False, repr=False)
    _finalized_by_owner: bool = field(default=False, repr=False)

    def add_event(self, event: Any, *, completed: bool = False) -> None:
        """Retain provider events up to a hard per-request byte ceiling."""
        if self._finalized_by_owner:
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
            if kind in ("response.completed", "response.incomplete")
            else event
            if completed
            else None
        )
        if terminal is not None:
            text, action = _completed_output_signals(terminal)
            if text and self.first_text_ms is None:
                self.first_text_ms = now_ms
            if action and self.first_action_ms is None:
                self.first_action_ms = now_ms
        else:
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
        event_budget = _CaptureBudget(limit)
        try:
            serialized = _jsonable(event, budget=event_budget)
        finally:
            if budget is not None:
                budget.take(limit - event_budget.remaining)
        if budget is not None and event_budget.remaining < 128:
            self._stop_event_capture()
            return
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
        self.response_events.append(serialized)
        self._event_bytes += event_size
        self._event_characters += len(event_json)
        self.response_events_truncated |= event_budget.truncated
        self.response_events_redacted |= event_budget.redacted

    def _stop_event_capture(self) -> None:
        self._event_capture_stopped = True
        self.response_events_truncated = True

    @property
    def is_capture_incomplete(self) -> bool:
        return (
            self.capture_incomplete
            or self.response_events_truncated
            or bool(self.metrics.get("request_capture_truncated"))
            or bool(self.metrics.get("payload_metrics_partial"))
        )

    def set_accounted_usage(self, usage: RequestUsage) -> None:
        """Publish the request owner's settled usage, including trailing recovery."""
        self._usage_authoritative = True
        self._usage_measurements = None
        snapshot = _debug_usage(usage)
        if self.usage or any(snapshot.values()):
            self.usage = snapshot

    def finish(
        self,
        *,
        successful: bool,
        error: BaseException | None = None,
        authoritative: bool = False,
    ) -> None:
        if self._finalized_by_owner and not authoritative:
            return
        if authoritative:
            self._finalized_by_owner = True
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

    def as_dict(self) -> dict[str, Any]:
        data = {
            item.name: _jsonable(getattr(self, item.name))
            for item in fields(self)
            if not item.name.startswith("_")
        }
        data["capture_incomplete"] = self.is_capture_incomplete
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
    _closed: bool = field(default=False, repr=False)
    _started_monotonic: float = field(default=0.0, repr=False)
    _budget: _CaptureBudget = field(
        default_factory=lambda: _CaptureBudget(DEBUG_MAX_RUN_BYTES), repr=False
    )

    def capture_value(self, name: str, value: Any) -> Any:
        """Charge an individual field to the run budget and record its capture state."""
        limit = self._budget.remaining
        budget = _CaptureBudget(limit)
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
            self._budget.take(limit - budget.remaining)
            self.capture_incomplete |= state["truncated"]

    def start_provider_request(
        self,
        api_surface: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        *,
        purpose: str | None = None,
    ) -> DebugProviderRequest | None:
        if len(self.provider_requests) >= DEBUG_MAX_PROVIDER_REQUESTS:
            note = "Additional provider calls were omitted from capture."
            if note not in self.notes:
                self.notes.append(note)
            self.provider_requests_omitted += 1
            self.capture_incomplete = True
            return None
        capture_limit = min(DEBUG_MAX_REQUEST_BYTES, self._budget.remaining)
        capture_budget = _CaptureBudget(capture_limit)
        request_data = {"args": args, "kwargs": kwargs}
        request_payload = _jsonable(request_data, budget=capture_budget)
        if not isinstance(request_payload, dict):
            request_payload = {"__debug_truncated__": True}
        self._budget.take(capture_limit - capture_budget.remaining)
        input_value = kwargs.get("input", kwargs.get("messages"))
        tools = kwargs.get("tools")
        request_chars, request_hash = _original_payload_metrics(request_data)
        input_chars, input_hash = _original_payload_metrics(input_value)
        tool_chars, tool_hash = _original_payload_metrics(tools)
        captured_chars = len(
            json.dumps(
                request_payload,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        metrics = {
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
            "tool_count": len(tools) if isinstance(tools, list) else 0,
            "tool_characters": tool_chars,
            "tools_sha256": tool_hash,
        }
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
            record_provider_metrics(self, provider_request, api_surface, kwargs)
        return provider_request

    @property
    def is_capture_incomplete(self) -> bool:
        return (
            self.capture_incomplete
            or self.provider_requests_omitted > 0
            or any(request.is_capture_incomplete for request in self.provider_requests)
        )

    def as_dict(self) -> dict[str, Any]:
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
                "error": _jsonable(self.error),
                "usage_run_id": self.usage_run_id,
                "user_input": _jsonable(self.user_input),
                "incoming_conversation_id": self.incoming_conversation_id,
                "continuity": _jsonable(self.continuity),
                "phases_ms": _jsonable(self.phases_ms),
                "system_prompt": self.system_prompt,
                "prompt_metrics": _jsonable(self.prompt_metrics),
                "memory": _jsonable(self.memory),
                "provider_requests": [
                    item.as_dict() for item in self.provider_requests
                ],
                "result": _jsonable(self.result),
                "notes": list(self.notes),
                "capture_incomplete": self.is_capture_incomplete,
                "capture_fields": self.capture_fields.copy(),
                "provider_requests_omitted": self.provider_requests_omitted,
            }
            return trace_diagnostics(self, data)
        except Exception:
            return {
                "debug_id": str(getattr(self, "debug_id", "")),
                "diagnostics_error": "trace_serialization_failed",
                "capture_incomplete": True,
            }

    def summary(self) -> dict[str, Any]:
        usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_input_tokens": 0,
            "reasoning_tokens": 0,
        }
        from .usage import add_usage_counts

        for request in self.provider_requests:
            for key in usage:
                usage[key] = add_usage_counts(
                    usage[key], int(request.usage.get(key, 0))
                )
        data = {
            "debug_id": self.debug_id,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "duration_ms": self.duration_ms,
            "successful": self.successful,
            "error_type": self.error_type,
            "error": _jsonable(self.error),
            "usage_run_id": self.usage_run_id,
            "incoming_conversation_id": self.incoming_conversation_id,
            "resolved_conversation_id": self.continuity.get("resolved_conversation_id"),
            "continuity_resumed": self.continuity.get("resumed"),
            "continuity_mode": self.continuity.get("mode"),
            "restored_history_items": int(
                self.continuity.get("restored_history_items") or 0
            ),
            "provider_request_count": len(self.provider_requests),
            "provider_requests_omitted": self.provider_requests_omitted,
            "first_text_ms": first_text_latency(self.provider_requests),
            "capture_incomplete": self.is_capture_incomplete,
            **usage,
        }
        return summary_diagnostics(self, data)


class DebugManager:
    """Per-agent in-memory, bounded debug state."""

    def __init__(self) -> None:
        self.enabled = False
        self.limit = DEBUG_DEFAULT_LIMIT
        self._runs: deque[DebugTrace] = deque(maxlen=self.limit)

    def configure(
        self, *, enabled: bool | None = None, limit: int | None = None
    ) -> None:
        if limit is not None:
            if limit not in DEBUG_ALLOWED_LIMITS:
                raise ValueError(
                    "Debug run limit must be one of "
                    + ", ".join(str(item) for item in DEBUG_ALLOWED_LIMITS)
                )
            if limit != self.limit:
                self.limit = limit
                self._runs = deque(list(self._runs)[-limit:], maxlen=limit)
        if enabled is not None:
            self.enabled = enabled

    def begin(
        self,
        *,
        entry_id: str,
        subentry_id: str,
        user_input: Any,
        incoming_conversation_id: str | None,
    ) -> DebugTrace:
        budget = _CaptureBudget(DEBUG_MAX_RUN_BYTES)
        trace = DebugTrace(
            debug_id=uuid4().hex,
            entry_id=entry_id,
            subentry_id=subentry_id,
            started_at=_iso_now(),
            user_input={},
            incoming_conversation_id=incoming_conversation_id,
            _started_monotonic=time.monotonic(),
            _budget=budget,
        )
        with debug_capture(trace):
            trace.user_input = trace.capture_value("user_input", user_input)
        return trace

    def finish(
        self,
        trace: DebugTrace,
        *,
        successful: bool,
        result: Any = None,
        error: BaseException | None = None,
    ) -> None:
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
        self._runs.append(trace)
        while (
            self._runs
            and sum(DEBUG_MAX_RUN_BYTES - item._budget.remaining for item in self._runs)
            > DEBUG_MAX_RETAINED_BYTES
        ):
            self._runs.popleft()

    def clear(self) -> int:
        count = len(self._runs)
        self._runs.clear()
        return count

    def summaries(self) -> list[dict[str, Any]]:
        return [trace.summary() for trace in reversed(self._runs)]

    def get(self, debug_id: str) -> dict[str, Any] | None:
        trace = next((item for item in self._runs if item.debug_id == debug_id), None)
        return trace.as_dict() if trace is not None else None

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "limit": self.limit,
            "count": len(self._runs),
            "allowed_limits": list(DEBUG_ALLOWED_LIMITS),
            "volatile": True,
        }


def get_debug_manager(hass: Any, entry_id: str, subentry_id: str) -> DebugManager:
    managers = hass.data.setdefault(_DEBUG_MANAGERS, {})
    key = (entry_id, subentry_id)
    if key not in managers:
        managers[key] = DebugManager()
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


class DebugProviderAttempt:
    """Bind the provider request to the consumer that validates its response."""

    def __init__(self, *, purpose: str | None = None) -> None:
        self.request: DebugProviderRequest | None = None
        self.purpose = purpose

    async def create(self, endpoint: Any, **kwargs: Any) -> Any:
        token = _ACTIVE_DEBUG_ATTEMPT.set(self)
        try:
            return await endpoint.create(**kwargs)
        finally:
            _ACTIVE_DEBUG_ATTEMPT.reset(token)

    def finish(
        self, error: BaseException | None = None, *, usage: RequestUsage | None = None
    ) -> None:
        request = self.request
        if request is None:
            return
        if usage is not None:
            with debug_capture(request):
                request.set_accounted_usage(usage)
        with debug_capture(request):
            request.finish(successful=error is None, error=error, authoritative=True)


_ACTIVE_DEBUG_ATTEMPT: ContextVar[DebugProviderAttempt | None] = ContextVar(
    "extended_openai_debug_provider_attempt", default=None
)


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
    ) -> None:
        self._delegate = delegate
        self._api_surface = api_surface
        self._authentication_snapshot = authentication_snapshot

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        trace = current_debug_trace()
        attempt = _ACTIVE_DEBUG_ATTEMPT.get()
        request = None
        started = None
        if trace is not None:
            with debug_capture(trace):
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
                    )
                except Exception, CancelledError:
                    trace.provider_requests_omitted += 1
                    raise
                started = time.monotonic()
        if attempt is not None:
            attempt.request = request
        try:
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
        if request is not None:
            if started is not None:
                with debug_capture(request):
                    request.stream_open_ms = int((time.monotonic() - started) * 1000)
            with debug_capture(request):
                if getattr(type(result), "__aiter__", None) is not None:
                    return _DebugAsyncStream(
                        result, request, validated_by_caller=attempt is not None
                    )
                request.add_event(result, completed=True)
            if attempt is None:
                with debug_capture(request):
                    request.finish(successful=True)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


def debug_stream_for_usage_recovery(
    stream: Any,
) -> tuple[Any, DebugProviderRequest | None]:
    """Let the accounting owner read under its deadline without serializing events."""
    if isinstance(stream, _DebugAsyncStream):
        return stream._delegate, stream._request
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
            delegate.responses, "responses", authentication_snapshot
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
                    trace = manager.begin(
                        entry_id=entry.entry_id,
                        subentry_id=subentry.subentry_id,
                        user_input=user_input,
                        incoming_conversation_id=conversation_id,
                    )
                    if conversation_id is None:
                        with debug_capture(trace):
                            trace.incoming_conversation_id = getattr(
                                user_input, "conversation_id", None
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
        if trace is not None and started is not None:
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
            digest = hashlib.sha256()
            for offset in range(0, len(prompt), 16_384):
                digest.update(
                    prompt[offset : offset + 16_384].encode("utf-8", "surrogatepass")
                )
            trace.prompt_metrics = {
                "characters": len(prompt),
                "sha256": digest.hexdigest(),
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
            trace.continuity = {
                "mode": mode,
                "incoming_conversation_id": incoming_conversation_id,
                "resolved_conversation_id": result.conversation_id,
                "key": result.key,
                "resumed": result.resumed,
                "restored_history_items": len(result.history),
                "timeout_minutes": timeout_minutes,
                "namespace": namespace,
                "device_id": device_id,
                "scope": _jsonable(scope, budget=getattr(trace, "_budget", None)),
            }


def record_continuity_admission(
    conversation_id: str, *, resumed: bool, restored_history_items: int
) -> None:
    """Publish the identity and history accepted by the native ChatLog."""
    trace = current_debug_trace()
    if trace is not None:
        with debug_capture(trace):
            trace.continuity.update(
                admitted_conversation_id=conversation_id,
                resolved_conversation_id=conversation_id,
                resumed=resumed,
                restored_history_items=restored_history_items,
            )
