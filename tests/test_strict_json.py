"""Strict JSON preserves genuine shared values and rejects invalid data."""

import pytest

from custom_components.extended_openai_conversation_responses.record_timestamps import (
    parse_datetime,
)
from custom_components.extended_openai_conversation_responses.strict_json import (
    check_document_unicode,
    strict_json_loads,
)
from tests.malformed_json_corpus import DUPLICATE_JSON_KEYS, NONFINITE_JSON_NUMBERS


def test_decoded_document_rejects_cycles_without_rejecting_shared_fragments():
    fragment = {"title": "Café"}
    document = {"first": fragment, "second": [fragment]}
    check_document_unicode(document)
    fragment["parent"] = document
    with pytest.raises(ValueError, match="circular reference"):
        check_document_unicode(document)


@pytest.mark.parametrize("value", NONFINITE_JSON_NUMBERS)
def test_json_rejects_nonfinite_numbers(value):
    with pytest.raises(ValueError, match="Non-finite"):
        strict_json_loads('{"value": ' + value + '}')


@pytest.mark.parametrize("payload", DUPLICATE_JSON_KEYS)
def test_strict_key_admission_does_not_change_legacy_argument_decoding(payload):
    with pytest.raises(ValueError, match="Duplicate key"):
        strict_json_loads(payload, reject_duplicate_keys=True)
    assert isinstance(strict_json_loads(payload), dict)


@pytest.mark.parametrize(
    "value", [None, False, 20, {}, "\ud800", "2026-02-30T10:00:00+00:00"]
)
def test_record_timestamp_returns_none_for_malformed_input(value):
    assert parse_datetime(value) is None
