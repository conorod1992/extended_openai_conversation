"""Bounded chunked transport for complete per-agent full backups."""

from __future__ import annotations

import asyncio
import base64
import binascii
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, field, is_dataclass
from datetime import datetime
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import stat
import struct
import tempfile
import time
from traceback import clear_frames
from typing import IO, Any, cast
from uuid import uuid4
import zipfile
import zlib

import ijson
from ijson.backends import python as ijson_python
from ijson.common import JSONError, ObjectBuilder
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import backup, transfer
from .agent_maintenance import get_agent_maintenance_gate
from .backup_input import (
    BackupInputLimit,
    JSONInputBudget,
    bounded_legacy_json_text,
    check_json_structure,
)
from .bounded_json import JSONBudgetExceeded, check_redaction_budget, iter_bounded_json
from .const import CONF_CUSTOM_HTTP_HEADERS, DOMAIN
from .ha_schema import websocket_command as ha_websocket_command
from .operation_settlement import async_settle_owned_operation, async_wait_owned_cleanup
from .private_backup import is_private_document
from .restore_references import CONFIRM_DESTINATION_REFERENCES
from .strict_json import (
    finite_json_loads,
    has_surrogate,
    strict_json_events,
    unique_json_object,
)

WS_BACKUP_TRANSFER = f"{DOMAIN}/management/backup_transfer"
ARCHIVE_FORMAT = "extended_openai_conversation_backup_archive"
ARCHIVE_VERSION = 1
PAYLOAD_NAME = "backup.json"
MANIFEST_NAME = "manifest.json"
BACKUP_CHUNK_BYTES = 512 * 1024
MAX_BACKUP_ARCHIVE_BYTES = 160 * 1024 * 1024
MAX_BACKUP_UNCOMPRESSED_BYTES = backup.MAX_BACKUP_BYTES
# Historical plain JSON uses the whole-document stdlib decoder. Reserve the
# larger payload budget for the streaming ZIP loader.
MAX_LEGACY_JSON_IMPORT_BYTES = 128 * 1024 * 1024
MAX_BACKUP_ARCHIVE_MEMBERS = 2
# A central-directory entry can have three variable-size 16-bit fields.
_CENTRAL_DIRECTORY_HEADER = struct.Struct("<4s24xHHH12x")
_MAX_CENTRAL_DIRECTORY_BYTES = MAX_BACKUP_ARCHIVE_MEMBERS * (
    _CENTRAL_DIRECTORY_HEADER.size + 3 * 65535
)
MAX_MANIFEST_BYTES = 64 * 1024
MAX_TRANSFER_SESSIONS = 4
MAX_TRANSFER_TEMP_BYTES = 512 * 1024 * 1024
TRANSFER_TTL_SECONDS = 15 * 60
IMPORT_INSPECTION_TIMEOUT_SECONDS = 60
_MAX_BASE64_CHUNK_CHARS = 4 * math.ceil(BACKUP_CHUNK_BYTES / 3) + 4


class _InspectionPending(backup.BackupError):
    """The same upload can be inspected again when its work is ready."""


_EXPORTS_KEY = f"{DOMAIN}.backup_transfer_exports"
_IMPORTS_KEY = f"{DOMAIN}.backup_transfer_imports"
_REGISTRY_LOCK_KEY = f"{DOMAIN}.backup_transfer_registry_lock"
_START_LOCK_KEY = f"{DOMAIN}.backup_transfer_start_lock"
_WS_SETUP_KEY = f"{DOMAIN}.backup_transfer_ws_setup"
_EXPIRY_CANCEL_KEY = f"{DOMAIN}.backup_transfer_expiry_cancel"
_LATEST_PREVIEW_KEY = f"{DOMAIN}.backup_transfer_latest_previews"
_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_PENDING_KEY = f"{DOMAIN}.backup_transfer_cleanup_pending"
_PENDING_SCANS_KEY = f"{DOMAIN}.backup_transfer_scans_pending"
_SHUTDOWN_KEY = f"{DOMAIN}.backup_transfer_shutdown"
_LOGGER = logging.getLogger(__name__)


@dataclass
class PendingDeletion:
    """Retired files remain quota-accounted and unusable until removed."""

    size: int
    attempts: int = 0
    retry_at: float = 0
    reader: asyncio.Task[Any] | None = None


def _pending(hass: HomeAssistant) -> dict[str, PendingDeletion]:
    return cast(dict[str, PendingDeletion], hass.data.setdefault(_PENDING_KEY, {}))


def _pending_scans(hass: HomeAssistant) -> dict[str, PendingDeletion]:
    return cast(
        dict[str, PendingDeletion], hass.data.setdefault(_PENDING_SCANS_KEY, {})
    )


def _retire(hass: HomeAssistant, session: ExportSession | ImportSession) -> None:
    size = session.expected_size if isinstance(session, ImportSession) else session.size
    pending = _pending(hass).setdefault(session.path, PendingDeletion(size))
    if isinstance(session, ImportSession) and session.preparation is not None:
        pending.reader = session.preparation


@dataclass(slots=True)
class ExportSession:
    """One bounded server-side archive awaiting browser download."""

    session_id: str
    entry_id: str
    subentry_id: str
    path: str
    filename: str
    size: int
    sha256: str
    expires_at: float
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass(slots=True)
class ImportSession:
    """One ordered browser upload held in a private temporary file."""

    session_id: str
    entry_id: str
    subentry_id: str
    path: str
    filename: str
    expected_size: int
    kind: str
    expires_at: float
    received: int = 0
    next_index: int = 0
    preview_token: str | None = None
    preview_revision: str | None = None
    preview_sections: tuple[str, ...] | None = None
    preview_user_scope_mappings: tuple[tuple[str, str], ...] | None = None
    preview_archive_retention_at: datetime | None = None
    preview_provider_data: dict[str, Any] | None = None
    preview_restore_provider: bool = False
    preview_requires_retention_confirmation: bool = False
    preview_destination_reference_revision: str | None = None
    preview_requires_reference_acknowledgement: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inspection_tasks: set[asyncio.Task[Any]] = field(default_factory=set, repr=False)
    inspection: asyncio.Task[dict[str, Any]] | None = field(default=None, repr=False)
    inspection_data: dict[str, Any] | None = field(default=None, repr=False)
    preparation: asyncio.Task[transfer.PreparedTransfer] | None = field(
        default=None, repr=False
    )
    preparation_key: tuple[tuple[str, ...] | None, bool] | None = None


def _exports(hass: HomeAssistant) -> dict[str, ExportSession]:
    return cast(dict[str, ExportSession], hass.data.setdefault(_EXPORTS_KEY, {}))


def _imports(hass: HomeAssistant) -> dict[str, ImportSession]:
    return cast(dict[str, ImportSession], hass.data.setdefault(_IMPORTS_KEY, {}))


def _latest_previews(hass: HomeAssistant) -> dict[tuple[str, str], tuple[str, str]]:
    return cast(
        dict[tuple[str, str], tuple[str, str]],
        hass.data.setdefault(_LATEST_PREVIEW_KEY, {}),
    )


def _snapshot_revision(
    value: backup.PreparedRestore,
    sections: tuple[str, ...] | frozenset[str] | None = None,
    provider_data: dict[str, Any] | None = None,
) -> str:
    """Hash selected destination data and conservative review dependencies off-loop."""
    selected = set(transfer.SECTION_ORDER if sections is None else sections)
    # Keep the destination setup and provider in the private preview revision.
    # Hash Request Rules when setup validation depends on them.
    snapshot = {
        "title": value.title,
        "config": value.config,
        "provider": provider_data,
    }
    if "request_rules" in transfer._restore_snapshot_sections(selected):
        snapshot["request_rules"] = value.request_rules
    category_fields = {
        transfer.SECTION_PERSISTENT_MEMORY: ("memories",),
        transfer.SECTION_TEMPORARY_MEMORY: ("temporary_memories",),
        transfer.SECTION_KNOWLEDGE: ("knowledge",),
        transfer.SECTION_CONVERSATION_ARCHIVE: (
            "archive_sessions",
            "archive_turns",
            "archive_active",
        ),
        transfer.SECTION_USAGE: (
            "usage_totals",
            "usage_daily",
            "usage_requests",
            "usage_runs",
        ),
        transfer.SECTION_GUEST_MODE: ("guest_mode_schedule",),
    }
    for section, names in category_fields.items():
        if (
            section == transfer.SECTION_USAGE
            and section in selected
            and value.usage_revision is not None
        ):
            snapshot["usage_revision"] = value.usage_revision
        elif section in selected:
            snapshot.update((name, getattr(value, name)) for name in names)
    encoder = json.JSONEncoder(
        sort_keys=True,
        default=lambda item: (
            asdict(item)
            if is_dataclass(item) and not isinstance(item, type)
            else str(item)
        ),
        separators=(",", ":"),
    )
    digest = hashlib.sha256()
    for fragment in encoder.iterencode(snapshot):
        digest.update(fragment.encode("utf-8"))
    return digest.hexdigest()


