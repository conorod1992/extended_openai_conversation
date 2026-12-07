"""Local admission ceilings for one provider response, before EOAI retains output.

These generous character/work ceilings are independent of model token settings and
model-facing tool-result limits. They bound EOAI accumulation, not SDK HTTP reads.
"""

from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from itertools import chain
from typing import Any

from .chat_tool_calls import ChatToolCallResolver, ChatToolDelta
from .provider_errors import ProviderStreamError, malformed_provider_output
from .strict_json import has_surrogate

MAX_OUTPUT_CHARACTERS = 16 * 1024 * 1024
MAX_ARGUMENT_CHARACTERS = 2 * 1024 * 1024
MAX_OUTPUT_ITEMS = 1024
MAX_BUFFERED_CHARACTERS = 4 * 1024 * 1024
MAX_BUFFERED_EVENTS = 65536
MAX_OUTPUT_EVENTS = 1_000_000
MAX_OUTPUT_NODES = 65536
MAX_OUTPUT_DEPTH = 64
MAX_OUTPUT_WORK = 128 * 1024 * 1024


def _exceeded() -> None:
    raise ProviderStreamError(
        "Provider output exceeded local safety limits",
        error_type="output_limit_exceeded",
    )


def output_weight(value: Any, limit: int) -> int:
    """Count strings and structural overhead without serializing/copying SDK data.

    Iterators keep traversal space bounded even for wide containers. Structural
    overhead also bounds pathological nesting, cyclic objects and scalar floods.
    """
    size = 0
    nodes = 0
    stack = [iter((value,))]
    while stack:
        try:
            item = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        nodes += 1
        if nodes > MAX_OUTPUT_NODES:
            _exceeded()
        size += 16 + (len(item) if isinstance(item, (str, bytes)) else 0)
        if size > limit:
            _exceeded()
        if isinstance(item, Mapping):
            stack.append(chain.from_iterable(item.items()))
        elif isinstance(item, (list, tuple)):
            stack.append(iter(item))
        elif hasattr(item, "__dict__") and not callable(item):
            data = vars(item)
            extra = getattr(item, "__pydantic_extra__", None)
            stack.append(iter((data, extra)) if extra else iter((data,)))
        if len(stack) > MAX_OUTPUT_DEPTH:
            _exceeded()
    return size


def _text_weight(value: Any) -> int:
    return (
        len(provider_text(value, "refusal text"))
        if isinstance(value, str)
        else output_weight(value, MAX_OUTPUT_CHARACTERS)
    )


