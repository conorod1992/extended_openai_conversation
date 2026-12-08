"""Select historical upgrade lanes from the changes since the published release."""

from __future__ import annotations

from pathlib import PurePosixPath
import re
from urllib.parse import quote

try:
    from .candidate_evidence import valid_sha
except ImportError:
    from candidate_evidence import valid_sha


UPGRADE_EPOCHS = ("latest", "6.8.3", "6.8.2", "6.7.0", "6.5.0", "6.3.1", "6.2.0")
COMPONENT = "custom_components/extended_openai_conversation_responses/"
PERSISTED_FEATURES = re.compile(
    r"archive|backup|config(?:_flow|uration)|delayed_tools|guest_mode|intercom|"
    r"knowledge|memory|migrat|model_catalog_manager|persist|quiet_hours|"
    r"request_rules|restore|retention|scheduled_action|skills?|stor(?:age|e)|upgrad|usage"
)
ROOT_SCHEMAS = {
    "__init__.py", "const.py", "manifest.json", "agent_maintenance.py", "agent_config.py",
    "live_subentry_updates.py", "provider_credentials.py", "services.py",
}
PERSISTENCE_CALLS = re.compile(
    r"async_(?:migrate_entry|update_(?:entry|subentry)|(?:delay_)?save)\b|"
    r"homeassistant\.helpers\.storage|\b(?:CONFIG_ENTRY_(?:MINOR_)?VERSION|"
    r"STORAGE_VERSION|BACKUP_(?:SCHEMA|FORMAT|VERSION))\b"
)
DEPENDENCY_AND_POLICY_PATHS = {
    "hacs.json",
    "requirements_test.txt",
    ".github/workflows/upgrade-acceptance.yml",
    "ci/upgrade_policy.py",
}


def historical_path(path: str) -> bool:
    """Include storage schemas, readers, writers, and migration fixtures."""
    name = PurePosixPath(path).name
    if path.startswith(COMPONENT):
        parts = PurePosixPath(path.removeprefix(COMPONENT)).parts
        return (
            (len(parts) == 1 and name in ROOT_SCHEMAS)
            or ("frontend" in parts and name.startswith("browser-storage"))
            or ("frontend" not in parts and any(PERSISTED_FEATURES.search(part) for part in parts))
        )
    return (
        path in DEPENDENCY_AND_POLICY_PATHS
        or (
            path.startswith(("tests_real_ha/", "tests_stress/", "tests/", "ci/"))
            and bool(re.search(r"migrat|upgrade|historical_backup|backup_format|dirty_legacy", path))
        )
    )


def release_change_files(get, candidate_sha: str) -> tuple[list[dict] | None, str]:
    """Compare a candidate with the latest published release, or flag an incomplete diff."""
    tag = get("releases/latest")["tag_name"]
    latest_sha = get(f"commits/{quote(tag, safe='')}")["sha"]
    if not valid_sha(latest_sha) or not valid_sha(candidate_sha):
        raise ValueError("Historical upgrade policy requires immutable release and candidate commits")
    # GitHub compares from the common ancestor. A version-only published child
    # of develop therefore does not force the historical matrix by itself.
    comparison = get(f"compare/{latest_sha}...{candidate_sha}?per_page=1")
    files = comparison.get("files")
    if (
        not isinstance(files, list)
        or len(files) >= 300
        or comparison.get("status") not in {"ahead", "identical", "diverged"}
    ):
        return None, latest_sha
    return files, latest_sha


def release_upgrade_policy(get, candidate_sha: str) -> tuple[tuple[str, ...], str]:
    """Return required lanes and the exact published source for the latest lane."""
    files, latest_sha = release_change_files(get, candidate_sha)
    if files is None:
        return UPGRADE_EPOCHS, latest_sha
    for row in files:
        path = row["filename"]
        previous = row.get("previous_filename")
        if historical_path(path) or (previous and historical_path(previous)):
            return UPGRADE_EPOCHS, latest_sha
        # A new reader/writer may live in a module with an unrelated name.
        # GitHub can omit patches for large changes, so require review then too.
        if path.startswith(COMPONENT) and path.endswith(".py"):
            patch = row.get("patch")
            if not isinstance(patch, str) or any(
                PERSISTENCE_CALLS.search(line[1:])
                for line in patch.splitlines()
                if line.startswith(("+", "-"))
            ):
                return UPGRADE_EPOCHS, latest_sha
    return ("latest",), latest_sha
