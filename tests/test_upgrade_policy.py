"""Exercise the candidate-to-published-release upgrade gate."""

import pytest

from ci.release_scope import release_optional_checks
from ci.upgrade_policy import COMPONENT, UPGRADE_EPOCHS, release_upgrade_policy
from ci.validation_inventory import OPTIONAL_RELEASE_CHECKS


@pytest.mark.parametrize(
    ("files", "required"),
    [
        ([{"filename": "docs/index.md"}], ("latest",)),
        ([{"filename": COMPONENT + "frontend/card.css"}], ("latest",)),
        ([{"filename": COMPONENT + "conversation.py", "patch": "+return response"}], ("latest",)),
        ([{"filename": COMPONENT + "conversation.py", "patch": "+await store.async_save(data)"}], UPGRADE_EPOCHS),
        ([{"filename": COMPONENT + "conversation.py"}], UPGRADE_EPOCHS),
        ([{"filename": COMPONENT + "memory.py", "status": "removed"}], UPGRADE_EPOCHS),
        ([{"filename": COMPONENT + "backup_transfer.py"}], UPGRADE_EPOCHS),
        ([{"filename": COMPONENT + "native_function_schema_migration.py"}], UPGRADE_EPOCHS),
        ([{"filename": "new_module.py", "previous_filename": COMPONENT + "strict_store.py"}], UPGRADE_EPOCHS),
        ([{"filename": "docs/index.md"}] * 300, UPGRADE_EPOCHS),
        (None, UPGRADE_EPOCHS),
    ],
)
def test_historical_upgrade_lanes_fail_closed_on_storage_changes_or_incomplete_diff(files, required):
    candidate, published = "a" * 40, "b" * 40
    responses = {
        "releases/latest": {"tag_name": "6.8.4"},
        "commits/6.8.4": {"sha": published},
        f"compare/{published}...{candidate}?per_page=1": {"files": files, "status": "diverged"},
    }
    assert release_upgrade_policy(responses.__getitem__, candidate) == (required, published)


@pytest.mark.parametrize(
    ("path", "platforms", "sdk_history"),
    [
        ("docs/index.md", set(), False),
        ("ci/release_scope.py", OPTIONAL_RELEASE_CHECKS, True),
        ("ci/pr_dependency_groups.json", OPTIONAL_RELEASE_CHECKS, True),
        ("tests_mobile/companion-app-smoke.yaml", {"android-companion-app.yml"}, False),
        ("ci/browser_http.py", {"android-companion-app.yml", "cross-browser-smoke.yml", "frontend-backend-version-skew.yml", "cross-engine-handoff"}, False),
        ("frontend/editor.mjs", {"android-companion-app.yml", "cross-browser-smoke.yml", "frontend-backend-version-skew.yml", "cross-engine-handoff"}, False),
        ("ci/haos_supervisor_acceptance.py", {"haos-supervisor-vm-acceptance.yml"}, False),
        (COMPONENT + "provider_responses.py", {"deployment-recovery.yml", "ipv6-only-networking-acceptance.yml"}, True),
        (COMPONENT + "manifest.json", {
            "haos-supervisor-vm-acceptance.yml", "deployment-recovery.yml",
            "deployment-architecture.yml", "ipv6-only-networking-acceptance.yml",
            "resource-constrained.yml", "external-recorder", "full-process-recovery", "full-upcoming-ha",
        }, True),
        (COMPONENT + "recorder_budget.py", {"deployment-recovery.yml", "external-recorder", "resource-constrained.yml"}, False),
        (COMPONENT + "strict_store.py", {"deployment-architecture.yml", "full-process-recovery"}, False),
        (COMPONENT + "ha_service_compat.py", {"full-upcoming-ha"}, False),
        (None, OPTIONAL_RELEASE_CHECKS, True),
    ],
)
def test_conditional_platform_and_sdk_checks(path, platforms, sdk_history):
    candidate, published = "a" * 40, "b" * 40
    responses = {
        "releases/latest": {"tag_name": "6.8.4"},
        "commits/6.8.4": {"sha": published},
        f"compare/{published}...{candidate}?per_page=1": {
            "files": [{"filename": "docs/index.md", "previous_filename": path}] if path else None,
            "status": "diverged",
        },
    }
    assert release_optional_checks(responses.__getitem__, candidate) == (platforms, sdk_history)


@pytest.mark.parametrize(
    ("name", "expected", "sdk_history"),
    [
        ("functions/web.py", {"ipv6-only-networking-acceptance.yml", "deployment-recovery.yml"}, False),
        ("helpers.py", {"ipv6-only-networking-acceptance.yml"}, True),
        ("entity.py", {"full-process-recovery", "full-upcoming-ha", "ipv6-only-networking-acceptance.yml"}, True),
        ("agent_config.py", {"frontend-backend-version-skew.yml", "ipv6-only-networking-acceptance.yml"}, False),
        ("request_rules.py", {"frontend-backend-version-skew.yml", "full-process-recovery"}, False),
    ],
)
def test_release_covers_runtime_implementation_paths(name, expected, sdk_history):
    candidate, published = "a" * 40, "b" * 40
    responses = {
        "releases/latest": {"tag_name": "6.8.4"},
        "commits/6.8.4": {"sha": published},
        f"compare/{published}...{candidate}?per_page=1": {
            "files": [{"filename": COMPONENT + name}],
            "status": "ahead",
        },
    }
    selected, sdk = release_optional_checks(responses.__getitem__, candidate)
    assert expected <= selected
    assert sdk is sdk_history
