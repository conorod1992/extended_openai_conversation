"""Resolve local JSON Pointer fragments in configured Function Tool schemas."""

from collections.abc import Iterator, Mapping, Sequence
import re
from typing import Any
from urllib.parse import unquote


def local_pointer_parts(reference: object) -> tuple[str, ...]:
    """Decode a local URI fragment and its JSON Pointer escapes."""
    if not isinstance(reference, str) or not reference.startswith("#"):
        raise ValueError("Expected a local reference")
    if re.search(r"%(?![0-9a-fA-F]{2})", reference):
        raise ValueError("Invalid URI escape in local reference")
    pointer = unquote(reference[1:], errors="strict")
    if not pointer:
        return ()
    if not pointer.startswith("/") or re.search(r"~(?:[^01]|$)", pointer):
        raise ValueError("Invalid JSON Pointer in local reference")
    return tuple(
        part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")
    )


def resolve_pointer(
    schema: Mapping[str, Any], parts: Sequence[str], *, same_resource: bool = False
) -> Any:
    """Follow decoded keys and canonical array indices within a schema."""
    target: Any = schema
    for key in parts:
        if isinstance(target, Mapping):
            target = target[key]
        elif isinstance(target, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            target = target[int(key)]
        else:
            raise TypeError("Invalid target in local reference")
        if same_resource and isinstance(target, Mapping) and "$id" in target:
            raise ValueError("Local reference crosses a schema resource boundary")
    return target


def unconditional_schema_nodes(
    schema: Mapping[str, Any],
) -> Iterator[Mapping[str, Any]]:
    """Follow same-instance conjunctions and supported same-resource references."""
    pending = [(schema, True)]
    seen: set[tuple[int, bool]] = set()
    for _ in range(1024):
        if not pending:
            return
        node, same_resource = pending.pop()
        identity = id(node), same_resource
        if identity in seen:
            continue
        seen.add(identity)
        yield node
        # Entering a nested resource changes the base for its references.
        if same_resource and "$ref" in node:
            try:
                parts = local_pointer_parts(node["$ref"])
                target = (
                    resolve_pointer(schema, parts, same_resource=True)
                    if len(parts) <= 32
                    else None
                )
            except KeyError, IndexError, TypeError, ValueError:
                target = None
            if isinstance(target, Mapping):
                pending.append((target, True))
        children = node.get("allOf")
        if isinstance(children, list):
            pending.extend(
                (child, same_resource and "$id" not in child)
                for child in children[:1024]
                if isinstance(child, Mapping)
            )
