"""Bounded access to the JSON already retained by Request Debugging."""

from base64 import b64encode
from collections.abc import Iterator
from itertools import islice
import json
import math
from typing import Any

from openai import __version__ as SDK_VERSION

from homeassistant.const import __version__ as HA_VERSION

from .camera_inspection import CameraFrame
from .const import DOMAIN
from .debug import DebugTrace
from .model_catalog import EOAI_VERSION

_TEXT_PAGE = 4_096
_CHILD_PAGE = 40
_MAX_PATH = 32
_CHUNK_BYTES = 32_768
_EXPORT_SCHEMA = 1


def _provider_value(trace: DebugTrace, index: int) -> dict[str, Any]:
    try:
        return trace.provider_requests[index].as_dict()
    except Exception:
        return {"diagnostics_error": "provider_capture_unreadable"}


def _kind(value: Any) -> str:
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, str):
        return "text"
    return "value"


def _child(value: Any, index: int, key: bool = False) -> Any:
    if isinstance(value, dict) and 0 <= index < len(value):
        name, target = next(islice(value.items(), index, index + 1))
        return name if key else target
    if not key and isinstance(value, (list, tuple)) and 0 <= index < len(value):
        return value[index]
    raise ValueError("Retained field not found")


def inspect_capture(
    trace: DebugTrace,
    path: list[int],
    offset: int,
    *,
    provider_index: int | None = None,
    key: bool = False,
) -> dict[str, Any]:
    """Page container entries and strings independently of the preview budget."""
    if len(path) > _MAX_PATH or offset < 0 or (key and not path):
        raise ValueError("Invalid retained field location")
    if provider_index is None:
        value: Any = trace.run_dict()
    elif 0 <= provider_index < len(trace.provider_requests):
        value = _provider_value(trace, provider_index)
    else:
        raise ValueError("Provider request not found")
    for depth, index in enumerate(path):
        value = _child(value, index, key and depth == len(path) - 1)
    offset = (
        min(offset, len(value)) if isinstance(value, (str, dict, list, tuple)) else 0
    )
    result: dict[str, Any] = {
        "kind": _kind(value),
        "offset": offset,
        "next_offset": None,
    }
    result["previous_offset"] = (
        max(0, offset - (_TEXT_PAGE if isinstance(value, str) else _CHILD_PAGE))
        if offset
        else None
    )
    if isinstance(value, str):
        result["text"] = value[offset : offset + _TEXT_PAGE]
        result["total"] = len(value)
        if offset + _TEXT_PAGE < len(value):
            result["next_offset"] = offset + _TEXT_PAGE
    elif isinstance(value, (dict, list, tuple)):
        entries = []
        if offset < len(value):
            items = (
                islice(value.items(), offset, offset + _CHILD_PAGE)
                if isinstance(value, dict)
                else enumerate(value[offset : offset + _CHILD_PAGE], offset)
            )
            for index, (name, child) in enumerate(items, offset):
                label = name[:100] if isinstance(name, str) else str(index)
                entries.append(
                    {
                        "index": index,
                        "name": label,
                        "key_truncated": isinstance(name, str)
                        and len(name) > len(label),
                        "kind": _kind(child),
                    }
                )
        result["entries"] = entries
        result["total"] = len(value)
        if offset + _CHILD_PAGE < len(value):
            result["next_offset"] = offset + _CHILD_PAGE
    else:
        result["value"] = _scalar(value)
        result["total"] = 1
    if not path and provider_index is None:
        result["retained_provider_requests"] = len(trace.provider_requests)
    return result


def _scalar(value: Any) -> Any:
    if value is None or type(value) is bool:
        return value
    if type(value) is int and -(1 << 63) <= value < (1 << 64):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return "<invalid retained value>"


def _json_fragments(value: Any, depth: int = 0) -> Iterator[str]:
    """Encode escaped strings a slice at a time, without flattening large values."""
    if depth > _MAX_PATH:
        yield '"<invalid retained depth>"'
    elif isinstance(value, str):
        yield '"'
        for start in range(0, len(value), 4_096):
            yield json.dumps(value[start : start + 4_096], ensure_ascii=True)[1:-1]
        yield '"'
    elif isinstance(value, dict):
        yield "{"
        for index, (key, item) in enumerate(value.items()):
            if index:
                yield ","
            yield from _json_fragments(
                key if isinstance(key, str) else "<invalid key>", depth + 1
            )
            yield ":"
            yield from _json_fragments(item, depth + 1)
        yield "}"
    elif isinstance(value, (list, tuple)):
        yield "["
        for index, item in enumerate(value):
            if index:
                yield ","
            yield from _json_fragments(item, depth + 1)
        yield "]"
    else:
        yield json.dumps(_scalar(value), ensure_ascii=True, allow_nan=False)


def _export_fragments(
    trace: DebugTrace,
    home_assistant_version: str,
    sdk_version: str,
    frame: CameraFrame | None = None,
) -> Iterator[str]:
    metadata = {
        "schema": f"{DOMAIN}.request_debug",
        "schema_version": _EXPORT_SCHEMA,
        "integration_version": str(EOAI_VERSION),
        "home_assistant_version": home_assistant_version,
        "openai_sdk_version": sdk_version,
        "content": "retained_capture",
    }
    yield '{"metadata":'
    yield from _json_fragments(metadata)
    yield ',"run":'
    yield from _json_fragments(trace.run_dict())
    yield ',"provider_requests":['
    for index in range(len(trace.provider_requests)):
        if index:
            yield ","
        yield from _json_fragments(_provider_value(trace, index))
    yield "]"
    if frame is not None:
        yield ',"camera_frame":'
        yield from _json_fragments(
            {
                "entity_id": frame.entity_id,
                "retrieved_at": frame.retrieved_at,
                "media_type": "image/jpeg",
                "encoding": "base64",
                "data": b64encode(frame.data).decode("ascii"),
            }
        )
    yield "}"


def export_chunks(
    trace: DebugTrace,
    home_assistant_version: str = HA_VERSION,
    sdk_version: str = SDK_VERSION,
    *,
    frame: CameraFrame | None = None,
) -> Iterator[bytes]:
    """Yield bounded chunks for the authenticated, backpressured HTTP response."""
    buffer = bytearray()
    for fragment in _export_fragments(
        trace, home_assistant_version, sdk_version, frame
    ):
        encoded = fragment.encode("ascii")
        offset = 0
        while offset < len(encoded):
            end = offset + _CHUNK_BYTES - len(buffer)
            buffer.extend(encoded[offset:end])
            offset = end
            if len(buffer) == _CHUNK_BYTES:
                yield bytes(buffer)
                buffer.clear()
    if buffer:
        yield bytes(buffer)