def _forget_preview(hass: HomeAssistant, session: ImportSession) -> None:
    key = (session.entry_id, session.subentry_id)
    current = _latest_previews(hass).get(key)
    if current is not None and current[0] == session.session_id:
        _latest_previews(hass).pop(key, None)


def _registry_lock(hass: HomeAssistant) -> asyncio.Lock:
    return cast(asyncio.Lock, hass.data.setdefault(_REGISTRY_LOCK_KEY, asyncio.Lock()))


def _start_lock(hass: HomeAssistant) -> asyncio.Lock:
    """Serialize transfer starts so unregistered temp files are quota-accounted."""
    return cast(asyncio.Lock, hass.data.setdefault(_START_LOCK_KEY, asyncio.Lock()))


def _remove_file(path: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(path)


async def _async_finish_cancelled_worker[T](task: asyncio.Future[T]) -> T:
    """Recover a settled worker outcome inside an existing cancellation handler."""
    # The caller already owns the original cancellation and its resource-specific
    # reconciliation. Later cancellations must not cancel this executor wrapper
    # while its native thread can still allocate, append or remove a staged file.
    with suppress(BaseException):
        await async_settle_owned_operation(task)
    return task.result()


async def _async_remove_path(hass: HomeAssistant, path: str) -> None:
    """Finish deleting a private temp file before propagating caller cancellation."""
    pending = _pending(hass).setdefault(
        path, PendingDeletion(MAX_BACKUP_UNCOMPRESSED_BYTES)
    )
    task = asyncio.ensure_future(hass.async_add_executor_job(_remove_file, path))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await _async_finish_cancelled_worker(task)
        except BaseException:
            pending.attempts += 1
            pending.retry_at = time.monotonic() + min(
                300, 5 * 2 ** min(pending.attempts, 6)
            )
        else:
            _pending(hass).pop(path, None)
        _schedule_expiry(hass)
        raise
    except OSError:
        pending.attempts += 1
        pending.retry_at = time.monotonic() + min(
            300, 5 * 2 ** min(pending.attempts, 6)
        )
        _schedule_expiry(hass)
        raise
    else:
        _pending(hass).pop(path, None)


async def _async_delete_session_file(
    hass: HomeAssistant, session: ExportSession | ImportSession
) -> None:
    _retire(hass, session)
    if isinstance(session, ImportSession):
        # Cancel preview planning before waiting for its lease. Preparation
        # owns its native readers separately and must settle before unlinking.
        for task in tuple(session.inspection_tasks):
            task.cancel()
    async with session.lock:
        pending = _pending(hass).get(session.path)
        cancellation = None
        if pending is not None and pending.reader is not None:
            # A native reader cannot be cancelled by cancelling its asyncio wrapper.
            # Retain the staging file and its quota until preparation settles.
            cancellation = await async_wait_owned_cleanup(pending.reader)
        await _async_remove_path(hass, session.path)
        if cancellation is not None:
            raise cancellation


async def _async_delete_sessions(
    hass: HomeAssistant, sessions: list[ExportSession | ImportSession]
) -> None:
    """Delete every detached session even if cleanup itself is cancelled."""
    cancellation: asyncio.CancelledError | None = None
    failure: OSError | None = None
    for session in sessions:
        _retire(hass, session)
    for session in sessions:
        try:
            await _async_delete_session_file(hass, session)
        except asyncio.CancelledError as err:
            if cancellation is None:
                cancellation = err
        except OSError as err:
            failure = failure or err
    if cancellation is not None:
        raise cancellation
    if failure is not None:
        raise failure


def _schedule_expiry(hass: HomeAssistant) -> None:
    """Maintain one cancellable deadline for the bounded transfer registry."""
    if cancel := hass.data.pop(_EXPIRY_CANCEL_KEY, None):
        cancel()
    sessions: list[ExportSession | ImportSession] = [
        *_exports(hass).values(),
        *_imports(hass).values(),
    ]
    deadlines = [session.expires_at for session in sessions]
    deadlines.extend(
        item.retry_at
        for item in [*_pending(hass).values(), *_pending_scans(hass).values()]
        if item.attempts < 5 and (item.reader is None or item.reader.done())
    )
    if not deadlines:
        return
    delay = max(0, min(deadlines) - time.monotonic())

    async def expire(_now: Any) -> None:
        hass.data.pop(_EXPIRY_CANCEL_KEY, None)
        try:
            await _async_cleanup_expired(hass)
        except OSError:
            _LOGGER.warning(
                "Private backup cleanup is pending; ownership and accounting are retained"
            )

    hass.data[_EXPIRY_CANCEL_KEY] = async_call_later(hass, delay, expire)


async def async_remove_agent_transfers(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> None:
    """Erase staged private files for a permanently deleted assistant."""
    removed: list[ExportSession | ImportSession] = []
    async with _registry_lock(hass):
        sessions: list[ExportSession | ImportSession] = [
            *_exports(hass).values(),
            *_imports(hass).values(),
        ]
        for session in sessions:
            if (session.entry_id, session.subentry_id) == (entry_id, subentry_id):
                if isinstance(session, ImportSession):
                    _imports(hass).pop(session.session_id)
                    _forget_preview(hass, session)
                else:
                    _exports(hass).pop(session.session_id)
                removed.append(session)
        _schedule_expiry(hass)
    await _async_delete_sessions(hass, removed)


async def _async_cleanup_expired(hass: HomeAssistant) -> None:
    """Discard abandoned transfer files without a perpetual cleanup task."""
    now = time.monotonic()
    for directory, item in tuple(_pending_scans(hass).items()):
        if item.retry_at <= now:
            await _async_own_unregistered_files(hass, Path(directory))
    for path, item in tuple(_pending(hass).items()):
        if item.retry_at <= now and (item.reader is None or item.reader.done()):
            try:
                await _async_remove_path(hass, path)
            except OSError:
                _LOGGER.warning("Private backup cleanup remains pending")
    expired: list[ExportSession | ImportSession] = []
    async with _registry_lock(hass):
        exports = _exports(hass)
        for export_session_id, export_session in tuple(exports.items()):
            if export_session.expires_at <= now:
                expired.append(export_session)
                exports.pop(export_session_id, None)
        imports = _imports(hass)
        for import_session_id, import_session in tuple(imports.items()):
            if import_session.expires_at <= now:
                expired.append(import_session)
                imports.pop(import_session_id, None)
                _forget_preview(hass, import_session)
    _schedule_expiry(hass)
    await _async_delete_sessions(hass, expired)


def _all_sessions(hass: HomeAssistant) -> list[ExportSession | ImportSession]:
    return [*_exports(hass).values(), *_imports(hass).values()]


def _temporary_bytes(hass: HomeAssistant) -> int:
    sizes = {path: item.size for path, item in _pending(hass).items()}
    for session in _all_sessions(hass):
        size = (
            session.expected_size
            if isinstance(session, ImportSession)
            else session.size
        )
        sizes[session.path] = max(size, sizes.get(session.path, 0))
    return sum(sizes.values()) + sum(
        item.size for item in _pending_scans(hass).values()
    )


def _ensure_session_capacity(hass: HomeAssistant, requested_bytes: int = 0) -> None:
    if hass.data.get(_SHUTDOWN_KEY):
        raise backup.BackupError("Backup transfers are shutting down")
    session_count = len(
        set(_pending(hass)) | {session.path for session in _all_sessions(hass)}
    )
    if session_count >= MAX_TRANSFER_SESSIONS:
        raise backup.BackupError(
            "Too many full backup transfers are already pending; finish or cancel one first"
        )
    if (
        requested_bytes < 0
        or _temporary_bytes(hass) + requested_bytes > MAX_TRANSFER_TEMP_BYTES
    ):
        raise backup.BackupError(
            "Full backup transfers would exceed the temporary storage quota"
        )


def _resolve_agent(
    hass: HomeAssistant, entry_id: str, subentry_id: str
) -> tuple[Any, Any]:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise backup.BackupError("Integration entry not found")
    subentry = entry.subentries.get(subentry_id)
    if subentry is None or subentry.subentry_type != "conversation":
        raise backup.BackupError("Conversation agent not found")
    return entry, subentry


def _redacted_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    if is_private_document(snapshot):
        return backup._encode_private_export(snapshot)
    if snapshot.get("format") == transfer.TRANSFER_FORMAT:
        return transfer.redact_transfer_document(snapshot)
    return {
        **snapshot,
        "agent": {
            **snapshot["agent"],
            "config": backup._safe_configuration(snapshot["agent"]["config"]),
        },
        "request_rules": backup._safe_configuration(snapshot["request_rules"]),
    }


def _safe_export_filename(document: dict[str, Any]) -> str:
    title = str(document["agent"]["title"])
    safe_title = re.sub(r"[^a-z0-9]+", "-", title.casefold()).strip("-")
    date = str(document["created_at"])[:10]
    label = (
        "custom-backup"
        if document.get("format") == transfer.TRANSFER_FORMAT
        else "full-backup"
    )
    return f"{safe_title or 'conversation-agent'}-{label}-{date}.zip"


def _file_checksums(path: str) -> tuple[str, int]:
    digest = hashlib.sha256()
    checksum = 0
    with open(path, "rb") as file_handle:
        while chunk := file_handle.read(1024 * 1024):
            digest.update(chunk)
            checksum = zlib.crc32(chunk, checksum)
    return digest.hexdigest(), checksum


class _BoundedArchiveFile(io.BufferedRandom):
    """Reject a ZIP write before it can exceed the reserved staging budget."""

    def write(self, data: Any) -> int:
        # ZipFile seeks back to rewrite local headers. Bound the resulting end
        # position rather than cumulative writes, including the central directory.
        if self.tell() + len(data) > MAX_BACKUP_ARCHIVE_BYTES:
            raise backup.BackupError("This backup exceeds the compressed safety limit")
        return super().write(data)


def _build_archive_file(
    snapshot: dict[str, Any], staging_dir: str | None = None
) -> dict[str, Any]:
    """Serialize and compress one detached snapshot with explicit byte ceilings."""
    try:
        check_redaction_budget(snapshot, MAX_BACKUP_UNCOMPRESSED_BYTES)
    except JSONBudgetExceeded as err:
        raise backup.BackupError(
            "This backup exceeds the uncompressed safety limit"
        ) from err
    document = _redacted_document(snapshot)
    backup._validate_export_wire(document)
    if not is_private_document(snapshot):
        transfer._validate_transfer_configuration_unicode(document)
    fd, path = tempfile.mkstemp(
        prefix="extended-openai-backup-", suffix=".zip", dir=staging_dir
    )
    os.close(fd)
    try:
        payload_hash = hashlib.sha256()
        payload_bytes = 0
        budget = JSONInputBudget()
        with _BoundedArchiveFile(io.FileIO(path, "w+")) as archive_file:
            with zipfile.ZipFile(
                archive_file,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
                allowZip64=True,
            ) as archive:
                with archive.open(PAYLOAD_NAME, "w", force_zip64=True) as payload:
                    for encoded in iter_bounded_json(
                        document, MAX_BACKUP_UNCOMPRESSED_BYTES
                    ):
                        budget.feed(encoded)
                        payload_bytes += len(encoded)
                        payload_hash.update(encoded)
                        payload.write(encoded)
                manifest = {
                    "format": ARCHIVE_FORMAT,
                    "version": ARCHIVE_VERSION,
                    "payload": PAYLOAD_NAME,
                    "payload_bytes": payload_bytes,
                    "payload_sha256": payload_hash.hexdigest(),
                }
                archive.writestr(
                    MANIFEST_NAME,
                    json.dumps(manifest, ensure_ascii=True, separators=(",", ":")),
                    compress_type=zipfile.ZIP_STORED,
                )
            archive_file.flush()
            size = archive_file.tell()
        if size > MAX_BACKUP_ARCHIVE_BYTES:
            raise backup.BackupError("This backup exceeds the compressed safety limit")
        sha256, crc32 = _file_checksums(path)
        return {
            "path": path,
            "filename": _safe_export_filename(document),
            "size": size,
            "sha256": sha256,
            "crc32": crc32,
            "uncompressed_size": payload_bytes,
        }
    except JSONBudgetExceeded as err:
        _remove_file(path)
        raise backup.BackupError(
            "This backup exceeds the uncompressed safety limit"
        ) from err
    except BackupInputLimit as err:
        _remove_file(path)
        raise backup.BackupError(str(err)) from None
    except BaseException:
        _remove_file(path)
        raise


async def _async_build_archive_file(
    hass: HomeAssistant, snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Finish executor work before propagating cancellation so no file is orphaned."""
    from .transfer_staging import async_get_transfer_staging

    directory = await async_get_transfer_staging(hass)
    task = asyncio.ensure_future(
        hass.async_add_executor_job(_build_archive_file, snapshot, str(directory))
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            result = await _async_finish_cancelled_worker(task)
        except BaseException:
            await _async_own_unregistered_files(hass, directory)
        else:
            with suppress(asyncio.CancelledError):
                await _async_remove_path(hass, result["path"])
        raise
    except BaseException:
        await _async_own_unregistered_files(hass, directory)
        raise


def _read_file_chunk_base64(path: str, offset: int, length: int) -> str:
    with open(path, "rb") as file_handle:
        file_handle.seek(offset)
        data = file_handle.read(length)
    if len(data) != length:
        raise backup.BackupError("The staged backup archive is incomplete")
    return base64.b64encode(data).decode("ascii")


def _create_upload_file(staging_dir: str | None = None) -> str:
    fd, path = tempfile.mkstemp(
        prefix="extended-openai-backup-upload-", dir=staging_dir
    )
    os.close(fd)
    return path


async def _async_create_upload_file(hass: HomeAssistant) -> str:
    """Never orphan a newly-created upload file when the request is cancelled."""
    from .transfer_staging import async_get_transfer_staging

    directory = await async_get_transfer_staging(hass)
    task = asyncio.ensure_future(
        hass.async_add_executor_job(_create_upload_file, str(directory))
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            path = await _async_finish_cancelled_worker(task)
        except BaseException:
            await _async_own_unregistered_files(hass, directory)
        else:
            with suppress(asyncio.CancelledError):
                await _async_remove_path(hass, path)
        raise
    except BaseException:
        await _async_own_unregistered_files(hass, directory)
        raise


async def _async_own_unregistered_files(hass: HomeAssistant, directory: Path) -> None:
    """Recover allocations whose worker failed before returning their identity."""

    def scan() -> dict[str, int]:
        return {
            str(path): path.stat().st_size
            for path in directory.iterdir()
            if path.name.startswith("extended-openai-backup-")
            and not path.is_symlink()
            and path.is_file()
        }

    try:
        files = await hass.async_add_executor_job(scan)
    except Exception:
        # The staging owner still owns this directory for shutdown/restart
        # reconciliation. A second filesystem failure must not replace the
        # original operation failure or cancellation.
        item = _pending_scans(hass).setdefault(
            str(directory), PendingDeletion(MAX_TRANSFER_TEMP_BYTES)
        )
        item.attempts += 1
        item.retry_at = time.monotonic() + min(300, 5 * 2 ** min(item.attempts, 6))
        _LOGGER.exception(
            "Unable to enumerate unregistered private transfers; staging-owner cleanup is still required"
        )
        _schedule_expiry(hass)
        return
    _pending_scans(hass).pop(str(directory), None)
    active = {session.path for session in _all_sessions(hass)}
    for path, size in files.items():
        if path not in active:
            _pending(hass).setdefault(path, PendingDeletion(size))
    _schedule_expiry(hass)


def _decode_append_file(path: str, encoded: str, expected_length: int) -> int:
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as err:
        raise backup.BackupError(
            "The uploaded backup chunk is not valid base64"
        ) from err
    if len(data) != expected_length:
        raise backup.BackupError("The uploaded backup chunk has an unexpected length")
    with open(path, "ab") as file_handle:
        file_handle.write(data)
        file_handle.flush()
    return len(data)


async def _async_append_file(
    hass: HomeAssistant, path: str, encoded: str, expected_length: int
) -> int:
    task = asyncio.ensure_future(
        hass.async_add_executor_job(_decode_append_file, path, encoded, expected_length)
    )
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with suppress(BaseException):
            await _async_finish_cancelled_worker(task)
        raise


def _member_is_safe(info: zipfile.ZipInfo) -> bool:
    name = info.filename
    path = PurePosixPath(name)
    mode = info.external_attr >> 16
    return bool(
        name
        and "\\" not in name
        and "\x00" not in name
        and not path.is_absolute()
        and ".." not in path.parts
        and not info.is_dir()
        and not stat.S_ISLNK(mode)
        and not info.flag_bits & 0x1
    )


def _read_archive_member_bounded(
    archive: zipfile.ZipFile,
    name: str,
    limit: int,
    overflow_message: str,
    corruption_message: str,
) -> bytes:
    """Read one member while enforcing the actual decompressed byte count."""
    data = bytearray()
    try:
        with archive.open(name, "r") as member:
            while True:
                chunk = member.read(min(1024 * 1024, limit + 1 - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > limit:
                    raise backup.BackupError(overflow_message)
    except backup.BackupError:
        raise
    except (RuntimeError, zipfile.BadZipFile, OSError, EOFError, zlib.error) as err:
        raise backup.BackupError(corruption_message) from err
    return bytes(data)


class _ArchivePayloadReader:
    """Track the actual decompressed length and hash as the parser reads."""

    def __init__(self, member: IO[bytes]) -> None:
        self.member = member
        self.length = 0
        self.digest = hashlib.sha256()
        self._tail = b""
        self.has_surrogate_escape = False
        self._budget = JSONInputBudget()

    def read(self, size: int) -> bytes:
        chunk = self.member.read(
            min(size, MAX_BACKUP_UNCOMPRESSED_BYTES + 1 - self.length)
        )
        self.length += len(chunk)
        if self.length > MAX_BACKUP_UNCOMPRESSED_BYTES:
            raise backup.BackupError(
                "The backup archive exceeds the uncompressed safety limit"
            )
        try:
            self._budget.feed(chunk)
        except BackupInputLimit as err:
            # Stop on admission failure before the native parser sees this chunk.
            raise backup.BackupError(str(err)) from None
        self.digest.update(chunk)
        if not self.has_surrogate_escape and chunk:
            self.has_surrogate_escape = bool(
                _SURROGATE_ESCAPE.search(chunk)
                or _SURROGATE_ESCAPE.search(self._tail + chunk[:5])
            )
            self._tail = (self._tail + chunk)[-5:] if len(chunk) < 5 else chunk[-5:]
        return chunk


_SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")


def _validate_archive_surrogate_escapes(archive: zipfile.ZipFile) -> None:
    # Some YAJL versions replace malformed escapes before returning a string.
    # Use the preserving streaming decoder only when escape tokens may occur.
    try:
        with archive.open(PAYLOAD_NAME) as member:
            for event, value in ijson_python.basic_parse(member, use_float=False):
                if event in {"map_key", "string"} and has_surrogate(value):
                    raise ValueError("Malformed Unicode")
    except (
        JSONError,
        UnicodeError,
        ValueError,
        RuntimeError,
        zipfile.BadZipFile,
        OSError,
        EOFError,
        zlib.error,
    ):
        raise backup.BackupError(
            "The backup archive payload is not valid JSON"
        ) from None


def _load_archive_payload(
    archive: zipfile.ZipFile, expected_bytes: int, expected_hash: str
) -> Any:
    """Build the decoded tree without retaining the full raw or decoded JSON."""
    invalid = False
    builder = ObjectBuilder()
    try:
        with archive.open(PAYLOAD_NAME) as member:
            reader = _ArchivePayloadReader(member)
            try:
                events = ijson.basic_parse(reader, use_float=False)
                for event, value in strict_json_events(events):
                    builder.event(event, value)
            except JSONError, ValueError, ArithmeticError:
                invalid = True
                # Finish checking the wire even if a malformed token stopped parsing.
                while reader.read(64 * 1024):
                    pass
    except backup.BackupError:
        raise
    except (RuntimeError, zipfile.BadZipFile, OSError, EOFError, zlib.error) as err:
        raise backup.BackupError("The backup archive payload is corrupted") from err
    if reader.length != expected_bytes:
        raise backup.BackupError("The backup archive payload is incomplete")
    if reader.digest.hexdigest() != expected_hash:
        raise backup.BackupError("The backup archive payload checksum does not match")
    if invalid:
        # Parser diagnostics can include the private source text.
        raise backup.BackupError("The backup archive payload is not valid JSON")
    if reader.has_surrogate_escape:
        _validate_archive_surrogate_escapes(archive)
    return builder.value


def _preflight_archive_index(file_handle: IO[bytes]) -> None:
    """Check the byte span and actual entries before ZipFile builds its inventory."""
    # Reuse CPython's bounded end-record reader so ZIP64 and prepended-data
    # offsets match the subsequent ZipFile read on this same open file.
    zip_records: Any = zipfile  # The stdlib's private index API is not typed.
    end_record = zip_records._EndRecData(file_handle)
    if end_record is None:
        raise zipfile.BadZipFile("Missing end of central directory")
    size = end_record[zip_records._ECD_SIZE]
    directory_end = end_record[zip_records._ECD_LOCATION]
    if not 0 <= size <= min(directory_end, _MAX_CENTRAL_DIRECTORY_BYTES):
        raise backup.BackupError(
            "The backup archive central directory exceeds its safety limit"
        )
    if (
        end_record[zip_records._ECD_ENTRIES_TOTAL] != MAX_BACKUP_ARCHIVE_MEMBERS
        or end_record[zip_records._ECD_ENTRIES_THIS_DISK] != MAX_BACKUP_ARCHIVE_MEMBERS
    ):
        raise backup.BackupError("The backup archive contains unexpected files")

    position = directory_end - size
    for _ in range(MAX_BACKUP_ARCHIVE_MEMBERS):
        if directory_end - position < _CENTRAL_DIRECTORY_HEADER.size:
            raise zipfile.BadZipFile("Truncated central directory")
        file_handle.seek(position)
        signature, filename_bytes, extra_bytes, comment_bytes = (
            _CENTRAL_DIRECTORY_HEADER.unpack(
                file_handle.read(_CENTRAL_DIRECTORY_HEADER.size)
            )
        )
        if signature != b"PK\x01\x02":
            raise zipfile.BadZipFile("Invalid central directory")
        position += (
            _CENTRAL_DIRECTORY_HEADER.size
            + filename_bytes
            + extra_bytes
            + comment_bytes
        )
    if position != directory_end:
        raise backup.BackupError("The backup archive contains unexpected files")


def _load_archive_document(path: str) -> dict[str, Any]:
    try:
        size = os.path.getsize(path)
    except OSError as err:
        raise backup.BackupError("The staged backup archive is unavailable") from err
    if size > MAX_BACKUP_ARCHIVE_BYTES:
        raise backup.BackupError("The compressed backup exceeds the safety limit")
    try:
        with open(path, "rb") as file_handle:
            if os.fstat(file_handle.fileno()).st_size > MAX_BACKUP_ARCHIVE_BYTES:
                raise backup.BackupError(
                    "The compressed backup exceeds the safety limit"
                )
            _preflight_archive_index(file_handle)
            with zipfile.ZipFile(file_handle, "r") as archive:
                return _load_open_archive_document(archive)
    except (
        zipfile.BadZipFile,
        OSError,
        struct.error,
        UnicodeError,
        NotImplementedError,
    ) as err:
        raise backup.BackupError(
            "The backup archive is incomplete or corrupted"
        ) from err


def _load_open_archive_document(archive: zipfile.ZipFile) -> dict[str, Any]:
    """Validate the admitted archive's exact member schema and payload."""
    members = archive.infolist()
    if len(members) != MAX_BACKUP_ARCHIVE_MEMBERS:
        raise backup.BackupError("The backup archive contains unexpected files")
    names = [item.filename for item in members]
    if len(set(names)) != len(names) or set(names) != {PAYLOAD_NAME, MANIFEST_NAME}:
        raise backup.BackupError("The backup archive contains unexpected files")
    if any(not _member_is_safe(item) for item in members):
        raise backup.BackupError("The backup archive contains an unsafe file entry")
    if any(
        item.compress_type not in {zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED}
        for item in members
    ):
        raise backup.BackupError("The backup archive uses unsupported compression")
    manifest_info = archive.getinfo(MANIFEST_NAME)
    payload_info = archive.getinfo(PAYLOAD_NAME)
    if manifest_info.file_size > MAX_MANIFEST_BYTES:
        raise backup.BackupError("The backup archive manifest is too large")
    if payload_info.file_size > MAX_BACKUP_UNCOMPRESSED_BYTES:
        raise backup.BackupError(
            "The backup archive exceeds the uncompressed safety limit"
        )
    total_uncompressed = sum(item.file_size for item in members)
    if total_uncompressed > MAX_BACKUP_UNCOMPRESSED_BYTES + MAX_MANIFEST_BYTES:
        raise backup.BackupError(
            "The backup archive exceeds the uncompressed safety limit"
        )
    manifest_payload = _read_archive_member_bounded(
        archive,
        MANIFEST_NAME,
        MAX_MANIFEST_BYTES,
        "The backup archive manifest is too large",
        "The backup archive manifest is corrupted",
    )
    try:
        check_json_structure(manifest_payload)
        manifest = json.loads(manifest_payload, object_pairs_hook=unique_json_object)
    except ValueError, RecursionError:
        raise backup.BackupError("The backup archive manifest is invalid") from None
    if not isinstance(manifest, dict) or set(manifest) != {
        "format",
        "version",
        "payload",
        "payload_bytes",
        "payload_sha256",
    }:
        raise backup.BackupError("The backup archive manifest is invalid")
    backup._validate_import_unicode(manifest)
    payload_bytes = manifest.get("payload_bytes")
    payload_sha256 = manifest.get("payload_sha256")
    manifest_version = manifest.get("version")
    if (
        manifest.get("format") != ARCHIVE_FORMAT
        or type(manifest_version) is not int
        or manifest_version != ARCHIVE_VERSION
        or manifest.get("payload") != PAYLOAD_NAME
        or isinstance(payload_bytes, bool)
        or not isinstance(payload_bytes, int)
        or payload_bytes < 1
        or payload_bytes > MAX_BACKUP_UNCOMPRESSED_BYTES
        or payload_info.file_size != payload_bytes
        or not isinstance(payload_sha256, str)
        or _HEX_SHA256.fullmatch(payload_sha256) is None
    ):
        raise backup.BackupError("The backup archive manifest is invalid")
    document = _load_archive_payload(archive, payload_bytes, payload_sha256)
    if not isinstance(document, dict):
        raise backup.BackupError("The backup archive payload is invalid")
    return document


def _load_legacy_json_document(path: str) -> dict[str, Any]:
    try:
        size = os.path.getsize(path)
        if size > MAX_LEGACY_JSON_IMPORT_BYTES:
            raise backup.BackupError(
                "The JSON backup exceeds the uncompressed safety limit"
            )
        with open(path, "rb") as file_handle:
            payload = file_handle.read(MAX_LEGACY_JSON_IMPORT_BYTES + 1)
    except backup.BackupError:
        raise
    except OSError as err:
        raise backup.BackupError("The staged JSON backup is unavailable") from err
    if len(payload) > MAX_LEGACY_JSON_IMPORT_BYTES:
        raise backup.BackupError(
            "The JSON backup exceeds the uncompressed safety limit"
        )
    try:
        text = bounded_legacy_json_text(payload, MAX_LEGACY_JSON_IMPORT_BYTES)
        del payload
        document = finite_json_loads(text, reject_duplicate_keys=True)
        del text
    except BackupInputLimit as err:
        raise backup.BackupError(str(err)) from None
    except ValueError, RecursionError:
        raise backup.BackupError("The JSON backup is incomplete or corrupted") from None
    backup._validate_import_unicode(document)
    if not isinstance(document, dict):
        raise backup.BackupError(
            "This file is not an Extended OpenAI Conversation backup"
        )
    return document


def _load_uploaded_document(path: str, kind: str) -> dict[str, Any]:
    try:
        with open(path, "rb") as file_handle:
            signature = file_handle.read(4)
    except OSError as err:
        raise backup.BackupError("The staged backup upload is unavailable") from err
    is_zip = signature.startswith(b"PK")
    if kind == "archive" and not is_zip:
        raise backup.BackupError("The selected ZIP backup is incomplete or corrupted")
    if kind == "legacy_json" and is_zip:
        raise backup.BackupError(
            "The selected JSON backup unexpectedly contains a ZIP archive"
        )
    return _load_archive_document(path) if is_zip else _load_legacy_json_document(path)


async def _async_load_prepared_restore(
    hass: HomeAssistant,
    path: str,
    kind: str,
    target_subentry_id: str,
    *,
    sections: Any = None,
    inspect_only: bool = False,
) -> transfer.PreparedTransfer:
    """Process upload bytes and Usage off-loop; validate HA schemas on-loop."""
    document = await hass.async_add_executor_job(_load_uploaded_document, path, kind)
    # inspect_transfer ultimately validates configured Function Tools. Some Home
    # Assistant validators used by those schemas (notably cv.template) require the
    # event-loop context. The async validator isolates data-only Usage work.
    return await transfer.async_inspect_decoded_transfer(
        document, target_subentry_id, sections=sections, inspect_only=inspect_only
    )


async def _async_prepare_import(
    hass: HomeAssistant,
    session: ImportSession,
    sections: Any,
    *,
    inspect_only: bool,
    permit: backup.BackupImportPermit,
) -> transfer.PreparedTransfer:
    """Reuse one session-owned read/validation task across timed-out callers."""
    section_key = None
    if sections is not None:
        if not isinstance(sections, (list, tuple)) or not all(
            isinstance(section, str) for section in sections
        ):
            raise backup.BackupError("Restore sections must be a list of names")
        section_key = tuple(sections)
    key = (section_key, inspect_only)
    async with session.lock:
        if _imports(hass).get(session.session_id) is not session:
            raise backup.BackupError("The backup upload has expired or was cancelled")
        task = session.preparation
        if task is not None and not task.done() and key != session.preparation_key:
            raise _InspectionPending(
                "Backup validation is still pending; retry after it completes"
            )
        if task is None or key != session.preparation_key:
            task = asyncio.create_task(
                _async_load_prepared_restore(
                    hass,
                    session.path,
                    session.kind,
                    session.subentry_id,
                    sections=section_key,
                    inspect_only=inspect_only,
                )
            )

            def release(completed: asyncio.Task[transfer.PreparedTransfer]) -> None:
                # Waiters keep their task reference. A timed-out caller may
                # never return, so the session only holds work while it runs.
                if not completed.cancelled():
                    completed.exception()
                if session.preparation is completed:
                    session.preparation = None
                    session.preparation_key = None
                pending = _pending(hass).get(session.path)
                if pending is not None and pending.reader is completed:
                    pending.reader = None

            task.add_done_callback(release)
            permit.retain_until(task)
            session.preparation = task
            session.preparation_key = key
    return await asyncio.shield(task)


async def _discard_export(hass: HomeAssistant, session_id: str) -> bool:
    async with _registry_lock(hass):
        session = _exports(hass).pop(session_id, None)
        _schedule_expiry(hass)
    if session is None:
        return False
    await _async_delete_session_file(hass, session)
    return True


async def _discard_import(hass: HomeAssistant, session_id: str) -> bool:
    async with _registry_lock(hass):
        session = _imports(hass).pop(session_id, None)
        _schedule_expiry(hass)
        if session is not None:
            _forget_preview(hass, session)
    if session is None:
        return False
    await _async_delete_session_file(hass, session)
    return True


def _require_session_identity(
    session: ExportSession | ImportSession, entry_id: str, subentry_id: str
) -> None:
    if session.entry_id != entry_id or session.subentry_id != subentry_id:
        raise backup.BackupError("The backup transfer does not belong to this agent")


async def _start_export(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = data or {}
    async with _start_lock(hass):
        await _async_cleanup_expired(hass)
        # Reserve the worst-case archive footprint before doing any expensive work.
        # Serializing starts means no second unregistered temp file can bypass this
        # quota while the first archive is being built.
        async with _registry_lock(hass):
            _ensure_session_capacity(hass, MAX_BACKUP_ARCHIVE_BYTES)

        mode = data.get("mode", "full")
        if not isinstance(mode, str) or mode not in {"full", "custom"}:
            raise backup.BackupError("Export mode must be full or custom")
        gate = get_agent_maintenance_gate(hass, entry.entry_id, subentry.subentry_id)
        async with gate.exclusive():
            snapshot = (
                await backup.async_collect_backup_snapshot(hass, entry, subentry)
                if mode == "full"
                else await transfer.async_collect_transfer_snapshot(
                    hass,
                    entry,
                    subentry,
                    sections=data.get("sections"),
                )
            )
        try:
            await transfer.async_validate_export_snapshot(
                snapshot, subentry.subentry_id
            )
            result = await _async_build_archive_file(hass, snapshot)
        except backup.BackupError:
            raise
        except Exception as err:
            raise backup.BackupError(
                "The full backup archive could not be created safely"
            ) from err

        session_id = uuid4().hex
        session = ExportSession(
            session_id=session_id,
            entry_id=entry.entry_id,
            subentry_id=subentry.subentry_id,
            path=result["path"],
            filename=result["filename"],
            size=result["size"],
            sha256=result["sha256"],
            expires_at=time.monotonic() + TRANSFER_TTL_SECONDS,
        )
        try:
            async with _registry_lock(hass):
                # Existing sessions can only disappear while _start_lock is held;
                # the earlier worst-case reservation therefore remains sufficient.
                _exports(hass)[session_id] = session
                _schedule_expiry(hass)
        except BaseException:
            await _async_remove_path(hass, session.path)
            raise

    return {
        "session_id": session_id,
        "filename": session.filename,
        "mode": mode,
        "content_type": "application/zip",
        "size": session.size,
        "sha256": session.sha256,
        "crc32": result["crc32"],
        "chunk_size": BACKUP_CHUNK_BYTES,
        "chunk_count": math.ceil(session.size / BACKUP_CHUNK_BYTES),
        "uncompressed_size": result["uncompressed_size"],
    }


async def _export_chunk(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    await _async_cleanup_expired(hass)
    session_id = data.get("session_id")
    index = data.get("index")
    if not isinstance(session_id, str) or not session_id:
        raise backup.BackupError("A backup transfer session is required")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise backup.BackupError("The backup chunk index is invalid")
    session = _exports(hass).get(session_id)
    if session is None:
        raise backup.BackupError("The backup transfer has expired or does not exist")
    _require_session_identity(session, entry_id, subentry_id)
    async with session.lock:
        if _exports(hass).get(session_id) is not session:
            raise backup.BackupError("The backup transfer has expired or was cancelled")
        session.expires_at = time.monotonic() + TRANSFER_TTL_SECONDS
        _schedule_expiry(hass)
        chunk_count = math.ceil(session.size / BACKUP_CHUNK_BYTES)
        if index >= chunk_count:
            raise backup.BackupError("The backup chunk index is out of range")
        offset = index * BACKUP_CHUNK_BYTES
        length = min(BACKUP_CHUNK_BYTES, session.size - offset)
        try:
            encoded = await hass.async_add_executor_job(
                _read_file_chunk_base64, session.path, offset, length
            )
        except backup.BackupError:
            raise
        except OSError as err:
            raise backup.BackupError(
                "The staged backup archive is unavailable"
            ) from err
    return {
        "session_id": session_id,
        "index": index,
        "offset": offset,
        "data": encoded,
        "bytes": length,
        "final": index == chunk_count - 1,
    }


async def _start_import(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    filename = data.get("filename")
    size = data.get("size")
    if not isinstance(filename, str) or not filename.strip() or len(filename) > 255:
        raise backup.BackupError("The backup filename is invalid")
    if isinstance(size, bool) or not isinstance(size, int) or size < 1:
        raise backup.BackupError("The backup file size is invalid")
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.casefold()
    kind = (
        "archive"
        if suffix == ".zip"
        else "legacy_json"
        if suffix == ".json"
        else "auto"
    )
    limit = (
        MAX_LEGACY_JSON_IMPORT_BYTES
        if kind == "legacy_json"
        else MAX_BACKUP_ARCHIVE_BYTES
    )
    if size > limit:
        label = "compressed" if kind == "archive" else "uploaded"
        raise backup.BackupError(
            f"The {label} backup exceeds the {limit // (1024 * 1024)} MB safety limit"
        )
    async with _start_lock(hass):
        await _async_cleanup_expired(hass)
        async with _registry_lock(hass):
            _ensure_session_capacity(hass, size)

        try:
            path = await _async_create_upload_file(hass)
        except OSError as err:
            raise backup.BackupError(
                "A temporary backup upload file could not be created"
            ) from err

        session_id = uuid4().hex
        session = ImportSession(
            session_id=session_id,
            entry_id=entry_id,
            subentry_id=subentry_id,
            path=path,
            filename=filename,
            expected_size=size,
            kind=kind,
            expires_at=time.monotonic() + TRANSFER_TTL_SECONDS,
        )
        try:
            async with _registry_lock(hass):
                _imports(hass)[session_id] = session
                _schedule_expiry(hass)
        except BaseException:
            await _async_remove_path(hass, path)
            raise

    return {
        "session_id": session_id,
        "chunk_size": BACKUP_CHUNK_BYTES,
        "chunk_count": math.ceil(size / BACKUP_CHUNK_BYTES),
        "max_archive_bytes": MAX_BACKUP_ARCHIVE_BYTES,
        "max_uncompressed_bytes": MAX_BACKUP_UNCOMPRESSED_BYTES,
    }


async def _import_chunk(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    await _async_cleanup_expired(hass)
    session_id = data.get("session_id")
    index = data.get("index")
    encoded = data.get("data")
    if not isinstance(session_id, str) or not session_id:
        raise backup.BackupError("A backup upload session is required")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise backup.BackupError("The backup chunk index is invalid")
    if (
        not isinstance(encoded, str)
        or not encoded
        or len(encoded) > _MAX_BASE64_CHUNK_CHARS
    ):
        raise backup.BackupError("The uploaded backup chunk is invalid")
    session = _imports(hass).get(session_id)
    if session is None:
        raise backup.BackupError("The backup upload has expired or does not exist")
    _require_session_identity(session, entry_id, subentry_id)
    try:
        async with session.lock:
            if _imports(hass).get(session_id) is not session:
                raise backup.BackupError(
                    "The backup upload has expired or was cancelled"
                )
            session.expires_at = time.monotonic() + TRANSFER_TTL_SECONDS
            _schedule_expiry(hass)
            if index != session.next_index:
                raise backup.BackupError(
                    f"Expected backup chunk {session.next_index}, received {index}"
                )
            remaining = session.expected_size - session.received
            if remaining <= 0:
                raise backup.BackupError("The backup upload is already complete")
            expected_length = min(BACKUP_CHUNK_BYTES, remaining)
            written = await _async_append_file(
                hass, session.path, encoded, expected_length
            )
            session.received += written
            session.next_index += 1
    except asyncio.CancelledError:
        await _discard_import(hass, session_id)
        raise
    except OSError as err:
        await _discard_import(hass, session_id)
        raise backup.BackupError(
            "The backup upload could not be stored safely"
        ) from err
    return {
        "session_id": session_id,
        "received": session.received,
        "next_index": session.next_index,
        "complete": session.received == session.expected_size,
    }


def _completed_import(
    hass: HomeAssistant,
    session_id: Any,
    entry_id: str,
    subentry_id: str,
) -> ImportSession:
    if not isinstance(session_id, str) or not session_id:
        raise backup.BackupError("A backup upload session is required")
    session = _imports(hass).get(session_id)
    if session is None:
        raise backup.BackupError("The backup upload has expired or does not exist")
    _require_session_identity(session, entry_id, subentry_id)
    if session.received != session.expected_size:
        raise backup.BackupError("The backup upload is incomplete")
    return session


def _release_inspection_traceback(error: BaseException) -> None:
    """A retained timed-out result owns diagnostics, not decoded frame locals."""
    failures = [error]
    seen: set[int] = set()
    while failures:
        failure = failures.pop()
        if id(failure) in seen:
            continue
        seen.add(id(failure))
        if failure.__traceback__ is not None:
            clear_frames(failure.__traceback__)
        for cause in (failure.__context__, failure.__cause__):
            if cause is not None:
                failures.append(cause)
        if isinstance(failure, BaseExceptionGroup):
            failures.extend(failure.exceptions)


async def _inspect_import(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    await _async_cleanup_expired(hass)
    session = _completed_import(hass, data.get("session_id"), entry_id, subentry_id)
    task = session.inspection
    if task is None or data != session.inspection_data:
        if task is not None and not task.done():
            task.cancel()
        task = asyncio.create_task(_inspect_import_owned(hass, session, data))
        session.inspection = task
        session.inspection_data = data
        session.inspection_tasks.add(task)

        def release(completed: asyncio.Task[dict[str, Any]]) -> None:
            session.inspection_tasks.discard(completed)
            if not completed.cancelled():
                error = completed.exception()
                if error is not None:
                    _release_inspection_traceback(error)

        task.add_done_callback(release)

    # Waiting callers may disconnect or time out. A matching retry can collect
    # the compact result even after the parsed document has been released.
    done, _ = await asyncio.wait({task}, timeout=IMPORT_INSPECTION_TIMEOUT_SECONDS)
    if not done:
        raise _InspectionPending("Backup inspection is still running")
    if session.inspection is task:
        session.inspection = None
        session.inspection_data = None
    if task.cancelled():
        raise backup.BackupError("The backup inspection was cancelled")
    return task.result()


async def _inspect_import_owned(
    hass: HomeAssistant, session: ImportSession, data: dict[str, Any]
) -> dict[str, Any]:
    async with backup.async_backup_import_admission(hass) as permit:
        return await _inspect_import_admitted(hass, session, data, permit)


async def _inspect_import_admitted(
    hass: HomeAssistant,
    session: ImportSession,
    data: dict[str, Any],
    permit: backup.BackupImportPermit,
) -> dict[str, Any]:
    """Hold inspection locks only for the lifetime of this session-owned task."""
    entry_id, subentry_id = session.entry_id, session.subentry_id
    inspect_only = data.get("inspect_only") is True
    prepared = await _async_prepare_import(
        hass, session, data.get("sections"), inspect_only=inspect_only, permit=permit
    )
    if inspect_only:
        async with session.lock:
            if _imports(hass).get(session.session_id) is not session:
                raise backup.BackupError(
                    "The backup upload has expired or was cancelled"
                )
            _forget_preview(hass, session)
            session.preview_token = None
            session.preview_revision = None
            return {**transfer.inspection_for_frontend(prepared), "preview_token": None}
    gate = get_agent_maintenance_gate(hass, entry_id, subentry_id)
    async with gate.exclusive(), session.lock:
        if _imports(hass).get(session.session_id) is not session:
            raise backup.BackupError("The backup upload has expired or was cancelled")
        entry, subentry = _resolve_agent(hass, entry_id, subentry_id)
        selected = transfer.validate_section_selection(
            data.get("sections"),
            allowed=prepared.available_sections,
            default=prepared.available_sections,
        )
        restore_provider = data.get("restore_provider_connection") is True
        if restore_provider and (
            not prepared.private
            or prepared.provider_connection is None
            or transfer.SECTION_CONFIGURATION not in selected
        ):
            raise backup.BackupError(
                "Provider restoration requires private configuration"
            )
        # These reads can offload work. Keep destination ownership until it
        # settles even when the inspection caller stops waiting.
        current = await async_settle_owned_operation(
            transfer._current_snapshot(
                hass,
                entry,
                subentry,
                include_usage=transfer.SECTION_USAGE in selected,
                capture_usage_revision=True,
                sections=transfer._restore_snapshot_sections(
                    selected, restore_provider=restore_provider
                ),
            )
        )
        archive_retention_at = (
            dt_util.utcnow()
            if selected
            & {
                transfer.SECTION_CONVERSATION_ARCHIVE,
                transfer.SECTION_USAGE,
                transfer.SECTION_CONFIGURATION,
            }
            else None
        )
        archive_config = None
        if transfer.SECTION_CONVERSATION_ARCHIVE in selected:
            archive_config = (
                (prepared.config or {})
                if transfer.SECTION_CONFIGURATION in selected
                else current.config
            )
        mapping_plan = await async_settle_owned_operation(
            transfer.async_user_scope_mapping_plan(
                hass,
                prepared,
                selected,
                data.get("user_scope_mappings"),
                archive_config=archive_config,
                archive_retention_at=archive_retention_at,
            )
        )
        preview: dict[str, Any]
        if mapping_plan["missing_source_user_ids"]:
            preview = {
                "selected_sections": [
                    section for section in transfer.SECTION_ORDER if section in selected
                ],
                "user_scope_mapping": mapping_plan,
                "validation_complete": False,
            }
            async with _registry_lock(hass):
                if _imports(hass).get(session.session_id) is not session:
                    raise backup.BackupError(
                        "The backup upload has expired or was cancelled"
                    )
                _forget_preview(hass, session)
                session.preview_token = None
                session.preview_revision = None
                session.preview_sections = tuple(preview["selected_sections"])
                session.preview_user_scope_mappings = None
                session.preview_archive_retention_at = None
                session.expires_at = time.monotonic() + TRANSFER_TTL_SECONDS
                _schedule_expiry(hass)
            token = None
        else:
            mapped = await async_settle_owned_operation(
                transfer.async_apply_user_scope_mappings(
                    prepared, selected, mapping_plan["resolved"]
                )
            )
            provider_options: dict[str, Any] = (
                {"provider_connection": prepared.provider_connection}
                if restore_provider
                else {}
            )
            _target, preview = await async_settle_owned_operation(
                transfer.async_materialize_restore(
                    hass,
                    entry,
                    subentry,
                    mapped,
                    sections=selected,
                    current_snapshot=current,
                    archive_retention_at=archive_retention_at,
                    **provider_options,
                )
            )
            preview["user_scope_mapping"] = mapping_plan
            preview["validation_complete"] = True
            preview_provider_data = deepcopy(dict(getattr(entry, "data", {})))
            if restore_provider and CONF_CUSTOM_HTTP_HEADERS in preview_provider_data:
                preview["removes_custom_headers"] = True
            token = uuid4().hex
            revision = await async_settle_owned_operation(
                asyncio.to_thread(
                    _snapshot_revision,
                    current,
                    selected,
                    preview_provider_data,
                )
            )
            async with _registry_lock(hass):
                if _imports(hass).get(session.session_id) is not session:
                    raise backup.BackupError(
                        "The backup upload has expired or was cancelled"
                    )
                _forget_preview(hass, session)
                session.preview_token = token
                session.preview_revision = revision
                session.preview_restore_provider = restore_provider
                session.preview_requires_retention_confirmation = bool(
                    preview.get("shortened_usage_retention")
                )
                references = preview.get("destination_references", {})
                session.preview_destination_reference_revision = references.get(
                    "revision", ""
                )
                session.preview_requires_reference_acknowledgement = bool(
                    references.get("requires_acknowledgement")
                )
                session.preview_provider_data = preview_provider_data
                session.preview_sections = tuple(preview["selected_sections"])
                session.preview_user_scope_mappings = tuple(
                    sorted(mapping_plan["resolved"].items())
                )
                session.preview_archive_retention_at = archive_retention_at
                session.expires_at = time.monotonic() + TRANSFER_TTL_SECONDS
                _schedule_expiry(hass)
                _latest_previews(hass)[(entry_id, subentry_id)] = (
                    session.session_id,
                    token,
                )
    return {
        **transfer.inspection_for_frontend(prepared),
        "preview": preview,
        "preview_token": token,
    }


async def _take_completed_import(
    hass: HomeAssistant,
    session_id: Any,
    entry_id: str,
    subentry_id: str,
) -> ImportSession:
    session = _completed_import(hass, session_id, entry_id, subentry_id)
    async with session.lock, _registry_lock(hass):
        if _imports(hass).get(session.session_id) is not session:
            raise backup.BackupError("The backup upload has expired or was cancelled")
        if session.received != session.expected_size:
            raise backup.BackupError("The backup upload is incomplete")
        _imports(hass).pop(session.session_id, None)
    return session


async def _restore_import(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    data: dict[str, Any],
) -> dict[str, Any]:
    async with backup.async_backup_import_admission(hass) as permit:
        return await _restore_import_admitted(hass, entry, subentry, data, permit)


async def _restore_import_admitted(
    hass: HomeAssistant,
    entry: Any,
    subentry: Any,
    data: dict[str, Any],
    permit: backup.BackupImportPermit,
) -> dict[str, Any]:
    await _async_cleanup_expired(hass)
    session = _completed_import(
        hass, data.get("session_id"), entry.entry_id, subentry.subentry_id
    )
    token = data.get("preview_token")
    if not isinstance(token, str) or not token:
        raise backup.BackupError("Preview the backup before restoring it")
    async with session.lock:
        if _imports(hass).get(session.session_id) is not session:
            raise backup.BackupError("The backup upload has expired or was cancelled")
        if session.preview_token != token:
            raise backup.BackupError("The backup preview is stale; preview again")
        selected_sections = tuple(session.preview_sections or ())
        archive_retention_at = session.preview_archive_retention_at
        resolved_user_mappings = dict(session.preview_user_scope_mappings or ())
        destination_reference_revision = session.preview_destination_reference_revision
    prepared = await _async_prepare_import(
        hass, session, selected_sections, inspect_only=False, permit=permit
    )
    async with session.lock:
        if _imports(hass).get(session.session_id) is not session:
            raise backup.BackupError("The backup upload has expired or was cancelled")
        if session.preview_token != token:
            raise backup.BackupError("The backup preview is stale; preview again")
        prepared = await async_settle_owned_operation(
            transfer.async_apply_user_scope_mappings(
                prepared, selected_sections, resolved_user_mappings
            )
        )

    async def validate_preview() -> None:
        if (
            data.get("restore_provider_connection") is True
        ) != session.preview_restore_provider:
            raise backup.BackupError(
                "The provider restoration choice changed; preview again"
            )
        selected = data.get("sections")
        if selected is not None and (
            not isinstance(selected, list)
            or not all(isinstance(item, str) for item in selected)
            or set(selected) != set(session.preview_sections or ())
        ):
            raise backup.BackupError("The restore sections changed; preview again")
        async with _registry_lock(hass):
            if _imports(hass).get(session.session_id) is not session:
                raise backup.BackupError(
                    "The backup upload has expired or was cancelled"
                )
            if (
                session.preview_token != token
                or session.preview_revision is None
                or _latest_previews(hass).get((entry.entry_id, subentry.subentry_id))
                != (session.session_id, token)
            ):
                raise backup.BackupError("The backup preview is stale; preview again")
            if (
                session.preview_requires_retention_confirmation
                and data.get("confirm_retention") is not True
            ):
                raise backup.BackupError(transfer.CONFIRM_SHORTER_USAGE_RETENTION)
            if (
                session.preview_requires_reference_acknowledgement
                and data.get("confirm_references") is not True
            ):
                raise backup.BackupError(CONFIRM_DESTINATION_REFERENCES)
        current = await transfer._current_snapshot(
            hass,
            entry,
            subentry,
            include_usage=transfer.SECTION_USAGE in selected_sections,
            capture_usage_revision=True,
            sections=transfer._restore_snapshot_sections(
                selected_sections, restore_provider=session.preview_restore_provider
            ),
        )
        revision = await asyncio.to_thread(
            _snapshot_revision,
            current,
            selected_sections,
            dict(getattr(entry, "data", {})),
        )
        if revision != session.preview_revision:
            raise backup.BackupError("The target changed after preview; preview again")
        async with _registry_lock(hass):
            if _imports(hass).get(session.session_id) is not session:
                raise backup.BackupError(
                    "The backup upload has expired or was cancelled"
                )
            if session.preview_token != token or _latest_previews(hass).get(
                (entry.entry_id, subentry.subentry_id)
            ) != (session.session_id, token):
                raise backup.BackupError("The backup preview is stale; preview again")
            _imports(hass).pop(session.session_id, None)
            _forget_preview(hass, session)
            _retire(hass, session)

    restored: dict[str, Any] | None = None
    restore_provider = data.get("restore_provider_connection") is True
    if restore_provider and (
        not prepared.private
        or prepared.provider_connection is None
        or transfer.SECTION_CONFIGURATION not in selected_sections
        or session.preview_provider_data is None
    ):
        raise backup.BackupError(
            "Select private configuration and preview the shared provider connection before restoring it"
        )
    removes_headers = restore_provider and CONF_CUSTOM_HTTP_HEADERS in (
        session.preview_provider_data or {}
    )
    if removes_headers and data.get("confirm_header_removal") is not True:
        raise backup.BackupError(
            "Confirm removal of custom HTTP headers for all agents sharing this connection"
        )
    restore_cancelled = False
    try:
        restored = await transfer.async_restore_transfer(
            hass,
            entry,
            subentry,
            prepared,
            sections=data.get("sections")
            if data.get("sections") is not None
            else session.preview_sections,
            precondition=validate_preview,
            confirm_retention=data.get("confirm_retention") is True,
            confirm_destination_references=data.get("confirm_references") is True,
            expected_destination_reference_revision=destination_reference_revision,
            require_existing_owners=True,
            archive_retention_at=archive_retention_at,
            provider_connection=prepared.provider_connection
            if restore_provider
            else None,
            expected_provider_data=session.preview_provider_data
            if restore_provider
            else None,
        )
        if removes_headers:
            restored["provider_connection_message"] = (
                "Restoring the shared connection removed its custom HTTP headers for all agents."
            )
        elif getattr(prepared, "excluded_header_connection", False):
            restored["provider_connection_message"] = (
                "The backup's provider connection was skipped because it contains custom HTTP headers."
            )
    except asyncio.CancelledError:
        restore_cancelled = True
        raise
    finally:
        if _imports(hass).get(session.session_id) is not session:
            _retire(hass, session)
            # Another inspection can start reading after restore's preparation
            # finishes. Drain that reader and unlink outside the assistant lease.
            cleanup = asyncio.create_task(_async_delete_session_file(hass, session))
            cancellation = await async_wait_owned_cleanup(cleanup)
            try:
                cleanup.result()
            except OSError:
                _LOGGER.warning("Restore upload cleanup is pending")
                if restored is not None:
                    restored = {**restored, "cleanup_pending": True}
            if cancellation is not None and not restore_cancelled:
                raise cancellation
    return restored


async def async_backup_transfer_command(
    hass: HomeAssistant, message: dict[str, Any]
) -> dict[str, Any]:
    """Execute one bounded transfer step for an already-authenticated administrator."""
    entry_id = message["entry_id"]
    subentry_id = message["subentry_id"]
    entry, subentry = _resolve_agent(hass, entry_id, subentry_id)
    action = message["action"]
    data = message.get("data") or {}
    if not isinstance(data, dict):
        raise backup.BackupError("Backup transfer data must be an object")

    if action == "export_start":
        return await _start_export(hass, entry, subentry, data)
    if action == "export_chunk":
        return await _export_chunk(hass, entry_id, subentry_id, data)
    if action == "export_cancel":
        session_id = data.get("session_id")
        if isinstance(session_id, str):
            export_session = _exports(hass).get(session_id)
            if export_session is not None:
                _require_session_identity(export_session, entry_id, subentry_id)
            return {"cancelled": await _discard_export(hass, session_id)}
        return {"cancelled": False}
    if action == "import_start":
        return await _start_import(hass, entry_id, subentry_id, data)
    if action == "import_chunk":
        return await _import_chunk(hass, entry_id, subentry_id, data)
    if action == "import_inspect":
        return await _inspect_import(hass, entry_id, subentry_id, data)
    if action == "import_restore":
        return await _restore_import(hass, entry, subentry, data)
    if action == "import_cancel":
        session_id = data.get("session_id")
        if isinstance(session_id, str):
            import_session = _imports(hass).get(session_id)
            if import_session is not None:
                _require_session_identity(import_session, entry_id, subentry_id)
            return {"cancelled": await _discard_import(hass, session_id)}
        return {"cancelled": False}
    raise backup.BackupError("Unsupported export/import transfer action")


@ha_websocket_command(
    {
        vol.Required("type"): WS_BACKUP_TRANSFER,
        vol.Required("action"): str,
        vol.Required("entry_id"): str,
        vol.Required("subentry_id"): str,
        vol.Optional("data", default=dict): dict,
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def websocket_backup_transfer(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Transfer bounded authenticated export/import files."""
    from .mutation_outcomes import (
        mutation_error_code,
        mutation_error_message,
        mutation_failure,
    )

    try:
        from homeassistant.core import Context

        from .ha_permissions import bind_active_ha_context

        with bind_active_ha_context(Context(user_id=connection.user.id)):
            result = await async_backup_transfer_command(hass, msg)
    except _InspectionPending as err:
        connection.send_error(msg["id"], "inspection_pending", str(err))
        return
    except (HomeAssistantError, RuntimeError, ValueError, OSError) as err:
        if isinstance(err, OSError) and mutation_failure(err) is None:
            raise
        connection.send_error(
            msg["id"], mutation_error_code(err), mutation_error_message(err)
        )
        return
    connection.send_result(msg["id"], result)


async def _async_cleanup_all(hass: HomeAssistant) -> None:
    hass.data[_SHUTDOWN_KEY] = True
    # Allocation workers are owned by transfer starts. Settle them before the
    # native owner can remove their staging directory.
    async with _start_lock(hass):
        await _async_cleanup_all_settled(hass)


async def _async_cleanup_all_settled(hass: HomeAssistant) -> None:
    async with _registry_lock(hass):
        sessions: list[ExportSession | ImportSession] = [
            *_exports(hass).values(),
            *_imports(hass).values(),
        ]
        _exports(hass).clear()
        _imports(hass).clear()
        _latest_previews(hass).clear()
        _schedule_expiry(hass)
    try:
        await _async_delete_sessions(hass, sessions)
    except OSError:
        _LOGGER.warning(
            "Individual private transfer deletion failed; attempting owner-wide cleanup"
        )
    finally:
        from .transfer_staging import async_close_transfer_staging

        # A concurrent cancel may have detached its upload before shutdown.
        for item in tuple(_pending(hass).values()):
            if item.reader is not None:
                await async_wait_owned_cleanup(item.reader)
        await async_close_transfer_staging(hass)
        paths = tuple(set(_pending(hass)) | set(_pending_scans(hass)))

        def remaining_files() -> set[str]:
            remaining = set()
            for path in paths:
                try:
                    os.lstat(path)
                except FileNotFoundError:
                    continue
                remaining.add(path)
            return remaining

        remaining = await hass.async_add_executor_job(remaining_files)
        for path in paths:
            if path not in remaining:
                _pending(hass).pop(path, None)
                _pending_scans(hass).pop(path, None)
        _schedule_expiry(hass)
        if remaining:
            raise OSError(
                "Private transfer cleanup remains pending after owner-wide cleanup"
            )


def setup_backup_transfer_websocket(hass: HomeAssistant) -> bool:
    """Register the narrow admin-only full-backup transport exactly once."""
    if hass.data.get(_WS_SETUP_KEY):
        return False
    websocket_api.async_register_command(hass, websocket_backup_transfer)

    @callback
    def cleanup_on_stop(_event: Any) -> None:
        _ = hass.async_create_task(
            _async_cleanup_all(hass), "clean up full backup transfers"
        )

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, cleanup_on_stop)
    hass.data[_WS_SETUP_KEY] = True
    return True