def provider_string(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise malformed_provider_output(f"{field} must be a string")
    return value


def provider_text(value: Any, field: str) -> str:
    """Validate strings consumed directly by UTF-8 renderers or as identities."""
    text = provider_string(value, field)
    if len(text) > MAX_OUTPUT_CHARACTERS:
        _exceeded()
    if has_surrogate(text):
        raise malformed_provider_output(f"{field} contains malformed Unicode")
    return text


def provider_array(
    value: Any, field: str, *, max_items: int | None = None
) -> list[Any] | tuple[Any, ...]:
    """Validate an external provider collection before callers iterate it."""
    if not isinstance(value, (list, tuple)):
        raise malformed_provider_output(f"{field} must be an array")
    if len(value) > (MAX_OUTPUT_NODES if max_items is None else max_items):
        _exceeded()
    return value


def provider_record(value: Any, field: str) -> Any:
    """Require the SDK object form consumed by the provider parsers."""
    if not hasattr(value, "__dict__"):
        raise malformed_provider_output(f"{field} must be an object")
    return value


def validate_response_item(item: Any, *, done: bool) -> None:
    """Validate attributes used in Responses identity, text and tool admission."""
    provider_record(item, "output item")
    done = done and getattr(item, "status", None) != "incomplete"
    kind = provider_string(getattr(item, "type", None), "output item type")
    for field in ("id", "call_id", "name", "status", "phase", "role"):
        value = getattr(item, field, None)
        if value is not None or (
            done and kind == "function_call" and field in {"call_id", "name"}
        ):
            provider_text(value, f"output item {field}")
    if kind == "function_call" and done:
        provider_string(getattr(item, "arguments", None), "tool arguments")
    if kind == "reasoning":
        if (summary := getattr(item, "summary", None)) is not None:
            provider_array(summary, "reasoning summary")
        if (encrypted := getattr(item, "encrypted_content", None)) is not None:
            provider_text(encrypted, "encrypted reasoning")
    if kind == "message":
        parts = getattr(item, "content", ())
        if parts is None and not done:
            return  # A streaming opener can be a content placeholder.
        for part in provider_array(parts, "message content"):
            provider_record(part, "message content part")
            kind = provider_string(
                getattr(part, "type", None), "message content part type"
            )
            if kind == "output_text":
                provider_text(getattr(part, "text", ""), "output text")
                if (annotations := getattr(part, "annotations", None)) is not None:
                    provider_array(annotations, "output text annotations")
            elif kind == "refusal":
                provider_text(getattr(part, "refusal", ""), "refusal text")


@dataclass
class _ItemSize:
    content: int = 0
    arguments: int = 0
    native: int = 0

    @property
    def retained(self) -> int:
        # Native done/snapshot payloads repeat text/arguments already streamed.
        return max(self.content + self.arguments, self.native)


class ProviderOutputBudget:
    """Shared policy; parsers only supply their format's logical item identities."""

    def __init__(self) -> None:
        self.items: dict[Hashable, _ItemSize] = {}
        self.total = 0
        self.events = 0
        self.work = 0
        self._started_items = 0
        self._parts: dict[Hashable, int] = {}
        self.buffered_weight = 0
        self.buffered_events = 0
        self._unindexed = 0
        self._active_unindexed: tuple[str, str | int] | None = None
        self._chat_tools = ChatToolCallResolver(MAX_OUTPUT_ITEMS)

    def event(self) -> None:
        self.events += 1
        if self.events > MAX_OUTPUT_EVENTS:
            _exceeded()
        self.charge_work(16)

    def charge_work(self, amount: int) -> None:
        """Count repeated provider input separately from its retained snapshot."""
        self.work += amount
        if self.work > MAX_OUTPUT_WORK:
            _exceeded()

    def inspect(self, value: Any, limit: int | None = None) -> int:
        """Budget iteration/copying before walking a provider-owned structure."""
        weight = output_weight(
            value,
            min(
                MAX_OUTPUT_CHARACTERS if limit is None else limit,
                MAX_OUTPUT_WORK - self.work,
            ),
        )
        self.charge_work(weight)
        return weight

    def check_reconciled_responses(self, items: list[Any]) -> None:
        """Bound the effective output, which can retain fields from both snapshots."""
        # Wire snapshots have already been charged for work. Count the resulting
        # items once instead of adding them to the provisional stream total.
        output_weight(items, MAX_OUTPUT_CHARACTERS)

    def _chat_tool_work(self, amount: int) -> None:
        if amount > MAX_OUTPUT_CHARACTERS:
            _exceeded()
        self.charge_work(32 + amount)

    def _account(
        self, key: Hashable, *, content: int = 0, arguments: int = 0, native: Any = None
    ) -> None:
        if key not in self.items:
            if len(self.items) >= MAX_OUTPUT_ITEMS:
                _exceeded()
            self.items[key] = _ItemSize()
        item = self.items[key]
        previous = item.retained
        if item.arguments + arguments > MAX_ARGUMENT_CHARACTERS:
            _exceeded()
        item.content += content
        item.arguments += arguments
        if native is not None:
            item.native = max(item.native, self.inspect(native, MAX_OUTPUT_CHARACTERS))
        self.total += item.retained - previous
        if self.total > MAX_OUTPUT_CHARACTERS:
            _exceeded()

    def chat_delta(self, delta: Any) -> list[ChatToolDelta]:
        for value in (getattr(delta, "content", None), getattr(delta, "refusal", None)):
            if value:
                size = len(value) if isinstance(value, str) else self.inspect(value)
                if isinstance(value, str):
                    self.charge_work(size)
                self._account(
                    ("chat", "answer"),
                    content=size,
                )
        raw_calls = getattr(delta, "tool_calls", None)
        if raw_calls is None:
            return []
        # Bound temporary normalization work too, including zero-text fragments
        # that consume neither the character nor logical-item allowance.
        raw_calls = provider_array(raw_calls, "Chat tool calls")
        calls = self._chat_tools.resolve(raw_calls, self._chat_tool_work)
        for call in calls:
            self._account(
                ("chat", call.key),
                content=call.identity_characters,
                arguments=len(call.arguments),
            )
        return calls

    def chat_reasoning(self, value: Any) -> str:
        """Charge private reasoning fragments before retaining them."""
        text = provider_text(value, "Chat reasoning")
        self.charge_work(16 + len(text))
        self._account(("chat", "answer"), content=len(text))
        return text

    def _text(
        self, key: Hashable, part: Hashable, size: int, *, complete: bool = False
    ) -> None:
        if part not in self._parts and len(self._parts) >= MAX_OUTPUT_ITEMS:
            _exceeded()
        self.charge_work(size)
        previous = self._parts.get(part, 0)
        current = max(previous, size) if complete else previous + size
        self._account(key, content=current - previous)
        self._parts[part] = current

    def responses_event(
        self,
        event: Any,
        *,
        anonymous_output_index: int | None = None,
        discard_snapshot: bool = False,
    ) -> None:
        self.event()
        kind = provider_string(getattr(event, "type", None), "event type")
        content_index = getattr(event, "content_index", None)
        if content_index is not None and (
            type(content_index) is not int
            or content_index < 0
            or content_index.bit_length() > 64
        ):
            raise ProviderStreamError(
                "Provider returned malformed data: invalid content index",
                error_type="invalid_event_sequence",
            )
        # The text assembler treats an omitted content index as part zero.
        if content_index is None:
            content_index = 0
        if discard_snapshot:
            self.inspect(event)
            return  # No logical owner to charge for a late or deferred snapshot.
        if kind == "response.output_item.added":
            self._started_items += 1
            if self._started_items > MAX_OUTPUT_ITEMS:
                _exceeded()
        item = getattr(event, "item", None)
        index = getattr(event, "output_index", None)
        if index is None:
            index = anonymous_output_index
        if index is not None:
            key = ("responses", index)
        else:
            identity = (
                getattr(item, "id", None)
                or getattr(item, "call_id", None)
                or getattr(event, "item_id", None)
            )
            if identity is not None:
                identity = provider_text(identity, "output item id")
            message_content = kind.startswith(
                ("response.output_text.", "response.refusal.", "response.content_part.")
            )
            if (
                self._active_unindexed is not None
                and self._active_unindexed[0] == "unindexed"
                and (
                    message_content
                    or (
                        kind == "response.output_item.done"
                        and getattr(item, "type", None) == "message"
                    )
                )
            ):
                # A later frame can supply the ID of an already budgeted message.
                key = self._active_unindexed
            elif identity:
                key = ("responses-id", identity)
                if key not in self.items:
                    self._account(key, content=len(identity))
            elif (
                self._active_unindexed is not None
                and kind != "response.output_item.added"
            ):
                key = self._active_unindexed
            else:
                self._unindexed += 1
                key = ("unindexed", self._unindexed)
            if kind == "response.output_item.added" or (
                self._active_unindexed is None and message_content
            ):
                self._active_unindexed = key
        if kind in {"response.output_item.added", "response.output_item.done"}:
            arguments = getattr(item, "arguments", None)
            if (
                arguments is not None
                or (
                    kind.endswith(".done")
                    and getattr(item, "type", None) == "function_call"
                    and getattr(item, "status", None) != "incomplete"
                )
            ) and len(
                provider_string(arguments, "tool arguments")
            ) > MAX_ARGUMENT_CHARACTERS:
                _exceeded()
            self._account(key, native=item)
            validate_response_item(item, done=kind.endswith(".done"))
            if index is None and kind.endswith(".done"):
                self._active_unindexed = None
        elif kind in {"response.output_text.delta", "response.refusal.delta"}:
            delta = getattr(event, "delta", None)
            self._text(
                key,
                (
                    key,
                    content_index,
                    kind.removesuffix(".delta"),
                ),
                len(provider_text(delta, "text delta"))
                if kind == "response.output_text.delta"
                else _text_weight(delta),
            )
        elif kind == "response.function_call_arguments.delta":
            size = len(
                provider_string(getattr(event, "delta", None), "tool argument delta")
            )
            self.charge_work(size)
            self._account(
                key,
                arguments=size,
            )
        elif kind == "response.function_call_arguments.done":
            size = len(
                provider_string(getattr(event, "arguments", None), "tool arguments")
            )
            self.charge_work(size)
            if size > MAX_ARGUMENT_CHARACTERS:
                _exceeded()
        elif kind in {"response.output_text.done", "response.refusal.done"}:
            self._text(
                key,
                (
                    key,
                    content_index,
                    kind.removesuffix(".done"),
                ),
                len(provider_text(getattr(event, "text", None), "output text"))
                if kind == "response.output_text.done"
                else _text_weight(getattr(event, "refusal", None)),
                complete=True,
            )
        elif kind == "response.content_part.done":
            part = getattr(event, "part", None)
            provider_record(part, "message content part")
            part_type = provider_string(
                getattr(part, "type", None), "message content part type"
            )
            if part_type in {"output_text", "refusal"}:
                value = getattr(
                    part, "text" if part_type == "output_text" else "refusal", None
                )
                self._text(
                    key,
                    (key, content_index, f"response.{part_type}"),
                    len(provider_text(value, "message text")),
                    complete=True,
                )
        elif kind == "response.output_text.annotation.added":
            annotation = getattr(event, "annotation", None)
            if annotation is None:
                raise malformed_provider_output("output text annotation missing")
            self._account(key, content=self.inspect(annotation))

    def reserve_response_item(self, index: int) -> None:
        """Count indexed items even when their first event is only metadata."""
        self._account(("responses", index))

    def buffer(self, event: Any) -> int:
        if self.buffered_events >= MAX_BUFFERED_EVENTS:
            _exceeded()
        weight = self.inspect(event, MAX_BUFFERED_CHARACTERS - self.buffered_weight)
        self.buffered_weight += weight
        self.buffered_events += 1
        return weight

    def release_buffer(self, weight: int, events: int) -> None:
        self.buffered_weight -= weight
        self.buffered_events -= events
