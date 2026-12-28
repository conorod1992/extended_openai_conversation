"""Require extra release compatibility checks when their inputs change."""

from __future__ import annotations

from fnmatch import fnmatchcase
import json
from pathlib import Path

try:
    from .upgrade_policy import COMPONENT, release_change_files
    from .validation_inventory import (
        CROSS_ENGINE_HANDOFF,
        EXTERNAL_RECORDER,
        FULL_PROCESS_RECOVERY,
        FULL_UPCOMING_HA,
        OPTIONAL_RELEASE_CHECKS,
    )
except ImportError:
    from upgrade_policy import COMPONENT, release_change_files
    from validation_inventory import (
        CROSS_ENGINE_HANDOFF,
        EXTERNAL_RECORDER,
        FULL_PROCESS_RECOVERY,
        FULL_UPCOMING_HA,
        OPTIONAL_RELEASE_CHECKS,
    )


# Reuse the PR networking inventory so implementation moves (for example
# REST and scraping in functions/web.py) cannot leave release filters behind.
DEPENDENCIES = Path(__file__).with_name("pr_dependency_groups.json")
PROVIDER_NETWORKING = json.loads(DEPENDENCIES.read_text(encoding="utf-8"))["provider-networking"]

BROWSER_PATHS = (
    COMPONENT + "frontend*", "frontend/*", "tests_browser/*", "playwright*",
    "package*.json", "scripts/*frontend*", "ci/*browser*",
    COMPONENT + "*websocket*", COMPONENT + "ws_*", COMPONENT + "*_ws*",
    COMPONENT + "management*", COMPONENT + "*wire*",
    COMPONENT + "agent_config*.py", COMPONENT + "request_rules*.py",
)
PACKAGING_PATHS = (
    COMPONENT + "manifest.json", COMPONENT + "__init__.py", "hacs.json",
    "requirements*.txt", "pyproject.toml", "scripts/*package*", "scripts/*release*",
    ".github/workflows/release.yml", "ci/*ha_dependenc*", "ci/*package*",
)
RECORDER_PATHS = (
    COMPONENT + "*recorder*", COMPONENT + "functions/*history*",
    COMPONENT + "functions/sqlite.py", COMPONENT + "functions/native.py",
    "tests*/*recorder*", "ci/*recorder*",
)
PROCESS_PATHS = (
    COMPONENT + "entity.py", COMPONENT + "request_rules*.py",
    COMPONENT + "*persist*", COMPONENT + "*store*", COMPONENT + "*storage*",
    COMPONENT + "*recover*", COMPONENT + "*replay*", COMPONENT + "*shutdown*",
    COMPONENT + "*backup*", COMPONENT + "*restore*", COMPONENT + "*memory*",
    COMPONENT + "*knowledge*", COMPONENT + "*delayed*", COMPONENT + "*scheduled*",
    COMPONENT + "*receipt*", COMPONENT + "*runtime*", COMPONENT + "*tool*",
    COMPONENT + "functions/*", "tests*/*process*", "tests*/*delayed_backlog*",
    "ci/*process*", "tests_stress/nightly_execution_contract.json",
)
NETWORK_PATHS = (
    COMPONENT + "*http*", COMPONENT + "*url*", COMPONENT + "*transport*",
    COMPONENT + "*network*", COMPONENT + "provider*", COMPONENT + "responses*",
    *PROVIDER_NETWORKING,
    "tests*/*ipv6*", "ci/*ipv6*", "tests*/*https_proxy*",
)
HA_PATHS = (
    COMPONENT + "entity.py",
    COMPONENT + "ha_*", COMPONENT + "*homeassistant*", COMPONENT + "config_flow*",
    COMPONENT + "*config_entry*", COMPONENT + "*subentry*", COMPONENT + "*lifecycle*",
    COMPONENT + "*registry*", COMPONENT + "conversation.py", COMPONENT + "ai_task*",
    COMPONENT + "services*", COMPONENT + "functions/native.py",
    "ci/*ha_dev*", "ci/run_real_ha_upcoming_tests.sh", "tests_real_ha/*",
    ".github/workflows/real-ha.yml",
)

