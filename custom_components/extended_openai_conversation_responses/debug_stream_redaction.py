"""Contain configured credentials split across retained provider text deltas."""

from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
import json
from typing import Any

from .secret_redaction import DEBUG_REDACTED_CREDENTIAL

_MAX_LANES = 16
_MAX_SPANS = 64
type _DeltaSlot = tuple[dict[str, Any], str]
# Responses output, Chat text, legacy function and indexed tool arguments.
# A missing key marks a fragment with no trustworthy stream identity.
type _LaneKey = (
    tuple[str | None, int, int]
    | tuple[int, str]
    | tuple[int, str, str]
    | tuple[int, str, int, str]
)


def _index(value: Any, fallback: int = 0) -> int:
    return value if type(value) is int and 0 <= value < 2**31 else fallback


def _delta_fields(
    event: dict[str, Any],
) -> Iterator[tuple[_LaneKey | None, dict[str, Any], str]]:
    """Locate wire string fields in a recorder-owned event snapshot."""
    if isinstance(event.get("delta"), str):
        # The ordinary sanitizer can remove a type containing the configured
        # credential. A retained string delta still needs split redaction.
        kind = event.get("type")
        yield (
            (
                kind if isinstance(kind, str) and len(kind) <= 96 else None,
                _index(event.get("output_index")),
                _index(event.get("content_index", event.get("summary_index"))),
            ),
            event,
            "delta",
        )
    choices = event.get("choices")
    if not isinstance(choices, list):
        return
    for position, choice in enumerate(choices):
        if not isinstance(choice, dict) or not isinstance(
            delta := choice.get("delta"), dict
        ):
            continue
        choice_index = _index(choice.get("index"), -1)
        index = choice_index if choice_index >= 0 else position
        for key in ("content", "refusal"):
            yield (index, key), delta, key
        if isinstance(function := delta.get("function_call"), dict):
            for key in ("name", "arguments"):
                yield (index, "function_call", key), function, key
        if not isinstance(calls := delta.get("tool_calls"), list):
            continue
        for call in calls:
            if not isinstance(call, dict) or not isinstance(
                function := call.get("function"), dict
            ):
                continue
            tool_index = _index(call.get("index"), -1)
            # The capture precedes protocol attribution. In particular the
            # same unindexed stable-ID call can move within or between chunks.
            # Mask uncertain fragments instead of treating position as identity.
            for key in ("name", "arguments"):
                lane = (
                    (choice_index, "tool_calls", tool_index, key)
                    if choice_index >= 0 and tool_index >= 0
                    else None
                )
                yield lane, function, key


@dataclass(slots=True)
class _Lane:
    tail: str = ""
    spans: deque[tuple[_DeltaSlot, int]] = field(default_factory=deque)
    span_chars: int = 0

    def add(self, slot: _DeltaSlot, length: int) -> None:
        self.spans.append((slot, length))
        self.span_chars += length

    def keep_suffix(self, length: int) -> None:
        while self.spans and self.span_chars - self.spans[0][1] >= length:
            _, discarded = self.spans.popleft()
            self.span_chars -= discarded


def _mask(owner: dict[str, Any], field: str) -> tuple[int, int]:
    encoded = json.dumps(owner[field], ensure_ascii=False)[1:-1]
    marker = (
        DEBUG_REDACTED_CREDENTIAL
        if len(encoded) >= len(DEBUG_REDACTED_CREDENTIAL)
        else "*"
    )
    owner[field] = marker
    return len(encoded) - len(marker), len(encoded.encode("utf-8")) - len(marker)


class StreamCredentialRedactor:
    """Keep only a suffix and references to existing private capture strings.

    Runs are invisible until settled. Rewriting an earlier retained fragment
    never touches the wire event or the object delivered to the SDK consumer.
    """

    def __init__(self, credentials: tuple[str, ...]) -> None:
        self._credentials = tuple(value for value in credentials if len(value) > 1)
        self._tail_chars = max(map(len, self._credentials), default=1) - 1
        self._starts = tuple({secret[0] for secret in self._credentials})
        self._lanes: dict[_LaneKey, _Lane] = {}

    def redact(self, event: Any) -> tuple[bool, int, int]:
        """Return whether redacted and how much earlier JSON was removed."""
        if not self._tail_chars or not isinstance(event, dict):
            return False, 0, 0
        redacted = False
        removed_chars = removed_bytes = 0
        for key, owner, name in _delta_fields(event):
            text = owner.get(name)
            if not isinstance(text, str) or not text:
                continue
            if text == DEBUG_REDACTED_CREDENTIAL:
                if key is not None:
                    self._lanes.pop(key, None)
                continue
            if key is None:
                chars, size = _mask(owner, name)
                removed_chars += chars
                removed_bytes += size
                redacted = True
                continue
            lane = self._lanes.get(key)
            window = lane.tail + text if lane is not None else text
            match = (
                min(
                    (
                        start
                        for secret in self._credentials
                        if (start := window.find(secret)) >= 0
                    ),
                    default=len(window),
                )
                if lane is not None
                else len(window)
            )
            tail = window[-self._tail_chars :]
            tail_start = min(
                (start for char in self._starts if (start := tail.find(char)) >= 0),
                default=len(tail),
            )
            tail = tail[tail_start:]
            spans: Iterable[tuple[_DeltaSlot, int]]
            if lane is not None and match < len(window):
                lane.add((owner, name), len(text))
                lane.keep_suffix(len(window) - match)
                spans = lane.spans
            elif not tail:
                self._lanes.pop(key, None)
                continue
            elif lane is None and len(self._lanes) >= _MAX_LANES:
                # An untracked lane must not retain a possible first fragment.
                spans = (((owner, name), len(text)),)
            else:
                if lane is None:
                    lane = self._lanes[key] = _Lane()
                lane.tail = tail
                lane.add((owner, name), len(text))
                lane.keep_suffix(len(tail))
                if len(lane.spans) < _MAX_SPANS:
                    continue
                # Mask the pending chain before losing track of its beginning.
                spans = lane.spans
            self._lanes.pop(key, None)
            for (prior, prior_field), _ in spans:
                chars, size = _mask(prior, prior_field)
                removed_chars += chars
                removed_bytes += size
            redacted = True
        return redacted, removed_chars, removed_bytes
