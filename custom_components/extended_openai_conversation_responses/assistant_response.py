"""Extract user-facing final answers without modifying native replay history."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
import re
from typing import Any, Literal

from homeassistant.components import conversation

from .ha_tool_result_compat import is_tool_result_content
from .provider_content import answer_text
from .provider_output_budget import (
    MAX_OUTPUT_ITEMS,
    ProviderOutputBudget,
    provider_array,
    validate_response_item,
)

type ProviderOutputKind = Literal[
    "answer", "commentary", "reasoning", "hosted_tool", "replay_only"
]

OUTPUT_LIMIT_MESSAGE = "I hit the response limit."
OUTPUT_CUTOFF_NOTICE = f"{OUTPUT_LIMIT_MESSAGE} Say 'continue' if you want the rest."
_FINAL_ANSWER_DELTA = "_eoc_final_answer"
_OUTPUT_KIND_DELTA = "_eoc_output_kind"
# Full-width terminators need no separating space. Include closing quotation
# marks and brackets in the retained sentence, even when they are nested.
_CLOSERS = (
    r"""["')\]}\u2019\u201d\u00bb\u203a\u3009\u300b\u300d\u300f\u3011\uff09\uff3d]*"""
)
_COMPLETE_TEXT = re.compile(rf"[。\uff01\uff1f]{_CLOSERS}|[.!?]{_CLOSERS}(?=\s|$)|\n")
_LIST_MARKER = re.compile(r"(?m)^[ \t]*[0-9]{1,9}[.)]\Z")


# Do not promote a clipped qualifier to a complete instruction. Inspect a
# bounded suffix only, even when a model emits thousands of short sentences.
_ABBREVIATION = re.compile(
    r"(?<!\w)(?:[a-z]|a\.m|p\.m|e\.g|i\.e|mr|mrs|ms|dr|prof|sr|jr|st|"
    r"approx|est|min|max|sec|hr|hrs|ft|oz|lb|lbs|sq|deg|temp|no|vs|etc|"
    r"ca|bzw|inkl|env|mme|mlle|p\.ex|aprox|es|ecc|dhr|mevr|ong|np|godz)"
    rf"\.{_CLOSERS}[ \t\r\n]*\Z",
    re.IGNORECASE,
)
_FENCE = re.compile(
    r"(?m)^[ \t>]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)?(?P<marker>`{3,}|~{3,})(?P<info>[^\n]*)"
)


def completed_cutoff_prefix(text: str) -> str:
    """Keep complete prose or lines before the provider stopped mid-answer."""
    opened = ""
    start = end = 0
    for fence in _FENCE.finditer(text):
        marker = fence["marker"]
        if not opened:
            opened, start = marker, fence.start()
        elif marker.startswith(opened) and not fence["info"].strip():
            opened = ""
            end = fence.end()
    if opened:
        text = text[:start]
    for boundary in _COMPLETE_TEXT.finditer(text, end):
        stop = boundary.end()
        if boundary[0][0] in ".\n" and _ABBREVIATION.search(
            text[max(0, stop - 48) : stop]
        ):
            continue
        end = stop
    answer = text[:end].strip()
    if marker_line := _LIST_MARKER.search(answer):
        answer = answer[: marker_line.start()].rstrip()
    return answer


class CutoffSpeech:
    """Track only delivered, cleaned speech for this provider round."""

    def __init__(self, listener: Callable[[Any, dict[str, Any]], None]) -> None:
        self.listener = listener
        self.spoken: list[str] = []
        self.notice: str | None = None

    def __call__(self, log: Any, delta: dict[str, Any]) -> None:
        if isinstance(text := delta.get("content"), str) and text:
            if self.notice is None:
                self.spoken.append(text)
            elif self.spoken:
                # This is a continuation, possibly in the middle of a word.
                # A fresh assistant role would insert a paragraph break.
                delta = {
                    "content": remaining_cutoff_speech(text, self.spoken, self.notice),
                }
        self.listener(log, delta)