CHECK_PATHS = {
    "android-companion-app.yml": (
        ".github/workflows/android-companion-app.yml", "tests_mobile/companion-app-*", "tests_mobile/android/*",
        "ci/android*", "ci/*companion*", "ci/browser_http.py", COMPONENT + "frontend/*",
        COMPONENT + "frontend*.py", "frontend/*",
    ),
    "haos-supervisor-vm-acceptance.yml": (
        ".github/workflows/haos-supervisor-vm-acceptance.yml", "ci/*haos*",
        "tests_stress/*haos*", COMPONENT + "__init__.py", COMPONENT + "manifest.json",
        "hacs.json", "custom_components/*/manifest.json", "scripts/*package*",
        "scripts/*release*", ".github/workflows/release.yml",
    ),
    "cross-browser-smoke.yml": (*BROWSER_PATHS, ".github/workflows/cross-browser-smoke.yml"),
    "frontend-backend-version-skew.yml": (
        *BROWSER_PATHS, "tests_real_ha/test_frontend_backend_version_skew_acceptance.py",
        ".github/workflows/frontend-backend-version-skew.yml",
    ),
    "deployment-recovery.yml": (
        *PACKAGING_PATHS, *NETWORK_PATHS, *RECORDER_PATHS, COMPONENT + "*backup*",
        COMPONENT + "*restore*", "tests_real_ha/test_native_ha_backup_restore.py",
        ".github/workflows/deployment-recovery.yml",
    ),
    "deployment-architecture.yml": (
        *PACKAGING_PATHS, COMPONENT + "functions/*", COMPONENT + "*store*",
        "ci/*isolated*runtime*", "ci/*isolated*install*", "tests*/*isolated*",
        ".github/workflows/deployment-architecture.yml",
    ),
    "ipv6-only-networking-acceptance.yml": (
        *PACKAGING_PATHS, *NETWORK_PATHS, ".github/workflows/ipv6-only-networking-acceptance.yml",
    ),
    "resource-constrained.yml": (
        *PACKAGING_PATHS, COMPONENT + "*resource*", COMPONENT + "*concurren*",
        COMPONENT + "*schedul*", COMPONENT + "*runtime*", COMPONENT + "*budget*",
        COMPONENT + "*task*", COMPONENT + "*worker*", COMPONENT + "*limit*",
        "tests*/*large_installation*", "tests*/*scale_fairness*", "tests*/*resource_soak*",
        ".github/workflows/resource-constrained.yml",
    ),
    CROSS_ENGINE_HANDOFF: (
        *BROWSER_PATHS, "tests_real_ha/test_browser_cross_engine_handoff_acceptance.py",
        "tests_real_ha/test_browser_process_restart_acceptance.py", "tests_real_ha/process_harness.py",
        ".github/workflows/ha-browser-compatibility.yml",
    ),
    EXTERNAL_RECORDER: (*PACKAGING_PATHS, *RECORDER_PATHS, ".github/workflows/enhanced-stress.yml"),
    FULL_PROCESS_RECOVERY: (*PACKAGING_PATHS, *PROCESS_PATHS, ".github/workflows/enhanced-stress.yml"),
    FULL_UPCOMING_HA: (*PACKAGING_PATHS, *HA_PATHS),
}
SDK_PATHS = (
    COMPONENT + "entity.py", COMPONENT + "helpers.py", COMPONENT + "non_streaming.py",
    COMPONENT + "conversation.py",
    "requirements*.txt", "pyproject.toml", COMPONENT + "manifest.json",
    COMPONENT + "provider*.py", COMPONENT + "*openai*.py", COMPONENT + "ai_task*.py",
    COMPONENT + "request.py", COMPONENT + "responses*.py", COMPONENT + "chat*.py",
    COMPONENT + "tool_exchange.py", "tests*/test_*sdk*", "tests*/test_*provider_wire*",
    "ci/*ha_manifest_constraints*", "ci/*sdk*",
)


def release_optional_checks(get, candidate_sha: str) -> tuple[frozenset[str], bool]:
    files, _ = release_change_files(get, candidate_sha)
    if files is None:
        return OPTIONAL_RELEASE_CHECKS, True
    paths = {
        path for row in files
        for path in (row["filename"], row.get("previous_filename")) if path
    }
    if paths.intersection({"ci/pr_dependency_groups.json", "ci/release_scope.py"}):
        return OPTIONAL_RELEASE_CHECKS, True
    checks = frozenset(
        check for check, patterns in CHECK_PATHS.items()
        if any(fnmatchcase(path, pattern) for path in paths for pattern in patterns)
    )
    sdk_history = any(fnmatchcase(path, pattern) for path in paths for pattern in SDK_PATHS)
    return checks, sdk_history
