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
    *,
    path: tuple[tuple[str, ...], ...] = (),
) -> Iterator[Mapping[str, Any]]:
    """Follow conjunctions and local references while descending schema keywords.

    Each path segment leads to a subschema. Keep its enclosing reference base
    until a schema explicitly introduces a new resource.
    """
    pending = [(schema, schema, 0)]
    seen: set[tuple[int, int, int]] = set()
    for _ in range(1024):
        if not pending:
            return
        node, resource, depth = pending.pop()
        if "$id" in node:
            resource = node
        identity = id(node), id(resource), depth
        if identity in seen:
            continue
        seen.add(identity)
        if depth == len(path):
            yield node
        else:
            try:
                child = resolve_pointer(node, path[depth])
            except KeyError, IndexError, TypeError:
                child = None
            if isinstance(child, Mapping):
                pending.append((child, resource, depth + 1))
        if "$ref" in node:
            try:
                parts = local_pointer_parts(node["$ref"])
                target = (
                    resolve_pointer(resource, parts, same_resource=True)
                    if len(parts) <= 32
                    else None
                )
            except KeyError, IndexError, TypeError, ValueError:
                target = None
            if isinstance(target, Mapping):
                pending.append((target, resource, depth))
        children = node.get("allOf")
        if isinstance(children, list):
            pending.extend(
                (child, resource, depth)
                for child in children[:1024]
                if isinstance(child, Mapping)
            )
