"""Exercise the candidate-to-published-release upgrade gate."""

import pytest

from ci.upgrade_policy import COMPONENT, UPGRADE_EPOCHS, release_upgrade_policy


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
