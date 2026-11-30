"""Bounded Chat delta attribution shared by output admission and accumulation."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, NoReturn

from .provider_errors import ProviderStreamError, malformed_provider_output
from .strict_json import has_surrogate

type ChatToolKey = tuple[int, int]


def _ambiguous() -> NoReturn:
    raise ProviderStreamError(
        "Provider returned ambiguous unindexed Chat tool calls",
        error_type="invalid_event_sequence",
    )


@dataclass(frozen=True)
class ChatToolDelta:
    key: ChatToolKey
    id: str
    name: str
    arguments: str
    identity_characters: int


class ChatToolCallResolver:
    """Keep indexed fragments literal; accept unindexed stable-ID envelopes.

    For an unindexed envelope, a nonempty ID and name identify a call. Repeated
    envelopes may repeat that exact ID/name or omit the name; their arguments
    are still deltas. Anonymous fragments are safe only with one known call,
    considering the entire chunk. We never infer an active/newest call, infer
    identity completeness from JSON, or deduplicate indexed identity fragments.
    """

    def __init__(self, max_items: int) -> None:
        self._max_items = max_items
        self._keys: set[ChatToolKey] = set()
        self._anchors: dict[str, tuple[ChatToolKey, str]] = {}
        self._started: set[ChatToolKey] = set()

    def _register(self, key: ChatToolKey) -> None:
        self._keys.add(key)
        if len(self._keys) > self._max_items:
            raise ProviderStreamError(
                "Provider output exceeded local safety limits",
                error_type="output_limit_exceeded",
            )

    def resolve(
        self, calls: Sequence[Any], charge_work: Callable[[int], None]
    ) -> list[ChatToolDelta]:
        normalized = []
        # Register identities first: an anonymous fragment cannot be assigned to
        # the first call merely because a second envelope is later in this chunk.
        for call in calls:
            function = getattr(call, "function", None)
            if not hasattr(call, "__dict__") or (
                function is not None and not hasattr(function, "__dict__")
            ):
                raise malformed_provider_output("invalid Chat tool call object")
            if getattr(call, "type", None) not in (None, "function"):
                raise malformed_provider_output("unsupported Chat tool call type")
            index = getattr(call, "index", None)
            call_id = getattr(call, "id", None)
            name = getattr(function, "name", None)
            arguments = getattr(function, "arguments", None)
            if any(
                value is not None and not isinstance(value, str)
                for value in (call_id, name, arguments)
            ):
                raise malformed_provider_output("invalid Chat tool call fields")
            call_id, name, arguments = call_id or "", name or "", arguments or ""
            charge_work(len(call_id) + len(name) + len(arguments))
            if has_surrogate(call_id) or has_surrogate(name):
                raise malformed_provider_output(
                    "Chat tool call identity contains malformed Unicode"
                )
            if index is not None:
                if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                    _ambiguous()
                self._register((0, index))
            elif call_id and call_id not in self._anchors:
                if not name:
                    _ambiguous()
                key = (1, len(self._anchors))
                self._register(key)
                self._anchors[call_id] = (key, name)
            normalized.append((index, call_id, name, arguments))

        resolved = []
        for index, call_id, name, arguments in normalized:
            identity_characters = len(call_id) + len(name)
            if index is not None:
                key = (0, index)
            elif call_id:
                key, expected_name = self._anchors[call_id]
                if name and name != expected_name:
                    _ambiguous()
                if key in self._started:
                    call_id, name = "", ""
                self._started.add(key)
            else:
                if len(self._keys) != 1:
                    _ambiguous()
                key = next(iter(self._keys))
            resolved.append(
                ChatToolDelta(
                    key,
                    call_id,
                    name,
                    arguments,
                    identity_characters,
                )
            )
        return resolved
