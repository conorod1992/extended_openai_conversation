"""Exercise the candidate-to-published-release upgrade gate."""

import pytest

from ci.upgrade_policy import COMPONENT, UPGRADE_EPOCHS, release_upgrade_policy
from ci.release_scope import release_optional_checks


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
        ("tests_mobile/companion-app-smoke.yaml", {"android-companion-app.yml"}, False),
        ("frontend/editor.mjs", {"android-companion-app.yml"}, False),
        ("ci/haos_supervisor_acceptance.py", {"haos-supervisor-vm-acceptance.yml"}, False),
        (COMPONENT + "provider_responses.py", set(), True),
        (COMPONENT + "manifest.json", {"haos-supervisor-vm-acceptance.yml"}, True),
        (None, {"android-companion-app.yml", "haos-supervisor-vm-acceptance.yml"}, True),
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
