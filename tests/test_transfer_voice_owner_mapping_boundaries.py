"""Transfer rebinds only selected Voice Identity owners and keeps reserved scopes."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import backup, transfer


def _prepared():
    config = {
        "voice_default_user_id": "user:alice",
        "voice_device_mappings": {
            "kitchen": "user:alice",
            "bedroom": "bob",
            "workshop": "unretained",
        },
    }
    return transfer.PreparedTransfer(
        source_kind="full_backup",
        mode="full",
        title="Voice Identity",
        available_sections=frozenset({transfer.SECTION_CONFIGURATION}),
        created_at=None,
        integration_version=None,
        config=config,
        raw_configuration=deepcopy(config),
    )


@pytest.mark.parametrize("destination", ["new-alice", "shared", "unretained"])
def test_mapping_preserves_other_owner_and_explicit_personal_scope(destination):
    original = _prepared()
    mapped = transfer.apply_user_scope_mappings(
        original, [transfer.SECTION_CONFIGURATION], {"alice": destination}
    )
    config = mapped.config
    assert config["voice_default_user_id"] == f"user:{destination}"
    assert config["voice_device_mappings"] == {
        "kitchen": f"user:{destination}",
        "bedroom": "bob",
        "workshop": "unretained",
    }
    assert mapped.raw_configuration == config
    assert original.config["voice_default_user_id"] == "user:alice"


@pytest.mark.parametrize("bad_id", ["", "user:nested", "bad\towner"])
def test_invalid_destination_user_cannot_create_a_new_voice_scope(bad_id):
    original = _prepared()
    before = deepcopy(original)
    with pytest.raises(backup.BackupError, match="invalid user ID"):
        transfer.apply_user_scope_mappings(
            original, [transfer.SECTION_CONFIGURATION], {"alice": bad_id}
        )
    assert original == before
