"""Confirm the native edit against the same assistant in HA's on-disk store."""

import json
from pathlib import Path
import time


def _saved(path: Path, entry_id: str, subentry_id: str, title: str) -> bool:
    # HA may not have flushed the entry or its updated title yet. Never include
    # the entry (it contains credentials) in an exception or an Actions log.
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))["data"]["entries"]
        (entry,) = (item for item in entries if item["entry_id"] == entry_id)
        (assistant,) = (
            item for item in entry["subentries"] if item["subentry_id"] == subentry_id
        )
        return (
            entry["domain"] == "extended_openai_conversation_responses"
            and assistant["subentry_type"] == "conversation"
            and assistant["title"] == title
        )
    except OSError, ValueError, KeyError, TypeError:
        return False


def verify_saved_assistant(temp: Path, title: str, *, timeout: float = 30) -> None:
    """Wait for a bounded HA flush before issuing a successful certificate."""
    try:
        ready = json.loads((temp / "companion-ready.json").read_text(encoding="utf-8"))
        entry_id, subentry_id = ready["entry_id"], ready["subentry_id"]
        if not all(
            isinstance(value, str) and value for value in (entry_id, subentry_id)
        ):
            raise ValueError
    except OSError, ValueError, KeyError, TypeError:
        raise SystemExit("Companion fixture did not identify its assistant") from None

    path = temp / "companion-ha/.storage/core.config_entries"
    deadline = time.monotonic() + timeout
    while not _saved(path, entry_id, subentry_id, title):
        if time.monotonic() >= deadline:
            raise SystemExit("Could not verify the saved Companion assistant on disk")
        time.sleep(0.5)
