"""Check private backup import preserves malformed authored data without retyping it."""

from copy import deepcopy

import pytest

from custom_components.extended_openai_conversation_responses import (
    backup,
    private_backup,
    transfer,
)
from custom_components.extended_openai_conversation_responses.function_yaml import (
    decoded_function_fields,
)


@pytest.mark.parametrize("authored", ["functions: []", "false", "42", "null"])
def test_nonlist_function_yaml_keeps_original_shape_for_recovery(authored):
    config = {"functions": authored, "prompt": "Retain the original saved setup"}
    assert decoded_function_fields(config) == config
    assert config["functions"] == authored


@pytest.mark.parametrize("connection", [[], "not a connection", 123, None])
def test_private_transfer_rejects_nonmapping_provider_connection(connection):
    document = {
        "format": "extended_openai_conversation_transfer",
        "version": private_backup.PRIVATE_TRANSFER_VERSION,
        "mode": "custom",
        "sections": {"configuration": {}},
        "provider_connection": connection,
    }
    encoded = private_backup.encode_document(document)
    saved = deepcopy(encoded)
    with pytest.raises(
        backup.BackupError,
        match="The private backup encoding is invalid",
    ):
        transfer.inspect_transfer(encoded, "assistant")
    assert encoded == saved
