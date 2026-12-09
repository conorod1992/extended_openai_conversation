"""Require extra release compatibility checks when their inputs change."""

from __future__ import annotations

from fnmatch import fnmatchcase

try:
    from .upgrade_policy import COMPONENT, release_change_files
    from .validation_inventory import OPTIONAL_RELEASE_PLATFORMS
except ImportError:
    from upgrade_policy import COMPONENT, release_change_files
    from validation_inventory import OPTIONAL_RELEASE_PLATFORMS


PLATFORM_PATHS = {
    "android-companion-app.yml": (
        ".github/workflows/android-companion-app.yml", "tests_mobile/companion-app-*", "tests_mobile/android/*",
        "ci/android*", "ci/*companion*", COMPONENT + "frontend/*",
        COMPONENT + "frontend*.py", "frontend/*",
    ),
    "haos-supervisor-vm-acceptance.yml": (
        ".github/workflows/haos-supervisor-vm-acceptance.yml", "ci/*haos*",
        "tests_stress/*haos*", COMPONENT + "__init__.py", COMPONENT + "manifest.json",
        "hacs.json", "custom_components/*/manifest.json", "scripts/*package*",
        "scripts/*release*", ".github/workflows/release.yml",
    ),
}
SDK_PATHS = (
    "requirements*.txt", "pyproject.toml", COMPONENT + "manifest.json",
    COMPONENT + "provider*.py", COMPONENT + "*openai*.py", COMPONENT + "ai_task*.py",
    COMPONENT + "request.py", COMPONENT + "responses*.py", COMPONENT + "chat*.py",
    COMPONENT + "tool_exchange.py", "tests*/test_*sdk*", "tests*/test_*provider_wire*",
    "ci/*ha_manifest_constraints*", "ci/*sdk*",
)


def release_optional_checks(get, candidate_sha: str) -> tuple[frozenset[str], bool]:
    files, _ = release_change_files(get, candidate_sha)
    if files is None:
        return OPTIONAL_RELEASE_PLATFORMS, True
    paths = {
        path for row in files
        for path in (row["filename"], row.get("previous_filename")) if path
    }
    platforms = frozenset(
        workflow for workflow, patterns in PLATFORM_PATHS.items()
        if any(fnmatchcase(path, pattern) for path in paths for pattern in patterns)
    )
    sdk_history = any(fnmatchcase(path, pattern) for path in paths for pattern in SDK_PATHS)
    return platforms, sdk_history
