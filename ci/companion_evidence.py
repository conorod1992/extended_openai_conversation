"""Confirm the intended native edit and its untouched sibling on disk."""

import json
from pathlib import Path
import re
import time

from ci.companion_app_server import DOMAIN, SIBLING_TITLE, settings_digest


def _saved(
    path: Path,
    entry_id: str,
    subentry_id: str,
    title: str,
    sibling_id: str,
    sibling_digest: str,
) -> bool:
    # HA may not have flushed the entry or its updated title yet. Never include
    # the entry (it contains credentials) in an exception or an Actions log.
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["data"]["entries"]
        (entry,) = (item for item in entries if item["entry_id"] == entry_id)
        subentries = entry["subentries"]
        (assistant,) = (
            item for item in subentries if item["subentry_id"] == subentry_id
        )
        (sibling,) = (item for item in subentries if item["subentry_id"] == sibling_id)
        return (
            entry["domain"] == DOMAIN
            and sum(item["subentry_type"] == "conversation" for item in subentries) == 2
            and assistant["subentry_type"] == "conversation"
            and assistant["title"] == title
            and sibling["subentry_type"] == "conversation"
            and sibling["title"] == SIBLING_TITLE
            and isinstance(sibling["data"], dict)
            and settings_digest(sibling["data"]) == sibling_digest
        )
    except OSError, ValueError, KeyError, TypeError:
        return False


def verify_saved_assistant(temp: Path, title: str, *, timeout: float = 30) -> None:
    """Wait for a bounded HA flush before issuing a successful certificate."""
    try:
        ready = json.loads((temp / "companion-ready.json").read_text(encoding="utf-8"))
        entry_id, subentry_id = ready["entry_id"], ready["subentry_id"]
        sibling_id, sibling_digest = ready["sibling_id"], ready["sibling_digest"]
        if not all(
            isinstance(value, str) and value.strip()
            for value in (entry_id, subentry_id, sibling_id)
        ):
            raise ValueError
        if subentry_id == sibling_id or not re.fullmatch(
            "[0-9a-f]{64}", sibling_digest
        ):
            raise ValueError
    except OSError, ValueError, KeyError, TypeError:
        raise SystemExit("Companion fixture did not identify its assistant") from None

    path = temp / "companion-ha/.storage/core.config_entries"
    deadline = time.monotonic() + timeout
    while not _saved(path, entry_id, subentry_id, title, sibling_id, sibling_digest):
        if time.monotonic() >= deadline:
            raise SystemExit("Could not verify the saved Companion assistant on disk")
        time.sleep(0.5)