def remaining_cutoff_speech(text: str, spoken: list[str], notice: str) -> str:
    """Compare two cleaned presentations, ignoring separator whitespace.

    A completed snapshot may add sentences to an already streamed answer.
    If they disagree, never guess which words were heard or repeat the claim.
    """
    fallback = f"\n\n{notice}"
    if not text.endswith(notice):
        return fallback
    answer_end = len(text) - len(notice)
    offset = 0
    for part in spoken:
        for char in part:
            if char.isspace():
                continue
            while offset < answer_end and text[offset].isspace():
                offset += 1
            if offset == answer_end or text[offset] != char:
                return fallback
            offset += 1
    suffix = text[offset:]
    return suffix.lstrip() if spoken and spoken[-1][-1].isspace() else suffix


def classify_provider_output(item: Any) -> ProviderOutputKind:
    """Interpret provider metadata without changing its retained replay value.

    Legacy Chat output and unphased Responses messages are answers. Recognized
    progress/replay items are never spoken; unknown native types remain replay
    content rather than being guessed to contain a final answer.
    """
    native_type = (
        item.get("type") if isinstance(item, dict) else getattr(item, "type", None)
    )
    if not native_type or native_type == "message":
        role = (
            item.get("role") if isinstance(item, dict) else getattr(item, "role", None)
        )
        if role not in (None, "assistant"):
            return "replay_only"
        phase = (
            item.get("phase")
            if isinstance(item, dict)
            else getattr(item, "phase", None)
        )
        return "commentary" if phase == "commentary" else "answer"
    if native_type == "reasoning":
        return "reasoning"
    if native_type == "web_search_call":
        return "hosted_tool"
    return "replay_only"


def is_confirmed_final_answer(item: Any) -> bool:
    """Identify a provider-marked assistant answer."""
    phase = (
        item.get("phase") if isinstance(item, dict) else getattr(item, "phase", None)
    )
    return phase == "final_answer" and classify_provider_output(item) == "answer"


def superseded_preambles(
    output: Sequence[conversation.Content], confirmed_native: set[int]
) -> set[int]:
    """Suppress only provisional messages followed by a marked answer."""
    superseded: set[int] = set()
    pending: set[int] = set()
    for item in output:
        if not isinstance(item, conversation.AssistantContent) or item.tool_calls:
            continue
        if id(item.native) in confirmed_native or is_confirmed_final_answer(
            item.native
        ):
            superseded.update(pending)
            pending.clear()
        elif item.content and classify_provider_output(item.native) == "answer":
            pending.add(id(item))
    return superseded


def responses_answer_text(output: Sequence[Any]) -> str:
    """Read completed assistant answer parts, including unphased text."""
    output = provider_array(output, "response output", max_items=MAX_OUTPUT_ITEMS)
    ProviderOutputBudget().inspect(output)
    for item in output:
        validate_response_item(item, done=getattr(item, "type", None) == "message")
    return "".join(
        answer_text(part)
        for item in output
        if getattr(item, "type", None) == "message"
        and getattr(item, "role", None) == "assistant"
        and getattr(item, "status", None) in (None, "completed")
        and classify_provider_output(item) == "answer"
        for part in (getattr(item, "content", None) or ())
        if getattr(part, "type", None) == "output_text"
    )


def tag_provider_delta(delta: Mapping[str, Any], item: Any) -> dict[str, Any]:
    """Carry the presentation phase with a delta across HA's stream queue."""
    return {
        **delta,
        _OUTPUT_KIND_DELTA: classify_provider_output(item),
        _FINAL_ANSWER_DELTA: is_confirmed_final_answer(item),
    }


