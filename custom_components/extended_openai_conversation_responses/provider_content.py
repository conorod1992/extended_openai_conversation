"""Interpret provider text and reasoning records."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class RoutedReasoning:
    """Keep a provider reasoning item bound to the route that produced it."""

    route: str
    item: Any
    type = "reasoning"


@dataclass(frozen=True, slots=True)
class ChatReasoningReplay:
    """Keep Chat Completions replay data in private assistant metadata."""

    route: str
    content: str = field(repr=False)


def answer_text(content: Any) -> str:
    """Accept plain text and explicitly typed answer parts; ignore everything else."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    stack = [iter((content,))]
    while stack:
        try:
            part = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, (list, tuple)):
            stack.append(iter(part))
        else:
            kind = (
                part.get("type")
                if isinstance(part, Mapping)
                else getattr(part, "type", None)
            )
            if isinstance(kind, str) and kind in {"text", "output_text"}:
                text = (
                    part.get("text")
                    if isinstance(part, Mapping)
                    else getattr(part, "text", None)
                )
                if isinstance(text, str):
                    parts.append(text)
    return "".join(parts)
