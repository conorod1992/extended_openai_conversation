"""Bound scratch memory when writing restore-owned private Store files."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from typing import IO, Any

import ijson
from ijson.backends import python as ijson_python
from ijson.common import JSONError, ObjectBuilder

from homeassistant.exceptions import UnsupportedStorageVersionError
from homeassistant.helpers.storage import Store

from .backup_input import (
    MAX_DECODED_BYTES,
    MAX_DEPTH,
    MAX_TOKEN_BYTES,
    BackupInputLimit,
    JSONInputBudget,
)
from .strict_json import strict_json_events

ARCHIVE_DISK_THRESHOLD = 16 * 1024 * 1024
_SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")
RESTORE_STAGING_SUFFIX = ".restore-staging"
# Historical HA Store files are indented and contain two complete generations.
# Leave room for their indentation, escaped tokens and provider settings. The
# decoded budget is much tighter on files with many small JSON values.
MAX_JOURNAL_WIRE_BYTES = 16 * MAX_DECODED_BYTES


class JournalInputBudget(JSONInputBudget):
    """Budget the complete native Store envelope before building its JSON tree."""

    def __init__(self) -> None:
        super().__init__(
            max_decoded_bytes=4 * MAX_DECODED_BYTES,
            max_depth=2 * MAX_DEPTH,
            max_token_bytes=6 * MAX_TOKEN_BYTES,
        )


def large_archive_document(document: dict[str, Any]) -> bool:
    """Detect a large Archive in either generation of the full restore journal."""
    size = 0
    for side in ("target", "rollback"):
        generation = document.get(side)
        archive = generation.get("archive") if isinstance(generation, dict) else None
        if not isinstance(archive, dict) or not isinstance(archive.get("turns"), list):
            continue
        sessions = archive.get("sessions")
        if isinstance(sessions, list):
            size += 256 * len(sessions)
        size += 128 * len(archive["turns"])
        if size >= ARCHIVE_DISK_THRESHOLD:
            return True
        for turn in archive["turns"]:
            if not isinstance(turn, dict):
                continue
            for key in ("user_text", "assistant_text"):
                value = turn.get(key)
                if not isinstance(value, str):
                    continue
                size += len(value) if value.isascii() else 4 * len(value)
                if size >= ARCHIVE_DISK_THRESHOLD:
                    return True
    return False


def _check_json_round_trip(value: Any) -> None:
    """Reject types that Store read-back would otherwise change silently."""
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError("Restore data contains a non-string JSON key")
            _check_json_round_trip(child)
    elif isinstance(value, list):
        for child in value:
            _check_json_round_trip(child)
    elif value is not None and not isinstance(value, (str, int, float)):
        raise ValueError(
            "Restore data contains a value which cannot round-trip as JSON"
        )


def read_large_journal(stream: IO[bytes]) -> Any:
    """Decode a recovery journal without first allocating a full source string."""
    budget = JournalInputBudget()
    preserve_escapes = False
    tail = b""
    remaining = MAX_JOURNAL_WIRE_BYTES
    while chunk := stream.read(256 * 1024):
        remaining -= len(chunk)
        if remaining < 0:
            raise BackupInputLimit("The restore journal exceeds the size safety limit")
        budget.feed(chunk)
        if not preserve_escapes:
            # YAJL can silently repair certain malformed escapes.
            preserve_escapes = bool(
                _SURROGATE_ESCAPE.search(chunk)
                or _SURROGATE_ESCAPE.search(tail + chunk[:5])
            )
            tail = (tail + chunk)[-5:] if len(chunk) < 5 else chunk[-5:]
    stream.seek(0)
    return _read_journal_events(stream, preserve_escapes)


def _read_journal_events(stream: IO[bytes], preserve_escapes: bool) -> Any:
    builder = ObjectBuilder()
    try:
        events = (
            ijson_python.basic_parse(stream, use_float=False)
            if preserve_escapes
            else ijson.basic_parse(stream, use_float=False)
        )
        for event, value in strict_json_events(events):
            builder.event(event, value)
    except JSONError, ValueError, ArithmeticError:
        raise ValueError("Invalid JSON in restore journal") from None
    return getattr(builder, "value", None)


def remove_restore_staging(path: Path) -> None:
    """Discard the unpublished generation of an exclusively owned file."""
    path.with_name(path.name + RESTORE_STAGING_SUFFIX).unlink(missing_ok=True)


def require_supported_store_version(store: Store[dict[str, Any]]) -> None:
    """Protect newer generations when a journal bypasses ordinary Store loads."""
    try:
        with Path(store.path).open("rb") as stream:
            version = next(ijson.items(stream, "version"), None)
    except FileNotFoundError, JSONError:
        return
    supported = getattr(store, "_max_readable_version", store.version)
    if type(version) is int and version > supported:
        raise UnsupportedStorageVersionError(store.key, version, supported)


def write_verified_store(
    store: Store[dict[str, Any]],
    data: dict[str, Any],
    *,
    max_bytes: int,
    journal_budget: JournalInputBudget | None = None,
) -> None:
    """Write the native Store envelope incrementally and verify it from disk."""
    if store._read_only or store._load_empty:
        raise OSError("Restore storage is read-only")
    require_supported_store_version(store)
    _check_json_round_trip(data)
    payload = {
        "version": store.version,
        "minor_version": store.minor_version,
        "key": store.key,
        "data": data,
    }
    path = Path(store.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    encoder = json.JSONEncoder(
        ensure_ascii=False, allow_nan=False, separators=(",", ":")
    )
    digest = hashlib.sha256()
    remaining = max_bytes
    temporary = path.with_name(path.name + RESTORE_STAGING_SUFFIX)
    remove_restore_staging(path)
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            for text in encoder.iterencode(payload):
                chunk = text.encode("utf-8")
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError(
                        "Restore data exceeds the private storage safety limit"
                    )
                if journal_budget is not None:
                    journal_budget.feed(chunk)
                file.write(chunk)
                digest.update(chunk)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            descriptor = os.open(
                path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        with path.open("rb") as saved:
            if hashlib.file_digest(saved, "sha256").digest() != digest.digest():
                raise OSError("Restore storage could not be verified")
    finally:
        remove_restore_staging(path)
