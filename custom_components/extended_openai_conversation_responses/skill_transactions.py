"""Recover files owned by historical Skill downloads and removal actions."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
from stat import S_ISREG
from typing import BinaryIO

from homeassistant.exceptions import HomeAssistantError

from .operational_errors import log_handled_failure
from .strict_json import strict_json_loads, unique_json_object

_LOGGER = logging.getLogger(__name__)
_TRANSACTION = re.compile(r"transaction-([0-9a-f]{32})\.json")
_DOWNLOAD = re.compile(r"download-([0-9a-f]{32})\.json")


def _identity(path: Path) -> list[int] | None:
    if path.is_symlink():
        raise HomeAssistantError("Skill transaction paths must not be symbolic links")
    try:
        state = path.stat()
    except FileNotFoundError:
        return None
    return [state.st_dev, state.st_ino]


def _remove(path: Path) -> None:
    if path.is_symlink():
        raise HomeAssistantError("Skill recovery refuses a symbolic link")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _recover_download(record: Path, handle: BinaryIO) -> None:
    """Remove only the directory identified by this download's ownership record."""
    match = _DOWNLOAD.fullmatch(record.name)
    document = json.loads(
        handle.read(16 * 1024 + 1), object_pairs_hook=unique_json_object
    )
    name = document.get("name") if isinstance(document, dict) else None
    identity = document.get("identity") if isinstance(document, dict) else None
    if (
        match is None
        or not isinstance(name, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", name)
        or not isinstance(identity, list)
        or len(identity) != 2
        or any(type(value) is not int for value in identity)
    ):
        raise HomeAssistantError("Invalid Skill download ownership record")
    directory = record.parent / f"{name}.download-{match[1]}"
    current = _identity(directory)
    if current is not None:
        if current != identity or not directory.is_dir():
            raise HomeAssistantError("Skill download directory ownership changed")
        _remove(directory)
    record.unlink(missing_ok=True)


def _recover_abandoned_download(record: Path) -> None:
    import fcntl

    try:
        if (
            record.is_symlink()
            or not record.is_file()
            or record.stat().st_size > 16 * 1024
        ):
            raise HomeAssistantError("Skill download ownership record is unsafe")
        with os.fdopen(os.open(record, os.O_RDWR | os.O_NOFOLLOW), "rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            if (
                _DOWNLOAD.fullmatch(record.name)
                and os.fstat(handle.fileno()).st_size == 0
            ):
                record.unlink(missing_ok=True)
                return
            _recover_download(record, handle)
    except FileNotFoundError:
        return
    except (OSError, ValueError, RecursionError, HomeAssistantError) as err:
        match = _DOWNLOAD.fullmatch(record.name)
        log_handled_failure(
            _LOGGER,
            f"Could not recover Skill download journal={match[0] if match else 'unrecognized'}. "
            "Check the journal and download directory permissions and ownership.",
            err,
        )


def recover_transaction(journal: Path, installed: Path) -> None:
    """Roll back uncommitted renames; retire committed backups without republishing."""
    info = journal.lstat()
    if not S_ISREG(info.st_mode) or info.st_size > 16 * 1024:
        raise HomeAssistantError("Skill recovery record is unsafe or oversized")
    match = _TRANSACTION.fullmatch(journal.name)
    document = strict_json_loads(
        journal.read_text(encoding="utf-8"), reject_duplicate_keys=True
    )
    if not isinstance(document, dict):
        raise HomeAssistantError("Skill recovery journal must contain an object")
    root = journal.parent.resolve()
    name, kind = document.get("name"), document.get("kind")
    if (
        match is None
        or type(document.get("version")) is not int
        or document.get("version") != 1
        or document.get("phase") not in ("prepared", "committed")
        or not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or Path(name).name != name
        or kind not in ("publish", "remove")
        or "previous_identity" not in document
    ):
        raise HomeAssistantError(f"Invalid Skill recovery record: {journal.name}")
    expected_backup = f"{name}.{'backup' if kind == 'publish' else 'remove'}-{match[1]}"
    if document.get("backup") != expected_backup:
        raise HomeAssistantError("Skill recovery backup ownership does not match")
    target, backup = installed / name, root / expected_backup
    staged = None
    if kind == "publish":
        if not isinstance(document.get("staged"), str):
            raise HomeAssistantError("Skill recovery candidate path is missing")
        staged = (root / document["staged"]).resolve()
        if staged == root or not staged.is_relative_to(root):
            raise HomeAssistantError("Skill recovery candidate escaped staging")
    previous, candidate = (
        document.get("previous_identity"),
        document.get("candidate_identity"),
    )
    for identity in (previous, candidate):
        if identity is not None and (
            not isinstance(identity, list)
            or len(identity) != 2
            or any(type(v) is not int for v in identity)
        ):
            raise HomeAssistantError("Skill recovery identity is invalid")
    if kind == "publish" and candidate is None:
        raise HomeAssistantError("Skill recovery candidate ownership is missing")
    backup_identity = _identity(backup)
    if backup_identity is not None and backup_identity != previous:
        raise HomeAssistantError(
            "Skill recovery backup identity changed; manual recovery required"
        )
    if document["phase"] == "prepared":
        current = _identity(target)
        if backup_identity is not None:
            if current is not None:
                if kind != "publish" or current != candidate:
                    raise HomeAssistantError(
                        "Skill recovery target changed; manual recovery required"
                    )
                _remove(target)
            backup.rename(target)
        elif previous is None:
            if current is not None:
                if current != candidate:
                    raise HomeAssistantError(
                        "Skill recovery target is not the interrupted candidate"
                    )
                _remove(target)
        elif current != previous:
            raise HomeAssistantError(
                "Known-good Skill is unavailable; manual recovery required"
            )
    if backup.exists():
        _remove(backup)
    if staged is not None and _identity(staged) == candidate:
        _remove(staged)
    journal.unlink()


def recover_transactions(root: Path, installed: Path) -> None:
    """Recover only explicit owned transactions, preserving unjournaled residue."""
    if not root.exists():
        return
    if root.is_symlink():
        raise HomeAssistantError("Skill staging root must not be a symbolic link")
    for journal in sorted(root.glob("transaction-*.json")):
        try:
            if journal.is_symlink():
                raise HomeAssistantError(
                    "Skill recovery journal must not be a symbolic link"
                )
            recover_transaction(journal, installed)
        except (OSError, ValueError, RecursionError, HomeAssistantError) as err:
            match = _TRANSACTION.fullmatch(journal.name)
            log_handled_failure(
                _LOGGER,
                f"Could not recover legacy Skill transaction journal={match[0] if match else 'unrecognized'}. "
                "Review the journal and its ownership before changing the recovery files.",
                err,
            )
            raise
    for record in root.glob("download-*.json"):
        _recover_abandoned_download(record)
    for pattern in ("*.backup-*", "*.remove-*"):
        for residue in root.glob(pattern):
            _LOGGER.warning(
                "Unjournaled Skill recovery data remains at %s; inspect and recover manually before deleting it",
                residue,
            )