@contextmanager
def provider_output_presentation(
    chat_log: Any, *, stage_unconfirmed: bool = False
) -> Iterator[Callable[[], None]]:
    """Commit unmarked tool-round speech only after a validated answer.

    Keep the raw stream intact for HA and native replay. Hold provisional
    listener deltas before speech cleanup so even a sanitizer flush, reader
    failure or cancellation cannot publish a discarded preamble.
    """
    listener = getattr(chat_log, "delta_listener", None)
    pending: list[dict[str, Any]] = []
    confirmed = False

    def present(log: Any, delta: dict[str, Any]) -> None:
        nonlocal confirmed
        final = False
        if _OUTPUT_KIND_DELTA in delta:
            delta = dict(delta)
            kind = delta.pop(_OUTPUT_KIND_DELTA)
            final = delta.pop(_FINAL_ANSWER_DELTA)
            if kind != "answer":
                delta.pop("content", None)
                delta.pop("thinking_content", None)
        if not delta or listener is None:
            return
        if stage_unconfirmed:
            # Keep HA's structured progress events independent of assistant
            # text, including calls that arrived in a delta with a preamble.
            if delta.get("role") == "tool_result":
                listener(log, delta)
                return
            if calls := delta.get("tool_calls"):
                listener(log, {"role": "assistant", "tool_calls": calls})
                return
            if not final:
                pending.append(dict(delta))
                return
            if not confirmed or pending:
                confirmed = True
                pending.clear()
                # A final phase may first appear after the opening role.
                delta.setdefault("role", "assistant")
        listener(log, delta)

    def commit() -> None:
        if listener is not None:
            for delta in pending:
                listener(chat_log, delta)
            pending.clear()

    if listener is not None:
        chat_log.delta_listener = present
    try:
        yield commit
    finally:
        if listener is not None and chat_log.delta_listener is present:
            chat_log.delta_listener = listener


@contextmanager
def separate_assistant_messages(chat_log: Any, *, enabled: bool) -> Iterator[None]:
    """Separate spoken answer messages after progress filtering and cleanup."""
    listener = getattr(chat_log, "delta_listener", None)
    if not enabled or listener is None:
        yield
        return
    spoke_text = False
    starts_message = False

    def present(log: Any, delta: dict[str, Any]) -> None:
        nonlocal spoke_text, starts_message
        if delta.get("role") == "assistant":
            starts_message = True
        content = delta.get("content")
        if isinstance(content, str) and content:
            if starts_message and spoke_text:
                delta = {**delta, "content": "\n\n" + content}
            spoke_text = True
            starts_message = False
        listener(log, delta)

    chat_log.delta_listener = present
    try:
        yield
    finally:
        if chat_log.delta_listener is present:
            chat_log.delta_listener = listener


def final_assistant_text(
    content: Sequence[conversation.Content], *, separator: str = "\n\n"
) -> str:
    """Return the final text for display."""
    return final_assistant_answer(content, separator=separator) or ""


def final_assistant_answer(
    content: Sequence[conversation.Content], *, separator: str = "\n\n"
) -> str | None:
    """Combine the final answer after the latest user/tool exchange.

    Responses may emit several message items, interspersed with reasoning or
    hosted-tool records. Commentary is progress, not part of the final answer.
    Native items and their IDs remain untouched for subsequent provider replay.
    """
    texts: list[str] = []
    found_answer = False
    for item in reversed(content):
        if isinstance(item, conversation.UserContent) or is_tool_result_content(item):
            break
        if not isinstance(item, conversation.AssistantContent) or getattr(
            item, "tool_calls", None
        ):
            continue
        native = getattr(item, "native", None)
        if classify_provider_output(native) != "answer":
            continue
        if item.content is not None or getattr(native, "type", None) == "message":
            found_answer = True
            if item.content:
                texts.append(item.content)
    return separator.join(reversed(texts)) if found_answer else None


def responses_leave_tool_results_unanswered(
    content: Sequence[conversation.Content],
) -> bool:
    """Check the current exchange while ignoring replay-only provider output."""
    for item in reversed(content):
        if isinstance(item, conversation.UserContent):
            break
        if is_tool_result_content(item):
            return True
        if (
            isinstance(item, conversation.AssistantContent)
            and not item.tool_calls
            and classify_provider_output(item.native) == "answer"
            and (
                (item.content or "").strip()
                # A completed assistant message can deliberately be empty.
                or getattr(item.native, "type", None) == "message"
            )
        ):
            break
    return False
